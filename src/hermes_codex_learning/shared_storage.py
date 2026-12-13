"""Scope native stores and tools to the bridge identity that owns the operation."""
from __future__ import annotations

import json
import time
import uuid
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

from . import native_reads
from .knowledge import ENTRY_DELIMITER, context_view, memory_entries
from .store import Store, digest, dumps, redact


TARGETS = {"memory": "MEMORY.md", "user": "USER.md"}
STALE_CLEANUP = "stale_memory_cleanup"


def scope_id(project):
    return digest(["project", project]) if project else "personal"


def directories(settings, project):
    root = settings.home / "shared-knowledge"
    project_dir = root / scope_id(project)
    personal = root / "personal"
    if root.is_symlink() or project_dir.is_symlink() or personal.is_symlink():
        raise PermissionError("Shared knowledge directories must not be symlinks")
    return project_dir, personal


def memory_path(settings, project, target):
    if target == "memory" and project is None:
        raise PermissionError("Project memory requires the current workspace")
    scoped, personal = directories(settings, project)
    path = (personal if target == "user" else scoped) / "memories" / TARGETS[target]
    if path.is_symlink() or path.parent.is_symlink():
        raise PermissionError("Shared memory must not be symlinked")
    return path


def _raw_entries(path):
    from tools.memory_tool import MemoryStore

    raw, readable = MemoryStore._read_raw_checked(path)
    if not readable:
        raise OSError("Shared memory could not be read")
    return list(dict.fromkeys(MemoryStore._parse_entries(raw)))


def _target_scope(project, target):
    return scope_id(project if target == "memory" else None)


def _removals(store, project, target):
    return {row[0] for row in store.db.execute("SELECT digest FROM shared_memory_removals WHERE scope=? AND target=?",
                                             (_target_scope(project, target), target))}


def _memory_boundary_key(project, target, item_digest):
    return f"{_target_scope(project, target)}:{target}:{item_digest}"


def _visible_entries(settings, store, project, target, entries):
    from .enterprise import MODE, boundary, is_trusted_local
    trusted_local = is_trusted_local(settings.data_policy)
    active = boundary(settings.data_policy)
    if settings.data_policy.get("mode") == MODE and not active:
        return []
    removed = _removals(store, project, target)
    enterprise_map = store.get("shared-enterprise-memory-boundaries", {})
    visible = []
    for entry in dict.fromkeys(entries):
        item_digest = digest(entry)
        if item_digest in removed:
            continue
        required = enterprise_map.get(_memory_boundary_key(project, target, item_digest))
        if not trusted_local and required and (not active or active["id"] != required):
            continue
        visible.append(entry)
    return visible


def _entries(settings, store, project, target):
    if project is None and target == "memory":
        return []
    return _visible_entries(settings, store, project, target, _raw_entries(memory_path(settings, project, target)))


def memory_view(settings, store, project):
    targets = ("memory", "user") if project else ("user",)
    entries = {target: _entries(settings, store, project, target) for target in targets}
    return {"memories": {TARGETS[t]: ENTRY_DELIMITER.join(es) for t, es in entries.items() if es},
            "memory_versions": {t: digest(es) for t, es in entries.items()},
            "memory_scopes": {"USER.md": "user", **({"MEMORY.md": "project"} if project else {})}}


def _guard_memory(settings, project, target, before, after):
    from .enterprise import MODE, boundary
    from .memory_partial import intent_key as item_intent_key
    if settings.data_policy.get("mode") == MODE and not boundary(settings.data_policy):
        return "Enterprise learning boundary is unavailable or changed"
    with closing(Store(settings.state)) as store:
        if store.get(_intent_key(project, target)) or store.get(item_intent_key(settings, project, target)):
            return "An earlier memory write requires recovery"
        removed = _removals(store, project, target)
        if any(digest(item) in removed for item in set(after) - set(before)):
            return "A removed memory cannot be reintroduced by an older request or review"
    return None


def _intent_key(project, target):
    return f"shared-memory-intent:{_target_scope(project, target)}:{target}"


def _finish_memory_intent(settings, store, key, record):
    target, project = record["target"], record["project"]
    current = digest(_raw_entries(memory_path(settings, project, target)))
    if current not in {record["before"], record["after"]}:
        return False
    with store.db:
        if current == record["after"]:
            if record.get("removed"):
                store.db.executemany("INSERT OR IGNORE INTO shared_memory_removals VALUES (?,?,?)",
                                     ((_target_scope(project, target), target, item) for item in record["removed"]))
            if record.get("added") and record.get("enterprise_boundary"):
                boundaries = store.get("shared-enterprise-memory-boundaries", {})
                for item in record["added"]:
                    boundaries[_memory_boundary_key(project, target, item)] = record["enterprise_boundary"]
                store.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                                 ("shared-enterprise-memory-boundaries", dumps(boundaries)))
        store.db.execute("DELETE FROM meta WHERE key=?", (key,))
    return True


def recover_memory_intents(settings, store):
    rows = store.db.execute("SELECT key,value FROM meta WHERE key LIKE 'shared-memory-intent:%'").fetchall()
    for key, data in rows:
        _finish_memory_intent(settings, store, key, json.loads(data))


@contextmanager
def _commit_memory(settings, project, target, before, after):
    from .enterprise import boundary
    approved = boundary(settings.data_policy)
    removed = sorted(digest(entry) for entry in set(before) - set(after))
    added = sorted(digest(entry) for entry in set(after) - set(before)) if approved else []
    if not removed and not added:
        yield
        return
    key = _intent_key(project, target)
    with closing(Store(settings.state)) as store:
        record = {"target": target, "project": project if target == "memory" else None,
                  "before": digest(_raw_entries(memory_path(settings, project, target))),
                  "after": digest(after), "removed": removed,
                  **({"added": added, "enterprise_boundary": approved["id"]} if added else {})}
        store.set(key, record)
        try:
            yield
        finally:
            _finish_memory_intent(settings, store, key, record)


