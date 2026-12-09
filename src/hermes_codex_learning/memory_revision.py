"""Revise one proposed memory operation while keeping the native pending identity."""
from __future__ import annotations

import stat

from .store import digest


def revised_record(record, index, entry, message_id):
    payload = record["payload"]
    batch = payload["action"] == "batch"
    operations = list(payload["operations"]) if batch else [payload]
    old = operations[index]
    if old["action"] == "add":
        substitute = {"action": "add", "content": entry}
    else:
        before = old["matched_entry"]
        substitute = {"action": "replace", "matched_entry": before, "old_text": before, "content": entry}
    operations[index] = substitute
    revised = {**payload, "operations": operations} if batch else {**substitute, "target": payload["target"]}
    # Include the chosen reply so a later return to an earlier wording is still a new revision.
    return {**record, "action": revised["action"], "payload": revised, "summary": "",
            "review_suggestion": message_id}


def read_pending(path, identifier):
    from tools import write_approval as native

    if any(part.is_symlink() for part in (path.parent.parent, path.parent, path)):
        raise PermissionError("待审提案路径不可用。")
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise PermissionError("待审提案路径不可用。")
    current = native.get_pending(native.MEMORY, identifier)
    if not current or current.get("id") != identifier:
        raise OSError("无法读取待审提案。")
    return current


def replace_pending(path, identifier, old_revision, updated):
    from utils import atomic_json_write

    if digest(read_pending(path, identifier)) != old_revision:
        raise ValueError("待审提案已变化，请刷新后再采用建议。")
    atomic_json_write(path, updated)
    if read_pending(path, identifier) != updated:
        raise RuntimeError("待审提案的更新未能读回，请刷新后核对。")


def validate_pending(updated, *, on_over_budget=None):
    from tools.memory_tool import load_on_disk_store
    from tools.memory_tool_store import FAILURE_CLASS

    payload = updated["payload"]
    operations = payload["operations"] if payload["action"] == "batch" else [
        {key: value for key, value in payload.items() if key != "target"}]
    token = FAILURE_CLASS.set("other")
    try:
        check = load_on_disk_store().resolve_batch_entries(payload["target"], operations)
        failure = FAILURE_CLASS.get()
    finally:
        FAILURE_CLASS.reset(token)
    if not check.get("success"):
        if failure == "over_budget":
            if on_over_budget is not None:
                return on_over_budget()
            raise ValueError("改写后整份提案超出记忆容量，请让 Hermes 给出更短的建议。")
        if failure in {"stale_entry", "no_match"}:
            raise ValueError("原条目已变化，或这项改写会影响同批次的另一项修改。请重新核对提案。")
        raise ValueError("这项改写未通过原生记忆校验，待审提案已保留。")


def write_pending(path, identifier, old_revision, updated, *, on_over_budget=None):
    """Call under the bridge approval lock, with the native scope already bound."""
    if digest(read_pending(path, identifier)) != old_revision:
        raise ValueError("待审提案已变化，请刷新后再采用建议。")
    compaction = validate_pending(updated, on_over_budget=on_over_budget)
    replace_pending(path, identifier, old_revision, updated)
    return compaction
