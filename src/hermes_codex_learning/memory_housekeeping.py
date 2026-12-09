"""Process the owner's opt-in project-memory reviews on the native, revision-checked write queue."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import time

from . import memory_review
from .store import digest

SURFACE = "project_memory_housekeeping"
ROUTINE = {"compression", "documented"}
LABELS = {"compression": "等义压缩", "documented": "文档核实写入", "duplicate": "去重",
          "documented_in_digest": "容量不足，保留文档索引", "stale": "收起过期或已包含的提案"}


def enabled(settings, project):
    return bool(project in getattr(settings, "memory_housekeeping_projects", ()) and settings.uses_scoped_storage
                and settings.project_for(project) == project)


def background_record(record):
    return (isinstance(record, dict) and record.get("origin") == "background_review"
            and not record.get("capacity_compaction") and isinstance(record.get("payload"), dict)
            and record["payload"].get("target") == "memory")


def status_key(project, identifier):
    return "memory-housekeeping-status:" + digest([project, identifier])


def reminder_key(project, identifier):
    return "memory-housekeeping-reminder:" + digest([project, identifier])


def findings_for(store, project, operations):
    findings = []
    for operation in operations:
        change = memory_review.change_text(operation)
        value = store.get(memory_review.review_key(project, change))
        if value and value.get("kind") == "documented" and not memory_review.documented_still_current(project, value):
            value = None
        if value and 0 < value.get("retry_at", 0) <= time.time():
            value = None
        findings.append(value)
    return findings


def covered_by(store, project, proposal, findings, others):
    """Prefer an earlier proposal only when it covers every independently verified change."""
    if proposal.get("operator_draft") or not all(f["kind"] in ROUTINE for f in findings):
        return None
    def order(item):
        return item["created_at"], item["id"]
    for other in others:
        if other.get("target") != "memory" or other["state"] != "pending" or order(other) >= order(proposal):
            continue
        equivalent = {op["before"] for op, f in zip(other["operations"], findings_for(store, project, other["operations"]))
                      if f and f["kind"] == "compression"}
        exact = [memory_review.change_text(op) for op in other["operations"]]
        if all(memory_review.change_text(op) in exact or f["kind"] == "compression" and op["before"] in equivalent
               for op, f in zip(proposal["operations"], findings)):
            return other["id"]
    return None


def reviewed_args(args, findings):
    references = [{"path": f["path"], "version": f["version"], "quote": f["quote"]}
                  for f in findings if f["kind"] == "documented"]
    return {**args, "basis": [f["kind"] for f in findings], **({"references": references} if references else {})}


def plan(settings, store, project, proposals, proposal):
    """Return the exact authorized native decision, or the outstanding reason for this revision."""
    from .memory_partial import intent_key
    from .shared_storage import _intent_key

    if (not enabled(settings, project) or proposal.get("target") != "memory" or not proposal.get("background_review")
            or store.get(_intent_key(project, "memory")) or store.get(intent_key(settings, project, "memory"))):
        return None, {}
    state = proposal["state"]
    args = {"subsystem": "memory", "id": proposal["id"], "revision": proposal["revision"]}
    if state == "duplicate" and proposal.get("duplicate_of") and not proposal.get("operator_draft"):
        return {**args, "decision": "reject", "basis": ["duplicate"], "duplicate_of": proposal["duplicate_of"]}, {}
    if state == "unsupported" or (state == "pending" and not proposal["can_approve"]):
        return None, {"state": "decision", "reason": "后台无法核对本版本，请打开审批页核对。", "issues": []}
    if state != "pending":
        return None, {"state": state, "reason": proposal["reason"]}
    if proposal.get("no_change") and not proposal.get("operator_draft"):
        return {**args, "decision": "reject", "basis": ["duplicate"]}, {}

    operations = proposal["operations"]
    findings = findings_for(store, project, operations)
    if not all(findings):
        return None, {"state": "checking", "reason": "后台正在核对项目记忆差异。"}
    reviewed = {"changes": [memory_review.change_text(op) for op in operations], "findings": findings}
    if not memory_review.admitted(settings, project, reviewed):
        return None, {"state": "decision", "reason": "当前项目的数据策略需人工核对这份提案。", "issues": []}
    if duplicate := covered_by(store, project, proposal, findings, proposals):
        return {**args, "decision": "reject", "basis": ["duplicate"], "duplicate_of": duplicate}, {}
    # An automatic rewrite must never stale a different proposal and silently lose its other changes.
    other_targets = {op["before"] for other in proposals
                     if other["id"] != proposal["id"] and other.get("target") == "memory"
                     and other["state"] in {"pending", "unsupported"}
                     for op in other["operations"] if op["before"]}
    eligible = [not proposal.get("operator_draft") and f["kind"] in ROUTINE and op["before"] not in other_targets
                for op, f in zip(operations, findings)]
    if all(eligible) and not proposal.get("approval_capacity", {}).get("shortfall_chars"):
        return reviewed_args({**args, "decision": "approve"}, findings), {}
    for index, (op, ok) in enumerate(zip(operations, eligible)):
        if ok and op.get("can_approve_separately") and not op.get("approval_space_needed"):
            return reviewed_args({**args, "decision": "approve", "operation": index}, [findings[index]]), {}
    if (all(eligible) and all(op["action"] == "add" for op in operations)
            and all(f["kind"] == "documented" for f in findings)):
        result = reviewed_args({**args, "decision": "reject"}, findings)
        return {**result, "basis": ["documented_in_digest"] * len(findings)}, {}
    issues = [{"index": i, "reason": f["reason"]} for i, f in enumerate(findings) if f["kind"] == "decision"]
    if issues:
        return None, {"state": "decision", "reason": "存在会改变现有约定或需要人工核对的条目。", "issues": issues}
    if proposal.get("operator_draft"):
        return None, {"state": "deferred", "reason": "已整理的人工审批草稿可在此继续核对。"}
    if any(f["kind"] == "keep_original" for f in findings):
        return None, {"state": "deferred", "reason": "草稿复述时漏掉了原有限定或细节，已保留原文。"}
    if any(f.get("attempts") for f in findings):
        return None, {"state": "deferred", "reason": "后台核对暂不可用，稍后自动重试。"}
    return None, {"state": "deferred", "reason": "等待可核实的文档、可用容量或相同原条目的其他提案处理。"}


def apply(bridge, project, args, request_id):
    """Called under the same approval lock used by human decisions. Never trust a queued label alone."""
    from .shared_storage import _decide, _unresolved_memory_decisions, approval_list

    settings, store = bridge.settings, bridge.store
    if not enabled(settings, project) or args["id"] in _unresolved_memory_decisions(store, project, except_request=request_id):
        return "conflict", {"error": "项目范围或待处理决定已变化。"}
    proposals = approval_list(settings, store, project, include_shared_status=False)["proposals"]
    proposal = next((p for p in proposals if p["id"] == args["id"]), None)
    if not proposal or plan(settings, store, project, proposals, proposal)[0] != args:
        return "conflict", {"error": "提案、文档依据或待审队列已变化。"}
    return _decide(bridge, project, args, request_id=request_id)


def remind(bridge, project, decisions):
    # One receipt opens the project's live queue. Each member can resolve independently.
    topic = digest(["project-memory-decisions-v2", project, sorted((p, q) for p, _, q in decisions)])
    details = []
    for identifier, status, questions in decisions:
        bridge.store.set(status_key(project, identifier), {**status, "topic": topic})
        items = "\n".join(f"第 {i['index'] + 1} 项 · {i['reason']}" for i in status["issues"])
        details.append(f"{identifier}\n{items or status['reason']}")
    first = decisions[0][1]
    reason = first["issues"][0]["reason"] if first["issues"] else first["reason"]
    if len(decisions) > 1:
        reason = f"{len(decisions)} 份项目记忆提案需要确认。{reason}"
    bridge.emit({"id": "memory-decision:" + topic, "kind": "approval.required", "project": project,
                 "approval_subject": "project_memory", "project_approval": True,
                 "decision_reason": reason, "pending_entities": ["memory:" + p for p, _, _ in decisions],
                 "review_candidate": topic, "receipt": "项目记忆待确认\n\n" + "\n\n".join(details)})
    for identifier, _, questions in decisions:
        bridge.store.set(reminder_key(project, identifier), {"topic": topic, "questions": questions})


class MemoryHousekeeping:
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="project-memory-review")
        self.inflight = None
        self.next_scan = 0.0

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)

    @staticmethod
    def review(settings, project, changes):
        return memory_review.assess(settings, project, changes, memory_review.passages(project, changes))

    def tick(self, bridge):
        settings, store = bridge.settings, bridge.store
        if not settings.memory_housekeeping_projects:
            return
        if self.inflight:
            project, changes, future = self.inflight
            if not future.done():
                return
            self.inflight = None
            try:
                results = future.result()
            except Exception:
                results = [{"kind": "unverified", "unavailable": True} for change in changes]
            for change, result in zip(changes, results):
                if result.get("unavailable"):
                    previous = store.get(memory_review.review_key(project, change), {})
                    attempts = previous.get("attempts", 0) + 1
                    result = {"kind": "unverified", "attempts": attempts, "reason": "后台核对暂不可用，稍后自动重试。",
                              "retry_at": time.time() + min(3600, 60 * 2 ** min(6, attempts - 1))}
                elif result["kind"] == "unverified":
                    result["retry_at"] = time.time() + 21600
                store.set(memory_review.review_key(project, change), result)
            self.next_scan = 0.0
        if time.monotonic() < self.next_scan:
            return
        self.next_scan = time.monotonic() + 10
        from .console import _pending_memory_ids_by_project
        projects = [p for p in settings.memory_housekeeping_projects if enabled(settings, p)]
        for project in _pending_memory_ids_by_project(settings, store, projects):
            self.scan(bridge, project)

    def scan(self, bridge, project):
        from .approval_receipts import DECISIONS
        from .shared_learning import enqueue, receipt
        from .shared_storage import _unresolved_memory_decisions, approval_list

        settings, store = bridge.settings, bridge.store
        proposals = approval_list(settings, store, project, include_shared_status=False)["proposals"]
        unresolved = _unresolved_memory_decisions(store, project)
        uncertain = {row[0] for row in store.db.execute("SELECT json_extract(payload,'$.args.id') FROM shared_writes "
                     "WHERE project=? AND state='uncertain' AND " + DECISIONS, (project,))}
        canonical = {p["duplicate_of"] for p in proposals
                     if p.get("duplicate_of") and p.get("background_review") and not p.get("operator_draft")}
        decisions = []
        busy = False
        for proposal in proposals:
            identifier = proposal["id"]
            if identifier in canonical or not proposal.get("background_review") or proposal.get("target") != "memory":
                continue
            if identifier in uncertain:
                args, status = None, {"state": "decision", "reason": "上次写入结果未能确认，请核对正式记忆和回执。", "issues": []}
            elif identifier in unresolved:
                continue
            else:
                args, status = plan(settings, store, project, proposals, proposal)
            if args:
                request_id = digest([SURFACE, project, args])
                prior = receipt(store, project, request_id)
                if prior["state"] == "unknown":
                    enqueue(store, project, {"operation": "decide", "request_id": request_id, "args": args, "surface": SURFACE},
                            settings=settings)
                    status = {"state": "queued", "reason": "已交给原生记忆队列办理。"}
                elif prior["state"] == "conflict":
                    # A competing decision or a changed document can become eligible again.
                    with store.db:
                        store.db.execute("UPDATE shared_writes SET state='queued',result=NULL WHERE id=? AND state='conflict'",
                                         (request_id,))
                    status = {"state": "queued", "reason": "重新核对当前提案和文档。"}
                else:
                    status = {"state": "deferred", "reason": "本版本的处理结果已记录，可在审批历史查看。"}
            key = status_key(project, identifier)
            tagged = {**status, "revision": proposal["revision"]}
            if status.get("state") == "decision":
                questions = sorted({digest(memory_review.change_text(proposal["operations"][i["index"]]))
                                    for i in status["issues"]}) or [digest([proposal["revision"], status["reason"]])]
                previous = store.get(reminder_key(project, identifier), {})
                if previous and set(questions).issubset(previous["questions"]):
                    tagged["topic"] = previous["topic"]
                else:
                    decisions.append((identifier, tagged, questions))
            busy |= status.get("state") in {"checking", "queued"}
            if store.get(key) != tagged:
                store.set(key, tagged)
                if status.get("state") == "deferred":
                    store.notice({"id": "memory-deferred:" + digest([project, identifier, tagged]),
                                  "kind": "memory.housekeeping.deferred", "project": project, "proposal": identifier,
                                  "message": status["reason"]})
            if status.get("state") == "checking" and self.inflight is None:
                missing = [memory_review.change_text(op) for op, f in zip(proposal["operations"],
                           findings_for(store, project, proposal["operations"])) if f is None]
                if missing:
                    self.inflight = project, missing, self.pool.submit(self.review, settings, project, missing)

        batch_key = "memory-housekeeping-wait:" + digest(project)
        started = store.get(batch_key)
        now = time.time()
        if decisions and (not busy or started is not None and now - started >= 300):
            remind(bridge, project, decisions)
            decisions = []
        if decisions and started is None:
            store.set(batch_key, now)
        elif not decisions and started is not None:
            store.set(batch_key, None)


def digest_events(store, start, end, projects=()):
    import json
    from .shared_storage import STALE_CLEANUP
    rows = store.db.execute("SELECT project,state,payload FROM shared_writes WHERE created>=? AND created<? "
                            "AND json_extract(payload,'$.source.surface') IN (?,?) ORDER BY rowid",
                            (start, end, SURFACE, STALE_CLEANUP))
    for project, state, raw in rows:
        body = json.loads(raw)
        args = body["args"]
        if body["source"]["surface"] == STALE_CLEANUP:
            if project not in projects:
                continue
            basis = ["stale"]
        else:
            basis = args["basis"]
        yield {"kind": "memory.housekeeping", "id": args["id"], "project": project, "state": state, "basis": basis,
               "references": args.get("references", [])}