def _version(bridge, name):
    try:
        return native_reads.skill(bridge.api, name=name)["version"]
    except (ValueError, OSError, KeyError):
        return None


def _skill_filters(bridge, project, *, store=None):
    settings = bridge.settings
    store = store if store is not None else bridge.store
    index = store.get("knowledge-index-v1", {}).get("skills", {})
    published = store.get("publications-v1", {})
    retired = {r[0] for r in store.db.execute("SELECT name FROM shared_skill_removals")}
    known = {item["name"]: item for item in bridge.api.read(kind="context").get("skills", [])}
    withheld = set(map(tuple, store.db.execute("SELECT name,version FROM withheld_versions")))
    attestations = store.get("semantic-skill-attestations", {})
    from .native_projection import list_readonly_view_skills
    external_readonly = list_readonly_view_skills(settings) if settings.hermes_native_home is not None else set()
    created = set()
    from .enterprise import MODE, boundary, is_trusted_local
    trusted_local = is_trusted_local(settings.data_policy)
    active_boundary = boundary(settings.data_policy)
    enterprise_mode = settings.data_policy.get("mode") == MODE

    def own(name):
        return project is not None and index.get(name, {}).get("projects") == [project]

    def published_here(name):
        pub = published.get(name)
        version = (pub or {}).get("artifact", {}).get("version")
        if not version or (name, version) in withheld:
            return False
        check = pub.get("check") or {}
        if not check.get("allowed") or (enterprise_mode and not active_boundary):
            return False
        required = check.get("boundary_id") or attestations.get(name, {}).get("boundary_id")
        if not trusted_local and (check.get("audience") == "enterprise" or required):
            return bool(active_boundary and required == active_boundary["id"])
        return True

    def current_publication(name):
        if not published_here(name):
            return False
        # Older skills_list implementations emit the working description. A
        # superseded draft must never stand in for the immutable shared copy.
        approved = published[name].get("catalog_entry", {})
        item = known.get(name, {})
        return bool(approved.get("version")) and all(item.get(k) == approved.get(k)
                                                     for k in ("name", "version", "description"))

    def shared_editable(name):
        return settings.allow_cross_project_shared_skill_edits and current_publication(name)

    def can_edit(action, raw, absorbed):
        if not project or not isinstance(raw, str):
            return False
        name = Path(raw).name
        if name in retired or (absorbed and not own(absorbed)):
            return False
        if action == "create":
            if name in known:
                return False
            created.add(name)
            return True
        if own(name) or name in created:
            return True
        if action not in {"delete", "archive"} and shared_editable(name):
            return True
        return False

    def visible(name):
        if not isinstance(name, str) or not name.strip():
            return False
        key = Path(name).name
        return key not in retired and (own(key) or key in created or current_publication(key)
                                       or (key in external_readonly and key not in published))

    def load_skill(name, file_path=None):
        if not isinstance(name, str) or not name.strip():
            return {"success": False, "error": "Skill is unavailable in this workspace"}
        key = Path(name).name
        if key in retired:
            return {"success": False, "error": "Skill is unavailable in this workspace"}
        if own(key) or key in created or shared_editable(key):
            return None  # Native review may see its current working copy and record read-before-write marks.
        if key in external_readonly and key not in published:
            return None  # Read-only external view (0444/0555); can_edit already refuses any write.
        if not published_here(key):
            return {"success": False, "error": "Skill is unavailable in this workspace"}
        from .skill_reads import load
        try:
            value = load(settings, key, project, file_path, issue_delivery=False)
            return {"success": True, "name": key, "content": value["content"], "read_only": True,
                    "version": value["version"], "linked_files": sorted(value["files"])}
        except (ValueError, OSError, PermissionError, RuntimeError):
            return {"success": False, "error": "Published skill is unavailable"}
    return can_edit, visible, load_skill


@contextmanager
def native_scope(settings, project, filters=None, *, observe_memory_write=None, memory_write_context=None):
    from agent.shared_learning_scope import Scope, use
    directory, personal = directories(settings, project)
    user = memory_path(settings, project, "user")
    memory = memory_path(settings, project, "memory") if project else directory / "memories/MEMORY.md"
    if (directory / "pending").is_symlink():
        raise PermissionError("Shared pending directory must not be symlinked")
    can_edit, visible, load_skill = filters or (None, None, None)
    def filter_memory(target, entries):
        with closing(Store(settings.state)) as store:
            return _visible_entries(settings, store, project, target, entries)

    @contextmanager
    def commit_memory(target, before, after):
        if observe_memory_write is not None:
            observe_memory_write(target, before, after)
        context = memory_write_context(target, before, after) if memory_write_context else nullcontext()
        with context, _commit_memory(settings, project, target, before, after):
            yield

    with use(Scope(memory, user, directory / "pending", project,
                   lambda target, before, after: _guard_memory(settings, project, target, before, after),
                   can_edit, visible, load_skill, filter_memory, commit_memory)):
        yield


def _memory_snapshot(settings, store, project):
    return {target: _entries(settings, store, project, target) for target in TARGETS}


def review_scope(bridge, project):
    return native_scope(bridge.settings, project, _skill_filters(bridge, project))


