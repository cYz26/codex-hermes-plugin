"""Verify interrupted project-memory batch approvals without executing a write again."""
from __future__ import annotations

import json
import re
import stat
from collections import Counter

from . import shared_learning, shared_storage
from .approvals import ID_PATTERN
from .knowledge import ENTRY_DELIMITER
from .store import digest, dumps, redact

VERIFICATION = "weekly_native_batch_readback"
ATTENTION = "approval_receipts.attention"
REASONS = {
    "invalid_decision": "审批请求缺少有效的提案编号或修订号。",
    "project_unavailable": "当前学习配置无法定位原来源项目。",
    "proposal_unavailable": "缺少可确认原项目和批量范围的提案记录。",
    "proposal_unreadable": "原生待审记录无法读取。",
    "proposal_changed": "提案身份或修订号与审批请求不一致。",
    "proposal_still_pending": "原提案仍在原生待审队列，需要核对审批是否完成。",
    "commit_evidence_missing": "缺少与原提案修订绑定的整批写入证据。",
    "evidence_unreadable": "现有审批或写入证据无法完整读取。",
    "memory_intent_open": "该项目的记忆写入事务仍待恢复。",
    "memory_unreadable": "无法读回来源项目的原生记忆文件。",
    "memory_mismatch": "来源项目的记忆与整批预期结果不一致。",
    "competing_decision": "同一提案还有另一笔审批决定，需要核对执行归属。",
    "receipt_changed": "核验时原回执发生变化。",
    "approval_readback_mismatch": "审批入口未返回已批准且已移出待审的状态。",
}
DECISIONS = ("json_extract(payload,'$.operation')='decide' "
             "AND json_extract(payload,'$.args.subsystem')='memory'")


class Unverified(Exception):
    def __init__(self, reason, operations=()):
        super().__init__(reason)
        self.operations = list(operations)


def evidence_key(request_id):
    return "memory-approval-evidence:" + request_id


def bind(store, request_id, project, record):
    """Bind the exact native record while its revision-checked pending file exists."""
    payload = record["payload"]
    evidence = {"project": project, "pending_id": record["id"], "revision": digest(record),
                "target": payload.get("target"), "batch": payload.get("action") == "batch"}
    store.set(evidence_key(request_id), evidence)
    return evidence


def record_commit(store, request_id, evidence, operations, snapshot):
    """Keep numbered entry digests once the native atomic write has returned success."""
    from tools.memory_tool import MemoryStore

    def entry_hashes(text):
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        return [digest(entry) for entry in MemoryStore._parse_entries(normalized)]

    before, after = snapshot
    working = list(before)
    changes = []
    try:
        # The native planner runs on a throwaway list, with the same pinned targets
        # and sequence. This also accounts for intermediate entries in chained edits.
        for index, op in enumerate(operations, 1):
            action = op["action"]
            old, new = op.get("old_text") or "", op.get("content") or op.get("new_text") or ""
            if action != "patch":
                old, new = old.strip(), new.strip()
            error, previous, _, patched = MemoryStore._apply_batch_op(
                working, action, new, old, f"Operation {index}", op.get("matched_entry"))
            if error:
                return
            produced = patched if action == "patch" else new if action in {"add", "replace"} else None
            changes.append({"index": index, "action": action, "before": entry_hashes(previous or ""),
                            "after": entry_hashes(produced or "")})
    except (AttributeError, KeyError, TypeError):
        # Native runtimes without the same dry-run contract still record the normal approval.
        return
    if working != after or not changes:
        return
    final = ENTRY_DELIMITER.join(after).replace("\r\n", "\n").replace("\r", "\n")
    final = MemoryStore._parse_entries(final)
    touched = {value for op in changes for key in ("before", "after") for value in op[key]}
    expected = [value for text in final if (value := digest(text)) in touched]
    store.set(evidence_key(request_id), {**evidence, "commit": {
        "before_version": digest(before), "version": digest(list(dict.fromkeys(final))),
        "operations": changes, "expected": expected}})


def _pending(settings, project, identifier):
    try:
        directory, _ = shared_storage.directories(settings, project)
        pending = directory / "pending"
        if pending.is_symlink() or (pending / "memory").is_symlink():
            raise Unverified("proposal_unreadable")
        path = pending / "memory" / (identifier + ".json")
        if not stat.S_ISREG(path.lstat().st_mode):
            raise Unverified("proposal_unreadable")
        record = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
            raise Unverified("proposal_unreadable")
        return record
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise Unverified("proposal_unreadable") from exc


