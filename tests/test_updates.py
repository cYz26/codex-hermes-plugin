import io
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hermes_codex_learning import supervisor
from hermes_codex_learning.config import Settings
from hermes_codex_learning.store import atomic_json, digest
from hermes_codex_learning.updates import (UpdateError, Updater, assess_changes, catalog, exclusive,
                                          file_hash, review_gate, source_seal, version)
from hermes_codex_learning.supervisor import Supervisor, Worker, restore, snapshot
from hermes_codex_learning.official_runtime import verify_update_target


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.settings = Settings(self.home, self.root, self.root / "old", Path(sys.executable))
        self.updater = Updater(self.settings)

    def tearDown(self):
        self.temp.cleanup()

    def test_numeric_stable_versions_and_no_command_or_path_in_tag(self):
        self.assertGreater(version("v0.23.10"), version("v0.23.9"))
        for value in ("v0.23.0-rc.1", "main", "../v0.23.0", "v0.23.0;exit", "v01.2.3", None):
            with self.assertRaises(UpdateError):
                version(value)

    def test_policy_rejects_invalid_modes_and_nonfinite_schedule(self):
        for fields in ({"update_mode": "force"}, {"update_interval": 0}, {"update_interval": float("nan")}):
            with self.assertRaises(ValueError):
                replace(self.settings, **fields)

    def test_large_learning_diff_requires_research_not_automatic_redesign_classification(self):
        release = {"tag": "v0.99.0"}
        comparison = {"files": [{"filename": "agent/background_review.py", "status": "modified",
                                  "additions": 180, "deletions": 90}]}
        with patch.object(Updater, "current", return_value="v0.22.7"):
            result = self.updater.check(fetch=lambda _: release, compare=lambda *_: comparison)
        self.assertEqual(result["state"], "mechanism_review_required")
        self.assertTrue(result["assessment"]["changed_mechanisms"])
        self.assertFalse((self.updater.directory / "request.json").exists())

    def test_truncated_comparison_cannot_qualify_as_no_mechanism_changes(self):
        comparison = {"files": [{"filename": f"docs/{i}", "status": "modified"} for i in range(300)]}
        result = assess_changes(comparison, current="v0.22.7", target="v0.23.0")
        self.assertEqual(result["state"], "mechanism_review_required")
        self.assertTrue(result["comparison_may_be_truncated"])

    def test_renamed_mechanism_is_not_hidden_by_its_new_path(self):
        result = assess_changes({"files": [{"filename": "new/engine.py", "previous_filename": "agent/curator.py",
                                           "status": "renamed", "additions": 0, "deletions": 0}]},
                                current="v0.22.7", target="v0.23.0")
        self.assertEqual(result["state"], "mechanism_review_required")

    def test_redesign_recipe_is_not_allowed_before_plan_agreement(self):
        recipe = {"tag": "v0.23.0", "mechanism_review": {"classification": "redesign_required", "reason": "new flow"}}
        with self.assertRaises(UpdateError):
            review_gate(recipe)
        recipe["mechanism_review"]["classification"] = "adapted"
        with self.assertRaises(UpdateError):
            review_gate(recipe)
        recipe["mechanism_review"]["agreed_plan"] = "docs/user-agreed-migration.md"
        review_gate(recipe)

    def test_network_failure_keeps_previous_success_and_live_settings(self):
        atomic_json(self.updater.status_path, {"last_successful_check": 42, "state": "current"})
        marker = self.home / "bridge.json"
        marker.write_text("unchanged")
        with patch.object(Updater, "current", return_value="v0.22.7"):
            result = self.updater.check(fetch=lambda _: (_ for _ in ()).throw(TimeoutError("offline")))
        self.assertEqual(result["state"], "check_failed")
        self.assertEqual(result["last_successful_check"], 42)
        self.assertEqual(marker.read_text(), "unchanged")

    def test_single_owner_and_unknown_release_do_not_create_candidates(self):
        with exclusive(self.updater.lock):
            with self.assertRaises(UpdateError):
                self.updater.check()
        with self.assertRaises(UpdateError):
            self.updater.prepare("v99.0.0")
        self.assertFalse((self.updater.directory / "candidates").exists())

    def test_plan_required_never_stages_or_activates_in_auto_mode(self):
        updater = Updater(replace(self.settings, auto_adapt=True))
        result = {"state": "plan_required", "latest": {"tag": "v0.99.0"},
                  "assessment": {"reason": "storage migration requires an agreed plan"}}
        with patch.object(updater, "check", return_value=result), \
                patch.object(updater, "prepare") as prepare, patch.object(updater, "request") as request, \
                patch("hermes_codex_learning.adaptation.Adapter.run") as adapt:
            self.assertEqual(updater.cycle(), result)
        adapt.assert_not_called()
        prepare.assert_not_called()
        request.assert_not_called()

    def test_check_mode_does_not_build_and_failed_candidate_does_not_activate(self):
        available = {"state": "available", "latest": {"tag": "v0.23.0"}}
        updater = Updater(replace(self.settings, update_mode="check"))
        with patch.object(updater, "check", return_value=available), patch.object(updater, "prepare") as prepare:
            updater.cycle()
            prepare.assert_not_called()
        with patch.object(self.updater, "check", return_value=available), \
                patch.object(self.updater, "prepare", return_value={"state": "failed"}), patch.object(self.updater, "request") as request:
            self.updater.cycle()
            request.assert_not_called()

    def test_automatic_research_only_advances_after_independent_verification(self):
        updater = Updater(replace(self.settings, auto_adapt=True))
        research = {'state': 'mechanism_review_required', 'latest': {'tag': 'v0.99.0'}}
        available = {'state': 'available', 'latest': {'tag': 'v0.99.0'}}
        with patch.object(updater, 'check', side_effect=[research, available]), \
                patch('hermes_codex_learning.adaptation.Adapter.run', return_value={'state': 'verified'}) as adapt, \
                patch.object(updater, 'prepare', return_value={'state': 'ready'}) as prepare, \
                patch.object(updater, 'request', return_value={'state': 'queued'}) as request:
            updater.cycle()
        adapt.assert_called_once_with('v0.99.0')
        prepare.assert_called_once_with('v0.99.0')
        request.assert_called_once_with('apply', automatic=True)

    def test_official_app_change_can_be_followed_without_fetching_a_release(self):
        updater = Updater(replace(self.settings, official_source=self.root / "hermes-agent"))
        commit = catalog()["v0.23.0"]["base_commit"]
        with patch.object(updater, "current", return_value="v0.22.7"), \
                patch("hermes_codex_learning.updates.git", return_value=commit), \
                patch("hermes_codex_learning.official_runtime.inspect_official",
                      return_value={"python": "/official/venv/bin/python", "stamp": "published"}):
            result = updater.check(installed_only=True, fetch=lambda _: self.fail("unexpected network check"))
        self.assertEqual(result["state"], "available")
        self.assertEqual(result["target"], "v0.23.0")
        self.assertEqual(result["official"]["stamp"], "published")

    def run_update_schedule(self, *, ticks, last_remote, offline=False, mode="auto"):
        config = self.home / "bridge.json"
        atomic_json(config, {"home": str(self.home), "project": str(self.root), "source": str(self.root / "old"),
                             "python": sys.executable, "updates": {"mode": mode, "official_source": str(self.root)}})
        worker = SimpleNamespace(process=SimpleNamespace(poll=lambda: None), stop=lambda: None)
        owner = Supervisor(config, worker=worker)
        atomic_json(owner.updater.status_path, {"checked_at": last_remote})
        calls = []
        clock = SimpleNamespace(time=lambda: ticks[0], monotonic=lambda: ticks[0])

        def check(updater, *, installed_only, config):
            calls.append((clock.time(), installed_only))
            if installed_only:
                result = {"state": "official_pending", "checked_at": clock.time()}
                atomic_json(updater.directory / "official-status.json", result)
            else:
                result = {"state": "check_failed" if offline else "current", "checked_at": clock.time()}
                atomic_json(updater.status_path, result)
            return result

        def tick(_):
            ticks.pop(0)
            if not ticks:
                owner.stop.set()

        def inline(*, target, args=(), **kwargs):
            return SimpleNamespace(start=lambda: target(*args), is_alive=lambda: False)

        with patch("hermes_codex_learning.capture_health.watch"), \
                patch.object(supervisor, "time", clock), patch.object(owner.stop, "wait", tick), \
                patch.object(supervisor.threading, "Thread", side_effect=inline), patch.object(Updater, "cycle", check), \
                patch("hermes_codex_learning.updates.git", return_value="same") as git:
            owner.run()
        git.assert_not_called()
        return calls

    def test_startup_checks_local_then_daily_check_includes_installed_even_if_pending(self):
        start = 100000
        ticks = [start, start + 30, start + 60, start + 86399, start + 86400, start + 86430]
        self.assertEqual(self.run_update_schedule(ticks=ticks, last_remote=start),
                         [(start, True), (start + 86400, False)])

    def test_due_on_startup_coalesces_checks_and_offline_still_checks_local_once(self):
        self.assertEqual(self.run_update_schedule(ticks=[100000, 100030], last_remote=0), [(100000, False)])
        self.assertEqual(self.run_update_schedule(ticks=[100000, 100030], last_remote=0, offline=True),
                         [(100000, False), (100000, True)])
        self.assertEqual(self.run_update_schedule(ticks=[100000, 200000], last_remote=0, mode="off"), [])

    def test_new_installed_release_runs_adapter_then_rechecks_only_that_install(self):
        updater = Updater(replace(self.settings, official_source=self.root / "hermes-agent", auto_adapt=True))
        target = "v1.99.0"
        research = {"state": "mechanism_review_required", "current": "v1.0.0", "target": target,
                    "latest": {"tag": target}, "official": {"tag": target, "commit": "a"*40}}
        available = {**research, "state": "available"}
        with patch.object(updater, "check", side_effect=[research, available]) as check, \
                patch("hermes_codex_learning.adaptation.Adapter.run", return_value={"state": "verified"}) as adapt, \
                patch.object(updater, "notice"), patch.object(updater, "request") as request, \
                patch.object(updater, "prepare", return_value={"state": "ready"}) as prepare:
            updater.cycle(installed_only=True, config=self.home / "bridge.json")
        adapt.assert_called_once_with(target)
        self.assertEqual([call.kwargs for call in check.call_args_list], [{"installed_only": True}]*2)
        prepare.assert_called_once_with(target)
        request.assert_called_once_with("apply", automatic=True)

    def test_installed_tag_wins_over_newer_remote_when_learning_has_fallen_behind(self):
        updater = Updater(replace(self.settings, official_source=self.root / "official", auto_adapt=True))
        commit = "a"*40
        with patch.object(updater, "current", return_value="v1.0.0"), \
                patch("hermes_codex_learning.updates.git", side_effect=[commit, "v1.99.0"]), \
                patch("hermes_codex_learning.official_runtime.inspect_official",
                      return_value={"python": "/published/python", "stamp": "ready"}):
            result = updater.check(fetch=lambda _: {"tag": "v1.99.1"}, compare=lambda *_: {"files": []})
        self.assertEqual(result["target"], "v1.99.0")
        with patch.object(updater, "check", return_value=result), patch.object(updater, "notice"), \
                patch("hermes_codex_learning.adaptation.Adapter.run", return_value={"state": "plan_required"}) as adapt, \
                patch.object(updater, "request") as request:
            updater.cycle()
        adapt.assert_called_once_with("v1.99.0")
        request.assert_not_called()

    def test_unknown_install_waits_for_dependencies_and_does_not_start_adapter(self):
        updater = Updater(replace(self.settings, official_source=self.root / "official", auto_adapt=True))
        with patch.object(updater, "current", return_value="v1.0.0"), \
                patch("hermes_codex_learning.updates.git", side_effect=["a"*40, "v1.99.0"]), \
                patch("hermes_codex_learning.official_runtime.inspect_official", side_effect=UpdateError("pending")):
            result = updater.check(installed_only=True, compare=lambda *_: {"files": []})
        self.assertEqual(result["state"], "official_pending")

    def test_installed_probe_cannot_automatically_downgrade_a_verified_worker(self):
        updater = Updater(replace(self.settings, official_source=self.root / "official"))
        source = updater.directory / "candidates/v1.0.4-test/source"
        updater.settings = replace(updater.settings, source=source)
        recipes = catalog()
        older = recipes["v1.0.0"]
        with patch.object(updater, "runtime_info", return_value=recipes["v1.0.4"]), \
                patch("hermes_codex_learning.updates.git", return_value=older["base_commit"]), \
                patch("hermes_codex_learning.official_runtime.inspect_official",
                      return_value={"python": "/older/python", "stamp": "older"}), \
                patch.object(updater, "prepare") as prepare, patch.object(updater, "notice"):
            result = updater.cycle(installed_only=True)
        self.assertNotIn("target", result)
        prepare.assert_not_called()

    def test_mcp_reports_new_runtime_after_a_config_switch_on_the_same_connection(self):
        from hermes_codex_learning import mcp
        config = self.home / "bridge.json"
        message = {"method": "tools/call", "params": {"name": "update_status"}}
        def switch():
            for index in (1, 2):
                atomic_json(config, {"home": str(self.home), "project": str(self.root),
                                     "source": str(self.root / str(index)), "python": sys.executable})
                yield json.dumps({**message, "id": index}) + "\n"
        lines = switch()
        first = next(lines)
        output = io.StringIO()
        with patch.dict(os.environ, {"HERMES_LEARNING_CONFIG": str(config)}), \
                patch.object(sys, "stdin", itertools.chain([first], lines)), patch.object(sys, "stdout", output):
            mcp.main()
        sources = [json.loads(line)["result"]["structuredContent"]["active_source"]
                   for line in output.getvalue().splitlines()]
        self.assertEqual(sources, [str(self.root / "1"), str(self.root / "2")])

    def test_unrecognised_install_cannot_repeat_adaptation_or_activate(self):
        updater = Updater(replace(self.settings, official_source=self.root / "official", auto_adapt=True))
        result = {"state": "adaptation_required", "target": "v1.99.0", "latest": {"tag": "v1.99.0"}}
        with patch.object(updater, "check", return_value=result), patch.object(updater, "notice"), \
                patch("hermes_codex_learning.adaptation.Adapter.run", return_value={"state": "verified"}) as adapt, \
                patch.object(updater, "request") as request:
            self.assertEqual(updater.cycle(installed_only=True)["state"], "adaptation_required")
        adapt.assert_called_once()
        request.assert_not_called()

    def test_native_installation_waits_for_dependency_publication(self):
        updater = Updater(replace(self.settings, official_source=self.root / "hermes-agent"))
        commit = catalog()["v0.23.0"]["base_commit"]
        with patch.object(updater, "current", return_value="v0.22.7"), \
                patch("hermes_codex_learning.updates.git", return_value=commit), \
                patch("hermes_codex_learning.official_runtime.inspect_official",
                      side_effect=UpdateError("dependencies are not current")), patch.object(updater, "prepare") as prepare:
            result = updater.cycle(installed_only=True)
        self.assertEqual(result["state"], "official_pending")
        prepare.assert_not_called()

    def test_official_upgrade_preflight_cannot_be_activated_as_a_worker(self):
        atomic_json(self.updater.directory / "candidate.json", {"id": "probe", "preflight_only": True})
        with patch.object(self.updater, "validate_candidate"):
            with self.assertRaisesRegex(UpdateError, "Preflight"):
                self.updater.request("apply")
        self.assertFalse((self.updater.directory / "request.json").exists())

    def test_native_upgrade_requires_preflight_then_follows_the_published_install(self):
        updater = Updater(replace(self.settings, official_source=self.root / "hermes-agent", upgrade_official=True))
        config = self.home / "bridge.json"
        order = []
        def prepare(tag, **kwargs):
            order.append("preflight" if kwargs.get("preflight") else "shared-verification")
            return {"state": "ready", "tag": tag, **kwargs}
        def advance(candidate, before, path):
            self.assertTrue(candidate["preflight"])
            self.assertEqual(path, config)
            order.append("native-publish")
            return {"state": "published"}
        waiting = {"state": "waiting_for_official", "target": "v0.23.0", "latest": {"tag": "v0.23.0"},
                   "official": {"commit": "older"}}
        local = {"state": "available", "target": "v0.23.0", "latest": {"tag": "v0.23.0"}}
        with patch.object(updater, "check", side_effect=[waiting, local]), \
                patch.object(updater, "prepare", side_effect=prepare), \
                patch.object(updater, "advance_official", side_effect=advance), \
                patch.object(updater, "request", side_effect=lambda *_a, **_kw: order.append("queue-activation")):
            updater.cycle(config=config)
        self.assertEqual(order, ["preflight", "native-publish", "shared-verification", "queue-activation"])

    def test_official_resolver_must_select_the_verified_stable_commit(self):
        approved = dict(channel="stable", repository="NousResearch/hermes-agent", ahead=False,
                        commit="approved", version="0.23.0")
        target = SimpleNamespace(**approved)
        self.assertIs(verify_update_target(target, "v0.23.0", "approved"), target)
        for drift in ({"commit": "new-release"}, {"version": "0.24.0"}, {"channel": "main"},
                      {"repository": "someone/hermes-agent"}, {"ahead": True}):
            with self.assertRaises(ValueError):
                verify_update_target(SimpleNamespace(**{**approved, **drift}), "v0.23.0", "approved")

    def test_missing_official_generation_uses_verified_private_interpreter(self):
        shared = self.root / "native" / "bin" / "python"
        shared.parent.mkdir(parents=True)
        shared.symlink_to(sys.executable)
        settings = replace(self.settings, python=shared, fallback_python=Path(sys.executable))
        self.assertTrue(settings.borrows_official_python)
        shared.unlink()
        self.assertFalse(settings.borrows_official_python)
        self.assertEqual(settings.interpreter, Path(sys.executable))

    def test_candidate_environment_withholds_provider_and_python_overrides(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-secret", "PYTHONPATH": "/injected", "HERMES_HOME": "/live"}):
            env = self.updater.environment(self.root / "fixture")
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("PYTHONPATH", env)
        self.assertEqual(env["HERMES_HOME"], str(self.root / "fixture"))

    def test_contract_children_select_candidate_python_even_under_minimal_launchd_path(self):
        old = self.root / "system"
        old.mkdir()
        (old / "python3").write_text("#!/bin/sh\nexit 64\n")
        (old / "python3").chmod(0o700)
        venv = self.root / "test venv" / "bin"
        venv.mkdir(parents=True)
        (venv / "python").symlink_to(sys.executable)
        (venv / "python3").symlink_to("python")
        with patch.dict(os.environ, {"PATH": str(old), "PYTHONHOME": "/foreign"}):
            env = self.updater.environment(self.root / "fixture")
            self.updater.configure_contracts(env, venv / "python")
            self.assertEqual(os.environ["PATH"], str(old))
        self.assertNotIn("PYTHONHOME", env)
        output = subprocess.check_output(["python3", "-B", "-c", "import sys,sqlite3,tomllib; print(sys.executable)"],
                                         env=env, text=True)
        self.assertEqual(shutil.which("python3", path=env["PATH"]), str(venv / "python3"))
        self.assertTrue(Path(output.strip()).samefile(venv / "python3"))
        self.assertEqual(env["HERMES_PYTHON"], str(venv / "python"))

    def test_native_timeout_retries_full_suite_once_without_weakening_contracts(self):
        tests = ["tests/agent/test_curator.py", "tests/agent/test_learning_native_loop.py"]
        timeout = subprocess.TimeoutExpired("run_tests.sh", 1200)
        with patch("hermes_codex_learning.updates.run_command", side_effect=[timeout, None]) as run:
            self.updater.native_contracts(self.root, {}, self.root / "native.log", tests)
        first, second = run.call_args_list
        self.assertEqual(first.args[0][-len(tests):], tests)
        self.assertEqual(second.args[0], first.args[0])
        self.assertGreater(second.kwargs["timeout"], first.kwargs["timeout"])
        self.assertGreater(int(second.kwargs["env"]["HERMES_TEST_FILE_TIMEOUT"]), 300)
        for error, calls in [(UpdateError("test failure"), 1), (timeout, 2)]:
            with patch("hermes_codex_learning.updates.run_command", side_effect=error) as run:
                with self.assertRaises(type(error)):
                    self.updater.native_contracts(self.root, {}, self.root / "native.log", tests)
            self.assertEqual(run.call_count, calls)

    def test_status_does_not_export_private_settings_from_transaction(self):
        atomic_json(self.updater.directory / "transaction.json", {
            "state": "committed", "before": {"network_environment": {"HTTPS_PROXY": "private-credential"}},
            "after": {"secret": "private-credential"}})
        self.assertNotIn("private-credential", json.dumps(self.updater.status()))

    def test_source_seal_detects_unrelated_edits_and_new_modules(self):
        source = self.root / "source"
        source.mkdir()
        def command(*args):
            return subprocess.check_output(["git", "-C", str(source), *args], text=True, stderr=subprocess.DEVNULL).strip()
        command("init")
        (source / "api.py").write_text("version = 1\n")
        (source / "other.py").write_text("original\n")
        command("add", ".")
        command("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "upstream")
        recipe = {"base_commit": command("rev-parse", "HEAD"), "files": {"api.py": file_hash(source / "api.py")}}
        source_seal(source, recipe)
        (source / "other.py").write_text("changed\n")
        with self.assertRaises(UpdateError):
            source_seal(source, recipe)
        command("restore", "other.py")
        (source / "unexpected.py").write_text("new module\n")
        with self.assertRaises(UpdateError):
            source_seal(source, recipe)

    def test_shared_checkout_copies_only_git_files_and_verifies_cloned_bytes(self):
        from hermes_codex_learning.updates import clone_checkout
        repo = self.root / "official"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "file name").write_text("upstream")
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "base"], check=True)
        (repo / "untracked").write_text("private")
        for mode in ("supported", "fallback", "changed"):
            checkout = self.root / mode
            subprocess.run(["git", "init", "-q", checkout], check=True)
            subprocess.run(["git", "-C", checkout, "fetch", "-q", repo, "HEAD"], check=True)
            with patch.object(supervisor, "_clone_file", side_effect=shutil.copy2 if mode != "fallback" else None,
                              return_value=False):
                if mode == "changed":
                    (repo / "file name").write_text("drift")
                    with self.assertRaises(UpdateError):
                        clone_checkout(repo, checkout)
                    continue
                clone_checkout(repo, checkout)
            subprocess.run(["git", "-C", checkout, "checkout", "-q", "--detach", "FETCH_HEAD"], check=True)
            self.assertFalse((checkout / "untracked").exists())
            self.assertEqual((checkout / "file name").read_text(), "upstream")
            (checkout / "file name").write_text("worker")
            self.assertEqual((repo / "file name").read_text(), "upstream")

    def test_catalog_checks_real_patch_bytes(self):
        self.assertIn("v0.22.7", catalog())

    def test_candidate_verification_expires_when_plugin_or_source_changes(self):
        folder = self.updater.directory / "candidates/v0.23.0-fixture"
        source = folder / "source"
        source.mkdir(parents=True)
        def command(*args):
            return subprocess.check_output(["git", "-C", str(source), *args], text=True, stderr=subprocess.DEVNULL).strip()
        command("init")
        (source / "api.py").write_text("version=1\n")
        (source / "unrelated.py").write_text("original\n")
        command("add", ".")
        command("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "upstream")
        runtime = folder / "runtime"
        (runtime / "bin").mkdir(parents=True)
        (runtime / "bin/python").symlink_to(sys.executable)
        (runtime / "pyvenv.cfg").write_text("fixture\n")
        recipe = {"tag": "v0.23.0", "recipe": "recipe-id", "base_commit": command("rev-parse", "HEAD"),
                  "files": {"api.py": file_hash(source / "api.py")},
                  "mechanism_review": {"classification": "compatible", "reason": "fixture"}}
        record = {"id": folder.name, "tag": "v0.23.0", "recipe": "recipe-id", "state": "ready", "plugin": "current-plugin",
                  "source": str(source), "python": str(runtime / "bin/python"), "source_tree": source_seal(source, recipe),
                  "python_config": file_hash(runtime / "pyvenv.cfg"),
                  "gates": ["native-contracts", "bridge-contracts", "runtime-smoke"]}
        with patch("hermes_codex_learning.updates.catalog", return_value={"v0.23.0": recipe}), \
                patch("hermes_codex_learning.updates.plugin_hash", return_value="current-plugin"):
            self.updater.validate_candidate(record)
            with self.assertRaises(UpdateError):
                self.updater.validate_candidate({**record, "plugin": "old-plugin"})
            with self.assertRaises(UpdateError):
                self.updater.validate_candidate({**record, "gates": []})
            (source / "unrelated.py").write_text("post-verification-edit\n")
            with self.assertRaises(UpdateError):
                self.updater.validate_candidate(record)

    def test_paused_candidate_does_not_publish_or_issue_receipts_before_commit(self):
        from hermes_codex_learning.daemon import Bridge
        class API:
            version = 1
            def read(self, *, kind, **kwargs):
                return {"version": 1, "intents": [], "attempts": []} if kind == "status" else {
                    "version": "native-context", "memories": {}, "skills": []}
        bridge = Bridge(self.settings, API())
        bridge.resume.clear()
        bridge.stop.wait = lambda _: bridge.stop.set()
        try:
            bridge.loop()
            self.assertTrue(bridge.ready.is_set())
            self.assertFalse((self.settings.state / "context.json").exists())
            self.assertEqual(bridge.rpc("learning_status", {})["snapshot"]["version"], 1)
            with self.assertRaises(RuntimeError):
                bridge.rpc("skill_load", {"name": "fixture"})
        finally:
            bridge.store.close()

    def test_worker_startup_uses_health_and_scoped_context_without_reading_history(self):
        from hermes_codex_learning.daemon import Bridge

        bridge = Bridge(self.settings, SimpleNamespace(version=1))
        self.addCleanup(bridge.store.close)
        self.assertFalse(bridge.rpc("worker_health", {})["ready"])
        bridge.ready.set()
        worker = Worker()
        worker.settings = self.settings
        worker.interpreter = Path(sys.executable)
        worker.process = SimpleNamespace(pid=os.getpid(), poll=lambda: None)
        calls = []

        def rpc(settings, method, params=None, **kwargs):
            calls.append((method, params))
            self.assertIn(method, {"worker_health", "context"})
            return bridge.rpc(method, params or {})

        with patch("hermes_codex_learning.supervisor.request", side_effect=rpc):
            worker.ready(timeout=1)
        self.assertEqual(calls, [("worker_health", None), ("context", {"cwd": str(self.settings.project)})])

    def test_large_journal_recovery_has_bounded_extra_startup_time(self):
        worker = Worker()
        worker.settings = self.settings
        worker.interpreter = Path(sys.executable)
        worker.process = SimpleNamespace(pid=42, poll=lambda: None)
        health = dict(pid=42, ready=True, learning_api=1, source=str(self.settings.source),
                      python=str(worker.interpreter))

        def probe(elapsed, **kwargs):
            with patch.object(supervisor.time, "monotonic", side_effect=[0, elapsed]), \
                    patch.object(supervisor, "request", return_value=health):
                worker.ready(**kwargs)

        with self.assertRaises(UpdateError):
            probe(61)
        with patch.object(Path, "stat", return_value=SimpleNamespace(st_size=4 << 30)):
            probe(90)
            with self.assertRaises(UpdateError):
                probe(61, timeout=60)
        with patch.object(Path, "stat", return_value=SimpleNamespace(st_size=16 << 30)):
            with self.assertRaises(UpdateError):
                probe(181)

    def test_macos_worker_memory_setting_is_local_and_respects_explicit_overrides(self):
        worker = Worker()
        with patch.dict(os.environ, {}), patch("hermes_codex_learning.supervisor.subprocess.Popen") as launch:
            os.environ.pop("MallocSpaceEfficient", None)
            with patch.object(sys, "platform", "darwin"):
                worker.start(self.settings, self.home / "bridge.json")
                self.assertEqual(launch.call_args.kwargs["env"].get("MallocSpaceEfficient"), "1")
                self.assertNotIn("MallocSpaceEfficient", os.environ)
                os.environ["MallocSpaceEfficient"] = "0"
                worker.start(self.settings, self.home / "bridge.json")
                self.assertEqual(launch.call_args.kwargs["env"]["MallocSpaceEfficient"], "0")
            del os.environ["MallocSpaceEfficient"]
            with patch.object(sys, "platform", "linux"):
                worker.start(self.settings, self.home / "bridge.json")
                self.assertNotIn("MallocSpaceEfficient", launch.call_args.kwargs["env"])

    def test_update_drain_finishes_current_review_without_starting_next(self):
        from hermes_codex_learning.daemon import Bridge
        calls = []
        class API:
            def read(self, **kwargs):
                return {"intents": [{"id": "i1", "handle": "h1", "status": "queued"},
                                    {"id": "i2", "handle": "h2", "status": "queued"}]}
            def run_review(self, handle, intent, **kwargs):
                calls.append(intent)
                bridge.rpc("quiesce_for_update", {})
                return {"run_status": "completed"}
        bridge = Bridge(self.settings, API())
        try:
            bridge.reviews()
            self.assertEqual(calls, ["i1"])
        finally:
            bridge.store.close()


class FakeWorker:
    def __init__(self, home, failed_source=None):
        self.home, self.failed_source = home, failed_source
        self.starts, self.resumed = [], False

    def drain(self):
        pass

    def start(self, settings, config, *, paused=False):
        self.starts.append((settings.source, paused))
        if settings.source == self.failed_source:
            (self.home / "memories/MEMORY.md").write_text("incompatible startup migration")
            (self.home / "bridge/new-hook.json").write_text("captured during the update")
            (self.home / "auth.json").write_text("rotated-current-credential")

    def ready(self):
        if self.starts[-1][0] == self.failed_source:
            raise UpdateError("new worker fails API checks")

    def stop(self):
        pass

    def resume(self):
        self.resumed = True


class ActivationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        (self.home / "memories").mkdir(parents=True)
        (self.home / "bridge").mkdir()
        (self.home / "memories/MEMORY.md").write_text("existing learning")
        self.config = self.home / "bridge.json"
        self.before = {"home": str(self.home), "project": str(self.root), "source": str(self.root / "old"),
                       "python": sys.executable, "notifications": False}
        atomic_json(self.config, self.before)
        self.updater = Updater(Settings.load(self.config))
        self.candidate = {"id": "v0.23.0-fixture", "tag": "v0.23.0", "state": "ready",
                          "source": str(self.root / "new"), "python": sys.executable}
        atomic_json(self.updater.directory / "candidate.json", self.candidate)
        atomic_json(self.updater.directory / "request.json", {"id": "r1", "action": "apply", "target": self.candidate["id"]})
        self.verification = patch.object(Updater, "validate_candidate")
        self.current = patch.object(Updater, "current", return_value="v0.22.7")
        self.verification.start()
        self.current.start()

    def tearDown(self):
        self.verification.stop()
        self.current.stop()
        self.temp.cleanup()

    def test_snapshot_and_restore_isolate_in_place_writes_with_and_without_cloning(self):
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                source = self.home / "memories/MEMORY.md"
                saved = self.root / f"backup-{fallback}"
                source.write_text("before")
                with patch.object(supervisor, "_clone_file",
                                  wraps=(lambda *_: False) if fallback else supervisor._clone_file) as clone:
                    snapshot(self.updater.settings, saved)
                    backup = saved / "memories/MEMORY.md"
                    self.assertFalse(backup.samefile(source))
                    source.write_text("after")
                    self.assertEqual(backup.read_text(), "before")
                    restore(self.updater.settings, saved)
                    self.assertEqual(source.read_text(), "before")
                    source.write_text("changed")
                    self.assertEqual(backup.read_text(), "before")
                    self.assertGreaterEqual(clone.call_count, 2)

    def test_snapshot_drops_only_its_unfinished_copy_when_out_of_space(self):
        target = self.root / "new"
        with patch.object(supervisor, "_clone_file", return_value=False), \
                patch.object(supervisor.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(UpdateError, "Insufficient space"):
                snapshot(self.updater.settings, target)
            self.assertFalse(target.exists())
            target.mkdir()
            (target / "keep").write_text("old")
            with self.assertRaises(FileExistsError):
                snapshot(self.updater.settings, target)
        self.assertEqual((target / "keep").read_text(), "old")
        self.assertEqual((self.home / "memories/MEMORY.md").read_text(), "existing learning")

    def test_success_commits_before_resume_and_keeps_existing_learning(self):
        worker = FakeWorker(self.home)
        supervisor = Supervisor(self.config, worker=worker)
        supervisor.activate()
        transaction = json.loads((self.updater.directory / "transaction.json").read_text())
        self.assertEqual(transaction["state"], "committed")
        self.assertEqual(worker.starts, [(self.root / "new", True)])
        self.assertTrue(worker.resumed)
        self.assertEqual(json.loads(self.config.read_text())["source"], self.candidate["source"])
        self.assertEqual((self.home / "memories/MEMORY.md").read_text(), "existing learning")

    def test_failed_startup_restores_learning_but_preserves_new_hooks_and_credentials(self):
        worker = FakeWorker(self.home, self.root / "new")
        Supervisor(self.config, worker=worker).activate()
        self.assertEqual(json.loads(self.config.read_text()), self.before)
        self.assertEqual((self.home / "memories/MEMORY.md").read_text(), "existing learning")
        self.assertEqual((self.home / "bridge/new-hook.json").read_text(), "captured during the update")
        self.assertEqual((self.home / "auth.json").read_text(), "rotated-current-credential")
        self.assertEqual(worker.starts[-1], (self.root / "old", False))
        self.assertFalse(worker.resumed)
        self.assertEqual(json.loads((self.updater.directory / "transaction.json").read_text())["state"], "rolled_back")

    def test_crash_during_startup_recovers_old_runtime_without_losing_hooks(self):
        backup = self.root / "snapshot"
        snapshot(Settings.load(self.config), backup)
        after = {**self.before, "source": self.candidate["source"]}
        atomic_json(self.updater.directory / "transaction.json", {
            "id": "r1", "state": "starting", "before": self.before, "after": after, "snapshot": str(backup)})
        atomic_json(self.config, after)
        (self.home / "memories/MEMORY.md").write_text("failed migration")
        (self.home / "bridge/late-hook").write_text("late")
        Supervisor(self.config, worker=FakeWorker(self.home)).recover()
        self.assertEqual(json.loads(self.config.read_text()), self.before)
        self.assertEqual((self.home / "memories/MEMORY.md").read_text(), "existing learning")
        self.assertEqual((self.home / "bridge/late-hook").read_text(), "late")

    def test_committed_update_is_not_restored_over_new_learning_on_restart(self):
        worker = FakeWorker(self.home)
        supervisor = Supervisor(self.config, worker=worker)
        supervisor.activate()
        (self.home / "memories/MEMORY.md").write_text("newly learned after activation")
        supervisor.recover()
        self.assertEqual((self.home / "memories/MEMORY.md").read_text(), "newly learned after activation")
        self.assertEqual(json.loads(self.config.read_text())["source"], self.candidate["source"])

    def test_concurrent_settings_edit_after_drain_is_preserved(self):
        worker = FakeWorker(self.home)
        changed = {**self.before, "notifications": True}
        worker.drain = lambda: atomic_json(self.config, changed)
        with self.assertRaises(UpdateError):
            Supervisor(self.config, worker=worker).activate()
        self.assertEqual(json.loads(self.config.read_text()), changed)
        self.assertFalse(worker.starts)

    def test_busy_review_is_not_cancelled_or_snapshotted(self):
        worker = FakeWorker(self.home)
        def busy():
            raise UpdateError("review still running")
        worker.drain = busy
        with self.assertRaises(UpdateError):
            Supervisor(self.config, worker=worker).activate()
        self.assertEqual(json.loads(self.config.read_text()), self.before)
        self.assertFalse((self.updater.directory / "transaction.json").exists())

    def test_rollback_keeps_learning_acquired_after_successful_upgrade(self):
        worker = FakeWorker(self.home)
        supervisor = Supervisor(self.config, worker=worker)
        supervisor.activate()
        previous = json.loads((self.updater.directory / "previous.json").read_text())
        atomic_json(self.updater.directory / "request.json", {"id": "r2", "action": "rollback", "target": digest(previous)})
        (self.home / "memories/MEMORY.md").write_text("new knowledge")
        with patch.object(Updater, "runtime_info", return_value={"tag": "v0.22.7"}):
            supervisor.activate()
        self.assertEqual(json.loads(self.config.read_text())["source"], self.before["source"])
        self.assertEqual((self.home / "memories/MEMORY.md").read_text(), "new knowledge")

    def test_snapshot_refuses_a_learning_directory_symlink_outside_home(self):
        external = self.root / "external"
        external.mkdir()
        (self.home / "skills").symlink_to(external, target_is_directory=True)
        with self.assertRaises(UpdateError):
            snapshot(Settings.load(self.config), self.root / "backup")
        self.assertFalse((self.root / "backup/complete.json").exists())

    def test_policy_change_cancels_automatic_activation_but_does_not_modify_runtime(self):
        atomic_json(self.config, {**self.before, "updates": {"mode": "check"}})
        atomic_json(self.updater.directory / "request.json", {"id": "r1", "action": "apply", "automatic": True,
                                                              "target": self.candidate["id"]})
        worker = FakeWorker(self.home)
        Supervisor(self.config, worker=worker).activate()
        self.assertFalse(worker.starts)
        self.assertEqual(json.loads(self.config.read_text())["source"], self.before["source"])
        self.assertFalse((self.updater.directory / "request.json").exists())

    def test_restore_preserves_the_native_owner_lock_inode(self):
        backup = self.root / "snapshot"
        snapshot(Settings.load(self.config), backup)
        owner = self.home / "learning/owner.lock"
        inode = owner.stat().st_ino
        restore(Settings.load(self.config), backup)
        self.assertEqual(owner.stat().st_ino, inode)

    def test_restore_keeps_workflow_attestations_bound_to_the_restored_skill_version(self):
        from hermes_codex_learning.store import Store

        settings = Settings.load(self.config)
        original = {"workflow-verification": {"version": "accepted-v1", "catalog_version": "catalog-v1"}}
        store = Store(settings.state)
        store.set("workflow-skill-attestations", original)
        store.close()
        backup = self.root / "snapshot"
        snapshot(settings, backup)
        store = Store(settings.state)
        store.set("workflow-skill-attestations", {"workflow-verification": {"version": "failed-v2"}})
        store.set("delivery:after-snapshot", {"stage": "body_delivered"})
        store.close()
        restore(settings, backup)
        store = Store(settings.state)
        try:
            self.assertEqual(store.get("workflow-skill-attestations"), original)
            self.assertEqual(store.get("delivery:after-snapshot"), {"stage": "body_delivered"})
        finally:
            store.close()

    def test_lost_resume_after_commit_restarts_new_runtime_without_restoring_data(self):
        worker = FakeWorker(self.home)
        def lost_resume():
            (self.home / "memories/MEMORY.md").write_text("post-commit learning")
            raise OSError("lost resume response")
        worker.resume = lost_resume
        Supervisor(self.config, worker=worker).activate()
        self.assertEqual(worker.starts[-1], (self.root / "new", False))
        self.assertEqual((self.home / "memories/MEMORY.md").read_text(), "post-commit learning")
        self.assertEqual(json.loads((self.updater.directory / "transaction.json").read_text())["state"], "committed")


if __name__ == "__main__":
    unittest.main()
