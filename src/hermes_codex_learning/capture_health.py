"""Monitor Codex Desktop capture from host and bridge metadata, without running hooks."""
from __future__ import annotations

import math
import os
import sqlite3
import sys
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from .codex_hooks import EVENTS, TRUSTED, codex_home, inspect_hooks, plugin_cache
from .config import Settings
from .store import ReadStore, Store, atomic_json, digest
from .updates import exclusive, read_json

INTERVAL = 300
CHANGE_POLL = 15
SETTLE = 30
OVERLAP = 900
STATUS_FILE = "codex-capture-health.json"
ISSUES = {
    "authorization": "在 Codex「设置 → Hooks」审阅并信任 Hermes Learning 的 hooks。",
    "disabled_hooks": "在 Codex「设置 → Hooks」检查 Hermes Learning 的启用状态。",
    "missing_hooks": "核对 Codex 中已启用的 Hermes Learning 插件和 hooks 列表。",
    "missing_events": "连续两个已完成的 Codex 回合没有对应的 Hermes 采集事件。请在 Codex「设置 → Hooks」核对 Hermes Learning。",
}


def _generation(path: Path) -> tuple:
    try:
        info = path.stat()
        return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
    except OSError:
        return ()


def _watch_stamp(executable: Path, home: Path) -> tuple:
    cache = plugin_cache(home)
    versions = sorted((item.name, _generation(item / "hooks/codex.json")) for item in cache.glob("*"))
    return (_generation(executable), _generation(home / "config.toml"), _generation(cache), versions)


def _database(home: Path, name: str) -> str:
    versions = [file for file in home.glob(name + "_*.sqlite")
                if file.stem.removeprefix(name + "_").isdigit() and file.is_file()]
    if not versions:
        raise FileNotFoundError(name)
    path = max(versions, key=lambda path: int(path.stem.rsplit("_", 1)[1]))
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise PermissionError("Unverified Codex database")
    return path.as_uri() + "?mode=ro"


@contextmanager
def host_history(host_home: Path):
    with closing(sqlite3.connect(_database(host_home, "state"), uri=True, timeout=2)) as host:
        host.execute("ATTACH DATABASE ? AS history", (_database(host_home, "thread_history"),))
        host.execute("PRAGMA query_only = ON")
        yield host


def _observations(settings: Settings, host_home: Path, since: int, start: int, end: int) -> list[dict]:
    with host_history(host_home) as host:
        candidates = host.execute("""
            SELECT c.id, t.turn_id, c.cwd, t.started_at, t.completed_at
            FROM threads c CROSS JOIN history.thread_turns t ON t.thread_id = c.id
            WHERE c.updated_at >= ? AND c.originator = 'Codex Desktop' AND c.source = 'vscode'
              AND (c.thread_source = 'user' OR c.thread_source IS NULL) AND c.agent_role IS NULL
              AND t.completed_at BETWEEN ? AND ?
              AND (t.root_turn_id = t.turn_id OR t.root_turn_id IS NULL)
              AND t.first_user_item_id IS NOT NULL AND t.status = 'completed'
            ORDER BY t.completed_at DESC, c.id DESC, t.turn_id DESC
        """, (start, start, end)).fetchall()
    observations, projects = [], {}
    with closing(ReadStore(settings.state)) as bridge:
        for chat, turn, cwd, started, ended in candidates:
            if not cwd:
                continue
            if cwd not in projects:
                projects[cwd] = settings.project_for(cwd)
            if projects[cwd] is None or bridge.get("excluded-chat:" + chat):
                continue
            key = digest([chat, turn])
            if bridge.get("capture-refusal:" + key) or bridge.get("withheld-turn:" + key):
                continue
            rows = bridge.db.execute("""
                SELECT DISTINCT json_extract(payload, '$.hook_event_name')
                FROM events
                WHERE json_extract(payload, '$.session_id') = ? AND json_extract(payload, '$.turn_id') = ?
                  AND created >= ?
                  AND coalesce(json_extract(payload, '$.bridge_executor'), 'Codex App') = 'Codex App'
            """, (chat, turn, since))
            events = {row[0] for row in rows}
            observed = "verified" if {"UserPromptSubmit", "Stop"} <= events else "partial" if events else "missing"
            # An in-flight turn can confirm recovery if both hooks ran after
            # cutover. Missing earlier evidence in such a turn is inconclusive.
            if observed != "verified" and (started is None or started < since):
                continue
            observations.append({"key": key, "ended": ended, "observed": observed})
    return observations


