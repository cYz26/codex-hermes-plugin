"""Version-bound application claims; host tests do not establish causation."""
from __future__ import annotations

import hmac
import json
import time

from . import codex_parts, read_receipts
from .claude_hooks import EXECUTOR as CLAUDE, POST_TOOL_SUCCESS, SHELL_FAILURE_EXIT, has_test_result
from .normalize import _execution_result
from .store import digest, dumps
from .workflow import MODE, action

_REF_PREFIX = "native-v1."


def _native_reference(store, row, project):
    """Bind a copyable reference to the signed bytes AND this exact host read."""
    event = json.loads(row["payload"])
    response = event.get("tool_response") if isinstance(event, dict) else None
    delivered = response.get("structuredContent") if isinstance(response, dict) else None
    if (not isinstance(delivered, dict) or event.get("bridge_project") != project
            or event.get("tool_name") != "native_skill_file_read"
            or delivered.get("delivery_mode") != "native_projection"):
        raise PermissionError("Not a projected skill delivery for this project")
    token = delivered.get("delivery_token")
    signed = read_receipts.verify(store.root, token, project)
    if any(delivered.get(k) != signed[k] for k in ("name", "version", "file_path")):
        raise PermissionError("Projected skill metadata does not match the signed read")
    source = [event.get(k) for k in ("session_id", "turn_id", "tool_use_id")]
    if not all(isinstance(v, str) and v for v in source):
        raise PermissionError("Missing native skill delivery event identity")
    # Sign the existing immutable outbox event, excluding its mutable processing state.
    payload = dumps([_REF_PREFIX, row["id"], event]).encode()
    tag = hmac.digest(read_receipts.key(store.root), payload, "sha256")[:16].hex()
    info = {**signed, "source_event": source, "read_coverage": delivered.get("read_coverage")}
    return _REF_PREFIX + row["id"] + "." + tag, token, info


def _delivery_references(store, project, chat, turn):
    """Only the scoped feedback endpoint exposes references, including reads awaiting worker ingestion."""
    refs = []
    for row in store.db.execute("""
        SELECT id,payload FROM delivery_events WHERE json_extract(payload,'$.bridge_project')=?
        AND json_extract(payload,'$.session_id')=? AND json_extract(payload,'$.turn_id')=?
        AND json_extract(payload,'$.tool_name')='native_skill_file_read' ORDER BY rowid DESC LIMIT 100
    """, (project, chat, turn)):
        try:
            ref, _, info = _native_reference(store, row, project)
        except (KeyError, TypeError, ValueError, OSError):
            # Expired or invalid outbox rows cannot authorize feedback.
            continue
        refs.append({"delivery_token": ref, "name": info["name"], "version": info["version"],
                     "file_path": info["file_path"], "read_coverage": info["read_coverage"],
                     "source_event": {"chat": chat, "turn": turn, "tool_call": info["source_event"][2]}})
    return refs


def _resolve_reference(store, ref, project):
    identifier = ref[len(_REF_PREFIX):].partition(".")[0]
    row = store.db.execute("SELECT id,payload FROM delivery_events WHERE id=?", (identifier,)).fetchone()
    if row and ref.isascii():
        expected, token, info = _native_reference(store, row, project)
        if hmac.compare_digest(expected, ref):
            return token, info
    raise PermissionError("Invalid native skill delivery reference")


def _delivery(store, token, project):
    issued = store.get("issued-delivery:" + token)
    if issued and issued.get("project") == project:
        if token.startswith(read_receipts.PREFIX):
            read_receipts.verify(store.root, token, project)
        return issued
    # The hook can have confirmed a load while the native owner is in a review.
    # The signed outbox receipt is already enough to identify the delivered bytes.
    if not token.startswith(read_receipts.PREFIX):
        return None
    row = store.db.execute("""
        SELECT payload FROM delivery_events WHERE json_extract(payload,'$.bridge_project')=?
        AND json_extract(payload,'$.tool_response.structuredContent.delivery_token')=?
        ORDER BY rowid LIMIT 1
    """, (project, token)).fetchone()
    if not row:
        return None
    event = json.loads(row[0])
    signed = read_receipts.verify(store.root, token, project)
    delivered = event["tool_response"]["structuredContent"]
    if any(delivered.get(key) != signed[key] for key in ("name", "version")):
        return None
    return {**signed, "source_event": [event["session_id"], event["turn_id"], event["tool_use_id"]]}


