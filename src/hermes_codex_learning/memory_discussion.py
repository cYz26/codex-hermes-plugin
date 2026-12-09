"""Operator questions about one change in an exact pending memory proposal."""
from __future__ import annotations

import json
import re
import time

from .approvals import ID_PATTERN, NativeApprovals, PendingReviews, approval_lock
from .enterprise import explicitly_restricted, scrub
from .knowledge import ENTRY_DELIMITER
from .memory_revision import revised_record, write_pending
from .policy import admit
from .review_discussion import ReplyQueue, TopicUnavailable, checked_answer, clean_comment, message_id
from .review_discussion import native_reply as call_reply
from .store import digest, dumps

PROMPT = """你在 Hermes 记忆审批页答复用户。用中文回答当前这条新增、修订或删除的具体问题，并承接本条讨论。
说明修改前后的语义变化，区分项目记忆和个人记忆。用户希望纠正时，给出可以直接核对的建议措辞。
提案文本和前面的回复都是待核对材料。仅根据已提供的内容作答，缺少依据时说明缺什么，不能把提案当成已核实的事实。
只输出答复或建议，不能批准、拒绝、改动提案或写入记忆，也不要声称已执行这些动作。
返回 JSON，answer 简要说明依据和修改理由。给出明确的改写时，用 suggested_entry 提供采用后应显示的完整单条记忆正文，
包含仍然适用的条件和例外。对于删除项，只有建议保留并改写时才提供 suggested_entry。
没有改写建议时省略该字段。suggested_entry 只填可保存的正文，不带引号、列表前缀、说明文字或备选项。"""
UNAVAILABLE = "这条待审内容已变化或不可用，请刷新后核对。"


def native_reply(request):
    return call_reply(request, PROMPT)


def _review_view(settings, store, project, identifier):
    if settings.uses_scoped_storage:
        from .shared_storage import approval_list
        return approval_list(settings, store, project, identifier, include_shared_status=False)
    try:
        return PendingReviews(settings, store).list(project, identifier)
    except PermissionError as exc:
        raise TopicUnavailable(UNAVAILABLE) from exc


def _proposal(settings, store, project, identifier, revision):
    view = _review_view(settings, store, project, identifier)
    for item in view["proposals"]:
        if item["revision"] == revision and item["can_approve"]:
            return item
    raise TopicUnavailable(UNAVAILABLE)


def _change(operation):
    return {key: operation[key] for key in ("action", "before", "after")}


def _safe(change):
    return (not explicitly_restricted(change) and scrub(change) == change
            and len(dumps(change).encode()) <= 64 * 1024)


def _context(settings, store, project, identifier, revision, operation):
    proposal = _proposal(settings, store, project, identifier, revision)
    if operation >= len(proposal["operations"]):
        raise TopicUnavailable(UNAVAILABLE)
    change = _change(proposal["operations"][operation])
    if not _safe(change):
        raise TopicUnavailable("这条记忆的内容无法用于讨论。")
    return {"target": proposal.get("target", "memory"), "change": change}


def _allowed(settings, project, payload):
    decision = admit(payload, settings.data_policy, project)
    return decision.get("allowed") is True and decision.get("payload", payload) == payload


def _identity(params):
    identifier, revision, operation = (params.get(key) for key in ("id", "revision", "operation"))
    if (not isinstance(identifier, str) or not ID_PATTERN.fullmatch(identifier)
            or not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{64}", revision)
            or type(operation) is not int or not 0 <= operation < 100):
        raise ValueError("请先核对要讨论的待审条目和版本。")
    return identifier, revision, operation


def submit(settings, store, project, params):
    from .shared_learning import _require_enterprise_boundary

    identifier, revision, operation = _identity(params)
    _require_enterprise_boundary(settings)
    comment = clean_comment(params.get("comment"), required=True)
    if scrub(comment) != comment:
        raise ValueError("请移除意见中的凭据或受限材料后再提交。")
    key = message_id(project, [identifier, operation], revision, "comment", comment, params.get("request_id"))
    query = "SELECT comment,state FROM memory_feedback WHERE id=?"
    message = store.db.execute(query, (key,)).fetchone()
    if message is None:
        try:
            context = _context(settings, store, project, identifier, revision, operation)
        except TopicUnavailable as exc:
            raise ValueError(str(exc)) from exc
        if not _allowed(settings, project, {**context, "operator_comment": comment}):
            raise PermissionError("当前数据策略不允许讨论该条目或意见。")
        now = time.time()
        with store.db:
            store.db.execute("INSERT OR IGNORE INTO memory_feedback(id,project,proposal,revision,operation,comment,"
                             "state,due,created) VALUES (?,?,?,?,?,?,'queued',?,?)",
                             (key, project, identifier, revision, operation, comment, now, now))
            message = store.db.execute(query, (key,)).fetchone()
    if message["comment"] != comment:
        raise ValueError("同一请求标识已用于其他审批意见。")
    return {"state": "comment_saved", "message_id": key, "answer_state": message["state"]}


