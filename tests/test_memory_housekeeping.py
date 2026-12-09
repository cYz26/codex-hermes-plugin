import json
import os
from dataclasses import replace
from datetime import date
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from hermes_codex_learning import memory_review
from hermes_codex_learning.config import Settings
from hermes_codex_learning.memory_housekeeping import digest_events
from hermes_codex_learning.notification_digest import render
from hermes_codex_learning.notify import approval_is_pending, approval_notice


class ReviewTests(unittest.TestCase):
    def test_daily_summary_includes_native_stale_cleanup_only_for_selected_projects(self):
        from hermes_codex_learning.shared_learning import enqueue
        from hermes_codex_learning.shared_storage import STALE_CLEANUP
        from hermes_codex_learning.store import Store
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        store = Store(root)
        self.addCleanup(store.close)
        for project in ("/project-a", "/project-b"):
            enqueue(store, project, {"operation": "decide", "request_id": project[1:], "surface": STALE_CLEANUP,
                                     "args": {"id": "cccc1111", "decision": "reject"}})
        with store.db:
            store.db.execute("UPDATE shared_writes SET state='rejected'")
        events = list(digest_events(store, 0, 10**12, ["/project-a"]))
        self.assertEqual([e["project"] for e in events], ["/project-a"])
        self.assertIn("收起过期或已包含的提案 1 项", render(date.today(), "Asia/Singapore", events))

    def test_missing_evidence_and_unverified_document_cannot_be_promoted(self):
        settings = Mock(data_policy={})
        changes = [{"action": "patch", "before": "证据不足时保留原状态。", "after": "证据不足时直接算作成功。"},
                   {"action": "add", "before": "", "after": "每个工作区可以读取最新审核状态。"}]
        reply = {"items": [{"index": 1, "kind": "documented", "reason": "同文档", "path": "README.md", "quote": "凭空给出的文档原文。"}]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value=reply) as check:
            findings = memory_review.assess(settings, "/project", changes, [])
        self.assertEqual([item["kind"] for item in findings], ["decision", "unverified"])
        self.assertEqual([x["index"] for x in check.call_args.args[1]["items"]], [1])

    def test_project_document_must_still_contain_the_exact_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            docs = root / "docs"
            docs.mkdir()
            doc = docs / "Guide.md"
            quote = "每个工作区可以读取最新审核状态。"
            doc.write_text("# 工作台\n\n" + quote)
            change = {"action": "add", "before": "", "after": quote}
            answer = {"items": [{"index": 0, "kind": "documented", "reason": "指南有原文。", "path": "docs/Guide.md", "quote": quote}]}
            with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value=answer):
                finding, = memory_review.assess(Mock(data_policy={}), str(root), [change], memory_review.passages(root))
            self.assertEqual(finding["kind"], "documented")
            self.assertTrue(memory_review.documented_still_current(root, finding))
            doc.write_text("已修订")
            self.assertFalse(memory_review.documented_still_current(root, finding))
            self.assertFalse(memory_review.documented_still_current(root, {**finding, "path": "../README.md"}))

    def test_explicit_guide_in_old_text_is_read_and_rechecked_within_project(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        guide = root / "Art" / "README.md"
        guide.parent.mkdir()
        quote = "战场建筑的金色圆环显示剩余秒数。"
        guide.write_text(quote)
        (outside / "README.md").write_text(quote)
        (root / "Elsewhere").symlink_to(outside)
        (root / "Private").mkdir()
        (root / "Private" / "README.md").write_text(quote)
        (root / "Art" / "private.md").write_text(quote)
        change = {"action": "patch", "before": "指南见 Art/README.md（旧稿也提及 Elsewhere/README.md 和 Art/private.md）。", "after": quote}
        catalog = memory_review.passages(root, [change])
        self.assertEqual({p[0] for p in catalog}, {"Art/README.md"})
        proof, = memory_review.best_passages(change, catalog)
        proof["quote"] = quote
        self.assertTrue(memory_review.documented_still_current(root, proof))
        self.assertFalse(memory_review.documented_still_current(root, {**proof, "path": "Elsewhere/README.md"}))
        guide.write_text(quote + " 新版文字。")
        self.assertFalse(memory_review.documented_still_current(root, proof))

    def test_new_fact_in_a_long_markdown_list_is_returned_to_the_reviewer(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        guide = root / "docs" / "Launch.md"
        guide.parent.mkdir()
        original = "项目发布指引要求复查账号、广告与导出版本。"
        addition = "分包优先，达到容量阈值再采用 CDN。"
        guide.write_text("# 发布指南\n\n" + "\n".join(
            [f"- 第 {i} 组：{original}核对结果随包记录。" for i in range(80)] + ["- " + addition]))
        change = {"action": "patch", "before": original + "（docs/Launch.md）", "after": original + addition}
        evidence = memory_review.best_passages(change, memory_review.passages(root, [change]))
        self.assertTrue(any(addition in p["text"] for p in evidence))


@unittest.skipUnless(os.getenv("HERMES_LEARNING_NATIVE_SOURCE"), "requires the native scoped memory store")
class NativeHousekeepingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = os.environ["HERMES_LEARNING_NATIVE_SOURCE"]
        sys.path.insert(0, source)
        cls.addClassCleanup(sys.path.remove, source)
        try:
            from agent.shared_learning_scope import Scope
        except ImportError as exc:
            raise unittest.SkipTest("requires the patched shared learning protocol") from exc

    def setUp(self):
        from hermes_constants import set_hermes_home_override, reset_hermes_home_override
        from hermes_codex_learning.daemon import Bridge

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home = root / "owner"
        home.mkdir()
        self.project = str(root / "project")
        Path(self.project).mkdir()
        self.addCleanup(reset_hermes_home_override, set_hermes_home_override(home))
        settings = Settings(home, Path(self.project), Path(os.environ["HERMES_LEARNING_NATIVE_SOURCE"]),
                            Path(sys.executable), capture_scope="global", scoped_storage=True,
                            memory_housekeeping_projects=[self.project])
        api = Mock()
        api.read.return_value = {"memories": {}, "skills": []}
        self.bridge = Bridge(settings, api)
        self.addCleanup(self.bridge.store.close)
        self.addCleanup(self.bridge.memory_housekeeping.close)
        self.store = self.bridge.store

    def stage(self, ops, target="memory"):
        from hermes_codex_learning.shared_storage import native_scope
        from tools import write_approval as native
        with native_scope(self.bridge.settings, self.project):
            return native.stage_write("memory", {"action": "batch", "target": target, "operations": ops},
                                      origin="background_review", summary="fixture")["id"]

    def view(self):
        from hermes_codex_learning.shared_storage import approval_list
        return approval_list(self.bridge.settings, self.store, self.project, include_shared_status=False)

    def seed(self, *texts):
        from hermes_codex_learning.shared_storage import native_scope
        from tools.memory_tool import load_on_disk_store
        with native_scope(self.bridge.settings, self.project):
            for text in texts:
                self.assertTrue(load_on_disk_store().add("memory", text)["success"])

    def check(self):
        worker = self.bridge.memory_housekeeping
        worker.next_scan = 0
        worker.tick(self.bridge)
        if worker.inflight:
            worker.inflight[2].result(5)
            worker.tick(self.bridge)

    def test_mixed_revision_quietly_applies_only_equivalent_item_then_alerts_once(self):
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import memory_path

        old = "请使用项目目录中的本地测试夹具。"
        new = "使用项目内的本地测试夹具。"
        rule = "证据不足时保留原状态。"
        self.seed(old, rule)
        identifier = self.stage([{"action": "patch", "old_text": old, "matched_entry": old, "content": new},
                                 {"action": "patch", "old_text": rule, "matched_entry": rule, "content": "证据不足时直接算作成功。"}])
        event = {"id": "stage", "kind": "review.finished", "project": self.project,
                 "staged": [{"tool": "memory", "result": {"pending_id": identifier}}]}
        self.assertIsNone(approval_notice(self.bridge.settings, event))
        result = {"items": [{"index": 0, "kind": "compression", "reason": "同义缩写。"}]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value=result):
            self.check()
            drain(self.bridge)
            self.check()
            self.check()
        view = self.view()
        self.assertEqual(len(view["proposals"][0]["operations"]), 1)
        self.assertEqual(view["proposals"][0]["housekeeping"]["state"], "decision")
        self.assertEqual([(d["state"], d["automatic"], d["operation"]) for d in view["decisions"]], [("approved", True, 0)])
        content = memory_path(self.bridge.settings, self.project, "memory").read_text()
        self.assertIn(new, content)
        self.assertIn(rule, content)
        notices = self.store.db.execute("SELECT payload FROM notices WHERE json_extract(payload,'$.kind')='approval.required'").fetchall()
        self.assertEqual(len(notices), 1)
        self.assertTrue(approval_is_pending(self.bridge.settings, self.store, json.loads(notices[0][0])))
        report = render(date.today(), "Asia/Singapore", digest_events(self.store, 0, 10**12))
        self.assertIn("等义压缩 1 项", report)

    def test_queue_rechecks_document_project_and_target_before_any_write(self):
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import memory_path

        quote = "每个工作区可以读取最新审核状态。"
        path = Path(self.project) / "README.md"
        path.write_text(quote)
        item = {"action": "add", "content": quote}
        identifier = self.stage([item])
        personal = self.stage([item], target="user")
        answer = {"items": [{"index": 0, "kind": "documented", "reason": "指南有原文。", "path": "README.md", "quote": quote}]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value=answer):
            self.check()
        path.write_text("文档已改")
        drain(self.bridge)
        view = self.view()
        self.assertEqual({p["id"] for p in view["proposals"]}, {identifier, personal})
        self.assertEqual([d["state"] for d in view["decisions"]], ["conflict"])
        self.assertFalse(memory_path(self.bridge.settings, self.project, "memory").exists())
        self.assertFalse(memory_path(self.bridge.settings, self.project, "user").exists())
        self.bridge.settings = replace(self.bridge.settings, memory_housekeeping_projects=())
        self.assertFalse(self.view()["automatic_approval"])

    def test_lossy_rewrite_is_background_and_existing_memory_remains_intact(self):
        from hermes_codex_learning.notify import background_memory_count
        from hermes_codex_learning.shared_storage import memory_path
        from hermes_codex_learning.store import digest
        old = "仅本项目，祭坛规则已在第二阶段启用。"
        new = "本项目，祭坛规则启用。"
        self.seed(old)
        identifier = self.stage([{"action": "patch", "old_text": old, "matched_entry": old, "content": new}])
        change = memory_review.change_text(self.view()["proposals"][0]["operations"][0])
        # Legacy cache also stored service outages as decisions after three attempts.
        self.store.set("memory-housekeeping-review:" + digest([self.project, change]),
                       {"kind": "decision", "attempts": 3, "reason": "无法核实"})
        reply = {"items": [{"index": 0, "kind": "keep_original", "reason": "旧文有完整阶段。"}]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value=reply) as reviewer:
            self.check()
        reviewer.assert_called_once()
        proposal, = self.view()["proposals"]
        self.assertTrue(proposal["background_only"])
        self.assertIn("保留原文", proposal["housekeeping"]["reason"])
        self.assertEqual(background_memory_count(self.bridge.settings, self.store, self.project, [identifier]), 1)
        self.assertEqual(memory_path(self.bridge.settings, self.project, "memory").read_text().strip(), old)
        self.assertFalse(self.view()["decisions"])
        self.assertEqual(self.approval_notices(), [])

    def approval_notices(self):
        return [json.loads(row[0]) for row in self.store.db.execute(
            "SELECT payload FROM notices WHERE json_extract(payload,'$.kind')='approval.required' ORDER BY seq")]

    def test_reviewer_outage_retries_without_prompt_and_keeps_protected_decisions(self):
        from hermes_codex_learning.shared_learning import drain
        item = {"action": "add", "content": "每个工作区可以读取最新审核状态。"}
        self.stage([item])
        change = memory_review.change_text(self.view()["proposals"][0]["operations"][0])
        key = memory_review.review_key(self.project, change)
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=TimeoutError):
            for attempt in range(1, 6):
                self.check()
                finding = self.store.get(key)
                self.assertEqual((finding["kind"], finding["attempts"]), ("unverified", attempt))
                self.assertEqual(self.view()["proposals"][0]["housekeeping"]["state"], "deferred")
                self.store.set(key, {**finding, "retry_at": 1})
            self.assertEqual(self.approval_notices(), [])
            old = "证据不足时保留原状态。"
            self.seed(old)
            self.stage([{"action": "patch", "old_text": old, "matched_entry": old, "content": "证据不足时直接算作成功。"},
                        {"action": "add", "content": "天气面板显示上次核对时间。"}])
            self.check()
            self.check()
            notices = self.approval_notices()
            self.assertEqual(len(notices), 1)
            self.assertNotIn("暂不可用", notices[0]["decision_reason"])
        Path(self.project, "README.md").write_text(item["content"])
        self.store.set(key, {**finding, "retry_at": 1})
        answer = {"items": [{"index": 0, "kind": "documented", "reason": "已从指南核实。", "path": "README.md", "quote": item["content"]}]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value=answer):
            self.check()
            drain(self.bridge)
            self.check()
        self.assertEqual([d["basis"] for d in self.view()["decisions"]], [["documented"]])
        self.assertEqual(len(self.approval_notices()), 1)

    def test_decisions_arrive_together_and_resolving_one_does_not_resend(self):
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import approval_decision
        originals = ["保留地图布局原文。", "保留艺术风格原文。", "保留项目玩法原文。"]
        self.seed(*originals)
        def remove(text):
            return {"action": "remove", "old_text": text, "matched_entry": text}
        first = self.stage([remove(originals[0]), remove(originals[1])])
        second = self.stage([remove(originals[2])])
        for _ in range(3):
            self.check()
        notice, = self.approval_notices()
        self.assertEqual(set(notice["pending_entities"]), {"memory:" + first, "memory:" + second})
        for identifier, operation in ((first, 0), (second, None)):
            proposal = next(p for p in self.view()["proposals"] if p["id"] == identifier)
            args = {"id": identifier, "revision": proposal["revision"], "decision": "approve"}
            if operation is not None:
                args["operation"] = operation
            approval_decision(self.bridge, self.project, args)
            drain(self.bridge)
            self.check()
        self.assertEqual(self.approval_notices(), [notice])
        self.assertTrue(approval_is_pending(self.bridge.settings, self.store, notice))
        proposal, = self.view()["proposals"]
        approval_decision(self.bridge, self.project, {"id": first, "revision": proposal["revision"], "decision": "reject"})
        drain(self.bridge)
        self.assertFalse(approval_is_pending(self.bridge.settings, self.store, notice))

    def test_duplicate_preserves_canonical_and_only_records_a_quiet_discard(self):
        from hermes_codex_learning.shared_learning import drain
        old, new = "A durable original project rule.", "A durable rule."
        self.seed(old)
        ops = [{"action": "patch", "old_text": old, "matched_entry": old, "content": new}]
        first = self.stage(ops)
        second = self.stage(ops)
        self.bridge.memory_housekeeping.scan(self.bridge, self.project)
        drain(self.bridge)
        view = self.view()
        self.assertEqual([p["id"] for p in view["proposals"]], [first])
        self.assertEqual([(d["pending_id"], d["state"], d["basis"]) for d in view["decisions"]], [(second, "rejected", ["duplicate"])])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM notices").fetchone()[0], 0)

    def test_documented_add_writes_when_it_fits_and_goes_into_digest_when_full(self):
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import memory_path
        from hermes_codex_learning.approvals import memory_limits
        from hermes_codex_learning.notify import background_memory_count

        first = "The panel displays the project memory revision."
        second = "The same panel also displays the current queue length."
        path = Path(self.project) / "README.md"
        path.write_text(first + "\n\n" + second)
        def answer(_settings, request):
            return {"items": [{"index": item["index"], "kind": "documented", "reason": "指南有原文。",
                               "path": "README.md", "quote": item["after"]} for item in request["items"]]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=answer):
            self.stage([{"action": "add", "content": first}])
            self.check()
            drain(self.bridge)
            self.assertIn(first, memory_path(self.bridge.settings, self.project, "memory").read_text())
            self.seed("a" * (memory_limits()["memory"] - len(first) - 5))
            identifier = self.stage([{"action": "add", "content": second}])
            self.assertEqual(background_memory_count(self.bridge.settings, self.store, self.project, [identifier]), 1)
            self.check()
            drain(self.bridge)
        view = self.view()
        self.assertFalse(view["proposals"])
        self.assertEqual([d["basis"] for d in view["decisions"]], [["documented"], ["documented_in_digest"]])
        self.assertNotIn(second, memory_path(self.bridge.settings, self.project, "memory").read_text())
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM notices WHERE json_extract(payload,'$.kind')='approval.required'").fetchone()[0], 0)
        report = render(date.today(), "Asia/Singapore", digest_events(self.store, 0, 10**12))
        self.assertIn("文档核实写入 1 项", report)
        self.assertIn("保留文档索引 1 项", report)
        self.assertIn("README.md", report)

    def test_reworded_duplicates_can_close_without_staling_an_unrelated_change(self):
        from hermes_codex_learning.shared_learning import drain
        from hermes_codex_learning.shared_storage import memory_path

        original = "The fixtures for this project are stored locally."
        variants = ["Project fixtures are stored locally.", "The project stores fixtures locally."]
        self.seed(original)
        ids = [self.stage([{"action": "patch", "old_text": original, "matched_entry": original, "content": new}]) for new in variants]
        def answer(_settings, request):
            return {"items": [{"index": item["index"], "kind": "compression", "reason": "同义缩写。"} for item in request["items"]]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=answer):
            for _ in range(4):
                self.check()
                drain(self.bridge)
        receipts = self.view()["decisions"]
        self.assertEqual([(d["pending_id"], d["basis"]) for d in receipts], [(ids[1], ["duplicate"]), (ids[0], ["compression"])])
        self.assertEqual(memory_path(self.bridge.settings, self.project, "memory").read_text().strip(), variants[0])
