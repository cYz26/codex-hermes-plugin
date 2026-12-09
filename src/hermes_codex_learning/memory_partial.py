"""Write one approved operation and retain the rest of its native memory proposal."""
from __future__ import annotations

import json
from contextlib import contextmanager

from .approvals import PendingReviews, approval_lock, inspect_record
from .knowledge import ENTRY_DELIMITER
from .memory_revision import read_pending, replace_pending
from .store import digest, dumps

INTENT_PREFIX = "memory-item-intent:"
ITEM_DECISION = ("json_extract(payload,'$.operation')='decide' "
                 "AND json_type(payload,'$.args.operation') IS 'integer'")
DEPENDENT = "这条变更与同批次的其他变更有关联，当前无法单独批准。"
UNCERTAIN = "单条批准的写入结果仍待核对。"


def intent_key(settings, project, target):
    scope = (digest(project) if target == "memory" else "personal") if settings.uses_scoped_storage else "legacy"
    return INTENT_PREFIX + scope


def _paths(settings, project, target, identifier):
    from .shared_storage import directories, memory_path

    if settings.uses_scoped_storage:
        directory, _ = directories(settings, project)
        return memory_path(settings, project, target), directory / "pending/memory" / (identifier + ".json")
    if target != "memory":
        raise ValueError("此入口只支持逐条批准项目记忆。")
    memory = settings.home / "memories/MEMORY.md"
    if memory.is_symlink() or memory.parent.is_symlink():
        raise PermissionError("记忆文件路径不可用。")
    return memory, settings.home / "pending/memory" / (identifier + ".json")


def _remaining(record, index, request_id):
    payload = record["payload"]
    operations = payload["operations"]
    return {**record, "payload": {**payload, "operations": operations[:index] + operations[index + 1:]},
            "summary": "", "review_item_approval": request_id}


def _native_context(settings, project, path, pending, transaction):
    if settings.uses_scoped_storage:
        from .shared_storage import native_scope
        return native_scope(settings, project, memory_write_context=transaction)
    from agent.shared_learning_scope import Scope, use
    return use(Scope(path, path.with_name("USER.md"), pending.parent.parent, project, memory_commit=transaction))


def _legacy_origins(settings, store, project, record, selected, before, after):
    from .enterprise import boundary

    written = [digest(["MEMORY.md", entry]) for entry in set(after) - set(before)]
    proof = store.get("semantic-memory-attestations", {}).get(digest(["MEMORY.md", selected["before"]]), {})
    enterprise = boundary(settings.data_policy)
    if enterprise:
        proof = {**proof, "project": project, "classification": "approved",
                 "boundary_id": enterprise["id"], "policy_version": enterprise["policy_version"]}
    return {"written": written, "proof": proof, "pending_id": record["id"], "revision": digest(record)}


def _complete(store, key, plan):
    result = {"success": True, "pending_removed": False, "operation": plan["operation"],
              "remaining_revision": plan["remaining_revision"], "remaining_count": plan["remaining_count"]}
    with store.db:
        if origin := plan.get("legacy_origins"):
            origins = store.get("approved-memory-origins", {})
            proofs = store.get("semantic-memory-attestations", {})
            for entry in origin["written"]:
                origins[entry] = {"project": plan["project"], "pending_id": origin["pending_id"], "revision": origin["revision"]}
                if origin["proof"]:
                    proofs[entry] = {**origin["proof"], "basis": "user_approved_native_memory_change"}
            store.db.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", [("approved-memory-origins", dumps(origins)),
                                  ("semantic-memory-attestations", dumps(proofs))])
        store.db.execute("UPDATE shared_writes SET state='applied',result=? WHERE id=?", (dumps(result), plan["request_id"]))
        store.db.execute("DELETE FROM meta WHERE key=?", (key,))
    return result


