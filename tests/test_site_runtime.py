import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes_codex_learning.site_runtime import bind_site_cli


class SiteRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.source = self.root / "old-source"
        self.binding = self.root / "active-binding.json"
        self.launcher = Path(__file__).resolve().parents[1] / "scripts/site-launcher.py"
        self.calls = []
        def native(repo_root, args=(), **kwargs):
            self.calls.append((repo_root, list(args), kwargs))
            return [sys.executable, "-I", "-c", "raise RuntimeError('no dependency environment is committed')", *args]
        self.native = native
        self.launchers = types.ModuleType("hermes_cli._launchers")
        self.launchers.runtime_command = native
        package = types.ModuleType("hermes_cli")
        package._launchers = self.launchers
        self.modules = patch.dict(sys.modules, {"hermes_cli": package, "hermes_cli._launchers": self.launchers})
        self.modules.start()

    def tearDown(self):
        self.modules.stop()
        self.temporary.cleanup()

    def test_app_gateway_action_uses_verified_launcher_and_preserves_profile(self):
        bind_site_cli(self.source, self.binding, self.launcher)
        args = ["-p", "coder", "gateway", "restart", "--interrupt"]
        cmd = self.launchers.runtime_command(self.source, args)
        self.assertEqual(cmd, [sys.executable, "-I", "-B", str(self.launcher), str(self.binding), *args])
        self.assertEqual(self.calls[-1][1], args)

    def test_foreign_install_and_explicit_native_commands_keep_their_owner(self):
        bind_site_cli(self.source, self.binding, self.launcher)
        for source, kwargs in [(self.root / "other-source", {}), (self.source, {"module": "pm"}),
                               (self.source, {"code": "print(1)"}), (self.source, {"python": "/external/python"}),
                               (self.source, {"home": "/other/home"})]:
            with self.subTest(source=source, kwargs=kwargs):
                cmd = self.launchers.runtime_command(source, ["--help"], **kwargs)
                self.assertEqual(cmd[1:3], ["-I", "-c"])
                self.assertNotIn(str(self.launcher), cmd)

    def test_binding_is_installed_once(self):
        bind_site_cli(self.source, self.binding, self.launcher)
        first = self.launchers.runtime_command
        bind_site_cli(self.source, self.binding, self.launcher)
        self.assertIs(self.launchers.runtime_command, first)

    def test_old_app_action_follows_current_binding_at_child_start(self):
        home = self.root / "home"
        home.mkdir()
        newer = self.root / "new-source"
        for source, version in [(self.source, "old"), (newer, "new")]:
            package = source / "hermes_cli"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("")
            (source / "hermes_bootstrap.py").write_text("")
            (package / "_launchers.py").write_text(
                "import sys\ndef runtime_command(root,args=(),**kwargs):\n"
                "    return [sys.executable,'-I','-c','raise RuntimeError(\\\"no dependency environment is committed\\\")',*args]\n")
            (package / "main.py").write_text(
                "import json,sys\ndef main():\n    print(json.dumps({'version':" + repr(version)
                + ", 'args':sys.argv[1:]}))\n")
        self.binding.write_text(json.dumps({"state": "ready", "source": str(self.source), "python": sys.executable}))
        bind_site_cli(self.source, self.binding, self.launcher)
        args = ["gateway", "restart", "--help"]
        command = self.launchers.runtime_command(self.source, args)
        self.binding.write_text(json.dumps({"state": "ready", "source": str(newer), "python": sys.executable}))
        env = {key: value for key, value in os.environ.items() if key in {"PATH", "SYSTEMROOT", "LANG", "LC_ALL"}}
        env.update(HOME=str(home), HERMES_HOME=str(home), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run(command, cwd=self.root, env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"version": "new", "args": args})

    def test_prepare_site_sets_official_origin_and_release_tag(self):
        import hashlib
        from hermes_codex_learning.site_updates import prepare_site, validate_site

        candidate_dir = self.root / "candidate"
        base_repo = candidate_dir / "source"
        base_repo.mkdir(parents=True)
        git_env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com",
                   "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com"}
        def run_git(repo, *args):
            return subprocess.check_output(["git", "-C", str(repo), *args], env=git_env, text=True).strip()

        run_git(base_repo, "init")
        (base_repo / "scripts").mkdir()
        (base_repo / "scripts/run_tests.sh").write_text("#!/bin/sh\nexit 0\n")
        (base_repo / "scripts/run_tests_parallel.py").write_text("pass\n")
        (base_repo / "app.py").write_text("value = 1\n")
        run_git(base_repo, "add", "-A")
        run_git(base_repo, "commit", "-m", "base")
        base_commit = run_git(base_repo, "rev-parse", "HEAD")

        (base_repo / "tests").mkdir()
        test_file = base_repo / "tests/test_site.py"
        test_file.write_text("assert True\n")
        (base_repo / "app.py").write_text("value = 2\n")
        run_git(base_repo, "add", "-A")
        patch_text = run_git(base_repo, "diff", "--cached") + "\n"
        test_hash = hashlib.sha256(test_file.read_bytes()).hexdigest()
        run_git(base_repo, "reset", "--hard", base_commit)
        test_file.unlink(missing_ok=True)

        site_dir = self.root / "site-migration"
        release_dir = site_dir / "releases/v1.0.0"
        release_dir.mkdir(parents=True)
        patch_path = release_dir / "site.patch"
        patch_path.write_text(patch_text)
        manifest_path = site_dir / "migration.json"
        manifest_path.write_text(json.dumps({"state": "prepared", "source_tree": "abc"}))
        (release_dir / "migration.json").write_text(json.dumps({
            "state": "prepared", "source_tree": "abc", "base_commit": base_commit,
            "patch_path": str(patch_path),
            "patch_sha256": hashlib.sha256(patch_path.read_bytes()).hexdigest(),
            "tests": {"tests/test_site.py": test_hash},
        }))

        updater = types.SimpleNamespace(settings=types.SimpleNamespace(site_manifest=manifest_path))
        recipe = {"tag": "v1.0.0", "base_commit": base_commit,
                  "upstream": "https://github.com/NousResearch/hermes-agent.git"}
        record = {"source": str(base_repo)}
        def command(_name, argv, cwd=candidate_dir, timeout=120):
            subprocess.check_call(argv, cwd=cwd, env=git_env)
        prepare_site(updater, recipe, record, Path(sys.executable), command)
        site_source = candidate_dir / "site-source"
        self.assertEqual(run_git(site_source, "remote", "get-url", "origin"),
                         "https://github.com/NousResearch/hermes-agent.git")
        self.assertEqual(run_git(site_source, "tag", "--points-at", "HEAD"), "v1.0.0")
        validate_site(record)
