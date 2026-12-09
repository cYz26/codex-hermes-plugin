import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from hermes_codex_learning.config import Settings
from hermes_codex_learning.normalize import merge_event
from hermes_codex_learning.shared_learning import capture_native, chat_id, enqueue, receipt
from hermes_codex_learning.store import Store, digest


class SharedTransportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.root / "one"
        self.project.mkdir()
        self.settings = Settings(self.root / "owner", self.project, self.root, Path(sys.executable),
                                 capture_scope="global", checked_publication=True,
                                 shared_profile=self.root / "client", shared_client_id="a" * 48)
        self.store = Store(self.settings.state)
        self.addCleanup(self.store.close)
        self.identity = {"session": "conversation-1", "turn": "turn-1", "surface": "gui"}

    def capture(self, kind, **body):
        return capture_native(self.settings, self.store, str(self.project), {**self.identity, **body, "kind": kind})

    def test_hermes_contribution_preserves_executor_and_exact_background_exit(self):
        self.assertEqual(self.capture("finished", text="out of order")["state"], "awaiting_prompt")
        first = self.capture("prompt", text="Run the regression tests")
        self.assertEqual(self.capture("prompt", text="Run the regression tests"), first)
        self.capture("tool_start", tool="terminal", call="run", args={"command": "python3 -m unittest"})
        self.capture("tool_end", tool="terminal", call="run",
                     result={"session_id":"process-id","exit_code":None,"status":"yielded_to_background"})
        self.capture("finished", text="Waiting for the process")
        rows = self.store.pending()
        for row in rows:
            data = merge_event(self.store, row)
        self.assertEqual(data["source"]["executor"], "Hermes")
        self.assertEqual(data["tools"]["run"]["status"], "running")
        self.assertEqual(data["coverage"], ["background_exit_pending"])
        self.capture("tool_end", tool="process", call="poll", args={"action":"poll","session_id":"process-id"},
                     result={"session_id":"process-id","exit_code":1})
        data = merge_event(self.store, self.store.pending()[-1])
        self.assertEqual(list(data["tools"]), ["run"])
        self.assertEqual(data["tools"]["run"]["status"], "failed")
        self.assertEqual(data["source"]["chat"], chat_id(self.settings, "conversation-1"))

    def test_request_retry_is_idempotent_and_cross_project_receipt_is_empty(self):
        request = {"operation": "memory", "request_id": "stable-id", "surface": "cli",
                   "args": {"action": "add", "content": "A durable workspace fact."}}
        one = enqueue(self.store, str(self.project), request)
        self.assertEqual(one, enqueue(self.store, str(self.project), request))
        self.assertEqual(receipt(self.store, str(self.root / "two"), "stable-id")["state"], "unknown")
        with self.assertRaises(ValueError):
            enqueue(self.store, str(self.project), {**request, "args": {"action": "remove"}})

    def test_receipt_encoding_preserves_outcomes_and_drains_subsequent_writes(self):
        from hermes_codex_learning.shared_learning import drain

        bridge = Mock(settings=self.settings, store=self.store)
        project = str(self.project)
        for request_id in ("bad-detail", "native-error", "next-write"):
            enqueue(self.store, project, {"operation": "memory", "request_id": request_id, "surface": "cli"})
        results = [("applied", {"unencodable": object()}), ("failed", {"error": "stale entry"}),
                   ("applied", {"details": {1: [{"password": "private"}], "source": "fixture"}})]
        with patch("hermes_codex_learning.shared_storage.apply_write", side_effect=results) as apply:
            drain(bridge)
            drain(bridge)
        self.assertEqual(apply.call_count, 3)
        first = receipt(self.store, project, "bad-detail")
        self.assertEqual((first["state"], first["result"]), ("applied", {"receipt_error": "native_result_unavailable"}))
        failed = receipt(self.store, project, "native-error")
        self.assertEqual((failed["state"], failed["result"]), ("failed", {"error": "stale entry"}))
        self.assertEqual(receipt(self.store, project, "next-write")["result"]["details"],
                         {"1": [{"password": "[REDACTED]"}], "source": "fixture"})

    def test_no_project_no_automatic_learning(self):
        value = capture_native(self.settings, self.store, None, {**self.identity, "kind": "prompt", "text": "Private text"})
        self.assertEqual(value["state"], "withheld")
        self.assertFalse(self.store.pending())

    def test_codex_completed_transcript_recovers_missing_hook_without_guessing_tool_exit(self):
        from hermes_codex_learning.host_evidence import recover_completions, supplement
        from hermes_codex_learning.normalize import CODEX_COMPLETION
        import time

        profile = self.settings.shared_profile
        profile.mkdir()
        (profile / "shared-learning-client.json").touch()
        codex = self.root / "codex"
        transcript = codex / "sessions" / "rollout.jsonl"
        transcript.parent.mkdir(parents=True)
        project = str(self.project)
        records = [
            {"type":"session_meta", "payload":{"id":"chat", "cwd":project}},
            {"type":"event_msg", "payload":{"type":"task_complete", "turn_id":"different-turn", "last_agent_message":"Unrelated"}},
            {"type":"event_msg", "payload":{"type":"item_completed", "turn_id":"run", "item":{
                "id":"test", "type":"CommandExecution", "status":"completed", "exit_code":0}}},
        ]
        def write_native_records():
            transcript.write_text("".join(json.dumps(item) + "\n" for item in records))
        write_native_records()
        base = {"cwd":project,"bridge_project":project,"bridge_host":"h","session_id":"chat","turn_id":"run",
                "transcript_path":str(transcript)}
        prompt = self.store.capture({**base,"hook_event_name":"UserPromptSubmit","prompt":"Run the project tests"})
        end = self.store.capture({**base,"hook_event_name":"PostToolUse","tool_name":"Bash","tool_use_id":"test",
                                  "tool_response":"output without an exit field","tool_input":{"command":"python3 -m unittest"}})
        for item in self.store.pending():
            merge_event(self.store,item)
        initial = time.time()
        with patch.dict(os.environ, {"CODEX_HOME":str(codex)}), patch("time.time", return_value=initial + 25):
            recover_completions(self.settings,self.store)
        self.assertEqual([item["id"] for item in self.store.pending()], [prompt,end])
        records.append({"type":"event_msg", "payload":{"type":"task_complete", "turn_id":"run", "last_agent_message":"Tests ran."}})
        write_native_records()
        with patch.dict(os.environ, {"CODEX_HOME":str(codex)}), patch("time.time", return_value=initial + 50):
            recover_completions(self.settings,self.store)
            raw = self.store.pending()[-1]
            data = merge_event(self.store,raw)
            enriched = supplement(self.store,data)
        self.assertEqual(enriched["_ended_by"],CODEX_COMPLETION)
        self.assertEqual(data["status"],"incomplete")
        self.assertEqual(enriched["status"],"completed")
        self.assertEqual(enriched["tools"]["test"]["result"]["exit_code"],0)

    def test_trusted_enterprise_shared_learning_enforces_boundary_and_scrubs_writes(self):
        from dataclasses import replace
        from hermes_codex_learning.enterprise import boundary
        from hermes_codex_learning.shared_learning import status
        from hermes_codex_learning.shared_storage import _memory_boundary_key, _visible_entries
        from test_enterprise_policy import enterprise_fixture

        policy, model_config = enterprise_fixture(self.root)
        enterprise_settings = replace(self.settings, data_policy=policy)
        approved = boundary(policy)
        self.assertIsNotNone(approved)

        with self.assertRaisesRegex(PermissionError, "restricted"):
            enqueue(self.store, str(self.project), {
                "operation": "memory", "request_id": "cookie-write", "surface": "cli",
                "args": {"action": "add", "content": "Cookie: session=secret-value"},
            }, settings=enterprise_settings)

        accepted = enqueue(self.store, str(self.project), {
            "operation": "memory", "request_id": "ok-write", "surface": "cli",
            "args": {"action": "add", "content": "Internal build uses make check."},
        }, settings=enterprise_settings)
        self.assertEqual(accepted["state"], "queued")

        self.store.set("publications-v1", {
            "learned-enterprise-ops": {
                "artifact": {"version": "v-ent"},
                "check": {"audience": "enterprise", "boundary_id": approved["id"]},
            }
        })
        visible_status = status(self.store, str(self.project), settings=enterprise_settings)
        self.assertEqual(visible_status["published"],
                         [{"name": "learned-enterprise-ops", "version": "v-ent", "audience": "enterprise"}])

        entry = "Internal build uses make check."
        self.store.set("shared-enterprise-memory-boundaries", {
            _memory_boundary_key(str(self.project), "memory", digest(entry)): approved["id"],
        })
        self.assertEqual(_visible_entries(enterprise_settings, self.store, str(self.project), "memory", [entry]), [entry])

        # Switching to non-enterprise mode hides enterprise-scoped shared memories without deleting them.
        public_settings = replace(enterprise_settings, data_policy={"enabled": True, "workflow_projection": True})
        self.assertEqual(_visible_entries(public_settings, self.store, str(self.project), "memory", [entry]), [])

        # Tampering with model_config invalidates the enterprise boundary and blocks new shared writes and reads.
        model_config.write_text("model: changed\n")
        self.assertEqual(_visible_entries(enterprise_settings, self.store, str(self.project), "memory", [entry]), [])
        self.assertEqual(status(self.store, str(self.project), settings=enterprise_settings)["published"], [])
        with self.assertRaisesRegex(PermissionError, "Enterprise learning boundary"):
            enqueue(self.store, str(self.project), {
                "operation": "memory", "request_id": "blocked-write", "surface": "cli",
                "args": {"action": "add", "content": "Another note."},
            }, settings=enterprise_settings)


