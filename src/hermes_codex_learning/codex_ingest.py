"""Fold live Codex evidence while the native owner is reviewing or publishing."""
from __future__ import annotations

import json
import logging
import threading
import time
from contextlib import closing, contextmanager

from .normalize import CODEX_EXECUTORS, merge_open_tools
from .store import Store


def fold_pending(store, stopping, blocked=None):
    """Stop each chat at its first event that needs the serial owner."""
    if blocked is None:
        blocked = set()
    consumed = 0
    for chat, rows in store.pending_batches(quantum=64, byte_limit=4 << 20, blocked=blocked):
        offset = 0
        while offset < len(rows):
            if stopping():
                return consumed
            count = merge_open_tools(store, rows, offset, background=True)
            if not count:
                row = rows[offset]
                event = json.loads(row["payload"])
                # A turnless session start has no projection or native side effects.
                if (event.get("hook_event_name") != "SessionStart" or event.get("turn_id")
                        or event.get("bridge_admission", {}).get("allowed") is False
                        or event.get("bridge_evidence_mode") == "workflow-v1"
                        or event.get("bridge_executor", "Codex App") not in CODEX_EXECUTORS):
                    blocked.add(chat)
                    break
                with store.db:
                    store.db.execute("UPDATE events SET delivered=?,error=NULL WHERE id=? AND delivered IS NULL",
                                     (time.time(), row["id"]))
                count = 1
            offset += count
            consumed += count
    return consumed


@contextmanager
def while_busy(settings, stop, drain):
    """Lend the outbox to exactly one consumer. Never share SQLite connections or native APIs."""
    if settings.data_policy or stop.is_set() or drain.is_set():
        # A configured assessor must still inspect each projection in order.
        yield
        return
    done = threading.Event()

    def stopping():
        return done.is_set() or stop.is_set() or drain.is_set()

    def consume():
        if done.wait(0.2) or stopping():
            return
        try:
            with closing(Store(settings.state, cached_statements=16)) as store:
                last = None
                blocked = set()  # Only the owner can settle these chats after this operation.
                while not stopping():
                    edge = store.db.execute("SELECT COALESCE(MAX(rowid),0) FROM events").fetchone()[0]
                    if edge != last:
                        count = fold_pending(store, stopping, blocked)
                        last = None if count else edge
                    done.wait(0.25)
        except Exception as exc:
            # Failed folds roll back atomically. Let the owner replay them through
            # normal error reporting without interrupting a live native review.
            logging.getLogger(__name__).warning("Codex ingestion deferred to owner (%s)", type(exc).__name__)

    worker = threading.Thread(target=consume, name="codex-open-turns", daemon=True)
    worker.start()
    try:
        yield
    finally:
        done.set()
        worker.join()