def migrate(bridge, *, dry_run=True):
    """Migrate only exact, previously indexed project entries. Retain original files and queues."""
    from tools.memory_tool import load_on_disk_store
    settings, store = bridge.settings, bridge.store
    origins = store.get("knowledge-index-v1", {}).get("memory", {})
    plan = []
    for key, filename, text in memory_entries(bridge.api.read(kind="context")):
        project = origins.get(key, {}).get("project")
        state = "unassigned"
        if filename == "MEMORY.md" and project and settings.project_for(project) == project:
            if store.get("shared-memory-migrated:" + key):
                state = "already_migrated"
            elif not dry_run:
                with native_scope(settings, project):
                    result = load_on_disk_store().add("memory", text)
                state = "migrated" if result["success"] else "refused"
                if state == "migrated":
                    store.set("shared-memory-migrated:" + key, True)
            else:
                state = "eligible"
        plan.append({"id": key, "target": filename, "project": project, "state": state})
    from .approvals import ID_PATTERN
    from .store import atomic_json
    pending_dir = settings.home / "pending" / "memory"
    for row in store.db.execute("SELECT payload FROM notices WHERE json_extract(payload,'$.kind')='review.finished'"):
        event = json.loads(row[0])
        project = event.get("project")
        if not project or settings.project_for(project) != project:
            continue
        for fact in event.get("staged", ()):
            identifier = fact.get("result", {}).get("pending_id")
            if fact.get("tool") != "memory" or not isinstance(identifier, str) or not ID_PATTERN.fullmatch(identifier):
                continue
            source = pending_dir / (identifier + ".json")
            if store.get("shared-pending-migrated:" + identifier) or source.is_symlink() or not source.is_file():
                continue
            record = json.loads(source.read_text())
            if record.get("id") != identifier or record.get("payload", {}).get("target") != "memory":
                continue
            if not dry_run:
                destination = directories(settings, project)[0] / "pending/memory" / source.name
                if not destination.exists():
                    atomic_json(destination, record)
                store.set("shared-pending-migrated:" + identifier, True)
            plan.append({"id": identifier, "project": project, "state": "pending"})
    return plan


def read_hermes_native_memories(settings) -> dict[str, str]:
    """Read-only excerpt of Line A (~/.hermes/memories/{USER.md,MEMORY.md}) for Codex recall."""
    hermes_home = getattr(settings, "hermes_native_home", None)
    if hermes_home is None:
        return {}
    mem_dir = hermes_home / "memories"
    if not mem_dir.is_dir() or mem_dir.is_symlink():
        return {}
    from .store import redact
    out: dict[str, str] = {}
    for filename in ("USER.md", "MEMORY.md"):
        fp = mem_dir / filename
        if not fp.is_file() or fp.is_symlink():
            continue
        try:
            raw = fp.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if raw:
            cleaned = redact(raw)
            if isinstance(cleaned, str) and cleaned.strip():
                out[filename] = cleaned.strip()[:4000]
    return out


def scoped_context(settings, store, snapshot, project, query):
    from .enterprise import scope_view
    snapshot = scope_view(snapshot, settings.data_policy)
    value = context_view(snapshot, project, query)
    revoked = {row[0] for row in store.db.execute("SELECT name FROM shared_skill_removals")}
    aliases = store.get("publication-aliases", {})
    def allowed(name):
        return name not in revoked and aliases.get(name) not in revoked
    value["skills"] = [item for item in value["skills"] if allowed(item["name"])]
    value["recommended_skills"] = [name for name in value["recommended_skills"] if allowed(name)]
    value["trigger_matched_skills"] = [name for name in value["trigger_matched_skills"] if allowed(name)]
    value.update(memory_view(settings, store, project))
    native_memories = read_hermes_native_memories(settings)
    if native_memories:
        value["hermes_native_memories"] = native_memories
    value["version"] = digest({key: val for key, val in value.items() if key != "version"})
    value["summary"] = "\n".join(value["memories"].values())[:340]
    return value


def _snapshot(settings):
    path = settings.state / "context.json"
    return json.loads(path.read_text()) if path.is_file() else {}


def _pending(settings, project, args):
    from .enterprise import MODE, boundary, scrub
    from tools import write_approval as wa

    subsystem = args.get("subsystem", "memory")
    if subsystem not in {wa.MEMORY, wa.SKILLS}:
        raise ValueError("Invalid pending subsystem")
    enterprise_mode = settings.data_policy.get("mode") == MODE
    if enterprise_mode and not boundary(settings.data_policy):
        return {"subsystem": subsystem, "scope": project or "user", "records": [],
                "reason": "enterprise_boundary_unavailable_or_changed"}
    with native_scope(settings, project):
        records = wa.list_pending(subsystem)
    sanitize = scrub if enterprise_mode else redact
    return {"subsystem": subsystem, "scope": project or "user",
            "records": [{**sanitize(record), "revision": digest(record)} for record in records]}


def approval_history(store, project, request_ids=(), *, item_only=False):
    from .memory_housekeeping import LABELS, SURFACE
    query = ("SELECT id,state,payload,result,created FROM shared_writes WHERE project IS ? "
             "AND json_extract(payload,'$.operation')='decide'")
    if item_only:
        query += " AND json_type(payload,'$.args.operation')='integer'"
    params = (project,)
    if request_ids:
        query += " AND id IN (" + ",".join("?" for _ in request_ids) + ")"
        params += tuple(request_ids)
    history = []
    for row in store.db.execute(query + " ORDER BY rowid DESC LIMIT 20", params):
        body = json.loads(row["payload"])
        args = body["args"]
        result = json.loads(row["result"] or "{}")
        history.append({"id": row["id"], "pending_id": args.get("id"), "at": row["created"],
                        "decision": args.get("decision"), "revision": args.get("revision"),
                        "state": "approved" if row["state"] == "applied" else row["state"],
                        "pending_removed": result.get("pending_removed", False),
                        **({"operation": args["operation"], "remaining_count": result.get("remaining_count")}
                           if "operation" in args else {}),
                        **({"compaction": result["compaction"]} if "compaction" in result else {}),
                        "automatic": body.get("source", {}).get("surface") in {STALE_CLEANUP, SURFACE},
                        **({"basis": args.get("basis", []), "housekeeping_summary": "、".join(dict.fromkeys(
                            LABELS[k] for k in args.get("basis", []) if k in LABELS))}
                           if body.get("source", {}).get("surface") == SURFACE else {}),
                        "reason": result.get("error") or result.get("reason")})
    return list(reversed(history))


