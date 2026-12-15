"""Immutable bodies for large, unobserved Codex turns.

The open row retains the state needed to fold the next event. Only records
constructed by the bridge carry references, never arbitrary host JSON.
The terminal row is the original, self-contained canonical JSON again.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass

from .store import dumps

SPLIT_AT = 1 << 20
INLINE_LIMIT = 1024
_FIELDS = ("arguments", "result")
_REFS = "_codex_parts"


@dataclass(frozen=True)
class _Reference:
    digest: str


@contextmanager
def snapshot(db):
    """Keep a consistent header and body view across a concurrent terminal."""
    if db.in_transaction:
        yield
        return
    db.execute("BEGIN")
    try:
        yield
    finally:
        db.rollback()


def references(data):
    refs = set(data.get(_REFS, {}).values())
    for tool in data.get("tools", {}).values():
        refs.update(tool.get(_REFS, {}).values())
    return refs


def read_part(db, key, digest):
    row = db.execute("SELECT body FROM codex_open_parts WHERE turn_id=? AND digest=?",
                     (key, digest)).fetchone()
    if not row or hashlib.sha256(row[0]).hexdigest() != digest:
        raise ValueError("Missing or corrupt Codex turn part")
    return json.loads(row[0])


def restore_fields(db, key, record, *, lazy=False, fields=_FIELDS):
    """A poll may reuse the original arguments without having to load them."""
    refs = record.get(_REFS)
    if not refs:
        return
    for field in fields:
        if field not in refs:
            continue
        digest = refs.pop(field)
        record[field] = _Reference(digest) if lazy else read_part(db, key, digest)
    if not refs:
        del record[_REFS]


def restore(db, key, data, *, lazy=False):
    restore_fields(db, key, data, fields=("user",), lazy=lazy)
    for tool in data.get("tools", {}).values():
        restore_fields(db, key, tool, lazy=lazy)
    return data


def split(data, existing):
    """Prepare changed bodies outside the hook writer transaction."""
    additions, retained = {}, set()

    def detach(record, field, limit):
        value = record.get(field)
        if value is None:
            return
        if isinstance(value, _Reference):
            digest = value.digest
        else:
            body = dumps(value).encode()
            if len(body) <= limit:
                return
            digest = hashlib.sha256(body).hexdigest()
            if digest not in existing:
                additions[digest] = body
        retained.add(digest)
        record.setdefault(_REFS, {})[field] = digest
        record[field] = {} if field == "arguments" else None

    detach(data, "user", 64 << 10)
    for tool in data["tools"].values():
        for field in _FIELDS:
            detach(tool, field, INLINE_LIMIT)
    return additions, existing - retained


def persist(db, key, additions, removed):
    """Called in the same transaction as the compact row and event delivery."""
    if additions:
        db.executemany("INSERT INTO codex_open_parts VALUES (?,?,?)",
                       ((key, digest, body) for digest, body in additions.items()))
    if removed:
        db.executemany("DELETE FROM codex_open_parts WHERE turn_id=? AND digest=?",
                       ((key, digest) for digest in removed))


def clear(db, key):
    db.execute("DELETE FROM codex_open_parts WHERE turn_id=?", (key,))