def _is_project_batch(target, batch):
    if target == "user" or (target == "memory" and not batch):
        return False
    if target != "memory":
        raise Unverified("proposal_unavailable")
    return True


def _commit_to_check(settings, store, row, identity):
    project, pending_id, revision = (identity[key] for key in ("project", "pending_id", "revision"))
    evidence = store.get(evidence_key(row["id"]))
    if evidence:
        if any(evidence.get(key) != val for key, val in identity.items()):
            raise Unverified("proposal_changed")
        if not _is_project_batch(evidence.get("target"), evidence.get("batch")):
            return None
    pending = _pending(settings, project, pending_id)
    if pending:
        if pending.get("id") != pending_id or digest(pending) != revision:
            raise Unverified("proposal_changed")
        payload = pending["payload"]
        if not _is_project_batch(payload.get("target"), payload.get("action") == "batch"):
            return None
        raise Unverified("proposal_still_pending")
    if evidence:
        if not evidence.get("commit"):
            raise Unverified("commit_evidence_missing")
        return evidence["commit"]

    # Older approvals may have only their originating stage receipt. It identifies
    # the scope and shape, while the consumed native revision needs commit evidence.
    staged = store.db.execute(
        "SELECT json_extract(payload,'$.args') FROM shared_writes WHERE project=? AND state='pending_review' "
        "AND json_extract(payload,'$.operation')='memory' AND json_extract(result,'$.pending_id')=? LIMIT 2",
        (project, pending_id)).fetchall()
    if len(staged) != 1:
        raise Unverified("proposal_unavailable")
    args = json.loads(staged[0][0])
    if _is_project_batch(args.get("target", "memory"), isinstance(args.get("operations"), list)):
        raise Unverified("commit_evidence_missing")
    return None


def _verify_contents(settings, store, project, path, commit):
    from tools.memory_tool import MemoryStore

    if store.get(shared_storage._intent_key(project, "memory")):
        raise Unverified("memory_intent_open")
    raw, readable = MemoryStore._read_raw_checked(path)
    if not readable or not path.is_file():
        raise Unverified("memory_unreadable")
    actual = MemoryStore._parse_entries(raw)
    visible = shared_storage._visible_entries(settings, store, project, "memory", actual)
    operations, expected = commit["operations"], commit["expected"]
    touched = {value for op in operations for key in ("before", "after") for value in op[key]}
    raw_match = [value for entry in actual if (value := digest(entry)) in touched]
    visible_match = [value for entry in visible if (value := digest(entry)) in touched]
    expected_visible = list(dict.fromkeys(expected))
    if raw_match != expected or visible_match != expected_visible:
        raw_counts, expected_counts = Counter(raw_match), Counter(expected)
        different = (set(visible_match) ^ set(expected_visible)
                     | {value for value in touched if raw_counts[value] != expected_counts[value]})
        mismatches = [op["index"] for op in operations if different.intersection(op["before"] + op["after"])]
        raise Unverified("memory_mismatch", mismatches or [op["index"] for op in operations])
    return digest(visible)


