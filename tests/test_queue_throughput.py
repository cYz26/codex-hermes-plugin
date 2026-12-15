"""Exercise fair consumption, crash safety and the lookup path on a retained journal."""
import hashlib
import json
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hermes_codex_learning import codex_ingest, normalize, scheduling, turn_index
from hermes_codex_learning.config import Settings
from hermes_codex_learning.daemon import Bridge, _BridgeServer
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

    def test_cold_retry_scan_yields_to_a_second_writer_and_resumes_past_misses(self):
        for i in range(48):
            self.retry_turn(str(i), i, status="incomplete")
            self.event("PreToolUse", str(i), tool_use_id="x")
        self.retry_turn("last", 99)
        self.event("Stop", "last")
        with self.db:
            self.db.execute("UPDATE events SET delivered=created")
        writer = Store(self.bridge.settings.state)
        self.addCleanup(writer.close)
        probes = []

        def hook(sql):
            if "FROM events" in sql and "hook_event_name" in sql:
                probes.append(sql)
                if len(probes) == 1:
                    writer.capture(dict(session_id="live", turn_id="now", hook_event_name="UserPromptSubmit",
                                        prompt="Active", cwd=str(self.home)))

        self.db.set_trace_callback(hook)
        self.addCleanup(self.db.set_trace_callback, None)
        with patch.object(self.bridge, "_retry_input") as retry:
            self.bridge.retry_completed_inputs()
            self.assertEqual(len(probes), 1)
            retry.assert_not_called()
            self.assertEqual(self.bridge.ingest(), 1)
            for _ in range(10):
                self.bridge.retry_completed_inputs()
            retry.assert_called_once_with("last")
            self.assertLessEqual(len(probes), 50)
            self.event("Stop", "1")
            self.store.set("delegated-input:1", True)
            self.store.set("last_input_retry", 0)
            self.bridge.retry_completed_inputs()
            retry.assert_called_with("1")

    def test_terminal_wait_only_blocks_its_own_chat(self):
        self.event("UserPromptSubmit", prompt="Long")
        self.event("Stop", last_assistant_message="Done")
        observed = self.bridge.api.observe
        def slow(*args, **kwargs):
            following = self.event("UserPromptSubmit", turn="later", prompt="Follow up")
            other = self.event("UserPromptSubmit", chat="other", prompt="Independent")
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                if self.db.execute("SELECT delivered FROM events WHERE id=?", (other,)).fetchone()[0]:
                    break
                time.sleep(.02)
            self.assertIsNotNone(self.db.execute("SELECT delivered FROM events WHERE id=?", (other,)).fetchone()[0])
            self.assertIsNone(self.db.execute("SELECT delivered FROM events WHERE id=?", (following,)).fetchone()[0])
            return observed(*args, **kwargs)

        self.bridge.api.observe = slow
        self.bridge.ingest()
        self.bridge.ingest()
        self.assertEqual(len(self.observed), 1)
        self.assertFalse(self.store.pending())

    def test_recovery_reads_only_context_hooks_and_falls_back_for_old_captures(self):
        first = self.event("UserPromptSubmit", prompt="request")
        self.tools(32)
        parent = self.event("PostToolUse", tool_name="mcp__codex_app__create_thread", tool_use_id="create")
        readback = self.event("PostToolUse", tool_name="mcp__codex_app__read_thread", tool_use_id="read")
        old = self.event("PreToolUse", "legacy", tool_use_id="old")
        with self.db:
            self.db.execute("DELETE FROM event_routes WHERE position=(SELECT rowid FROM events WHERE id=?)", (old,))
        self.assertEqual([chat for chat, rows in self.store.pending_batches()], ["a", "legacy"])
        with patch("hermes_codex_learning.daemon.register_delegation") as register:
            self.bridge.recover_context()
        self.assertEqual([call.args[1] for call in register.call_args_list], [first, parent, readback, old])
        self.assertEqual(self.store.get("recovery-cursor"), 68)
        with self.db:
            self.db.execute("DELETE FROM events")
        self.assertFalse(self.db.execute("SELECT 1 FROM event_routes").fetchone())

    def test_live_recovery_yields_and_saves_only_the_finished_prefix(self):
        for chat in "abc":
            self.event("UserPromptSubmit", chat, prompt="first")
        with self.db:
            self.db.execute("UPDATE events SET delivered=created")
        with patch("hermes_codex_learning.daemon.register_delegation",
                   side_effect=lambda *a, **kw: self.event("UserPromptSubmit", "new", prompt="live")):
            self.bridge.recover_context(live=True)
        self.assertEqual(self.store.get("recovery-cursor"), 1)
        self.assertEqual(self.bridge.ingest(), 1)
        self.bridge.recover_context(live=True)
        self.assertEqual(self.store.get("recovery-cursor"), 4)

    def test_old_store_reopen_cannot_restore_large_json_expression_indexes(self):
        from hermes_codex_learning.store import Store
        with self.db:
            self.db.execute("DROP INDEX turns_open_activity")
            self.db.execute("CREATE INDEX turns_open_activity ON turns(activity) "
                            "WHERE json_extract(payload,'$.status')='running'")
        self.retry_turn("old")
        turn_index.initialize(self.db)
        with self.db:
            self.db.execute("CREATE INDEX IF NOT EXISTS turns_open_activity ON turns(activity) "
                            "WHERE json_extract(payload,'$.status')='running'")
        legacy = Store(self.bridge.settings.state)
        legacy.close()
        self.assertFalse(self.db.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='turns' "
                                         "AND sql LIKE '%json_extract%'").fetchall())
        self.assertEqual(self.db.execute("SELECT status FROM turn_facts WHERE id='old'").fetchone()[0], "completed")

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

    def test_large_codex_append_is_incremental_and_restarts_with_exact_terminal_bytes(self):
        large = "长📦" + "x" * (1 << 20)
        self.event("UserPromptSubmit", prompt="Long")
        self.event("PreToolUse", tool_name="exec_command", tool_use_id="job", tool_input={"cmd":large})
        self.event("PostToolUse", tool_name="exec_command", tool_use_id="job", tool_response={"session_id":93})
        self.event("PostToolUse", tool_name="Bash", tool_use_id="other",
                   tool_response={"exit_code":0, "output":large})
        self.assertEqual(self.bridge.ingest(), 4)
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        self.event("PostToolUse", tool_name="Bash", tool_use_id="small", tool_response={"exit_code":0})
        self.assertEqual(self.bridge.ingest(), 1)
        self.assertLess((self.store.root / "bridge.sqlite-wal").stat().st_size, 256 << 10)
        self.store.close()
        bridge = Bridge(self.bridge.settings, self.bridge.api)
        self.addCleanup(bridge.store.close)
        store = bridge.store
        fields = dict(session_id="a", turn_id="t", bridge_host="host", cwd=str(self.home),
                      bridge_project=str(self.home))
        store.capture(dict(fields, hook_event_name="PostToolUse", tool_use_id="poll", tool_name="write_stdin",
                           tool_input={"session_id":93}, tool_response={"exit_code":0, "output":"ok"}))
        self.assertEqual(codex_ingest.fold_pending(store, lambda: False), 1)
        stop = store.capture(dict(fields, hook_event_name="Stop", last_assistant_message="done"))
        self.assertEqual(bridge.ingest(), 1)
        self.assertEqual([v[2] for v in self.observed], [stop])
        reference = Store(self.home / "reference")
        self.addCleanup(reference.close)
        for row in store.db.execute("SELECT * FROM events ORDER BY created,id"):
            merge_event(reference, row)
        expected = reference.db.execute("SELECT payload,revision FROM turns").fetchone()
        actual = store.db.execute("SELECT payload,revision,observed_revision FROM turns").fetchone()
        self.assertTrue(tuple(actual[:2]) == tuple(expected))
        self.assertEqual(actual[1], actual[2])
        self.assertFalse(store.db.execute("SELECT 1 FROM codex_open_parts").fetchone())

    def test_large_codex_write_and_delivery_rollback_together(self):
        self.event("UserPromptSubmit", prompt="Atomic")
        self.bridge.ingest()
        first = self.event("PostToolUse", tool_name="Bash", tool_use_id="a",
                           tool_response={"exit_code":0,"output":"x" * (1 << 20)})
        self.db.execute("""CREATE TEMP TRIGGER fail_part BEFORE UPDATE OF delivered ON events
                           BEGIN SELECT RAISE(ABORT,'rollback'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "rollback"):
            self.bridge.ingest()
        self.assertFalse(self.db.execute("SELECT 1 FROM codex_open_parts").fetchone())
        self.assertEqual([x["id"] for x in self.store.pending()], [first])
        self.assertFalse(json.loads(self.db.execute("SELECT payload FROM turns").fetchone()[0])["tools"])
        self.db.execute("DROP TRIGGER fail_part")
        self.assertEqual(self.bridge.ingest(), 1)
        self.assertTrue(self.db.execute("SELECT 1 FROM codex_open_parts").fetchone())
        self.event("Interrupt")
        self.bridge.ingest()
        self.assertEqual(self.observed[0][1]["status"], "interrupted")
        self.assertFalse(self.db.execute("SELECT 1 FROM codex_open_parts").fetchone())

    def test_large_prompt_can_be_checkpointed_for_an_older_worker(self):
        from hermes_codex_learning import console
        prompt = "评估" * (1 << 19)
        self.event("UserPromptSubmit", prompt=prompt)
        self.tools(1)
        self.bridge.ingest()
        self.assertLess(self.db.execute("SELECT length(payload) FROM turns").fetchone()[0], 16384)
        self.assertEqual(self.db.execute("SELECT has_user FROM turn_facts").fetchone()[0], 1)
        # Exercise the workbench read without re-scanning the original prompt.
        with patch.object(console, "_extract_task_and_quote", return_value=("ok", None, None)) as extract:
            item = {"source": {"project": str(self.home), "host": "host", "chat":"a", "turn":"t"},
                    "capture": {"body_retained": True}}
            console._enrich_turns_context(self.bridge.settings, self.store, [item])
            self.assertTrue(extract.call_args.args[1] == prompt)
            self.assertEqual(item["context"]["tool_count"], 1)
        prior = self.db.execute("SELECT activity FROM turns").fetchone()[0]
        normalize.checkpoint_codex_turns(self.store)
        payload, revision, activity = self.db.execute("SELECT payload,revision,activity FROM turns").fetchone()
        self.assertTrue(json.loads(payload)["user"] == prompt)
        self.assertEqual(hashlib.sha256(payload.encode()).hexdigest(), revision)
        self.assertEqual(activity, prior)
        self.assertFalse(self.db.execute("SELECT 1 FROM codex_open_parts").fetchone())
        self.assertFalse(self.observed)

    def test_open_parts_preserve_feedback_timeout_and_late_stop(self):
        from hermes_codex_learning.feedback import test_references
        self.event("UserPromptSubmit", prompt="Testing")
        result = {"exit_code":0, "output":"x" * (1 << 20)}
        self.event("PostToolUse", tool_name="Bash", tool_use_id="test", bridge_action="test",
                   tool_input={"command":"pytest", "flags":"x" * 4096}, tool_response=result)
        self.bridge.ingest()
        self.assertEqual(test_references(self.store, str(self.home), "a", "t")[0]["outcome"], "completed")
        self.assertTrue(self.db.execute("SELECT 1 FROM codex_open_parts").fetchone())
        with self.db:
            self.db.execute("UPDATE turns SET activity=0")
        self.assertEqual(self.bridge.reap_stale_turns(), 1)
        self.assertFalse(self.db.execute("SELECT 1 FROM codex_open_parts").fetchone())
        data = json.loads(self.db.execute("SELECT payload FROM turns").fetchone()[0])
        self.assertTrue(data["tools"]["test"]["result"] == result)
        self.event("Stop", last_assistant_message="late")
        self.bridge.ingest()
        self.assertEqual(len(self.observed), 1)
        self.assertTrue(self.observed[0][1]["tools"][0]["result"] == result)

    def test_missing_part_leaves_terminal_pending_and_cannot_reach_native(self):
        self.event("UserPromptSubmit", prompt="Testing")
        self.event("PostToolUse", tool_name="Bash", tool_use_id="bad",
                   tool_response={"exit_code":0, "output":"x" * (1 << 20)})
        self.bridge.ingest()
        with self.db:
            self.db.execute("UPDATE codex_open_parts SET body=x'00'")
        terminal = self.event("Stop", last_assistant_message="end")
        with self.assertRaisesRegex(ValueError, "corrupt"):
            self.bridge.ingest()
        self.assertEqual([r["id"] for r in self.store.pending()], [terminal])
        self.assertFalse(self.observed)

    def test_shared_body_replacement_and_read_snapshot_during_terminal(self):
        from hermes_codex_learning import codex_parts
        from hermes_codex_learning.store import ReadStore
        self.event("UserPromptSubmit", prompt="Repeated")
        repeated = {"exit_code":0, "output":"x" * (1 << 20)}
        for call in ("x", "y"):
            self.event("PostToolUse", tool_name="Bash", tool_use_id=call, tool_response=repeated)
        self.bridge.ingest()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM codex_open_parts").fetchone()[0], 1)
        self.event("PostToolUse", tool_name="Bash", tool_use_id="x", tool_response={"exit_code":1})
        self.bridge.ingest()
        reader = ReadStore(self.store.root)
        self.addCleanup(reader.close)
        with codex_parts.snapshot(reader.db):
            key, body = reader.db.execute("SELECT id,payload FROM turns").fetchone()
            self.event("Stop", last_assistant_message="End")
            self.bridge.ingest()
            data = codex_parts.restore(reader.db, key, json.loads(body))
            self.assertEqual(data["tools"]["x"]["result"], {"exit_code":1})
            self.assertTrue(data["tools"]["y"]["result"] == repeated)
        self.assertFalse(reader.db.execute("SELECT 1 FROM codex_open_parts").fetchone())
        self.assertTrue(self.observed[0][1]["tools"][1]["result"] == repeated)

    def test_codex_capture_keeps_up_during_a_blocking_review_without_native_reentry(self):
        def review(handle, intent, **kwargs):
            self.event("SessionStart", turn=None)
            self.event("UserPromptSubmit", prompt="First")
            self.tools(4)
            self.event("UserPromptSubmit", prompt="Updated")
            terminal = self.event("Stop", last_assistant_message="Done")
            following = self.event("UserPromptSubmit", turn="later", prompt="Respect chat order")
            self.event("UserPromptSubmit", "b", prompt="Independent", bridge_executor="Codex CLI")
            self.event("PreToolUse", "b", tool_use_id="id", tool_name="Bash", tool_input={"command": "ls"})
            deadline = time.monotonic() + 3
            while len(self.store.pending()) > 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual([r["id"] for r in self.store.pending()], [terminal, following])
            self.assertEqual(self.store.get("loop-progress")["phase"], "reviewing")
            self.assertEqual(self.observed, [])
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 2)
            return {"run_status": "completed"}

        self.bridge.api.read = lambda **kw: {"intents": [{"id": "i", "handle": "h", "status": "queued"}]}
        self.bridge.api.run_review = review
        self.assertEqual(self.bridge._review_and_ingest(), 2)
        self.assertFalse(self.store.pending())
        self.assertEqual(len(self.observed), 1)
        self.assertEqual(len(self.observed[0][1]["tools"]), 4)
        self.assertEqual(self.observed[0][1]["user"], "Updated")

    def test_local_rpc_can_connect_behind_a_burst_of_hook_wakes(self):
        # Delay accept like a busy worker. No handler or model needs to run.
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path = str(Path(root) / "probe.sock")
            with _BridgeServer(path, None):
                for _ in range(12):
                    with socket.socket(socket.AF_UNIX) as client:
                        client.settimeout(1)
                        client.connect(path)
                        client.sendall(b'{"method":"wake"}\n')
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(1)
                    client.connect(path)

    def test_recovery_releases_its_read_snapshot_before_a_concurrent_hook_commits(self):
        events = [self.event("UserPromptSubmit", chat, prompt="first") for chat in "abc"]
        writer = Store(self.bridge.settings.state)
        self.addCleanup(writer.close)
        seen = []

        def register(store, identifier, payload, **kwargs):
            seen.append(identifier)
            if len(seen) == 1:
                writer.capture(dict(payload, session_id="new", prompt="concurrent"))

        with patch("hermes_codex_learning.daemon.register_delegation", side_effect=register):
            self.bridge.recover_context()
            self.assertEqual(seen, events)
            self.assertEqual(self.store.get("recovery-cursor"), 3)
            self.bridge.recover_context()
            self.assertEqual(len(seen), 4)
            self.assertEqual(self.store.get("recovery-cursor"), 4)

    def test_background_checks_scope_even_when_the_prompt_opens_the_batch(self):
        self.event("UserPromptSubmit", prompt="Scoped")
        self.event("PreToolUse", tool_name="Bash", tool_use_id="wrong", bridge_project="/elsewhere")
        self.event("Stop", last_assistant_message="Done")
        codex_ingest.fold_pending(self.store, lambda: False)
        self.bridge.ingest()
        self.assertEqual(json.loads(self.db.execute("SELECT payload FROM turns").fetchone()[0])["tools"], {})

    def test_a_waiting_terminal_does_not_hide_another_chat_behind_a_long_tail(self):
        self.event("Stop", last_assistant_message="Done")
        self.tools(270)
        independent = self.event("UserPromptSubmit", "b", prompt="Ready now")
        queries = []
        self.db.set_trace_callback(queries.append)
        try:
            self.assertEqual(codex_ingest.fold_pending(self.store, lambda: False), 1)
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual([r[0] for r in self.db.execute("SELECT id FROM events WHERE delivered IS NOT NULL")],
                         [independent])
        # Loading one batch is enough to find the terminal. Do not read every tool body behind it.
        self.assertLessEqual(sum("SELECT * FROM events WHERE rowid=" in sql for sql in queries), 65)

    def test_background_folds_rollback_and_respect_order_on_owner_replay(self):
        self.event("UserPromptSubmit", prompt="Atomic")
        self.tools(1)
        stop = self.event("Stop", last_assistant_message="Done")
        self.db.execute("""CREATE TEMP TRIGGER fail_open BEFORE UPDATE OF delivered ON events
            WHEN json_extract(NEW.payload,'$.hook_event_name')='PostToolUse'
            BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            codex_ingest.fold_pending(self.store, lambda: False)
        self.assertEqual(len(self.store.pending()), 4)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        self.db.execute("DROP TRIGGER fail_open")
        self.assertEqual(codex_ingest.fold_pending(self.store, lambda: False), 3)
        self.assertEqual(codex_ingest.fold_pending(self.store, lambda: False), 0)
        self.assertEqual([r["id"] for r in self.store.pending()], [stop])
        self.bridge.ingest()
        self.assertEqual([v[2] for v in self.observed], [stop])

    def test_only_live_slow_operations_lend_the_queue_and_always_join_on_drain(self):
        self.bridge.api.read = lambda **kw: {"intents": []}
        with patch.object(codex_ingest.threading, "Thread") as worker:
            self.bridge._review_and_ingest()
            with patch.object(self.bridge, "_publish"):
                self.bridge.publish()
            worker.assert_not_called()

        def publishing():
            self.event("UserPromptSubmit", prompt="During publication")
            deadline = time.monotonic() + 3
            while self.store.pending() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(self.store.pending())
            self.bridge.rpc("quiesce_for_update", {})
            self.event("Stop", last_assistant_message="After drain")
            raise RuntimeError("interrupted publication")

        with patch.object(self.bridge, "_publish", side_effect=publishing):
            with self.assertRaisesRegex(RuntimeError, "interrupted publication"):
                self.bridge.publish(live=True)
        self.assertFalse(any(t.name == "codex-open-turns" for t in threading.enumerate()))
        self.assertEqual(len(self.store.pending()), 1)
        self.assertEqual(self.observed, [])

    def test_background_folding_stays_inside_open_codex_turns(self):
        self.store.set("excluded-chat:excluded", True)
        for chat, fields in (("foreign", {"bridge_executor": "other"}), ("excluded", {}),
                             ("projected", {"bridge_evidence_mode": "workflow-v1"}),
                             ("denied", {"bridge_admission": {"allowed": False}})):
            self.event("UserPromptSubmit", chat, prompt="Excluded", **fields)
        self.event("UserPromptSubmit", "normal", prompt="Ready")
        self.event("Interrupt", "normal")
        self.event("UserPromptSubmit", "normal", "later", prompt="Later")
        self.assertEqual(codex_ingest.fold_pending(self.store, lambda: True), 0)
        self.assertEqual(codex_ingest.fold_pending(self.store, lambda: False), 1)
        self.assertEqual([row[0] for row in self.db.execute("SELECT chat FROM turn_facts")], ["normal"])
        self.assertEqual(len(self.store.pending()), 6)
        with patch.object(codex_ingest.threading, "Thread") as thread:
            for stop, policy in ((True, {}), (False, {"mode": "assessed"})):
                with codex_ingest.while_busy(SimpleNamespace(data_policy=policy),
                                             self.bridge.stop, SimpleNamespace(is_set=lambda: stop)):
                    pass
            thread.assert_not_called()

    def test_large_mixed_unicode_turn_keeps_canonical_utf8_digest_and_sqlite_text(self):
        body = {"user": "中文 📊", "tools": {"tool": {"result": "a" * (2 << 20)}},
                "source": {"chat": "a", "turn": "t"}, "evidence_provenance": {}, "status": "running"}
        expected = dumps(body).encode()
        encoded, revision = normalize.encode_turn(body)
        self.assertIsInstance(encoded, bytes)
        self.assertTrue(encoded == expected)
        self.assertEqual(revision, hashlib.sha256(expected).hexdigest())
        with self.db:
            normalize._save_turn(self.store, "id", body, encoded, revision)
        kind, payload = self.db.execute("SELECT typeof(payload), payload FROM turns").fetchone()
        self.assertEqual(kind, "text")
        self.assertEqual(json.loads(payload), body)
        self.assertFalse(self.store.get("turn-header:id"))
        body.update(status="incomplete", _ended_by="Stop", coverage=["background_exit_pending"],
                    _evidence_mode="semantic-v2", evidence_provenance={"request_event":"e"})
        body["source"].update(host="test", project="中文", executor="Codex CLI")
        body["tools"]["tool"]["background_session"] = {"pending_exit_event":"pending"}
        encoded, revision = normalize.encode_turn(body)
        with self.db:
            normalize._save_turn(self.store, "id", body, encoded, revision)
        expected = self.db.execute("SELECT " + turn_index._projection("") + " FROM turns").fetchone()
        self.assertEqual(tuple(expected), tuple(self.db.execute("SELECT * FROM turn_facts").fetchone()))
        self.assertTrue(expected["pending_exit"])
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.db, turn_index.compact_header(self.db, "id", body, encoded):
                self.assertLess(len(self.store.get("turn-header:id")["user"]), 2)
                raise RuntimeError("abort")
        self.assertIsNone(self.store.get("turn-header:id"))

    def test_turn_index_upgrades_legacy_triggers_without_losing_facts(self):
        self.retry_turn("prior", user="")
        self.db.executescript("""
            DROP TRIGGER turn_facts_UPDATE;
            CREATE TRIGGER turn_facts_UPDATE AFTER UPDATE ON turns BEGIN
                SELECT json_extract(NEW.payload,'$.status');
            END;
        """)
        turn_index.initialize(self.db)
        version = self.db.execute("PRAGMA schema_version").fetchone()[0]
        turn_index.initialize(self.db)
        self.assertEqual(self.db.execute("PRAGMA schema_version").fetchone()[0], version)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM turn_facts").fetchone()[0], 1)
        self.retry_turn("other", observed=True, coverage=["background_exit_pending"],
                        tools={"t": {"background_session": {"pending_exit_event": "e"}}})
        with self.db:
            self.db.execute("UPDATE turns SET payload=json_set(payload,'$.status','interrupted',"
                            "'$.source.chat','new chat','$.user','x'),activity=2 WHERE id='prior'")
        projected = self.db.execute("SELECT " + turn_index._projection("") + " FROM turns ORDER BY id")
        self.assertEqual([tuple(row) for row in projected],
                         [tuple(row) for row in self.db.execute("SELECT * FROM turn_facts ORDER BY id")])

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
