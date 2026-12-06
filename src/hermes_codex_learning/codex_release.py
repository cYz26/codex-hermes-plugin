"""Publish a verified, immutable host plugin independently of the Hermes worker."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

from .capture_health import check, check_locked
from .codex_hooks import MARKETPLACE, PLUGIN, PLUGIN_NAME, app_server, codex_home, plugin_cache
from .config import Settings
from .identity import ROOT, build_identity
from .installation import build_bundle, verify_bundle
from .updates import exclusive


def add_parser(commands) -> None:
    group = commands.add_parser("codex-host", help="Publish the pinned Codex plugin or check capture")
    actions = group.add_subparsers(dest="codex_host_action", required=True)
    publish = actions.add_parser("publish", help="Preview or publish a verified host bundle")
    publish.add_argument("--bundle", type=Path, help="Use an existing release bundle with BUILD.json")
    publish.add_argument("--apply", action="store_true")
    probe = actions.add_parser("check", help="Check hook trust and real desktop capture now")
    for parser in (publish, probe):
        parser.add_argument("--settings")
        parser.add_argument("--codex", type=Path, help="CLI executable shipped with the target Codex App")


def _plugin(executable: Path, *args: str) -> dict:
    result = subprocess.run([str(executable), "plugin", *args, "--json"], cwd=Path.home(),
                            capture_output=True, text=True, timeout=45)
    if result.returncode:
        raise RuntimeError(f"Codex plugin {' '.join(args[:2])} exited with code {result.returncode}")
    return json.loads(result.stdout)


def _marketplace(executable: Path) -> Path | None:
    rows = _plugin(executable, "marketplace", "list")["marketplaces"]
    for row in rows:
        if row["name"] != MARKETPLACE:
            continue
        source = row.get("marketplaceSource") or {}
        if source.get("sourceType") != "local":
            raise RuntimeError("Hermes Learning marketplace is not a user-configured local source")
        return Path(source["source"]).resolve()
    return None


def _installed(executable: Path) -> dict:
    rows = _plugin(executable, "list", "--marketplace", MARKETPLACE)["installed"]
    return next((row for row in rows if row["pluginId"] == PLUGIN), {})


def _repoint(executable: Path, previous: Path | None, target: Path | None) -> None:
    if previous is None:
        _plugin(executable, "marketplace", "add", str(target))
        return
    if target is None:
        if _marketplace(executable) != previous:
            raise RuntimeError("Codex marketplace changed during release")
        _plugin(executable, "marketplace", "remove", MARKETPLACE)
        return
    with app_server(executable) as request:
        config = request("config/read", {"includeLayers": True})
        layer = next((entry for entry in config["layers"] if entry["name"]["type"] == "user"
                      and not entry.get("disabledReason")), None)
        if not layer:
            raise RuntimeError("Cannot read the writable user Codex configuration layer")
        source = layer["config"].get("marketplaces", {}).get(MARKETPLACE) or {}
        if source.get("source_type") != "local" or Path(source["source"]).resolve() != previous:
            raise RuntimeError("Codex marketplace changed during release or is managed in another layer")
        result = request("config/batchWrite", {"expectedVersion": layer["version"], "edits": [{
            "keyPath": "marketplaces." + MARKETPLACE + ".source",
            "value": str(target), "mergeStrategy": "replace",
        }]})
        if result["status"] != "ok":
            raise RuntimeError("Codex did not activate the requested marketplace source")


def _installed_build(row: dict) -> dict | None:
    version = row.get("version") or ""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+-]*", version):
        return None
    cache = plugin_cache(codex_home()) / version
    return build_identity(cache) if cache.is_dir() else None


def _activate(executable: Path, target: Path, expected: dict) -> tuple[bool, bool]:
    previous = _marketplace(executable)
    prior_plugin = _installed(executable) if previous else {}
    prior_build = _installed_build(prior_plugin)
    source_changed = previous != target
    install_needed = prior_build != expected or not prior_plugin.get("enabled")
    try:
        if source_changed:
            _repoint(executable, previous, target)
        if install_needed:
            _plugin(executable, "add", PLUGIN)
        installed = _installed(executable)
        if (_marketplace(executable) != target or _installed_build(installed) != expected
                or not installed.get("enabled")):
            raise RuntimeError("Installed Codex plugin does not match the selected release")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        if source_changed and _marketplace(executable) == target:
            _repoint(executable, target, previous)
            if previous and prior_plugin.get("enabled") and _installed_build(_installed(executable)) != prior_build:
                _plugin(executable, "add", PLUGIN)
                if _installed_build(_installed(executable)) != prior_build:
                    raise RuntimeError("Codex source was restored, but its previously installed build needs inspection")
        raise
    return source_changed, install_needed


def execute(args) -> tuple[dict, int]:
    settings = Settings.load(args.settings)
    cli = args.codex or settings.codex_monitor_cli or shutil.which("codex")
    if not cli:
        raise ValueError("Specify the target Codex App executable with --codex")
    executable = Path(cli).expanduser().absolute()
    if args.codex_host_action == "check":
        status = check(settings, executable)
        return status, 0 if status["state"] == "ready" else 2

    if args.bundle:
        target = args.bundle.expanduser().resolve()
        expected = verify_bundle(target)["build"]
    else:
        expected = build_identity()
        target = settings.home.parent / "releases" / expected["version"] / ("plugin-" + expected["digest"][:16])
    plan = {"plugin": PLUGIN, "marketplace_source": str(target), "build": expected}
    if not args.apply:
        return {**plan, "state": "preview"}, 0
    released = verify_bundle(target) if args.bundle else build_bundle(ROOT, target)
    if released["build"] != expected:
        raise RuntimeError("Host release changed after it was selected")
    manifest = target / ".agents/plugins/marketplace.json"
    marketplace = json.loads(manifest.read_text())
    if (marketplace.get("name") != MARKETPLACE
            or not any(entry.get("name") == PLUGIN_NAME and entry.get("source") == {"source": "local", "path": "./"}
                       for entry in marketplace.get("plugins", []))):
        raise ValueError("The release is not the local Hermes Learning marketplace")
    with exclusive(settings.state / "codex-capture-health.lock"):
        cutover = int(time.time())
        source_changed, installed = _activate(executable, target, expected)
        capture = check_locked(settings, executable, since=cutover if installed else None)
    state = {
        "ready": "published_verified",
        "waiting_for_turn": "published_awaiting_desktop_turn",
    }.get(capture["state"], "capture_needs_attention")
    return {**plan, "state": state, "source_changed": source_changed, "reinstalled": installed,
            "capture": capture}, 2 if state == "capture_needs_attention" else 0
