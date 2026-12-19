"""Distinguish a missing source prerequisite from a decision reserved for the owner."""
from __future__ import annotations

import re

from . import publication_dual as dual, publication_tiers as tiers
from .store import digest


def _rounds(record):
    """Only an explicit evidence stop, never a failure, dissent or partial audit."""
    rounds = record.get("rounds")
    if not isinstance(rounds, list) or len(rounds) != 2:
        return False
    if any(not isinstance(r, dict) or r.get("round") != i or r.get("category") != record["category"]
           or r.get("invoked") is not (r.get("result") != "not_called")
           for i, r in enumerate(rounds, 1)):
        return False
    first, second = rounds
    ids = {first["attempt"], second["attempt"], record["attempt_id"]}
    if (type(record.get("promoted")) is not bool or len(ids) != 3
            or not all(re.fullmatch("[0-9a-f]{32}", key) for key in ids)):
        return False
    results = (first.get("result"), second.get("result"))
    if results == ("not_called", "not_called"):
        return record.get("stop") == "missing_authority" or (
            record.get("stop") == "missing_evidence" and record.get("promoted") is True)
    return record.get("stop") == "missing_evidence" and results in (
        ("missing_evidence", "not_called"), ("approved", "missing_evidence"))


def _legacy(store, ticket, request):
    # The first dual protocol explicitly routed a local classification
    # through a single classifier. A blind review, if any, had pair_category.
    from .publication_guardian import POLICY_VERSION
    legacy = dict(ticket, policy_version=digest([POLICY_VERSION, 1, dual.PROMPT, dual.FOCUS, dual.MAX_AGE]))
    key = digest([legacy, request["baseline"] or None, request["previous"] or None])
    old = store.get("publication-guardian:" + key, {})
    if (all(k in old and old[k] == v for k, v in legacy.items())
            and old.get("verdict") == "ESCALATE" and old.get("reason") == "permissions_changed"
            and not old.keys() & {"merged", "pair_category", "stop", "rounds", "superseded", "pending_risk"}):
        return old
    return {}


def _reclassified_guard(settings, store, ticket, record, previous, prior):
    """A former deterministic hit may have been resolved before a verified header-only edit."""
    from . import publication_followup as follow, publication_guardian as guardian
    candidate = ticket["candidate"]
    if len(candidate["sources"]) != 1:
        return False
    correction = follow.correction_key(candidate["sources"][0], candidate["name"], candidate["version"])
    key = store.get(correction)
    parent = store.get("publication-guardian:" + key, {}) if key else {}
    risk = record["pending_risk"]
    if (parent.get("verdict") != "REVISE" or parent.get("stop") != "missing_authority"
            or parent.get("tier") != 2 or parent.get("superseded") or parent.get("promoted")
            or parent.get("reason") != "documentation_fix" or parent.get("verified_reason") != "missing_authority"
            or not parent.get("manual_after_edit") or parent.get("pair_category") != record["category"]
            or not parent.get("fixed_authority") or parent.get("pending_risk") != risk
            or parent.get("verified_files") != candidate["files"] or parent.get("category") != record["category"]
            or not _rounds(parent) or risk.get("category") != "sensitive"):
        return False
    original = parent["candidate"]
    if (original["sources"] != candidate["sources"] or original["name"] != candidate["name"]
            or digest(original) != risk.get("candidate")):
        return False
    original_ticket = dict(ticket, candidate=original)
    if not all(parent.get(k) == v for k, v in original_ticket.items()):
        return False
    value = dict(original, resource_dir=str(settings.home / "learning/artifacts" / original["version"]))
    initial, _ = guardian.prepare(settings, value, previous, previous, tiers.DUAL, review_all=ticket.get("review_all"))
    if not initial or digest([original_ticket, initial["baseline"] or None, initial["previous"] or None]) != key:
        return False
    old = _legacy(store, original_ticket, initial)
    corrected, _ = follow.amended(initial, [tiers.authority_edit(initial)])
    text = "\n".join(initial["documents"][h] for h in initial["candidate"].values())
    return (old.get("tier") == 3 and old.get("category") == old.get("issue") == "sensitive"
            and old["at"] < parent["at"] < record["at"]
            and not old.get("model") and old.get("impact") == risk.get("impact") != parent.get("impact")
            and tiers.risk(text) == (3, "sensitive") and tiers.risk(text, dual=True) == (2, record["category"])
            and parent["impact"] == tiers.impact(initial)
            and tiers.assessment(initial) == (2, record["category"])
            and corrected["candidate"] == candidate["files"]
            and not set(prior.get("open_issues", {})) - {old["issue"], record.get("issue")})


