from __future__ import annotations

import json
import plistlib
import subprocess
import time
from pathlib import Path

from .approval_receipts import ATTENTION as APPROVAL_RECEIPTS_ATTENTION
from .approvals import ID_PATTERN, pending_proposal_id
from .notice_presentation import CAPTURE_WARNING, notice_presentation
from .review_input import BUDGET_EXHAUSTED
from .review_receipt import receipt_text
from .review_summary import summary_text
from .store import atomic_json, digest
from .macos_bundle import (APP_ID, APP_EXECUTABLE, GLOBAL_APP_ID, LEGACY_GLOBAL_APP_ID, bundle_identifier,
                           global_notifier_app, installed_legacy_project_notifier, notifier_app)

APPROVAL_REQUIRED = "approval.required"
IMPORTANT_UPDATE_STATES = frozenset({"plan_required", "mechanism_review_required", "unknown", "rolled_back"})
PROPOSAL_DIRECTORIES = {"memory": "memory", "user": "memory", "skills": "skills"}


def notification_scope(event: dict) -> str:
    if (event["kind"] in {"approval.digest", "publication.applied", "publication.pending"}
            or (event["kind"] == APPROVAL_REQUIRED and event.get("approval_subject") == "publication")):
        return "global"
    return "project" if event.get("project") else "system"


def _pending_file(home: Path, target: str, identifier: str) -> bool:
    path = home / "pending" / PROPOSAL_DIRECTORIES[target] / (identifier + ".json")
    return not any(p.is_symlink() for p in (path, path.parent, path.parent.parent)) and path.is_file()


def _pending_home(settings, project):
    from .memory_housekeeping import enabled
    if enabled(settings, project):
        from .shared_storage import directories
        return directories(settings, project)[0]
    return settings.home


def _managed_record(settings, project, home, identifier):
    from .memory_housekeeping import background_record, enabled
    if not enabled(settings, project) or not _pending_file(home, "memory", identifier):
        return None
    path = home / "pending/memory" / (identifier + ".json")
    try:
        if path.stat().st_size <= 65536:
            record = json.loads(path.read_bytes())
            if background_record(record) and record.get("id") == identifier:
                return record
    except (OSError, ValueError):
        pass
    return None


def background_memory_count(settings, store, project, identifiers):
    from .memory_housekeeping import enabled, status_key
    if not enabled(settings, project):
        return 0
    home = _pending_home(settings, project)
    count = 0
    for identifier in identifiers:
        record = _managed_record(settings, project, home, identifier)
        if record:
            status = store.get(status_key(project, identifier), {})
            if status.get("revision") != digest(record) or status.get("state") != "decision":
                count += 1
    return count


def approval_notice(settings, event: dict) -> dict | None:
    project = event.get("project")
    if (event["kind"] != "review.finished" or not event.get("staged")
            or not project or settings.project_for(project) != project):
        return None

    proposals = {"memory": set(), "user": set(), "skills": set()}
    for fact in event["staged"]:
        identifier = pending_proposal_id(fact)
        if not identifier or fact.get("tool") not in ("memory", "skill_manage"):
            continue
        subsystem = "memory" if fact["tool"] == "memory" else "skills"
        target = "user" if subsystem == "memory" and fact.get("target") == "user" else subsystem
        home = _pending_home(settings, project)
        if target == "memory" and _managed_record(settings, project, home, identifier):
            continue
        if _pending_file(home, target, identifier):
            proposals[target].add(identifier)

    counts, details, entities = [], [], []
    for target, label, instruction in (
        ("memory", "记忆", "请在项目审批页查看差异。"),
        ("user", "用户档案", "请在学习实例的 Hermes 中运行 /memory pending。"),
        ("skills", "技能", "请在学习实例的 Hermes 中运行 /skills pending。"),
    ):
        identifiers = sorted(proposals[target])
        if identifiers:
            counts.append(f"{len(identifiers)} 项{label}提案")
            details.append(f"{label}提案 {'、'.join(identifiers)}。{instruction}")
            entities.extend(f"{target}:{identifier}" for identifier in identifiers)
    if not entities:
        return None

    summary = f"[{Path(project).name or project}] {'、'.join(counts)}待审批"
    return {"id": event["id"] + ":approval", "kind": APPROVAL_REQUIRED, "project": project,
            "message": summary, "receipt": "\n\n".join([summary, *details]),
            "pending_entities": entities, "project_approval": bool(proposals["memory"])}