def _repair(bridge, row, identity, started_at, now):
    settings, store = bridge.settings, bridge.store
    project, pid = identity["project"], identity["pending_id"]
    if not (isinstance(pid, str) and ID_PATTERN.fullmatch(pid) and
            isinstance(identity["revision"], str) and re.fullmatch("[a-f0-9]{64}", identity["revision"])):
        raise Unverified("invalid_decision")
    if settings.project_for(project) != project:
        raise Unverified("project_unavailable")
    commit = _commit_to_check(settings, store, row, identity)
    if commit is None:
        return None

    from tools.memory_tool import MemoryStore

    try:
        path = shared_storage.memory_path(settings, project, "memory")
        if not path.is_file():
            raise Unverified("memory_unreadable")
        with MemoryStore._file_lock(path), store.db:
            store.db.execute("BEGIN IMMEDIATE")
            observed = _verify_contents(settings, store, project, path, commit)
            if store.db.execute("SELECT 1 FROM shared_writes WHERE project=? AND id<>? AND "
                                + DECISIONS + " AND json_extract(payload,'$.args.id')=? "
                                "AND NOT (json_type(payload,'$.args.operation') IS 'integer' AND state='applied' AND created<=?) "
                                "AND state IN ('queued','applying','uncertain','applied','rejected') LIMIT 1",
                                (project, row["id"], pid, row["created"])).fetchone():
                raise Unverified("competing_decision")
            result = {"success": True, "pending_removed": True, "target": "memory",
                      "verification": VERIFICATION, "original_native_result_available": False,
                      "proposal_revision": identity["revision"], "observed_version": observed,
                      "version": commit["version"], "before_version": commit["before_version"],
                      "operations": commit["operations"], "expected_entry_hashes": commit["expected"],
                      "previous_state": row["state"],
                      "previous_result": redact(json.loads(row["result"])) if row["result"] else None,
                      "weekly_review_started_at": started_at, "reconciled_at": now}
            changed = store.db.execute(
                "UPDATE shared_writes SET state='applied',result=? WHERE id=? AND project=? "
                "AND state=? AND payload=? AND result IS ?",
                (dumps(result), row["id"], project, row["state"], row["payload"], row["result"]))
            if changed.rowcount != 1:
                raise Unverified("receipt_changed")
            try:
                view = shared_storage.approval_list(settings, store, project, pid,
                                                    include_shared_status=False, decision_id=row["id"])
            except (OSError, ValueError, RuntimeError) as exc:
                raise Unverified("approval_readback_mismatch") from exc
            if (_pending(settings, project, pid) or view["proposals"] or
                    [(d["pending_id"], d["state"]) for d in view["decisions"]] != [(pid, "approved")] or
                    shared_learning.receipt(store, project, row["id"]) !=
                    {"request_id": row["id"], "state": "applied", "result": result}):
                raise Unverified("approval_readback_mismatch")
            store.db.execute("DELETE FROM meta WHERE key=?", (evidence_key(row["id"]),))
    except OSError as exc:
        raise Unverified("memory_unreadable") from exc
    return _reconciled(result)


def _reconciled(result):
    return {"previous_state": result["previous_state"], "receipt_state": "applied", "approval_state": "approved",
            "operations": len(result["operations"]), "observed_version": result["observed_version"]}


def audit(bridge, started_at, now):
    result = {"checked_at": now, "reconciled": [], "needs_review": []}
    rows = bridge.store.db.execute(
        "SELECT id, project, payload, state, result, created FROM shared_writes WHERE project IS NOT NULL AND " +
        DECISIONS + " AND json_extract(payload,'$.args.decision')='approve' AND json_type(payload,'$.args.operation') IS NULL AND "
        "(state IN ('applying','uncertain') OR (state='applied' AND json_extract(result,'$.verification')=? "
        "AND json_extract(result,'$.weekly_review_started_at')=?)) ORDER BY created,id",
        (VERIFICATION, started_at)).fetchall()
    for row in rows:
        item = {"project": row["project"], "pending_id": None, "revision": None,
                "request_id": row["id"], "receipt_state": row["state"]}
        try:
            decision = json.loads(row["payload"])["args"]
            identity = {"project": row["project"], "pending_id": decision.get("id"), "revision": decision.get("revision")}
            item.update(identity)
            # A restart after the receipt commit can still report the same repair.
            reconciled = (_reconciled(json.loads(row["result"])) if row["state"] == "applied" else
                          _repair(bridge, row, identity, started_at, now))
            if reconciled:
                result["reconciled"].append({**item, **reconciled})
        except Unverified as exc:
            result["needs_review"].append({**item, "reason": str(exc), "operations": exc.operations})
        except (AttributeError, KeyError, TypeError, ValueError):
            result["needs_review"].append({**item, "reason": "evidence_unreadable", "operations": []})
    return result


def report_text(result):
    lines = ["# 项目记忆批量审批回执", "", f"补记 {len(result['reconciled'])} 笔，待人工核对 {len(result['needs_review'])} 笔。"]
    for key, title in (("reconciled", "已补记并读回"), ("needs_review", "需要人工核对")):
        lines.extend(("", "## " + title, ""))
        if not result[key]:
            lines.append("无。")
        for entry in result[key]:
            label = f"`{entry['project']}` · 提案 `{entry['pending_id']}` · 请求 `{entry['request_id']}`"
            if key == "reconciled":
                detail = f"核对 {entry['operations']} 项。回执为 `applied`，审批为 `approved`。"
            else:
                detail = f"回执仍为 `{entry['receipt_state']}`。{REASONS[entry['reason']]}"
                if entry["operations"]:
                    detail += " 需核对操作 " + "、".join(map(str, entry["operations"])) + "。"
            lines.append(f"- {label}。{detail}")
    return "\n".join(lines) + "\n"
