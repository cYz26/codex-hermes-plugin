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
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='turn_facts'").fetchone():
        return
    triggers = ""
    for event in ("INSERT", "UPDATE"):
        triggers += f"""
            CREATE TRIGGER IF NOT EXISTS turn_facts_{event} AFTER {event} ON turns BEGIN
                DELETE FROM turn_facts WHERE id=NEW.id;
                INSERT INTO turn_facts SELECT {_projection('NEW.')};
            END;
        """
    db.executescript(f"""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS turn_facts (id TEXT PRIMARY KEY, {','.join(list(_FIELDS)[1:])});
        CREATE INDEX IF NOT EXISTS turn_facts_recovery ON turn_facts(observed,activity);
        CREATE INDEX IF NOT EXISTS turn_facts_status ON turn_facts(status,activity);
        CREATE INDEX IF NOT EXISTS turn_facts_chat ON turn_facts(chat,project,host);
        {triggers}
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