def approval_is_pending(settings, store, notice: dict) -> bool:
    project = notice.get("project") or notice.get("scope")
    if not project or settings.project_for(project) != project:
        return False
    proposals = [entity.partition(":") for entity in notice.get("pending_entities", []) if isinstance(entity, str)]
    if notice.get("approval_subject") == "publication":
        from .publication_review import pending

        name = next((identifier for target, _, identifier in proposals if target == "publication"), None)
        if not name:
            return False
        current = store.get("publication-decisions", {}).get(name, {})
        # A candidate digest can repeat across policy generations. Only
        # legacy cards without an epoch or topic may fall back to it.
        if current.get("review_notice") or current.get("review_epoch"):
            return (current.get("review_notice") == notice["id"]
                    and any(pending(settings, store, project, name=name)))
        return any(digest(candidate) == notice.get("review_candidate")
                   for candidate, *_ in pending(settings, store, project, name=name))
    home = _pending_home(settings, project)
    for target, _, identifier in proposals:
        if target not in PROPOSAL_DIRECTORIES or not ID_PATTERN.fullmatch(identifier) or not _pending_file(home, target, identifier):
            continue
        record = _managed_record(settings, project, home, identifier) if target == "memory" else None
        if record:
            from .memory_housekeeping import status_key
            status = store.get(status_key(project, identifier), {})
            if (notice.get("approval_subject") == "project_memory" and status.get("state") == "decision"
                    and status.get("revision") == digest(record) and status.get("topic") == notice.get("review_candidate")):
                return True
        elif notice.get("approval_subject") != "project_memory":
            return True
    return False


def update_notice_state(event: dict) -> str | None:
    state = event.get("update_state")
    if isinstance(state, str):
        return state
    # Older updater events recorded the structured state in the receipt.
    _, _, detail = (event.get("receipt") or "").partition("\n")
    if detail:
        try:
            result = json.loads(detail)
        except ValueError:
            return None
        if isinstance(result, dict):
            state = result.get("state")
            if isinstance(state, str):
                return state
    return None


def should_notify(event: dict) -> bool:
    kind = event.get("kind")
    if kind == APPROVAL_REQUIRED and event.get("daily"):
        return False
    if kind in {APPROVAL_REQUIRED, APPROVAL_RECEIPTS_ATTENTION, CAPTURE_WARNING, "approval.digest"}:
        return True
    if kind == "update.notice":
        return update_notice_state(event) in IMPORTANT_UPDATE_STATES
    if kind in {"review.finished", "review.retry_scheduled"}:
        if event.get("uncertain") or event.get("run_status") == "unknown":
            return True
        retry = event.get("retry") or {}
        return retry.get("state") in {"blocked", "exhausted"} and not event.get("model_failover")
    return False


def notification_events(event: dict):
    if (reminder := event.get("approval_notice")) and not reminder.get("daily"):
        yield reminder
    if should_notify(event):
        yield event


def message(event: dict) -> str:
    text = _message(event)
    from .review_retries import retry_text
    recovery = retry_text(event.get("retry"))
    if recovery:
        text += "；" + recovery
    if event.get("kind") == "review.finished":
        summary = summary_text(event.get("review_summary"))
        if summary:
            preview = " ".join(summary.split())
            text += "\n" + (preview if len(preview) <= 100 else preview[:99].rstrip() + "…")
    return f"[{Path(event['project']).name}] {text}" if event.get("project") else text


