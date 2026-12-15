"""Small, rebuildable turn metadata. Never copy prompts or tool bodies into the index."""
from __future__ import annotations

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
    "has_user": "json_extract({row}payload,'$.user')<>''",
    "pending_exit": """CASE WHEN json_extract({row}payload,'$.coverage') LIKE '%background_exit_pending%'
        THEN EXISTS (SELECT 1 FROM json_each({row}payload,'$.tools') AS tool
                     WHERE json_extract(tool.value,'$.background_session.pending_exit_event') IS NOT NULL)
        ELSE 0 END""",
    "observed": "{row}observed_revision IS NOT NULL",
    "activity": "{row}activity",
}


def _projection(prefix):
    return ", ".join(f"{expr.format(row=prefix)} AS {name}" for name, expr in _FIELDS.items())


def initialize(db):
    # Repeated references to NEW.payload copy the full JSON for each field.
    # Read the just-written row by primary key, sharing the backfill projection.
    triggers = []
    for event in ("INSERT", "UPDATE"):
        name = "turn_facts_" + event
        sql = f"""CREATE TRIGGER {name} AFTER {event} ON turns BEGIN
                DELETE FROM turn_facts WHERE id=NEW.id;
                INSERT INTO turn_facts SELECT {_projection("t.")} FROM turns t WHERE t.id=NEW.id;
            END"""
        current = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
        if not current or current[0] != sql:
            triggers.append(f"DROP TRIGGER IF EXISTS {name}; {sql};")
    if not triggers:
        return
    db.executescript(f"""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS turn_facts (id TEXT PRIMARY KEY, {','.join(list(_FIELDS)[1:])});
        CREATE INDEX IF NOT EXISTS turn_facts_recovery ON turn_facts(observed,activity);
        CREATE INDEX IF NOT EXISTS turn_facts_status ON turn_facts(status,activity);
        CREATE INDEX IF NOT EXISTS turn_facts_chat ON turn_facts(chat,project,host);
        {''.join(triggers)}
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


def retry_candidates(db, now, *, limit=8):
    """Check large event bodies in retry order until the batch is full."""
    # A single WHERE ... EXISTS ... ORDER BY ... LIMIT scans the events of
    # every due turn before sorting. Keep this cursor on metadata only and
    # exhaust selection before the caller writes any observation or backoff.
    ordered = db.execute("""
        SELECT t.id, t.chat, t.turn, t.observed, t.pending_exit,
               EXISTS (SELECT 1 FROM meta WHERE key='background-observation:'||t.id
                       AND value<>'null') AS prepared,
               t.status IN ('completed','interrupted') AND t.has_user AS direct,
               COALESCE(t.executor,'Codex App') IN ('Codex App','Codex CLI') AS codex
        FROM turn_facts t
        LEFT JOIN meta m ON m.key='input-retry:'||t.id
        WHERE t.status IN ('completed','interrupted','incomplete')
          AND COALESCE(json_extract(m.value,'$.retry_at'),0)<=?
          AND NOT EXISTS (SELECT 1 FROM meta WHERE key='withheld-turn:'||t.id AND value<>'null')
          AND NOT EXISTS (SELECT 1 FROM meta WHERE key='excluded-chat:'||t.chat AND value<>'null')
        ORDER BY COALESCE(json_extract(m.value,'$.last_attempt'),0),t.activity,t.id
    """, (now,))
    selected = []
    for row in ordered:
        if not (row["prepared"] or row["pending_exit"]):
            if row["observed"] or not (row["direct"] or row["codex"]):
                continue
            if not db.execute("""
                SELECT 1 FROM events
                WHERE json_extract(payload,'$.session_id')=:chat
                  AND json_extract(payload,'$.turn_id')=:turn
                  AND json_extract(payload,'$.hook_event_name') IN ('Stop','Interrupt','CodexTranscriptComplete')
                  AND (:direct OR EXISTS (SELECT 1 FROM meta WHERE key IN (
                         'delegated-input:'||:chat, 'delegated-turn-input:'||:chat||':'||:turn))
                       OR EXISTS (SELECT 1 FROM events e
                                  WHERE json_extract(e.payload,'$.session_id')=:chat
                                    AND json_extract(e.payload,'$.turn_id')=:turn
                                    AND json_extract(e.payload,'$.transcript_path') IS NOT NULL))
                LIMIT 1
            """, {"chat": row["chat"], "turn": row["turn"], "direct": row["direct"]}).fetchone():
                continue
        selected.append(row["id"])
        if len(selected) == limit:
            break
    return selected
