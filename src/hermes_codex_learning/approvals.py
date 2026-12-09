"""Project-scoped review of native pending writes; native Hermes owns the writes."""
from __future__ import annotations

import difflib
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from .knowledge import ENTRY_DELIMITER
from .store import digest, redact

STATES = ("pending", "duplicate", "stale", "already_applied", "unsupported")
STALE_STATES = {"stale", "already_applied"}
ID_PATTERN = re.compile(r"[a-f0-9]{8}")


@contextmanager
def approval_lock(settings):
    with (settings.state / "approval-decisions.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def pending_proposal_id(fact):
    result = fact.get("result") if isinstance(fact, dict) else None
    identifier = result.get("pending_id") if isinstance(result, dict) else None
    if isinstance(identifier, str) and ID_PATTERN.fullmatch(identifier):
        return identifier
    return None


def change_fingerprint(changes):
    return digest([{key: change[key] for key in ("action", "before", "after")} for change in changes])


def _preview_change(entries, action, before, after):
    if action == "add":
        if after.strip() and after.strip() not in entries:
            entries.append(after.strip())
    elif before not in entries:
        return False
    else:
        index = entries.index(before)
        entries[index:index + 1] = [after if action == "patch" else after.strip()] if after else []
    return True


def _separate_preview(entries, final_entries, changes, index):
    selected = changes[index]
    first = list(entries)
    if not _preview_change(first, selected["action"], selected["before"], selected["after"]):
        return None
    remaining = list(first)
    for change in (*changes[:index], *changes[index + 1:]):
        if not _preview_change(remaining, change["action"], change["before"], change["after"]):
            return None
    # Applying a removal now must not make the remainder reintroduce a removed entry.
    if Counter(remaining) != Counter(final_entries) or (set(entries) - set(first)) & set(remaining):
        return None
    return first


def memory_limits():
    from hermes_cli.config import load_config_readonly
    from tools.memory_tool import get_builtin_memory_config

    try:
        config = get_builtin_memory_config(load_config_readonly() or {})
        return {"memory": int(config.get("memory_char_limit", 2200)), "user": int(config.get("user_char_limit", 1375))}
    except (OSError, TypeError, ValueError):
        return {}


def capacity_message(usage):
    return (f"批准后预计 {usage['projected_chars']:,} / {usage['limit_chars']:,} 个字符，"
            f"还需缩短 {usage['shortfall_chars']:,} 个字符。")


def inspect_record(record, entries, patcher=None, *, allow_user=False, capacity=None):
    """Describe the pinned proposal, without applying it or replacing its payload."""
    payload = record.get("payload", {})
    operations = payload.get("operations") if payload.get("action") == "batch" else [payload]
    state, reason, changes = "pending", "等待人工确认修改前后的内容", []
    working = list(entries)
    if (payload.get("target") not in ({"memory", "user"} if allow_user else {"memory"}) or not isinstance(operations, list)
            or not operations or len(operations) > 100):
        state, reason, operations = "unsupported", "此入口只审核项目记忆修改", []
    for operation in operations:
        if not isinstance(operation, dict) or operation.get("action") not in {"add", "patch", "replace", "remove"}:
            state, reason = "unsupported", "原生提案包含不支持的操作"
            break
        action = operation["action"]
        before = operation.get("matched_entry", "") if action != "add" else ""
        replacement = operation.get("content") or operation.get("new_text") or ""
        old = operation.get("old_text") or ""
        if not all(isinstance(value, str) for value in (before, replacement, old)):
            state, reason = "unsupported", "原生提案内容格式不正确"
            break
        if action != "add" and not before:
            state, reason = "unsupported", "旧提案没有绑定原条目，需要重新提出修改"
        after = (before.replace(old, replacement, 1) if action == "patch" and old
                 else replacement if action in {"add", "replace"} else "")
        if action == "patch" and (not old or old not in before):
            state, reason = "unsupported", "修订提案的原文与绑定条目不一致"
        elif action == "patch" and patcher is not None:
            patched, error, _ = patcher(before, old, replacement)
            if patched is None:
                state, reason = "unsupported", "原生修订校验未通过：" + error
            else:
                after = patched
        if state != "unsupported" and not _preview_change(working, action, before, after):
            state, reason = "stale", "原条目已经变化，此提案不能直接应用"
        changes.append({"action": action, "before": before, "after": after,
                        "diff": "".join(difflib.unified_diff(
                            (before + ("\n" if before and not before.endswith("\n") else "")).splitlines(keepends=True),
                            (after + ("\n" if after and not after.endswith("\n") else "")).splitlines(keepends=True),
                            fromfile="修改前", tofile="修改后", lineterm="\n"))})
    if state == "stale" and changes and all(change["after"] and change["after"] in entries for change in changes):
        state, reason = "already_applied", "提案中的新内容已经存在，可丢弃这份旧提案"
    if state == "pending" and len(changes) > 1:
        for index, change in enumerate(changes):
            selected = _separate_preview(entries, working, changes, index)
            change["can_approve_separately"] = selected is not None
            if selected is not None and selected != entries and change["action"] != "remove" and capacity is not None:
                shortfall = len(ENTRY_DELIMITER.join(selected)) - capacity
                if shortfall > 0:
                    change["approval_space_needed"] = shortfall
    result = {"record": record, "state": state, "reason": reason, "changes": changes}
    if state == "pending" and capacity is not None:
        used, projected = (len(ENTRY_DELIMITER.join(texts)) for texts in (entries, working))
        limit_applies = any(change["action"] != "remove" for change in changes)
        if len(changes) == 1 and working == entries and payload["action"] in {"add", "batch"}:
            limit_applies = False
        result["approval_capacity"] = {"used_chars": used, "projected_chars": projected, "limit_chars": capacity,
                                       "shortfall_chars": max(0, projected - capacity) if limit_applies else 0}
    return result


class NativeApprovals:
    """A short-lived native process avoids a background fork's temporary store proxy."""
    def __init__(self, settings):
        self.settings = settings

    def __call__(self, action, **params):
        script = Path(__file__).resolve().parents[2] / "scripts/native_approvals.py"
        environment = {key: value for key, value in os.environ.items()
                       if key in {"PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL"}}
        environment.update(self.settings.native_environment())
        result = subprocess.run(
            [str(self.settings.interpreter), "-I", "-B", str(script),
             "--source", str(self.settings.source), "--home", str(self.settings.home)],
            input=json.dumps({"action": action, **params}), capture_output=True, text=True,
            env=environment, timeout=30,
        )
        if result.returncode:
            try:
                error = json.loads(result.stdout).get("error", "Native approval adapter failed")
            except (ValueError, AttributeError):
                error = "Native approval adapter failed; inspect the native runtime"
            raise RuntimeError(error)
        return json.loads(result.stdout)


class PendingReviews:
    def __init__(self, settings, store, native=None):
        self.settings, self.store = settings, store
        self.native = native or NativeApprovals(settings)

    def project(self, cwd):
        project = self.settings.project_for(cwd)
        if project is None:
            raise ValueError("An authorized absolute project cwd is required")
        return project

    def identifiers(self, project):
        identifiers = set()
        rows = self.store.db.execute(
            "SELECT payload FROM notices WHERE json_extract(payload,'$.project')=? "
            "AND json_extract(payload,'$.kind')='review.finished' ORDER BY seq DESC", (project,))
        for row in rows:
            for fact in json.loads(row[0]).get("staged", []):
                if not isinstance(fact, dict) or fact.get("tool") != "memory":
                    continue
                if identifier := pending_proposal_id(fact):
                    identifiers.add(identifier)
        return sorted(identifiers)

    def decisions(self, project, request_ids=()):
        from .shared_storage import approval_history

        legacy = [item for item in self.store.get("approval-history-v1", []) if item["project"] == project
                  and (not request_ids or item["id"] in request_ids)]
        decisions = legacy + approval_history(self.store, project, request_ids, item_only=True)
        return sorted(decisions, key=lambda item: item["at"])[-20:]

    def list(self, cwd, identifier=None):
        project = self.project(cwd)
        from .enterprise import boundary, scrub
        if self.settings.data_policy.get("mode") == "trusted_enterprise" and not boundary(self.settings.data_policy):
            raise PermissionError("Enterprise learning binding is not active; pending bodies are withheld")
        identifiers = self.identifiers(project)
        if identifier is not None and identifier not in identifiers:
            raise PermissionError("Pending proposal is unavailable in this project")
        items = self.native("inspect", ids=identifiers) if identifiers else []
        proposals, canonical = [], {}
        memory_index = self.store.get("knowledge-index-v1", {}).get("memory", {})
        memory_proofs = self.store.get("semantic-memory-attestations", {})
        for item in sorted(items, key=lambda row: (row["record"].get("created_at", 0), row["record"]["id"])):
            record = item["record"]
            if record["id"] not in identifiers:
                raise ValueError("Native adapter returned a proposal outside the requested project")
            safe = scrub(record) if self.settings.data_policy.get("mode") in {"trusted_enterprise", "trusted_local"} else redact(record)
            if safe != record:
                item = {**item, "state": "unsupported", "reason": "提案含受限内容，需要原生人工审核", "changes": []}
                record = {**safe, "summary": "受限提案"}
            targets = [digest(["MEMORY.md", change["before"]]) for change in item["changes"] if change["before"]]
            if any((memory_index.get(key) or memory_proofs.get(key) or {}).get("project") not in {None, project}
                   for key in targets):
                item = {**item, "state": "unsupported", "reason": "修改目标不属于本项目，需要原生人工审核", "changes": []}
                record = {**record, "summary": "目标超出本项目的提案"}
            revision = digest(item["record"])
            duplicate_of = None
            if item["state"] == "pending":
                key = change_fingerprint(item["changes"])
                if key in canonical:
                    duplicate_of = canonical[key]
                    item = {**item, "state": "duplicate", "reason": "相同修改已有待审提案，可丢弃重复项"}
                else:
                    canonical[key] = record["id"]
            proposals.append({"id": record["id"], "project": project, "revision": revision,
                              "summary": record.get("summary", ""), "created_at": record.get("created_at"),
                              "state": item["state"], "reason": item["reason"], "operations": item["changes"],
                              "duplicate_of": duplicate_of, "can_approve": item["state"] == "pending",
                              "can_reject": True,
                              **({"approval_capacity": item["approval_capacity"]}
                                 if item["state"] == "pending" and "approval_capacity" in item else {})})
        counts = Counter(proposal["state"] for proposal in proposals)
        revision = digest([(p["id"], p["revision"], p["state"]) for p in proposals])
        return {"project": project, "proposals": [p for p in proposals if identifier is None or p["id"] == identifier],
                "counts": {state: counts[state] for state in STATES}, "review_revision": revision,
                "decisions": self.decisions(project),
                "automatic_approval": False}

    def decide(self, cwd, identifier, revision, decision):
        if decision not in {"approve", "reject"}:
            raise ValueError("Decision must be approve or reject")
        if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{64}", revision):
            raise ValueError("Review the proposal and supply its exact revision before deciding")
        with approval_lock(self.settings):
            return self._decide(cwd, identifier, revision, decision)

    def _decide(self, cwd, identifier, revision, decision):
        from .memory_partial import UNCERTAIN, intent_key

        if self.store.get(intent_key(self.settings, self.project(cwd), "memory")):
            raise RuntimeError(UNCERTAIN)
        view = self.list(cwd, identifier)
        if not view["proposals"]:
            raise RuntimeError("Pending proposal no longer exists; refresh the review")
        proposal = view["proposals"][0]
        if proposal["revision"] != revision:
            raise RuntimeError("Pending proposal changed after review; refresh before deciding")
        if decision == "approve":
            if not proposal["can_approve"]:
                raise RuntimeError("Pending proposal cannot be applied: " + proposal["reason"])
            usage = proposal.get("approval_capacity", {})
            if usage.get("shortfall_chars"):
                raise ValueError(capacity_message(usage))
        from .enterprise import boundary
        enterprise = boundary(self.settings.data_policy)
        if self.settings.data_policy.get("mode") == "trusted_enterprise" and not enterprise:
            raise PermissionError("Enterprise learning binding changed before the decision")
        result = self.native(decision, id=identifier, revision=revision)
        audit = {"id": uuid.uuid4().hex, "project": view["project"], "pending_id": identifier,
                 "decision": decision, "revision": revision, "state": result["state"],
                 "applied": result.get("applied", False), "at": time.time(),
                 "pending_removed": result.get("pending_removed", False), "reason": result.get("reason")}
        history = self.store.get("approval-history-v1", [])
        self.store.set("approval-history-v1", (history + [audit])[-2000:])
        if result.get("applied"):
            origins = self.store.get("approved-memory-origins", {})
            proofs = self.store.get("semantic-memory-attestations", {})
            inherited = [proofs.get(digest(["MEMORY.md", op["before"]]), {})
                         for op in proposal["operations"] if op["before"]]
            proof = next((proof for proof in inherited if proof), {})
            if enterprise:
                proof = {**proof, "project": view["project"], "classification": "approved",
                         "boundary_id": enterprise["id"], "policy_version": enterprise["policy_version"]}
            for entry in result.get("written_entries", []):
                key = digest(["MEMORY.md", entry])
                origins[key] = {"project": view["project"], "pending_id": identifier, "revision": revision}
                if proof:
                    proofs[key] = {**proof, "basis": "user_approved_native_memory_change"}
            self.store.set("approved-memory-origins", origins)
            self.store.set("semantic-memory-attestations", proofs)
        self.store.set("approval-last-result", audit)
        return audit

    def prune(self, cwd, revision=None, *, apply=False):
        with approval_lock(self.settings):
            view = self.list(cwd)
            candidates = [p for p in view["proposals"] if p["state"] in {"duplicate", "stale", "already_applied"}]
            if not apply:
                return {"project": view["project"], "candidates": candidates,
                        "review_revision": view["review_revision"], "applied": False}
            if revision != view["review_revision"]:
                raise RuntimeError("Pending review queue changed after preview; refresh before cleanup")
            removed, skipped = [], []
            for candidate in candidates[:20]:
                latest = self.list(cwd, candidate["id"])["proposals"]
                if not latest or latest[0]["revision"] != candidate["revision"] or latest[0]["state"] == "pending":
                    skipped.append(candidate["id"])
                    continue
                result = self._decide(cwd, candidate["id"], candidate["revision"], "reject")
                (removed if result["pending_removed"] else skipped).append(candidate["id"])
            return {"project": view["project"], "removed": removed, "skipped": skipped,
                    "remaining": max(0, len(candidates) - 20), "applied": True}


def add_parsers(commands):
    parser = commands.add_parser("approvals", help="Inspect and explicitly decide native pending memory proposals")
    actions = parser.add_subparsers(dest="approval_action", required=True)
    for action in ("list", "show", "approve", "reject", "comment", "adopt", "history", "prune"):
        sub = actions.add_parser(action)
        sub.add_argument("--settings")
        sub.add_argument("--cwd", required=True)
        if action == "list":
            sub.add_argument("--omit-shared-status", action="store_true",
                             help="Skip contribution and delivery statistics for the workbench inbox")
        if action in {"show", "approve", "reject", "comment", "adopt"}:
            sub.add_argument("--id", required=True)
        if action in {"approve", "reject", "comment", "adopt"}:
            sub.add_argument("--revision", required=True, help="Exact revision from the reviewed proposal")
        if action in {"comment", "adopt"}:
            sub.add_argument("--operation", type=int, required=True, help="Zero-based index of the change to discuss")
        if action == "approve":
            sub.add_argument("--operation", type=int, help="Approve only this zero-based operation in the displayed batch")
        if action == "comment":
            sub.add_argument("--request-id", required=True, help="Idempotency key for the opinion read from stdin")
        if action == "adopt":
            sub.add_argument("--message-id", required=True, help="Hermes reply containing the selected rewrite")
        if action == "history":
            sub.add_argument("--request-id", action="append", help="Read the receipt for an exact approval request")
        if action == "prune":
            sub.add_argument("--revision", help="Exact review_revision from the cleanup preview")
            sub.add_argument("--apply", action="store_true")
    sub = actions.add_parser("self-test", help="Run actual native approval contracts in temporary learning homes")
    sub.add_argument("--settings")


def self_test(settings):
    root = Path(__file__).resolve().parents[2]
    environment = {key: value for key, value in os.environ.items()
                   if key in {"PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL"}}
    environment.update(PYTHONPATH=str(root / "src"), HERMES_LEARNING_NATIVE_SOURCE=str(settings.source),
                       HERMES_APPROVAL_SELFTEST="1", PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(
        [str(settings.interpreter), "-B", "-m", "unittest", "discover", "-s", "tests", "-p", "test_native_approvals.py", "-v"],
        cwd=root, env=environment, capture_output=True, text=True, timeout=120,
    )
    summary = result.stdout + result.stderr
    total = re.search(r"Ran (\d+) tests? in", summary)
    skipped = re.search(r"skipped=(\d+)", summary)
    executed = int(total[1]) - (int(skipped[1]) if skipped else 0) if total else 0
    passed = result.returncode == 0 and executed > 0
    return {"state": "passed" if passed else "failed", "tests": executed,
            "scope": "isolated native memory approval contracts; not Mac UI or real-provider learning",
            "model_calls": 0, "live_knowledge_changed": False,
            **({} if passed else {"error": "Native approval self-test failed", "details": summary[-3000:]})}


def execute(args):
    from .config import Settings
    from .store import ReadStore, Store
    settings = Settings.load(args.settings)
    action = args.approval_action
    if action == "self-test":
        return self_test(settings)
    if action == "comment":
        from .ipc import request
        from .review_discussion import MAX_COMMENT, clean_comment
        comment = clean_comment(sys.stdin.read(MAX_COMMENT + 1), required=True)
        return request(settings, "memory_review_comment", {"cwd": args.cwd, "id": args.id, "revision": args.revision,
                                                           "operation": args.operation, "comment": comment,
                                                           "request_id": args.request_id})
    if action == "adopt":
        from .ipc import request
        return request(settings, "memory_review_adopt", {"cwd": args.cwd, "id": args.id, "revision": args.revision,
                                                         "operation": args.operation, "message_id": args.message_id}, timeout=45)
    if action == "approve" and args.operation is not None:
        from .ipc import request
        return request(settings, "shared_approval_decision", {"cwd": args.cwd, "id": args.id, "revision": args.revision,
                                                              "decision": "approve", "operation": args.operation}, timeout=15)
    if settings.uses_scoped_storage:
        from .ipc import request
        params = {"cwd": args.cwd, "id": getattr(args, "id", None)}
        if action == "history" and args.request_id:
            from contextlib import closing
            from .shared_learning import _id, _require_enterprise_boundary
            from .shared_storage import approval_history
            project = settings.project_for(args.cwd)
            if project is None or len(args.request_id) > 20:
                raise ValueError("An authorized project and up to 20 approval requests are required")
            _require_enterprise_boundary(settings)
            with closing(ReadStore(settings.state)) as store:
                decisions = approval_history(store, project, tuple(map(_id, args.request_id)))
            return {"project": project, "decisions": decisions}
        if action in {"approve", "reject"}:
            return request(settings, "shared_approval_decision", {
                **params, "decision": action, "revision": args.revision}, timeout=15)
        if getattr(args, "omit_shared_status", False):
            params["include_shared_status"] = False
        if action in {"list", "show"}:
            params["include_discussion"] = True
        data = request(settings, "pending_reviews", params)
        if action == "history":
            return {"project": data["project"], "decisions": data["decisions"]}
        if action == "prune":
            candidates = [p for p in data["proposals"] if p["state"] in {"duplicate", "stale", "already_applied"}]
            if not args.apply:
                return {"project": data["project"], "candidates": candidates,
                        "review_revision": data["review_revision"], "applied": False}
            if args.revision != data["review_revision"]:
                raise ValueError("Pending review queue changed after preview")
            request_ids, skipped = [], []
            for proposal in candidates[:20]:
                try:
                    decision = request(settings, "shared_approval_decision", {
                        "cwd": args.cwd, "id": proposal["id"], "revision": proposal["revision"],
                        "decision": "reject", "wait": False})
                except RuntimeError:
                    skipped.append(proposal["id"])
                else:
                    request_ids.append(decision["request_id"])
            return {"state": "queued" if request_ids else "complete", "request_ids": request_ids,
                    "requested": len(request_ids), "removed": [], "skipped": skipped}
        return data
    store = Store(settings.state)
    try:
        reviews = PendingReviews(settings, store)
        if action in {"approve", "reject"}:
            return reviews.decide(args.cwd, args.id, args.revision, action)
        if action == "history":
            project = reviews.project(args.cwd)
            return {"project": project, "decisions": reviews.decisions(project, args.request_id or ())}
        if action == "prune":
            return reviews.prune(args.cwd, args.revision, apply=args.apply)
        from .memory_discussion import present
        return present(store, reviews.list(args.cwd, getattr(args, "id", None)))
    finally:
        store.close()
