import json
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes_codex_learning.config import Settings
from hermes_codex_learning.native_projection import (
    list_readonly_view_skills,
    readonly_agents_view_root,
    sync_published_skills,
)
from hermes_codex_learning.shared_storage import _skill_filters, read_hermes_native_memories, scoped_context
from hermes_codex_learning.store import Store


class CrossLineSharingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "pilot"
        self.hermes_home = self.root / "hermes-native"
        self.codex_skills = self.root / "agents-skills"
        self.project = self.root / "repo"
        for d in (self.home, self.hermes_home / "skills", self.hermes_home / "memories",
                  self.codex_skills, self.project):
            d.mkdir(parents=True)
        self.settings = Settings(
            home=self.home, project=self.project, source=self.root / "src",
            python=Path(sys.executable), capture_scope="global", checked_publication=True,
            scoped_storage=True, codex_skills_dir=self.codex_skills,
            hermes_native_home=self.hermes_home,
        )
        self.store = Store(self.settings.state)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_review_catalog_does_not_advertise_a_private_revision_of_a_published_skill(self):
        name = "shared-checks"
        self.store.set("knowledge-index-v1", {"skills": {name: {"projects": ["/owner"]}}})
        approved = {"name": name, "version": "catalog-1", "description": "Shared guidance"}
        self.store.set("publications-v1", {name: {
            "check": {"allowed": True}, "artifact": {"version": "v1"}, "catalog_entry": approved,
        }})
        entry = dict(approved)
        bridge = types.SimpleNamespace(settings=self.settings, store=self.store,
            api=types.SimpleNamespace(read=lambda **_: {"skills": [entry]}))
        self.assertTrue(_skill_filters(bridge, str(self.project))[1](name))
        entry.update(version="catalog-2", description="New private material")
        _, visible, read = _skill_filters(bridge, str(self.project))
        self.assertFalse(visible(name))
        self.assertTrue(_skill_filters(bridge, "/owner")[1](name))
        with patch("hermes_codex_learning.skill_reads.load", return_value={
                "content": "Shared guidance", "files": {"SKILL.md": "abc"}, "version": "v1"}):
            self.assertEqual(read(name)["content"], "Shared guidance")

        entry.clear()
        entry["name"] = name
        self.store.set("publications-v1", {name: {"check": {"allowed": True}}})
        self.assertFalse(_skill_filters(bridge, str(self.project))[1](name))

    def test_sync_projects_hermes_agent_skills_and_builds_readonly_agents_view(self):
        # 1) An enterprise skill in ~/.agents/skills (writable)
        ent = self.codex_skills / "enterprise-cli"
        ent.mkdir()
        (ent / "SKILL.md").write_text("---\nname: enterprise-cli\ndescription: corp\n---\nbody\n")

        # 2) Line A skills: one bundled (ignored), one agent-created (projected)
        (self.hermes_home / "skills/.bundled_manifest").write_text("bundled-skill:abc123\n")
        bundled = self.hermes_home / "skills/bundled-skill"
        bundled.mkdir()
        (bundled / "SKILL.md").write_text("---\nname: bundled-skill\ndescription: b\n---\n")
        agent_skill = self.hermes_home / "skills/my-hermes-skill"
        agent_skill.mkdir()
        (agent_skill / "SKILL.md").write_text("---\nname: my-hermes-skill\ndescription: learned\n---\nsteps\n")
        (self.hermes_home / "skills/.usage.json").write_text(json.dumps({
            "my-hermes-skill": {"created_by": "agent"},
            "bundled-skill": {"created_by": "agent"},
        }))

        summary = sync_published_skills(self.settings, self.store)
        self.assertEqual(summary["hermes_native_skills"]["projected"], ["my-hermes-skill"])
        projected_link = self.codex_skills / "my-hermes-skill"
        self.assertTrue(projected_link.is_symlink())
        self.assertFalse((self.codex_skills / "bundled-skill").exists())

        view_dir = readonly_agents_view_root(self.settings)
        self.assertEqual(set(summary["readonly_agents_view"]["skills"]), {"enterprise-cli", "my-hermes-skill"})
        self.assertEqual(list_readonly_view_skills(self.settings), {"enterprise-cli", "my-hermes-skill"})

        # Verify OS-enforced read-only permissions (0444 file, 0555 dir) on enterprise skill view
        ent_view = (view_dir / "enterprise-cli").resolve()
        self.assertEqual(stat.S_IMODE((ent_view / "SKILL.md").stat().st_mode), 0o444)
        self.assertEqual(stat.S_IMODE(ent_view.stat().st_mode), 0o555)

        # Verify _skill_filters makes readonly view skills visible to review but non-editable
        fake_bridge = types.SimpleNamespace(
            settings=self.settings, store=self.store,
            api=types.SimpleNamespace(read=lambda kind: {"skills": []}),
        )
        can_edit, visible, load_skill = _skill_filters(fake_bridge, str(self.project))
        self.assertTrue(visible("enterprise-cli"))
        self.assertTrue(visible("my-hermes-skill"))
        self.assertFalse(can_edit("patch", "enterprise-cli", None))
        self.assertFalse(can_edit("patch", "my-hermes-skill", None))
        self.assertIsNone(load_skill("enterprise-cli"))

        # Verify removing Line A skill unlinks it cleanly from Codex skills & readonly view
        (agent_skill / "SKILL.md").unlink()
        agent_skill.rmdir()
        sync_published_skills(self.settings, self.store)
        self.assertFalse(projected_link.exists() or projected_link.is_symlink())
        self.assertEqual(list_readonly_view_skills(self.settings), {"enterprise-cli"})

    def test_scoped_context_attaches_hermes_native_memories_readonly(self):
        (self.hermes_home / "memories/USER.md").write_text("Prefers concise Chinese replies.\n")
        (self.hermes_home / "memories/MEMORY.md").write_text("Gateway uses port 11863.\n")
        mems = read_hermes_native_memories(self.settings)
        self.assertEqual(mems["USER.md"], "Prefers concise Chinese replies.")
        self.assertEqual(mems["MEMORY.md"], "Gateway uses port 11863.")

        with patch("hermes_codex_learning.shared_storage._raw_entries", return_value=[]):
            ctx = scoped_context(
                self.settings, self.store,
                {"memories": {}, "skills": [], "publications": {}, "bridge_provenance": {}},
                str(self.project), "gateway",
            )
        self.assertEqual(ctx["hermes_native_memories"]["USER.md"], "Prefers concise Chinese replies.")
        self.assertEqual(ctx["hermes_native_memories"]["MEMORY.md"], "Gateway uses port 11863.")
        self.assertEqual(ctx["memories"], {})