@unittest.skipUnless(os.getenv("HERMES_LEARNING_NATIVE_SOURCE"), "requires the patched native test runtime")
class SharedNativeStoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = os.environ["HERMES_LEARNING_NATIVE_SOURCE"]
        sys.path.insert(0, source)
        try:
            from agent.shared_learning_scope import Scope
        except ImportError as exc:
            sys.path.remove(source)
            raise unittest.SkipTest("native runtime does not include the shared protocol") from exc
        cls.addClassCleanup(sys.path.remove, source)

    def setUp(self):
        from hermes_constants import set_hermes_home_override, reset_hermes_home_override
        from hermes_codex_learning.daemon import Bridge
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.owner = self.root / "owner"
        self.owner.mkdir()
        self.a = str(self.root / "one")
        self.b = str(self.root / "two")
        for path in (self.a, self.b):
            Path(path).mkdir()
        token = set_hermes_home_override(self.owner)
        self.addCleanup(reset_hermes_home_override, token)
        config = Settings(self.owner, Path(self.a), Path(os.environ["HERMES_LEARNING_NATIVE_SOURCE"]),
                          Path(sys.executable), capture_scope="global", checked_publication=True,
                          shared_profile=self.root / "client", shared_client_id="a" * 48)
        api = Mock()
        api.read.return_value = {"memories": {}, "skills": []}
        self.bridge = Bridge(config, api)
        self.addCleanup(self.bridge.store.close)
        self.addCleanup(self.bridge.memory_compactions.close)
        self.bridge.ready.set()

    def view(self, project):
        return self.bridge.rpc("context", {"cwd": project} if project else {})

    def write(self, project, operation, args, base=None):
        from hermes_codex_learning.shared_storage import apply_write
        return apply_write(self.bridge, project, {"operation": operation, "args": args, "base": base})

    def test_independent_memory_store_user_approval_and_stale_write(self):
        a_initial = self.view(self.a)["memory_versions"]["memory"]
        b_initial = self.view(self.b)["memory_versions"]["memory"]
        self.assertEqual(a_initial, b_initial)
        applied, _ = self.write(self.a, "memory", {"action":"add", "content":"Project one uses fixture cobalt."}, a_initial)
        self.assertEqual(applied, "applied")
        self.assertIn("fixture cobalt", self.view(self.a)["memories"]["MEMORY.md"])
        self.assertNotIn("MEMORY.md", self.view(self.b)["memories"])
        self.assertEqual(self.write(self.a, "memory", {"action":"add", "content":"Stale change."}, a_initial)[0], "conflict")
        base = self.view(None)["memory_versions"]["user"]
        state, staged = self.write(self.a, "memory", {"target":"user","action":"add","content":"Prefer short progress updates."}, base)
        self.assertEqual(state, "pending_review")
        self.assertNotIn("USER.md", self.view(None)["memories"])
        from hermes_codex_learning.shared_storage import read
        item, = read(self.bridge, self.bridge.store, "pending", self.a, {"subsystem":"memory"})["records"]
        self.assertEqual(staged["pending_id"], item["id"])
        params = {"subsystem":"memory","decision":"approve","id":item["id"],"revision":item["revision"]}
        self.assertEqual(self.write(self.b, "decide", params)[0], "conflict")
        self.assertEqual(self.write(self.a, "decide", params)[0], "applied")
        self.assertIn("short progress", self.view(self.b)["memories"]["USER.md"])
        self.assertNotIn("MEMORY.md", self.view(None)["memories"])

    def test_standalone_scoped_owner_applies_only_the_queued_decision(self):
        from dataclasses import replace
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import read

        self.bridge.settings = replace(self.bridge.settings, shared_profile=None, shared_client_id=None,
                                       scoped_storage=True)
        for project, content in ((self.a, "Prefer dated handoff notes."), (self.b, "Prefer short status updates.")):
            state, _ = self.write(project, "memory", {"target": "user", "action": "add", "content": content},
                                  digest([]))
            self.assertEqual(state, "pending_review")
        pending, = read(self.bridge, self.bridge.store, "pending", self.a, {"subsystem": "memory"})["records"]
        params = {"subsystem": "memory", "decision": "approve", "id": pending["id"],
                  "revision": pending["revision"]}
        enqueue(self.bridge.store, self.a, {"request_id": "decision-one", "surface": "codex_approval",
                                           "operation": "decide", "args": params},
                executor="Codex App", settings=self.bridge.settings)

        drain(self.bridge)

        self.assertEqual(receipt(self.bridge.store, self.a, "decision-one")["state"], "applied")
        self.assertIn("dated handoff", self.view(self.a)["memories"]["USER.md"])
        remaining = read(self.bridge, self.bridge.store, "pending", self.b, {"subsystem": "memory"})["records"]
        self.assertEqual(len(remaining), 1)
        self.assertNotIn("short status", self.view(self.b)["memories"]["USER.md"])

    def test_memory_discussion_survives_decision_and_uses_only_the_selected_change(self):
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import native_scope
        from tools import write_approval as native

        bridge = self.bridge
        self.addCleanup(bridge.memory_responder.close)
        offer = {"action": "batch", "target": "memory", "operations": [
            {"action": "add", "content": "Project builds locally."},
            {"action": "add", "content": "Use the portrait test fixture."},
        ]}
        with native_scope(bridge.settings, self.a):
            proposal = native.stage_write(native.MEMORY, offer, summary="Fixture proposal", origin="background_review")
        def listing(project=self.a):
            return bridge.rpc("pending_reviews", {"cwd": project, "include_discussion": True})

        card, = listing()["proposals"]
        self.assertTrue(all(op["can_comment"] for op in card["operations"]))
        request = {"cwd": self.a, "id": proposal["id"], "revision": card["revision"], "operation": 1,
                   "comment": "这条能具体一点吗？", "request_id": "question-1"}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary",
                   side_effect=[{"answer": "可以说明具体尺寸。"}, {"answer": "建议写明测试宽度。"}]) as model:
            initial = bridge.rpc("memory_review_comment", request)
            bridge.memory_responder.future.result(timeout=5)
            self.assertEqual(bridge.rpc("memory_review_comment", request)["message_id"], initial["message_id"])
            with self.assertRaisesRegex(ValueError, "同一请求"):
                bridge.rpc("memory_review_comment", {**request, "comment": "不同的内容"})
            for wrong in ({"cwd": self.b}, {"revision": "0" * 64}, {"operation": 2}):
                with self.assertRaises(ValueError):
                    bridge.rpc("memory_review_comment", {**request, **wrong})
            bridge.rpc("memory_review_comment", {**request, "comment": "应该补哪项？", "request_id": "question-2"})
            bridge.memory_responder.future.result(timeout=5)
        self.assertEqual(model.call_count, 2)
        envelope = model.call_args.args[1]
        self.assertEqual(envelope["change"], {"action": "add", "before": "", "after": offer["operations"][1]["content"]})
        self.assertEqual(envelope["conversation"], [{"operator": request["comment"], "answer": "可以说明具体尺寸。"}])
        self.assertNotIn("MEMORY.md", self.view(self.a)["memories"])
        self.assertEqual(listing()["decisions"], [])
        self.assertEqual(listing(self.b)["proposals"], [])
        discussion = listing()["proposals"][0]["discussion"]
        self.assertEqual([(item["operation"], item["state"]) for item in discussion], [(1, "answered"), (1, "answered")])

        decision = {key: request[key] for key in ("cwd", "id", "revision")}
        bridge.rpc("shared_approval_decision", {**decision, "decision": "approve", "wait": False})
        drain(bridge)
        final = listing()
        self.assertEqual(final["proposals"], [])
        self.assertEqual(final["decisions"][0]["discussion"], discussion)
        self.assertIn("Use the portrait test fixture.", self.view(self.a)["memories"]["MEMORY.md"])

    def stage_item_batch(self, project, operations):
        from contextlib import nullcontext
        from hermes_codex_learning.shared_storage import native_scope
        from tools import write_approval as native

        scope = native_scope(self.bridge.settings, project) if self.bridge.settings.uses_scoped_storage else nullcontext()
        with scope:
            item = native.stage_write(native.MEMORY, {"action": "batch", "target": "memory", "operations": operations},
                                      summary="fixture", origin="background_review")
        self.bridge.store.notice({"id": "fixture:" + item["id"], "kind": "review.finished", "project": project,
                                  "staged": [{"tool": "memory", "result": {"pending_id": item["id"]}}]})
        return item

    def test_approve_one_memory_item_leaves_the_remaining_diffs_and_discussions_pending(self):
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import memory_path

        bridge, project = self.bridge, self.a
        old = "旧规则等待复核。"
        selected, other = "首页顶栏使用固定宽度。", "其他预览条件等待复核。"
        path = memory_path(bridge.settings, project, "memory")
        path.parent.mkdir(parents=True)
        path.write_text(old)
        item = self.stage_item_batch(project, [{"action": "remove", "matched_entry": old, "old_text": old},
                                               {"action": "add", "content": selected}, {"action": "add", "content": other}])
        revision = digest(item)
        for index, comment in enumerate(("删除项意见", "顶栏意见", "其他事项意见")):
            with bridge.store.db:
                bridge.store.db.execute("INSERT INTO memory_feedback(id,project,proposal,revision,operation,comment,state,due,created) "
                                        "VALUES (?,?,?,?,?,?,'answered',0,0)",
                                        (digest(comment), project, item["id"], revision, index, comment))
        request = {"cwd": project, "id": item["id"], "revision": revision, "operation": 1, "decision": "approve", "wait": False}
        queued = bridge.rpc("shared_approval_decision", request)
        self.assertEqual(queued["state"], "queued")
        self.assertEqual(path.read_text(), old)
        drain(bridge)
        applied = bridge.rpc("shared_approval_decision", request)
        self.assertEqual(applied["state"], "approved")
        self.assertEqual(applied["request_id"], queued["request_id"])
        self.assertEqual(applied["remaining_count"], 2)
        self.assertEqual(path.read_text(), old + "\n§\n" + selected)
        view = bridge.rpc("pending_reviews", {"cwd": project, "include_discussion": True})
        current, = view["proposals"]
        self.assertEqual(current["id"], item["id"])
        self.assertEqual(current["revision"], applied["remaining_revision"])
        self.assertNotEqual(current["revision"], revision)
        self.assertEqual([(row["action"], row["before"], row["after"]) for row in current["operations"]],
                         [("remove", old, ""), ("add", "", other)])
        self.assertEqual([(d["operation"], d["comment"]) for d in current["discussion"]],
                         [(0, "删除项意见"), (1, "其他事项意见")])
        self.assertEqual([entry["comment"] for entry in view["decisions"][0]["discussion"]], ["顶栏意见"])
        for action in ("approve", "reject"):
            with self.assertRaisesRegex(ValueError, "changed"):
                bridge.rpc("shared_approval_decision", {"cwd": project, "id": item["id"], "revision": revision,
                                                        "decision": action, "wait": False})

    def test_single_approval_checks_dependencies_and_recovers_after_the_memory_write(self):
        from hermes_codex_learning.shared_learning import drain, recover
        from hermes_codex_learning.shared_storage import memory_path

        bridge, project = self.bridge, self.a
        before, first, after = "预览宽 360 px。", "预览宽 390 px。", "预览宽 390 CSS px。"
        path = memory_path(bridge.settings, project, "memory")
        path.parent.mkdir(parents=True)
        path.write_text(before)
        item = self.stage_item_batch(project, [
            {"action": "patch", "old_text": before, "matched_entry": before, "content": first},
            {"action": "patch", "old_text": first, "matched_entry": first, "content": after},
        ])
        params = {"cwd": project, "id": item["id"], "revision": digest(item), "decision": "approve", "wait": False}
        proposal, = bridge.rpc("pending_reviews", {"cwd": project})["proposals"]
        self.assertEqual([op["can_approve_separately"] for op in proposal["operations"]], [True, False])
        with self.assertRaisesRegex(ValueError, "关联"):
            bridge.rpc("shared_approval_decision", {**params, "operation": 1})
        call = bridge.rpc("shared_approval_decision", {**params, "operation": 0})
        with patch("hermes_codex_learning.memory_partial.replace_pending", side_effect=OSError("fixture write interruption")):
            drain(bridge)
        self.assertEqual(path.read_text(), first)
        self.assertEqual(receipt(bridge.store, project, call["request_id"])["state"], "uncertain")
        with self.assertRaisesRegex(ValueError, "待核对"):
            bridge.rpc("shared_approval_decision", params)
        with patch("tools.memory_tool.apply_memory_pending") as replay:
            recover(bridge)
            replay.assert_not_called()
        self.assertEqual(path.read_text(), first)
        final = receipt(bridge.store, project, call["request_id"])
        self.assertEqual(final["state"], "applied")
        remainder, = bridge.rpc("pending_reviews", {"cwd": project})["proposals"]
        self.assertEqual(remainder["revision"], final["result"]["remaining_revision"])
        remaining, = remainder["operations"]
        self.assertEqual((remaining["before"], remaining["after"]), (first, after))
        close_out = bridge.rpc("shared_approval_decision", {**params, "revision": remainder["revision"]})
        drain(bridge)
        self.assertEqual(receipt(bridge.store, project, close_out["request_id"])["state"], "applied")
        self.assertEqual(path.read_text(), after)

    def test_single_approval_prepares_room_without_changing_the_original_batch(self):
        from hermes_codex_learning.approvals import memory_limits
        from hermes_codex_learning.knowledge import ENTRY_DELIMITER
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import memory_path

        bridge, project = self.bridge, self.a
        limit = memory_limits()["memory"]
        old, added = "Keep this entry until its own decision.", "B" * 68
        filler = "A" * (limit - 21 - len(old) - len(ENTRY_DELIMITER))
        before = ENTRY_DELIMITER.join([old, filler])
        path = memory_path(bridge.settings, project, "memory")
        path.parent.mkdir(parents=True)
        path.write_text(before)
        item = self.stage_item_batch(project, [{"action": "remove", "matched_entry": old, "old_text": old},
                                               {"action": "add", "content": added}])
        (card,) = bridge.rpc("pending_reviews", {"cwd": project})["proposals"]
        self.assertTrue(card["operations"][0]["can_approve_separately"])
        self.assertEqual(card["operations"][1]["approval_space_needed"], 50)
        params = {"cwd": project, "id": item["id"], "revision": card["revision"], "operation": 1,
                  "decision": "approve", "wait": False}
        shorter = "Keep the test fixture local."
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary",
                   return_value={"edits": [{"sources": [1], "text": shorter}]}) as model:
            result = bridge.rpc("shared_approval_decision", params)
            self.assertEqual(result["state"], "compaction_queued")
            self.assertEqual(path.read_text(), before)
            self.assertEqual(bridge.store.db.execute("SELECT count(*) FROM shared_writes").fetchone()[0], 0)
            bridge.memory_compactions.future.result(timeout=5)
            repeated = bridge.rpc("shared_approval_decision", params)
            self.assertEqual(repeated["compaction"]["id"], result["compaction"]["id"])
            self.assertEqual(repeated["compaction"]["state"], "ready")
        self.assertEqual(model.call_count, 1)
        self.assertTrue(model.called, [tuple(row) for row in bridge.store.db.execute("SELECT state,message FROM memory_compactions")])
        model_input = model.call_args.args[1]
        self.assertEqual(model_input["hard_limit"], limit - 71)
        self.assertEqual([entry["protected"] for entry in model_input["entries"]], [True, False])
        self.assertNotIn(added, json.dumps(model_input))
        current = {p["id"]: p for p in bridge.rpc("pending_reviews", {"cwd": project})["proposals"]}
        self.assertEqual(current[card["id"]]["revision"], card["revision"])
        draft = current[result["compaction"]["id"][:8]]
        self.assertEqual(draft["compaction_draft"], {"source_id": card["id"], "operation": 1})
        self.assertEqual(path.read_text(), before)
        bridge.rpc("shared_approval_decision", {"cwd": project, "id": draft["id"], "revision": draft["revision"],
                                               "decision": "approve", "wait": False})
        drain(bridge)
        self.assertEqual(path.read_text(), ENTRY_DELIMITER.join([old, shorter]))
        bridge.rpc("shared_approval_decision", params)
        drain(bridge)
        self.assertEqual(path.read_text(), ENTRY_DELIMITER.join([old, shorter, added]))
        (remaining,) = bridge.rpc("pending_reviews", {"cwd": project})["proposals"]
        self.assertEqual([(op["action"], op["before"]) for op in remaining["operations"]], [("remove", old)])

    def test_batch_capacity_preflight_and_retry_after_memory_shrinks(self):
        from hermes_codex_learning.approvals import memory_limits
        from hermes_codex_learning.knowledge import ENTRY_DELIMITER
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import memory_path

        bridge, project = self.bridge, self.a
        limit = memory_limits()["memory"]
        first, second, added = "A" * 50, "B" * 60, "D" * 68
        remainder = "C" * (limit - 8 - len(ENTRY_DELIMITER.join([first, second, ""])))
        before = ENTRY_DELIMITER.join([first, second, remainder])
        shortened = before[:-30]
        path = memory_path(bridge.settings, project, "memory")
        path.parent.mkdir(parents=True)
        path.write_text(before)
        item = self.stage_item_batch(project, [
            {"action": "patch", "matched_entry": first, "old_text": first, "content": first[:-30]},
            {"action": "patch", "matched_entry": second, "old_text": second, "content": second[:-12]},
            {"action": "add", "content": added},
        ])
        (proposal,) = bridge.rpc("pending_reviews", {"cwd": project})["proposals"]
        expected = {"used_chars": limit - 8, "projected_chars": limit + 21, "limit_chars": limit, "shortfall_chars": 21}
        self.assertEqual(proposal["approval_capacity"], expected)
        self.assertTrue(proposal["operations"][0]["can_approve_separately"])
        params = {"cwd": project, "id": item["id"], "revision": proposal["revision"], "decision": "approve", "wait": False}
        with patch.object(bridge.memory_compactions, "wake"):
            compaction = bridge.rpc("shared_approval_decision", params)["compaction"]
        self.assertEqual(compaction["state"], "queued")
        self.assertEqual(path.read_text(), before)
        self.assertEqual(bridge.store.db.execute("SELECT count(*) FROM shared_writes").fetchone()[0], 0)

        path.write_text(shortened)
        queued = bridge.rpc("shared_approval_decision", params)
        self.assertEqual(queued["state"], "queued")
        path.write_text(before)
        drain(bridge)
        failed = receipt(bridge.store, project, queued["request_id"])
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["result"]["reason"], "memory_capacity_exceeded")
        self.assertEqual(failed["result"]["approval_capacity"], expected)
        self.assertEqual(failed["result"]["compaction"], compaction)
        self.assertEqual(path.read_text(), before)

        path.write_text(shortened)
        retried = bridge.rpc("shared_approval_decision", params)
        self.assertEqual((retried["state"], retried["request_id"]), ("queued", queued["request_id"]))
        drain(bridge)
        self.assertEqual(receipt(bridge.store, project, queued["request_id"])["state"], "applied")
        self.assertEqual(path.read_text(), ENTRY_DELIMITER.join([first[:-30], second[:-12], remainder[:-30], added]))

    def test_adopted_over_budget_rewrite_becomes_a_new_draft_for_explicit_approval(self):
        from hermes_codex_learning.approvals import memory_limits
        from hermes_codex_learning.knowledge import ENTRY_DELIMITER
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import memory_path

        bridge, project = self.bridge, self.a
        bridge.resume.set()
        self.addCleanup(bridge.memory_responder.close)
        limit = memory_limits()["memory"]
        old, draft = "Use the local preview.", "Use the local preview with the sidebar open."
        rewrite = "Use the local preview with the sidebar open at 390 CSS pixels. " + "A" * 200
        compressed = "In the 390 CSS px preview, keep the sidebar open."
        protected = "Keep the original scope."
        filler = "B" * (limit - 50 - len(ENTRY_DELIMITER.join([old, protected, ""])))
        before = ENTRY_DELIMITER.join([old, protected, filler])
        path = memory_path(bridge.settings, project, "memory")
        path.parent.mkdir(parents=True)
        path.write_text(before)
        item = self.stage_item_batch(project, [{"action": "replace", "matched_entry": old, "old_text": old, "content": draft}])
        sibling = self.stage_item_batch(project, [{"action": "remove", "matched_entry": protected, "old_text": protected}])
        unrelated = self.stage_item_batch(self.b, [{"action": "add", "content": "Unrelated workshop detail."}])
        params = {"cwd": project, "id": item["id"], "revision": digest(item), "operation": 0}
        compaction_calls = []

        def model(_, request):
            if request["mode"] == "memory_discussion":
                return {"answer": "请明确宽度。", "suggested_entry": rewrite}
            self.assertEqual(request["entries"][0]["text"], rewrite)
            self.assertTrue(request["entries"][1]["protected"])
            self.assertNotIn("Unrelated workshop", json.dumps(request))
            self.assertLess(request["target_chars"], limit)
            compaction_calls.append(request)
            if len(compaction_calls) == 1:
                return {"edits": [{"sources": [0], "text": rewrite[:-10]}]}
            self.assertGreater(request["previous_chars"], limit)
            return {"edits": [{"sources": [0], "text": compressed}, {"sources": [2], "text": "Keep fixture runs local."}]}

        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=model) as model_calls:
            response = bridge.rpc("memory_review_comment", {**params, "comment": "请明确预览宽度。"})
            bridge.memory_responder.future.result(timeout=5)
            adoption = bridge.rpc("memory_review_adopt", {**params, "message_id": response["message_id"]})
            self.assertEqual(adoption["compaction"]["state"], "queued")
            bridge.memory_compactions.future.result(timeout=5)
        self.assertEqual(model_calls.call_count, 3)
        self.assertEqual(path.read_text(), before)
        view = bridge.rpc("pending_reviews", {"cwd": project, "include_discussion": True})
        current = {p["id"]: p for p in view["proposals"]}
        proposal = current[item["id"]]
        self.assertNotEqual(proposal["revision"], adoption["revision"])
        self.assertEqual(proposal["compaction_draft"]["source_id"], item["id"])
        self.assertEqual(proposal["approval_capacity"]["shortfall_chars"], 0)
        self.assertEqual([(op["before"], op["after"]) for op in proposal["operations"]],
                         [(old, compressed), (filler, "Keep fixture runs local.")])
        self.assertTrue(proposal["discussion"][0]["adopted"])
        self.assertEqual(current[sibling["id"]]["revision"], digest(sibling))
        self.assertNotIn(unrelated["id"], current)
        decision = {"cwd": project, "id": item["id"], "decision": "approve", "wait": False}
        with self.assertRaisesRegex(ValueError, "changed"):
            bridge.rpc("shared_approval_decision", {**decision, "revision": adoption["revision"]})
        result = bridge.rpc("shared_approval_decision", {**decision, "revision": proposal["revision"]})
        drain(bridge)
        self.assertEqual(receipt(bridge.store, project, result["request_id"])["state"], "applied")
        self.assertEqual(path.read_text(), ENTRY_DELIMITER.join([compressed, protected, "Keep fixture runs local."]))

    def test_recover_unwritten_single_approval_retries_only_after_verifying_original_memory(self):
        from hermes_codex_learning.shared_learning import drain, recover
        from hermes_codex_learning.shared_storage import memory_path
        from tools.memory_tool import MemoryStore

        bridge, project = self.bridge, self.a
        path = memory_path(bridge.settings, project, "memory")
        path.parent.mkdir(parents=True)
        path.write_text("Existing memory.")
        item = self.stage_item_batch(project, [{"action": "add", "content": "Chosen draft."},
                                               {"action": "add", "content": "Pending draft."}])
        result = bridge.rpc("shared_approval_decision", {"cwd": project, "id": item["id"], "revision": digest(item),
                                                         "decision": "approve", "operation": 0, "wait": False})
        with patch.object(MemoryStore, "_write_file", side_effect=OSError("interruption before write")):
            drain(bridge)
        self.assertEqual(path.read_text(), "Existing memory.")
        self.assertEqual(receipt(bridge.store, project, result["request_id"])["state"], "uncertain")
        recover(bridge)
        self.assertEqual(receipt(bridge.store, project, result["request_id"])["state"], "queued")
        drain(bridge)
        self.assertEqual(receipt(bridge.store, project, result["request_id"])["state"], "applied")
        self.assertEqual(path.read_text().split("\n§\n"), ["Existing memory.", "Chosen draft."])

    def test_single_approval_in_the_legacy_store_keeps_project_origin_and_remaining_rows(self):
        from dataclasses import replace
        from hermes_codex_learning.shared_learning import drain

        bridge, project = self.bridge, self.a
        bridge.settings = replace(bridge.settings, shared_profile=None, shared_client_id=None, scoped_storage=False)
        path = bridge.settings.home / "memories/MEMORY.md"
        path.parent.mkdir(parents=True)
        path.write_text("Independent legacy memory.")
        item = self.stage_item_batch(project, [{"action": "add", "content": "First candidate."},
                                               {"action": "add", "content": "Second candidate."}])
        params = {"cwd": project, "id": item["id"], "revision": digest(item), "decision": "approve", "operation": 1, "wait": False}
        result = bridge.rpc("shared_approval_decision", params)
        drain(bridge)
        self.assertEqual(receipt(bridge.store, project, result["request_id"])["state"], "applied")
        self.assertIn("Second candidate.", path.read_text())
        self.assertNotIn("First candidate.", path.read_text())
        display = bridge.rpc("pending_reviews", {"cwd": project})
        self.assertEqual([op["after"] for op in display["proposals"][0]["operations"]], ["First candidate."])
        self.assertEqual(display["decisions"][0]["operation"], 1)
        origins = bridge.store.get("approved-memory-origins")
        self.assertEqual(origins[digest(["MEMORY.md", "Second candidate."])]["project"], project)

    def test_adopting_one_memory_rewrite_requires_approval_of_the_new_revision(self):
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import memory_path, native_scope
        from tools import write_approval as native

        bridge = self.bridge
        self.addCleanup(bridge.memory_responder.close)
        project = self.a
        original, draft, rewrite = "Use the local preview.", "Use the 390 px preview.", "Use a 390 CSS px viewport."
        state, _ = self.write(project, "memory", {"action": "add", "content": original}, digest([]))
        self.assertEqual(state, "applied")
        path = memory_path(bridge.settings, project, "memory")
        before = path.read_bytes()
        other = {"action": "add", "content": "Record fixture timings."}
        patch_op = {"action": "patch", "matched_entry": original, "old_text": original, "content": draft}
        def stage(operations):
            with native_scope(bridge.settings, project):
                return native.stage_write(native.MEMORY, {"action": "batch", "target": "memory", "operations": operations},
                                          summary="fixture", origin="background_review")["id"]

        def proposal(identifier):
            return bridge.rpc("pending_reviews", {"cwd": project, "id": identifier, "include_discussion": True})["proposals"][0]

        def suggest(card):
            target = {"cwd": project, "id": card["id"], "revision": card["revision"], "operation": 0}
            with patch("hermes_codex_learning.publication_guardian.run_auxiliary",
                       return_value={"answer": "建议保留宽度。", "suggested_entry": rewrite}):
                response = bridge.rpc("memory_review_comment", {**target, "comment": "请给出完整的新措辞。"})
                bridge.memory_responder.future.result(timeout=5)
            return {**target, "message_id": response["message_id"]}

        chained = {"action": "patch", "matched_entry": draft, "old_text": "preview", "content": "test preview"}
        dependent = stage([patch_op, chained])
        blocked = suggest(proposal(dependent))
        with self.assertRaisesRegex(ValueError, "同批次"):
            bridge.rpc("memory_review_adopt", blocked)
        self.assertEqual(proposal(dependent)["revision"], blocked["revision"])
        self.assertFalse(proposal(dependent)["discussion"][0]["adopted"])

        identifier = stage([patch_op, other])
        card = proposal(identifier)
        request = suggest(card)
        for tampered in ({"cwd": self.b}, {"operation": 1}, {"revision": "0" * 64}, {"id": dependent}):
            with self.assertRaises(ValueError):
                bridge.rpc("memory_review_adopt", {**request, **tampered})
        accepted = bridge.rpc("memory_review_adopt", request)
        updated = proposal(identifier)
        self.assertEqual(accepted, bridge.rpc("memory_review_adopt", request))
        self.assertEqual(updated["revision"], accepted["revision"])
        self.assertNotEqual(updated["revision"], card["revision"])
        self.assertEqual(updated["operations"][0]["before"], original)
        self.assertEqual(updated["operations"][0]["after"], rewrite)
        self.assertEqual(updated["operations"][1], card["operations"][1])
        self.assertTrue(updated["discussion"][0]["adopted"])
        self.assertFalse(updated["discussion"][0].get("can_adopt"))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(bridge.store.db.execute("SELECT count(*) FROM shared_writes").fetchone()[0], 0)
        with self.assertRaisesRegex(ValueError, "changed"):
            bridge.rpc("shared_approval_decision", {"cwd": project, "id": identifier, "revision": card["revision"],
                                                    "decision": "approve", "wait": False})
        result = bridge.rpc("shared_approval_decision", {"cwd": project, "id": identifier, "revision": updated["revision"],
                                                         "decision": "approve", "wait": False})
        drain(bridge)
        self.assertEqual(receipt(bridge.store, project, result["request_id"])["state"], "applied")
        self.assertIn(rewrite, path.read_text())
        self.assertNotIn(draft, path.read_text())
        final = bridge.rpc("pending_reviews", {"cwd": project, "include_discussion": True})
        self.assertTrue(final["decisions"][0]["discussion"][0]["adopted"])

    def test_owner_automatically_discards_stale_project_proposals_only(self):
        from dataclasses import replace
        from tools import write_approval as native
        from hermes_codex_learning.shared_storage import approval_list, memory_path, native_scope

        bridge, store = self.bridge, self.bridge.store
        bridge.settings = settings = replace(bridge.settings, scoped_storage=True, shared_profile=None, shared_client_id=None)
        before = "Project fixture uses the old rule."
        live = "Project fixture uses the current rule."
        middle = "Project fixture uses the intermediate rule."
        new = "Project fixture uses the proposed rule."
        self.assertEqual(self.write(self.a, "memory", {"action": "add", "content": live}, digest([]))[0], "applied")

        def stage(target, *pairs):
            with native_scope(settings, self.a):
                return native.stage_write("memory", {"target": target, "action": "batch", "operations": [
                    {"action": "replace", "old_text": old, "matched_entry": old, "content": replacement}
                    for old, replacement in pairs]}, summary="fixture", origin="background_review")["id"]

        stale = stage("memory", (before, new))
        already_applied = stage("memory", (before, live))
        current = stage("memory", (live, middle), (middle, new))
        personal = stage("user", (before, new))
        recovering = stage("memory", (before, new))
        revision = approval_list(settings, store, self.a, recovering)["proposals"][0]["revision"]
        enqueue(store, self.a, {"request_id": "recovering-approval", "operation": "decide", "surface": "codex_approval",
                                "args": {"id": recovering, "revision": revision, "decision": "approve",
                                         "subsystem": "memory"}})
        with store.db:
            store.db.execute("UPDATE shared_writes SET state='uncertain' WHERE id='recovering-approval'")
        memory = memory_path(settings, self.a, "memory")
        original_bytes = memory.read_bytes()

        with (patch.object(bridge, "reviews"), patch.object(bridge, "publish"),
              patch.object(bridge, "notifications"), patch.object(bridge, "has_active_turns", return_value=True),
              patch.object(bridge.stop, "wait") as waiting):
            def stop_after_two_passes(_):
                if waiting.call_count == 2:
                    bridge.stop.set()
            waiting.side_effect = stop_after_two_passes
            bridge.loop()

        self.assertIsNone(store.get("last_error"))
        result = approval_list(settings, store, self.a)
        self.assertEqual({p["id"]: p["state"] for p in result["proposals"]},
                         {current: "pending", personal: "stale", recovering: "stale"})
        self.assertEqual({d["pending_id"] for d in result["decisions"] if d["state"] == "rejected" and d["automatic"]},
                         {stale, already_applied})
        self.assertEqual(memory.read_bytes(), original_bytes)

    def test_automatic_discard_rechecks_the_proposal_and_original_entry(self):
        from tools import write_approval as native
        from hermes_codex_learning.shared_storage import approval_list, directories, native_scope, prune_stale_memory
        from hermes_codex_learning.shared_learning import drain

        bridge, store = self.bridge, self.bridge.store
        original = "Fixture rule that is initially absent."
        payload = {"target": "memory", "action": "replace", "old_text": original,
                   "matched_entry": original, "content": "Proposed update."}
        with native_scope(bridge.settings, self.a):
            restored = native.stage_write("memory", payload, summary="restore fixture", origin="background_review")
            edited = native.stage_write("memory", {**payload, "matched_entry": "Another absent rule."},
                                        summary="edit fixture", origin="background_review")
        prune_stale_memory(bridge)
        self.assertEqual(self.write(self.a, "memory", {"action": "add", "content": original}, digest([]))[0], "applied")
        directory, _ = directories(bridge.settings, self.a)
        (directory / "pending" / "memory" / (edited["id"] + ".json")).write_text(json.dumps({**edited, "summary": "updated"}))
        drain(bridge)

        view = approval_list(bridge.settings, store, self.a)
        self.assertEqual({p["id"] for p in view["proposals"]}, {restored["id"], edited["id"]})
        self.assertEqual({d["pending_id"]: d["state"] for d in view["decisions"]},
                         {restored["id"]: "conflict", edited["id"]: "conflict"})

    def test_batch_approval_receipts_match_the_committed_project_memory(self):
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import approval_list, memory_path
        from tools import skill_provenance
        from tools.memory_tool_store import ENTRY_DELIMITER

        before = ["Use the first profile.", "Use the second profile.", "Keep this fixture."]
        revised = ["Use the blue profile.", "Use the green profile.", "Add a fixture."]
        first = {"action": "patch", "old_text": before[0], "content": revised[0]}
        cases = [
            (self.a, [first, {"action": "patch", "old_text": before[1], "content": revised[1]},
                      {"action": "add", "content": revised[2]}], [*revised[:2], before[2], revised[2]]),
            (self.b, [first, {"action": "remove", "old_text": before[1]},
                      {"action": "remove", "old_text": before[2]}], [revised[0]]),
        ]
        settings, store = self.bridge.settings, self.bridge.store
        for project, ops, after in cases:
            with self.subTest(operations=[op["action"] for op in ops]):
                seed = [{"action": "add", "content": entry} for entry in before]
                self.assertEqual(self.write(project, "memory", {"operations": seed}, digest([]))[0], "applied")
                token = skill_provenance.set_current_write_origin(skill_provenance.BACKGROUND_REVIEW)
                try:
                    state, staged = self.write(project, "memory", {"operations": ops}, digest(before))
                finally:
                    skill_provenance.reset_current_write_origin(token)
                self.assertEqual(state, "pending_review")
                proposal, = approval_list(settings, store, project)["proposals"]
                self.assertTrue(proposal["can_approve"])
                self.assertEqual(proposal["id"], staged["pending_id"])
                path = memory_path(settings, project, "memory")
                self.assertEqual(path.read_text(), ENTRY_DELIMITER.join(before))

                decision = {"id": proposal["id"], "revision": proposal["revision"],
                            "decision": "approve", "subsystem": "memory"}
                request = {"request_id": digest([project, decision]), "operation": "decide",
                           "surface": "codex_approval", "args": decision}
                enqueue(store, project, request)
                drain(self.bridge)

                self.assertEqual(path.read_text(), ENTRY_DELIMITER.join(after))
                review = approval_list(settings, store, project)
                self.assertEqual(review["proposals"], [])
                history, = review["decisions"]
                self.assertEqual((history["pending_id"], history["state"]), (proposal["id"], "approved"))
                saved = receipt(store, project, request["request_id"])
                self.assertEqual(saved["state"], "applied")
                result = saved["result"]
                self.assertTrue(result["success"] and result["pending_removed"])
                for field, action, key in (("patched_entries", "patch", "old_text"),
                                           ("patched_entries_after", "patch", "content"),
                                           ("removed_entries", "remove", "old_text")):
                    self.assertEqual(result.get(field, {}), {
                        str(i): op[key] for i, op in enumerate(ops, 1) if op["action"] == action})
                self.assertEqual(enqueue(store, project, request), saved)
                drain(self.bridge)
                self.assertEqual(receipt(store, project, request["request_id"]), saved)
                self.assertEqual(path.read_text(), ENTRY_DELIMITER.join(after))

    def weekly_receipt_fixture(self):
        from dataclasses import replace
        from hermes_codex_learning.store import atomic_json

        self.bridge.settings = replace(self.bridge.settings, weekly_library_review=True)
        atomic_json(self.bridge.settings.state / "context.json", {"skills": []})
        self.addCleanup(self.bridge.library_review.close)

    def stage_batch_approval(self, project, name, before, operations):
        from hermes_codex_learning.library_review import EXECUTOR
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import approval_list

        settings, store = self.bridge.settings, self.bridge.store
        additions = [{"action": "add", "content": text} for text in before]
        state, _ = self.write(project, "memory", {"operations": additions}, digest([]))
        self.assertEqual(state, "applied")
        stage_id = "stage:" + name
        enqueue(store, project, {"request_id": stage_id, "operation": "memory", "surface": "weekly_review",
                                "args": {"target": "memory", "operations": operations}, "base": digest(before)},
                executor=EXECUTOR, settings=settings)
        drain(self.bridge)
        stage = receipt(store, project, stage_id)
        self.assertEqual(stage["state"], "pending_review")
        pending, = approval_list(settings, store, project)["proposals"]
        self.assertEqual(pending["id"], stage["result"]["pending_id"])
        decision = {"id": pending["id"], "revision": pending["revision"], "decision": "approve", "subsystem": "memory"}
        request_id = digest([project, decision])
        enqueue(store, project, {"request_id": request_id, "operation": "decide", "surface": "codex_approval",
                                "args": decision}, executor="Codex App", settings=settings)
        return request_id, decision

    def interrupt_after_native_approval(self):
        from hermes_codex_learning.shared_learning import drain

        with patch("hermes_codex_learning.shared_learning._encode_receipt", side_effect=RuntimeError("lost receipt")):
            with self.assertRaisesRegex(RuntimeError, "lost receipt"):
                drain(self.bridge)

    def test_weekly_review_reconciles_both_stuck_states_without_another_write(self):
        from hermes_codex_learning import library_review as weekly
        from hermes_codex_learning.shared_learning import recover
        from hermes_codex_learning.shared_storage import memory_path
        from tools.memory_tool_store import ENTRY_DELIMITER

        self.weekly_receipt_fixture()
        settings, store = self.bridge.settings, self.bridge.store
        a_before = ["Use the violet profile.", "Keep this note.", "Remove old mode."]
        a_ops = [{"action": "patch", "old_text": "violet", "content": "green"},
                 {"action": "remove", "old_text": "old mode"},
                 {"action": "add", "content": "Use the long preview."}]
        a_id, a_args = self.stage_batch_approval(self.a, "patch-remove-add", a_before, a_ops)
        self.interrupt_after_native_approval()
        recover(self.bridge)
        self.assertEqual(receipt(store, self.a, a_id)["state"], "uncertain")
        a_after = ["Use the green profile.", a_before[1], a_ops[-1]["content"]]
        self.assertEqual(self.write(self.a, "memory", {"action": "add", "content": "Separate later addition."},
                                    digest(a_after))[0], "applied")
        a_after.append("Separate later addition.")
        b_before = ["Record the default variant.", "Keep the report."]
        b_ops = [{"action": "patch", "old_text": "default", "content": "first"},
                 {"action": "patch", "old_text": "first", "content": "final"}]
        b_id, b_args = self.stage_batch_approval(self.b, "chained-patch", b_before, b_ops)
        self.interrupt_after_native_approval()
        self.assertEqual(receipt(store, self.b, b_id)["state"], "applying")
        b_after = ["Record the final variant.", b_before[1]]
        cases = [(self.a, a_id, a_args, a_after, "uncertain"), (self.b, b_id, b_args, b_after, "applying")]
        paths = [memory_path(settings, p, "memory") for p, *_ in cases]
        mtimes = [p.stat().st_mtime_ns for p in paths]
        # A worker can stop after committing receipts and before storing the weekly report.
        with patch.object(weekly, "atomic_text", side_effect=OSError("report unavailable")):
            with self.assertRaisesRegex(OSError, "report unavailable"):
                self.bridge.library_review.tick(self.bridge, 100)
        # Bypass unrelated semantic classification in this receipt-focused test.
        with patch.object(weekly.LibraryReview, "review_jobs"):
            restarted = weekly.LibraryReview()
            self.addCleanup(restarted.close)
            restarted.tick(self.bridge, 101)
            restarted.tick(self.bridge, 102)
        saved = store.get(weekly.STATE)["approval_receipts"]
        self.assertEqual(saved["needs_review"], [])
        self.assertEqual(len(saved["reconciled"]), 2)
        self.assertIn("补记 2 笔", Path(saved["report"]).read_text())
        for (project, identifier, args, expected, prior), path, mtime in zip(cases, paths, mtimes):
            with self.subTest(prior=prior):
                item = receipt(store, project, identifier)
                self.assertEqual(item["state"], "applied")
                result = item["result"]
                self.assertTrue(result["pending_removed"])
                self.assertEqual(result["previous_state"], prior)
                self.assertEqual(result["observed_version"], digest(expected))
                self.assertEqual(path.read_text(), ENTRY_DELIMITER.join(expected))
                self.assertEqual(path.stat().st_mtime_ns, mtime)
                reply = self.bridge.rpc("shared_approval_decision", {"cwd": project, **args})
                self.assertEqual((reply["request_id"], reply["state"]), (identifier, "approved"))
                view = self.bridge.rpc("pending_reviews", {"cwd": project})
                self.assertEqual(view["proposals"], [])
                self.assertEqual([(d["id"], d["state"]) for d in view["decisions"]], [(identifier, "approved")])

    def test_weekly_report_lists_partial_and_open_proposals_without_mutating_them(self):
        from hermes_codex_learning import library_review as weekly
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import memory_path
        from tools import write_approval
        from tools.memory_tool_store import ENTRY_DELIMITER

        self.weekly_receipt_fixture()
        settings, store = self.bridge.settings, self.bridge.store
        before = ["Use cobalt.", "Old preview note.", "Keep the fixture."]
        operations = [{"action": "patch", "old_text": before[0], "content": "Use amber."},
                      {"action": "remove", "old_text": before[1]}]
        a_id, _ = self.stage_batch_approval(self.a, "partial", before, operations)
        self.interrupt_after_native_approval()
        a_path = memory_path(settings, self.a, "memory")
        a_path.write_text(ENTRY_DELIMITER.join([operations[0]["content"], *before[1:]]))
        b_id, b_args = self.stage_batch_approval(self.b, "pending", before, operations)
        with patch.object(write_approval, "discard_pending", side_effect=RuntimeError("interrupted before consumption")):
            drain(self.bridge)
        b_path = memory_path(settings, self.b, "memory")
        original = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (a_path, b_path)}
        original_receipts = [receipt(store, self.a, a_id), receipt(store, self.b, b_id)]
        with patch.object(weekly.LibraryReview, "review_jobs"):
            self.bridge.library_review.tick(self.bridge, 100)
            self.bridge.library_review.tick(self.bridge, 101)
        review = store.get(weekly.STATE)["approval_receipts"]
        self.assertEqual(review["reconciled"], [])
        self.assertEqual({r["request_id"]: (r["reason"], r["operations"]) for r in review["needs_review"]},
                         {a_id: ("memory_mismatch", [2]), b_id: ("proposal_still_pending", [])})
        self.assertIn("需要人工核对", Path(review["report"]).read_text())
        self.assertNotIn(operations[0]["content"], Path(review["report"]).read_text())
        self.assertEqual([receipt(store, self.a, a_id), receipt(store, self.b, b_id)], original_receipts)
        for path in (a_path, b_path):
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), original[path])
        view = self.bridge.rpc("pending_reviews", {"cwd": self.b})
        self.assertEqual([p["id"] for p in view["proposals"]], [b_args["id"]])
        events = [json.loads(r[0]) for r in store.db.execute("SELECT payload FROM notices")]
        event, = [e for e in events if e["kind"] == "approval_receipts.attention"]
        self.assertEqual(event["count"], 2)
        self.assertIn(b_args["id"], event["receipt"])

    def test_weekly_review_requires_bound_evidence_and_rolls_back_on_failed_approval_readback(self):
        from hermes_codex_learning import approval_receipts, shared_storage

        self.weekly_receipt_fixture()
        store = self.bridge.store
        before = ["Old launch mode.", "Keep the fixture."]
        operations = [{"action": "patch", "old_text": before[0], "content": "Current launch mode."},
                      {"action": "add", "content": "A separate note."}]
        a_id, _ = self.stage_batch_approval(self.a, "legacy", before, operations)
        self.interrupt_after_native_approval()
        with store.db:
            store.db.execute("DELETE FROM meta WHERE key=?", (approval_receipts.evidence_key(a_id),))
        b_id, _ = self.stage_batch_approval(self.b, "readback", before, operations)
        self.interrupt_after_native_approval()
        # Personal memory follows a separate approval scope even if the decision
        # originated from a project and had a batch payload.
        settings = self.bridge.settings
        state, personal = self.write(self.a, "memory", {"target": "user", "operations": [
            {"action": "add", "content": "Prefer longer handoff notes."},
            {"action": "add", "content": "Prefer named preview variants."}]}, digest([]))
        self.assertEqual(state, "pending_review")
        proposal, = shared_storage.approval_list(settings, store, self.a, personal["pending_id"])["proposals"]
        enqueue(store, self.a, {"request_id": "personal-batch", "operation": "decide", "surface": "codex_approval",
                               "args": {"id": proposal["id"], "revision": proposal["revision"],
                                        "decision": "approve", "subsystem": "memory"}})
        self.interrupt_after_native_approval()
        with patch.object(shared_storage, "approval_list", return_value={"proposals": [], "decisions": []}):
            report = approval_receipts.audit(self.bridge, 100, 101)
        self.assertEqual(report["reconciled"], [])
        self.assertEqual({r["request_id"]: r["reason"] for r in report["needs_review"]},
                         {a_id: "commit_evidence_missing", b_id: "approval_readback_mismatch"})
        self.assertEqual(receipt(store, self.a, a_id)["state"], "applying")
        self.assertEqual(receipt(store, self.b, b_id)["state"], "applying")
        self.assertEqual(receipt(store, self.a, "personal-batch")["state"], "applying")
        self.assertIsNotNone(store.get(approval_receipts.evidence_key(b_id)))
        fresh = approval_receipts.audit(self.bridge, 200, 201)
        self.assertEqual([row["request_id"] for row in fresh["reconciled"]], [b_id])
        self.assertEqual([row["request_id"] for row in fresh["needs_review"]], [a_id])

    def test_clear_is_versioned_and_replay_cannot_revive_removed_memory(self):
        entry = "Temporary decision to be removed."
        self.assertEqual(self.write(self.a, "memory", {"action": "add", "content": entry}, digest([]))[0], "applied")
        old = self.view(self.a)["memory_versions"]["memory"]
        self.assertEqual(self.write(self.a, "clear", {"target":"memory","confirmed":True}, old)[0], "applied")
        self.assertNotIn("MEMORY.md", self.view(self.a)["memories"])
        self.assertEqual(self.write(self.a, "memory", {"action": "add", "content": entry}, digest([]))[0], "failed")

    def test_confirmed_clear_removes_all_entries_in_only_the_requested_scope(self):
        from hermes_codex_learning.shared_storage import native_scope, read
        from tools.memory_tool import load_on_disk_store

        project_entries = ["Local preview uses the cobalt palette.", "Replay seed is recorded with each pass."]
        user_entries = ["Prefer short progress updates.", "Prefer the official workflow."]
        other_entry = "Other workspace uses separate validation."
        for content in project_entries:
            version = self.view(self.a)["memory_versions"]["memory"]
            state, _ = self.write(self.a, "memory", {"action": "add", "content": content}, version)
            self.assertEqual(state, "applied")
        self.assertEqual(self.write(self.b, "memory", {"action": "add", "content": other_entry}, digest([]))[0], "applied")
        for content in user_entries:
            version = self.view(None)["memory_versions"]["user"]
            state, staged = self.write(self.a, "memory", {"action": "add", "target": "user", "content": content}, version)
            self.assertEqual(state, "pending_review")
            pending = read(self.bridge, self.bridge.store, "pending", self.a, {})["records"]
            proposal = next(item for item in pending if item["id"] == staged["pending_id"])
            decision = {"subsystem": "memory", "id": proposal["id"], "revision": proposal["revision"], "decision": "approve"}
            self.assertEqual(self.write(self.a, "decide", decision)[0], "applied")
        original_user = self.view(None)["memories"]["USER.md"]
        with native_scope(self.bridge.settings, self.a):
            ordinary_batch = [{"action": "remove", "old_text": entry, "matched_entry": entry} for entry in project_entries]
            result = load_on_disk_store().apply_batch("memory", ordinary_batch)
        self.assertFalse(result["success"])
        self.assertIn("Refusing to empty", result["error"])

        version = self.view(self.a)["memory_versions"]["memory"]
        self.assertEqual(self.write(self.a, "clear", {"target": "memory", "confirmed": True}, digest([]))[0], "conflict")
        self.assertEqual(self.write(self.a, "clear", {"target": "memory", "confirmed": True}, version)[0], "applied")
        self.assertNotIn("MEMORY.md", self.view(self.a)["memories"])
        self.assertEqual(self.view(self.b)["memories"]["MEMORY.md"], other_entry)
        self.assertEqual(self.view(None)["memories"]["USER.md"], original_user)
        for content in project_entries:
            self.assertEqual(self.write(self.a, "memory", {"action": "add", "content": content}, digest([]))[0], "failed")

        version = self.view(None)["memory_versions"]["user"]
        self.assertEqual(self.write(self.a, "clear", {"target": "user", "confirmed": True}, version)[0], "applied")
        self.assertNotIn("USER.md", self.view(None)["memories"])
        self.assertEqual(self.view(self.b)["memories"]["MEMORY.md"], other_entry)

    def test_owner_recovery_records_delete_before_reviewing_a_restored_file(self):
        from hermes_codex_learning.shared_storage import _intent_key, memory_path, native_scope, read, recover_memory_intents
        from tools.memory_tool import load_on_disk_store

        entry = "A replaced workflow constraint."
        path = memory_path(self.bridge.settings, self.a, "memory")
        self.assertEqual(self.write(self.a, "memory", {"action":"add", "content":entry}, digest([]))[0], "applied")
        key = _intent_key(self.a, "memory")
        intent = {"project":self.a,"target":"memory","before":digest([entry]),"after":digest([]),
                  "removed":[digest(entry)]}
        self.bridge.store.set(key, intent)
        recover_memory_intents(self.bridge.settings, self.bridge.store)
        self.assertIn(entry, self.view(self.a)["memories"]["MEMORY.md"])
        self.bridge.store.set(key, intent)
        path.write_text("")
        recover_memory_intents(self.bridge.settings, self.bridge.store)
        path.write_text(entry)
        self.assertNotIn("MEMORY.md", self.view(self.a)["memories"])
        self.assertFalse(read(self.bridge, self.bridge.store, "journey", self.a, {})["memory"])
        with native_scope(self.bridge.settings, self.a):
            memory = load_on_disk_store()
            self.assertFalse(memory._entries_for("memory"))
        self.assertEqual(self.write(self.a, "memory", {"action":"add", "content":entry}, digest([]))[0], "failed")

    def test_journey_deletion_requires_exact_native_node_and_version(self):
        try:
            import agent.shared_learning_client  # noqa: F401
        except ImportError:
            self.skipTest("Cross-agent Hermes client/journey forwarding removed in slimmed backend")
        from hermes_codex_learning.shared_storage import read

        entry = "Use the proof palette when reviewing the fixture report."
        self.assertEqual(self.write(self.a, "memory", {"action":"add", "content":entry}, digest([]))[0], "applied")
        graph = read(self.bridge, self.bridge.store, "journey", self.a, {})
        node, = [row for row in graph["nodes"] if row["kind"] == "memory"]
        self.assertEqual(read(self.bridge, self.bridge.store, "journey", self.a, {"id":node["id"]})["content"], entry)
        self.assertFalse(read(self.bridge, self.bridge.store, "journey", self.b, {"id":node["id"]})["ok"])
        self.assertEqual(self.write(self.a, "journey_delete", {"id":node["id"]}, digest([]))[0], "conflict")
        self.assertEqual(self.write(self.a, "journey_delete", {"id":node["id"]}, node["version"])[0], "applied")
        self.assertFalse(read(self.bridge, self.bridge.store, "journey", self.a, {"id":node["id"]})["ok"])

    def test_client_outbox_has_private_permissions_and_replays_in_order(self):
        try:
            from agent.shared_learning_client import Client, Refused
        except ImportError:
            self.skipTest("Cross-agent Hermes client forwarding removed in slimmed backend")
        path = self.bridge.settings.shared_profile
        path.mkdir()
        client = Client(path, str(self.root / "offline.sock"), "a" * 48)
        client.queue("event", {"kind":"prompt"})
        client.queue("event", {"kind":"finished"})
        client.flush()
        def owner_starting(*_):
            raise Refused("owner still starting")
        client.flush(owner_starting)
        observed = []
        client.flush(lambda method, params: observed.append(params["kind"]))
        self.assertEqual(observed, ["prompt", "finished"])
        self.assertFalse((path / "shared-learning-outbox.sqlite").stat().st_mode & 0o077)
