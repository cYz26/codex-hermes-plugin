"""Small, rebuildable turn metadata. Never copy prompts or tool bodies into the index."""
from __future__ import annotations

import json
import time
from contextlib import contextmanager

# Keep JSON extraction out of the worker's repeated recovery and progress queries.
# Triggers also cover legacy writers, late tool receipts, reaping and body retirement.
_FIELDS = {
    "id": "{row}id",
    "status": "json_extract({row}payload,'$.status')",
    "ended_by": "json_extract({row}payload,'$._ended_by')",
    "project": "json_extract({row}payload,'$.source.project')",
    "chat": "json_extract({row}payload,'$.source.chat')",
    "turn": "json_extract({row}payload,'$.source.turn')",
    "executor": "json_extract({row}payload,'$.source.executor')",
    "host": "json_extract({row}payload,'$.source.host')",
    "mode": "json_extract({row}payload,'$._evidence_mode')",
    "request_event": "json_extract({row}payload,'$.evidence_provenance.request_event')",
    "has_user": "COALESCE(json_extract({row}payload,'$.user'),json_extract({row}payload,'$._codex_parts.user'))<>''",
    "pending_exit": """CASE WHEN json_extract({row}payload,'$.coverage') LIKE '%background_exit_pending%'
        THEN EXISTS (SELECT 1 FROM json_each({row}payload,'$.tools') AS tool
                     WHERE json_extract(tool.value,'$.background_session.pending_exit_event') IS NOT NULL)
        ELSE 0 END""",
    "observed": "{row}observed_revision IS NOT NULL",
    "activity": "{row}activity",
}


def _projection(prefix):
    return ", ".join(f"{expr.format(row=prefix)} AS {name}" for name, expr in _FIELDS.items())


@contextmanager
def compact_header(db, key, data, encoded):
    """Supply the projection's inputs inside the caller's write transaction.

    JSON1 otherwise materializes the entire tool history while both the Python
    object and its encoded bytes are still live. No header survives a commit.
    """
    from .normalize import CODEX_EXECUTORS
    if len(encoded) < 1 << 20 or data["source"].get("executor", "Codex App") not in CODEX_EXECUTORS:
        yield
        return
    header = {name: data.get(name) for name in ("source", "status", "_ended_by", "_evidence_mode", "coverage")}
    header["user"] = None if data.get("user") is None else "x" if data["user"] else ""
    if data.get("_codex_parts", {}).get("user"):
        header["user"] = "x"
    header["evidence_provenance"] = {"request_event": data.get("evidence_provenance", {}).get("request_event")}
    header["tools"] = [{"background_session": {"pending_exit_event": True}}
                       for tool in data["tools"].values()
                       if (tool.get("background_session") or {}).get("pending_exit_event") is not None]
    name = "turn-header:" + key
    db.execute("INSERT INTO meta VALUES (?,?)", (name, json.dumps(header)))
    try:
        yield
    finally:
        db.execute("DELETE FROM meta WHERE key=?", (name,))


def initialize(db):
    # Repeated references to NEW.payload copy the full JSON for each field.
    # Read the just-written row by primary key, sharing the backfill projection.
    changes = []
    # Keep these schema-wide names occupied. Older capture clients still
    # issue CREATE INDEX IF NOT EXISTS on the multi-MiB turns.payload.
    for name, fields in {
        "turns_open_activity": "(activity) WHERE ended_by IS NULL AND status IN ('running','incomplete')",
        "turns_open_claude_chat": "(chat,executor) WHERE ended_by IS NULL",
        "turns_retention": "(activity,id) WHERE observed=1 AND status IN ('completed','interrupted')",
    }.items():
        sql = f"CREATE INDEX {name} ON turn_facts{fields}"
        current = db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()
        if not current or current[0] != sql:
            changes.append(f"DROP INDEX IF EXISTS {name}; {sql};")
    for event in ("INSERT", "UPDATE"):
        name = "turn_facts_" + event
        sql = f"""CREATE TRIGGER {name} AFTER {event} ON turns BEGIN
                DELETE FROM turn_facts WHERE id=NEW.id;
                INSERT INTO turn_facts SELECT {_projection("t.")} FROM (
                    SELECT b.id, b.observed_revision, b.activity, COALESCE(h.value,b.payload) AS payload
                    FROM turns b LEFT JOIN meta h ON h.key='turn-header:'||b.id WHERE b.id=NEW.id
                ) t;
            END"""
        current = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
        if not current or current[0] != sql:
            changes.append(f"DROP TRIGGER IF EXISTS {name}; {sql};")
    if not changes:
        return
    db.executescript(f"""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS turn_facts (id TEXT PRIMARY KEY, {','.join(list(_FIELDS)[1:])});
        CREATE INDEX IF NOT EXISTS turn_facts_recovery ON turn_facts(observed,activity);
        CREATE INDEX IF NOT EXISTS turn_facts_status ON turn_facts(status,activity);
        CREATE INDEX IF NOT EXISTS turn_facts_chat ON turn_facts(chat,project,host);
        {''.join(changes)}
        CREATE TRIGGER IF NOT EXISTS turn_facts_delete AFTER DELETE ON turns BEGIN
            DELETE FROM turn_facts WHERE id=OLD.id;
        END;
        COMMIT;
    """)


