import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from hermes_codex_learning import console, mcp
from hermes_codex_learning.config import Settings
from hermes_codex_learning.store import ReadStore, Store, digest


class ConsoleBackendTests(unittest.TestCase):
    def _make_env(self, tmp: Path, *, data_policy=None):
        home = tmp / "home"
        home.mkdir(parents=True)
        proj_a = tmp / "proj-a"
        proj_b = tmp / "proj-b"
        proj_a.mkdir()
        proj_b.mkdir()
        settings = Settings(
            home=home,
            project=proj_a,
            source=tmp / "hermes",
            python=Path(sys.executable),
            capture_scope="global",
            checked_publication=True,
            data_policy=data_policy or {},
        )
        return settings, proj_a, proj_b

    def test_overview_timeline_turns_knowledge_and_digest_aggregate_real_store(self):
        with tempfile.TemporaryDirectory() as temporary:
            tmp = Path(temporary).resolve()
            settings, proj_a, proj_b = self._make_env(tmp)
            store = Store(settings.state)
            now = time.time()
            try:
                # Pending native memory proposal file referenced by a review notice
                pending_dir = settings.home / "pending" / "memory"
                pending_dir.mkdir(parents=True)
                (pending_dir / "11111111.json").write_text(json.dumps({"id": "11111111"}))

                store.notice({
                    "id": "rev-1:result",
                    "intent_id": "intent-1",
                    "kind": "review.finished",
                    "project": str(proj_a),
                    "executor": "Codex App",
                    "reason": "native_threshold",
                    "run_status": "completed",
                    "started_at": now - 60,
                    "finished_at": now - 40,
                    "applied_entities": ["skill:demo-skill"],
                    "staged": [{"tool": "memory", "result": {"pending_id": "11111111"}}],
                    "refused": [{"tool": "skill_manage", "result": {"error": "Budget exceeded"}}],
                    "usage": {"model": "ark:gpt-6-2-sol", "api_calls": 3, "input_tokens": 1200, "output_tokens": 300},
                    "review_summary": "沉淀了工作台验证步骤，令牌 Bearer secret-token-123 应被过滤。",
                    "receipt": "完整回执正文",
                })
                store.notice({
                    "id": "pub-1",
                    "kind": "publication.applied",
                    "project": str(proj_b),
                    "name": "demo-skill",
                    "message": "Hermes 已发布 1 项通用技能：demo-skill",
                })
                store.set("review-input:intent-1", {"turns": [{"ref": "t1"}, {"ref": "t2"}], "coverage_gaps": []})
                store.set("knowledge-index-v1", {
                    "memory": {digest(["MEMORY.md", "m1"]): {"project": str(proj_a)}},
                    "skills": {"demo-skill": {"projects": [str(proj_a)]}},
                })
                store.set("artifact-read-cache", {
                    "demo-skill": {"artifact": {"version": "v2", "files": {"SKILL.md": "sha-1"}}},
                })
                store.set("publications-v1", {
                    "demo-skill": {"artifact": {"version": "v2", "files": {"SKILL.md": "sha-1"}}, "sources": [str(proj_a)]},
                })
                with store.db:
                    store.db.execute(
                        "INSERT INTO application_evidence(id, payload, created) VALUES (?,?,?)",
                        ("app-1", json.dumps({"id": "app-1", "name": "demo-skill", "version": "v2",
                                              "project": str(proj_a), "validation": "verified"}), now - 10),
                    )
                    store.db.execute(
                        "INSERT INTO review_retries(id, handle, state, due, payload, updated) VALUES (?,?,?,?,?,?)",
                        ("att-1", "h1", "waiting", now + 300,
                         json.dumps({"project": str(proj_a), "root_intent": "intent-0", "reason": "timeout",
                                     "last_attempt": "attempt-uuid-1"}), now - 5),
                    )
                store.capture({
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "chat-1",
                    "turn_id": "turn-1",
                    "bridge_project": str(proj_a),
                    "bridge_host": "host-1",
                    "bridge_executor": "Codex App",
                })
                digest_dir = settings.home / "reports" / "self-evolution"
                digest_dir.mkdir(parents=True)
                (digest_dir / "2026-12-03.md").write_text("# Hermes 自进化日报 · 2026-12-03\n\n- 复盘 1 轮。\n", encoding="utf-8")
            finally:
                store.close()

            read_store = ReadStore(settings.state)
            try:
                ov = console.overview(settings, read_store, now=now)
                self.assertEqual(ov["counts"]["reviews_total"], 1)
                self.assertEqual(ov["counts"]["pending_memory"], 1)
                self.assertEqual(ov["counts"]["published_skills"], 1)
                self.assertEqual(ov["counts"]["open_retries"], 1)
                # Retry and close actions look up the queue by the last native attempt.
                self.assertEqual(ov["retries"][0]["attempt_id"], "attempt-uuid-1")
                self.assertEqual(ov["digests"][0]["date"], "2026-12-03")
                proj_entry = next(p for p in ov["projects"] if p["path"] == str(proj_a))
                self.assertEqual(proj_entry["pending_memory_count"], 1)
                self.assertEqual(proj_entry["memory_count"], 1)

                tl = console.timeline(settings, read_store, kind="review", limit=10)
                self.assertEqual(len(tl["items"]), 1)
                item = tl["items"][0]
                self.assertIn("[REDACTED]", item["summary"])
                self.assertNotIn("secret-token-123", item["summary"])
                self.assertEqual(item["stages"]["trigger"]["turns"], 2)
                self.assertEqual(item["stages"]["write"], {"applied": 1, "staged": 1, "refused": 1})
                self.assertEqual(item["stages"]["publication"][0]["state"], "published")
                self.assertEqual(item["stages"]["recall"]["applications"], 1)

                turn_view = console.turns(settings, read_store, project=str(proj_a), limit=5)
                self.assertEqual(turn_view["total_returned"], 1)
                self.assertEqual(turn_view["turns"][0]["source"]["turn"], "turn-1")

                kn = console.knowledge(settings, read_store)
                self.assertEqual(len(kn["skills"]), 1)
                self.assertEqual(kn["skills"][0]["state"], "published")
                self.assertEqual(kn["skills"][0]["verified"], 1)

                dg = console.digest(settings, day="2026-12-03")
                self.assertIn("复盘 1 轮", dg["content"])
                with self.assertRaises(ValueError):
                    console.digest(settings, day="../secret")
                with self.assertRaises(ValueError):
                    console.overview(settings, read_store, project="relative/path")
            finally:
                read_store.close()

    def test_turns_page_matches_full_history_grouping(self):
        from hermes_codex_learning.progress import summarize

        with tempfile.TemporaryDirectory() as temporary:
            tmp = Path(temporary).resolve()
            settings, proj_a, proj_b = self._make_env(tmp)
            store = Store(settings.state)
            try:
                sequence = [
                    ("chat-1", "turn-1", proj_a, "host-1"), ("chat-2", "turn-2", proj_b, "host-1"),
                    ("chat-1", "turn-1", proj_a, "host-1"), ("chat-3", "turn-3", proj_a, "host-2"),
                    ("chat-1", "turn-1", proj_b, "host-1"), ("chat-4", "turn-4", proj_a, "host-1"),
                    ("chat-2", "turn-2", proj_b, "host-1"), ("chat-1", "turn-1", proj_a, "host-2"),
                    ("chat-5", "turn-5", proj_b, "host-1"), ("chat-3", "turn-3", proj_a, "host-2"),
                ]
                for index, (chat, turn, project, host) in enumerate(sequence):
                    store.capture({"hook_event_name": "PostToolUse", "session_id": chat, "turn_id": turn,
                                   "bridge_project": str(project), "bridge_host": host, "n": index})
            finally:
                store.close()
            read_store = ReadStore(settings.state)
            try:
                for project in (None, str(proj_a), str(proj_b)):
                    for limit in (1, 2, 3, 4, 8):
                        where, args = ["json_extract(payload,'$.session_id') IS NOT NULL"], []
                        if project:
                            where.append("json_extract(payload,'$.bridge_project') = ?")
                            args.append(project)
                        expected_rows = read_store.db.execute(
                            "SELECT MIN(rowid) AS cursor FROM events WHERE " + " AND ".join(where)
                            + " GROUP BY json_extract(payload,'$.session_id'), json_extract(payload,'$.turn_id'), "
                              "json_extract(payload,'$.bridge_project'), json_extract(payload,'$.bridge_host') "
                              "ORDER BY cursor DESC LIMIT ?", [*args, limit]).fetchall()
                        after = max(0, expected_rows[-1]["cursor"] - 1) if expected_rows else 0
                        expected = summarize(read_store, project=project, limit=limit, after_cursor=after, now=1)["turns"]
                        original = console.summarize_progress
                        console.summarize_progress = lambda *a, **k: original(*a, now=1, **k)
                        try:
                            actual = console.turns(settings, read_store, project=project, limit=limit)["turns"]
                        finally:
                            console.summarize_progress = original
                        stripped = [{k: v for k, v in item.items() if k != "context"} for item in actual]
                        self.assertEqual(stripped, list(reversed(expected)), (project, limit))
            finally:
                read_store.close()

    def test_enterprise_inactive_boundary_withholds_bodies_and_console_not_in_mcp(self):
        self.assertFalse(any("console" in tool["name"] for tool in mcp.TOOLS))
        with tempfile.TemporaryDirectory() as temporary:
            tmp = Path(temporary).resolve()
            settings, proj_a, _ = self._make_env(tmp, data_policy={"mode": "trusted_enterprise"})
            store = Store(settings.state)
            try:
                store.notice({
                    "id": "rev-ent:result",
                    "kind": "review.finished",
                    "project": str(proj_a),
                    "run_status": "completed",
                    "review_summary": "机密总结正文",
                    "receipt": "机密回执正文",
                })
            finally:
                store.close()
            read_store = ReadStore(settings.state)
            try:
                tl = console.timeline(settings, read_store)
                self.assertIsNone(tl["items"][0]["summary"])
                self.assertNotIn("机密回执正文", tl["items"][0]["receipt"])
            finally:
                read_store.close()

    def test_scoped_storage_counts_only_scoped_project_pending_files(self):
        from hermes_codex_learning.shared_storage import directories
        with tempfile.TemporaryDirectory() as temporary:
            tmp = Path(temporary).resolve()
            home = tmp / "home"
            home.mkdir(parents=True)
            proj_a = tmp / "proj-a"
            proj_a.mkdir()
            settings = Settings(
                home=home,
                project=proj_a,
                source=tmp / "hermes",
                python=Path(sys.executable),
                capture_scope="global",
                checked_publication=True,
                scoped_storage=True,
            )
            # Legacy home/pending/memory file should NOT be counted in scoped_storage mode
            legacy_dir = settings.home / "pending" / "memory"
            legacy_dir.mkdir(parents=True)
            (legacy_dir / "aaaaaaaa.json").write_text(json.dumps({"id": "aaaaaaaa"}))
            # Scoped project pending file SHOULD be counted
            scoped_dir = directories(settings, str(proj_a))[0] / "pending" / "memory"
            scoped_dir.mkdir(parents=True)
            (scoped_dir / "bbbbbbbb.json").write_text(json.dumps({"id": "bbbbbbbb"}))
            store = Store(settings.state)
            store.close()
            read_store = ReadStore(settings.state)
            try:
                ov = console.overview(settings, read_store)
                self.assertEqual(ov["counts"]["pending_memory"], 1)
                self.assertEqual(ov["projects"][0]["pending_memory_count"], 1)
            finally:
                read_store.close()

    def test_overview_prioritizes_open_retries_ahead_of_newer_completed_rows(self):
        with tempfile.TemporaryDirectory() as temporary:
            tmp = Path(temporary).resolve()
            settings, proj_a, _ = self._make_env(tmp)
            store = Store(settings.state)
            now = time.time()
            try:
                with store.db:
                    for idx in range(5):
                        store.db.execute(
                            "INSERT INTO review_retries(id, handle, state, due, payload, updated) VALUES (?,?,?,?,?,?)",
                            (f"done-{idx}", "h1", "completed", None,
                             json.dumps({"project": str(proj_a), "reason": "rate_limit", "last_attempt": f"done-att-{idx}"}),
                             now - idx),
                        )
                    for idx in range(19):
                        store.db.execute(
                            "INSERT INTO review_retries(id, handle, state, due, payload, updated) VALUES (?,?,?,?,?,?)",
                            (f"open-{idx}", "h1", "blocked", None,
                             json.dumps({"project": str(proj_a), "reason": "non_transient", "last_attempt": f"open-att-{idx}"}),
                             now - 1000 - idx),
                        )
            finally:
                store.close()

            read_store = ReadStore(settings.state)
            try:
                ov = console.overview(settings, read_store, now=now)
                self.assertEqual(ov["counts"]["open_retries"], 19)
                open_in_list = [r for r in ov["retries"] if r["state"] == "blocked"]
                self.assertEqual(len(open_in_list), 19)
                self.assertEqual(open_in_list[-1]["attempt_id"], "open-att-18")
            finally:
                read_store.close()

    def test_turns_context_extracts_task_wrappers_reviews_and_respects_boundaries(self):
        with tempfile.TemporaryDirectory() as temporary:
            tmp = Path(temporary).resolve()
            settings, proj_a, _ = self._make_env(tmp)
            store = Store(settings.state)
            now = time.time()
            try:
                # Turn 1: Files-mentioned wrapper + secret scrubbing, reviewed in intent-1
                store.capture({
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "chat-a",
                    "turn_id": "turn-1",
                    "bridge_project": str(proj_a),
                    "bridge_host": "host-1",
                    "bridge_executor": "Codex App",
                })
                # Turn 2: Response annotation wrapper + sidechat relation, reviewed in intent-2 (2-turn batch)
                store.capture({
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "chat-a",
                    "turn_id": "turn-2",
                    "bridge_project": str(proj_a),
                    "bridge_host": "host-1",
                    "bridge_executor": "Codex App",
                })
                # Turn 3: Pending unconsumed UserPromptSubmit with Selected text wrapper
                store.capture({
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "chat-b",
                    "turn_id": "turn-3",
                    "bridge_project": str(proj_a),
                    "bridge_host": "host-1",
                    "bridge_executor": "Codex App",
                    "prompt": "\n# Selected text:\n\n## Selection 1\nMCP 端口连接中断\n\n## My request:\n排查下这个连接问题\n",
                })
                # Turn 4: workflow-v1 metadata-only turn
                store.capture({
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "chat-c",
                    "turn_id": "turn-4",
                    "bridge_project": str(proj_a),
                    "bridge_host": "host-1",
                    "bridge_executor": "Codex App",
                    "bridge_evidence_mode": "workflow-v1",
                })

                key1 = digest(["chat-a", "turn-1"])
                key2 = digest(["chat-a", "turn-2"])
                key4 = digest(["chat-c", "turn-4"])
                with store.db:
                    store.db.execute(
                        "INSERT INTO turns(id, payload, revision, observed_revision, stopped, activity) VALUES (?,?,?,?,?,?)",
                        (key1, json.dumps({
                            "source": {"host": "host-1", "project": str(proj_a), "chat": "chat-a", "turn": "turn-1", "executor": "Codex App"},
                            "user": "\n# Files mentioned by the user:\n\n## snap.png: /tmp/snap.png\n\n## My request:\n核对配置，令牌 Bearer secret-turn-1 应脱敏",
                            "assistant": ":codex-annotation{index=\"1\"} 已完成核对。",
                            "tools": {"t1": {"name": "Bash"}, "t2": {"name": "Bash"}},
                            "status": "completed", "_ended_by": "Stop", "_evidence_mode": "semantic-v2", "coverage": [],
                        }), "r1", "r1", now - 20, now - 20),
                    )
                    store.db.execute(
                        "INSERT INTO turns(id, payload, revision, observed_revision, stopped, activity) VALUES (?,?,?,?,?,?)",
                        (key2, json.dumps({
                            "source": {"host": "host-1", "project": str(proj_a), "chat": "chat-a", "turn": "turn-2", "executor": "Codex App"},
                            "user": "\n# Response annotations:\n<response-annotations>[]</response-annotations>",
                            "assistant": "已按批注调整配置。",
                            "tools": {"t3": {"name": "Bash"}},
                            "host_context": {
                                "relation": {"status": "verified", "kind": "sidechat", "parent_chat": "chat-parent"},
                                "selections": [{"comment": "好的 处理下", "text": "建议调整主复盘推理档位为 high"}],
                            },
                            "status": "completed", "_ended_by": "Stop", "_evidence_mode": "semantic-v2", "coverage": [],
                        }), "r2", "r2", now - 10, now - 10),
                    )
                    store.db.execute(
                        "INSERT INTO turns(id, payload, revision, observed_revision, stopped, activity) VALUES (?,?,?,?,?,?)",
                        (key4, json.dumps({
                            "source": {"host": "host-1", "project": str(proj_a), "chat": "chat-c", "turn": "turn-4", "executor": "Codex App"},
                            "user": "Observed workflow metadata only; task content and command output were withheld.",
                            "assistant": "",
                            "tools": {},
                            "status": "completed", "_ended_by": "Stop", "_evidence_mode": "workflow-v1", "coverage": [],
                        }), "r4", "r4", now - 5, now - 5),
                    )

                store.set("observation-receipt:" + key1, {"handle": "h-a", "revision": 1})
                store.set("observation-receipt:" + key2, {"handle": "h-a", "revision": 2})
                store.set("review-progress:h-a", {"state": "completed", "intent": "intent-2", "revision": 2, "reason": "native_threshold"})
                store.set("review-input:intent-1", {"turns": [{"source": {"chat": "chat-a", "turn": "turn-1"}}], "parent_context": []})
                store.set("review-input:intent-2", {
                    "turns": [{"source": {"chat": "chat-a", "turn": "turn-1"}}, {"source": {"chat": "chat-a", "turn": "turn-2"}}],
                    "parent_context": [{"source": {"chat": "chat-parent", "turn": "p1"}}],
                })
                store.notice({
                    "id": "rev-1:result", "intent_id": "intent-1", "kind": "review.finished",
                    "project": str(proj_a), "source_chat": "chat-a", "reason": "native_threshold",
                    "run_status": "completed", "applied_entities": ["skill:first-skill"],
                    "review_summary": "首轮复盘摘要 Bearer secret-rev-1",
                })
                store.notice({
                    "id": "rev-2:result", "intent_id": "intent-2", "kind": "review.finished",
                    "project": str(proj_a), "source_chat": "chat-a", "reason": "user_correction",
                    "run_status": "completed", "applied_entities": ["skill:second-skill"],
                    "review_summary": "第二轮复盘摘要",
                })
            finally:
                store.close()

            read_store = ReadStore(settings.state)
            try:
                by_turn = {item["source"]["turn"]: item for item in console.turns(settings, read_store, limit=10)["turns"]}
                ctx1 = by_turn["turn-1"]["context"]
                self.assertEqual(ctx1["body_status"], "available")
                self.assertIn("核对配置", ctx1["task"])
                self.assertNotIn("secret-turn-1", ctx1["task"])
                self.assertNotIn("codex-annotation", ctx1["assistant"])
                self.assertEqual(ctx1["tool_count"], 2)
                # Turn 1 must match its own earliest completed review (intent-1), not intent-2.
                self.assertEqual(ctx1["review"]["intent_id"], "intent-1")
                self.assertIn("首轮复盘摘要", ctx1["review"]["summary"])
                self.assertNotIn("secret-rev-1", ctx1["review"]["summary"])
                self.assertEqual(ctx1["review"]["batch_turns"], 1)
                self.assertEqual(ctx1["review"]["applied_entities"], ["skill:first-skill"])

                ctx2 = by_turn["turn-2"]["context"]
                self.assertEqual(ctx2["task"], "批注：好的 处理下")
                self.assertIn("推理档位为 high", ctx2["quote"])
                self.assertEqual(ctx2["relation"], {"kind": "sidechat", "parent_chat": "chat-parent"})
                self.assertEqual(ctx2["review"]["intent_id"], "intent-2")
                self.assertEqual(ctx2["review"]["summary"], "第二轮复盘摘要")
                self.assertEqual(ctx2["review"]["batch_turns"], 2)
                self.assertEqual(ctx2["review"]["parent_turns"], 1)

                ctx3 = by_turn["turn-3"]["context"]
                self.assertEqual(ctx3["task"], "排查下这个连接问题")
                self.assertEqual(ctx3["quote"], "MCP 端口连接中断")

                ctx4 = by_turn["turn-4"]["context"]
                self.assertEqual(ctx4["body_status"], "workflow_only")
                self.assertIsNone(ctx4["task"])

                # Inactive enterprise boundary must withhold all turn & review bodies.
                ent_settings = Settings(
                    home=settings.home, project=proj_a, source=settings.source, python=settings.python,
                    capture_scope="global", checked_publication=True, data_policy={"mode": "trusted_enterprise"},
                )
                ent_by_turn = {item["source"]["turn"]: item for item in console.turns(ent_settings, read_store, limit=10)["turns"]}
                self.assertEqual(ent_by_turn["turn-1"]["context"]["body_status"], "enterprise_withheld")
                self.assertIsNone(ent_by_turn["turn-1"]["context"]["task"])
                self.assertIsNone(ent_by_turn["turn-1"]["context"]["assistant"])
                self.assertIsNone(ent_by_turn["turn-1"]["context"]["review"]["summary"])
            finally:
                read_store.close()


if __name__ == "__main__":
    unittest.main()
