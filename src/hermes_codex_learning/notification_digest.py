"""Quiet daily summaries of the bridge's recorded learning activity."""
from __future__ import annotations

import json
import time
from collections import Counter
from datetime import date, datetime, time as local_time, timedelta
from itertools import chain
from zoneinfo import ZoneInfo

from .notice_presentation import brief
from .notices import entities
from .notify import APPROVAL_REQUIRED, should_notify
from .store import atomic_text


DIGEST_AT = local_time(9, 30)
LAST_REPORT_DATE = "notification-digest:last-date"


def render(day, timezone, events):
    from .memory_housekeeping import LABELS
    reviews, kinds, projects = Counter(), Counter(), Counter()
    housekeeping = Counter()
    document_sources = set()
    unresolved_housekeeping = 0
    scheduled_retries, shared_skills = set(), set()
    changes = approvals = important = recovered = 0
    for event in events:
        kind = event["kind"]
        kinds[kind] += 1
        if kind == "memory.housekeeping" and event["state"] in {"applied", "rejected"}:
            housekeeping.update(LABELS[k] for k in event["basis"] if k in LABELS)
            for proof in event.get("references", []):
                document_sources.add(brief(event["project"] + "/" + proof["path"], 220))
        elif kind == "memory.housekeeping":
            unresolved_housekeeping += 1
        if kind == "review.finished":
            reviews[event.get("run_status")] += 1
            if project := event.get("project"):
                projects[project] += 1
            applied = event.get("applied_entities")
            if applied is None:
                applied = entities(event.get("applied") or [])
            changes += len(set(applied))
        approvals += int(kind == APPROVAL_REQUIRED or bool(event.get("approval_notice")))
        important += int(kind != APPROVAL_REQUIRED and should_notify(event))
        retry = event.get("retry") or {}
        if retry.get("state") == "waiting":
            scheduled_retries.add((retry.get("root_intent") or event["id"], retry.get("next_retry_index")))
        if kind == "review.finished" and retry.get("state") == "completed" and retry.get("retry_index"):
            recovered += 1
        if kind == "publication.applied" and event.get("name"):
            shared_skills.add(brief(event["name"]))

    lines = [f"# Hermes 自进化日报 · {day}", "", f"统计时区为 {timezone}。", ""]
    if not kinds:
        lines.append("当日没有记录到自进化活动。")
        return "\n".join(lines) + "\n"

    outcomes = "、".join(f"{label} {reviews[status]}" for status, label in (
        ("completed", "完成"), ("failed", "失败"), ("interrupted", "中断"), ("unknown", "结果待核对"),
    ) if reviews[status])
    lines.append(f"- 复盘 {reviews.total()} 轮，记录到 {changes} 项生效变更。" + (f"{outcomes}。" if outcomes else ""))
    lines.append(f"- 待审批提醒 {approvals} 条，重要异常或升级提醒 {important} 条。")
    if housekeeping or kinds["memory.housekeeping"] or kinds["memory.housekeeping.deferred"]:
        details = [f"{kind} {count} 项" for kind, count in housekeeping.items()]
        if kinds["memory.housekeeping.deferred"]:
            details.append(f"暂缓整理记录 {kinds['memory.housekeeping.deferred']} 条")
        if unresolved_housekeeping:
            details.append(f"尚未办结的处理记录 {unresolved_housekeeping} 条")
        lines.append("- 项目记忆后台整理：" + ("，".join(details) or "处理结果待核对") + "。")
        lines.extend(f"  - 文档依据 {source}" for source in sorted(document_sources))
    lines.append(f"- 通用技能共享 {kinds['publication.applied']} 次，候选待检查记录 {kinds['publication.pending']} 条。")
    if shared_skills:
        names = "、".join(sorted(shared_skills)[:8])
        suffix = f" 等 {len(shared_skills)} 项" if len(shared_skills) > 8 else ""
        lines.append(f"- 本日共享的技能包括 {names}{suffix}。")
    if scheduled_retries or recovered:
        lines.append(f"- 安排自动重试 {len(scheduled_retries)} 次，重试后完成 {recovered} 轮。")
    if kinds["update.notice"]:
        lines.append(f"- 学习运行时更新记录 {kinds['update.notice']} 条。")
    if projects:
        lines.extend(("", "## 复盘项目", ""))
        lines.extend(f"- {brief(project, 120)} · {count} 轮" for project, count in projects.most_common(8))
    return "\n".join(lines) + "\n"


def write_due(settings, store, *, now=None):
    if not settings.notification_digest_enabled:
        return
    zone = ZoneInfo(settings.notification_digest_timezone) if settings.notification_digest_timezone else None
    local = datetime.fromtimestamp(time.time() if now is None else now, zone)
    previous_day = local.date() - timedelta(days=1)
    due = previous_day if local.time() >= DIGEST_AT else previous_day - timedelta(days=1)
    last = store.get(LAST_REPORT_DATE)
    # Start with the latest due report, then cover every missed day after that.
    day = date.fromisoformat(last) + timedelta(days=1) if last else due
    folder = settings.home / "reports" / "self-evolution"
    for _ in range(7):
        if day > due:
            return
        next_day = day + timedelta(days=1)
        start = datetime.combine(day, local_time.min, zone).timestamp()
        end = datetime.combine(next_day, local_time.min, zone).timestamp()
        rows = store.db.execute(
            "SELECT payload FROM notices WHERE created>=? AND created<? AND json_extract(payload,'$.kind') IN "
            "('review.finished','review.retry_scheduled','approval.required','publication.applied','publication.pending','update.notice',"
            "'memory.housekeeping.deferred') "
            "ORDER BY seq", (start, end))
        from .memory_housekeeping import digest_events
        report = render(day, settings.notification_digest_timezone or "宿主本地时区",
                        chain((json.loads(row[0]) for row in rows),
                              digest_events(store, start, end, settings.memory_housekeeping_projects)))
        atomic_text(folder / f"{day}.md", report)
        atomic_text(folder / "latest.md", report)
        store.set(LAST_REPORT_DATE, day.isoformat())
        day = next_day