def _hook_state(report: dict) -> tuple[str, list[dict]]:
    entries = report["entries"]
    hooks = [hook for entry in entries for hook in entry["hooks"]]
    if len(entries) != 1 or any(entry["errors"] for entry in entries):
        return "unavailable", hooks
    if report["ready"]:
        return "ready", hooks
    if any(hook["trustStatus"] in {"modified", "untrusted"} for hook in hooks):
        return "authorization", hooks
    if any(not hook["enabled"] for hook in hooks):
        return "disabled_hooks", hooks
    if {hook["eventName"] for hook in hooks} != EVENTS:
        return "missing_hooks", hooks
    return "unavailable", hooks


def _incident(issue: str, after: int) -> dict:
    return {"id": "codex-capture:" + str(uuid.uuid4()), "issue": issue, "after": after}


def _record(settings: Settings, state: dict) -> dict:
    atomic_json(settings.state / STATUS_FILE, state)
    incident = state.get("incident")
    if not incident or incident.get("published"):
        return _public(state)
    from .notices import publish
    from .notify import CAPTURE_WARNING, macos_notification

    resolved = bool(incident.get("resolved"))
    title = "Codex 采集曾中断，现已恢复" if resolved else "Codex 采集中断"
    detail = ISSUES[incident["issue"]]
    if resolved:
        detail += "\n已收到新回合的提问和结束事件。"
    elif incident["issue"] == "authorization":
        title += " · Hooks 待授权"
    with closing(Store(settings.state)) as store:
        event = store.notice({"id": incident["id"], "kind": CAPTURE_WARNING, "title": title, "message": title,
                              "receipt": detail, "resolved": resolved})
        publish(settings, event)
        if settings.notifications and sys.platform == "darwin":
            # Whichever process claims this notice first posts it once.
            for notice in store.consume("os-notification", 1, identifier=event["id"]):
                store.set("notification:" + notice["id"], macos_notification(settings.state, notice))
    incident["published"] = True
    atomic_json(settings.state / STATUS_FILE, state)
    return _public(state)


def _public(state: dict) -> dict:
    return {key: state[key] for key in ("state", "issue", "checked_at", "hook_state", "trusted_hooks",
                                        "expected_hooks", "last_verified_at", "missing_turns") if key in state}


def status(settings: Settings, *, now=None) -> dict | None:
    if settings.codex_monitor_cli is None:
        return None
    now = now if now is not None else time.time()
    try:
        state = _public(read_json(settings.state / STATUS_FILE, {}))
    except (OSError, ValueError, TypeError):
        return {"state": "unavailable", "issue": "monitor_unavailable"}
    if not state:
        return {"state": "waiting_for_check"}
    if not isinstance(state.get("checked_at"), (float, int)):
        return {"state": "unavailable", "issue": "monitor_unavailable"}
    if now - state["checked_at"] > 2 * INTERVAL:
        state.update(state="unavailable", issue="monitor_stale")
    return state


