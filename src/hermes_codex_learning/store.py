from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    return hashlib.sha256(dumps(value).encode()).hexdigest()


_REDACT_KEY = re.compile(r"(?i)(api[_-]?key|access[_-]?token|refresh[_-]?token|password|authorization|secret)$|^token$|^private_key$")
_BEARER_TOKEN = re.compile(r"(?i)Bearer\s+[\w.\-]+")
_PREFIX_TOKEN = re.compile(r"\b(?:sk-[a-zA-Z0-9_-]{12,}|gh[pousr]_[a-zA-Z0-9_]{16,})")
_SECRET_ASSIGN = re.compile(r"(?im)(\b[\w]*(?:API_KEY|ACCESS_TOKEN|REFRESH_TOKEN|PASSWORD|SECRET)[\w]*\s*[=:]\s*)[^\s,;]+")


def redact_key(key: str) -> bool:
    return bool(_REDACT_KEY.search(key))


def redact_text(value: str) -> str:
    value = _BEARER_TOKEN.sub("Bearer [REDACTED]", value)
    value = _PREFIX_TOKEN.sub("[REDACTED]", value)
    value = _SECRET_ASSIGN.sub(r"\1[REDACTED]", value)
    return value


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: "[REDACTED]" if redact_key(k)
                else redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