def approval_list(settings, store, project, identifier=None, *, include_shared_status=True, decision_id=None):
    from collections import Counter
    from .approvals import STATES, change_fingerprint, inspect_record, memory_limits
    from .enterprise import MODE, boundary, scrub
    from .shared_learning import status
    from .memory_housekeeping import background_record, enabled, status_key
    from tools import write_approval as wa
    from tools.memory_tool_store import _patch_entry

    enterprise_mode = settings.data_policy.get("mode") == MODE
    if enterprise_mode and not boundary(settings.data_policy):
        return {"project": project, "proposals": [], "review_revision": digest([]),
                "counts": {state: 0 for state in STATES}, "decisions": [],
                "automatic_approval": False, "state": "withheld",
                "reason": "enterprise_boundary_unavailable_or_changed",
                "shared_learning": status(store, project, settings=settings) if include_shared_status else None}
    with native_scope(settings, project):
        records = wa.list_pending("memory")
        limits = memory_limits() if records else {}
    targets = _memory_snapshot(settings, store, project)
    sanitize = scrub if enterprise_mode else redact
    proposals, seen = [], {}
    for record in records:
        target = record["payload"].get("target")
        item = inspect_record(record, targets.get(target, []), _patch_entry, allow_user=True, capacity=limits.get(target))
        variant, duplicate = item["state"], None
        if variant == "pending":
            stamp = digest([target, change_fingerprint(item["changes"])])
            duplicate = seen.get(stamp)
            if duplicate:
                variant = "duplicate"
            else:
                seen[stamp] = record["id"]
        safe_changes = sanitize(item["changes"])
        background = background_record(record)
        managed = background and enabled(settings, project)
        revision = digest(record)
        housekeeping = store.get(status_key(project, record["id"])) if managed else None
        if housekeeping and housekeeping["revision"] != revision:
            housekeeping = None
        current = targets.get(target, [])
        no_change = bool(item["changes"]) and all(
            op["after"] in current and (op["action"] == "add" or op["before"] == op["after"]) for op in item["changes"])
        proposals.append({"id": record["id"], "project": project, "target": target, "background_review": background,
                          "no_change": no_change, "operator_draft": bool(record.get("review_suggestion") or record.get("review_compaction")
                                                                        or record.get("capacity_compaction")),
                          "background_only": bool(managed and (not housekeeping or housekeeping.get("state") != "decision")),
                          **({"housekeeping": housekeeping} if housekeeping else {}),
                          "revision": revision, "created_at": record.get("created_at"), "state": variant,
                          "summary": sanitize(record.get("summary") or ""), "reason": item["reason"],
                          "operations": safe_changes, "duplicate_of": duplicate,
                          "can_approve": variant == "pending" and safe_changes == item["changes"], "can_reject": True,
                          "can_compact": variant == "pending" and safe_changes == item["changes"],
                          **({"approval_capacity": item["approval_capacity"]}
                             if variant == "pending" and safe_changes == item["changes"] and "approval_capacity" in item else {})})
    counts = Counter(item["state"] for item in proposals)
    return {"project": project, "proposals": [p for p in proposals if identifier is None or p["id"] == identifier],
            "review_revision": digest([(p["id"], p["revision"], p["state"]) for p in proposals]),
            "counts": {state: counts[state] for state in STATES},
            "decisions": approval_history(store, project, (decision_id,) if decision_id is not None else ()),
            "automatic_approval": enabled(settings, project),
            "shared_learning": status(store, project, settings=settings) if include_shared_status else None}


def approval_decision(bridge, project, params):
    from .approvals import PendingReviews, approval_lock, capacity_message
    from .learning_health import capacity_refusal
    from .memory_compaction import queue as queue_compaction
    from .memory_partial import DEPENDENT, UNCERTAIN, intent_key as item_intent_key
    from .shared_learning import _require_enterprise_boundary, enqueue, receipt
    settings = bridge.settings
    _require_enterprise_boundary(settings)
    decision = params["decision"]
    args = {"id": params["id"], "revision": params["revision"], "decision": decision, "subsystem": "memory"}
    if (not project or decision not in {"approve", "reject"}):
        raise ValueError("A project and an explicit approval decision are required")
    item = "operation" in params
    if item:
        operation = params["operation"]
        if decision != "approve" or type(operation) is not int or not 0 <= operation < 100:
            raise ValueError("请选择要单独批准的待审条目。")
        args["operation"] = operation
    request_id = digest([project, args])
    with closing(Store(settings.state)) as store:
        with approval_lock(settings):
            value = receipt(store, project, request_id)
            retryable = value["state"] == "failed" and (item or capacity_refusal(value.get("result") or {}))
            if value["state"] == "unknown" or retryable:
                view = (approval_list(settings, store, project, params["id"], include_shared_status=False)
                        if settings.uses_scoped_storage else PendingReviews(settings, store).list(project, params["id"]))
                proposals = view["proposals"]
                if len(proposals) != 1 or proposals[0]["revision"] != params["revision"]:
                    raise ValueError("Pending proposal changed; refresh the approval page")
                proposal = proposals[0]
                if store.get(item_intent_key(settings, project, proposal.get("target", "memory"))):
                    raise ValueError(UNCERTAIN)
                if decision == "approve" and not proposal["can_approve"]:
                    raise ValueError("The proposal is not currently eligible for approval")
                if item and (operation >= len(proposal["operations"])
                             or not proposal["operations"][operation].get("can_approve_separately")):
                    raise ValueError(DEPENDENT)
                if decision == "approve":
                    usage = proposal.get("approval_capacity", {})
                    shortfall = (proposal["operations"][operation].get("approval_space_needed") if item
                                 else usage.get("shortfall_chars"))
                    if shortfall:
                        if not proposal.get("can_compact"):
                            raise ValueError(f"这条记忆单独写入还差 {shortfall} 个字符的容量。" if item else capacity_message(usage))
                        return {"state": "compaction_queued", "applied": False, "pending_id": args["id"],
                                "compaction": queue_compaction(settings, store, project, args["id"], args["revision"], args.get("operation"))}
                if retryable:
                    with store.db:
                        store.db.execute("UPDATE shared_writes SET state='queued',result=NULL WHERE id=?", (request_id,))
                    value = receipt(store, project, request_id)
                else:
                    value = enqueue(store, project, {"operation": "decide", "request_id": request_id, "args": args,
                                                    "surface": "codex_approval"}, executor="Codex App", settings=settings)
        deadline = time.monotonic() + (0 if params.get("wait") is False else 4)
        while time.monotonic() < deadline:
            value = receipt(store, project, request_id)
            if value["state"] not in {"queued", "applying"}:
                break
            time.sleep(0.08)
    result = value.get("result") or {}
    state = "approved" if value["state"] == "applied" else value["state"]
    if state == "failed" and result.get("compaction"):
        state = "compaction_queued"
    return {**result, "request_id": request_id, "pending_id": args["id"], "applied": value["state"] == "applied",
            "state": state}


