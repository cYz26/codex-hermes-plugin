import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from hermes_codex_learning import capture_health as health
from hermes_codex_learning.codex_hooks import EVENTS
from hermes_codex_learning.config import Settings
from hermes_codex_learning.notices import NoticeQueue
from hermes_codex_learning.store import Store, digest


class CaptureHealthTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.host = root / ".codex"
        self.host.mkdir()
        self.project = root / "project"
        self.project.mkdir()
        self.executable = root / "codex"
        self.executable.touch()
        self.settings = Settings(root / "hermes", self.project, root, self.executable,
                                 codex_monitor_cli=self.executable)
        self.host_state = self.host / "state_5.sqlite"
        self.host_history = self.host / "thread_history_1.sqlite"
        self.clock = 1_000_000
        with closing(sqlite3.connect(self.host_state)) as db, db:
            db.execute("""CREATE TABLE threads (id TEXT, cwd TEXT, updated_at INTEGER,
                          originator TEXT, source TEXT, thread_source TEXT, agent_role TEXT)""")
        with closing(sqlite3.connect(self.host_history)) as db, db:
            db.execute("""CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, started_at INTEGER,
                          completed_at INTEGER, root_turn_id TEXT, first_user_item_id TEXT, status TEXT)""")
        with closing(Store(self.settings.state)):
            pass
        detector = patch.object(health, "codex_home", return_value=self.host)
        detector.start()
        self.addCleanup(detector.stop)
        probe = patch.object(health, "inspect_hooks", return_value=self.hooks())
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        notifier = patch("hermes_codex_learning.notify.macos_notification", return_value={"dispatched": True})
        self.notifier = notifier.start()
        self.addCleanup(notifier.stop)
        platform = patch.object(health.sys, "platform", "darwin")
        platform.start()
        self.addCleanup(platform.stop)

    @staticmethod
    def hooks(trust="trusted", fingerprint="package-a"):
        rows = [{"enabled": True, "trustStatus": trust, "key": event,
                 "currentHash": fingerprint, "eventName": event} for event in EVENTS]
        return {"ready": trust == "trusted", "entries": [{"hooks": rows, "errors": []}]}

    def turn(self, turn, after, *, project=None, source="user", status="completed", user=True,
             started=None, events=()):
        ended = self.clock + after
        chat = "chat-" + turn
        with closing(sqlite3.connect(self.host_state)) as db, db:
            db.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?)",
                       (chat, str(project or self.project), ended, "Codex Desktop", "vscode", source, None))
        with closing(sqlite3.connect(self.host_history)) as db, db:
            db.execute("INSERT INTO thread_turns VALUES (?,?,?,?,?,?,?)",
                       (chat, turn, ended - 1 if started is None else self.clock + started, ended,
                        turn, "user-item" if user else None, status))
        with closing(Store(self.settings.state)) as store:
            for event in events:
                name, captured = event if isinstance(event, tuple) else (event, after)
                identifier = store.capture({"session_id": chat, "turn_id": turn, "hook_event_name": name})
                with store.db:
                    store.db.execute("UPDATE events SET created=? WHERE id=?", (self.clock + captured, identifier))
        return digest([chat, turn])

    def check(self, after):
        return health.check(self.settings, self.executable, now=self.clock + after)

    def alerts(self):
        with closing(NoticeQueue(self.settings.state)) as queue:
            return queue.sync("test")["items"]

    def test_idle_and_stale_monitor_never_raise_a_capture_alert(self):
        self.assertEqual(self.check(0)["state"], "waiting_for_turn")
        self.assertEqual(self.check(3600)["state"], "waiting_for_turn")
        self.assertEqual(health.status(self.settings, now=self.clock + 4300)["issue"], "monitor_stale")
        self.assertEqual(self.alerts(), [])
        self.notifier.assert_not_called()

    def test_loss_is_deduplicated_across_checks_and_rearms_after_real_recovery(self):
        self.check(0)
        self.turn("one", 60)
        self.assertEqual(self.check(100)["issue"], "one_missing_turn")
        self.turn("two", 2400)
        outage = self.check(2450)
        self.assertEqual((outage["state"], outage["issue"], outage["missing_turns"]),
                         ("interrupted", "missing_events", 2))
        self.assertEqual(self.check(3000)["state"], "interrupted")
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.notifier.call_count, 1)
        with closing(Store(self.settings.state)) as worker:
            self.assertEqual(worker.consume("os-notification"), [])

        self.turn("recovery", 3050, events=("UserPromptSubmit", "Stop"))
        state = self.check(3100)
        self.assertEqual(state["state"], "ready")
        self.assertEqual(state["last_verified_at"], self.clock + 3050)
        self.turn("three", 3150)
        self.turn("four", 3170)
        self.assertEqual(self.check(3220)["state"], "interrupted")
        self.assertEqual(len(self.alerts()), 2)
        self.assertEqual(self.notifier.call_count, 2)

    def test_native_authorization_change_waits_for_actual_desktop_evidence(self):
        self.check(0)
        self.turn("verified", 60, events=("UserPromptSubmit", "Stop"))
        self.assertEqual(self.check(100)["state"], "ready")
        self.probe.return_value = self.hooks("modified", fingerprint="package-b")
        untrusted = self.check(130)
        self.assertEqual((untrusted["issue"], untrusted["trusted_hooks"]), ("authorization", 0))
        self.assertEqual(self.check(500)["issue"], "authorization")
        self.assertEqual(len(self.alerts()), 1)
        self.probe.return_value = self.hooks(fingerprint="package-b")
        self.assertEqual(self.check(550)["issue"], "verification_after_authorization")
        self.turn("full-verified", 560, events=("UserPromptSubmit", "Stop"))
        recovered = self.check(595)
        self.assertEqual((recovered["state"], recovered["trusted_hooks"]), ("ready", 7))
        self.assertEqual(len(self.alerts()), 1)

    def test_bad_host_metadata_and_intentional_exclusions_do_not_invent_missing_events(self):
        self.check(0)
        self.turn("other-project", 65, project=self.project.parent / "another")
        self.turn("agent", 70, source="subagent")
        self.turn("no-user", 80, user=False)
        self.turn("failure", 90, status="failed")
        refused = self.turn("refused", 100)
        with closing(Store(self.settings.state)) as store:
            store.set("capture-refusal:" + refused, {"state": "withheld"})
        self.turn("partial", 111, events=("PreToolUse",))
        self.assertEqual(self.check(151)["issue"], "partial_events")
        self.turn("genuine", 156, events=("UserPromptSubmit", "Stop"))
        self.assertEqual(self.check(180)["issue"], "partial_events")  # Settle before diagnosing a miss.
        self.assertEqual(self.check(190)["state"], "ready")
        self.host_history.unlink()
        self.assertEqual(self.check(200)["issue"], "activity_unavailable")
        self.assertEqual(self.alerts(), [])
        public = health.status(self.settings, now=self.clock + 210)
        self.assertNotIn("recent", public)
        self.assertNotIn("chat-", json.dumps(public))

    def test_recovered_gap_between_checks_is_still_reported_once(self):
        self.check(0)
        self.turn("missing-one", 60)
        self.turn("missing-two", 70)
        self.turn("resumed", 80, events=("UserPromptSubmit", "Stop"))
        self.assertEqual(self.check(150)["state"], "ready")
        self.assertEqual(self.check(250)["state"], "ready")
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn("现已恢复", self.alerts()[0]["summary"])

    def test_in_flight_turn_can_confirm_recovery_only_with_post_cutover_hooks(self):
        self.check(0)
        self.turn("partial-at-cutover", 60, started=-20, events=(("UserPromptSubmit", -12), ("Stop", 60)))
        self.turn("unobserved-at-cutover", 70, started=-10)
        self.assertIsNone(self.check(101)["last_verified_at"])
        self.assertEqual(self.alerts(), [])
        self.turn("both-after-cutover", 115, started=-5, events=(("UserPromptSubmit", 50), ("Stop", 115)))
        self.assertEqual(self.check(150)["last_verified_at"], self.clock + 115)