class Store:
    """Peripheral evidence/outbox. Never writes a Hermes-owned database."""

    def __init__(self, root: Path, *, cached_statements=128):
        self.root = root
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = root / "bridge.sqlite"
        new_database = not path.exists()
        self.db = sqlite3.connect(path, timeout=5, cached_statements=cached_statements)
        self.db.row_factory = sqlite3.Row
        if new_database:
            self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS events (
              id TEXT PRIMARY KEY, source_key TEXT UNIQUE, payload TEXT NOT NULL,
              created REAL NOT NULL, delivered REAL, error TEXT);
            -- Only index new captures. An upgrade must not scan the retained
            -- journal under a write lock. Older hook clients fire this too.
            CREATE TABLE IF NOT EXISTS event_routes (
              position INTEGER PRIMARY KEY, chat TEXT, needs_context INTEGER NOT NULL);
            CREATE TRIGGER IF NOT EXISTS event_route_insert AFTER INSERT ON events BEGIN
              INSERT OR REPLACE INTO event_routes
              SELECT rowid, json_extract(payload,'$.session_id'),
                     CASE WHEN json_extract(payload,'$.hook_event_name')='UserPromptSubmit'
                            OR (json_extract(payload,'$.hook_event_name')='PostToolUse'
                            AND json_extract(payload,'$.tool_name') IN
                                ('mcp__codex_app__create_thread','mcp__codex_app__read_thread'))
                          THEN 1 ELSE 0 END
              FROM events WHERE rowid=NEW.rowid;
            END;
            CREATE TRIGGER IF NOT EXISTS event_route_delete AFTER DELETE ON events BEGIN
              DELETE FROM event_routes WHERE position=OLD.rowid;
            END;
            CREATE TRIGGER IF NOT EXISTS event_route_change AFTER UPDATE OF payload ON events BEGIN
              DELETE FROM event_routes WHERE position=OLD.rowid;
            END;
            CREATE TABLE IF NOT EXISTS turns (
              id TEXT PRIMARY KEY, payload TEXT NOT NULL, revision TEXT NOT NULL,
              observed_revision TEXT, stopped REAL, activity REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS codex_open_parts (
              turn_id TEXT NOT NULL, digest TEXT NOT NULL, body BLOB NOT NULL,
              PRIMARY KEY(turn_id,digest));
            CREATE TRIGGER IF NOT EXISTS codex_open_parts_delete AFTER DELETE ON turns BEGIN
              DELETE FROM codex_open_parts WHERE turn_id=OLD.id;
            END;
            CREATE TABLE IF NOT EXISTS notices (
              seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
              payload TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS deliveries (
              consumer TEXT NOT NULL, seq INTEGER NOT NULL,
              PRIMARY KEY(consumer,seq));
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS delivery_events(id TEXT PRIMARY KEY, payload TEXT NOT NULL, delivered REAL);
            CREATE TABLE IF NOT EXISTS learning_signals(chat TEXT, turn TEXT, kind TEXT, created REAL,
              PRIMARY KEY(chat,turn,kind));
            CREATE TABLE IF NOT EXISTS review_priority(id TEXT PRIMARY KEY, handle TEXT, revision TEXT,
              reason TEXT, created REAL, requested REAL);
            CREATE TABLE IF NOT EXISTS latest_turns(chat TEXT PRIMARY KEY, turn_id TEXT, activity REAL);
            CREATE TABLE IF NOT EXISTS application_evidence(id TEXT PRIMARY KEY, payload TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS withheld_versions(name TEXT, version TEXT, evidence TEXT, PRIMARY KEY(name,version));
            CREATE TABLE IF NOT EXISTS publication_feedback(
              id TEXT PRIMARY KEY, project TEXT NOT NULL, name TEXT NOT NULL, topic TEXT NOT NULL,
              revision TEXT NOT NULL, version TEXT NOT NULL, action TEXT NOT NULL, comment TEXT NOT NULL,
              context TEXT NOT NULL, state TEXT NOT NULL, answer TEXT, model TEXT, decision TEXT, review_hash TEXT,
              attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL, created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS publication_feedback_topic ON publication_feedback(project,name,topic,created);
            CREATE INDEX IF NOT EXISTS publication_feedback_due ON publication_feedback(state,due);
            CREATE TABLE IF NOT EXISTS memory_feedback(
              id TEXT PRIMARY KEY, project TEXT NOT NULL, proposal TEXT NOT NULL, revision TEXT NOT NULL,
              operation INTEGER NOT NULL, comment TEXT NOT NULL, state TEXT NOT NULL, answer TEXT, model TEXT,
              attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL, created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS memory_feedback_topic ON memory_feedback(project,proposal,revision,operation);
            CREATE INDEX IF NOT EXISTS memory_feedback_due ON memory_feedback(state,due);
            CREATE TABLE IF NOT EXISTS memory_suggestions(
              message_id TEXT PRIMARY KEY, entry TEXT NOT NULL, result_revision TEXT UNIQUE);
            CREATE TABLE IF NOT EXISTS memory_compactions(
              id TEXT PRIMARY KEY, project TEXT NOT NULL, proposal TEXT NOT NULL, revision TEXT NOT NULL,
              operation INTEGER, state TEXT NOT NULL, created REAL NOT NULL,
              result_id TEXT, result_revision TEXT, operation_map TEXT, message TEXT);
            CREATE INDEX IF NOT EXISTS memory_compactions_project ON memory_compactions(project,proposal,revision);
            CREATE INDEX IF NOT EXISTS memory_compactions_state ON memory_compactions(state,created);
            CREATE TABLE IF NOT EXISTS retired_events(source_key TEXT PRIMARY KEY, id TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS learning_requests(
              id TEXT PRIMARY KEY, project TEXT NOT NULL, chat TEXT NOT NULL,
              payload TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS learning_materials(
              request_id TEXT NOT NULL, chunk_id TEXT NOT NULL, payload TEXT NOT NULL,
              created REAL NOT NULL, PRIMARY KEY(request_id,chunk_id));
            CREATE TABLE IF NOT EXISTS review_retries(id TEXT PRIMARY KEY, handle TEXT NOT NULL,
              state TEXT NOT NULL, due REAL, payload TEXT NOT NULL, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS shared_writes(
              id TEXT PRIMARY KEY, project TEXT, payload TEXT NOT NULL, state TEXT NOT NULL,
              result TEXT, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS shared_memory_removals(
              scope TEXT NOT NULL, target TEXT NOT NULL, digest TEXT NOT NULL,
              PRIMARY KEY(scope,target,digest));
            CREATE TABLE IF NOT EXISTS shared_skill_removals(
              name TEXT PRIMARY KEY, version TEXT NOT NULL, created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS shared_writes_pending ON shared_writes(state,created);
            CREATE INDEX IF NOT EXISTS review_retries_due ON review_retries(state,due);
            CREATE INDEX IF NOT EXISTS events_pending ON events(delivered,created,id);
            CREATE INDEX IF NOT EXISTS events_chat_turn ON events(json_extract(payload,'$.session_id'),json_extract(payload,'$.turn_id'));
            CREATE INDEX IF NOT EXISTS notices_created ON notices(created);
            CREATE INDEX IF NOT EXISTS turns_recovery ON turns(observed_revision,activity);
            CREATE INDEX IF NOT EXISTS latest_turns_activity ON latest_turns(activity);
            CREATE INDEX IF NOT EXISTS delivery_events_pending ON delivery_events(delivered);
        """)
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 2:
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO latest_turns "
                                "SELECT chat,id,activity FROM (SELECT json_extract(payload,'$.source.chat') chat,id,activity,"
                                "ROW_NUMBER() OVER (PARTITION BY json_extract(payload,'$.source.chat') ORDER BY activity DESC) rank FROM turns) WHERE rank=1")
                self.db.execute("PRAGMA user_version=2")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO meta VALUES ('host_id',?)", (dumps(str(uuid.uuid4())),))

    def close(self) -> None:
        self.db.close()

    def capture(self, payload: dict) -> str:
        payload = redact(payload)
        event = payload.get("hook_event_name", "")
        session, turn = payload.get("session_id"), payload.get("turn_id")
        tool_id = payload.get("tool_use_id")
        source = None
        if session and turn and (tool_id or event in {"UserPromptSubmit", "Stop", "StopFailure", "Interrupt", "CodexTranscriptComplete"}):
            # Same identity + different content is a revision, not silently discarded.
            source = digest([session, turn, event, tool_id, digest(payload)])
        event_id = str(uuid.uuid4())
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if source:
                retired = self.db.execute("SELECT id FROM retired_events WHERE source_key=?", (source,)).fetchone()
                if retired:
                    return retired["id"]
            # Retention may remove the highest rowid. Positions already exposed
            # to recovery and progress must remain below every new event.
            self.db.execute("""
                INSERT OR IGNORE INTO events(rowid,id,source_key,payload,created)
                VALUES (MAX(COALESCE((SELECT MAX(rowid) FROM events),0),
                            COALESCE((SELECT MAX(CAST(value AS INTEGER)) FROM meta
                                      WHERE key IN ('events-rowid-floor','recovery-cursor')),0))+1,?,?,?,?)
            """, (event_id, source, dumps(payload), time.time()))
            if source:
                event_id = self.db.execute("SELECT id FROM events WHERE source_key=?", (source,)).fetchone()[0]
        return event_id

    def pending(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM events WHERE delivered IS NULL ORDER BY created,id LIMIT 100")]

    def pending_batches(self, after_chat=None, *, quantum=256, window=8192, byte_limit=24 << 20, blocked=None):
        """Round-robin by chat, preserving the original created/id order within each chat."""
        queues = {}
        for pos, chat in self.db.execute("""
            SELECT e.rowid, CASE WHEN r.position IS NULL THEN json_extract(e.payload,'$.session_id')
                                 ELSE r.chat END
            FROM events e LEFT JOIN event_routes r ON r.position=e.rowid
            WHERE e.delivered IS NULL ORDER BY e.created,e.id LIMIT ?
        """, (window,)):
            queues.setdefault(chat, deque()).append(pos)
        order = deque(queues)
        if after_chat is not None and after_chat in queues:
            order.rotate(-order.index(after_chat) - 1)
        while order:
            chat = order.popleft()
            # A consumer can hit a terminal or unresolved observation during
            # a yield. Skip that chat before loading any more large bodies.
            if blocked is not None and chat in blocked:
                continue
            queue = queues[chat]
            batch, size = [], 0
            while queue and len(batch) < quantum and size < byte_limit:
                row = self.db.execute("SELECT * FROM events WHERE rowid=? AND delivered IS NULL",
                                      (queue.popleft(),)).fetchone()
                if row is not None:
                    size += len(row["payload"].encode())
                    batch.append(row)
            if batch:
                yield chat, batch
            if queue:
                order.append(chat)

    def notice(self, event: dict) -> dict:
        with self.db:
            inserted = self.db.execute("INSERT OR IGNORE INTO notices(id,payload,created) VALUES (?,?,?)",
                                       (event["id"], dumps(event), time.time()))
            if inserted.rowcount:
                return event
            return json.loads(self.db.execute("SELECT payload FROM notices WHERE id=?", (event["id"],)).fetchone()[0])

    def consume(self, consumer: str, limit: int = 3, *, project: str | None = None,
                chat: str | None = None, legacy_project: str | None = None,
                identifier: str | None = None) -> list[dict]:
        # Claim before returning: process crashes may lose a display, never replay it forever.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            scope_sql, scope_args = "", []
            if project is not None:
                scope_sql = (" AND (json_extract(n.payload,'$.project')=? OR "
                             "(json_extract(n.payload,'$.project') IS NULL AND ?=?)) "
                             "AND (json_extract(n.payload,'$.chat') IS NULL OR json_extract(n.payload,'$.chat')=?)")
                scope_args = [project, project, legacy_project, chat]
            if identifier is not None:
                scope_sql += " AND n.id=?"
                scope_args.append(identifier)
            rows = self.db.execute("SELECT seq,payload FROM notices n WHERE NOT EXISTS "
                                   "(SELECT 1 FROM deliveries d WHERE d.consumer=? AND d.seq=n.seq)" + scope_sql + " ORDER BY seq LIMIT ?",
                                   [consumer, *scope_args, limit]).fetchall()
            for row in rows:
                self.db.execute("INSERT INTO deliveries VALUES (?,?)", (consumer, row["seq"]))
        return [json.loads(r["payload"]) for r in rows]

    def get(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key: str, value: Any) -> None:
        with self.db:
            self.db.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value "
                            "WHERE meta.value<>excluded.value", (key, dumps(value)))


class ReadStore:
    def __init__(self, root: Path):
        self.root = root
        self.db=sqlite3.connect((root/"bridge.sqlite").absolute().as_uri()+"?mode=ro",uri=True,timeout=5)
        self.db.row_factory=sqlite3.Row

    def get(self,key,default=None):
        row=self.db.execute("SELECT value FROM meta WHERE key=?",(key,)).fetchone()
        return json.loads(row[0]) if row else default

    def close(self):
        self.db.close()


def atomic_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        tmp.unlink(missing_ok=True)


def atomic_json(path: Path, value: Any) -> None:
    atomic_text(path, json.dumps(value, ensure_ascii=False) + "\n")