def _message(event: dict) -> str:
    kind = event.get("kind")
    if kind == APPROVAL_REQUIRED and event.get("approval_subject") == "project_memory":
        return "项目记忆有需要确认的差异"
    if kind == APPROVAL_RECEIPTS_ATTENTION:
        return f"项目记忆批量审批有 {event['count']} 笔回执待核对"
    if kind == "publication.applied":
        return "Hermes 已发布 1 项通用技能：" + event["name"]
    if kind == APPROVAL_REQUIRED and event.get("approval_subject") == "publication":
        return "通用技能待审 · " + event["name"]
    if kind == "publication.pending":
        return "Hermes 有 1 项通用候选待验证，尚未共享：" + event["name"]
    if kind == "review.started":
        return f"Hermes 正在第 {event['retry_index']} 次重试复盘" if event.get("retry_index") else "Hermes 正在整理本轮经验"
    if kind == "review.retry_scheduled":
        return "Hermes 已保留上次复盘记录"
    if kind == "skill.loaded":
        return f"本轮已加载 Hermes 技能：{event.get('name', '')}"
    from .notices import entities
    applied = event.get("applied_entities", entities(event.get("applied", [])))
    staged = [] if event.get("approval_notice") else entities(event.get("staged", []))
    if event.get("run_status") in {"failed", "interrupted", "unknown"}:
        reason = ("Hermes 复盘输入超出预算" if event.get("failure_reason") == BUDGET_EXHAUSTED
                  else "Hermes 本次学习未完成")
        return f"{reason}，已保留执行记录" + (f"，已有 {len(applied)} 项变更生效" if applied else "")
    if applied or staged:
        parts = ([f"Hermes 已学习：{len(applied)} 项变更生效"] if applied else [])
        if staged:
            parts.append(f"{len(staged)} 项修改等待原生批准，尚未生效")
        if event.get("refused"):
            parts.append(f"{len(event['refused'])} 次操作尝试被拒绝")
        return "；".join(parts)
    if event.get("refused"):
        return f"Hermes 完成复盘，{len(event['refused'])} 次操作尝试被拒绝"
    return "Hermes 已完成复盘，本轮没有新增经验"


def persist_receipt(state: Path, event: dict) -> Path:
    path = state / "receipts" / (digest(event["id"]) + ".json")
    if not path.exists():
        detail = event.get("receipt") or receipt_text(event, {}, event.get("created", time.time()))
        receipt = {"id": event["id"], "scope": event.get("scope") or event.get("project") or "global",
                   "summary": event["message"], "text": detail, "kind": event["kind"],
                   "notification_scope": notification_scope(event)}
        if presentation := notice_presentation(event):
            receipt["presentation"] = presentation
        if event.get("kind") == APPROVAL_REQUIRED:
            receipt["project_approval"] = event["project_approval"]
            if event.get("approval_subject"):
                receipt["approval_subject"] = event["approval_subject"]
        atomic_json(path, receipt)
    return path


def macos_notification(state: Path, event: dict) -> dict:
    path = persist_receipt(state, event)
    record = {"dispatched": False, "visibility": "unknown", "transport": APP_ID}
    try:
        record["receipt_path"] = str(path)
        project_app = notifier_app()
        app = project_app
        if notification_scope(event) in {"global", "system"}:
            sender = global_notifier_app(project_app)
            if (bundle_identifier(sender) in (GLOBAL_APP_ID, LEGACY_GLOBAL_APP_ID)
                    and (sender / "Contents/MacOS" / APP_EXECUTABLE).is_file()):
                app = sender
        if not app.exists():
            app = installed_legacy_project_notifier(app) or app
        record["transport"] = bundle_identifier(app) or APP_ID
        binary = app / "Contents" / "MacOS" / APP_EXECUTABLE
        result = subprocess.run([str(binary), "--post", str(path)], capture_output=True, text=True, timeout=10)
        return {**record, "dispatched": result.returncode == 0,
                "error": (result.stderr.strip() or f"Notifier exited with {result.returncode}") if result.returncode else None}
    except (OSError, plistlib.InvalidFileException, subprocess.TimeoutExpired) as exc:
        return {**record, "error": str(exc)}
