"""Read-only self-evolution workbench projections for the local desktop console.

This module never calls a model, never modifies Hermes-owned state, and is not
exposed through MCP. Write decisions continue through revision-checked CLI/IPC
commands (approvals, publication-review, publication-policy, review-retry).
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from pathlib import Path

from .approvals import ID_PATTERN, pending_proposal_id
from .config import Settings
from .notices import entities
from .notify import update_notice_state
from .progress import summarize as summarize_progress
from .publication_followup import BACKGROUND
from .publication_guardian import REASONS as GUARDIAN_REASONS, policy as publication_policy_state
from .publication_review import (
    AUTOMATIC_KEEP,
    KEEP,
    ROLLBACKS,
    UNASSESSED,
    enabled as publication_review_enabled,
    list_pending as list_publication_pending,
)
from .review_retries import ReviewRetryQueue
from .review_summary import summary_text
from .store import ReadStore, redact

DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIMELINE_KINDS = {
    "all": ("review.finished", "publication.applied", "publication.pending", "review.retry_scheduled", "update.notice", "skill.loaded"),
    "review": ("review.finished",),
    "publication": ("publication.applied", "publication.pending"),
    "retry": ("review.retry_scheduled",),
    "update": ("update.notice",),
    "recall": ("skill.loaded",),
}


def _scrub_value(settings: Settings, value):
    if settings.data_policy.get("mode") in {"trusted_enterprise", "trusted_local"}:
        from .enterprise import scrub
        return scrub(value)
    return redact(value)


def _enterprise_bodies_allowed(settings: Settings) -> bool:
    if settings.data_policy.get("mode") != "trusted_enterprise":
        return True
    from .enterprise import boundary
    return bool(boundary(settings.data_policy))


def _pending_memory_file(home: Path, identifier: str) -> bool:
    path = home / "pending" / "memory" / (identifier + ".json")
    return not path.is_symlink() and path.is_file()


def _authorized_projects(settings: Settings, store: ReadStore) -> list[str]:
    candidates = {str(settings.project)}
    for (value,) in store.db.execute("SELECT value FROM meta WHERE key LIKE 'scope:%'"):
        try:
            project = json.loads(value).get("project")
        except (ValueError, AttributeError):
            project = None
        if isinstance(project, str):
            candidates.add(project)
    for (project,) in store.db.execute(
        "SELECT DISTINCT json_extract(payload,'$.project') FROM notices WHERE json_extract(payload,'$.project') IS NOT NULL"
    ):
        if isinstance(project, str):
            candidates.add(project)
    for (project,) in store.db.execute(
        "SELECT DISTINCT json_extract(payload,'$.source.project') FROM turns WHERE json_extract(payload,'$.source.project') IS NOT NULL"
    ):
        if isinstance(project, str):
            candidates.add(project)
    knowledge = store.get("knowledge-index-v1", {})
    for item in (knowledge.get("memory") or {}).values():
        if isinstance(item, dict) and isinstance(item.get("project"), str):
            candidates.add(item["project"])
    for item in (knowledge.get("skills") or {}).values():
        if isinstance(item, dict):
            for project in item.get("projects") or []:
                if isinstance(project, str):
                    candidates.add(project)
    authorized = set()
    for path in candidates:
        if not path or not Path(path).is_absolute():
            continue
        scoped = settings.project_for(path)
        if scoped is not None:
            authorized.add(scoped)
    return sorted(authorized)


def _project_filter(settings: Settings, project: str | None) -> str | None:
    if project is None:
        return None
    scoped = settings.project_for(project)
    if scoped is None:
        raise ValueError("An authorized absolute project path is required")
    return scoped


def _pending_memory_ids_by_project(settings: Settings, store: ReadStore, projects: list[str]) -> dict[str, list[str]]:
    if settings.uses_scoped_storage:
        from .shared_storage import directories
        scoped_map: dict[str, list[str]] = {}
        for project in projects:
            directory, _ = directories(settings, project)
            pending_dir = directory / "pending" / "memory"
            if (directory / "pending").is_symlink() or pending_dir.is_symlink() or not pending_dir.is_dir():
                continue
            ids = sorted(
                path.stem for path in pending_dir.iterdir()
                if path.is_file() and not path.is_symlink() and path.suffix == ".json" and ID_PATTERN.fullmatch(path.stem)
            )
            if ids:
                scoped_map[project] = ids
        return scoped_map
    by_project: dict[str, set[str]] = {}
    rows = store.db.execute(
        "SELECT json_extract(payload,'$.project') project, payload FROM notices "
        "WHERE json_extract(payload,'$.kind')='review.finished' AND json_extract(payload,'$.project') IS NOT NULL "
        "ORDER BY seq DESC"
    )
    for row in rows:
        project = settings.project_for(row["project"])
        if project is None:
            continue
        payload = json.loads(row["payload"])
        for fact in payload.get("staged") or []:
            if not isinstance(fact, dict) or fact.get("tool") != "memory":
                continue
            identifier = pending_proposal_id(fact)
            if identifier and ID_PATTERN.fullmatch(identifier) and _pending_memory_file(settings.home, identifier):
                by_project.setdefault(project, set()).add(identifier)
    return {project: sorted(ids) for project, ids in by_project.items()}


def _available_digests(settings: Settings) -> list[dict]:
    folder = settings.home / "reports" / "self-evolution"
    if not folder.is_dir():
        return []
    items = []
    for path in sorted(folder.iterdir(), reverse=True):
        if not path.is_file() or path.is_symlink() or path.suffix != ".md":
            continue
        stem = path.stem
        if not DATE_PATTERN.fullmatch(stem):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        preview = next((line.lstrip("- ").strip() for line in text.splitlines() if line.startswith("- ")), "")
        items.append({"date": stem, "preview": preview[:160], "bytes": len(text.encode("utf-8"))})
        if len(items) >= 30:
            break
    return items


def _live_runtime_info(settings: Settings, store: ReadStore) -> dict:
    worker = {"online": False, "state": store.get("state") or "unknown"}
    try:
        from .ipc import request
        health = request(settings, "worker_health", {}, timeout=1.0)
        worker.update({
            "online": True,
            "pid": health.get("pid"),
            "ready": health.get("ready"),
            "learning_api": health.get("learning_api"),
            "build": health.get("build"),
        })
    except Exception:
        pass

    model_info = {}
    try:
        from .model_sync import model_status
        ms = model_status(settings, store)
        pilot = ms.get("pilot") or {}
        sync = ms.get("sync") or {}
        codex = ms.get("codex") or {}
        observed = codex.get("observed_session") or {}
        model_info = {
            "active_model": pilot.get("model") or sync.get("active_model"),
            "provider": pilot.get("provider"),
            "effort": pilot.get("reasoning_effort") or sync.get("reasoning_effort"),
            "sync_enabled": settings.model_sync_enabled,
            "sync_mode": sync.get("mode"),
            "pinned": bool(sync.get("pinned_model")),
            "codex_model": observed.get("model") or codex.get("configured_model"),
        }
    except Exception:
        observed = store.get("codex-observed-model") or {}
        model_info = {"active_model": observed.get("model"), "sync_enabled": settings.model_sync_enabled}

    update_info = {}
    try:
        from .updates import Updater
        st = Updater(settings, create_directory=False).status()
        update_info = {
            "mode": st.get("mode", settings.update_mode),
            "state": st.get("state"),
            "current": (st.get("current") or {}).get("tag") if isinstance(st.get("current"), dict) else st.get("current"),
            "latest": (st.get("latest") or {}).get("tag") if isinstance(st.get("latest"), dict) else None,
            "checked_at": st.get("checked_at"),
        }
    except Exception:
        update_info = {"mode": settings.update_mode, "state": "unknown"}

    pub_enabled = publication_review_enabled(settings)
    pub_policy = publication_policy_state(store) if pub_enabled else None
    from .capture_health import status as capture_health_status

    return {
        "worker": worker,
        "codex_capture": capture_health_status(settings),
        "model": model_info,
        "capture_scope": settings.capture_scope,
        "publication_policy": pub_policy["mode"] if pub_policy else None,
        "publication_policy_enabled": pub_enabled,
        "notification_digest": {
            "enabled": settings.notification_digest_enabled,
            "timezone": settings.notification_digest_timezone or "local",
        },
        "update": update_info,
        "loop_progress": store.get("loop-progress"),
        "curator": store.get("native-curator-status"),
        "lifecycle": store.get("native-lifecycle-status"),
        "last_error": _scrub_value(settings, store.get("last_error")),
    }


def overview(settings: Settings, store: ReadStore, *, project: str | None = None, now: float | None = None) -> dict:
    from .notify import background_memory_count
    now = time.time() if now is None else now
    selected_project = _project_filter(settings, project)
    projects = _authorized_projects(settings, store)
    pending_memory_map = _pending_memory_ids_by_project(settings, store, projects)
    knowledge = store.get("knowledge-index-v1", {})
    publications = store.get("publications-v1", {})
    pub_decisions = store.get("publication-decisions", {})

    memory_counts = Counter()
    for item in (knowledge.get("memory") or {}).values():
        if isinstance(item, dict) and isinstance(item.get("project"), str):
            scoped = settings.project_for(item["project"])
            if scoped:
                memory_counts[scoped] += 1

    skill_counts = Counter()
    published_skill_counts = Counter()
    for name, item in (knowledge.get("skills") or {}).items():
        if not isinstance(item, dict):
            continue
        is_published = name in publications
        for origin in item.get("projects") or []:
            scoped = settings.project_for(origin)
            if scoped:
                skill_counts[scoped] += 1
                if is_published:
                    published_skill_counts[scoped] += 1

    cutoff_7d = now - 7 * 86400
    review_stats: dict[str, dict] = {}
    totals = Counter()
    totals_7d = Counter()
    rows = store.db.execute(
        "SELECT created, payload FROM notices WHERE json_extract(payload,'$.kind') IN "
        "('review.finished','publication.applied','publication.pending','review.retry_scheduled','update.notice') "
        "ORDER BY seq DESC"
    )
    for row in rows:
        event = json.loads(row["payload"])
        kind = event.get("kind")
        created = float(row["created"])
        proj = settings.project_for(event["project"]) if event.get("project") else None
        if selected_project and proj != selected_project:
            continue
        if kind == "review.finished":
            status = event.get("run_status") or "unknown"
            applied = event.get("applied_entities")
            if applied is None:
                applied = entities(event.get("applied") or [])
            applied_n = len(set(applied))
            totals["reviews"] += 1
            totals[f"review_{status}"] += 1
            totals["applied_changes"] += applied_n
            if created >= cutoff_7d:
                totals_7d["reviews"] += 1
                totals_7d[f"review_{status}"] += 1
                totals_7d["applied_changes"] += applied_n
            if proj:
                bucket = review_stats.setdefault(proj, {"reviews": 0, "reviews_7d": 0, "applied": 0, "last_review_at": 0.0})
                bucket["reviews"] += 1
                if created >= cutoff_7d:
                    bucket["reviews_7d"] += 1
                bucket["applied"] += applied_n
                bucket["last_review_at"] = max(bucket["last_review_at"], float(event.get("finished_at") or created))
        elif kind == "publication.applied":
            totals["publications_applied"] += 1
            if created >= cutoff_7d:
                totals_7d["publications_applied"] += 1
        elif kind == "publication.pending":
            totals["publications_pending_events"] += 1
        elif kind == "update.notice":
            totals["updates"] += 1

    retries_summary = ReviewRetryQueue(settings, store).summary()
    open_retries = []
    retry_by_project = Counter()
    open_retry_states = {"waiting", "blocked", "exhausted", "ready", "running"}
    for row in store.db.execute(
        "SELECT id, state, due, payload, updated FROM review_retries "
        "ORDER BY CASE WHEN state IN ('waiting','ready','running','blocked','exhausted') THEN 0 ELSE 1 END, "
        "updated DESC LIMIT 50"
    ):
        payload = json.loads(row["payload"])
        proj = settings.project_for(payload.get("project")) if payload.get("project") else None
        if selected_project and proj != selected_project:
            continue
        state = row["state"]
        if state in open_retry_states and proj:
            retry_by_project[proj] += 1
        open_retries.append({
            "id": row["id"],
            "attempt_id": payload.get("last_attempt") or row["id"],
            "child_intent": payload.get("child_intent"),
            "root_intent": payload.get("root_intent"),
            "project": proj,
            "project_name": Path(proj).name if proj else "全局",
            "state": state,
            "reason": _scrub_value(settings, payload.get("reason") or payload.get("last_error")),
            "retry_index": payload.get("retry_index", 0),
            "next_retry_index": payload.get("next_retry_index"),
            "due": row["due"],
            "updated": row["updated"],
        })
    open_retry_visible = sum(1 for item in open_retries if item["state"] in open_retry_states)

    project_rows = []
    total_pending_memory = 0
    total_pending_pub = 0
    total_rollbacks = 0
    for proj in projects:
        pub_view = list_publication_pending(settings, store, proj)
        identifiers = pending_memory_map.get(proj, [])
        background_mem = background_memory_count(settings, store, proj, identifiers)
        pending_mem = len(identifiers) - background_mem
        pending_pub = len(pub_view.get("candidates") or [])
        rollbacks_n = len(pub_view.get("rollbacks") or [])
        if selected_project is None or proj == selected_project:
            total_pending_memory += pending_mem
            total_pending_pub += pending_pub
            total_rollbacks += rollbacks_n
        stats = review_stats.get(proj, {})
        project_rows.append({
            "path": proj,
            "name": Path(proj).name or proj,
            "review_count": stats.get("reviews", 0),
            "review_count_7d": stats.get("reviews_7d", 0),
            "applied_count": stats.get("applied", 0),
            "last_review_at": stats.get("last_review_at") or None,
            "pending_memory_count": pending_mem,
            "background_memory_count": background_mem,
            "pending_publication_count": pending_pub,
            "rollback_count": rollbacks_n,
            "pending_total": pending_mem + pending_pub,
            "memory_count": memory_counts[proj],
            "skill_count": skill_counts[proj],
            "published_skill_count": published_skill_counts[proj],
            "open_retry_count": retry_by_project[proj],
        })
    project_rows.sort(key=lambda item: (item["pending_total"], item["last_review_at"] or 0.0, item["review_count"]), reverse=True)

    pending_events = store.db.execute("SELECT COUNT(*) FROM events WHERE delivered IS NULL").fetchone()[0]
    # "incomplete" turns have ended with unresolved tool results; only recent
    # "running" turns are actually in progress.
    incomplete_turns, running_turns = store.db.execute(
        "SELECT COALESCE(SUM(status='incomplete'),0), COALESCE(SUM(status='running' AND activity>?),0) "
        "FROM (SELECT json_extract(payload,'$.status') AS status, activity FROM turns)",
        (now - 86400,),
    ).fetchone()
    total_captured_turns = store.db.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    application_counts = {
        row[0] or "unknown": row[1]
        for row in store.db.execute("SELECT json_extract(payload,'$.validation'), COUNT(*) FROM application_evidence GROUP BY 1")
    }
    queue = store.get("review-queue", {})
    queued_reviews = len([i for i in (queue.get("intents") or []) if i.get("status") not in {"completed", "failed"}])

    return {
        "generated_at": now,
        "selected_project": selected_project,
        "capabilities": {"compact_approvals": True},
        "runtime": _live_runtime_info(settings, store),
        "pipeline": {
            "pending_events": pending_events,
            "incomplete_turns": incomplete_turns,
            "running_turns": running_turns,
            "total_turns": total_captured_turns,
            "queued_reviews": queued_reviews,
            "reviews_7d": totals_7d["reviews"],
            "applied_7d": totals_7d["applied_changes"],
            "published_skills": len(publications),
            "pending_approvals": total_pending_memory + total_pending_pub,
            "applications": application_counts,
        },
        "counts": {
            "reviews_total": totals["reviews"],
            "reviews_7d": totals_7d["reviews"],
            "reviews_completed_7d": totals_7d["review_completed"],
            "reviews_failed_7d": totals_7d["review_failed"] + totals_7d["review_interrupted"] + totals_7d["review_unknown"],
            "applied_changes_total": totals["applied_changes"],
            "applied_changes_7d": totals_7d["applied_changes"],
            "published_skills": len(publications),
            "pending_memory": total_pending_memory,
            "pending_publication": total_pending_pub,
            "pending_total": total_pending_memory + total_pending_pub,
            "rollbacks": total_rollbacks,
            "open_retries": sum(v for k, v in (retries_summary.get("counts") or {}).items()
                                if k in {"waiting", "blocked", "exhausted", "ready", "running"}),
            "withheld_skills": sum(1 for d in pub_decisions.values() if isinstance(d, dict) and d.get("allowed") is False),
        },
        "projects": project_rows,
        "digests": _available_digests(settings),
        "retries": open_retries[:max(20, open_retry_visible)],
        "retry_counts": retries_summary.get("counts") or {},
    }


def _skill_publication_state(name: str, publications: dict, decisions: dict) -> str:
    decision = decisions.get(name) or {}
    if decision.get("reason") == BACKGROUND:
        return "background_revision"
    if name in publications:
        return "published"
    reason = decision.get("reason")
    if reason == UNASSESSED:
        return "pending_review"
    if reason == AUTOMATIC_KEEP:
        return "automatic_kept"
    if decision.get("allowed") is False:
        return "withheld"
    return "project_only"


def timeline(
    settings: Settings,
    store: ReadStore,
    *,
    project: str | None = None,
    kind: str = "all",
    limit: int = 30,
    before: int | None = None,
) -> dict:
    if kind not in TIMELINE_KINDS:
        raise ValueError("Unsupported timeline kind filter")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Timeline limit must be an integer between 1 and 100")
    if before is not None and (type(before) is not int or before < 0):
        raise ValueError("Timeline cursor must be a nonnegative integer")
    selected_project = _project_filter(settings, project)
    bodies_allowed = _enterprise_bodies_allowed(settings)
    allowed_kinds = TIMELINE_KINDS[kind]
    placeholders = ",".join("?" for _ in allowed_kinds)
    where = [f"json_extract(payload,'$.kind') IN ({placeholders})"]
    args: list = [*allowed_kinds]
    if before is not None:
        where.append("seq < ?")
        args.append(before)
    if selected_project is not None:
        where.append("json_extract(payload,'$.project') = ?")
        args.append(selected_project)
    rows = store.db.execute(
        f"SELECT seq, id, created, payload FROM notices WHERE {' AND '.join(where)} ORDER BY seq DESC LIMIT ?",
        [*args, limit + 1],
    ).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]

    publications = store.get("publications-v1", {})
    pub_decisions = store.get("publication-decisions", {})
    app_counts = Counter()
    for (raw,) in store.db.execute("SELECT payload FROM application_evidence"):
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("name"):
            app_counts[item["name"]] += 1

    items = []
    for row in rows:
        event = json.loads(row["payload"])
        event_kind = event.get("kind")
        proj = settings.project_for(event["project"]) if event.get("project") else None
        if event.get("project") and proj is None:
            continue
        base = {
            "seq": row["seq"],
            "id": row["id"],
            "kind": event_kind,
            "created": row["created"],
            "project": proj,
            "project_name": Path(proj).name if proj else "全局",
            "message": _scrub_value(settings, event.get("message") or ""),
        }
        if event_kind == "review.finished":
            started = event.get("started_at")
            finished = event.get("finished_at")
            duration = round(finished - started, 1) if isinstance(started, (int, float)) and isinstance(finished, (int, float)) and finished >= started else None
            applied = event.get("applied_entities")
            if applied is None:
                applied = entities(event.get("applied") or [])
            applied = sorted(set(applied))
            staged_list = event.get("staged") or []
            staged_entities = entities(staged_list)
            refused_list = event.get("refused") or []
            refused_reasons = []
            for fact in refused_list[:5]:
                if isinstance(fact, dict):
                    err = (fact.get("result") or {}).get("error") or fact.get("reason")
                    if isinstance(err, str) and err:
                        refused_reasons.append(_scrub_value(settings, err[:240]))
            usage = event.get("usage") or {}
            clean_usage = {k: usage[k] for k in ("model", "provider", "api_calls", "input_tokens", "output_tokens", "cache_read_tokens", "reasoning_tokens") if k in usage}
            intent_id = event.get("intent_id")
            review_input = store.get("review-input:" + intent_id, {}) if intent_id else {}
            input_turns = len(review_input.get("turns") or []) if isinstance(review_input, dict) else 0
            coverage_gaps = review_input.get("coverage_gaps") or [] if isinstance(review_input, dict) else []
            touched_skills = [item.removeprefix("skill:") for item in applied if item.startswith("skill:")]
            pub_states = [
                {"name": name, "state": _skill_publication_state(name, publications, pub_decisions), "applications": app_counts[name]}
                for name in touched_skills
            ]
            summary = summary_text(event.get("review_summary")) if bodies_allowed else None
            receipt = _scrub_value(settings, event.get("receipt") or "") if bodies_allowed else "当前企业数据边界未激活，已隐藏复盘正文。"
            base.update({
                "intent_id": intent_id,
                "run_status": event.get("run_status") or "unknown",
                "reason": event.get("reason"),
                "executor": event.get("executor") or "Codex App",
                "source_chat": event.get("source_chat"),
                "started_at": started,
                "finished_at": finished,
                "duration_seconds": duration,
                "summary": _scrub_value(settings, summary) if summary else None,
                "applied_entities": applied,
                "staged_entities": staged_entities,
                "refused_count": len(refused_list),
                "refused_reasons": refused_reasons,
                "uncertain": bool(event.get("uncertain")),
                "no_change": bool(event.get("no_change")),
                "error": _scrub_value(settings, event.get("error")),
                "usage": clean_usage,
                "retry": event.get("retry"),
                "receipt": receipt,
                "stages": {
                    "trigger": {"reason": event.get("reason"), "executor": event.get("executor") or "Codex App",
                                "turns": input_turns, "gaps": coverage_gaps},
                    "review": {"status": event.get("run_status") or "unknown", "model": clean_usage.get("model"),
                               "duration_seconds": duration, "api_calls": clean_usage.get("api_calls")},
                    "write": {"applied": len(applied), "staged": len(staged_entities), "refused": len(refused_list)},
                    "publication": pub_states,
                    "recall": {"applications": sum(item["applications"] for item in pub_states)},
                },
            })
        elif event_kind in {"publication.applied", "publication.pending"}:
            name = event.get("name")
            decision = pub_decisions.get(name) or {} if name else {}
            pub_entry = publications.get(name) or {} if name else {}
            base.update({
                "skill": name,
                "version": event.get("version") or (pub_entry.get("artifact") or {}).get("version"),
                "state": "published" if event_kind == "publication.applied" else _skill_publication_state(name or "", publications, pub_decisions),
                "reason": GUARDIAN_REASONS.get(decision.get("review_reason") or decision.get("reason") or "", decision.get("reason")),
                "receipt": _scrub_value(settings, event.get("receipt") or "") if bodies_allowed else "",
            })
        elif event_kind == "review.retry_scheduled":
            base.update({
                "retry": event.get("retry"),
                "error": _scrub_value(settings, event.get("error")),
                "receipt": _scrub_value(settings, event.get("receipt") or "") if bodies_allowed else "",
            })
        elif event_kind == "update.notice":
            base.update({
                "update_state": update_notice_state(event),
                "receipt": _scrub_value(settings, event.get("receipt") or ""),
            })
        elif event_kind == "skill.loaded":
            base.update({"skill": event.get("name"), "version": event.get("version")})
        items.append(base)

    return {
        "items": items,
        "has_more": has_more,
        "next_before": items[-1]["seq"] if has_more and items else None,
        "project": selected_project,
        "kind": kind,
    }


def turns(settings: Settings, store: ReadStore, *, project: str | None = None, limit: int = 25) -> dict:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Turns limit must be an integer between 1 and 100")
    selected_project = _project_filter(settings, project)
    # The chat/turn expression index lists every turn's event range without
    # parsing bodies. A project/host group starts no later than its turn's last
    # event, so walking turns by last event finds the exact newest groups.
    starts = store.db.execute(
        "SELECT json_extract(payload,'$.session_id') AS chat, json_extract(payload,'$.turn_id') AS turn, "
        "MAX(rowid) AS last FROM events WHERE json_extract(payload,'$.session_id') IS NOT NULL "
        "AND json_extract(payload,'$.turn_id') IS NOT NULL GROUP BY chat, turn ORDER BY last DESC"
    ).fetchall()
    project_clause = " AND json_extract(payload,'$.bridge_project') = ?" if selected_project is not None else ""
    found: list[tuple[int, str, str]] = []
    for row in starts:
        if len(found) >= limit and found[limit - 1][0] > row["last"]:
            break
        args = [row["chat"], row["turn"], *([selected_project] if selected_project is not None else [])]
        found.extend((group["cursor"], row["chat"], row["turn"]) for group in store.db.execute(
            "SELECT MIN(rowid) AS cursor FROM events WHERE json_extract(payload,'$.session_id') = ? "
            "AND json_extract(payload,'$.turn_id') = ?" + project_clause
            + " GROUP BY json_extract(payload,'$.bridge_project'), json_extract(payload,'$.bridge_host')",
            args,
        ))
        found.sort(reverse=True)
    found = found[:limit]
    after_cursor = max(0, found[-1][0] - 1) if found else 0
    summary = summarize_progress(store, project=selected_project, limit=limit, after_cursor=after_cursor,
                                 turn_keys=[(chat, turn) for _, chat, turn in found])
    recent = list(reversed(summary["turns"]))
    return {"turns": recent, "total_returned": len(recent), "project": selected_project}


def knowledge(settings: Settings, store: ReadStore, *, project: str | None = None) -> dict:
    selected_project = _project_filter(settings, project)
    index = store.get("knowledge-index-v1", {})
    artifacts = store.get("artifact-read-cache", {})
    publications = store.get("publications-v1", {})
    pub_decisions = store.get("publication-decisions", {})
    pub_reviews = store.get("publication-reviews-v1", {})
    rollbacks_record = store.get(ROLLBACKS, {})
    bodies_allowed = _enterprise_bodies_allowed(settings)

    applications = []
    app_by_skill = Counter()
    verified_by_skill = Counter()
    for row in store.db.execute("SELECT payload, created FROM application_evidence ORDER BY created DESC LIMIT 100"):
        item = json.loads(row["payload"])
        proj = settings.project_for(item["project"]) if item.get("project") else None
        if selected_project and proj != selected_project:
            continue
        name = item.get("name")
        if name:
            app_by_skill[name] += 1
            if item.get("validation") == "verified":
                verified_by_skill[name] += 1
        applications.append({
            "id": item.get("id"),
            "name": name,
            "version": item.get("version"),
            "project": proj,
            "project_name": Path(proj).name if proj else "全局",
            "application": item.get("application"),
            "validation": item.get("validation"),
            "effectiveness": item.get("effectiveness"),
            "created": row["created"],
        })

    skill_names = sorted(set(artifacts) | set((index.get("skills") or {})) | set(publications) | set(pub_decisions))
    skills = []
    for name in skill_names:
        origins = [
            scoped for origin in ((index.get("skills") or {}).get(name, {}).get("projects") or [])
            if (scoped := settings.project_for(origin)) is not None
        ]
        if selected_project and selected_project not in origins:
            continue
        artifact = (artifacts.get(name) or {}).get("artifact") or {}
        published = (publications.get(name) or {}).get("artifact") or {}
        decision = pub_decisions.get(name) or {}
        review = pub_reviews.get(name) or {}
        state = _skill_publication_state(name, publications, pub_decisions)
        reason_code = decision.get("review_reason") or decision.get("reason")
        reason = GUARDIAN_REASONS.get(reason_code, reason_code) if isinstance(reason_code, str) else None
        if decision.get("review_candidate") and decision.get("review_question"):
            reason = decision["review_question"]
        if review.get("decision") == KEEP and review.get("version") == artifact.get("version") and state != "published":
            state = "kept_in_project"
        auto_review = (publications.get(name) or {}).get("check", {}).get("automatic_review")
        files = sorted((artifact.get("files") or published.get("files") or {}).keys())
        skills.append({
            "name": name,
            "state": state,
            "origins": origins,
            "origin_names": [Path(p).name or p for p in origins],
            "current_version": artifact.get("version"),
            "published_version": published.get("version"),
            "files": files,
            "reason": reason,
            "automatic_shared": isinstance(auto_review, dict) and bool(auto_review.get("id")),
            "rolled_back_versions": sorted((rollbacks_record.get(name) or {}).keys()),
            "applications": app_by_skill[name],
            "verified": verified_by_skill[name],
        })
    order = {"pending_review": 0, "published": 1, "background_revision": 2, "withheld": 3,
             "automatic_kept": 4, "kept_in_project": 5, "project_only": 6}
    skills.sort(key=lambda item: (order.get(item["state"], 9), -item["applications"], item["name"]))

    memory_by_project = Counter()
    for item in (index.get("memory") or {}).values():
        if isinstance(item, dict) and isinstance(item.get("project"), str):
            scoped = settings.project_for(item["project"])
            if scoped and (selected_project is None or scoped == selected_project):
                memory_by_project[scoped] += 1

    memory_entries = None
    memory_note = None
    if selected_project is not None:
        if not bodies_allowed:
            memory_note = "当前企业数据边界未激活，已隐藏项目记忆正文。"
        else:
            try:
                from .ipc import request
                preview = request(settings, "memory_preview", {"cwd": selected_project}, timeout=2.5)
                if isinstance(preview, dict) and isinstance(preview.get("entries"), list):
                    memory_entries = [
                        {
                            "id": entry.get("id"),
                            "text": _scrub_value(settings, entry.get("text") or entry.get("content") or ""),
                            "origin": entry.get("origin"),
                        }
                        for entry in preview["entries"][:80]
                    ]
                elif isinstance(preview, dict) and preview.get("state") == "snapshot_unavailable":
                    memory_note = "学习后台尚未生成当前项目记忆快照，稍后刷新可查看。"
            except Exception:
                memory_note = "学习后台未在线，当前仅显示记忆统计。"

    return {
        "project": selected_project,
        "skills": skills,
        "memory_counts": [{"project": p, "name": Path(p).name or p, "count": c} for p, c in memory_by_project.most_common()],
        "memory_entries": memory_entries,
        "memory_note": memory_note,
        "recent_applications": applications[:30],
    }


def digest(settings: Settings, *, day: str | None = None) -> dict:
    available = _available_digests(settings)
    folder = (settings.home / "reports" / "self-evolution").resolve()
    target = day or (available[0]["date"] if available else None)
    if target is None:
        return {"date": None, "available": available, "content": None}
    if not DATE_PATTERN.fullmatch(target):
        raise ValueError("Digest date must use YYYY-MM-DD format")
    path = (folder / f"{target}.md").resolve()
    if not path.is_relative_to(folder) or not path.is_file() or path.is_symlink():
        return {"date": target, "available": available, "content": None}
    content = path.read_text(encoding="utf-8")
    return {"date": target, "available": available, "content": _scrub_value(settings, content)}


def add_parsers(commands):
    parser = commands.add_parser("console", help="UI-only read-only aggregation for the local self-evolution workbench")
    actions = parser.add_subparsers(dest="console_action", required=True)
    for name in ("overview", "timeline", "turns", "knowledge", "digest"):
        sub = actions.add_parser(name)
        sub.add_argument("--settings")
        if name != "digest":
            sub.add_argument("--project")
        if name == "timeline":
            sub.add_argument("--kind", choices=sorted(TIMELINE_KINDS), default="all")
            sub.add_argument("--limit", type=int, default=30)
            sub.add_argument("--before", type=int)
        if name == "turns":
            sub.add_argument("--limit", type=int, default=25)
        if name == "digest":
            sub.add_argument("--date")


def execute(args) -> dict:
    settings = Settings.load(args.settings)
    if args.console_action == "digest":
        return digest(settings, day=args.date)
    store = ReadStore(settings.state)
    try:
        if args.console_action == "overview":
            return overview(settings, store, project=args.project)
        if args.console_action == "timeline":
            return timeline(settings, store, project=args.project, kind=args.kind, limit=args.limit, before=args.before)
        if args.console_action == "turns":
            return turns(settings, store, project=args.project, limit=args.limit)
        if args.console_action == "knowledge":
            return knowledge(settings, store, project=args.project)
        raise ValueError("Unsupported console action")
    finally:
        store.close()
