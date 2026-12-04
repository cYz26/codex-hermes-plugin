#!/usr/bin/env python3
"""Install the persistent local Hermes self-evolution web console on macOS.

Reuses the existing SSH receiver configuration without restarting the receiver
or changing Codex settings. All writes use atomic staging with backup/rollback.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

LABEL = "com.cy.hermes-learning-console"
DEFAULT_PORT = 18765
FILES = ("console.py", "console.html", "open-console.command")


def _ensure_token_file(path: Path) -> None:
    if path.is_symlink():
        raise ValueError("Console token file cannot be a symbolic link")
    if path.is_file() and len(path.read_text(encoding="utf-8").strip()) >= 24:
        path.chmod(0o600)
        return
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")


def rollback_assets(state: Path, record: dict) -> None:
    previous = set(record.get("previous_files") or [])
    for name in FILES:
        path = state / name
        if name in previous and record.get("backup"):
            shutil.copy2(Path(record["backup"]) / name, path)
        else:
            path.unlink(missing_ok=True)


def install_assets(config_path: Path, root: Path, *, port: int = DEFAULT_PORT) -> dict:
    if not isinstance(port, int) or not 1024 <= port <= 65535:
        raise ValueError("Console port must be an unprivileged integer between 1024 and 65535")
    config_path, root = Path(config_path).resolve(), Path(root).resolve()
    config = json.loads(config_path.read_text(encoding="utf-8"))
    state = Path(config["state"]).expanduser().resolve()
    if state != config_path.parent:
        raise ValueError("The receiver configuration must be stored in its managed state directory")
    if any((state / name).is_symlink() for name in FILES):
        raise ValueError("Console assets cannot replace symbolic links")
    previous = [name for name in FILES if (state / name).exists()]
    backup = state / "backups" / ("console-" + str(time.time_ns())) if previous else None
    if backup:
        backup.mkdir(parents=True, mode=0o700)
        for name in previous:
            shutil.copy2(state / name, backup / name)
    token_file = state / "console-token"
    _ensure_token_file(token_file)
    record = {
        "files": list(FILES),
        "previous_files": previous,
        "backup": str(backup) if backup else None,
        "port": port,
        "token_file": str(token_file),
        "configuration_unchanged": True,
    }
    launcher = (
        "#!/bin/sh\n"
        "set -eu\n"
        f"TOKEN_FILE={shlex.quote(str(token_file))}\n"
        f"URL_BASE={shlex.quote(f'http://127.0.0.1:{port}')}\n"
        'TOKEN=$(tr -d "\\r\\n" < "$TOKEN_FILE")\n'
        'open "${URL_BASE}/?token=${TOKEN}"\n'
    )
    try:
        with tempfile.TemporaryDirectory(prefix=".console-", dir=state) as temporary:
            stage = Path(temporary)
            for name in ("console.py", "console.html"):
                shutil.copy2(root / "desktop" / name, stage / name)
                (stage / name).chmod(0o600)
            (stage / "open-console.command").write_text(launcher, encoding="utf-8")
            (stage / "open-console.command").chmod(0o700)
            for name in FILES:
                (stage / name).replace(state / name)
    except BaseException:
        rollback_assets(state, record)
        raise
    return record


def build_launch_agent(state: Path, config_path: Path, *, port: int = DEFAULT_PORT, python: str | None = None) -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [
            python or sys.executable, "-B", str(state / "console.py"),
            "--config", str(config_path),
            "--port", str(port),
            "--token-file", str(state / "console-token"),
            "--state-file", str(state / "console-state.json"),
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "StandardOutPath": str(state / "console.log"),
        "StandardErrorPath": str(state / "console-error.log"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Install the persistent local Hermes self-evolution web console on Mac")
    parser.add_argument("--config", type=Path, default=Path.home() / "Library/Application Support/HermesLearningSSH/config.json")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--open", action="store_true", help="Open the console in the default browser after installation")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Run this installer on the Mac that runs Codex Desktop")
    root = Path(__file__).resolve().parents[1]
    config_path = args.config.expanduser().resolve()
    config = json.loads(config_path.read_text(encoding="utf-8"))
    state = Path(config["state"]).expanduser().resolve()
    plist = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    if args.dry_run:
        print(json.dumps({
            "state": "preview",
            "assets": list(FILES),
            "launch_agent": str(plist),
            "base_url": f"http://127.0.0.1:{args.port}",
            "config": str(config_path),
            "receiver_restart": False,
            "codex_settings_changed": False,
        }, ensure_ascii=False, indent=2))
        return 0
    os.umask(0o077)
    assets = None
    try:
        assets = install_assets(config_path, root, port=args.port)
        plist.parent.mkdir(parents=True, exist_ok=True)
        if plist.exists():
            shutil.copy2(plist, state / "previous-console-launch-agent.plist")
            subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], check=False, capture_output=True)
            deadline = time.monotonic() + 15
            while subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True).returncode == 0:
                if time.monotonic() >= deadline:
                    raise RuntimeError("The previous console LaunchAgent did not stop in time")
                time.sleep(0.2)
        payload = build_launch_agent(state, config_path, port=args.port)
        with tempfile.TemporaryDirectory(prefix=".console-plist-", dir=plist.parent) as temporary:
            candidate = Path(temporary) / plist.name
            candidate.write_bytes(plistlib.dumps(payload))
            candidate.chmod(0o600)
            candidate.replace(plist)
        subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist)], check=True)
        if args.open:
            time.sleep(0.5)
            subprocess.run([str(state / "open-console.command")], check=False)
        print(json.dumps({
            "state": "installed",
            "launch_agent": str(plist),
            "launcher": str(state / "open-console.command"),
            "base_url": f"http://127.0.0.1:{args.port}",
            "receiver_restart": False,
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as error:
        if assets:
            rollback_assets(state, assets)
        print(json.dumps({"state": "failed", "error_type": type(error).__name__, "error": str(error)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
