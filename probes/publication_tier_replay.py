"""Offline risk-floor replay on a read-only bridge. No model calls or transcript reads."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from hermes_codex_learning import publication_dual, publication_followup, publication_guardian as guardian
from hermes_codex_learning import publication_tiers as tiers
from hermes_codex_learning.store import digest


def permissive_reviewer(settings, payload):
    """Deliberately permissive fixture. Keep native scans and all host gates real."""
    reason = guardian._native_checks(payload)
    if reason:
        return {"verdict": "ESCALATE", "reason": reason}
    if payload.get("scan_only"):
        return {"scan": "passed"}
    quote = next((s[:80] for s in tiers.body(payload).splitlines()
                  if len(s.strip()) > 6 and not s.startswith(tiers.AUTHORITY)), "")
    return {"verdict": "APPROVE", "reason": "generic_guidance", "tier": 1, "category": "local", "quote": quote}


def stress(settings, request, candidate, floor):
    from hermes_codex_learning import publication_followup
    request = dict(request, source_ids=["scope"] * len(candidate["sources"]))
    with patch.object(guardian, "run_auxiliary", side_effect=permissive_reviewer):
        result = guardian.run_guardian(settings, request)
    if result["verdict"] == "REVISE":
        amended, _ = publication_followup.amended(request, result["edits"])
        if (amended["candidate"] != result["verified_files"] or not tiers.guarded(amended)
                or tiers.assessment(amended)[0] < floor):
            raise ValueError("Invalid revision proof")
        if result.get("manual_after_edit"):
            return "revision_then_manual"
    if result["verdict"] in {"APPROVE", "REVISE"} and (floor > 1 or result.get("tier") != 1):
        raise ValueError("Risk floor bypassed")
    return result["verdict"]


def dual_stress(settings, request, candidate, floor):
    """Only the final, hypothetical snapshot can receive two synthetic positive votes."""
    calls = []

    def fixture(**kwargs):
        system, message = kwargs["messages"]
        payload = json.loads(message["content"])
        if "review_id" in payload:
            assert system["content"].startswith(publication_dual.PROMPT)
            _, category = tiers.assessment(payload)
            quote = next(s for p in sorted(payload["candidate"]) for s in tiers.changed_clauses(payload, p)
                         if 4 <= len(s) <= 300 and tiers.risk(s) == (2, category))
            vote = dict(verdict="APPROVE", reason="guarded_operation", tier=2, category=category,
                        quote=quote, requires_authorization=True, binding=payload["binding"],
                        review_id=payload["review_id"])
            calls.append((vote["review_id"], vote["binding"]))
        else:
            assert system["content"].startswith(publication_followup.PROMPT)
            quote = next(s[:80] for s in tiers.body(payload).splitlines()
                         if len(s.strip()) > 6 and not s.startswith(tiers.AUTHORITY))
            vote = dict(verdict="APPROVE", reason="generic_guidance", tier=1, category="local", quote=quote)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(vote)))])

    def run(snapshot):
        with patch.dict(sys.modules, {"agent.auxiliary_client": SimpleNamespace(call_llm=fixture)}), \
                patch.object(guardian, "run_auxiliary", side_effect=lambda _, p: guardian.native_verdict(p)):
            return guardian.run_guardian(settings, snapshot)

    original = dict(request, ticket_id=digest(["offline", candidate, request["baseline"]]), attempt_id="captured",
                    source_ids=[digest(origin) for origin in candidate["sources"]])
    verdict = run(original)
    result = {"as_captured": verdict["verdict"]}
    final = original
    if verdict["verdict"] == "REVISE":
        if calls or verdict["edits"] != [tiers.authority_edit(original)]:
            raise ValueError("Unexpected repair or early votes")
        revised, _ = publication_followup.amended(original, verdict["edits"])
        if revised["candidate"] != verdict["verified_files"] or not tiers.guarded(revised):
            raise ValueError("Invalid corrected snapshot")
        final = {k: v for k, v in revised.items() if k not in {"editorial_diff", "original_candidate"}}
        final["ticket_id"] = digest([original["ticket_id"], "hypothetical", final["candidate"]])
        final["attempt_id"] = "hypothetical"
        if tiers.assessment(final)[0] != floor:
            raise ValueError("Repair changed tier")
        verdict = run(final)
    if verdict["verdict"] == "APPROVE":
        if (verdict.get("tier") != floor or floor == 3 or (floor == 2 and
                (len(calls) != 2 or calls[0][0] == calls[1][0] or calls[0][1] != calls[1][1]
                 or not tiers.guarded(final)))):
            raise ValueError("Approval missing independent evidence")
    return {**result, "conditional_fixture": verdict["verdict"], "dual_calls": len(calls)}


def replay(home, start, end, *, stress_test=False, dual=False):
    def meta(key):
        row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else {}

    def snapshot(artifact):
        version = artifact["version"]
        return {**artifact, "resource_dir": str(home / "learning/artifacts" / version)}

    uri = (home / "bridge/bridge.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA query_only=1")
        if db.execute("PRAGMA query_only").fetchone()[0] != 1:
            raise RuntimeError("The bridge must be read-only")
        db.execute("BEGIN")
        publications = meta("publications-v1")
        rollbacks = meta("publication-rollbacks-v1")
        held = set(db.execute("SELECT name,version FROM withheld_versions"))
        settings = SimpleNamespace(home=home, uses_scoped_storage=True)
        rows = db.execute("SELECT value FROM meta WHERE key GLOB 'publication-guardian:*' "
                          "AND json_extract(value,'$.at')>=? AND json_extract(value,'$.at')<? "
                          "ORDER BY json_extract(value,'$.at'),rowid", (start, end))
        issues, totals = {}, Counter()
        for (raw,) in rows:
            record = json.loads(raw)
            totals[record["verdict"]] += 1
            if record["verdict"] != "ESCALATE" or not record.get("issue"):
                continue
            candidate = snapshot(record["candidate"])
            name, version = candidate["name"], candidate["version"]
            previous, review_all = None, False
            prior = record.get("previous_version")
            if prior:
                old = meta("publication-history:" + name).get(prior, publications.get(name, {}))
                if old.get("artifact", {}).get("version") != prior:
                    raise ValueError("Unavailable previous manifest for " + name)
                previous = snapshot(old["artifact"])
                review_all = (old.get("sources") != candidate["sources"]
                              or old.get("check", {}).get("automatic_review", {}).get("tier") == 2)
            mode = tiers.DUAL if dual else tiers.MODE
            request, error = guardian.prepare(settings, candidate, previous, previous, mode, review_all=review_all)
            if error:
                raise ValueError(f"Cannot verify complete snapshot for {name}: {error}")
            reason = guardian._native_checks(request)
            if (name, version) in held or version in rollbacks.get(name, {}):
                tier, category = 3, "withdrawn"
            elif reason:
                tier, category = 3, reason
            else:
                tier, category = tiers.assessment(request)
            key = name, record["issue"]
            cases = issues.setdefault(key, [])
            entry = {"version": version, "tier": tier, "category": category, "guarded": tiers.guarded(request)}
            if stress_test and dual and category != "withdrawn":
                entry.update(dual_stress(settings, request, candidate, tier))
            elif stress_test and category != "withdrawn":
                entry["permissive_fixture"] = stress(settings, request, candidate, tier)
            cases.append(entry)
        return {"scope": "offline snapshot risk floors, before model assessment or repairs",
                "verdicts": totals, "latest": Counter(group[-1]["tier"] for group in issues.values()),
                "issues": [{"name": name, "issue": issue, "versions": group} for (name, issue), group in issues.items()]}


def timestamp(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise argparse.ArgumentTypeError("Use a timestamp with an explicit UTC offset")
    return dt.timestamp()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dual", action="store_true", help="Use phase two and separate actual inputs from hypothetical repairs")
    parser.add_argument("--stress", action="store_true", help="Exercise guardian with a stub that approves everything")
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--start", type=timestamp, required=True)
    parser.add_argument("--end", type=timestamp, required=True, help="Exclusive endpoint")
    parser.add_argument("--native-source", type=Path, required=True, help="Isolated, pinned Hermes scanner source")
    args = parser.parse_args()
    sys.path.insert(0, str(args.native_source.resolve()))
    if sys.platform == "darwin" and sys.version_info[:2] == (3, 14):
        sys.modules["_ruamel_yaml"] = None
    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
            raise RuntimeError("Replay is offline")
        if event == "sqlite3.connect" and "mode=ro" not in str(args[0]):
            raise RuntimeError("Replay requires read-only SQLite")

    sys.addaudithook(offline)
    print(json.dumps(replay(args.home.resolve(), args.start, args.end, stress_test=args.stress, dual=args.dual),
                     ensure_ascii=False, indent=2))