def _is_test(tool):
    arguments = tool.get("arguments")
    if isinstance(arguments, dict) and (arguments.get("command") or arguments.get("cmd")):
        # Reclassify retained commands from before action metadata was captured.
        return action({"tool_name": tool.get("name"), "tool_input": arguments}) == "test"
    return tool.get("action") == "test"


def _test_outcome(tool, evidence_mode, executor):
    status = tool.get("status")
    is_test = tool.get("name") == "workflow_test" if evidence_mode == MODE else _is_test(tool)
    if status not in {"completed", "failed"} or not is_test:
        return None
    if executor == CLAUDE:
        return status if has_test_result(status, tool.get("status_source")) else None
    if evidence_mode == MODE:
        return status
    # A generic host completion or transport failure does not supply an exit code.
    result, unknown = _execution_result(tool.get("result"))
    if unknown or not isinstance(result, dict) or type(result.get("exit_code")) is not int:
        return None
    if result.get("interrupted") is True:
        return None
    expected = "completed" if result["exit_code"] == 0 else "failed"
    return status if status == expected else None


def _outcome_source(tool, evidence_mode):
    result, _ = _execution_result(tool.get("result"))
    if tool.get("status_source") == "host_history":
        return "host_history"
    if tool.get("status_source") == "host_transcript" or (
            isinstance(result, dict) and result.get("status_source") == "host_transcript"):
        return "host_transcript"
    if tool.get("status_source") in {"hermes_lifecycle", POST_TOOL_SUCCESS, SHELL_FAILURE_EXIT}:
        return tool["status_source"]
    return "workflow_projection" if evidence_mode == MODE else "hook_exit_code"


def test_references(store, project, chat, turn):
    """List captured test references without returning commands or output."""
    with codex_parts.snapshot(store.db):
        return _test_references(store, project, chat, turn)


def _test_references(store, project, chat, turn):
    key = digest([chat, turn])
    captured = store.db.execute("""
        SELECT json_extract(payload,'$.tool_use_id') AS tool_id
        FROM events
        WHERE json_extract(payload,'$.session_id')=? AND json_extract(payload,'$.turn_id')=?
          AND json_extract(payload,'$.bridge_project')=? AND json_extract(payload,'$.bridge_action')='test'
          AND json_extract(payload,'$.hook_event_name')='PostToolUse' AND tool_id IS NOT NULL
        GROUP BY tool_id ORDER BY MAX(rowid) DESC LIMIT 20
    """, (chat, turn, project))
    outcomes = {row[0]: {"outcome": "pending"} for row in captured}
    rows = store.db.execute("""
        SELECT tool.key, tool.value, json_extract(t.payload,'$._evidence_mode'),
          json_extract(t.payload,'$.source.executor'), json_extract(t.payload,'$._ended_by')
        FROM turns t JOIN json_each(t.payload,'$.tools') tool
        WHERE t.id=? AND json_extract(t.payload,'$.source.project')=?
    """, (key, project))
    for tool_id, raw, evidence_mode, executor, ended_by in rows:
        tool = json.loads(raw)
        codex_parts.restore_fields(store.db, key, tool, fields=("arguments",))
        recognized = tool.get("name") == "workflow_test" if evidence_mode == MODE else _is_test(tool)
        if not recognized:
            continue
        codex_parts.restore_fields(store.db, key, tool)
        outcome = _test_outcome(tool, evidence_mode, executor)
        if outcome in {"completed", "failed"}:
            outcomes[tool_id] = {"outcome": outcome, "outcome_source": _outcome_source(tool, evidence_mode)}
        elif executor == CLAUDE and ended_by:
            outcomes[tool_id] = {"outcome": "interrupted" if tool["status"] == "interrupted" else "unknown"}
        else:
            outcomes[tool_id] = {"outcome": "pending"}
    return [{"source_event": {"chat": chat, "turn": turn, "tool_call": tool_id}, **result}
            for tool_id, result in list(outcomes.items())[:20]]