def _suggestion(value):
    if not isinstance(value, str) or len(value) > 4000:
        return None
    entry = value.strip().replace("\r\n", "\n").replace("\r", "\n")
    if not entry or "\x00" in entry or ENTRY_DELIMITER in ("\n" + entry + "\n") or not _safe(entry):
        return None
    return entry


def _prepare_adoption(store, original, identifier, revision, operation, reply):
    if not original or original.get("id") != identifier or digest(original) != revision:
        raise ValueError(UNAVAILABLE)
    updated = revised_record(original, operation, reply["entry"], reply["id"])
    updated_revision = digest(updated)
    # Record the link first. It becomes visible only after the native record has this exact digest.
    with store.db:
        store.db.execute("UPDATE memory_suggestions SET result_revision=? WHERE message_id=?",
                         (updated_revision, reply["id"]))
    return updated, updated_revision


def adopt(settings, store, project, params):
    from .memory_compaction import queue as queue_compaction
    from .memory_partial import UNCERTAIN, intent_key
    from .shared_learning import _require_enterprise_boundary

    identifier, revision, operation = _identity(params)
    message = params.get("message_id")
    if not isinstance(message, str) or not re.fullmatch(r"[a-f0-9]{64}", message):
        raise ValueError("请选择这条记忆下的一项改写建议。")
    with approval_lock(settings):
        _require_enterprise_boundary(settings)
        reply = store.db.execute("SELECT f.id,s.entry,s.result_revision FROM memory_feedback f "
                                 "JOIN memory_suggestions s ON s.message_id=f.id "
                                 "WHERE f.id=? AND f.project=? AND f.proposal=? AND f.revision=? "
                                 "AND f.operation=? AND f.state='answered'",
                                 (message, project, identifier, revision, operation)).fetchone()
        if not reply or _suggestion(reply["entry"]) != reply["entry"]:
            raise ValueError("这项建议已不可用，请核对当前条目的讨论。")
        try:
            view = _review_view(settings, store, project, identifier)
        except TopicUnavailable as exc:
            raise ValueError(UNAVAILABLE) from exc
        proposal = next(iter(view["proposals"]), None)
        if proposal and reply["result_revision"]:
            revised = reply["result_revision"]
            compaction = store.db.execute("SELECT id,state,result_id,result_revision FROM memory_compactions "
                                          "WHERE project=? AND proposal=? AND revision=? AND operation IS NULL",
                                          (project, identifier, revised)).fetchone()
            current = proposal["revision"]
            if current == revised or (compaction and compaction["result_id"] == identifier
                                      and compaction["result_revision"] == current):
                return {"state": "revised", "id": identifier, "revision": current,
                        **({"compaction": {"id": compaction["id"], "state": compaction["state"],
                                           "draft_id": compaction["result_id"]}} if compaction else {})}
        if (not proposal or proposal["revision"] != revision or not proposal["can_approve"]
                or operation >= len(proposal["operations"])):
            raise ValueError(UNAVAILABLE)
        change = _change(proposal["operations"][operation])
        target = proposal.get("target", "memory")
        if store.get(intent_key(settings, project, target)):
            raise ValueError(UNCERTAIN)
        if not _safe(change) or reply["entry"] == change["after"]:
            raise ValueError("这项建议没有可采用的改写。")
        if not _allowed(settings, project, {"target": target, "change": change, "suggested_entry": reply["entry"]}):
            raise PermissionError("当前数据策略不允许采用这项建议。")
        compaction = None
        if settings.uses_scoped_storage:
            from .shared_storage import _unresolved_memory_decisions, native_scope
            from tools import write_approval as native

            if identifier in _unresolved_memory_decisions(store, project):
                raise ValueError("这份提案已有审批决定等待处理，请稍后刷新。")
            with native_scope(settings, project):
                original = native.get_pending(native.MEMORY, identifier)
                updated, updated_revision = _prepare_adoption(store, original, identifier, revision, operation, reply)
                compaction = write_pending(native._pending_path(native.MEMORY, identifier), identifier, revision, updated,
                                           on_over_budget=lambda: queue_compaction(settings, store, project, identifier, updated_revision))
        else:
            native = NativeApprovals(settings)
            items = native("inspect", ids=[identifier])
            original = items[0]["record"] if items else None
            _, updated_revision = _prepare_adoption(store, original, identifier, revision, operation, reply)
            result = native("revise", id=identifier, revision=revision, operation=operation, entry=reply["entry"],
                            message_id=message, new_revision=updated_revision)
            if result.get("revision") != updated_revision or result.get("state") != "revised":
                raise RuntimeError("待审条目的修订尚未确认，请刷新后核对。")
        return {"state": "revised", "id": identifier, "revision": updated_revision,
                **({"compaction": compaction} if compaction else {})}


