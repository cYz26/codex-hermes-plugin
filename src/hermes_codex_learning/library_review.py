"""Weekly, version-bound review of the personal learning library, owned by the bridge worker."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import os
import time
import threading

from . import approval_receipts, native_reads, routing_audit, shared_learning, shared_storage
from .store import atomic_json, atomic_text, digest

STATE = "weekly-library-review-v1"
WEEK = 7 * 86400
EXECUTOR = "Weekly library review"
PENDING = {"queued", "applying"}
ROUTING_VERSION = digest([2, routing_audit.PROMPT, routing_audit.CHECK_PROMPT])


def enabled(settings):
    return bool(settings.weekly_library_review and settings.uses_scoped_storage and settings.checked_publication
                and settings.capture_scope == "global" and not settings.data_policy)


def projects(bridge):
    store = bridge.store
    known = {str(bridge.settings.project)}
    for row in store.db.execute("SELECT json_extract(value,'$.project') FROM meta WHERE key LIKE 'scope:%' "
                                "UNION SELECT DISTINCT project FROM shared_writes"):
        if row[0]:
            known.add(row[0])
    for item in store.get("knowledge-index-v1", {}).get("skills", {}).values():
        known.update(item.get("projects", []))
    return sorted(known)


def inventory(bridge):
    store, settings = bridge.store, bridge.settings
    cache, pubs = store.get("artifact-read-cache", {}), store.get("publications-v1", {})
    index = store.get("knowledge-index-v1", {}).get("skills", {})
    snapshot = json.loads((settings.state / "context.json").read_text())
    jobs = []
    for name in sorted(set(cache) | set(pubs) | {s["name"] for s in snapshot["skills"]}):
        pub, work = pubs.get(name), cache.get(name)
        origins = index.get(name, {}).get("projects", [])
        if pub:
            a = pub["artifact"]
            jobs.append(dict(kind="published skill", name=name, version=a["version"], origins=pub["sources"],
                             files=a["files"], state="scan"))
        if work and pub and (work["artifact"]["version"], origins) == (pub["artifact"]["version"], pub["sources"]):
            continue
        a = (work or {}).get("artifact", {})
        front = (a.get("content") or "").split("---", 2)
        candidate = len(front) == 3 and "learning_scope: global_candidate" in front[1].splitlines()
        kind = ("sharing candidate" if candidate else "project skill") if origins else "reference package"
        jobs.append(dict(kind=kind, name=name, version=a.get("version"), origins=origins, files=a.get("files", {}),
                         state="scan" if a else "needs_review", **({} if a else {"reason": "snapshot_missing"})))
    scoped = {shared_storage.scope_id(p): p for p in projects(bridge)}
    user_origins = preference_origins(store)
    root = settings.home / "shared-knowledge"
    for path in sorted(root.glob("*/memories/*.md")):
        scope = path.parent.parent.name
        personal = (scope, path.name) == ("personal", "USER.md")
        if not personal and path.name != "MEMORY.md":
            continue
        project = scoped.get(scope)
        job = dict(kind="user memory" if personal else "project memory", name=path.name,
                   origins=[project] if project else [], state="scan", files={})
        if not personal and (not project or settings.project_for(project) != project):
            job.update(state="needs_review", reason="unknown_memory_source", scope_id=scope)
        else:
            values = memory_docs(bridge, job)
            if personal:
                for key, entry in values.items():
                    jobs.append({**job, "origins": sorted(user_origins.get(entry, set())), "entry": key,
                                 "version": digest({key: entry}), "files": {key: routing_audit.checksum(entry)}})
                continue
            job.update(version=digest(values), files={p: routing_audit.checksum(s) for p, s in values.items()})
        jobs.append(job)
    return jobs


def preference_origins(store):
    """Only a recorded proposal for this exact existing entry provides a source, never its vocabulary."""
    found = {}
    for project, payload in store.db.execute(
            "SELECT project,payload FROM shared_writes WHERE project IS NOT NULL AND state IN ('applied','pending_review') "
            "AND json_extract(payload,'$.operation')='memory' AND json_extract(payload,'$.args.target')='user'"):
        args = json.loads(payload)["args"]
        for op in args.get("operations") or [args]:
            if op.get("action") == "add" and op.get("content"):
                found.setdefault(op["content"], set()).add(project)
    return found


def known_memory(bridge, job):
    from .enterprise import explicitly_restricted, scrub
    if len(job["origins"]) != 1 or job["kind"] == "reference package":
        return {}
    project = job["origins"][0]
    return {kind: {digest(entry): entry for entry in shared_storage._entries(bridge.settings, bridge.store, project, target)
                   if scrub(entry) == entry and not explicitly_restricted(entry)}
            for kind, target in [("project", "memory"), ("user", "user")]}


def memory_docs(bridge, job):
    project = next(iter(job["origins"]), None)
    entries = shared_storage._entries(bridge.settings, bridge.store, project,
                                      "user" if job["kind"] == "user memory" else "memory")
    return {digest(entry): entry for entry in entries if not job.get("entry") or digest(entry) == job["entry"]}


def source_docs(bridge, job):
    if job["kind"].endswith("memory"):
        docs = memory_docs(bridge, job)
        if digest(docs) != job["version"]:
            raise ValueError("memory_changed")
        return docs, {}
    table = "publications-v1" if job["kind"] == "published skill" else "artifact-read-cache"
    record = bridge.store.get(table, {}).get(job["name"])
    origins = ((record or {}).get("sources") if table == "publications-v1" else
               bridge.store.get("knowledge-index-v1", {}).get("skills", {}).get(job["name"], {}).get("projects", []))
    if (not record or record["artifact"]["version"] != job["version"] or origins != job["origins"]
            or record["artifact"]["files"] != job["files"]):
        raise ValueError("source_changed")
    return routing_audit.documents(bridge.settings, record)


def apply_native(bridge, project, operation, args, base, source_revision=None):
    """Use the same native locks, private scope, unattended write gates and rollback as reviews."""
    from tools import skill_provenance, skill_manager_tool
    token = skill_provenance.set_current_write_origin(skill_provenance.BACKGROUND_REVIEW)
    try:
        if not enabled(bridge.settings) or not project or bridge.settings.project_for(project) != project:
            raise PermissionError("Library review scope unavailable")
        if source_revision:
            source_docs(bridge, source_revision)
            if source_revision["kind"] not in {"published skill", "user memory", "project memory"} and (
                    native_reads.skill(bridge.api, name=source_revision["name"])["version"] != source_revision["version"]):
                return "conflict", {"error": "Original source changed before the routed write"}
        if operation == "memory":
            return shared_storage._apply_memory(bridge, project, operation, args, base)
        if operation == "skills":
            with skill_manager_tool._skill_mutation_lock(args["name"]):
                return shared_storage._apply_skill(bridge, project, operation, args, base, read_before_write=True)
        raise ValueError("Unsupported library review operation")
    finally:
        skill_provenance.reset_current_write_origin(token)


def write(bridge, project, operation, args, base, evidence, *, source=None):
    key = "library-review:" + digest([project, operation, evidence, args])
    prior = shared_learning.receipt(bridge.store, project, key)
    # A conflict has made no change. Only a fresh store version permits another attempt.
    if prior["state"] == "conflict":
        key += ":" + digest([base, source and source["version"]])[:16]
        prior = shared_learning.receipt(bridge.store, project, key)
    if prior["state"] == "unknown":
        prior = shared_learning.enqueue(bridge.store, project, {
            "request_id": key, "operation": operation, "args": args, "base": base, "surface": "weekly_review",
            "turn": digest(evidence),
        }, executor=EXECUTOR, settings=bridge.settings, source_revision=(
            {k: source[k] for k in ("name", "kind", "origins", "version", "files", "entry") if k in source}
            if source else None))
    result = prior.get("result") or {}
    return {"state": prior["state"], "request_id": key, **{k: result[k] for k in ("pending_id", "version", "failure_class") if k in result},
            **({"reason": str(result["error"])[:240]} if result.get("error") else {})}


def add_memory(bridge, project, target, text, *, source=None):
    entries = shared_storage._entries(bridge.settings, bridge.store, project, target)
    if text in entries:
        return {"state": "present"}
    args = {"target": target, "action": "add", "content": text}
    # Check native proposals too, including ones produced before weekly review existed.
    records = shared_storage._pending(bridge.settings, project, {"subsystem": "memory"})["records"]
    for rec in records:
        if rec["payload"].get("target") == target and any(
                op.get("action") == "add" and op.get("content") == text
                for op in rec["payload"].get("operations") or [rec["payload"]]):
            return {"state": "pending_review", "pending_id": rec["id"]}
    receipt = write(bridge, project, "memory", args, digest(entries), ["memory", target, text], source=source)
    if receipt["state"] == "pending_review" and not any(r["id"] == receipt.get("pending_id") for r in records):
        # A dismissed proposal must never be resurrected by the next weekly sweep.
        return {**receipt, "state": "needs_review", "reason": "proposal_closed_without_current_entry"}
    if receipt["state"] == "applied":
        return {**receipt, "state": "needs_review", "reason": "previous_entry_changed"}
    return receipt


def project_rule(bridge, project, job, text):
    receipt = add_memory(bridge, project, "memory", text, source=job)
    if receipt["state"] != "failed" or (receipt.get("failure_class") != "over_budget"
            and "would exceed the limit" not in receipt.get("reason", "")):
        return receipt
    # A full prompt-memory store can still own a searchable project skill. Check its
    # ownership and contents just as for a normal revision. Never truncate the rule.
    name = "project-rules-" + digest([project, job["name"]])[:16]
    cache = bridge.store.get("artifact-read-cache", {}).get(name)
    if cache:
        owners = bridge.store.get("knowledge-index-v1", {}).get("skills", {}).get(name, {}).get("projects", [])
        docs, issues = routing_audit.documents(bridge.settings, cache)
        if (issues or owners != [project] or name in bridge.store.get("publications-v1", {})
                or "learning_scope: project" not in docs["SKILL.md"].split("---", 2)[1].splitlines()):
            return {"state": "needs_review", "reason": "private_rule_destination_changed"}
        if text in docs["SKILL.md"]:
            return {"state": "present", "project_skill": name}
        base = cache["artifact"]["version"]
        args = {"action": "patch", "name": name, "content": docs["SKILL.md"].rstrip() + "\n\n" + text + "\n"}
    else:
        description = ("来源项目规则 · " + job["name"])[:60]
        body = ("---\nname: " + name + "\ndescription: " + json.dumps(description, ensure_ascii=False)
                + "\nlearning_scope: project\n---\n\n" + text + "\n")
        base, args = None, {"action": "create", "name": name, "content": body}
    saved = write(bridge, project, "skills", args, base, ["private-rule", text], source=job)
    if saved["state"] == "applied":
        bridge.last_publish = 0
        return {**saved, "state": "queued"}  # Wait for the ordinary source catalog to expose the readback.
    return saved


def audit_consumer(bridge, origins):
    settings = bridge.settings
    for cwd in dict.fromkeys([settings.library_review_consumer, *projects(bridge)]):
        if (cwd and cwd not in origins and Path(cwd).is_dir() and settings.project_for(cwd) == cwd
                and (cwd == settings.library_review_consumer or (Path(cwd) / ".git").exists())):
            return cwd
    raise ValueError("non_source_workspace_unavailable")


def readback(bridge, name, record):
    """Use host-facing context and version-pinned skill_load, with independent projection comparison."""
    from .native_projection import catalog_root
    settings = bridge.settings
    native_origins = bridge.store.get("knowledge-index-v1", {}).get("skills", {}).get(name, {}).get("projects", [])
    cwd = audit_consumer(bridge, set(record["sources"]) | set(native_origins))
    view = bridge.rpc("context", {"cwd": cwd, "query": name})
    listing = next((s for s in view["skills"] if s["name"] == name), {})
    artifact = record["artifact"]
    version, files = listing.get("artifact_version"), artifact["files"]
    if view["project"] != cwd or listing.get("scope") != "global" or version != artifact["version"]:
        raise ValueError("consumer_catalog_mismatch")
    for path, checksum in files.items():
        out = bridge.rpc("skill_load", {"cwd": cwd, "name": name, "file_path": path, "artifact_version": version})
        if (out["scope"] != "global" or out["request_project"] != cwd or out["source_projects"]
                or sorted(out["source_ids"]) != sorted(digest(p) for p in record["sources"])
                or out["version"] != version or out["files"] != files or out["content_hash"] != checksum
                or routing_audit.checksum(out["content"]) != checksum or not out.get("delivery_token")):
            raise ValueError("consumer_read_mismatch")
    if settings.native_skill_projection:
        from .native_projection import _snapshot_intact, snapshots_root
        for root in filter(None, (catalog_root(settings), settings.codex_skills_dir, settings.claude_skills_dir)):
            link = root / name
            if (not link.is_symlink() or link.resolve() != (snapshots_root(settings) / version).resolve()
                    or not _snapshot_intact(link.resolve(), files)):
                raise ValueError("host_projection_mismatch")
    return {"state": "verified", "version": version, "files": files, "consumer": cwd}


def method_candidate(bridge, project, move, job):
    from .quality import duplicate_key
    name, text = move["name"], moved_text(move)
    body = ("---\nname: " + name + "\ndescription: " + json.dumps(move["description"], ensure_ascii=False)
            + "\nlearning_scope: global_candidate\n---\n\n" + text + "\n")
    # An independent pass may choose a different name for the very same procedure.
    # Use the publication gate's content identity before creating another candidate.
    key = duplicate_key({"content": body, "files": {}})
    publications = bridge.store.get("publications-v1", {})
    name = next((n for n, r in publications.items() if duplicate_key(r["artifact"]) == key), name)
    pub = publications.get(name)
    if pub:
        texts, issues = routing_audit.documents(bridge.settings, pub)
        if not issues and any(text in body for body in texts.values()):
            return {"state": "present", "name": name, "readback": readback(bridge, name, pub)}
        if duplicate_key(pub["artifact"]) == key:
            return {"state": "needs_review", "reason": "published_method_mismatch", "name": name}
    cache = bridge.store.get("artifact-read-cache", {})
    index = bridge.store.get("knowledge-index-v1", {}).get("skills", {})
    name = next((n for n, r in cache.items() if index.get(n, {}).get("projects") == [project]
                 and duplicate_key(r["artifact"]) == key), name)
    current = cache.get(name)
    if current:
        docs, _ = routing_audit.documents(bridge.settings, current)
        if any(text in doc for doc in docs.values()):
            return {"state": "awaiting_publication", "name": name, "version": current["artifact"]["version"]}
        return {"state": "needs_review", "reason": "existing_method_needs_merge", "name": name}
    receipt = write(bridge, project, "skills", {"action": "create", "name": name, "content": body}, None,
                    ["method", text], source=job)
    if receipt["state"] == "applied":
        return {**receipt, "state": "awaiting_publication", "name": name}
    return receipt


def moved_text(move):
    # The full original quote stays in the version-bound audit plan until a receipt is durable.
    return move["quote"].replace(move["keep"], "", 1).strip() if move["keep"] else move["quote"].strip()


def rewrite(texts, moves):
    replacements = {}
    for path in {m["path"] for m in moves}:
        body = texts[path]
        for m in sorted((m for m in moves if m["path"] == path), key=lambda m: body.index(m["quote"]), reverse=True):
            start = texts[path].index(m["quote"])
            body = body[:start] + m["keep"] + body[start + len(m["quote"]):]
        replacements[path] = body
    return replacements


def repair(bridge, job):
    plan = job["plan"]
    moves = plan["moves"]
    if not moves:
        return {"state": "needs_review" if plan["issues"] else "clean", "issues": plan["issues"]}
    if len(job["origins"]) != 1 or bridge.settings.project_for(job["origins"][0]) != job["origins"][0]:
        return {"state": "needs_review", "reason": "source_attribution_required"}
    project, kind = job["origins"][0], job["kind"]
    texts, _ = source_docs(bridge, job)
    ready, receipts, unresolved = [], [], dict(plan["issues"])
    for m in moves:
        target = m["to"]
        if target == "uncertain" or (kind == "reference package"):
            unresolved[m["path"]] = "attribution_uncertain"
            continue
        if ((target == "project" and kind in {"project memory", "project skill"})
                or (target == "shared" and kind in {"published skill", "sharing candidate"})
                or (target == "user" and kind == "user memory")):
            continue
        if m.get("existing") and m["existing"] in known_memory(bridge, job).get(target, {}):
            rec = {"state": "present", "entry": m["existing"]}
        elif target == "project":
            rec = project_rule(bridge, project, job, moved_text(m))
        elif target == "user":
            rec = add_memory(bridge, project, "user", moved_text(m), source=job)
        elif target == "shared":
            rec = method_candidate(bridge, project, m, job)
        else:
            rec = {"state": "source_evidence_preserved"}
        receipts.append(rec)
        if rec["state"] in {"present", "source_evidence_preserved"} or (target == "user" and rec["state"] == "pending_review"):
            ready.append(m)
        elif rec["state"] not in PENDING:
            unresolved[m["path"]] = rec.get("reason", rec["state"])
    if any(r["state"] in PENDING for r in receipts):
        return {"state": "apply", "receipts": receipts, "issues": unresolved}
    if ready:
        updates = rewrite(texts, ready)
        if kind.endswith("memory"):
            target = "user" if kind == "user memory" else "memory"
            operations = [dict(action="patch", old_text=texts[p], content=new.strip()) if new.strip() else
                          dict(action="remove", old_text=texts[p]) for p, new in updates.items()]
            # Native uses patch for an exact whole-entry replacement. Its unattended deletion gate
            # pins the matching entry and stages the operation, including USER.md changes.
            args = {"target": target, "action": "patch", "operations": operations}
            entries = shared_storage._entries(bridge.settings, bridge.store, project, target)
            receipt = write(bridge, project, "memory", args, digest(entries), source_id(job), source=job)
        else:
            current = bridge.store.get("artifact-read-cache", {}).get(job["name"], {}).get("artifact", {})
            if current.get("version") != job["version"]:
                return {"state": "needs_review", "reason": "private_working_version_differs", "receipts": receipts}
            ops = []
            for path, new in updates.items():
                if not routing_audit.editable_resource(path, texts[path], new):
                    unresolved[path] = "structured_or_executable_edit_needs_review"
                elif path == "SKILL.md":
                    if not new.split("---", 2)[-1].strip():
                        unresolved[path] = "no_remaining_method"
                    else:
                        ops.append({"name": job["name"], "action": "patch", "content": new})
                else:
                    if not new.strip() and Path(path).suffix.lower() == ".md":
                        new = "[SKILL.md](" + os.path.relpath("SKILL.md", Path(path).parent) + ")\n"
                    ops.append({"name": job["name"], "action": "write_file", "file_path": path, "file_content": new})
            if not ops or len(ops) > 20:
                return {"state": "needs_review", "reason": "native_batch_requires_review", "issues": unresolved, "receipts": receipts}
            args = {"action": "patch", "name": job["name"], "operations": ops}
            receipt = write(bridge, project, "skills", args, job["version"], source_id(job), source=job)
        receipts.append(receipt)
        if receipt["state"] in PENDING:
            return {"state": "apply", "receipts": receipts, "source_write": receipt["request_id"], "issues": unresolved}
        if receipt["state"] != "applied":
            unresolved["source_write"] = receipt.get("reason", receipt["state"])
    state = "needs_review" if unresolved else ("corrected" if ready else "clean")
    return {"state": state, "issues": unresolved, "receipts": receipts}


def source_id(job):
    return [job["kind"], job["name"], job["version"], job["origins"]]


def revisit_changed_sources(bridge, run):
    drift = [j for j in run["jobs"] if j["state"] == "needs_review"
             and j.get("reason") in {"memory_changed", "source_changed"} and not j.get("refresh_checked")
             and not j.get("source_write") and not j.get("receipts")]
    if not drift:
        return False

    def location(j):
        return j["kind"], j["name"], tuple(j["origins"]), j.get("entry")

    current = {location(j): j for j in inventory(bridge)}
    for old in drift:
        old["refresh_checked"] = True
        fresh = current.get(location(old))
        if not fresh or fresh["state"] != "scan" or old.get("refresh_count", 0) >= 2:
            continue
        if fresh["version"] == old["version"]:
            old.update(state="scan")
            old.pop("reason", None)
        else:
            if not any(j["state"] != "superseded" and location(j) == location(old) and j.get("version") == fresh["version"]
                       for j in run["jobs"]):
                run["jobs"].append({**fresh, "refresh_count": old.get("refresh_count", 0) + 1})
            old.update(state="superseded", reason="source_revision_replaced", replaced_by=fresh["version"])
        run["phase"] = "reviewing"
    return True


def written_source(bridge, job):
    """A queued native write can finish before a restart restores the review cursor."""
    if not job["origins"]:
        return None
    row = bridge.store.db.execute(
        "SELECT id,state,result,payload FROM shared_writes WHERE project=? AND "
        "json_extract(payload,'$.source.executor')=? AND json_extract(payload,'$.source.turn')=? ORDER BY rowid DESC LIMIT 1",
        (job["origins"][0], EXECUTOR, digest(source_id(job)))).fetchone()
    if not row or row["state"] == "conflict":
        return None
    state = row["state"]
    result = json.loads(row["result"] or "{}")
    receipt = {"request_id": row["id"], "state": state,
               **{key: result[key] for key in ("version", "pending_id") if result.get(key)}}
    proof = {"source_write": row["id"], "receipts": [
        *(r for r in job.get("receipts", []) if r.get("request_id") != row["id"]), receipt]}
    if state in PENDING:
        return {**proof, "state": "apply"}
    args = json.loads(row["payload"])["args"]
    if job["kind"].endswith("memory"):
        entries = shared_storage._entries(bridge.settings, bridge.store, job["origins"][0], args["target"])
        verified = all(op["old_text"] not in entries and (op["action"] == "remove" or op["content"] in entries)
                       for op in args["operations"])
        version = digest(entries)
    else:
        files = dict(job["files"])
        for op in args["operations"]:
            path = op.get("file_path", "SKILL.md")
            files[path] = routing_audit.checksum(op.get("file_content", op.get("content")))
        current = native_reads.skill(bridge.api, name=job["name"])
        verified, version = current["files"] == files, current["version"]
    if verified:
        return {**proof, "state": "needs_review" if job.get("issues") else "corrected",
                "corrected_version": version}
    return {**proof, "state": "needs_review", "reason": ("source_write_pending" if state == "pending_review" else
            result.get("error", "written_source_mismatch"))[:240],
            **({"pending_id": result["pending_id"]} if result.get("pending_id") else {})}


def status(settings, store):
    r = store.get(STATE, {})
    receipts = r.get("approval_receipts")
    return {"enabled": enabled(settings), "period_days": 7, "phase": r.get("phase", "scheduled"),
            "started_at": r.get("started_at"), "finished_at": r.get("finished_at"), "next_due": r.get("next_due"),
            "inventory": dict(Counter(j["kind"] for j in r.get("jobs", []))),
            "outcomes": dict(Counter(j["state"] for j in r.get("jobs", []))),
            "verified_packages": sum(item["state"] == "verified" for item in r.get("readbacks", {}).values()),
            "verified_files": sum(len(item.get("files", {})) for item in r.get("readbacks", {}).values()
                                  if item["state"] == "verified"),
            "approval_receipts": None if receipts is None else {
                "checked_at": receipts["checked_at"], "reconciled": len(receipts["reconciled"]),
                "needs_review": len(receipts["needs_review"]), "report": receipts["report"]},
            "report": r.get("report"), "error": store.get(STATE + ":error")}


class LibraryReview:
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="library-scope-review")
        self.running = {}
        self.stopped = threading.Event()
        self.next_check = 0

    def close(self):
        self.stopped.set()
        self.pool.shutdown(wait=True, cancel_futures=True)

    def tick(self, bridge, now=None):
        if not enabled(bridge.settings):
            return
        now = time.time() if now is None else now
        store = bridge.store
        if now < self.next_check:
            return
        run = store.get(STATE, {})
        if (not run or run.get("routing_version") != ROUTING_VERSION
                or run["phase"] in {"completed", "attention"} and now >= run["next_due"]):
            if run and not run.get("report"):
                archive = bridge.settings.state / "library-reviews" / (str(int(run["started_at"])) + "-superseded.json")
                atomic_json(archive, run)
            run = {"phase": "reviewing", "started_at": now, "next_due": now + WEEK,
                   "routing_version": ROUTING_VERSION, "jobs": inventory(bridge), "readbacks": {}}
            store.set(STATE, run)
        if "approval_receipts" not in run:
            self.review_approval_receipts(bridge, run, now)
            store.set(STATE, run)
        if revisit_changed_sources(bridge, run):
            store.set(STATE, run)
        if run["phase"] in {"completed", "attention"}:
            # Approvals and normal publication can finish after the weekly pass. Verify a
            # newly exposed version as soon as it appears, without waiting seven days.
            pubs = store.get("publications-v1", {})
            actual = {name: row["artifact"]["version"] for name, row in pubs.items()}
            checked = {name: row["version"] for name, row in run["readbacks"].items()}
            if actual == checked:
                self.next_check = min(now + 30, run["next_due"])
                return
            run.update(phase="readback", readback_started=now)
        if run["phase"] == "reviewing":
            self.review_jobs(bridge, run, now)
        if run["phase"] == "readback":
            self.verify(bridge, run, now)
        store.set(STATE, run)

    def review_approval_receipts(self, bridge, run, now):
        started = run["started_at"]
        result = approval_receipts.audit(bridge, started, now)
        report = bridge.settings.state / "library-reviews" / (str(int(started)) + "-approval-receipts.md")
        text = approval_receipts.report_text(result)
        atomic_text(report, text)
        if result["needs_review"]:
            bridge.emit({"id": "weekly-approval-receipts:" + digest(started), "kind": approval_receipts.ATTENTION,
                         "count": len(result["needs_review"]), "receipt": text + "\n完整记录 " + str(report)})
            if run["phase"] == "completed":
                run["phase"] = "attention"
        run["approval_receipts"] = {**result, "report": str(report)}

    def review_jobs(self, bridge, run, now):
        for idx, job in enumerate(run["jobs"]):
            state = job["state"]
            try:
                if state == "scan" and idx not in self.running and len(self.running) < 3 and now >= job.get("retry_at", 0):
                    texts, issues = source_docs(bridge, job)
                    self.running[idx] = self.pool.submit(routing_audit.inspect, bridge.settings, job["kind"],
                                                        job["name"], texts, job["origins"], issues, stopped=self.stopped,
                                                        known=known_memory(bridge, job))
                future = self.running.get(idx)
                if future and future.done():
                    del self.running[idx]
                    job.update(plan=future.result(), state="apply")
                if job["state"] == "apply":
                    outcome = written_source(bridge, job) or repair(bridge, job)
                    job.update(outcome)
                    if outcome.get("source_write"):
                        bridge.last_publish = 0
            except Exception as exc:
                # Timeout, incomplete model output and drift are recorded per package. Other
                # packages continue, and every weekly cycle re-reads even unchanged versions.
                error = str(exc)[:200] if isinstance(exc, (ValueError, PermissionError)) else type(exc).__name__
                attempts = job.get("attempts", 0) + 1
                retry_same_version = state == "scan" and attempts < 3 and error not in {"source_changed", "memory_changed"}
                job.update(reason=error, attempts=attempts, retry_at=now + 15,
                           state="scan" if retry_same_version else "needs_review")
            if (job["state"] == "needs_review" and not job.get("retried_model_error") and not job.get("receipts")
                    and not job.get("source_write") and set(job.get("plan", {}).get("issues", {}).values())
                    & {"TimeoutExpired", "CalledProcessError"}):
                job.update(state="scan", retried_model_error=True)
                job.pop("reason", None)
                job.pop("issues", None)
        if all(j["state"] not in {"scan", "apply"} for j in run["jobs"]):
            run.update(phase="readback", readback_started=now)
            bridge.last_publish = 0

    def verify(self, bridge, run, now):
        pubs = bridge.store.get("publications-v1", {})
        snapshots = run["readbacks"]
        # Publications can change while an audit is running or following a human decision.
        # Only a version actually examined by this pass may count as semantically reviewed.
        for name, rec in pubs.items():
            version = rec["artifact"]["version"]
            if any(j["name"] == name and j["origins"] == rec["sources"] and (
                    j.get("version") == version or j.get("corrected_version") == version) for j in run["jobs"]):
                continue
            run["jobs"].append(dict(kind="published skill", name=name, version=version,
                                    files=rec["artifact"]["files"], origins=rec["sources"], state="scan"))
            run["phase"] = "reviewing"
            return
        for name in list(snapshots):
            if name not in pubs:
                del snapshots[name]
        for name, rec in pubs.items():
            saved = snapshots.get(name, {})
            attempts = 0
            if saved.get("version") == rec["artifact"]["version"]:
                attempts = saved.get("attempts", 0)
                if saved.get("state") == "verified" or attempts >= 3 or now < saved.get("retry_at", 0):
                    continue
            try:
                snapshots[name] = readback(bridge, name, rec)
            except (KeyError, ValueError, OSError, RuntimeError) as exc:
                snapshots[name] = {"state": "needs_review", "version": rec["artifact"]["version"],
                                   "reason": str(exc)[:200], "attempts": attempts + 1,
                                   "retry_at": now + 15 * (attempts + 1)}
            return  # Keep the service responsive between packages.
        if any(s["state"] != "verified" and s.get("attempts", 0) < 3 for s in snapshots.values()):
            return
        for job in run["jobs"]:
            # A candidate extracted from a private source can publish asynchronously.
            # Return to its pinned source once its exact destination has passed consumer readback.
            if job["state"] == "needs_review" and not job.get("source_write"):
                for receipt in job.get("receipts", []):
                    if receipt["state"] != "awaiting_publication":
                        continue
                    name, version = receipt["name"], receipt.get("version")
                    decision = bridge.store.get("publication-decisions", {}).get(name, {})
                    reason = decision.get("reason", "")
                    equivalent = (reason.removeprefix("duplicate_of:") if reason.startswith("duplicate_of:")
                                  and decision.get("version") == version else None)
                    read = snapshots.get(equivalent or name, {})
                    if (version and read.get("state") == "verified" and (read["version"] == version or equivalent)
                            and job.get("resumed_methods", {}).get(name) != read["version"]):
                        job.setdefault("resumed_methods", {})[name] = read["version"]
                        job["state"], run["phase"] = "apply", "reviewing"
                        return
            if job["kind"] not in {"published skill", "sharing candidate"}:
                continue
            observed = snapshots.get(job["name"], {})
            expected = job.get("corrected_version") or (job["version"] if job["kind"] == "published skill" else None)
            if expected and (observed.get("state"), observed.get("version")) != ("verified", expected):
                decision = bridge.store.get("publication-decisions", {}).get(job["name"], {})
                if (job.get("corrected_version") and not decision.get("review_candidate")
                        and now - run["readback_started"] < 180):
                    return  # The ordinary publication gate can be independently reviewing the candidate.
                newer = any(j is not job and j["name"] == job["name"] and j["kind"] == "published skill"
                            and j["version"] == observed.get("version") for j in run["jobs"])
                if not job.get("corrected_version") and newer:
                    job.update(state="superseded", reason="new_publication_reviewed_separately")
                else:
                    job.update(state="needs_review", reason="publication_or_consumer_version_pending")
            elif (job.get("reason") == "publication_or_consumer_version_pending" and job.get("corrected_version")
                  and not job.get("issues")):
                job.update(state="corrected", reason="consumer_verified")
        unresolved = (any(j["state"] == "needs_review" for j in run["jobs"])
                      or any(s["state"] != "verified" for s in snapshots.values())
                      or bool(run.get("approval_receipts", {}).get("needs_review")))
        run.update(phase="attention" if unresolved else "completed", finished_at=now)
        report = bridge.settings.state / "library-reviews" / (str(int(run["started_at"])) + ".json")
        run["report"] = str(report)
        atomic_json(report, run)
