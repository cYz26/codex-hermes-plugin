from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path

from .config import Settings
from .delegation import exclude_internal
from .knowledge import context_view, matching_user_preference
from .normalize import CODEX_COMPLETION
from .store import Store, digest, dumps

ADDITIONAL_CONTEXT_LIMIT = 256


def _trim_utf8_cleanly(text: str, max_bytes: int) -> str:
    """Trim UTF-8 text within max_bytes without splitting multi-byte chars or mid-word ASCII tokens."""
    text = text.strip()
    if max_bytes <= 0 or not text:
        return ""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    ellipsis = "…"
    ellipsis_bytes = len(ellipsis.encode("utf-8"))
    if max_bytes <= ellipsis_bytes:
        return ""
    clipped = raw[:max_bytes - ellipsis_bytes].decode("utf-8", errors="ignore")
    # Prefer a line, sentence, or whitespace boundary when it preserves most of the snippet.
    for sep in ("\n", "。", ". ", "; ", "；", " ", "、", ","):
        idx = clipped.rfind(sep)
        if idx >= len(clipped) // 2 and idx > 0:
            clipped = clipped[:idx + (1 if sep in {"。", "；"} else 0)]
            break
    clipped = clipped.rstrip(" \t\r\n,.;:、")
    return (clipped + ellipsis) if clipped else ""


def model_context(memory: str, project: str | None, recommended: list[str], *,
                  limit: int = ADDITIONAL_CONTEXT_LIMIT, whole_preference: bool = False) -> tuple[str, list[str]]:
    """Fit whole skill names before allocating the remaining UTF-8 bytes to memory."""
    head = "Hermes 全局自动学习\n" if project else "Hermes 学习经验\n"
    tail = ("用户偏好见 hermes_learning.context(cwd=聊天工作区)" if whole_preference
            else "按需查 hermes_learning.context(cwd=聊天工作区)")
    skills, offered = "", []
    for name in recommended:
        if not name or not name.isprintable() or name in offered:
            continue
        candidate = "按需查阅 " + "、".join([*offered, name]) + "\n"
        if len((head + candidate + tail).encode("utf-8")) <= limit:
            skills = candidate
            offered.append(name)
        if len(offered) == 3:
            break
    if project and project.isprintable() and not whole_preference:
        scoped_head = head + f"项目 {project}\n"
        if len((scoped_head + skills + tail).encode("utf-8")) <= limit:
            head = scoped_head
    room = limit - len((head + skills + tail).encode("utf-8"))
    if whole_preference and len(memory.encode()) + 1 > room:
        # An exception or an authorization condition might be at the end.
        # Keep the context lookup visible even when the complete rule cannot fit.
        preview = ""
    else:
        preview = _trim_utf8_cleanly(memory, room - 1)
    if preview:
        preview += "\n"
    return head + skills + preview + tail, offered


def chat_workspace(store: Store, payload: dict) -> str | None:
    """Use lifecycle hooks for the chat workspace. Tool cwd is command-local."""
    session = payload.get("session_id")
    if not isinstance(session, str) or not session:
        return None
    key = f"chat-workspace:{session}"
    cwd = payload.get("cwd")
    event = payload.get("hook_event_name")
    workspace = store.get(key)
    if event in {"SessionStart", "UserPromptSubmit"}:
        if isinstance(cwd, str) and Path(cwd).is_absolute():
            store.set(key, cwd)
            return cwd
        return None
    if workspace is None:
        # Recover resumed chats from durable pre-upgrade lifecycle receipts.
        row = store.db.execute(
            "SELECT json_extract(payload,'$.cwd') FROM events "
            "WHERE json_extract(payload,'$.session_id')=? "
            "AND json_extract(payload,'$.hook_event_name') IN ('SessionStart','UserPromptSubmit','Stop','Interrupt') "
            "ORDER BY created DESC LIMIT 1", (session,),
        ).fetchone()
        workspace = row[0] if row else None
        if workspace is None and event in {"Stop", "Interrupt"}:
            workspace = cwd
        if isinstance(workspace, str) and Path(workspace).is_absolute():
            store.set(key, workspace)
    return workspace


