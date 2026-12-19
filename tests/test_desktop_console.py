import http.client
import importlib.util
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlencode


def _load_module(name: str, relative: str):
    path = Path(__file__).resolve().parents[1] / relative
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DesktopConsoleTests(unittest.TestCase):
    def console_module(self):
        return _load_module("desktop_console", "desktop/console.py")

    def setup_module(self):
        return _load_module("desktop_setup_console", "desktop/setup_console.py")

    def test_remote_console_resolves_active_plugin_and_checks_console_capabilities(self):
        mod = self.console_module()
        config = {"host": "devbox", "remote_python": "/usr/bin/python3", "bridge": "/old/bridge",
                  "settings": "/learning/bridge.json"}
        status = {
            "plugin_root": "/active/plugin",
            "approval_capabilities": {"revision_checked_decisions": True, "publication_reviews": True},
            "console_capabilities": {"overview": True},
        }
        answers = [
            SimpleNamespace(returncode=0, stdout=json.dumps(status)),
            SimpleNamespace(returncode=0, stdout=json.dumps({"projects": [{"path": "/proj"}]})),
        ]
        with patch.object(mod.subprocess, "run", side_effect=answers) as execute:
            client = mod.RemoteConsole(config)
            ov = client.overview()
            self.assertEqual(ov["projects"][0]["path"], "/proj")
        first, second = [call.args[0] for call in execute.call_args_list]
        self.assertEqual(first[:2], ["ssh", "-T"])
        self.assertIn("ControlMaster=auto", first)
        self.assertIn("/old/bridge status", first[-1])
        self.assertIn("/active/plugin/scripts/bridge console overview", second[-1])

        old_status = {"plugin_root": "/active/plugin", "approval_capabilities": {"revision_checked_decisions": True}}
        with patch.object(mod.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(old_status))):
            with self.assertRaisesRegex(RuntimeError, "自进化控制台接口"):
                mod.RemoteConsole(config).overview()

    def test_remote_console_retries_readonly_exit_255_once_and_surfaces_stderr_without_retrying_writes(self):
        mod = self.console_module()
        config = {"host": "devbox", "remote_python": "/usr/bin/python3", "bridge": "/old/bridge",
                  "settings": "/learning/bridge.json"}
        status = {
            "plugin_root": "/active/plugin",
            "approval_capabilities": {"revision_checked_decisions": True, "publication_reviews": True},
            "console_capabilities": {"overview": True},
        }
        answers = [
            SimpleNamespace(returncode=0, stdout=json.dumps(status), stderr=""),
            SimpleNamespace(returncode=255, stdout="", stderr="Connection closed by remote host"),
            SimpleNamespace(returncode=0, stdout="Welcome MOTD\n" + json.dumps({"projects": [{"path": "/proj"}]}), stderr=""),
        ]
        with patch.object(mod.subprocess, "run", side_effect=answers) as execute, patch.object(mod.time, "sleep"):
            client = mod.RemoteConsole(config)
            ov = client.overview()
            self.assertEqual(ov["projects"][0]["path"], "/proj")
        self.assertEqual(execute.call_count, 3)

        # Write calls must never auto-retry on exit 255 and must surface sanitized stderr.
        fail = SimpleNamespace(returncode=255, stdout="", stderr="Permission denied (publickey) Bearer secret-tok")
        with patch.object(mod.subprocess, "run", return_value=fail) as execute:
            with self.assertRaises(RuntimeError) as ctx:
                client.approvals_decide("/proj", "11111111", "a" * 64, "approve")
        self.assertEqual(execute.call_count, 1)
        self.assertIn("exit 255", str(ctx.exception))
        self.assertIn("Permission denied", str(ctx.exception))
        self.assertNotIn("secret-tok", str(ctx.exception))

    def test_approvals_inbox_skips_shared_status_when_bridge_supports_it(self):
        mod = self.console_module()
        project = "/proj-a"
        for supported in (False, True):
            with self.subTest(supported=supported):
                client = mod.BridgeConsole("/python", "/bridge", "/learning/bridge.json")
                overview = {"projects": [{"path": project, "pending_memory_count": 1}]}
                if supported:
                    overview["capabilities"] = {"compact_approvals": True}
                memory = {"proposals": [{"id": "11111111", "revision": "a" * 64}], "decisions": []}
                publication = {"candidates": [], "decisions": []}
                with patch.object(client, "_run", side_effect=[overview, memory, publication]) as read:
                    inbox = client.approvals_inbox()
                expected = ["approvals", "list", "--cwd", project]
                if supported:
                    expected.append("--omit-shared-status")
                self.assertEqual(read.call_args_list[1].args[0], expected)
                self.assertEqual(inbox["groups"][0]["memory"], memory)

    def test_awaiting_evidence_is_visible_separately_from_actionable_cards(self):
        client = self.console_module().BridgeConsole("/python", "/bridge", "/learning/bridge.json")
        projects = [{"path": "/p" + str(i), "pending_memory_count": 1} for i in range(12)]
        projects.append({"path": "/waiting", "pending_total": 0, "awaiting_evidence_count": 1})
        task = {"name": "portable", "reason": "缺少可核验的动作和对象"}
        with patch.object(client, "overview", return_value={"projects": projects}), \
                patch.object(client, "approvals_list", return_value={"proposals": []}), \
                patch.object(client, "publications_list", side_effect=lambda p: {
                    "candidates": [], "awaiting_evidence": [task] if p == "/waiting" else []}):
            inbox = client.approvals_inbox()
        group = inbox["groups"][-1]
        self.assertEqual(group["project"], "/waiting")
        self.assertEqual(group["publication"], {"candidates": [], "awaiting_evidence": [task]})

    def _server(self):
        mod = self.console_module()
        backend = SimpleNamespace(
            mode_label="SSH (devbox)",
            overview=Mock(return_value={"projects": [{"path": "/proj-a", "name": "proj-a"}], "counts": {}}),
            timeline=Mock(return_value={"items": [], "has_more": False}),
            turns=Mock(return_value={"turns": [], "total_returned": 0}),
            knowledge=Mock(return_value={"skills": [], "memory_counts": []}),
            digest=Mock(return_value={"date": "2026-12-03", "available": [], "content": "# 日报"}),
            approvals_inbox=Mock(return_value={"groups": [], "publication_policy": "autonomous", "publication_policy_enabled": True}),
            approval_history=Mock(return_value={"decisions": [{"state": "rejected"}]}),
            publication_file=Mock(return_value={"before": "old", "after": "new"}),
            retry_preview=Mock(return_value={"state": "ready"}),
            approvals_decide=Mock(return_value={"state": "approved", "applied": True}),
            approvals_prune=Mock(return_value={"applied": True, "removed": ["11111111"]}),
            publication_action=Mock(return_value={"state": "rolled_back"}),
            publication_policy=Mock(return_value={"mode": "smart"}),
            retry_apply=Mock(return_value={"state": "queued"}),
            retry_close=Mock(return_value={"state": "closed"}),
            approvals_self_test=Mock(return_value={"state": "passed", "tests": 5}),
        )
        server = mod.ConsoleServer(backend, port=0, token="fixture-console-token-0123456789")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server, backend

    def _request(self, server, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*server.server_address, timeout=3)
        conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers or {})
        resp = conn.getresponse()
        data = resp.status, resp.read(), dict(resp.getheaders())
        conn.close()
        return data

    def test_loopback_only_token_and_origin_gates_and_actions(self):
        mod = self.console_module()
        with self.assertRaisesRegex(ValueError, "127.0.0.1"):
            mod.ConsoleServer(SimpleNamespace(), host="0.0.0.0", port=0, token="t" * 32)

        server, backend = self._server()
        token = "fixture-console-token-0123456789"
        self.assertEqual(self._request(server, "GET", "/")[0], 403)
        self.assertEqual(self._request(server, "POST", "/api/launch-ticket")[0], 403)
        self.assertEqual(self._request(server, "POST", "/api/launch-ticket",
                                       headers={"X-Hermes-Console-Token": "wrong"})[0], 403)
        status, body, _ = self._request(server, "POST", "/api/launch-ticket",
                                        headers={"X-Hermes-Console-Token": token})
        self.assertEqual(status, 200)
        launch_url = json.loads(body)["url"]
        self.assertTrue(launch_url.startswith(server.base_url + "/?ticket="))
        self.assertNotIn(token, launch_url)
        launch_path = launch_url[len(server.base_url):]
        status, _, headers = self._request(server, "GET", launch_path)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/")
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn(token, cookie)
        self.assertEqual(self._request(server, "GET", launch_path)[0], 403)
        session = cookie.split(";", 1)[0].split("=", 1)[1]
        status, html, headers = self._request(server, "GET", "/", headers={"Cookie": cookie.split(";", 1)[0]})
        self.assertEqual(status, 200)
        self.assertIn("Hermes 自进化工作台", html.decode("utf-8"))
        self.assertNotIn(token, html.decode("utf-8"))
        self.assertIn(session, html.decode("utf-8"))
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(self._request(server, "GET", "/", headers={"Cookie": "hermes_console_session=s1.1.x.bad"})[0], 403)
        self.assertEqual(self._request(server, "GET", "/?" + urlencode({"token": token}))[0], 303)
        self.assertEqual(self._request(server, "GET", "/?" + urlencode({"token": "wrong"}))[0], 403)
        self.assertNotIn(token, server.access_url)
        self.assertEqual(self._request(server, "GET", "/api/overview",
                                       headers={"X-Hermes-Console-Token": session})[0], 200)

        self.assertEqual(self._request(server, "GET", "/api/overview")[0], 403)
        auth = {"X-Hermes-Console-Token": token}
        self.assertEqual(self._request(server, "GET", "/api/overview", headers=auth)[0], 200)
        self.assertEqual(self._request(server, "GET", "/api/timeline?kind=review&limit=10", headers=auth)[0], 200)
        self.assertEqual(self._request(server, "GET", "/api/turns?limit=5", headers=auth)[0], 200)
        self.assertEqual(self._request(server, "GET", "/api/knowledge", headers=auth)[0], 200)
        self.assertEqual(self._request(server, "GET", "/api/digest?date=2026-12-03", headers=auth)[0], 200)
        self.assertEqual(self._request(server, "GET", "/api/approvals", headers=auth)[0], 200)
        request_id = "c" * 64
        history_url = "/api/memory-decisions?" + urlencode({"project": "/proj-a", "request_id": request_id})
        self.assertEqual(self._request(server, "GET", history_url)[0], 403)
        status, body, _ = self._request(server, "GET", history_url, headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["decisions"][0]["state"], "rejected")
        backend.approval_history.assert_called_once_with("/proj-a", [request_id])
        self.assertEqual(self._request(server, "GET", "/api/retry-preview?attempt=att-1", headers=auth)[0], 200)

        # Missing Origin on write must fail 403
        approve = {"action": "memory_approve", "project": "/proj-a", "id": "11111111", "revision": "a" * 64}
        self.assertEqual(self._request(server, "POST", "/api/action", approve, auth)[0], 403)
        backend.approvals_decide.assert_not_called()

        write_headers = {**auth, "Origin": server.base_url}
        status, body, _ = self._request(server, "POST", "/api/action", approve, write_headers)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["applied"])
        backend.approvals_decide.assert_called_once_with("/proj-a", "11111111", "a" * 64, "approve")

        rollback = {"action": "publication_rollback", "project": "/proj-a", "name": "demo", "revision": "b" * 64}
        self.assertEqual(self._request(server, "POST", "/api/action", rollback, write_headers)[0], 200)
        backend.publication_action.assert_called_once_with("/proj-a", "rollback", "demo", "b" * 64)
        opinion = {**rollback, "action":"publication_comment", "comment":"只核查可以吗？", "request_id":"q-2"}
        self.assertEqual(self._request(server, "POST", "/api/action", opinion, auth)[0], 403)
        self.assertEqual(self._request(server, "POST", "/api/action", opinion, write_headers)[0], 200)
        backend.publication_action.assert_called_with("/proj-a", "comment", "demo", "b" * 64,
                                                      comment=opinion["comment"], request_id="q-2")

        policy = {"action": "publication_policy", "mode": "smart"}
        self.assertEqual(self._request(server, "POST", "/api/action", policy, write_headers)[0], 200)
        backend.publication_policy.assert_called_once_with("smart")

        retry_close = {"action": "retry_close", "attempt": "att-1", "note": "checked", "evidence": "receipt 42"}
        self.assertEqual(self._request(server, "POST", "/api/action", retry_close, write_headers)[0], 200)
        backend.retry_close.assert_called_once_with("att-1", "checked", "receipt 42")
        without_evidence = {"action": "retry_close", "attempt": "att-1", "note": "checked"}
        self.assertEqual(self._request(server, "POST", "/api/action", without_evidence, write_headers)[0], 400)

        # Extra injected keys rejected
        bad = {**approve, "extra": "inject"}
        self.assertEqual(self._request(server, "POST", "/api/action", bad, write_headers)[0], 400)

    def test_setup_console_installs_assets_and_rolls_back_cleanly(self):
        setup = self.setup_module()
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary).resolve() / "HermesLearningSSH"
            state.mkdir()
            config = state / "config.json"
            config.write_text(json.dumps({"host": "devbox", "state": str(state), "bridge": "/b", "settings": "/s"}))

            record = setup.install_assets(config, root, port=18765)
            self.assertTrue((state / "console.py").is_file())
            self.assertTrue((state / "console.html").is_file())
            self.assertTrue((state / "open-console.command").is_file())
            token_file = state / "console-token"
            self.assertTrue(token_file.is_file())
            self.assertEqual(token_file.stat().st_mode & 0o777, 0o600)
            plist = setup.build_launch_agent(state, config, port=18765, python="/usr/bin/python3")
            self.assertEqual(plist["Label"], setup.LABEL)
            self.assertTrue(plist["KeepAlive"])

            apps_dir = Path(temporary).resolve() / "Applications"
            bin_dir = Path(temporary).resolve() / "bin"
            app = setup.install_launcher_app(root, token_file, state / "agent.plist", port=18765, applications_dir=apps_dir)
            self.assertEqual(app.name, setup.APP_NAME)
            self.assertTrue((app / "Contents/MacOS" / setup.APP_EXECUTABLE).is_file())
            self.assertTrue((app / "Contents/Resources/AppIcon.icns").is_file())
            launcher_text = (app / "Contents/MacOS" / setup.APP_EXECUTABLE).read_text(encoding="utf-8")
            self.assertIn("launchctl kickstart", launcher_text)
            self.assertIn("/api/launch-ticket", launcher_text)
            self.assertIn("-H @-", launcher_text)
            self.assertNotIn("?token=", launcher_text)
            cli = setup.install_cli_shortcut(state / "open-console.command", bin_dir=bin_dir)
            self.assertTrue(cli.is_symlink())
            self.assertEqual(cli.resolve(), (state / "open-console.command").resolve())

            setup.rollback_assets(state, record)
            self.assertFalse((state / "console.py").exists())
            self.assertFalse((state / "open-console.command").exists())


if __name__ == "__main__":
    unittest.main()
