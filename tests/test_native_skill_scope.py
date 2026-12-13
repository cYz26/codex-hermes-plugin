"""A scoped review must never reuse the profile's unfiltered skills index."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class NativeSkillScopeTests(unittest.TestCase):
    @unittest.skipUnless(os.getenv("HERMES_LEARNING_NATIVE_SOURCE"), "Requires a native candidate")
    def test_filtered_catalog_does_not_reuse_warm_prompt_or_snapshot(self):
        source = Path(os.environ["HERMES_LEARNING_NATIVE_SOURCE"]).resolve()
        # Historical runtimes rely on the bridge's compatibility wrapper. The
        # scoped review probe exercises that path separately.
        if "self.review_context" not in (source / "agent/learning_runtime.py").read_text():
            self.skipTest("Historical adapter predates the per-runtime review context")
        with tempfile.TemporaryDirectory() as tmp:
            environment = {k: os.environ[k] for k in ("HOME", "PATH", "LANG") if k in os.environ}
            environment["HERMES_HOME"] = tmp
            run = subprocess.run([sys.executable, "-I", "-B", __file__, "--fixture", str(source)],
                                 env=environment, cwd=tmp, capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stdout[-1200:] + run.stderr[-1800:])


def check_scope():
    from agent import prompt_builder as prompts
    from agent.shared_learning_scope import Scope, use
    from tools.skills_tool import skills_list, skill_view

    home = Path.cwd()
    if Path(os.environ["HERMES_HOME"]).resolve() != home:
        raise RuntimeError("Expected an isolated fixture home")
    for name in ("private-fixture", "published-fixture"):
        path = home / "skills" / "draft-category" / name
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: draft-description\n---\ndraft-body\n")

    def read(name, file_path=None):
        if name == "published-fixture":
            return {"success": True, "content": "approved-body", "version": "v1", "read_only": True}
        return {"success": False, "error": "out of scope"}

    unscoped = prompts.build_skills_system_prompt()
    assert "private-fixture" in unscoped and "draft-description" in unscoped
    snapshot = home / ".skills_prompt_snapshot.json"
    original = snapshot.read_bytes()
    scope = Scope(None, None, None, "fixture", visible_skill=lambda name: name == "published-fixture",
                  load_skill=read)
    with use(scope):
        assert not prompts.build_skills_system_prompt()  # warm in-process index
        prompts.clear_skills_system_prompt_cache()
        assert not prompts.build_skills_system_prompt()  # on-disk profile snapshot
        listing = skills_list()
        assert [entry["name"] for entry in json.loads(listing)["skills"]] == ["published-fixture"]
        assert "draft-" not in listing
        assert json.loads(skill_view("published-fixture"))["content"] == "approved-body"
        assert not json.loads(skill_view("private-fixture"))["success"]
    assert snapshot.read_bytes() == original
    assert prompts.build_skills_system_prompt() == unscoped


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--fixture":
        sys.path.insert(0, sys.argv[2])
        check_scope()
    else:
        unittest.main()