def hook(payload: dict, settings: Settings, *, host: str = "codex") -> dict:
    if not isinstance(payload, dict) or payload.get("agent_id") or payload.get("hook_event_name") == CODEX_COMPLETION:
        return {}
    # Host facts are produced by the selected adapter, never by a hook body.
    payload = {key: value for key, value in payload.items() if not key.startswith("bridge_")}
    technical = {}
    if host == "claude":
        from .claude_hooks import adapt
        payload, technical = adapt(payload)
        if not payload:
            return {}
    command_cwd = payload.get("cwd")
    command_project = settings.project_for(command_cwd)
    if settings.capture_scope == "project" and command_project is None:
        return {}
    store = Store(settings.state)
    try:
        if host == "codex" and exclude_internal(store, payload):
            return {}
        project = command_project
        if settings.capture_scope == "global":
            workspace = chat_workspace(store, payload)
            project = settings.project_for(workspace)
        if project is None or command_project is None:
            return {}
        from .policy import admit
        host_context = {}
        if host == "codex" and payload.get("transcript_path") and payload.get("hook_event_name") in {"SessionStart","UserPromptSubmit"}:
            from .host_evidence import read_host_relation
            try:
                host_context["relation"] = read_host_relation(Path(payload["transcript_path"]), payload["session_id"], project)
            except (OSError, ValueError, TypeError, KeyError):
                host_context["relation"] = {"status":"unavailable","reason":"host_relation_not_verified"}
            payload["bridge_host_context"] = host_context
        event = payload.get("hook_event_name")
        transient_query = str(payload.get("prompt") or "")[:4000] if event == "UserPromptSubmit" else ""
        if host_context:
            technical["bridge_host_context"] = host_context
        if event in {"PreToolUse", "PostToolUse"}:
            from .workflow import action
            technical["bridge_action"] = action(payload)
            if settings.proactive and technical["bridge_action"] == "test":
                arguments = payload["tool_input"]
                technical["bridge_test_key"] = digest([command_cwd, arguments.get("command") or arguments.get("cmd")])
        if settings.proactive and event == "UserPromptSubmit":
            from .scheduling import record_dialogue_signals
            record_dialogue_signals(payload, store)
        if technical.get("bridge_stop_continuation"):
            latest = store.db.execute(
                "SELECT id FROM events WHERE json_extract(payload,'$.session_id')=? "
                "AND json_extract(payload,'$.turn_id')=? AND json_extract(payload,'$.tool_use_id') IS NOT NULL "
                "ORDER BY rowid DESC LIMIT 1", (payload.get("session_id"), payload.get("turn_id")),
            ).fetchone()
            if latest:
                technical["bridge_stop_tool_watermark"] = latest[0]
        from .delivery import capture_delivery
        capture_delivery(store, {**payload, **technical}, project, settings=settings)
        admission = admit(payload, settings.data_policy, project)
        if admission.get("allowed") and admission.get("schema_version") == 2:
            payload = admission.pop("payload")
            payload["bridge_evidence_mode"] = "semantic-v2"
        if (not admission['allowed'] and admission.get("reason")!="explicitly_restricted_material"
                and settings.data_policy.get('workflow_projection') is True):
            from .workflow import project_event
            payload = project_event({**payload, **technical})
            admission = {'allowed': True, 'basis': 'closed_vocabulary_workflow', 'body_retained': False}
        if not admission["allowed"]:
            if payload.get("session_id") and payload.get("turn_id"):
                store.set("withheld-turn:" + digest([payload["session_id"], payload["turn_id"]]), admission["reason"])
                store.set("capture-refusal:"+digest([payload["session_id"],payload["turn_id"]]),{
                    "project":project,"chat":payload["session_id"],"turn":payload["turn_id"],"at":time.time(),
                    "state":"withheld","reason":admission["reason"],"body_retained":False})
            gaps = store.get("coverage_gaps", [])
            store.set("coverage_gaps", (gaps + [{"event": payload.get("hook_event_name"),
                      "reason": admission["reason"], "body_retained": False}])[-100:])
            return {}
        payload = {**payload, **technical, "bridge_admission": admission,
                   'bridge_evidence_mode': payload.get('bridge_evidence_mode', 'full')}
        if payload.get("prompt") and admission.get("body_retained") is not False:
            from .evidence import selections
            selected = selections(payload["prompt"])
            if selected:
                payload["bridge_host_context"] = {**host_context, "selections":selected,
                                                   "selection_basis":"admitted_user_prompt"}
        payload = {**payload, "bridge_project": project, "bridge_host": store.get("host_id")}
        store.capture(payload)
        # Wake-up is best-effort; the durable outbox is polled after a restart.
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(0.05)
                client.connect(str(settings.socket))
                client.sendall(b'{"method":"wake"}\n')
        except (OSError, TimeoutError):
            pass
        event = payload.get("hook_event_name")
        recall_events = {"SessionStart", "UserPromptSubmit"}
        if host == "codex":
            recall_events.add("PostToolUse")
        if event not in recall_events:
            return {}
        cache_file = settings.state / "context.json"
        cache = json.loads(cache_file.read_text()) if cache_file.exists() else {}
        from .enterprise import scope_view, requires_scoping
        cache=scope_view(cache,settings.data_policy)
        projection_key = "claude_projected_skills" if host == "claude" else "native_projected_skills"
        current_projected = sorted(set(cache.get(projection_key) or []))
        session = payload.get("session_id", "unknown")
        projected_key = (f"claude-session-projected-skills:{session}" if host == "claude"
                         else f"session-projected-skills:{session}")
        baseline_projected = store.get(projected_key)
        if event == "SessionStart" or baseline_projected is None:
            baseline_projected = current_projected
            store.set(projected_key, baseline_projected)
        baseline_set = set(baseline_projected or [])
        transient_matches = None
        if event == "UserPromptSubmit":
            query = str(payload.get("prompt") or "")[:4000] if admission.get("body_retained") is not False else ""
            if not query and transient_query and cache.get("checked_publication"):
                # Local retrieval can select public catalog names without persisting
                # the unassessed query or sending it to the learning model.
                matches = context_view(cache, project, transient_query)
                shared = {item["name"] for item in matches["skills"] if item.get("scope") == "global"}
                query = " ".join(name for name in matches["recommended_skills"] if name in shared)
                transient_matches = shared.intersection(matches["trigger_matched_skills"])
            store.set("recall-query:" + session, query)
        else:
            query = store.get("recall-query:" + session, "")
        scoped = settings.capture_scope == "global" or requires_scoping(cache, settings.data_policy)
        if settings.uses_scoped_storage:
            from .ipc import request
            try:
                cache = request(settings, "context", {"cwd": project, "query": query}, timeout=0.3)
            except (OSError, ValueError, RuntimeError):
                return {}
            if cache.get("available") is False:
                return {}
        elif scoped:
            cache = context_view(cache, project, query)
        ranking = context_view(cache, project, query) if not scoped and cache.get("skills") else cache
        recommended = ranking.get("recommended_skills", [])
        turn = payload.get("turn_id")
        offer_key = "recall-offer:" + digest([session, turn]) if turn else None
        prompt_offer = store.get(offer_key, {}) if event == "PostToolUse" and offer_key else {}
        if prompt_offer.get("query_digest") not in (None, digest(query)):
            return {}  # A newer prompt in this chat superseded this tool's recall query.
        trigger_matches = set()
        if event == "UserPromptSubmit":
            # For an unretained prompt the scoped query contains catalog names.
            # Only the original, transient prompt establishes applicability.
            trigger_matches = (set(ranking.get("trigger_matched_skills", [])) if transient_matches is None
                               else transient_matches.intersection(recommended))
        elif event == "PostToolUse" and offer_key:
            # A tool result cannot establish a new task trigger. Keep this
            # turn's prompt matches when comparing the rendered context.
            trigger_matches = set(prompt_offer.get("trigger_matched_skills", []))
        hints = settings.codex_skill_hints if host == "codex" else None
        hook_recommended = []
        if hints is not False:
            hook_recommended = [name for name in recommended if name not in baseline_set or
                                (hints is True and name in trigger_matches)]
        context_limit = (settings.session_context_limit if event == "SessionStart"
                         else min(settings.session_context_limit, 512))
        memory = cache.get("summary", "") if hints is not False else ""
        if "memories" in cache:
            memory = "\n".join(v for v in cache["memories"].values() if v)[:max(340, context_limit)]
        preference = ""
        if event == "UserPromptSubmit" and admission.get("body_retained") is not False:
            preference = matching_user_preference(cache, query)
        elif prompt_offer.get("user_preference_digest"):
            # Use the same preview if the prompt actually selected a preference.
            # Never use a catalog-name substitute for an unretained user prompt.
            candidate = matching_user_preference(cache, query)
            if digest(candidate) == prompt_offer["user_preference_digest"]:
                preference = candidate
        text, offered = model_context(
            preference or memory, project if settings.capture_scope == "global" else None,
            hook_recommended, limit=context_limit, whole_preference=bool(preference),
        )
        version = cache.get("version")
        advertise = host == "codex" and settings.capture_scope == "global" and hints is not False and not baseline_set
        has_context = bool(memory or offered or advertise)
        artifacts = {s["name"]: s["artifact_version"] for s in cache.get("skills", [])
                     if s["name"] in offered and s.get("artifact_version")}
        delivery_version = digest([text, artifacts, preference]) if version and has_context else None
        key = f"context-delivered:{session}:{project}" if settings.capture_scope == "global" else f"context-delivered:{session}"
        mem_key = f"memory-delivered:{session}:{project}" if settings.capture_scope == "global" else f"memory-delivered:{session}"
        memory_digest = digest([memory]) if memory else ""
        new_context = host == "claude" and event == "SessionStart"
        if event != "UserPromptSubmit" and (not delivery_version or (not new_context and store.get(key) == delivery_version)):
            return {}
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            last_version = store.get(key)
            same_memory_only = (event != "SessionStart" and (baseline_set or hints is False)
                                and not offered and not preference and last_version is not None
                                and store.get(mem_key) == memory_digest)
            returning_context = bool(delivery_version and not same_memory_only and
                                     (new_context or last_version != delivery_version))
            records = {key: delivery_version} if returning_context else {}
            if returning_context and not preference:
                records[mem_key] = memory_digest
            if offer_key and (event == "UserPromptSubmit" or returning_context):
                previous = store.get(offer_key, {})
                offered_skills = previous.get("offered_skills")
                offered_versions = previous.get("offered_versions") or {}
                if returning_context:
                    offered_skills = list(dict.fromkeys([*(offered_skills or []), *offered]))
                    for name, artifact in artifacts.items():
                        versions = offered_versions.setdefault(name, [])
                        if artifact not in versions:
                            versions.append(artifact)
                elif not previous.get("context_returned"):
                    offered_skills = []
                preference_delivery = previous.get("preference_delivery")
                if returning_context and preference:
                    preference_delivery = "full" if preference in text else "lookup"
                records[offer_key] = {
                    "project": project, "at": time.time(), "names": recommended,
                    "query_digest": digest(query),
                    "trigger_matched_skills": [name for name in recommended if name in trigger_matches],
                    "user_preference_digest": digest(preference) if preference else None,
                    "preference_delivery": preference_delivery,
                    "context_returned": returning_context or previous.get("context_returned", False),
                    "offered_skills": offered_skills, "offered_versions": offered_versions, "version": version,
                }
            store.db.executemany(
                "INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ((name, dumps(value)) for name, value in records.items()),
            )
        if returning_context:
            return {
                "hookSpecificOutput": {
                    "hookEventName": event,
                    "additionalContext": text,
                }
            }
        return {}
    finally:
        store.close()


def main(*, host: str = "codex") -> int:
    if os.environ.get("HERMES_LEARNING_MAINTENANCE") == "1":
        return 0
    try:
        try:
            settings = Settings.load()
        except FileNotFoundError:
            return 0  # An installed plugin is inert until the learning service is configured.
        raw = sys.stdin.buffer.read(16 * 1024 * 1024 + 1)
        if len(raw) > 16 * 1024 * 1024:
            raise ValueError("Hook payload exceeds 16 MiB; capture coverage is incomplete")
        print(json.dumps(hook(json.loads(raw), settings, host=host), ensure_ascii=False))
        return 0
    except Exception as exc:
        # Non-blocking hook error. Exception text can include private payload data.
        print(f"Hermes learning capture failed: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