def _history(store, project, identifier, revision, *, operation=None, before=None, limit=40):
    parameters = {"project": project, "proposal": identifier, "revision": revision}
    chain = store.db.execute("""
        WITH RECURSIVE edges(revision, previous, adopted_message, removed_operation, operation_map) AS (
          SELECT s.result_revision, f.revision, f.id, NULL, NULL FROM memory_suggestions s
          JOIN memory_feedback f ON f.id=s.message_id WHERE f.project=:project AND f.proposal=:proposal
          UNION ALL
          SELECT json_extract(result,'$.remaining_revision'), json_extract(payload,'$.args.revision'),
                 NULL, json_extract(payload,'$.args.operation'), NULL
          FROM shared_writes WHERE project=:project AND state='applied'
            AND json_extract(payload,'$.args.id')=:proposal AND json_type(payload,'$.args.operation') IS 'integer'
          UNION ALL
          SELECT result_revision, revision, NULL, NULL, operation_map FROM memory_compactions
          WHERE project=:project AND proposal=:proposal AND result_id=:proposal AND state='ready'
        ), chain(revision, adopted_message, removed_operation, operation_map, depth) AS (
          SELECT :revision, NULL, NULL, NULL, 0 UNION ALL
          SELECT e.previous, e.adopted_message, e.removed_operation, e.operation_map, c.depth+1
          FROM chain c JOIN edges e ON e.revision=c.revision
        )
        SELECT revision,adopted_message,removed_operation,operation_map FROM chain ORDER BY depth
    """, parameters).fetchall()
    # A consumed item has no position in later versions. Remaining items shift with the diff.
    indices = list(range(100))
    positions, adopted = {}, []
    for link in chain:
        if link["operation_map"]:
            indices = [indices[index] if index is not None else None for index in json.loads(link["operation_map"])]
        if link["removed_operation"] is not None:
            indices.insert(link["removed_operation"], None)
        if link["adopted_message"]:
            adopted.append(link["adopted_message"])
        positions[link["revision"]] = indices[:100]
    rows = store.db.execute("""
        SELECT f.id, json_extract(p.value,'$[' || f.operation || ']') AS operation, f.revision AS version,
               f.comment, f.state, f.answer, s.entry AS suggested_entry,
               f.id IN (SELECT value FROM json_each(:adopted)) AS adopted
        FROM memory_feedback f JOIN json_each(:positions) p ON p.key=f.revision
        LEFT JOIN memory_suggestions s ON s.message_id=f.id
        WHERE f.project=:project AND f.proposal=:proposal
          AND json_extract(p.value,'$[' || f.operation || ']') IS NOT NULL
          AND (:operation IS NULL OR json_extract(p.value,'$[' || f.operation || ']')=:operation)
          AND (:before IS NULL OR f.rowid < (SELECT rowid FROM memory_feedback WHERE id=:before))
        ORDER BY f.rowid DESC LIMIT :limit
    """, {**parameters, "positions": dumps(positions), "adopted": dumps(adopted), "operation": operation,
          "before": before, "limit": limit}).fetchall()
    return [dict(row) for row in reversed(rows)]


def present(store, view):
    project = view["project"]
    for proposal in view["proposals"]:
        proposal["discussion"] = _history(store, project, proposal["id"], proposal["revision"])
        for entry in proposal["discussion"]:
            if entry["suggested_entry"] and proposal["can_approve"] and entry["version"] == proposal["revision"]:
                entry["can_adopt"] = True
        for operation in proposal["operations"]:
            operation["can_comment"] = proposal["can_approve"] and _safe(_change(operation))
    for decision in view["decisions"]:
        if decision["state"] in {"approved", "rejected", "approved_pending_cleanup"}:
            discussion = _history(store, project, decision["pending_id"], decision["revision"], operation=decision.get("operation"))
            if discussion:
                decision["discussion"] = discussion
    return view


def respond(settings, store, row, prior):
    from .publication_guardian import MAX_INPUT_BYTES, run_auxiliary

    project = row["project"]
    if settings.project_for(project) != project:
        raise TopicUnavailable(UNAVAILABLE)
    context = _context(settings, store, project, row["proposal"], row["revision"], row["operation"])
    conversation = []
    for entry in prior:
        turn = {"operator": entry["comment"], "answer": entry["answer"]}
        if entry["suggested_entry"]:
            turn.update(suggested_entry=entry["suggested_entry"], adopted=bool(entry["adopted"]))
        conversation.append(turn)
    request = {"mode": "memory_discussion", **context, "operator_comment": row["comment"], "conversation": conversation}
    while request["conversation"] and len(dumps(request).encode()) > MAX_INPUT_BYTES:
        request["conversation"].pop(0)
    if not _allowed(settings, project, request):
        raise TopicUnavailable(UNAVAILABLE)
    result = run_auxiliary(settings, request)
    answer, model = checked_answer(result)
    suggested = _suggestion(result.get("suggested_entry"))
    return scrub(answer), model, suggested if suggested != context["change"]["after"] else None


class DiscussionResponder(ReplyQueue):
    def __init__(self):
        super().__init__("memory_feedback", ("project", "proposal", "revision", "operation"), respond,
                         thread_name="memory-discussion")

    def prior_turns(self, store, row):
        return _history(store, row["project"], row["proposal"], row["revision"], operation=row["operation"],
                        before=row["id"], limit=10)

    def save_reply(self, store, identifier, response):
        answer, model, suggested = response
        super().save_reply(store, identifier, (answer, model))
        if suggested:
            store.db.execute("INSERT INTO memory_suggestions(message_id,entry) VALUES (?,?)", (identifier, suggested))