def apply(bridge, project, args, request_id):
    from .shared_storage import _raw_entries, approval_list
    from tools.memory_tool import MemoryStore, apply_memory_pending, load_on_disk_store
    from tools.memory_tool_store import FAILURE_CLASS, _patch_entry

    settings, store = bridge.settings, bridge.store
    identifier, revision, index = args["id"], args["revision"], args["operation"]
    if not request_id or settings.project_for(project) != project or type(index) is not int or index < 0:
        raise ValueError("需要项目和确切的待审条目。")
    if settings.uses_scoped_storage:
        view = approval_list(settings, store, project, identifier, include_shared_status=False)
    else:
        view = PendingReviews(settings, store).list(project, identifier)
    proposal = next(iter(view["proposals"]), None)
    if not proposal or proposal["revision"] != revision or not proposal["can_approve"]:
        raise ValueError("待审提案已变化，请刷新后核对。")
    if index >= len(proposal["operations"]) or not proposal["operations"][index].get("can_approve_separately"):
        raise ValueError(DEPENDENT)

    def capacity_failure():
        if not proposal.get("can_compact"):
            raise ValueError("记忆容量不足，请先整理相关条目或批准可腾出容量的变更。")
        from .memory_compaction import queue

        return "failed", {"reason": "memory_capacity_exceeded", "success": False,
                          "compaction": queue(settings, store, project, identifier, revision, index)}

    if proposal["operations"][index].get("approval_space_needed"):
        return capacity_failure()

    target = proposal.get("target", "memory")
    key = intent_key(settings, project, target)
    if store.get(key):
        raise ValueError(UNCERTAIN)
    memory, pending = _paths(settings, project, target, identifier)
    result = None

    @contextmanager
    def transaction(target, before, after):
        nonlocal result
        # Native calls this under its memory lock, before its atomic write.
        serialized = ENTRY_DELIMITER.join(after).replace("\r\n", "\n").replace("\r", "\n")
        persisted = list(dict.fromkeys(MemoryStore._parse_entries(serialized)))
        if _raw_entries(memory) != before or persisted != after:
            raise ValueError("单条批准会影响其他记忆，请刷新后核对提案。")
        if digest(read_pending(pending, identifier)) != revision:
            raise ValueError("待审提案已变化，请刷新后核对。")
        projection = inspect_record(record, before, _patch_entry, allow_user=True)
        if projection["state"] != "pending" or not projection["changes"][index].get("can_approve_separately"):
            raise ValueError(DEPENDENT)
        plan = {"project": project, "target": target, "proposal": identifier, "revision": revision, "operation": index,
                "request_id": request_id, "before": digest(before), "after": digest(after),
                "remaining_revision": digest(remainder), "remaining_count": len(remainder["payload"]["operations"])}
        if not settings.uses_scoped_storage:
            plan["legacy_origins"] = _legacy_origins(settings, store, project, record, projection["changes"][index], before, after)
        store.set(key, plan)
        yield
        if digest(_raw_entries(memory)) != plan["after"]:
            raise RuntimeError(UNCERTAIN)
        try:
            replace_pending(pending, identifier, revision, remainder)
        except (ValueError, OSError) as exc:
            raise RuntimeError(UNCERTAIN) from exc
        result = _complete(store, key, plan)

    with _native_context(settings, project, memory, pending, transaction):
        record = read_pending(pending, identifier)
        if digest(record) != revision or record["payload"]["action"] != "batch":
            raise ValueError("待审提案已变化，请刷新后核对。")
        remainder = _remaining(record, index, request_id)
        payload = {**record["payload"], "operations": [record["payload"]["operations"][index]]}
        outcome = apply_memory_pending(payload, load_on_disk_store())
        if not outcome.get("success"):
            if FAILURE_CLASS.get() == "over_budget":
                return capacity_failure()
            raise ValueError("原生记忆校验未通过，该条仍待审批。")
    if not result:
        raise RuntimeError(UNCERTAIN)
    return "applied", result


def _recover_one(settings, store, key, plan, restart):
    from .shared_storage import _finish_memory_intent, _intent_key, _raw_entries
    from tools.memory_tool import MemoryStore

    project, target, identifier = (plan[field] for field in ("project", "target", "proposal"))
    if settings.project_for(project) != project:
        return False
    memory, pending = _paths(settings, project, target, identifier)
    with _native_context(settings, project, memory, pending, None), MemoryStore._file_lock(memory):
        if settings.uses_scoped_storage:
            native_key = _intent_key(project, target)
            native_intent = store.get(native_key)
            if native_intent and not _finish_memory_intent(settings, store, native_key, native_intent):
                return False
        record = read_pending(pending, identifier)
        revision = digest(record)
        if revision == plan["remaining_revision"]:
            _complete(store, key, plan)
            return True
        if revision != plan["revision"]:
            return False
        current = digest(_raw_entries(memory))
        if current == plan["after"]:
            updated = _remaining(record, plan["operation"], plan["request_id"])
            if digest(updated) != plan["remaining_revision"]:
                return False
            replace_pending(pending, identifier, revision, updated)
            _complete(store, key, plan)
            return True
        if current == plan["before"]:
            with store.db:
                store.db.execute("UPDATE shared_writes SET state=?,result=? WHERE id=?",
                                 ("queued" if restart else "failed",
                                  None if restart else dumps({"error": "该条尚未写入，可重新提交批准。"}), plan["request_id"]))
                store.db.execute("DELETE FROM meta WHERE key=?", (key,))
            return True
    return False


def recover(bridge, *, restart=False):
    settings, store = bridge.settings, bridge.store
    rows = store.db.execute("SELECT key FROM meta WHERE key LIKE ?", (INTENT_PREFIX + "%",)).fetchall()
    if not (rows or restart):
        return
    with approval_lock(settings):
        for row in rows:
            key = row["key"]
            plan = store.get(key)
            if not plan:
                continue
            try:
                if _recover_one(settings, store, key, plan, restart):
                    continue
            except (OSError, ValueError, RuntimeError):
                pass
            with store.db:
                store.db.execute("UPDATE shared_writes SET state='uncertain',result=? WHERE id=? AND state!='applied'",
                                 (dumps({"error": UNCERTAIN}), plan["request_id"]))
        if restart:
            # No prepared intent means the request stopped before reaching the native file write.
            with store.db:
                store.db.execute("UPDATE shared_writes SET state='queued',result=NULL WHERE state='applying' AND "
                                 + ITEM_DECISION + " AND NOT EXISTS (SELECT 1 FROM meta WHERE key LIKE ? "
                                 "AND json_extract(value,'$.request_id')=shared_writes.id)", (INTENT_PREFIX + "%",))
