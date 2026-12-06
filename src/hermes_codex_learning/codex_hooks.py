"""Read Codex hook trust through an independent app-server process."""
from __future__ import annotations

import json
import os
import selectors
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

MARKETPLACE = "hermes-learning-local"
PLUGIN_NAME = "hermes-learning"
PLUGIN = PLUGIN_NAME + "@" + MARKETPLACE
EVENTS = frozenset({"sessionStart", "sessionEnd", "userPromptSubmit", "preToolUse",
                    "postToolUse", "stop", "interrupt"})
TRUSTED = {"trusted", "managed"}


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def plugin_cache(home: Path) -> Path:
    return home / "plugins" / "cache" / MARKETPLACE / PLUGIN_NAME


@contextmanager
def app_server(executable: str | Path):
    process = subprocess.Popen([str(executable), "app-server", "--stdio"], cwd=Path.home(),
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, bufsize=0)
    pending = bytearray()
    identifier = 0

    def send(value: dict) -> None:
        process.stdin.write((json.dumps(value) + "\n").encode())
        process.stdin.flush()

    def request(method: str, params: dict) -> dict:
        nonlocal identifier
        identifier += 1
        send({"id": identifier, "method": method, "params": params})
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            while b"\n" in pending:
                line, _, rest = pending.partition(b"\n")
                pending[:] = rest
                response = json.loads(line)
                if response.get("id") == identifier:
                    if "error" in response:
                        error = response["error"]
                        raise RuntimeError(f"Codex {method} failed (code {error.get('code')})")
                    return response["result"]
            if not selector.select(max(0, deadline - time.monotonic())):
                break
            chunk = process.stdout.read(65536)
            if not chunk:
                raise RuntimeError(f"Codex exited while reading {method}")
            pending.extend(chunk)
        raise TimeoutError(f"Codex did not reply to {method}")

    with selectors.DefaultSelector() as selector:
        try:
            selector.register(process.stdout, selectors.EVENT_READ)
            request("initialize", {"clientInfo": {"name": "hermes_hook_diagnostic", "version": "1"},
                                   "capabilities": {"experimentalApi": True}})
            send({"method": "initialized"})
            yield request
        finally:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdin.close()
            process.stdout.close()


def inspect_hooks(executable: str | Path, project: Path) -> dict:
    with app_server(executable) as request:
        result = request("hooks/list", {"cwds": [str(project)]})
    entries = [{"cwd": entry["cwd"], "errors": entry["errors"], "warnings": entry["warnings"],
                "hooks": [hook for hook in entry["hooks"] if hook.get("pluginId") == PLUGIN]}
               for entry in result["data"]]
    hooks = [hook for entry in entries for hook in entry["hooks"]]
    ready = (len(entries) == 1 and not entries[0]["errors"] and len(hooks) == len(EVENTS)
             and {hook["eventName"] for hook in hooks} == EVENTS
             and all(hook["enabled"] and hook["trustStatus"] in TRUSTED for hook in hooks))
    return {"schema_version": 1, "plugin": PLUGIN, "project": str(project),
            "ready": ready, "scope": "fresh CLI configuration; actual Desktop execution must be checked separately",
            "trust_changed": False, "hooks_executed": False, "entries": entries}
