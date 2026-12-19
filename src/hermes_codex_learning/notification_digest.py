"""Quiet daily summaries of the bridge's recorded learning activity."""
from __future__ import annotations

import json
import shlex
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


def render(day, timezone, events, *, commands=None, awaiting=()):
    from .memory_housekeeping import LABELS
    reviews, kinds, projects = Counter(), Counter(), Counter()
    housekeeping = Counter()
    automatic = []
    refusals = skipped = 0
    document_sources = set()
    unresolved_housekeeping = 0
    scheduled_retries, shared_skills = set(), set()
    deferred = {task["prior_notice"] for task in awaiting if task.get("prior_notice")}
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
            refusals += len(event.get("refused") or [])
            skipped += int(bool(event.get("no_change")))
            if project := event.get("project"):
                projects[project] += 1
            applied = event.get("applied_entities")
            if applied is None:
                applied = entities(event.get("applied") or [])
            changes += len(set(applied))
        reminder = event.get("approval_notice") or event
        if (kind == APPROVAL_REQUIRED or event.get("approval_notice")) and reminder.get("id") not in deferred:
            approvals += 1
        important += int(kind != APPROVAL_REQUIRED and should_notify(event))
        retry = event.get("retry") or {}
        if retry.get("state") == "waiting":
            scheduled_retries.add((retry.get("root_intent") or event["id"], retry.get("next_retry_index")))
        if kind == "review.finished" and retry.get("state") == "completed" and retry.get("retry_index"):
            recovered += 1
        if kind == "publication.applied" and event.get("name"):
            shared_skills.add(brief(event["name"]))
            if event.get("automatic"):
                automatic.append(event)

    lines = [f"# Hermes 自进化日报 · {day}", "", f"统计时区为 {timezone}。", ""]
    if not kinds and not awaiting:
        lines.append("当日没有记录到自进化活动。")
        return "\n".join(lines) + "\n"

    outcomes = "、".join(f"{label} {reviews[status]}" for status, label in (
        ("completed", "完成"), ("failed", "失败"), ("interrupted", "中断"), ("unknown", "结果待核对"),
    ) if reviews[status])
    lines.append(f"- 复盘 {reviews.total()} 轮，记录到 {changes} 项生效变更。" + (f"{outcomes}。" if outcomes else ""))
    lines.append(f"- 待审批提醒 {approvals} 条，重要异常或升级提醒 {important} 条。")
    lines.append(f"- 复盘未变更 {skipped} 轮，被拒绝的写入 {refusals} 次。")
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
    if automatic:
        from .publication_guardian import REASONS
        from .publication_tiers import LABELS
        lines.extend(("", "## 当日自动生效的共享版本", "",
                      "共享不授予执行权。可在审批页点「撤回自动共享」，或在插件目录执行对应命令。", ""))
        second_heading = False
        for item in sorted(automatic, key=lambda row: row.get("tier") == 2):
            if item.get("tier") == 2 and not second_heading:
                lines.extend(("", "### 第二档 · 两次独立审查通过", "",
                              "本节只记录文档共享。实际操作前仍须取得用户对本次操作的明确授权。", ""))
                second_heading = True
            name, version = item["name"], item["version"]
            tier = LABELS.get(item.get("tier"), "自动审查")
            lines.append(f"- {tier} · {brief(name, 120)} · {brief(version, 64)} · "
                         + REASONS.get(item.get("review_reason"), "通过共享检查。"))
            command = (commands or {}).get((name, version))
            if command:
                lines.extend(("", "  ```sh", "  " + command, "  ```", ""))
            else:
                lines.append("  该版本已被替代、撤回或无法直接恢复，请在审批页核对当前版本。")
    if awaiting:
        lines.extend(("", f"## 第二档待补证 · 生成时仍有 {len(awaiting)} 项", "",
                      "以下版本仅保留在来源项目，不计入人工待审。"))
        for task in sorted(awaiting, key=lambda item: item["name"]):
            previous = task["previous_version"]
            status = f"原共享版 {brief(previous, 64)} 继续生效" if previous else "暂无共享版"
            lines.append(f"- {brief(task['name'], 120)} · {brief(task['version'], 64)} · {status}。{task['reason']}")
    if projects:
        lines.extend(("", "## 复盘项目", ""))
        lines.extend(f"- {brief(project, 120)} · {count} 轮" for project, count in projects.most_common(8))
    return "\n".join(lines) + "\n"