def _unresolved_memory_decisions(store, project, *, except_request=None):
    from .approval_receipts import DECISIONS
    return {row[0] for row in store.db.execute(
        "SELECT json_extract(payload,'$.args.id') FROM shared_writes WHERE project=? AND id IS NOT ? AND "
        + DECISIONS + " AND state IN ('queued','applying','uncertain')", (project, except_request))}


def _stale_memory_reason(settings, record, entries):
    from .approvals import STALE_STATES, inspect_record
    from .enterprise import MODE, scrub
    from tools.memory_tool_store import _patch_entry

    if not record or not isinstance(record.get("payload"), dict) or record["payload"].get("target") != "memory":
        return None
    sanitize = scrub if settings.data_policy.get("mode") == MODE else redact
    if sanitize(record) != record:
        return None
    item = inspect_record(record, entries, _patch_entry)
    return item["reason"] if item["state"] in STALE_STATES else None


def prune_stale_memory(bridge):
    """Queue native rejection of project-memory proposals whose original entries changed."""
    from tools import write_approval as wa
    from .console import _authorized_projects, _pending_memory_ids_by_project
    from .enterprise import MODE, boundary
    from .shared_learning import enqueue

    settings, store = bridge.settings, bridge.store
    if settings.data_policy.get("mode") == MODE and not boundary(settings.data_policy):
        return
    projects = _authorized_projects(settings, store)
    for project, identifiers in _pending_memory_ids_by_project(settings, store, projects).items():
        if store.get(_intent_key(project, "memory")):
            continue
        try:
            entries = _raw_entries(memory_path(settings, project, "memory"))
        except OSError:
            continue
        unresolved = _unresolved_memory_decisions(store, project)
        with native_scope(settings, project):
            for identifier in identifiers:
                if identifier in unresolved:
                    continue
                record = wa.get_pending(wa.MEMORY, identifier)
                if not record or record.get("id") != identifier or not _stale_memory_reason(settings, record, entries):
                    continue
                args = {"subsystem": wa.MEMORY, "id": identifier, "revision": digest(record), "decision": "reject"}
                enqueue(store, project, {"operation": "decide", "request_id": uuid.uuid4().hex, "args": args,
                                         "surface": STALE_CLEANUP}, settings=settings)


def _journey(bridge, store, project, args):
    from agent.learning_graph import build_learning_graph

    value = scoped_context(bridge.settings, store, _snapshot(bridge.settings), project, "")
    skills = {row["name"]: row for row in value["skills"]}
    with native_scope(bridge.settings, project, _skill_filters(bridge, project, store=store)):
        graph = build_learning_graph()
    for node in graph["nodes"]:
        if node["kind"] == "skill" and node["id"] in skills:
            node["version"] = skills[node["id"]].get("artifact_version")
            node["scope"] = skills[node["id"]].get("scope")
        if node["kind"] == "memory":
            target = "user" if node.get("memorySource") == "profile" else "memory"
            node["scope"] = "user" if target == "user" else project
            node["version"] = value["memory_versions"].get(target)
    graph["nodes"] = [node for node in graph["nodes"] if node.get("version")]
    ids = {node["id"] for node in graph["nodes"]}
    graph["edges"] = [edge for edge in graph["edges"] if edge["source"] in ids and edge["target"] in ids]
    from agent.learning_graph import memory_node_id
    graph["memory"] = [card for i, card in enumerate(graph["memory"]) if memory_node_id(card, i) in ids]
    # The installed Desktop sends the selected node ID unchanged on edit/delete.
    # Carry the snapshot version in that identity so its original form stays safe.
    versions = {node["id"]: f"shared:{node['version']}:{node['id']}" for node in graph["nodes"]}
    if args.get("id"):
        requested = args["id"]
        if requested in skills:
            version = skills[requested].get("artifact_version")
            if version:
                from .skill_reads import load
                body = load(bridge.settings, requested, project, artifact_version=version, issue_delivery=False)
                return {"ok": True, "kind": "skill", "label": requested, "content": body["content"],
                        "version": version, "scope": skills[requested].get("scope"),
                        "id": f"shared:{version}:{requested}"}
        node = next((node for node in graph["nodes"] if versions[node["id"]] == requested), None)
        if node is None:
            return {"ok": False, "message": "Refresh Journey to obtain the current node for this workspace"}
        node_id = node["id"]
        if node["kind"] == "skill":
            from .skill_reads import load
            body = load(bridge.settings, node_id, project, artifact_version=node["version"], issue_delivery=False)
            return {"ok": True, "content": body["content"], "kind": "skill", "label": node["label"],
                    "id": args["id"], "version": node["version"], "scope": node["scope"]}
        from agent.learning_mutations import node_detail
        with native_scope(bridge.settings, project):
            item = node_detail(node_id)
        return {**item, "id": args["id"], "version": node["version"], "scope": node["scope"]}
    for node in graph["nodes"]:
        node["id"] = versions[node["id"]]
    for edge in graph["edges"]:
        edge["source"] = versions[edge["source"]]
        edge["target"] = versions[edge["target"]]
    return {**graph, "scope": project or "user"}