def source_gaps(settings, store, ticket, record, value, baseline, previous, origins):
    """Reconcile verified records without replaying reviews or revising past decisions."""
    try:
        return _source_gaps(settings, store, ticket, record, value, baseline, previous, origins)
    except (AttributeError, KeyError, TypeError, ValueError, OSError):
        # Legacy records with unverifiable provenance keep their original disposition.
        return []


def _source_gaps(settings, store, ticket, record, value, baseline, previous, origins):
    from . import publication_guardian as guardian
    category = record.get("category")
    name = value["name"]
    prior = store.get("publication-decisions", {}).get(name, {})
    if (record.get("tier") != 2 or category not in tiers.CATEGORIES[2]
            or record.get("verdict") not in {"HOLD", "ESCALATE"}
            or record.get("reason") not in {"missing_authority", "evidence_unclear", "permissions_changed"}
            or record.get("superseded") or record.get("retry_at")
            or not all(k in record and record[k] == v for k, v in ticket.items())
            or tiers.rule(store, name, origins, "second") or tiers.rule(store, name, origins).get("state") == "manual"
            or store.db.execute("SELECT 1 FROM publication_feedback WHERE name=? LIMIT 1", (name,)).fetchone()
            or (prior.get("review_candidate") and (
                prior.get("review_candidate") != digest(ticket["candidate"]) or prior.get("review_tier") != 2
                or prior.get("review_category") != category or prior.get("review_sources") != sorted(origins)
                or prior.get("review_scope") != origins[0] or prior.get("review_impact") != record.get("impact")
                or prior.get("last_operator_review") != ticket["last_operator_review"]
                or prior.get("review_epoch") != ticket["generation"] or prior.get("review_issue") != record.get("issue")
                or prior.get("review_reason") != record.get("reason")))):
        return []
    request, _ = guardian.prepare(settings, value, baseline, previous, tiers.DUAL, review_all=ticket.get("review_all"))
    if not request or record.get("impact") != tiers.impact(request):
        return []
    tier, kind = tiers.assessment(request)
    if tier == 3 or (tier == 2 and category != kind):
        return []
    risk = record.get("pending_risk", {})
    stop = record.get("stop")
    if record.get("merged") or risk:
        # Never infer the scope of a lost human question from a class label.
        if not prior.get("review_candidate") and not prior.get("source_gate"):
            return []
        if (not prior.get("review_notice") or not record.get("issue")
                or prior.get("open_issues", {}).get(record["issue"]) != prior["review_notice"]):
            return []
    if record.get("merged"):
        old = _legacy(store, ticket, request)
        if (tier != 1 or not old.get("model") or not old["at"] < record["at"]
                or not re.fullmatch("[0-9a-f]{32}", record["attempt_id"])
                or any(old.get(k) != record.get(k) for k in ("tier", "category", "issue", "reason", "impact"))
                or risk != dict(tier=2, category=category, candidate=digest(ticket["candidate"]), impact=record["impact"])
                or stop or record.get("rounds") or any(dual.actions(request))
                or set(prior.get("open_issues", {})) - {record["issue"]}):
            return []
        stop = "missing_evidence"
    elif (not _rounds(record) or record.get("pair_category") != category or record["promoted"] != (tier == 1)
          or (record["rounds"][0]["invoked"] and not tiers.guarded(request))
          or (stop == "missing_evidence" and record["reason"] != "evidence_unclear")
          or (stop == "missing_authority" and (record["reason"] != stop or tiers.guarded(request)
              or not (record.get("promoted") or record.get("source_scanned") is True)))):
        return []
    elif risk:
        if risk.get("tier") != 3 or not _reclassified_guard(settings, store, ticket, record, previous, prior):
            return []
    elif set(prior.get("open_issues", {})) - {record.get("issue")}:
        return []
    missing = ["missing_evidence"] if stop == "missing_evidence" else []
    if not tiers.guarded(request):
        missing.append("missing_authority")
    return missing