def backfill(db, *, batch_size=32):
    """Read old bodies outside the write transaction. A newer trigger result always wins."""
    last = None
    while True:
        rows = db.execute(f"""
            SELECT {_projection('t.')} FROM turns t
            WHERE t.id>? AND NOT EXISTS (SELECT 1 FROM turn_facts f WHERE f.id=t.id)
            ORDER BY t.id LIMIT ?
        """, (last or "", batch_size)).fetchall()
        if not rows:
            break
        with db:
            db.executemany(f"""INSERT OR IGNORE INTO turn_facts SELECT {','.join('?' for _ in _FIELDS)}
                               WHERE EXISTS(SELECT 1 FROM turns WHERE id=?)""",
                           ((*row, row[0]) for row in rows))
        last = rows[-1][0]
    with db:
        db.execute("INSERT OR REPLACE INTO meta VALUES ('turn-facts-ready','true')")


def source(store):
    # An older read-only console can be opened before the worker's first backfill.
    if store.get("turn-facts-ready"):
        return "turn_facts"
    return "(SELECT " + _projection("") + " FROM turns)"


class RetryScan:
    """Only cache misses. Captures append immutable revisions with increasing rowids."""
    def __init__(self):
        self.misses = {}
        self.paused = False


def capture_edge(db):
    return db.execute("SELECT COALESCE(MAX(rowid),0) FROM events").fetchone()[0]


def retry_candidates(db, now, *, limit=8, scan=None):
    """Check large event bodies in retry order until the batch is full."""
    # A single WHERE ... EXISTS ... ORDER BY ... LIMIT scans the events of
    # every due turn before sorting. Keep this cursor on metadata only and
    # exhaust selection before the caller writes any observation or backoff.
    if scan is not None:
        scan.paused = False
        edge = capture_edge(db)
        started = time.perf_counter()
        probes = 0
    ordered = db.execute("""
        SELECT t.id, t.chat, t.turn, t.observed, t.pending_exit,
               EXISTS (SELECT 1 FROM meta WHERE key='background-observation:'||t.id
                       AND value<>'null') AS prepared,
               t.status IN ('completed','interrupted') AND t.has_user AS direct,
               EXISTS (SELECT 1 FROM meta WHERE key IN (
                   'delegated-input:'||t.chat, 'delegated-turn-input:'||t.chat||':'||t.turn)) AS delegated,
               COALESCE(t.executor,'Codex App') IN ('Codex App','Codex CLI') AS codex
        FROM turn_facts t
        LEFT JOIN meta m ON m.key='input-retry:'||t.id
        WHERE t.status IN ('completed','interrupted','incomplete')
          AND (NOT t.observed OR t.pending_exit OR prepared)
          AND COALESCE(json_extract(m.value,'$.retry_at'),0)<=?
          AND NOT EXISTS (SELECT 1 FROM meta WHERE key='withheld-turn:'||t.id AND value<>'null')
          AND NOT EXISTS (SELECT 1 FROM meta WHERE key='excluded-chat:'||t.chat AND value<>'null')
        ORDER BY COALESCE(json_extract(m.value,'$.last_attempt'),0),t.activity,t.id
    """, (now,)).fetchall()
    # End the WAL snapshot before probing: a new hook may commit during a
    # cold read. Retain at most one small signature per due turn.
    if scan is not None:
        scan.misses = {r["id"]: scan.misses[r["id"]] for r in ordered if r["id"] in scan.misses}
    selected = []
    for row in ordered:
        if not (row["prepared"] or row["pending_exit"]):
            if row["observed"] or not (row["direct"] or row["codex"]):
                continue
            direct = row["direct"] or row["delegated"]
            if scan is not None:
                # The existing expression index covers this lookup without
                # opening tool results. A late terminal or delegation reopens it.
                latest = db.execute("""
                    SELECT MAX(rowid) FROM events INDEXED BY events_chat_turn
                    WHERE json_extract(payload,'$.session_id')=? AND json_extract(payload,'$.turn_id')=?
                """, (row["chat"], row["turn"])).fetchone()[0]
                signature = (row["chat"], row["turn"], latest, direct)
                if scan.misses.get(row["id"]) == signature:
                    continue
                if probes and (probes >= 12 or time.perf_counter()-started >= .2):
                    scan.paused = True
                    break
                probes += 1
            found = db.execute("""
                SELECT 1 FROM events
                WHERE json_extract(payload,'$.session_id')=:chat
                  AND json_extract(payload,'$.turn_id')=:turn
                  AND json_extract(payload,'$.hook_event_name') IN ('Stop','Interrupt','CodexTranscriptComplete')
                  AND (:direct OR EXISTS (SELECT 1 FROM events e
                                  WHERE json_extract(e.payload,'$.session_id')=:chat
                                    AND json_extract(e.payload,'$.turn_id')=:turn
                                    AND json_extract(e.payload,'$.transcript_path') IS NOT NULL))
                LIMIT 1
            """, {"chat": row["chat"], "turn": row["turn"], "direct": direct}).fetchone()
            if scan is not None:
                if not found:
                    scan.misses[row["id"]] = signature
                if capture_edge(db) != edge:
                    scan.paused = True
                    return []
            if not found:
                continue
        selected.append(row["id"])
        if len(selected) == limit:
            break
    return selected