def _history(bridge, store, project, args):
    """Select scoped admitted sessions before opening messages through native SessionDB."""
    from .history_reads import search_history
    return search_history(
        bridge.settings, store, project,
        query=args.get("query", ""), session_id=args.get("session_id"),
        limit=args.get("limit") or 10, role_filter=args.get("role_filter") or "user,assistant",
    )


def read(bridge, store, kind, project, args):
    from .shared_learning import _require_enterprise_boundary
    settings = bridge.settings
    if kind == "view":
        return scoped_context(settings, store, _snapshot(settings), project, args.get("query", ""))
    if kind == "skill":
        _require_enterprise_boundary(settings)
        from .skill_reads import load
        return load(settings, args["name"], project, args.get("file_path"),
                    artifact_version=args.get("artifact_version"), expose_path=False)
    if kind == "pending":
        return _pending(settings, project, args)
    if kind == "journey":
        return _journey(bridge, store, project, args)
    if kind == "history":
        return _history(bridge, store, project, args)
    if kind == "archived":
        name = args["name"]
        origin = store.get("archived-skill-origins", {}).get(name, {}).get("origin", {})
        row = store.db.execute("SELECT version FROM shared_skill_removals WHERE name=?", (name,)).fetchone()
        return {"version": row[0]} if project and row and origin.get("projects") == [project] else {}
    if kind == "feedback":
        from .feedback import record
        from .shared_learning import _id, chat_id
        if project is None:
            raise PermissionError("A workspace is required for skill feedback")
        chat, turn = chat_id(settings, args["session"]), _id(args["turn"])
        tests = [{"chat": chat, "turn": turn, "tool_call": _id(call)} for call in args.get("tests", ())]
        return record(store, args["delivery_token"], project, args["stage"], tests)
    raise ValueError("Unknown shared learning read")


def _memory_args(args):
    fields = {"target", "action", "content", "old_text", "new_text", "operations"}
    if set(args) - fields or args.get("target", "memory") not in TARGETS:
        raise ValueError("Invalid native memory operation")
    return args


def _skills_args(args):
    fields = {"action", "name", "content", "category", "file_path", "file_content", "old_string",
              "new_string", "replace_all", "absorbed_into", "operations"}
    if set(args) - fields:
        raise ValueError("Invalid native skill operation")
    return args


def _clear_memory(memory, target, base):
    from tools.memory_tool import _memory_target_error

    if error := _memory_target_error(memory, target):
        return error

    def clear_entries(entries, _limit):
        version = digest(entries)
        if version != base:
            return {"success": False, "conflict": True, "version": version,
                    "error": "Shared memory changed; refresh its version"}
        if not entries:
            return {"success": True}
        return [], "Cleared the confirmed memory scope."

    # Reuse native locking, atomic writes and removal intents. Ordinary consolidation
    # batches continue to reject removing every entry.
    return memory._mutate(target, clear_entries)


def _apply_memory(bridge, project, operation, args, base):
    from tools.memory_tool import load_on_disk_store, memory_tool
    settings, store = bridge.settings, bridge.store
    target = args.get("target", "memory")
    if target not in TARGETS or (target == "memory" and project is None):
        raise PermissionError("Select a valid memory target and workspace")
    before = _memory_snapshot(settings, store, project)
    current = digest(before[target])
    if base != current:
        return "conflict", {"version": current, "error": "Shared memory changed; refresh its version"}
    with native_scope(settings, project):
        memory = load_on_disk_store()
        if operation == "clear":
            if args.get("confirmed") is not True:
                raise PermissionError("Confirm the exact scope to clear")
            result = _clear_memory(memory, target, base)
            if result.get("conflict"):
                return "conflict", {"version": result["version"], "error": result["error"]}
        else:
            result = json.loads(memory_tool(store=memory, **_memory_args(args)))
    after = _memory_snapshot(settings, store, project)
    if result.get("staged"):
        from tools import write_approval
        with native_scope(settings, project):
            if not write_approval.get_pending("memory", result["pending_id"]):
                return "failed", {"error": "The native pending write was not persisted"}
    return _tool_state(result), {**result, "version": digest(after[target]), "scope": target}


def _tool_state(result):
    if not result.get("success", result.get("ok", False)):
        return "failed"
    return "pending_review" if result.get("staged") else "applied"


def _retire(bridge, name, version, origin):
    store = bridge.store
    with store.db:
        store.db.execute("INSERT OR REPLACE INTO shared_skill_removals VALUES (?,?,?)",
                         (name, version or "", time.time()))
        archived = store.get("archived-skill-origins", {})
        archived[name] = {"origin": origin, "version": version,
                          "attestation": store.get("semantic-skill-attestations", {}).get(name, {})}
        store.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("archived-skill-origins", dumps(archived)))
        for key in ("publications-v1", "publication-reviews-v1", "artifact-read-cache", "publication-decisions"):
            value = store.get(key, {})
            value.pop(name, None)
            store.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, dumps(value)))


