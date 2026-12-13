import json
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hermes_codex_learning import library_review as weekly, routing_audit as audit
from hermes_codex_learning.config import Settings
from hermes_codex_learning.review_summary import install_summary_capture, review_tool_guard
from hermes_codex_learning.store import Store, atomic_json, digest


class AutoRoutingTests(unittest.TestCase):
    def test_scoped_reviews_preserve_native_prompt_and_trigger_on_older_runtimes(self):
        self.exercise_review_scope(instance_hook=False)

    def test_runtime_hook_preserves_native_scope_without_replacing_the_global_fork(self):
        self.exercise_review_scope(instance_hook=True)

    def exercise_review_scope(self, *, instance_hook):
        calls = []
        scope = SimpleNamespace(project="/source")
        modules = {
            "agent": types.ModuleType("agent"), "agent.shared_learning_scope": SimpleNamespace(
                current=SimpleNamespace(get=lambda: scope)),
            "tools": SimpleNamespace(write_approval=SimpleNamespace(list_pending=lambda subsystem: [])),
        }
        text = "以后我所有游戏默认分阶段处理音频，除非我本次明确要求。"
        def fork(parent, history, prompt, cfg, run, st, memory, explicit):
            for tool in ("read_file", "search_files"):
                self.assertEqual(review_tool_guard(tool_name=tool)["action"], "block")
            self.assertIsNone(review_tool_guard(tool_name="skill_view"))
            def decide(claim):
                return review_tool_guard(session_id="handle", tool_name="memory",
                                        args={"action": "add", "target": "user", "content": claim})
            calls.append((prompt, memory, decide(text), decide("这次先不用音频。"), decide("助手推测的偏好。")))
        bg = SimpleNamespace(_run_review_fork=fork, _PROMPT_NAME_BY_SCOPE={(False, True): "S", (True, False): "M",
                            (True, True): "B"}, S="embed preferences in skills", M="only memory", B="old combined")
        modules["agent"].background_review = bg
        parent = SimpleNamespace(session_id="handle", _memory_enabled=True, _user_profile_enabled=True)
        def review(handle, source, history, intent):
            base = getattr(bg, bg._PROMPT_NAME_BY_SCOPE[(intent["memory"], intent["skills"])])
            state = SimpleNamespace(result=None)
            prompt = base + "\nretry evidence"
            if instance_hook:
                self.assertIs(bg._run_review_fork, fork)
                self.assertTrue(callable(runtime.review_context))
                context = runtime.review_context(parent, history, prompt, state, intent, source)
            else:
                context = nullcontext(prompt)
            with context as effective:
                bg._run_review_fork(parent, history, effective, {}, None, state, intent["memory"], False)
        runtime = SimpleNamespace(review=review)
        if instance_hook:
            runtime.review_context = None
        with patch.dict(sys.modules, modules), \
                patch("hermes_codex_learning.memory_admission.admit_writes", return_value=nullcontext()) as admit, \
                patch.object(audit, "confirmed_preference",
                side_effect=lambda settings, claim, messages: claim == text):
            install_summary_capture(runtime, SimpleNamespace(uses_scoped_storage=True, data_policy={}))
            for mem, skills, reason in [(False, True, "native_threshold"), (True, False, "idle_flush"),
                                        (True, True, "retry"), (False, True, "user_request"),
                                        (False, True, "retry")]:
                runtime.review("handle", {}, [{"role": "user", "content": text + "这次先不用音频。"}],
                               {"reason": reason, "memory": mem, "skills": skills})
        self.assertIs(bg._run_review_fork, fork)
        self.assertEqual(admit.call_count, 2)
        for (prompt, mem, *_), base, expected in zip(calls, (bg.S, bg.M, bg.B, bg.S, bg.S),
                                                     (False, True, True, False, False), strict=True):
            self.assertTrue(prompt.startswith(base + "\nretry evidence"), prompt)
            self.assertEqual(mem, expected)
            self.assertNotIn("Route all supported parts", prompt)
            if not mem:
                self.assertNotIn("memory(target=", prompt)
                self.assertNotIn("Project memory records", prompt)
        self.assertIsNone(review_tool_guard(tool_name="read_file"))
        for prompt, mem, valid, once, invented in calls[1:3]:
            self.assertIn("Project memory records", prompt)
            self.assertIsNone(valid)
            self.assertEqual((once["action"], invented["action"]), ("block", "block"))

    def test_personal_proposal_requires_the_users_full_preference_in_context(self):
        message = "For this project use blue. I prefer short reports, except for incident reviews."
        complete = "I prefer short reports, except for incident reviews."
        def verify(settings, data):
            self.assertEqual((data["mode"], data["excerpts"]), ("preference_evidence", [message]))
            return {"supported": data["quote"] == complete}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=verify) as call:
            for quote in ["For this project use blue.", "I prefer short reports", complete, "Made-up preference."]:
                self.assertEqual(audit.confirmed_preference(None, quote, [message]), quote == complete)
            self.assertEqual(call.call_count, 3)


class WeeklyTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.src, self.consumer = root / "source", root / "consumer"
        self.src.mkdir()
        self.consumer.mkdir()
        s = Settings(root / "home", self.src, root, Path(sys.executable), capture_scope="global",
                     checked_publication=True, scoped_storage=True, weekly_library_review=True,
                     library_review_consumer=str(self.consumer), native_skill_projection=False)
        self.db = Store(s.state)
        self.addCleanup(self.db.close)
        self.bridge = SimpleNamespace(settings=s, store=self.db)
        self.files = {"SKILL.md": "Compare rendering across hosts. Only this project requires a red scene.",
                      "references/check.md": "The owner explicitly prefers dark screenshots. Compare both captures."}
        self.rec = self.artifact(self.files)
        self.db.set("publications-v1", {"render": self.rec})
        self.db.set("knowledge-index-v1", {"skills": {"render": {"projects": [str(self.src)]}}})
        self.db.set("artifact-read-cache", {"render": self.rec})
        atomic_json(s.state / "context.json", {"skills": [{"name": "render"}]})

    def artifact(self, texts):
        files = {path: audit.checksum(s) for path, s in texts.items()}
        version = digest(files)
        path = self.bridge.settings.home / "learning/artifacts" / version
        for p, text in texts.items():
            (path / p).parent.mkdir(parents=True, exist_ok=True)
            (path / p).write_text(text)
        return {"sources": [str(self.src)], "artifact": {"name": "render", "files": files, "version": version,
                "resource_dir": str(path), "content": texts["SKILL.md"]}}

    def test_inventory_separates_publication_and_newer_private_work_and_covers_attachment(self):
        private = self.artifact({**self.files, "private.txt": "work ahead"})
        self.db.set("artifact-read-cache", {"render": private})
        public_job, work_job = weekly.inventory(self.bridge)
        self.assertNotEqual(public_job["version"], work_job["version"])
        self.assertEqual(weekly.source_docs(self.bridge, public_job), (self.files, {}))
        self.assertIn("private.txt", weekly.source_docs(self.bridge, work_job)[0])
        public_job["plan"] = {"moves": [{"to": "project", "path": "SKILL.md", "quote": "red scene.", "keep": ""}], "issues": {}}
        with patch.object(weekly, "add_memory", return_value={"state": "present"}), patch.object(weekly, "write") as write:
            self.assertEqual(weekly.repair(self.bridge, public_job)["reason"], "private_working_version_differs")
            write.assert_not_called()
        public_job["origins"].append(str(self.consumer))
        self.assertEqual(weekly.repair(self.bridge, public_job)["reason"], "source_attribution_required")

    def test_grounded_plan_and_both_destinations_before_cleanup(self):
        parts = next(audit.batches(self.files))
        plan = {"checked": [0, 1], "moves": [
            {"part": 0, "quote": "Only this project requires a red scene.", "to": "project"},
            {"part": 1, "quote": "The owner explicitly prefers dark screenshots.", "to": "user"}]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=[plan, {"allow": [0, 1], "hold": []}]):
            result = audit.inspect(self.bridge.settings, "published skill", "render", self.files, [str(self.src)])
        job, = weekly.inventory(self.bridge)
        job["plan"] = result
        with patch.object(weekly, "add_memory", side_effect=[{"state": "present"}, {"state": "pending_review"}]) as add:
            outcome = weekly.repair(self.bridge, job)
        self.assertEqual(outcome["state"], "apply")
        self.assertEqual([(c.args[1], c.args[2]) for c in add.call_args_list],
                         [(str(self.src), "memory"), (str(self.src), "user")])
        body = json.loads(self.db.db.execute("SELECT payload FROM shared_writes").fetchone()[0])
        ops = body["args"]["operations"]
        self.assertEqual({op.get("file_path", "SKILL.md"): op.get("file_content", op.get("content")).strip() for op in ops},
                         {"SKILL.md": "Compare rendering across hosts.", "references/check.md": "Compare both captures."})
        with self.assertRaisesRegex(ValueError, "incomplete"):
            audit.validate({**plan, "checked": [0]}, parts, self.files)
        with self.assertRaisesRegex(ValueError, "invalid_source_quote"):
            audit.validate({**plan, "moves": [{"part": 1, "quote": "invented", "to": "user"}]}, parts, self.files)

    def test_timeout_splits_a_large_review_and_checks_every_part(self):
        seen = []
        def classify(settings, request):
            parts = request["parts"]
            if len(parts) > 1:
                raise subprocess.TimeoutExpired("review", 45)
            seen.append(parts[0]["path"])
            return {"checked": [0], "moves": []}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=classify):
            plan = audit.inspect(self.bridge.settings, "published skill", "render", self.files, [str(self.src)])
        self.assertEqual(set(seen), set(self.files))
        self.assertEqual(plan["issues"], {})

    def test_weekly_deadline_restart_and_unreadable_file_are_reported(self):
        lib = weekly.LibraryReview()
        self.addCleanup(lib.close)
        run = {"started_at": 1, "next_due": 1 + weekly.WEEK, "routing_version": weekly.ROUTING_VERSION,
               "phase": "readback", "jobs": [{**weekly.inventory(self.bridge)[0], "state": "clean"}], "readbacks": {}}
        self.db.set(weekly.STATE, run)
        with patch.object(weekly, "readback", side_effect=ValueError("consumer_read_mismatch")) as read:
            for now in (2, 3, 17, 47, 48):
                lib.tick(self.bridge, now)
            self.assertEqual(read.call_count, 3)
        status = weekly.status(self.bridge.settings, self.db)
        self.assertEqual(status["phase"], "attention")
        self.assertTrue(Path(status["report"]).exists())
        self.assertEqual(status["approval_receipts"]["checked_at"], 2)
        restarted = weekly.LibraryReview()
        self.addCleanup(restarted.close)
        with patch.object(restarted, "review_jobs"), patch.object(weekly, "inventory", wraps=weekly.inventory) as inventory:
            restarted.tick(self.bridge, weekly.WEEK)
            inventory.assert_not_called()
            restarted.tick(self.bridge, weekly.WEEK + 1)
            inventory.assert_called_once()
        self.assertEqual(self.db.get(weekly.STATE)["jobs"][0]["state"], "scan")
        self.assertEqual(weekly.status(self.bridge.settings, self.db)["approval_receipts"]["checked_at"], weekly.WEEK + 1)

    def test_late_method_publication_resumes_its_exact_source_after_consumer_verification(self):
        pub, = weekly.inventory(self.bridge)
        pub["state"] = "clean"
        version = pub["version"]
        private = {"name": "project-notes", "kind": "project skill", "state": "needs_review", "receipts": [
            {"state": "awaiting_publication", "name": "render", "version": version}]}
        run = {"phase": "readback", "started_at": 1, "readback_started": 2, "jobs": [pub, private],
               "readbacks": {"render": {"state": "verified", "version": version}}}
        lib = weekly.LibraryReview()
        self.addCleanup(lib.close)
        lib.verify(self.bridge, run, 3)
        self.assertEqual((run["phase"], private["state"]), ("reviewing", "apply"))
        private["state"], run["phase"] = "needs_review", "readback"
        lib.verify(self.bridge, run, 4)
        self.assertEqual((run["phase"], private["state"]), ("attention", "needs_review"))
        private["receipts"] = [{"state": "awaiting_publication", "name": "other-name", "version": "alias"}]
        self.db.set("publication-decisions", {"other-name": {"reason": "duplicate_of:render", "version": "alias"}})
        lib.verify(self.bridge, run, 5)
        self.assertEqual((run["phase"], private["state"]), ("reviewing", "apply"))

    def test_method_extraction_reuses_identical_published_text_under_a_different_name(self):
        text = "Compare totals on both devices and verify the recorded values."
        doc = "---\nname: original\ndescription: Totals\nlearning_scope: global_candidate\n---\n\n" + text + "\n"
        self.db.set("publications-v1", {"original": self.artifact({"SKILL.md": doc})})
        move = {"name": "learned-different-name", "description": "Compare device totals", "quote": text, "keep": ""}
        with patch.object(weekly, "readback", return_value={"state": "verified"}) as read, patch.object(weekly, "write") as write:
            result = weekly.method_candidate(self.bridge, str(self.src), move, {})
        self.assertEqual((result["state"], result["name"]), ("present", "original"))
        self.assertEqual(read.call_args.args[1], "original")
        write.assert_not_called()

    def test_completed_source_receipt_survives_restart_with_its_verified_version(self):
        job, = weekly.inventory(self.bridge)
        ops = [{"action": "write_file", "name": job["name"], "file_path": "references/check.md",
                "file_content": "Compare both captures."}]
        args = {"action": "patch", "name": job["name"], "operations": ops}
        receipt = weekly.write(self.bridge, str(self.src), "skills", args, job["version"], weekly.source_id(job), source=job)
        job["receipts"] = [{"state": "present"}, receipt]
        self.assertEqual(weekly.written_source(self.bridge, job)["receipts"], job["receipts"])
        changed = self.artifact({**self.files, "references/check.md": ops[0]["file_content"]})["artifact"]
        self.bridge.api = object()
        self.db.db.execute("UPDATE shared_writes SET state='applied', result=? WHERE id=?",
                           (json.dumps({"version": changed["version"]}), receipt["request_id"]))
        with patch.object(weekly.native_reads, "skill", return_value=changed):
            verified = weekly.written_source(self.bridge, job)
        self.assertEqual(verified["corrected_version"], changed["version"])
        self.assertEqual(verified["receipts"], [{"state": "present"},
                         {**receipt, "state": "applied", "version": changed["version"]}])

    def test_concurrent_memory_change_is_scanned_at_the_new_version_without_replaying_the_old_plan(self):
        old = {"kind": "project memory", "name": "MEMORY.md", "origins": [str(self.src)], "version": "before",
               "state": "needs_review", "reason": "memory_changed", "plan": {"moves": [{"to": "user"}]}}
        fresh = {"kind": "project memory", "name": "MEMORY.md", "origins": [str(self.src)], "version": "after",
                 "state": "scan", "files": {"entry": "sha"}}
        run = {"jobs": [old], "phase": "attention"}
        with patch.object(weekly, "inventory", return_value=[fresh]):
            self.assertTrue(weekly.revisit_changed_sources(self.bridge, run))
            self.assertFalse(weekly.revisit_changed_sources(self.bridge, run))
        self.assertEqual((run["phase"], old["state"], old["replaced_by"]), ("reviewing", "superseded", "after"))
        self.assertEqual(run["jobs"][1], {**fresh, "refresh_count": 1})

    def test_readback_rejects_source_scope_or_wrong_attachment_bytes(self):
        a = self.rec["artifact"]
        calls = []
        def rpc(kind, params):
            self.assertEqual(params["cwd"], str(self.consumer))
            if kind == "context":
                return {"project": str(self.consumer), "skills": [{"name": "render", "scope": "global",
                        "artifact_version": a["version"]}]}
            self.assertEqual(params["artifact_version"], a["version"])
            path = params["file_path"]
            calls.append(path)
            return {"scope": "global", "source_projects": [], "source_ids": [digest(str(self.src))],
                    "request_project": params["cwd"], "version": a["version"], "files": a["files"],
                    "content_hash": a["files"][path], "content": self.files[path], "delivery_token": "read"}
        self.bridge.rpc = rpc
        self.assertEqual(weekly.readback(self.bridge, "render", self.rec)["state"], "verified")
        self.assertEqual(set(calls), set(self.files))
        self.files["references/check.md"] = "stale"
        with self.assertRaisesRegex(ValueError, "consumer_read_mismatch"):
            weekly.readback(self.bridge, "render", self.rec)

    def test_native_pending_and_closed_proposal_are_not_reissued(self):
        bridge = self.bridge
        project = str(self.src)
        args = {"target": "user", "action": "add", "content": "For future reports I prefer tables."}
        with patch.object(weekly.shared_storage, "_entries", return_value=[]), patch.object(
                weekly.shared_storage, "_pending", return_value={"records": [{"id": "staged", "payload": args}]}):
            self.assertEqual(weekly.add_memory(bridge, project, "user", args["content"])["pending_id"], "staged")
        with patch.object(weekly.shared_storage, "_entries", return_value=[]), patch.object(
                weekly.shared_storage, "_pending", return_value={"records": []}):
            weekly.add_memory(bridge, project, "user", args["content"])
            with self.db.db:
                self.db.db.execute("UPDATE shared_writes SET state='pending_review',result=?", (json.dumps({"pending_id": "closed"}),))
            self.assertEqual(weekly.add_memory(bridge, project, "user", args["content"])["reason"],
                             "proposal_closed_without_current_entry")
        self.assertEqual(self.db.db.execute("SELECT count(*) FROM shared_writes").fetchone()[0], 1)

    def test_upstream_tool_defaults_are_not_local_learning_and_private_attachment_is_reviewed(self):
        base = self.bridge.settings.source / "skills" / "tools" / "render"
        base.mkdir(parents=True)
        upstream = "This tool sets the minimum to 0.15 by default."
        (base / "SKILL.md").write_text(upstream)
        local = "Only the source project requires a red scene."
        texts = {"SKILL.md": upstream, "references/notes.txt": local}
        def classify(settings, request):
            self.assertEqual([p["path"] for p in request["parts"]], ["references/notes.txt"])
            if request["mode"] == "scope_audit_check":
                return {"allow": [0], "hold": []}
            return {"checked": [0], "moves": [{"part": 0, "to": "project", "quote": local}]}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=classify):
            plan = audit.inspect(self.bridge.settings, "project skill", "render", texts, [str(self.src)])
        self.assertEqual(plan["verified_upstream_files"], ["SKILL.md"])
        self.assertEqual(plan["moves"][0]["quote"], local)
        self.assertTrue(audit.editable_resource("data.json", '{"note":"local","value":1}', '{"note":"","value":1}'))
        self.assertFalse(audit.editable_resource("data.json", '{"note":"local"}', '{}'))
        self.assertTrue(audit.editable_resource("tool.py", "# local note\nx=1", "#\nx=1"))
        self.assertFalse(audit.editable_resource("tool.py", "x=1", "x=2"))