def deliveries_for_turn(store, project, chat, turn, *, limit=None):
    query = """SELECT json_extract(value,'$.name'), json_extract(value,'$.version') FROM meta
        WHERE key LIKE 'issued-delivery:%' AND json_extract(value,'$.project')=?
          AND json_extract(value,'$.source_event[0]')=? AND json_extract(value,'$.source_event[1]')=?
    """
    args = (project, chat, turn)
    if limit is not None:
        query += " ORDER BY rowid DESC LIMIT ?"
        args += (limit,)
    return [{"name": name, "version": version} for name, version in store.db.execute(query, args)]


def applications_for_turn(store, project, chat, turn, *, limit=None):
    query = """SELECT payload FROM application_evidence WHERE json_extract(payload,'$.project')=?
        AND ((json_extract(payload,'$.delivery_source_event[0]')=? AND json_extract(payload,'$.delivery_source_event[1]')=?)
        OR EXISTS (SELECT 1 FROM json_each(payload,'$.events') ref WHERE
            json_extract(ref.value,'$.chat')=? AND json_extract(ref.value,'$.turn')=?))
    """
    args = (project, chat, turn, chat, turn)
    if limit is not None:
        query += " ORDER BY rowid DESC LIMIT ?"
        args += (limit,)
    return [json.loads(row[0]) for row in store.db.execute(query, args)]


def status(store, project, chat, turn=None, receipt_id=None):
    if not isinstance(chat, str) or not chat or len(chat) > 256 or (
            turn is not None and (not isinstance(turn, str) or not turn or len(turn) > 256)):
        raise ValueError("Feedback status requires a valid chat and optional turn")
    if receipt_id is not None:
        if not isinstance(receipt_id, str) or len(receipt_id) != 64:
            raise ValueError("Feedback status requires a valid receipt ID")
        row = store.db.execute("SELECT payload FROM application_evidence WHERE id=?", (receipt_id,)).fetchone()
        receipt = json.loads(row[0]) if row else {}
        sources = [receipt.get("delivery_source_event") or []]
        sources.extend([item["chat"], item["turn"]] for item in receipt.get("events", []))
        if receipt.get("project") != project or not any(
                source and source[0] == chat and (turn is None or source[1] == turn) for source in sources):
            return {"state": "receipt_unavailable"}
        return {"state": "available", "receipt": receipt}
    if turn is None:
        row = store.db.execute("""
            SELECT json_extract(payload,'$.turn_id') FROM events
            WHERE json_extract(payload,'$.session_id')=? AND json_extract(payload,'$.bridge_project')=?
              AND json_extract(payload,'$.turn_id') IS NOT NULL
            GROUP BY json_extract(payload,'$.turn_id') ORDER BY MIN(rowid) DESC LIMIT 1
        """, (chat, project)).fetchone()
        turn = row[0] if row else None
    if turn is None:
        return {"state": "awaiting_capture", "chat": chat, "test_references": [], "delivery_references": [],
                "applications": []}
    row = store.db.execute("""
        SELECT json_extract(payload,'$.status') FROM turns WHERE id=? AND json_extract(payload,'$.source.project')=?
    """, (digest([chat, turn]), project)).fetchone()
    applications = applications_for_turn(store, project, chat, turn, limit=5)
    fields = ("id", "name", "version", "requested", "application", "validation", "effectiveness",
              "validation_reason", "superseded_by")
    return {"state": row[0] if row else "awaiting_ingestion", "chat": chat, "turn": turn,
            "test_references": test_references(store, project, chat, turn),
            "deliveries": deliveries_for_turn(store, project, chat, turn, limit=10),
            "delivery_references": _delivery_references(store, project, chat, turn),
            "applications": [{key: item[key] for key in fields if key in item} for item in applications]}