def _apply_skill(bridge, project, operation, args, base, *, read_before_write=False):
    from tools.skill_manager_tool import skill_manage
    from tools.skill_usage import archive_skill, restore_skill, set_locked

    name = args.get("name")
    if not isinstance(name, str) or name != Path(name).name or not name:
        raise ValueError("Use the canonical skill name")
    store = bridge.store
    origin = store.get("knowledge-index-v1", {}).get("skills", {}).get(name, {})
    filters = _skill_filters(bridge, project)
    can_edit, _, _ = filters
    action = args.get("action")
    if operation == "restore":
        origin = store.get("archived-skill-origins", {}).get(name, {}).get("origin", {})
        removed = store.db.execute("SELECT version FROM shared_skill_removals WHERE name=?", (name,)).fetchone()
        if not project or origin.get("projects") != [project] or not removed or base != removed[0]:
            return "conflict", {"error": "An exact archived version in the current project is required"}
        ok, message = restore_skill(name)
        if ok:
            with store.db:
                store.db.execute("DELETE FROM shared_skill_removals WHERE name=?", (name,))
                index = store.get("knowledge-index-v1", {"memory": {}, "skills": {}})
                index["skills"][name] = origin
                store.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("knowledge-index-v1", dumps(index)))
        return ("applied" if ok else "failed"), {"success": ok, "message": message, "version": _version(bridge, name)}
    if project is None or (action != "create" and not can_edit(action, name, args.get("absorbed_into"))):
        raise PermissionError("Only the originating project can edit this shared skill")
    current = _version(bridge, name)
    if base != current or (action == "create" and current is not None):
        return "conflict", {"version": current, "error": "Shared skill changed; refresh its version"}
    if args.get("operations") is not None:
        operations = args["operations"]
        if not isinstance(operations, list) or any(not isinstance(op, dict) or op.get("name", name) != name for op in operations):
            raise ValueError("A versioned skill write can update one skill package")
    with native_scope(bridge.settings, project, filters):
        if action == "archive":
            ok, message = archive_skill(name)
            result = {"success": ok, "message": message}
        elif action in {"lock", "unlock"}:
            ok = set_locked(name, action == "lock")
            result = {"success": ok, "locked": action == "lock"}
        else:
            if read_before_write and action != "create":
                from tools.skills_tool import skill_view
                for path in dict.fromkeys([None, *(op["file_path"] for op in args.get("operations", [])
                                                   if op.get("file_path"))]):
                    viewed = json.loads(skill_view(name, file_path=path, preprocess=False))
                    if not viewed.get("success") or viewed.get("read_only"):
                        return "failed", {"error": "Cannot read the editable source at its expected version"}
            result = json.loads(skill_manage(**_skills_args(args)))
    if result.get("staged"):
        bind_skill_proposal(bridge, project, result["pending_id"], {name: current})
    elif result.get("success"):
        bridge.update_knowledge(bridge.api.read(kind="context"), project=project,
                                result={"applied": [{"tool": "skill_manage", "operation": args, "result": result}]})
        if action in {"delete", "archive"}:
            _retire(bridge, name, current, origin)
    return _tool_state(result), {**result, "version": _version(bridge, name)}


def bind_skill_proposal(bridge, project, identifier, versions):
    from tools import write_approval as wa
    from .approvals import ID_PATTERN
    if not isinstance(identifier, str) or not ID_PATTERN.fullmatch(identifier):
        return
    with native_scope(bridge.settings, project):
        record = wa.get_pending("skills", identifier)
    if record is None:
        return
    payload = record["payload"]
    ops = payload.get("operations") or [payload]
    names = {op.get("name") or payload.get("name") for op in ops}
    if all(isinstance(name, str) for name in names):
        bridge.store.set("shared-skill-pending:" + identifier, {
            "project": project, "revision": digest(record),
            "versions": {name: versions.get(name) for name in names},
        })


def _reject_stale_memory(settings, store, project, identifier, revision, request_id):
    from tools import write_approval as wa
    from tools.memory_tool import MemoryStore

    directory, _ = directories(settings, project)
    pending = directory / "pending" / wa.MEMORY
    if pending.is_symlink() or (pending / (identifier + ".json")).is_symlink():
        raise PermissionError("Shared memory proposals must not be symlinked")
    path = memory_path(settings, project, "memory")
    with native_scope(settings, project), MemoryStore._file_lock(path):
        record = wa.get_pending(wa.MEMORY, identifier)
        if (not record or record.get("id") != identifier or digest(record) != revision
                or store.get(_intent_key(project, "memory"))
                or identifier in _unresolved_memory_decisions(store, project, except_request=request_id)):
            return "conflict", {"error": "Pending proposal or its approval state changed"}
        reason = _stale_memory_reason(settings, record, _raw_entries(path))
        if not reason:
            return "conflict", {"error": "Pending proposal is no longer stale"}
        removed = wa.discard_pending(wa.MEMORY, identifier)
        return ("rejected" if removed else "failed"), {"success": removed, "pending_removed": removed, "reason": reason}


