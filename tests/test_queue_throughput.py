"""Exercise fair consumption, crash safety and the lookup path on a retained journal."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hermes_codex_learning import scheduling, turn_index
from hermes_codex_learning.config import Settings
from hermes_codex_learning.daemon import Bridge
from hermes_codex_learning.normalize import merge_event
from hermes_codex_learning.store import Store, dumps


class ConsumptionTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.home = Path(root.name)
        self.observed = []
        def observe(handle, body, event_id):
            self.observed.append((handle, body, event_id))
            return {"revision": len(self.observed)}
        settings = Settings(self.home, self.home, self.home, Path("/usr/bin/python3"))
        self.bridge = Bridge(settings, SimpleNamespace(open=lambda source: {"handle": source["chat"]}, observe=observe))
        self.store = self.bridge.store
        self.db = self.store.db
        self.addCleanup(self.store.close)

    def event(self, kind, chat="a", turn="t", **fields):
        return self.store.capture(dict(session_id=chat, turn_id=turn, bridge_host="host", cwd=str(self.home),
                                       bridge_project=str(self.home), hook_event_name=kind) | fields)

    def tools(self, n):
        for i in range(n):
            for kind in ("PreToolUse", "PostToolUse"):
                self.event(kind, tool_use_id=str(i), tool_name="Bash", tool_input={"command": "echo hello"},
                           tool_response={"output": "x" * 512, "exit_code": i % 2})

    def retry_turn(self, key, activity=1, *, observed=False, executor=None, **fields):
        body = {"source": {"chat": key, "turn": "t", "executor": executor}, "user": "request",
                "status": "completed", "tools": {}, "coverage": [], **fields}
        with self.db:
            self.db.execute("INSERT INTO turns(id,payload,revision,activity,observed_revision) VALUES (?,?,'r',?,?)",
                            (key, dumps(body), activity, "r" if observed else None))

    def test_retry_limit_counts_only_eligible_turns_and_stops_reading_events(self):
        for i in range(12):
            self.retry_turn(f"no-terminal-{i}", 0)
        for key in ("withheld", "excluded", "cooling", "seen", "running"):
            self.retry_turn(key, 0, observed=key == "seen", status="active" if key == "running" else "completed")
            self.event("Stop", key)
        self.store.set("withheld-turn:withheld", True)
        self.store.set("excluded-chat:excluded", True)
        self.store.set("input-retry:cooling", {"retry_at": 101})
        for key in ("h", "g", "f", "e", "d", "c", "b", "a", "later"):
            self.retry_turn(key, 2 if key == "a" else 1)
            self.event("Stop", key)
        self.store.set("input-retry:later", {"last_attempt": 1})
        statements = []
        self.db.set_trace_callback(statements.append)
        try:
            self.assertEqual(turn_index.retry_candidates(self.db, 100), list("bcdefgha"))
        finally:
            self.db.set_trace_callback(None)
        self.assertFalse(any("FROM turns " in sql or "'later'" in sql for sql in statements))
        self.assertEqual(turn_index.retry_candidates(self.db, 101)[0], "cooling")

    def test_retry_eligibility_preserves_background_and_host_evidence_rules(self):
        self.retry_turn("prepared", observed=True)
        self.store.set("background-observation:prepared", {"turn": {}, "event": "e"})
        self.retry_turn("exit", observed=True, coverage=["background_exit_pending"],
                        tools={"proc": {"background_session": {"pending_exit_event": "exit-id"}}})
        self.retry_turn("direct", executor="Claude Code", status="interrupted")
        self.event("Interrupt", "direct")
        for key in ("transcript", "delegated", "missing", "claude", "foreign"):
            self.retry_turn(key, user="", status="incomplete", executor="Claude Code" if key == "claude" else None)
            self.event("CodexTranscriptComplete", key)
        for key in ("transcript", "claude"):
            self.event("PreToolUse", key, transcript_path="/fixture")
        self.event("PreToolUse", "foreign", turn="other", transcript_path="/fixture")
        self.store.set("delegated-turn-input:delegated:t", True)
        self.assertEqual(turn_index.retry_candidates(self.db, 100),
                         ["delegated", "direct", "exit", "prepared", "transcript"])
        self.store.set("delegated-input:missing", True)
        self.assertIn("missing", turn_index.retry_candidates(self.db, 100))
        with patch.object(self.bridge, "observe_turn") as observe:
            self.bridge._retry_input("prepared")
            observe.assert_called_once_with({}, "e")

    def test_slow_retries_yield_to_capture_and_resume_within_the_original_budget(self):
        for key in "abcdefghi":
            self.retry_turn(key)
            self.event("Stop", key)
        with self.db:
            self.db.execute("UPDATE events SET delivered=created")
        calls = []

        def retry(key):
            calls.append(key)
            if key == "a":
                self.event("UserPromptSubmit", "live", prompt="arrived during recovery")

        with patch.object(self.bridge, "_retry_input", side_effect=retry):
            self.bridge.retry_completed_inputs()
            self.assertEqual(calls, ["a"])
            self.assertEqual(self.bridge.ingest(), 1)
            self.store.set("withheld-turn:b", True)
            with patch("hermes_codex_learning.daemon.time.monotonic", side_effect=[10, 11.5]):
                self.bridge.retry_completed_inputs()
            self.assertEqual(calls, ["a", "c"])
            self.bridge.retry_completed_inputs()
            self.bridge.retry_completed_inputs()
        self.assertEqual(calls, list("acdefghi"))
        self.assertIsNone(self.store.get("input-retry:b"))
        self.assertEqual(self.store.get("input-retry:a")["attempts"], 1)

    def test_batch_equal_to_single_fold_with_poll_and_terminal_boundary(self):
        self.event("UserPromptSubmit", prompt="Verify output")
        self.tools(24)
        self.event("PostToolUse", tool_name="exec_command", tool_use_id="start", tool_response={"session_id": 800})
        self.event("PostToolUse", tool_name="write_stdin", tool_use_id="poll", tool_input={"session_id": 800},
                   tool_response={"exit_code": 0})
        reference = Store(self.home / "other")
        self.addCleanup(reference.close)
        for row in self.store.pending():
            merge_event(reference, row)
        statements = []
        self.db.set_trace_callback(statements.append)
        try:
            self.assertEqual(self.bridge.ingest(), 51)
        finally:
            self.db.set_trace_callback(None)
        expected = reference.db.execute("SELECT payload,revision FROM turns").fetchone()
        actual = self.db.execute("SELECT payload,revision FROM turns").fetchone()
        self.assertEqual(tuple(expected), tuple(actual))
        self.assertEqual(len(set(stmt for stmt in statements if stmt.startswith("INSERT INTO turns("))), 2)
        self.assertEqual(self.observed, [])
        event = self.event("Stop", last_assistant_message="Done")
        self.bridge.ingest()
        self.assertEqual([e[2] for e in self.observed], [event])
        self.assertEqual(self.observed[0][1]["status"], "completed")
        self.assertEqual(len(self.observed[0][1]["tools"]), 25)

    def test_abort_rolls_back_snapshot_and_delivery_then_retries(self):
        self.event("UserPromptSubmit", prompt="Atomic")
        self.bridge.ingest()
        self.tools(3)
        revision = self.db.execute("SELECT revision FROM turns").fetchone()[0]
        self.db.execute("""CREATE TEMP TRIGGER interrupted BEFORE UPDATE OF delivered ON events
            WHEN json_extract(NEW.payload,'$.tool_use_id')='1' BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted"):
            self.bridge.ingest()
        self.assertEqual(len(self.store.pending()), 6)
        self.assertEqual(self.db.execute("SELECT revision FROM turns").fetchone()[0], revision)
        self.db.execute("DROP TRIGGER interrupted")
        self.assertEqual(self.bridge.ingest(), 6)
        self.assertEqual(self.store.pending(), [])

    def test_fair_time_slices_keep_chat_order_and_resume_after_large_batch(self):
        self.event("UserPromptSubmit", prompt="Long")
        self.tools(180)
        last = self.event("Stop", last_assistant_message="Long done")
        self.event("UserPromptSubmit", chat="b", prompt="Short")
        short = self.event("Stop", chat="b", last_assistant_message="Short done")
        self.event("UserPromptSubmit", chat="c", prompt="Third")
        third = self.event("Stop", chat="c", last_assistant_message="Third done")
        # Simulate exhausting a time slice in the middle of the first chat.
        with patch("hermes_codex_learning.daemon.time.monotonic", side_effect=[0, 1, 3, 3]):
            self.bridge.ingest()
        self.assertFalse(self.observed)
        self.bridge.ingest()
        self.assertEqual([e[2] for e in self.observed], [short, third, last])
        self.assertEqual(len(self.observed[-1][1]["tools"]), 180)

    def test_ineligible_scope_does_not_skip_guards(self):
        self.event("UserPromptSubmit", prompt="First")
        self.bridge.ingest()
        self.tools(3)
        self.event("PostToolUse", bridge_project="/wrong", tool_name="Bash", tool_use_id="bad")
        self.event("Stop", last_assistant_message="Done")
        self.bridge.ingest()
        self.assertEqual([e["call_id"] for e in self.observed[0][1]["tools"]], ["0", "1", "2"])

    def test_backlog_gives_multiple_large_chats_time_before_maintenance(self):
        for chat in ("a", "b", "c"):
            self.event("UserPromptSubmit", chat=chat, prompt="Long")
        self.store.set("backlog-drain-start", 1)
        with patch("hermes_codex_learning.daemon.time.monotonic", side_effect=[0, 4, 4, 11, 11]):
            self.assertEqual(self.bridge.ingest(), 2)
        self.assertEqual(len(self.store.pending()), 1)
        self.assertEqual(self.bridge.last_ingest_chat, "b")
        self.assertEqual(self.bridge.ingest(), 1)

    def test_index_backfills_and_tracks_changes_without_reading_retained_bodies(self):
        legacy = Store(self.home / "legacy")
        self.addCleanup(legacy.close)
        data = {"source": {"chat": "a", "turn": "t", "project": str(self.home)}, "user": "private",
                "status": "incomplete", "coverage": [], "tools": {}}
        legacy.db.execute("INSERT INTO turns(id,payload,revision,activity) VALUES (?,?,?,0)", ("key", dumps(data), "r"))
        legacy.db.commit()
        turn_index.initialize(legacy.db)
        self.assertEqual(legacy.db.execute("SELECT status FROM " + turn_index.source(legacy)).fetchone()[0], "incomplete")
        turn_index.backfill(legacy.db, batch_size=1)
        self.assertEqual(turn_index.source(legacy), "turn_facts")
        self.assertNotIn("private", str(tuple(legacy.db.execute("SELECT * FROM turn_facts").fetchone())))
        legacy.db.execute("UPDATE turns SET payload=?,observed_revision='r'", (dumps({**data, "status":"completed"}),))
        self.assertEqual(tuple(legacy.db.execute("SELECT status,observed FROM turn_facts").fetchone()), ("completed", 1))
        legacy.db.execute("DELETE FROM turns")
        self.assertEqual(legacy.db.execute("SELECT COUNT(*) FROM turn_facts").fetchone()[0], 0)

        self.event("UserPromptSubmit", prompt="Running")
        self.bridge.ingest()
        turn_index.backfill(self.db)
        self.store.set("scope:handle", {"chat": "a"})
        def guard(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and table == "turns" and column == "payload":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        self.db.set_authorizer(guard)
        self.bridge.retry_completed_inputs()
        self.assertTrue(scheduling.chat_is_active(self.store, "handle", 1e11))
        self.db.set_authorizer(None)
        self.assertTrue(self.bridge.has_active_turns())