def check_locked(settings: Settings, executable: Path, *, now=None, since=None) -> dict:
    now = math.floor(time.time() if now is None else now)
    host_home = codex_home()
    previous = read_json(settings.state / STATUS_FILE, {})
    scope = digest([str(host_home), str(settings.project), settings.capture_scope, settings.excluded_projects])
    if previous.get("scope") != scope:
        previous = {}
    incident = previous.get("incident")
    active = incident and not incident.get("resolved")
    result = {**previous, "scope": scope, "checked_at": now, "issue": None,
              "expected_hooks": len(EVENTS)}
    try:
        hook_state, hooks = _hook_state(inspect_hooks(executable, settings.project))
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        hook_state, hooks = "unavailable", []
    result.update(hook_state=hook_state, trusted_hooks=sum(
        hook["enabled"] and hook["trustStatus"] in TRUSTED for hook in hooks))
    if hook_state == "unavailable":
        result.update(state="unavailable", issue="hook_check_unavailable")
        return _record(settings, result)

    generation = digest([_generation(executable), sorted((h["key"], h.get("currentHash")) for h in hooks)])
    baseline = previous.get("baseline", now)
    if previous.get("generation") and previous["generation"] != generation:
        # Include real turns that completed after the update but before the check.
        baseline = max(baseline, previous.get("last_probe", now))
    if since is not None:
        baseline = max(baseline, since)
    if baseline > previous.get("baseline", 0):
        result.update(recent=[], scan_end=baseline, last_verified_at=None, missing_turns=0)
    result.update(generation=generation, last_probe=now, baseline=baseline)
    if hook_state != "ready":
        result.update(state="interrupted", issue=hook_state,
                      incident={**(incident if active else _incident(hook_state, now)), "after": now})
        return _record(settings, result)

    end = now - SETTLE
    start = max(baseline, result.get("scan_end", baseline) - OVERLAP)
    try:
        observations = _observations(settings, host_home, baseline, start, end)
    except (OSError, RuntimeError, sqlite3.Error):
        result.update(state="unavailable", issue="activity_unavailable")
        return _record(settings, result)
    recent = {item["key"]: item for item in result.get("recent", []) if item["ended"] < start}
    recent.update({item["key"]: item for item in observations})
    ordered = sorted(recent.values(), key=lambda item: (item["ended"], item["key"]))
    verified = max((item["ended"] for item in ordered if item["observed"] == "verified"), default=0)
    last_verified = max(verified, result.get("last_verified_at") or 0)
    missing = 0
    last_gap = result.get("last_gap", [0, ""])
    for item in ordered:
        missing = missing + 1 if item["observed"] == "missing" else 0
        bound = [item["ended"], item["key"]]
        if missing >= 2 and bound > last_gap:
            last_gap = bound
            if not active:
                incident, active = _incident("missing_events", item["ended"]), True
            else:
                incident = {**incident, "after": max(incident["after"], item["ended"])}

    state, issue = "waiting_for_turn", None
    if active and last_verified > incident["after"]:
        incident, active = {**incident, "resolved": True}, False
    if active and (missing >= 2 or incident["issue"] == "missing_events"):
        state, issue = "interrupted", "missing_events"
    elif active:
        state, issue = "waiting_for_turn", "verification_after_authorization"
    elif ordered and ordered[-1]["observed"] != "verified":
        state, issue = "waiting_for_turn", "partial_events" if missing == 0 else "one_missing_turn"
    elif last_verified:
        state = "ready"
    result.update(state=state, issue=issue, incident=incident, recent=ordered[-2:], scan_end=max(end, start),
                  last_gap=last_gap, last_verified_at=last_verified or None, missing_turns=missing)
    return _record(settings, result)


def check(settings: Settings, executable: Path, *, now=None) -> dict:
    with exclusive(settings.state / "codex-capture-health.lock"):
        return check_locked(settings, executable, now=now)


def watch(config: Path, stop) -> None:
    next_check, previous_stamp = 0.0, None
    while not stop.is_set():
        try:
            settings = Settings.load(config)
            if settings.codex_monitor_cli is not None:
                executable = settings.codex_monitor_cli
                stamp = (settings.state, _watch_stamp(executable, codex_home()))
                if stamp != previous_stamp or time.monotonic() >= next_check:
                    check(settings, executable)
                    previous_stamp, next_check = stamp, time.monotonic() + INTERVAL
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            # The supervisor and review worker must outlive a failed health probe.
            print(f"Codex capture monitor will retry ({type(exc).__name__})", file=sys.stderr, flush=True)
        stop.wait(CHANGE_POLL)