def _decide(bridge, project, args, *, request_id=None, automatic=False):
    from . import approval_receipts
    from .approvals import ID_PATTERN
    from tools import write_approval as wa
    from tools.memory_tool import apply_memory_pending, load_on_disk_store
    from tools.skill_manager_tool import apply_skill_pending

    subsystem, identifier, decision = args["subsystem"], args["id"], args["decision"]
    if (subsystem not in {"memory", "skills"} or not isinstance(identifier, str)
            or not ID_PATTERN.fullmatch(identifier) or decision not in {"approve", "reject"}):
        raise ValueError("Invalid pending decision")
    settings, store = bridge.settings, bridge.store
    if automatic:
        if not project or settings.project_for(project) != project or subsystem != "memory" or decision != "reject":
            raise ValueError("Automatic discard requires a project memory proposal")
        return _reject_stale_memory(settings, store, project, identifier, args.get("revision"), request_id)
    if "operation" in args:
        from .memory_partial import apply
        if subsystem != "memory" or decision != "approve":
            raise ValueError("逐条决定只支持批准记忆。")
        return apply(bridge, project, args, request_id)
    origins = store.get("knowledge-index-v1", {}).get("skills", {})
    evidence = snapshot = None
    def observe(target, before, after):
        nonlocal snapshot
        if evidence and evidence["batch"] and target == "memory":
            snapshot = list(before), list(after)

    filters = _skill_filters(bridge, project) if decision == "approve" else None
    with native_scope(settings, project, filters, observe_memory_write=observe):
        record = wa.get_pending(subsystem, identifier)
        if not record or digest(record) != args.get("revision"):
            return "conflict", {"error": "Pending proposal changed or is outside this scope"}
        if subsystem == "memory":
            from .memory_partial import UNCERTAIN, intent_key as item_intent_key
            if store.get(item_intent_key(settings, project, record["payload"].get("target"))):
                return "conflict", {"error": UNCERTAIN}
        if decision == "reject":
            rejected = wa.discard_pending(subsystem, identifier)
            return "rejected" if rejected else "failed", {"success": rejected, "pending_removed": rejected}
        payload = record["payload"]
        if subsystem == "memory":
            if request_id and project:
                evidence = approval_receipts.bind(store, request_id, project, record)
            from tools.memory_tool_store import FAILURE_CLASS, _patch_entry
            from .approvals import capacity_message, inspect_record

            memory = load_on_disk_store()
            token = FAILURE_CLASS.set("other")
            try:
                result = apply_memory_pending(payload, memory)
                over_budget = not result.get("success") and FAILURE_CLASS.get() == "over_budget"
            finally:
                FAILURE_CLASS.reset(token)
            if over_budget:
                from .memory_compaction import queue as queue_compaction

                target = payload["target"]
                usage = inspect_record(record, _entries(settings, store, project, target), _patch_entry,
                                       allow_user=True, capacity=memory._char_limit(target)).get("approval_capacity", {})
                compaction = ({"compaction": queue_compaction(settings, store, project, identifier, args["revision"])}
                              if project else {})
                return "failed", {"success": False, "reason": "memory_capacity_exceeded", "approval_capacity": usage, **compaction,
                                  "error": capacity_message(usage) if usage.get("shortfall_chars") else "记忆容量不足，请先缩短待审内容。"}
            if snapshot and result.get("success"):
                approval_receipts.record_commit(store, request_id, evidence, payload["operations"], snapshot)
        else:
            pinned = store.get("shared-skill-pending:" + identifier, {})
            if (pinned.get("project") != project or pinned.get("revision") != digest(record)
                    or not pinned.get("versions") or any(_version(bridge, name) != version
                                                         for name, version in pinned["versions"].items())):
                return "conflict", {"error": "Skill changed after this proposal; request a new proposal"}
            result = json.loads(apply_skill_pending(payload))
        if result.get("success"):
            result["pending_removed"] = wa.discard_pending(subsystem, identifier)
    if result.get("success") and subsystem == "skills":
        bridge.update_knowledge(bridge.api.read(kind="context"), project=project,
                                result={"applied": [{"tool": "skill_manage", "operation": payload, "result": result}]})
        for op in payload.get("operations") or [payload]:
            if op.get("action") in {"archive", "delete"}:
                name = op.get("name") or payload.get("name")
                _retire(bridge, name, pinned["versions"].get(name), origins.get(name, {}))
    return _tool_state(result), result


def _journey_write(bridge, project, operation, args, base):
    node = args.get("id")
    if not isinstance(node, str):
        raise ValueError("Journey node ID is required")
    marker, _, identity = node.partition(":")
    version, _, node = identity.partition(":")
    if marker != "shared" or not node or not version or version != base:
        return "conflict", {"error": "Refresh Journey to obtain the current version"}
    from agent.learning_mutations import _locate_memory, _parse_memory_id
    edit = operation == "journey_edit"
    if not node.startswith("memory:"):
        return _apply_skill(bridge, project, "skills",
                            {"name": node, "action": "patch", "content": args.get("content")} if edit
                            else {"name": node, "action": "archive"}, base)
    # Reject positional legacy IDs: a list shift must never change the edited entry.
    source, _, fingerprint = _parse_memory_id(node)
    if not fingerprint:
        return "conflict", {"error": "Refresh Journey to obtain a versioned memory node"}
    with native_scope(bridge.settings, project):
        try:
            _, chunks, index = _locate_memory(node)
        except ValueError:
            return "conflict", {"error": "Memory no longer matches Journey"}
        text = chunks[index]
    target = "user" if source == "profile" else "memory"
    return _apply_memory(bridge, project, "memory",
                         {"action": "patch" if edit else "remove", "target": target,
                          "old_text": text, **({"content": args["content"]} if edit else {})}, base)


def _refine(bridge, project, body):
    from .shared_learning import chat_id
    from .learning_requests import rpc as learning_request
    if not project:
        raise PermissionError("A workspace is required for learning")
    chat = chat_id(bridge.settings, body["source"]["chat"])
    params = {"request_id": "hermes-" + digest([project, body]), "chat_id": chat, "mode": "refine",
              "focus": str(body["args"].get("focus", ""))[:4000]}
    result = learning_request(bridge.store, bridge.settings, project, "request_learning", params)
    return ("failed" if result["state"] == "no_evidence" else "review_queued"), result


def apply_write(bridge, project, body, *, request_id=None):
    from .shared_learning import _require_enterprise_boundary
    _require_enterprise_boundary(bridge.settings)
    operation, args, base = body["operation"], body["args"], body["base"]
    from . import publication_followup
    if body.get("source", {}).get("executor") == publication_followup.EXECUTOR:
        return publication_followup.apply_revision(bridge, project, body)
    if body.get("source", {}).get("executor") == "Weekly library review":
        from .library_review import apply_native
        return apply_native(bridge, project, operation, args, base, body.get("source_revision"))
    if operation in {"memory", "clear"}:
        return _apply_memory(bridge, project, operation, args, base)
    if operation in {"skills", "restore"}:
        return _apply_skill(bridge, project, operation, args, base)
    if operation == "decide":
        from .approvals import approval_lock
        from . import memory_housekeeping
        with approval_lock(bridge.settings):
            if body.get("source", {}).get("surface") == memory_housekeeping.SURFACE:
                return memory_housekeeping.apply(bridge, project, args, request_id)
            return _decide(bridge, project, args, request_id=request_id,
                           automatic=body.get("source", {}).get("surface") == STALE_CLEANUP)
    if operation in {"journey_edit", "journey_delete"}:
        return _journey_write(bridge, project, operation, args, base)
    if operation == "refine":
        return _refine(bridge, project, body)
    raise ValueError("Unknown shared write operation")
