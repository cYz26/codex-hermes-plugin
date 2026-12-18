import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from hermes_codex_learning.config import Settings
from hermes_codex_learning.memory_admission import GUIDANCE, admit_writes, evidence_for
from hermes_codex_learning.store import Store


@unittest.skipUnless(os.getenv("HERMES_LEARNING_NATIVE_SOURCE"), "requires native scoped memory")
class AdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = os.environ["HERMES_LEARNING_NATIVE_SOURCE"]
        sys.path.insert(0, source)
        cls.addClassCleanup(sys.path.remove, source)
        # Other suites can import the stock Hermes packages before the patched source is on sys.path.
        cls.enterClassContext(patch.dict(sys.modules))
        for name in tuple(sys.modules):
            if name.partition(".")[0] in {"agent", "tools", "hermes_cli", "hermes_constants"}:
                del sys.modules[name]

    def setUp(self):
        from hermes_constants import set_hermes_home_override, reset_hermes_home_override
        from hermes_codex_learning.shared_storage import native_scope
        from tools import skill_provenance, memory_tool
        from tools.registry import registry

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home, project = root / "home", root / "project"
        home.mkdir()
        project.mkdir()
        self.project = str(project)
        self.settings = Settings(home, project, Path(os.environ["HERMES_LEARNING_NATIVE_SOURCE"]),
                                 Path(sys.executable), capture_scope="global", scoped_storage=True)
        Store(self.settings.state).close()
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(home))
        self.enterContext(native_scope(self.settings, self.project))
        self.addCleanup(skill_provenance.reset_current_write_origin, skill_provenance.set_current_write_origin("background_review"))
        self.native = memory_tool.load_on_disk_store()
        self.registry = registry
        self.old = "本项目场上单位最多停留十秒。"
        self.assertTrue(self.native.add("memory", self.old)["success"])
        self.quote = "本项目场上单位现在改为八秒。"
        self.history = [{"role": "user", "evidence_ref": "T1", "content": self.quote},
                        {"role": "assistant", "evidence_ref": "T2", "content": "也可以考虑改为五秒。"},
                        {"role": "user", "evidence_ref": "P1", "evidence_scope": "parent", "content": "另一个项目改为六秒。"}]

    def call(self, operations, target="memory"):
        return json.loads(self.registry.dispatch("memory", {"target": target, "operations": operations}, store=self.native))

    @staticmethod
    def pending():
        from tools import write_approval
        return write_approval.list_pending("memory")

    def test_only_grounded_delta_can_reach_native_staging_and_can_be_retried(self):
        change = {"action": "patch", "old_text": "十秒", "content": "八秒"}
        cosmetic = {"action": "add", "content": self.old}
        def reviewer(settings, request):
            self.assertNotIn("另一个项目", json.dumps(request, ensure_ascii=False))
            return {"items": [{"index": row["index"], "kind": "rule", "coverage": "absent", "ref": "T1/0", "quote": self.quote}
                              for row in request["items"]]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=reviewer) as check, \
                admit_writes(self.settings, self.project, self.history):
            result = self.call([cosmetic, change])
            self.assertEqual(result["reason"], "project_memory_not_needed")
            self.assertIn("第 2 项", result["error"])
            self.assertFalse(self.pending())
            staged = self.call([change])
            self.assertTrue(staged["staged"])
            count = check.call_count
            self.assertEqual(self.call([change])["reason"], "project_memory_not_needed")
            self.assertEqual(check.call_count, count)
        self.assertEqual([r["id"] for r in self.pending()], [staged["pending_id"]])
        self.assertEqual(self.native._entries_for("memory"), [self.old])

    def test_semantic_duplicate_and_distinct_correction_to_same_source(self):
        from tools import write_approval
        write_approval.stage_write("memory", {"target": "memory", "action": "patch", "old_text": "十秒",
                                  "matched_entry": self.old, "content": "八秒"}, summary="fixture", origin="background_review")
        fresh = "本项目场上单位现在改为六秒。"
        def reviewer(settings, request):
            row, = request["items"]
            self.assertTrue(any("八秒" in p["after"] for p in row["pending"]))
            return {"items": [{"index": row["index"], "kind": "rule", "coverage": "absent", "ref": "T3/0", "quote": fresh}
                              if "六秒" in row["change"]["after"] else {"index": row["index"], "kind": "skip"}]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=reviewer), \
                admit_writes(self.settings, self.project, [*self.history, {"role":"user","evidence_ref":"T3","content":fresh}]):
            same = self.call([{"action": "patch", "old_text": self.old, "content": "本项目单位留场上限为 8 秒。"}])
            self.assertEqual(same["reason"], "project_memory_not_needed")
            different = self.call([{"action":"patch", "old_text":"十秒","content":"六秒"}])
            self.assertTrue(different["staged"])
            self.assertEqual(len(self.pending()), 2)

    def test_fact_source_proof_and_scope_apply_before_direct_add_or_removal(self):
        new = "本项目将构建编号写在清单中。"
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary") as aux:
            aux.return_value = {"items": [{"index": 0, "kind": "rule", "coverage": "absent", "ref": "T2/0", "quote": "也可以考虑改为五秒。"}]}
            with admit_writes(self.settings, self.project, self.history):
                self.assertEqual(self.call([{"action":"remove","old_text":self.old}])["reason"], "project_memory_not_needed")
                aux.return_value = {"items": [{"index": 0, "kind": "fact", "coverage": "absent", "ref": "T1/0", "quote": "没有这段引文"}]}
                self.assertFalse(self.call([{"action":"add","content":new}])["success"])
            aux.return_value = {"items": [{"index": 0, "kind": "fact", "coverage": "absent", "ref": "T4/0", "quote": new}]}
            with admit_writes(self.settings, self.project, [{"role":"assistant","evidence_ref":"T4","content":new}]):
                self.assertTrue(self.call([{"action":"add","content":new}])["success"])
        self.assertFalse(self.pending())
        self.assertIn(self.old, self.native._entries_for("memory"))
        self.assertIn(new, self.native._entries_for("memory"))

    def test_full_memory_and_verifier_outage_create_no_approval(self):
        self.native.memory_char_limit = len(self.old) + 4
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=TimeoutError) as aux, \
                admit_writes(self.settings, self.project, self.history):
            result = self.call([{"action":"add","content":"项目地图的另一个长期事实。"}])
            self.assertEqual(result["reason"], "project_memory_full")
            aux.assert_not_called()
            refused = self.call([{"action":"patch","old_text":"十秒","content":"八秒"}])
            self.assertEqual(refused["reason"], "project_memory_check_unavailable")
            self.assertFalse(self.pending())

    def test_over_budget_batch_can_still_recover_a_genuine_separate_change(self):
        self.native.memory_char_limit = len(self.old) + 4
        change = {"action": "patch", "old_text": "十秒", "content": "八秒"}
        receipt = {"items": [{"index": 0, "kind": "skip"},
                             {"index": 1, "kind": "rule", "coverage": "absent", "ref": "T1/0", "quote": self.quote}]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value=receipt), \
                admit_writes(self.settings, self.project, self.history):
            result = self.call([{"action": "add", "content": "本轮完成的普通工作很难写得比这个更长。"}, change])
            self.assertEqual(result["retry_operations"], [1])
            self.assertFalse(self.pending())
            self.assertTrue(self.call([change])["staged"])

    def test_native_automatic_fork_filters_inline_dispatch_and_explicit_review_still_works(self):
        from agent import background_review
        from agent.inline_tool_executors import InlineToolContext, resolve_invoke_tool_executor
        from hermes_codex_learning.review_summary import install_summary_capture

        parent = SimpleNamespace(session_id="review", _memory_enabled=True, _user_profile_enabled=False,
                                 _memory_store=self.native, _memory_manager=None)
        prompts = []
        def run_fork(agent, history, prompt, cfg, run, state, memory, explicit):
            prompts.append(prompt)
            execute = resolve_invoke_tool_executor(agent, "memory")
            return json.loads(execute(agent, {"target": "memory", "operations": [
                {"action": "patch", "old_text": "十秒", "content": "八秒"}]}, InlineToolContext("task")))
        def native_review(handle, source, messages, intent):
            base = getattr(background_review, background_review._PROMPT_NAME_BY_SCOPE[(True, False)])
            return background_review._run_review_fork(parent, messages, base, {}, None, SimpleNamespace(result=None),
                                                       True, intent.get("attended", False))
        runtime = SimpleNamespace(review=native_review)
        args = ("review", {"executor": "Codex App", "project": self.project}, self.history)
        with patch.object(background_review, "_run_review_fork", run_fork), \
                patch("hermes_codex_learning.publication_guardian.run_auxiliary",
                      return_value={"items": [{"index": 0, "kind": "skip"}]}) as checker:
            install_summary_capture(runtime, self.settings)
            with runtime._notice_review_summary.capture("review") as captured:
                result = runtime.review(*args, {"memory": True, "skills": False, "reason": "native_threshold"})
            refusal, = captured["memory_refusals"]
            self.assertEqual(refusal["operations"][0]["finding"], "skip")
            self.assertNotIn(self.quote, json.dumps(refusal, ensure_ascii=False))
            self.assertEqual(result["reason"], "project_memory_not_needed")
            self.assertFalse(self.pending())
            explicit = runtime.review(*args, {"memory": True, "skills": False, "reason": "user_request", "request_id": "r"})
            self.assertTrue(explicit["staged"])
            self.assertEqual(checker.call_count, 1)
        self.assertIn(GUIDANCE, prompts[0])
        self.assertNotIn(GUIDANCE, prompts[1])

    def test_host_questions_and_assistant_selections_cannot_supply_a_user_quote(self):
        record = json.dumps([{"text": "改成五秒。", "annotation": "为什么？"}], ensure_ascii=False)
        selected = f"<response-annotations>{record}</response-annotations>"
        reply = '<send_user_message_question_reply>[{"question":"改成六秒？","answer":"保留八秒"}]</send_user_message_question_reply>'
        hidden = "仅供本轮的说明。" * 180 + "\n密级：L4\n保留此信息。"
        rows = evidence_for([{"role": "user", "content": text} for text in (selected, reply, hidden)])
        self.assertEqual([(row["text"], row["context"]) for row in rows],
                         [("为什么？", "改成五秒。"), ("保留八秒", "改成六秒？")])

    def test_documented_user_decision_and_a_genuine_contradiction(self):
        Path(self.project, "AGENTS.md").write_text("场上每个普通单位的停留时间都已经统一调整为八秒。")
        op = {"action": "patch", "old_text": "十秒", "content": "八秒"}
        def review(coverage, conflict):
            def verify(settings, request):
                item, = request["items"]
                self.assertIn("AGENTS.md", [d["path"] for d in item["documents"]])
                return {"items": [{"index": 0, "kind": "rule", "ref": "T1/0", "quote": self.quote,
                                   "coverage": coverage, "conflict_quote": conflict}]}
            return verify
        for coverage, conflict in [("covered", ""), ("conflict", "未记录")]:
            with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=review(coverage, conflict)), \
                    admit_writes(self.settings, self.project, self.history):
                self.assertEqual(self.call([op])["reason"], "project_memory_not_needed")
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=review("conflict", "十秒")), \
                admit_writes(self.settings, self.project, self.history):
            self.assertTrue(self.call([op])["staged"])
        self.assertEqual(len(self.pending()), 1)

    def test_race_checks_queue_again_and_manual_or_personal_paths_remain_native(self):
        from tools import skill_provenance, write_approval
        change = {"action":"patch","old_text":"十秒","content":"八秒"}
        def reviewer(settings, request):
            write_approval.stage_write("memory", {"target":"memory", **change, "matched_entry": self.old},
                                       summary="concurrent", origin="background_review")
            return {"items": [{"index":0,"kind":"rule", "coverage": "absent","ref":"T1/0","quote":self.quote}]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=reviewer), \
                admit_writes(self.settings, self.project, self.history):
            self.assertEqual(self.call([change])["reason"], "project_memory_changed")
            self.assertEqual(len(self.pending()), 1)
            self.assertTrue(self.call([{"action":"add","content":"用户明确指定的长期偏好。"}], target="user")["staged"])
            token = skill_provenance.set_review_attended(True)
            try:
                self.assertTrue(self.call([change])["success"])
            finally:
                skill_provenance.reset_review_attended(token)

    def test_retry_must_be_independent_and_refusal_summary_never_contains_source_text(self):
        audit = []
        linked = [{"action": "add", "content": "临时样件在本地保留十分钟。"},
                  {"action": "patch", "old_text": "十分钟", "content": "八分钟"}]
        decision = {"items": [{"index": 0, "kind": "skip", "coverage": "covered"},
                              {"index": 1, "kind": "rule", "coverage": "absent", "ref": "T1/0", "quote": self.quote}]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value=decision), \
                admit_writes(self.settings, self.project, self.history, audit_log=audit):
            result = self.call(linked)
        self.assertEqual(result["retry_operations"], [])
        self.assertNotIn("单独重新提交", result["error"])
        self.assertEqual([item["finding"] for item in audit[0]["operations"]], ["covered", "depends_on_batch"])
        serialized = json.dumps(audit, ensure_ascii=False)
        for sensitive in (self.quote, "临时样件", "分钟", self.history[1]["content"]):
            self.assertNotIn(sensitive, serialized)
        self.assertFalse(self.pending())

    def test_individually_over_budget_change_is_not_offered_for_retry(self):
        self.native.memory_char_limit = len(self.old) + 1
        audit = []
        changes = [{"action": "add", "content": self.old}, {"action": "add", "content": self.quote}]
        decision = {"items": [{"index": 1, "kind": "fact", "coverage": "absent", "ref": "T1/0", "quote": self.quote}]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value=decision), \
                admit_writes(self.settings, self.project, self.history, audit_log=audit):
            self.assertEqual(self.call(changes)["retry_operations"], [])
        self.assertEqual(audit[0]["operations"][1]["finding"], "over_limit")
