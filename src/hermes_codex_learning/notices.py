"""UI-only durable notification transport. This module never calls a model or MCP."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing, nullcontext
from itertools import islice
from pathlib import Path

from .store import ReadStore, digest, dumps


def entities(facts: list[dict]) -> list[str]:
    result = set()
    for fact in facts:
        operation = fact.get("operation") or fact
        if fact.get("tool") == "skill_manage":
            children = fact.get("result", {}).get("results", []) or [operation]
            for child in children:
                name = child.get("name") or operation.get("name")
                if name:
                    result.add("skill:" + name)
        elif fact.get("tool") == "memory":
            # Without a native entry ID, count distinct declared final contents,
            # not the number of file writes. Exact before/after entries override
            # this fallback on live review events.
            text = operation.get("content") or operation.get("new_text")
            if text:
                result.add("memory:" + digest([operation.get("target"), text]))
            else:
                result.add("memory-target:" + str(operation.get("target") or fact.get("result", {}).get("target", "memory")))
    return sorted(result)


class NoticeQueue:
    def __init__(self, state: Path, *, settings=None):
        self.state, self.settings = state, settings
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(state / "notifications.sqlite", timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          PRAGMA journal_mode=WAL;
          CREATE TABLE IF NOT EXISTS notices(id TEXT PRIMARY KEY, scope TEXT NOT NULL,
            payload TEXT NOT NULL, created REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS deliveries(consumer TEXT, id TEXT, stage TEXT, at REAL,
            PRIMARY KEY(consumer,id,stage));
        """)
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 3:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                version = self.db.execute("PRAGMA user_version").fetchone()[0]
                if version < 2:
                    self.db.execute("CREATE TABLE IF NOT EXISTS notice_order(seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE)")
                    self.db.execute("INSERT OR IGNORE INTO notice_order(id) SELECT id FROM notices ORDER BY created,id")
                if version < 3:
                    self._mark_immediate_legacy_notices()
                    self.db.execute("PRAGMA user_version=3")

    def close(self):
        self.db.close()

    def _mark_immediate_legacy_notices(self):
        from .notify import should_notify

        history = (self.state / "bridge.sqlite").absolute()
        journal = closing(sqlite3.connect(history.as_uri() + "?mode=ro", uri=True)) if history.is_file() else nullcontext()
        with journal as evidence:
            rows = self.db.execute("SELECT id,payload FROM notices WHERE json_extract(payload,'$.kind') "
                                   "IN ('approval.required','update.notice','review.finished','review.retry_scheduled')").fetchall()
            for row in rows:
                event = json.loads(row["payload"])
                if evidence is not None and event["kind"] != "approval.required":
                    original = evidence.execute("SELECT payload FROM notices WHERE id=?", (row["id"],)).fetchone()
                    if original:
                        event = json.loads(original[0])
                if should_notify(event):
                    self.db.execute("UPDATE notices SET payload=json_set(payload,'$.immediate',1) WHERE id=?", (row["id"],))

    def publish(self, event: dict) -> None:
        from .notify import notification_events
        with self.db:
            for notice in notification_events(event):
                self._publish(notice)

    def _publish(self, event: dict) -> None:
        from .notify import APPROVAL_REQUIRED, notification_scope, persist_receipt
        scope = event.get("project") or "system"
        applied = event.get("applied_entities", entities(event.get("applied", [])))
        staged = [] if event.get("approval_notice") else entities(event.get("staged", []))
        if event["kind"] == APPROVAL_REQUIRED:
            staged = event["pending_entities"]
        incomplete = event.get("run_status") in {"failed", "interrupted", "unknown"}
        status = "partial" if incomplete and applied else "failed" if incomplete else "applied" if applied else "pending"
        path = persist_receipt(self.state, {**event, "scope": scope})
        payload = {"id": event["id"], "scope": scope, "summary": event["message"], "status": status,
                   "kind": event["kind"], "notification_scope": notification_scope(event),
                   "applied_entities": sorted(set(applied)), "pending_entities": staged,
                   "receipt": str(path), "stage": "queued", "visibility": "unknown", "immediate": True}
        if event.get("retry"):
            payload["retry"] = event["retry"]
        if event["kind"] == APPROVAL_REQUIRED:
            payload.update(kind=APPROVAL_REQUIRED, project_approval=event["project_approval"])
            if event.get("approval_subject"):
                payload["approval_subject"] = event["approval_subject"]
            if event.get("review_candidate"):
                payload["review_candidate"] = event["review_candidate"]
        self.db.execute("INSERT OR IGNORE INTO notices VALUES (?,?,?,?)", (event["id"], scope, dumps(payload), time.time()))
        self.db.execute("INSERT OR IGNORE INTO notice_order(id) VALUES (?)", (event["id"],))

    def _deliverable(self, rows):
        from .notify import APPROVAL_REQUIRED, approval_is_pending

        history = None
        try:
            for row in rows:
                payload = json.loads(row["payload"])
                if self.settings is not None and payload["kind"] == APPROVAL_REQUIRED:
                    if history is None:
                        if not (self.state / "bridge.sqlite").is_file():
                            continue
                        history = ReadStore(self.state)
                    if not approval_is_pending(self.settings, history, payload):
                        continue
                yield row, {key: val for key, val in payload.items() if key not in {"receipt", "immediate", "review_candidate"}}
        finally:
            if history is not None:
                history.close()

    def sync(self, consumer: str, *, after: int = 0, acknowledgements=None, limit: int = 20) -> dict:
        if type(after) is not int or after < 0:
            raise ValueError("Notification cursor must be a nonnegative integer")
        acknowledgements = acknowledgements or []
        if not isinstance(acknowledgements, list) or len(acknowledgements) > 100:
            raise ValueError("At most 100 acknowledgements are accepted")
        # Validate the entire batch before any acknowledgement takes effect.
        for ack in acknowledgements:
            if not isinstance(ack, dict) or ack.get("stage") not in {"sent", "read"}:
                raise ValueError("Invalid notification acknowledgement")
            if not self.db.execute("SELECT 1 FROM notices WHERE id=? AND scope=?", (ack.get("id"), ack.get("scope"))).fetchone():
                raise PermissionError("Unknown notice scope")
        for ack in acknowledgements:
            self.acknowledge(consumer, ack["id"], ack["scope"], ack["stage"])
        # Read the high-water mark first so an empty page can skip the quiet
        # history without skipping a notice inserted by a concurrent publisher.
        latest = self.db.execute("SELECT COALESCE(MAX(seq),0) FROM notice_order").fetchone()[0]
        rows = self.db.execute("SELECT o.seq,n.id,n.scope,n.payload FROM notice_order o JOIN notices n ON n.id=o.id "
                               "WHERE o.seq>? AND o.seq<=? AND json_extract(n.payload,'$.immediate')=1 "
                               "AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.consumer=? AND d.id=n.id "
                               "AND d.stage IN ('sent','read')) ORDER BY o.seq", (after, latest, consumer))
        limit = max(1, min(int(limit), 100))
        items = []
        with closing(self._deliverable(rows)) as deliverable:
            for row, payload in islice(deliverable, limit):
                detail = self.detail(row["id"], row["scope"])
                item = {**payload, "seq": row["seq"], "text": detail["text"]}
                if "presentation" in detail:
                    item["presentation"] = detail["presentation"]
                items.append(item)
        cursor = items[-1]["seq"] if len(items) == limit else max(after, latest)
        return {"protocol_version": 2, "items": items, "cursor": cursor}

    def poll(self, consumer: str, scope: str | None = None, limit: int = 20) -> list[dict]:
        rows = self.db.execute("SELECT n.payload FROM notices n WHERE (? IS NULL OR n.scope=?) "
                               "AND json_extract(n.payload,'$.immediate')=1 "
                               "AND COALESCE(json_extract(n.payload,'$.retired'),0)=0 "
                               "AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.consumer=? AND d.id=n.id "
                               "AND d.stage IN ('sent','read')) ORDER BY created,id", (scope, scope, consumer))
        with closing(self._deliverable(rows)) as deliverable:
            return [payload for _, payload in islice(deliverable, max(1, min(limit, 100)))]

    def detail(self, identifier: str, scope: str) -> dict:
        row = self.db.execute("SELECT payload FROM notices WHERE id=? AND scope=?", (identifier, scope)).fetchone()
        if not row:
            raise PermissionError("Notice is unavailable in this workspace")
        value = json.loads(row[0])
        if value.get("retired"):
            return {"scope":scope,"summary":"Expired learning receipt","text":"Receipt detail expired under the 90-day retention policy."}
        path = Path(value["receipt"])
        if not path.resolve().is_relative_to((self.state / "receipts").resolve()):
            raise ValueError("Receipt path escapes the queue")
        return json.loads(path.read_text())

    def retire(self, *, before: float, dry_run=True):
        rows = self.db.execute("SELECT id,payload FROM notices n WHERE created<? "
                               "AND COALESCE(json_extract(payload,'$.retired'),0)=0 "
                               "AND EXISTS(SELECT 1 FROM deliveries d WHERE d.id=n.id AND d.stage IN ('sent','read')) LIMIT 1000",
                               (before,)).fetchall()
        if not dry_run:
            for row in rows:
                value = json.loads(row["payload"])
                path = Path(value["receipt"])
                if not path.is_symlink() and path.resolve().is_relative_to((self.state/"receipts").resolve()):
                    path.unlink(missing_ok=True)
                with self.db:
                    self.db.execute("UPDATE notices SET payload=? WHERE id=?",
                                    (dumps({"id":row["id"],"scope":value["scope"],"retired":True}),row["id"]))
        return {"eligible":len(rows),"retired":0 if dry_run else len(rows)}

    def acknowledge(self, consumer: str, identifier: str, scope: str, stage: str) -> dict:
        if stage not in {"sent", "read"}:
            raise ValueError("Notification acknowledgements are sent or read")
        if not self.db.execute("SELECT 1 FROM notices WHERE id=? AND scope=?", (identifier, scope)).fetchone():
            raise PermissionError("Unknown notice scope")
        with self.db:
            for value in (["sent", "read"] if stage == "read" else [stage]):
                self.db.execute("INSERT OR IGNORE INTO deliveries VALUES (?,?,?,?)", (consumer, identifier, value, time.time()))
        return {"id": identifier, "stage": stage, "visibility": "unknown" if stage == "sent" else "opened"}


def publish(settings, event: dict):
    from .notify import should_notify
    if not event.get("approval_notice") and not should_notify(event):
        return
    queue = NoticeQueue(settings.state)
    try:
        queue.publish(event)
    finally:
        queue.close()
