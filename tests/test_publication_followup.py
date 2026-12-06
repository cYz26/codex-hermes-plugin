import hashlib
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hermes_codex_learning import publication_followup as follow, publication_guardian as guardian
from hermes_codex_learning.store import Store


def checksum(text):
    return hashlib.sha256(text.encode()).hexdigest()


class PublicationFollowupTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.settings = SimpleNamespace(home=root, state=root / "bridge", official_source=None)
        self.body = "---\nname: portable\ndescription: 'read --- compare'\n---\nThe result always matches.\n"
        data = {"SKILL.md": self.body, "references/check.txt": "Check expected output. Check expected output.",
                "templates/inputs.json": "{}"}
        files = {path: checksum(text) for path, text in data.items()}
        self.request = {"mode": "autonomous", "name": "portable", "candidate": files, "previous": files,
                        "baseline": files, "documents": {files[path]: text for path, text in data.items()}, "diff": {}}
        self.edit = {"path": "SKILL.md", "old": "always matches", "new": "matches when the inputs agree"}
        self.revise = {"verdict": "REVISE", "reason": "documentation_fix", "edits": [self.edit]}
        self.approve = {"verdict": "APPROVE", "reason": "adjacent_read_only"}

    def test_adjacent_approval_and_owner_decisions_have_separate_contracts(self):
        human = {"verdict": "ESCALATE", "reason": "permissions_changed", "issue": "write-project-stores",
                 "question": "是否允许写回项目存储？"}
        for decision in (self.approve, human):
            self.assertEqual(follow.review(self.settings, self.request, Mock(return_value=decision)), decision)
        for invalid in ({**self.approve, "reason": "scope_changed"}, {**human, "issue": None},
                        {**human, "question": ""}):
            with self.assertRaises(ValueError):
                follow.checked_result(invalid)

    def test_evidence_and_complete_revised_package_are_independently_checked(self):
        evidence = {"path": "docs/source.md", "text": "Only matching inputs produce a matching result."}
        verify = {"verdict": "VERIFY", "reason": "evidence_unclear", "queries": ["docs/source.md"]}
        invoke = Mock(side_effect=[verify, self.revise, self.approve])
        with patch.object(follow, "public_evidence", return_value=[evidence]):
            outcome = follow.review(self.settings, self.request, invoke)
        revised = invoke.call_args.args[1]
        self.assertEqual(revised["evidence"], [evidence])
        self.assertEqual(revised["original_candidate"], self.request["candidate"])
        self.assertEqual(revised["baseline"], self.request["baseline"])
        self.assertEqual(outcome["verified_files"], revised["candidate"])
        self.assertEqual(outcome["verified_reason"], "adjacent_read_only")
        self.assertEqual((outcome["verdict"], outcome["edits"]), ("REVISE", [self.edit]))
        self.assertEqual(outcome["evidence"], [{"path": "docs/source.md", "excerpt_sha256": checksum(evidence["text"])}])
        self.assertEqual(self.request["documents"][self.request["candidate"]["SKILL.md"]], self.body)
        self.assertIn("when the inputs agree", revised["documents"][revised["candidate"]["SKILL.md"]])

    def test_unverified_edits_and_exhausted_lookups_stay_in_background(self):
        hold = {"verdict": "HOLD", "reason": "documentation_fix"}
        revert = {**self.edit, "old": self.edit["new"], "new": self.edit["old"]}
        native = {"verdict": "ESCALATE", "reason": "metadata_changed"}
        for second in (hold, native, {**self.revise, "edits": [revert]}):
            result = follow.review(self.settings, self.request, Mock(side_effect=[self.revise, second]))
            self.assertEqual(result, hold)
        verify = {"verdict": "VERIFY", "reason": "evidence_unclear", "queries": ["Unavailable"]}
        invoke = Mock(return_value=verify)
        with patch.object(follow, "evidence_catalog", return_value={"paths": ["docs/source.md"]}):
            result = follow.review(self.settings, self.request, invoke)
        self.assertEqual(result, {"verdict": "HOLD", "reason": "evidence_unclear"})
        self.assertEqual([call.args[1].get("lookups_remaining") for call in invoke.call_args_list], [None, 2, 1, 0])
        with patch.object(guardian, "run_auxiliary", side_effect=ValueError("bad output")):
            self.assertEqual(guardian.run_guardian(self.settings, self.request),
                             {"verdict": "HOLD", "reason": "review_unavailable"})

    def test_editorial_write_requires_a_unique_body_anchor_and_an_existing_text_resource(self):
        attempts = [("SKILL.md", "compare"), ("SKILL.md", "absent"),
                    ("references/check.txt", "Check expected output."), ("templates/inputs.json", "{}"),
                    ("../SKILL.md", self.body), ("tools/entry.py", "example")]
        for path, old in attempts:
            with self.subTest(path=path, old=old), self.assertRaises(ValueError):
                follow.amended(self.request, [{"path": path, "old": old, "new": "replacement"}])

    def test_only_a_decision_confirmed_on_the_original_survives_an_abandoned_edit(self):
        human = {"verdict": "ESCALATE", "reason": "scope_changed", "issue": "publish-receipts",
                 "question": "是否允许发布回执？"}
        for confirmation, expected in [(human, "ESCALATE"), (self.approve, "HOLD")]:
            invoke = Mock(side_effect=[self.revise, human, confirmation])
            result = follow.review(self.settings, self.request, invoke)
            self.assertEqual(result["verdict"], expected)
            self.assertNotIn("edits", result)
            self.assertEqual(invoke.call_args.args[1]["candidate"], self.request["candidate"])

    def test_only_current_public_citations_with_matching_bytes_supply_evidence(self):
        store = Store(self.settings.state)
        self.addCleanup(store.close)
        records, refs = {}, []
        for name in ("public", "private", "enterprise", "withdrawn", "withheld", "tampered", "missing", "unrelated"):
            version = checksum(name)
            where = self.settings.home / "learning/artifacts" / version
            where.mkdir(parents=True)
            text = "Verified " + name
            (where / "SKILL.md").write_text("Changed afterwards" if name == "tampered" else text)
            record = {"artifact": {"version": version, "resource_dir": str(where), "files": {"SKILL.md": checksum(text)}},
                      "check": {"allowed": name != "private"}}
            if name == "enterprise":
                record["check"]["boundary_id"] = "enterprise"
            if name == "withdrawn":
                store.set("publication-rollbacks-v1", {name: {version: {}}})
            if name == "withheld":
                with store.db:
                    store.db.execute("INSERT INTO withheld_versions VALUES (?,?,?)", (name, version, "fixture"))
            if name != "missing":
                records[name] = record
            if name != "unrelated":
                refs.append(f"hermes-artifact:{version}:SKILL.md")
        store.set("publications-v1", records)
        request = {**self.request, "candidate": {"SKILL.md": "citations"}, "documents": {"citations": "\n".join(refs)}}
        actual = follow.cited_evidence(self.settings, request)
        self.assertEqual([(e["text"], e["sha256"]) for e in actual], [("Verified public", checksum("Verified public"))])

    def test_source_lookup_uses_an_immutable_release_blob_and_only_documented_roots(self):
        repo = self.settings.home / "upstream"
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL).decode().strip()
        git("init")
        (repo / "tools").mkdir()
        path = repo / "tools/example.py"
        path.write_text("def example(): return 'pinned'\n")
        (repo / "local.txt").write_text("private working copy")
        git("add", "tools/example.py")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "pinned fixture")
        commit = git("rev-parse", "HEAD")
        path.write_text("uncommitted change")
        hostile_catalog = {**self.request, "source_catalog": {"paths": ["local.txt", "../local.txt"]}}
        self.assertIsNone(follow.release_source(self.settings, self.request))
        with patch.object(follow, "release_source", return_value=(repo, "v0.0.1", commit)):
            found = follow.public_evidence(self.settings, hostile_catalog,
                                           ["tools/example.py#example", "../local.txt", "local.txt", "tools/../local.txt"])
        self.assertEqual([(e["path"], e["commit"], e["text"]) for e in found],
                         [("tools/example.py", commit, "def example(): return 'pinned'")])

    def test_queued_revision_yields_to_changed_source_policy_or_operator(self):
        from hermes_codex_learning import publication_review
        store = Store(self.settings.state)
        self.addCleanup(store.close)
        project, name, version = str(self.settings.home), "portable", "v1"
        self.settings.uses_scoped_storage = self.settings.checked_publication = True
        self.settings.project_for = lambda path: path
        self.settings.data_policy = {}
        current = {"name": name, "version": version, "files": self.request["candidate"]}
        identity = publication_review.identity(name, current, [project])
        mode = guardian.change_mode(store, "autonomous")
        proof = {"candidate": identity, "generation": mode["generation"], "policy_version": guardian.POLICY_VERSION,
                 "verdict": "REVISE", "last_operator_review": None, "previous_version": None, "baseline_version": None}
        store.set("publication-guardian:ticket", proof)
        store.set("knowledge-index-v1", {"skills": {name: {"projects": [project]}}})
        bridge = SimpleNamespace(store=store, settings=self.settings, api=Mock(), publication_lock=threading.Lock())
        body = {"source": {"turn": "ticket"}, "operation": "skills", "base": version, "args": {"name": name}}
        native = SimpleNamespace(skill_manager_tool=Mock(_skill_mutation_lock=lambda _: nullcontext()),
                                 skill_provenance=Mock())
        bridge.api.read.return_value = current
        with patch.dict(sys.modules, {"tools": native}), patch("hermes_codex_learning.shared_storage._apply_skill") as write:
            guardian.change_mode(store, "manual")
            self.assertEqual(follow.apply_revision(bridge, project, body)[0], "conflict")
            guardian.change_mode(store, "autonomous")
            self.assertEqual(follow.apply_revision(bridge, project, body)[0], "conflict")
            store.set(guardian.POLICY, mode)
            self.assertEqual(follow.apply_revision(bridge, project, {**body, "base": "stale"})[0], "conflict")
            store.set("publication-reviews-v1", {name: {**identity, "decision": "keep_project", "review_hash": "human"}})
            self.assertEqual(follow.apply_revision(bridge, project, body)[0], "conflict")
            store.set("publication-reviews-v1", {})
            with patch.object(follow, "revision_arguments", return_value={"name": name, "action": "patch"}):
                self.assertEqual(follow.apply_revision(bridge, project, body)[0], "conflict")
            write.assert_not_called()