def record(store, token, project, stage, events):
    if not isinstance(token, str) or not token or len(token) > 4096:
        raise ValueError("Invalid skill delivery receipt")
    native_reference = token.startswith(_REF_PREFIX)
    if native_reference:
        # Canonicalize to the existing signed token so replays have one application receipt.
        token, issued = _resolve_reference(store, token, project)
    else:
        issued = _delivery(store, token, project)
    if not issued:
        raise PermissionError("Application evidence requires a delivery in this project")
    if stage not in {"applied","verified","failed"} or not isinstance(events, list) or len(events) > 20:
        raise ValueError("Invalid application evidence")
    for event in events:
        if not isinstance(event, dict) or set(event) != {"chat","turn","tool_call"} or any(
                not isinstance(v, str) or not v or len(v) > 256 for v in event.values()):
            raise ValueError("Use host event references, not task text")
        if native_reference and [event["chat"], event["turn"]] != issued["source_event"][:2]:
            raise PermissionError("Native feedback references require tests from the delivery turn")
    delivered_chat = (issued.get("source_event") or [None])[0]
    if str(delivered_chat).startswith("hermes:") and any(event["chat"] != delivered_chat for event in events):
        raise PermissionError("Native verification must use the session that received the skill")
    identity = digest([token, stage, events])
    value = {"id":identity, "name":issued["name"], "version":issued["version"], "project":project,
             "requested":stage, "events":events, "application":"self_reported",
             "delivery_source_event":issued.get("source_event"),
             "validation":"pending" if stage != "applied" else "not_supplied", "effectiveness":"not_inferred"}
    with store.db:
        store.db.execute("INSERT OR IGNORE INTO application_evidence VALUES (?,?,?)", (identity,dumps(value),time.time()))
    reconcile(store, identifier=identity)
    return json.loads(store.db.execute("SELECT payload FROM application_evidence WHERE id=?", (identity,)).fetchone()[0])


def _test_evidence(store, project, event):
    key = digest([event["chat"], event["turn"]])
    with codex_parts.snapshot(store.db):
        row = store.db.execute("SELECT payload FROM turns WHERE id=?", (key,)).fetchone()
        if not row:
            return "awaiting_ingestion", None
        data = json.loads(row[0])
        if data["source"]["project"] != project:
            return "reference_outside_project", None
        if data.get("status") == "retired":
            return "evidence_retired", None
        tool = data["tools"].get(event["tool_call"])
        if tool:
            codex_parts.restore_fields(store.db, key, tool)
    executor = data["source"].get("executor")
    if tool and (outcome := _test_outcome(tool, data.get("_evidence_mode"), executor)) in {"completed", "failed"}:
        return outcome, _outcome_source(tool, data.get("_evidence_mode"))
    if store.db.execute("""
        SELECT 1 FROM events WHERE json_extract(payload,'$.session_id')=?
          AND json_extract(payload,'$.turn_id')=? AND json_extract(payload,'$.bridge_project')=?
          AND json_extract(payload,'$.tool_use_id')=? AND delivered IS NULL LIMIT 1
    """, (event["chat"], event["turn"], project, event["tool_call"])).fetchone():
        return "awaiting_ingestion", None
    ended_by = data.get("_ended_by")
    if not (executor == CLAUDE and ended_by):
        if tool and tool.get("status") == "running":
            return "awaiting_host_completion", None
        if ended_by not in {"Stop", "Interrupt"} and data.get("status") not in {"completed", "interrupted"}:
            return "awaiting_host_completion", None
    if not tool:
        return "reference_not_found", None
    if not (_is_test(tool) or data.get("_evidence_mode") == MODE and tool.get("name") == "workflow_test"):
        return "reference_is_not_a_test", None
    return "exit_status_unavailable", None


def _correction(store, row, value):
    delivery = value.get("delivery_source_event")
    reasons = set(value.get("validation_reasons", []))
    if not delivery or not reasons or reasons - {"reference_not_found", "reference_is_not_a_test"}:
        return None
    affected_turns = {(event["chat"], event["turn"]) for event in value["events"]}
    for replacement, raw in store.db.execute("""
        SELECT id, payload FROM application_evidence WHERE rowid>?
          AND json_extract(payload,'$.delivery_source_event')=? AND json_extract(payload,'$.requested')=?
          AND json_extract(payload,'$.project')=? AND json_extract(payload,'$.version')=?
          AND json_extract(payload,'$.validation') IN ('host_test_passed','host_test_failed')
        ORDER BY rowid DESC
    """, (row["rowid"], dumps(delivery), value["requested"], value["project"], value["version"])):
        events = json.loads(raw)["events"]
        if {(event["chat"], event["turn"]) for event in events} == affected_turns:
            return replacement
    return None


