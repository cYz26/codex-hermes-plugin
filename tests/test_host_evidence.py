import json
import sqlite3
import tempfile
import unittest
import os
from unittest.mock import patch
from types import SimpleNamespace
from pathlib import Path

from hermes_codex_learning.host_evidence import read_turn, read_host_relation


class HostEvidenceTests(unittest.TestCase):
    def test_sidechat_relation_comes_from_verified_host_metadata(self):
        header = {"type":"session_meta", "payload":{"id":"chat","cwd":str(self.project),
                  "cli_version":"0.167.0","attached_thread":True,"forked_from_id":"parent",
                  "forked_from_ordinal_exclusive":527,"timestamp":"2026-11-11T07:56:45.848Z",
                  "history_base":{"thread_id":"parent","end_ordinal_exclusive":527,"end_byte_offset":2658609}}}
        self.path.write_text(json.dumps(header) + "\n")
        relation = read_host_relation(self.path,"chat",str(self.project),sessions_root=self.sessions)
        self.assertEqual(relation["parent_chat"],"parent")
        self.assertEqual(relation["fork_ordinal_exclusive"],527)
        self.assertEqual(relation["kind"],"sidechat")
        header["payload"]["history_base"]["thread_id"] = "unrelated"
        self.path.write_text(json.dumps(header) + "\n")
        self.assertEqual(read_host_relation(self.path,"chat",str(self.project),sessions_root=self.sessions)["status"],"unavailable")

    def test_missing_host_relation_does_not_guess_a_parent_from_the_directory(self):
        self.write([])
        relation = read_host_relation(self.path,"chat",str(self.project),sessions_root=self.sessions)
        self.assertEqual(relation["status"],"unavailable")
        self.assertNotIn("parent_chat",relation)

    def test_pending_semantic_turn_recovers_from_verified_noncommand_terminal_items(self):
        from hermes_codex_learning.config import Settings
        from hermes_codex_learning.daemon import Bridge
        from hermes_codex_learning.normalize import merge_event
        settings=Settings(self.root/"home",self.project,self.root,Path("/usr/bin/python3"))
        observed=[]
        api=SimpleNamespace(open=lambda source:{"handle":"h"},observe=lambda *a,**kw:observed.append((a,kw)))
        bridge=Bridge(settings,api)
        try:
            events=[
                {"hook_event_name":"UserPromptSubmit","prompt":"Synthetic task"},
                {"hook_event_name":"PreToolUse","tool_use_id":"mcp","tool_name":"mcp__hermes_learning__context"},
                {"hook_event_name":"PreToolUse","tool_use_id":"edit","tool_name":"apply_patch"},
                {"hook_event_name":"Stop","last_assistant_message":"Synthetic task ended"},
            ]
            for event in events:
                value={**event,"session_id":"chat","turn_id":"turn","cwd":str(self.project),
                       "bridge_project":str(self.project),"bridge_host":"host","transcript_path":str(self.path)}
                identity=bridge.store.capture(value)
                merge_event(bridge.store,bridge.store.db.execute("SELECT * FROM events WHERE id=?",(identity,)).fetchone())
            self.write([{"type":"event_msg","payload":{"type":"item_completed","turn_id":"turn","item":item}} for item in [
                {"type":"McpToolCall","id":"mcp","status":"failed"},
                {"type":"FileChange","id":"edit","status":"completed"},
            ]])
            with patch.dict(os.environ,{"CODEX_HOME":str(self.root)}):
                bridge.retry_completed_inputs()
                bridge.store.set("last_input_retry",0)
                bridge.retry_completed_inputs()
            self.assertEqual(len(observed),1)
            self.assertEqual(observed[0][0][1]["status"],"completed")
            self.assertEqual({tool["call_id"]:tool["status"] for tool in observed[0][0][1]["tools"]},
                             {"mcp":"failed","edit":"completed"})
        finally:
            bridge.store.close()

    def test_mcp_terminal_supplement_preserves_already_admitted_content(self):
        from hermes_codex_learning.config import Settings
        from hermes_codex_learning.store import Store
        from hermes_codex_learning.host_evidence import supplement
        settings=Settings(self.root/"home",self.project,self.root,Path("/usr/bin/python3"))
        store=Store(settings.state)
        try:
            source={"host":"host","project":str(self.project),"chat":"chat","turn":"turn"}
            store.capture({"session_id":"chat","turn_id":"turn","cwd":str(self.project),
                           "bridge_host":"host","bridge_project":str(self.project),"transcript_path":str(self.path)})
            self.write([{"type":"event_msg","payload":{"type":"item_completed","turn_id":"turn",
                        "item":{"type":"McpToolCall","id":"mcp","status":"completed"}}}])
            content={"output":"Already admitted public evidence."}
            data={"source":source,"user":"task","tools":{"mcp":{"status":"unknown","result":content}},
                  "status":"incomplete","_ended_by":"Stop"}
            with patch.dict(os.environ,{"CODEX_HOME":str(self.root)}):
                result=supplement(store,data,settings=settings)
            self.assertEqual(result["tools"]["mcp"]["result"],content)
            self.assertEqual(result["status"],"completed")
        finally:
            store.close()

    def test_mcp_denial_and_file_change_are_terminal_without_importing_bodies(self):
        def row(item):
            return {"type":"event_msg","payload":{"type":"item_completed","turn_id":"turn","item":item}}
        self.write([
            row({"type":"McpToolCall","id":"mcp","status":"failed","error":{"message":"PRIVATE denial detail"}}),
            row({"type":"FileChange","id":"edit","status":"completed","stdout":"PRIVATE diff"}),
        ])
        result = read_turn(self.path,"chat","turn",str(self.project),sessions_root=self.sessions,include_task=False)
        self.assertEqual(result["commands"]["mcp"]["status"],"failed")
        self.assertEqual(result["commands"]["edit"]["status"],"completed")
        self.assertNotIn("PRIVATE",str(result))

    def indexed_turn(self, items, *, rollout=None, retry=False, large=True):
        from hermes_codex_learning.config import Settings
        from hermes_codex_learning.daemon import Bridge
        from hermes_codex_learning.normalize import merge_event
        from hermes_codex_learning.store import digest
        settings = Settings(self.root/"home", self.project, self.root, Path("/usr/bin/python3"))
        observed = []
        api = SimpleNamespace(open=lambda source: {"handle":"h"},
                              observe=lambda _, data, **kw: observed.append(data))
        bridge = Bridge(settings, api)
        self.addCleanup(bridge.store.close)
        self.write([{"padding": "x" * (4096 if large else 1)},
                    {"type":"event_msg", "payload":{"type":"item_completed", "turn_id":"turn",
                     "item":{"type":"CommandExecution", "id":"late", "status":"completed", "exit_code":0}}}])
        with sqlite3.connect(self.root/"state_5.sqlite") as state:
            state.execute("CREATE TABLE threads(id,rollout_path,originator,source)")
            state.execute("INSERT INTO threads VALUES ('chat',?,'Codex Desktop','vscode')", (str(rollout or self.path),))
        state.close()
        with sqlite3.connect(self.root/"thread_history_1.sqlite") as history:
            history.execute("CREATE TABLE thread_items(thread_id,turn_id,item_id,item_type,item_json,completed_at_ms)")
            for cc, tt, identifier, code in items:
                item = {"type":"commandExecution", "id":identifier, "exitCode":code,
                        "status":"failed" if code else "completed", "aggregatedOutput":"PRIVATE history"}
                history.execute("INSERT INTO thread_items VALUES (?,?,?,'commandExecution',?,1000)",
                                (cc,tt,identifier,json.dumps(item)))
        history.close()
        events = [{"hook_event_name":"UserPromptSubmit", "prompt":"Synthetic task"}]
        for call in ("early", "late"):
            tool = {"tool_name":"Bash", "tool_use_id":call, "tool_input":{"command":"python3 -m unittest"}}
            events += [{**tool,"hook_event_name":"PreToolUse"},
                       {**tool,"hook_event_name":"PostToolUse","tool_response":"retained output"}]
        events.append({"hook_event_name":"Stop","last_assistant_message":"Done"})
        for event in events:
            eid = bridge.store.capture({**event,"session_id":"chat","turn_id":"turn","cwd":str(self.project),
                 "bridge_host":"host","bridge_project":str(self.project),"transcript_path":str(self.path)})
            data = merge_event(bridge.store,bridge.store.db.execute("SELECT * FROM events WHERE id=?",(eid,)).fetchone())
        with patch.dict(os.environ,{"CODEX_HOME":str(self.root)}), patch("hermes_codex_learning.host_evidence.LIMIT", 1024):
            bridge.observe_turn(data,eid,retrying_input=retry)
        key = digest(["chat","turn"])
        row = bridge.store.db.execute("SELECT payload FROM turns WHERE id=?", (key,)).fetchone()
        self.assertNotIn("PRIVATE", row[0])
        return json.loads(row[0]), observed

    def test_large_turn_recovers_early_exit_without_overwriting_direct_evidence(self):
        result, observed = self.indexed_turn([("chat","turn","early",1), ("chat","turn","late",1)])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(observed), 1)
        early = result["tools"]["early"]
        self.assertEqual((early["status"], early["status_source"]), ("failed","host_history"))
        self.assertEqual(early["result"]["exit_code"], 1)
        self.assertEqual(early["result"]["output"], "retained output")
        self.assertEqual(result["tools"]["late"]["result"]["exit_code"], 0)

    def test_indexed_exit_keeps_test_provenance(self):
        from hermes_codex_learning.feedback import _outcome_source, _test_outcome
        result, observed = self.indexed_turn([("chat","turn","early",0)])
        self.assertEqual(len(observed), 1)
        early = result["tools"]["early"]
        self.assertEqual(_test_outcome(early,None,"Codex App"), "completed")
        self.assertEqual(_outcome_source(early,None), "host_history")
        self.assertEqual(_outcome_source(result["tools"]["late"],None), "host_transcript")

    def test_missing_history_preserves_unresolved_evidence(self):
        with patch("hermes_codex_learning.capture_health.host_history", side_effect=sqlite3.OperationalError):
            result, observed = self.indexed_turn([("chat","turn","early",0)])
        self.assertEqual((result["status"], observed), ("incomplete", []))
        self.assertEqual(result["tools"]["late"]["status"], "completed")

    def test_history_rejects_other_chat_turn_tool_and_boolean_exit(self):
        result, observed = self.indexed_turn([("other","turn","early",0),("chat","other","early",0),
                                               ("chat","turn","different",0),("chat","turn","early",True)])
        self.assertEqual((result["status"], observed), ("incomplete", []))

    def test_history_requires_matching_rollout(self):
        result, observed = self.indexed_turn([("chat","turn","early",0)],rollout=self.sessions/"other.jsonl")
        self.assertEqual((result["status"], observed), ("incomplete", []))

    def test_no_history_lookup_for_untruncated_turn(self):
        result, observed = self.indexed_turn([("chat","turn","early",0)],large=False)
        self.assertEqual((result["status"], observed), ("incomplete", []))

    def test_upgrade_does_not_reopen_old_incomplete_turns_via_history(self):
        result, observed = self.indexed_turn([("chat","turn","early",0)],retry=True)
        self.assertEqual((result["status"], observed), ("incomplete", []))

    def test_failed_apply_patch_and_builtin_function_output_settle_without_post_hook(self):
        from hermes_codex_learning.config import Settings
        from hermes_codex_learning.daemon import Bridge
        from hermes_codex_learning.normalize import merge_event
        settings = Settings(self.root / "home", self.project, self.root, Path("/usr/bin/python3"))
        observed = []
        api = SimpleNamespace(open=lambda source: {"handle": "h"}, observe=lambda *a, **kw: observed.append((a, kw)))
        bridge = Bridge(settings, api)
        try:
            for event in [
                {"hook_event_name": "UserPromptSubmit", "prompt": "Patch and inspect"},
                {"hook_event_name": "PreToolUse", "tool_use_id": "bad-patch", "tool_name": "apply_patch"},
                {"hook_event_name": "PreToolUse", "tool_use_id": "img", "tool_name": "view_image"},
                {"hook_event_name": "Stop", "last_assistant_message": "Done"},
            ]:
                value = {**event, "session_id": "chat", "turn_id": "turn", "cwd": str(self.project),
                         "bridge_project": str(self.project), "bridge_host": "host", "transcript_path": str(self.path)}
                identity = bridge.store.capture(value)
                merge_event(bridge.store, bridge.store.db.execute("SELECT * FROM events WHERE id=?", (identity,)).fetchone())
            meta = {"internal_chat_message_metadata_passthrough": {"turn_id": "turn"}}
            self.write([
                {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "apply_patch", "call_id": "bad-patch", "status": "completed", **meta}},
                {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "bad-patch", "output": "apply_patch verification failed: SECRET context mismatch", **meta}},
                {"type": "response_item", "payload": {"type": "function_call", "name": "view_image", "call_id": "img", "status": "completed", **meta}},
                {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "img", "output": [{"type": "input_image"}], **meta}},
            ])
            with patch.dict(os.environ, {"CODEX_HOME": str(self.root)}):
                bridge.retry_completed_inputs()
            self.assertEqual(len(observed), 1)
            self.assertEqual(observed[0][0][1]["status"], "completed")
            self.assertEqual({tool["call_id"]: tool["status"] for tool in observed[0][0][1]["tools"]},
                             {"bad-patch": "failed", "img": "completed"})
            self.assertNotIn("SECRET", json.dumps(observed))
        finally:
            bridge.store.close()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.path = self.sessions / "thread.jsonl"
        self.project = self.root / "project"
        self.project.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def write(self, rows, *, cli_version="0.167.0"):
        header = {"type": "session_meta", "payload": {"id": "chat", "cwd": str(self.project), "cli_version": cli_version}}
        self.path.write_text("\n".join(json.dumps(row) for row in [header, *rows]) + "\n")

    def test_host_version_change_retains_structurally_compatible_exit_receipts(self):
        rows = [{"type": "event_msg", "payload": {"type": "item_completed", "turn_id": turn,
                 "item": {"type": "CommandExecution", "id": name, "status": status, "exit_code": exit_code}}}
                for turn, name, status, exit_code in [
                    ("turn", "ok", "completed", 0), ("turn", "search", "failed", 1),
                    ("other", "unrelated", "failed", 2),
                ]]
        for version in ("0.169.0-alpha.11.1", "0.203.0"):
            with self.subTest(version=version):
                self.write(rows, cli_version=version)
                facts = read_turn(self.path, "chat", "turn", str(self.project),
                                  sessions_root=self.sessions, include_task=False)
                self.assertEqual({name: result["exit_code"] for name, result in facts["commands"].items()},
                                 {"ok": 0, "search": 1})

    def test_unknown_record_shapes_leave_compatible_receipts_readable(self):
        def receipt(item):
            return {"type": "event_msg", "payload": {"type": "item_completed", "turn_id": "turn", "item": item}}

        self.write([
            {"type": "new_event", "payload": ["new", "format"]},
            receipt(["different item encoding"]),
            receipt({"type": "CommandExecution", "id": ["different identifier"], "status": "completed", "exit_code": 0}),
            receipt({"type": "CommandExecution", "id": "actual-call", "status": "failed", "exit_code": 1}),
        ], cli_version="0.203.0")
        facts = read_turn(self.path, "chat", "turn", str(self.project), sessions_root=self.sessions,
                          include_task=False)
        self.assertEqual({name: result["exit_code"] for name, result in facts["commands"].items()},
                         {"actual-call": 1})

    def test_late_host_evidence_reviews_finished_turn_while_next_turn_runs(self):
        from hermes_codex_learning.capture import hook
        from hermes_codex_learning.config import Settings
        from hermes_codex_learning.daemon import Bridge

        settings = Settings(self.root / "home", self.project, self.root, Path("/usr/bin/python3"),
                            idle_seconds=0, idle_interval=0)
        observed, flushes = [], []

        def observe(handle, body, **kwargs):
            observed.append(body)
            return {"revision": len(observed)}

        api = SimpleNamespace(open=lambda source: {"handle": source["chat"]}, observe=observe,
                              maintenance=lambda **kwargs: flushes.append(kwargs) or {"intent": "fixture"})
        bridge = Bridge(settings, api)
        scope = {"session_id": "chat", "cwd": str(self.project), "transcript_path": str(self.path)}
        self.path.write_text("{}\n")  # The host has not yet published a valid header.
        try:
            with patch.dict(os.environ, {"CODEX_HOME": str(self.root)}):
                for kind, fields in [
                    ("UserPromptSubmit", {"prompt": "Inspect the local build", "turn_id": "old"}),
                    ("PostToolUse", {"tool_name": "Bash", "tool_use_id": "verify", "tool_response": "plain output",
                                     "turn_id": "old"}),
                    ("PostToolUse", {"tool_name": "Bash", "tool_use_id": "check", "tool_response": "plain output",
                                     "turn_id": "old"}),
                    ("Stop", {"last_assistant_message": "The inspection is complete", "turn_id": "old"}),
                    ("UserPromptSubmit", {"prompt": "Research the next part", "turn_id": "new"}),
                ]:
                    hook({**scope, "hook_event_name": kind, **fields}, settings)
                bridge.ingest()
                self.assertFalse(observed)
                def receipt(name, status, code):
                    return {"type": "event_msg", "payload": {"type": "item_completed", "turn_id": "old",
                            "item": {"type": "CommandExecution", "id": name, "status": status, "exit_code": code}}}

                failed = receipt("verify", "failed", 1)
                self.write([failed], cli_version="0.169.0-alpha.11.1")
                bridge.retry_completed_inputs()
                bridge.idle_reviews()
                self.assertFalse(observed)
                self.assertFalse(flushes)
                with self.path.open("a") as transcript:
                    transcript.write(json.dumps(receipt("check", "completed", 0)) + "\n")
                with patch("hermes_codex_learning.daemon.time.time", return_value=bridge.store.get("last_input_retry") + 31):
                    bridge.retry_completed_inputs()
                bridge.idle_reviews()
                bridge.idle_reviews()
            self.assertEqual([r["source"]["turn"] for r in observed], ["old"])
            self.assertEqual({t["call_id"]: (t["status"], t["result"]["exit_code"]) for t in observed[0]["tools"]},
                             {"verify": ("failed", 1), "check": ("completed", 0)})
            self.assertNotIn("host_transcript_input_unavailable", observed[0]["coverage"])
            self.assertEqual(flushes, [{"handle": "chat", "idle_flush": True}])
            self.assertTrue(bridge.has_active_turns())
        finally:
            bridge.store.close()

    def test_standalone_recovers_missing_stop_after_timeout_once(self):
        import time
        from functools import partial

        from hermes_codex_learning.capture import hook
        from hermes_codex_learning.config import Settings
        from hermes_codex_learning.daemon import Bridge
        from hermes_codex_learning.host_evidence import recover_completions
        from hermes_codex_learning.normalize import CODEX_COMPLETION

        settings = Settings(self.root / "home", self.project, self.root, Path("/usr/bin/python3"))
        observed = []

        def observe(handle, body, **kwargs):
            observed.append(body)
            return {"revision": len(observed)}

        bridge = Bridge(settings, SimpleNamespace(open=lambda source: {"handle": source["chat"]}, observe=observe))
        self.addCleanup(bridge.store.close)
        common = {"session_id": "chat", "turn_id": "turn", "cwd": str(self.project), "transcript_path": str(self.path)}
        terminal = {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "another-turn",
                                                    "last_agent_message": "Unrelated task ended"}}
        self.write([terminal])
        with patch("hermes_codex_learning.host_evidence.read_turn", partial(read_turn, sessions_root=self.sessions)):
            hook({**common, "hook_event_name": "UserPromptSubmit", "prompt": "Run the tests"}, settings)
            hook({**common, "hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_use_id": "test",
                  "tool_input": {"command": "pytest"}, "tool_response": "Raw test output"}, settings)
            bridge.ingest()
            self.assertFalse(observed)
            overdue = time.time() + settings.active_turn_timeout_seconds + 5
            with patch("time.time", return_value=overdue):
                self.assertEqual(bridge.reap_stale_turns(), 1)
                recover_completions(settings, bridge.store)
            self.assertFalse(bridge.store.pending())

            self.write([terminal, {"type": "event_msg", "payload": {"type": "item_completed", "turn_id": "turn",
                        "item": {"type": "CommandExecution", "id": "test", "status": "completed", "exit_code": 0}}},
                        {**terminal, "payload": {**terminal["payload"], "turn_id": "turn", "last_agent_message": "Tests passed"}}])
            with patch("time.time", return_value=overdue + 20):
                recover_completions(settings, bridge.store)
                recover_completions(settings, bridge.store)
            self.assertEqual([json.loads(row["payload"])["hook_event_name"] for row in bridge.store.pending()],
                             [CODEX_COMPLETION])
            bridge.ingest()
            hook({**common, "hook_event_name": "Stop", "last_assistant_message": "Tests passed"}, settings)
            bridge.ingest()

        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]["assistant"], "Tests passed")
        self.assertEqual(observed[0]["tools"][0]["result"]["exit_code"], 0)

    def test_reads_only_bound_turn_task_and_actual_command_exit(self):
        item = {"type": "FunctionCallOutput", "id": "input-item", "namespace": "codex_app", "name": "send_message_to_thread",
                "output": {"text": "<codex_delegation><source_thread_id>parent</source_thread_id><input>synthetic task</input></codex_delegation>", "truncated": False}}
        def row(turn, item):
            return {"type": "event_msg", "payload": {"type": "item_completed", "turn_id": turn, "item": item}}
        self.write([row("old", {**item, "id": "older"}), row("turn", item),
                    row("turn", {"type": "AgentMessage", "content": "NOTICE-MUST-NOT-ENTER"}),
                    row("turn", {"type": "Reasoning", "raw_content": "REASONING-MUST-NOT-ENTER"}),
                    row("turn", {"type": "CommandExecution", "id": "tool", "status": "failed", "exit_code": 2})])
        result = read_turn(self.path, "chat", "turn", str(self.project), sessions_root=self.sessions)
        self.assertEqual(result["input"]["prompt"], "synthetic task")
        self.assertEqual(result["commands"]["tool"]["exit_code"], 2)
        self.assertNotIn("MUST-NOT-ENTER", str(result))
        metadata = read_turn(self.path, 'chat', 'turn', str(self.project), sessions_root=self.sessions,
                             include_task=False)
        self.assertIsNone(metadata['input'])
        self.assertEqual(metadata['commands']['tool']['exit_code'], 2)
        self.assertNotIn('synthetic task', str(metadata))

    def test_rejects_foreign_session_and_workspace(self):
        self.write([])
        for chat, project in [("other", self.project), ("chat", self.root / "other")]:
            with self.assertRaises(ValueError):
                read_turn(self.path, chat, "turn", str(project), sessions_root=self.sessions)

    def test_symlink_cannot_redirect_the_transcript(self):
        self.write([])
        link = self.sessions / "link.jsonl"
        link.symlink_to(self.path)
        with self.assertRaises(ValueError):
            read_turn(link, "chat", "turn", str(self.project), sessions_root=self.sessions)

    def test_partial_trailing_record_does_not_import_partial_content(self):
        self.write([])
        with self.path.open("a") as stream:
            stream.write('{"type":"response_item"')
        self.assertIsNone(read_turn(self.path, "chat", "turn", str(self.project), sessions_root=self.sessions)["input"])

    def test_bounded_tail_skips_an_old_record_split_inside_a_utf8_character(self):
        self.write([])
        prefix = self.path.read_bytes()
        old = (json.dumps({"type": "old", "payload": {"text": "结束"}}, ensure_ascii=False) + "\n").encode()
        terminal = {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn",
                                                    "last_agent_message": "Done"}}
        data = prefix + old + (json.dumps(terminal) + "\n").encode()
        split = len(prefix) + old.index("结".encode()) + 1
        self.path.write_bytes(data)
        with patch("hermes_codex_learning.host_evidence.LIMIT", len(data) - split):
            result = read_turn(self.path, "chat", "turn", str(self.project), sessions_root=self.sessions,
                               include_task=False, completion_only=True)
        self.assertEqual(result["message"], "Done")