def rollback_commands(store):
    from .publication_review import rollback_target
    commands = {}
    for name, publication in store.get("publications-v1", {}).items():
        sources = publication.get("sources", [])
        if not sources or not (target := rollback_target(store, name, publication, sources[0])):
            continue
        args = ["scripts/bridge", "publication-review", "rollback", "--cwd=" + sources[0],
                "--name=" + name, "--revision", target["revision"]]
        if not any("\n" in arg or "\r" in arg or "```" in arg for arg in args):
            commands[name, target["version"]] = shlex.join(args)
    return commands


def pending_digest(settings, store, today):
    """One live snapshot even after downtime. Old versions and settled cards drop out."""
    from .notices import publish
    from .notify import approval_is_pending
    from .publication_tiers import DUAL, LABELS
    identifier = "approval-digest:" + today.isoformat()
    decisions = store.get("publication-decisions", {})
    pending = {}
    dual = store.get("publication-policy-v1", {}).get("mode") == DUAL
    markers = []
    for (raw,) in store.db.execute(
            "SELECT payload FROM notices WHERE json_extract(payload,'$.daily')=1 "
            "OR json_extract(payload,'$.approval_notice.daily')=1 ORDER BY seq"):
        event = json.loads(raw)
        reminder = event.get("approval_notice") or event
        if not approval_is_pending(settings, store, reminder):
            continue
        if reminder.get("approval_subject") == "publication":
            name = reminder["name"]
            tier = decisions.get(name, {}).get("review_tier")
            if dual and tier == 2:
                marker = "second-tier-reminded:" + reminder["id"]
                if store.get(marker):
                    continue
                markers.append(marker)
            detail = f"{LABELS.get(tier, '共享')} · {brief(name, 120)}"
        else:
            detail = "项目审批 · " + brief(reminder.get("project", ""), 120)
        pending[reminder["id"]] = detail
    if pending:
        message = f"今日待审批 {len(pending)} 项，请在审批页核对最新版本。"
        event = {"id": identifier, "kind": "approval.digest", "message": message,
                 "receipt": message + "\n" + "\n".join(pending.values())}
        publish(settings, store.notice(event))
        for marker in markers:
            store.set(marker, identifier)


def write_due(settings, store, *, now=None):
    if not settings.notification_digest_enabled:
        return
    zone = ZoneInfo(settings.notification_digest_timezone) if settings.notification_digest_timezone else None
    local = datetime.fromtimestamp(time.time() if now is None else now, zone)
    from .publication_tiers import MODES
    reminder_day = "approval-digest:last-date"
    if (local.time() >= DIGEST_AT and store.get("publication-policy-v1", {}).get("mode") in MODES
            and store.get(reminder_day) != local.date().isoformat()):
        pending_digest(settings, store, local.date())
        store.set(reminder_day, local.date().isoformat())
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
        from .publication_review import awaiting_evidence
        report = render(day, settings.notification_digest_timezone or "宿主本地时区",
                        chain((json.loads(row[0]) for row in rows),
                              digest_events(store, start, end, settings.memory_housekeeping_projects)),
                        commands=rollback_commands(store), awaiting=list(awaiting_evidence(settings, store)))
        atomic_text(folder / f"{day}.md", report)
        atomic_text(folder / "latest.md", report)
        store.set(LAST_REPORT_DATE, day.isoformat())
        day = next_day