def _retire_automatic_holds(store):
    if getattr(store, "_legacy_holds_reconciled", False):
        return
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        inferred = store.db.execute("""
            SELECT w.name, w.version, w.evidence
            FROM withheld_versions w JOIN application_evidence a ON a.id=w.evidence
            WHERE json_extract(a.payload,'$.application')='host_observed'
        """).fetchall()
        for name, version, evidence in inferred:
            explicit = store.db.execute("""
                SELECT id FROM application_evidence
                WHERE json_extract(payload,'$.name')=? AND json_extract(payload,'$.version')=?
                  AND json_extract(payload,'$.application')='self_reported'
                  AND json_extract(payload,'$.validation')='host_test_failed'
                  AND json_array_length(payload,'$.test_outcomes')>0
                ORDER BY rowid DESC LIMIT 1
            """, (name, version)).fetchone()
            if explicit:
                store.db.execute("UPDATE withheld_versions SET evidence=? WHERE name=? AND version=? AND evidence=?",
                                 (explicit[0], name, version, evidence))
            else:
                store.db.execute("DELETE FROM withheld_versions WHERE name=? AND version=? AND evidence=?",
                                 (name, version, evidence))
    # Keep historical receipts available for audit. Repeat on process startup
    # in case the worker ran an older release between activations.
    store._legacy_holds_reconciled = True


def reconcile(store, *, identifier=None):
    if identifier is None:
        _retire_automatic_holds(store)
    pending = "SELECT rowid,id,payload FROM application_evidence WHERE json_extract(payload,'$.validation')='pending'"
    if identifier is None:
        cursor = store.get("application-feedback-cursor", 0)
        rows = store.db.execute(pending + " AND rowid>? ORDER BY rowid LIMIT 100", (cursor,)).fetchall()
    else:
        rows = store.db.execute(pending + " AND id=?", (identifier,)).fetchall()
    for row in rows:
        value = json.loads(row["payload"])
        evidence = [_test_evidence(store, value["project"], event) for event in value["events"]]
        outcomes = [outcome for outcome, _ in evidence]
        unresolved = [outcome for outcome in outcomes if outcome not in {"completed", "failed"}]
        if unresolved or not outcomes:
            value["validation_reason"] = unresolved[0] if unresolved else "no_test_references"
            value["validation_reasons"] = sorted(set(unresolved)) or ["no_test_references"]
            if replacement := _correction(store, row, value):
                value.update(validation="superseded", superseded_by=replacement)
        else:
            value["validation"] = "host_test_passed" if all(x == "completed" for x in outcomes) else "host_test_failed"
            value["test_outcomes"] = [{"source_event": event, "outcome": outcome, "outcome_source": source}
                                      for event, (outcome, source) in zip(value["events"], evidence)]
            value.pop("validation_reason", None)
            value.pop("validation_reasons", None)
        serialized = dumps(value)
        if serialized == row["payload"]:
            continue
        with store.db:
            updated = store.db.execute("UPDATE application_evidence SET payload=? WHERE id=? "
                                       "AND payload=?", (serialized, row["id"], row["payload"]))
            if updated.rowcount and value["validation"] == "host_test_failed":
                store.db.execute("INSERT OR REPLACE INTO withheld_versions VALUES (?,?,?)",
                                 (value["name"],value["version"],row["id"]))
                from . import publication_tiers
                published = store.get("publications-v1", {}).get(value["name"], {})
                current = published.get("artifact", {}).get("version") == value["version"]
                if not current:
                    published = store.get("publication-history:" + value["name"], {}).get(value["version"], {})
                tier = published.get("check", {}).get("automatic_review", {}).get("tier")
                if (tier == 2 or (tier == 1 and current)) and published["artifact"]["version"] == value["version"]:
                    candidate = {"name": value["name"], "sources": published["sources"], "version": value["version"]}
                    publication_tiers.set_rule(store, candidate, "manual", row["id"],
                                               group="second" if tier == 2 else "local")
                for event in value["events"]:
                    store.db.execute("INSERT OR IGNORE INTO learning_signals VALUES (?,?,?,?)",
                                     (event["chat"],event["turn"],"skill_validation_failed",time.time()))
    if identifier is None and (cursor or rows):
        store.set("application-feedback-cursor", rows[-1]["rowid"] if len(rows) == 100 else 0)
