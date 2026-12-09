"""Shared input validation and durable reply processing for review discussions."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import re
import threading
import time

from .enterprise import explicitly_restricted
from .store import ReadStore, Store, digest, dumps, redact

MAX_COMMENT = 2000
MAX_REPLY = 3600


def clean_comment(value, *, required=False):
    if value is None and not required:
        return ""
    if not isinstance(value, str) or len(value) > MAX_COMMENT:
        raise ValueError("审批意见最多可填写 2000 字。")
    text = value.strip()
    if required and not text:
        raise ValueError("请先填写审批意见或问题。")
    if "\x00" in text or explicitly_restricted(text) or redact(text) != text:
        raise ValueError("请移除意见中的凭据或受限材料后再提交。")
    return text


def message_id(project, subject, revision, action, text, request_id):
    if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", request_id)):
        raise ValueError("审批意见请求标识无效。")
    return digest([project, subject, revision, action, request_id if request_id else text])


def native_reply(request, prompt, *, max_tokens=1600):
    from agent.auxiliary_client import call_llm

    response = call_llm(task="approval", messages=[{"role": "system", "content": prompt},
                        {"role": "user", "content": dumps(request)}], temperature=0, max_tokens=max_tokens,
                        timeout=45, reasoning_config={"enabled": False})
    raw = response.choices[0].message.content.strip()
    fence = chr(96) * 3
    if raw.startswith(fence + "json") and raw.endswith(fence):
        raw = raw[7:-3].strip()
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Invalid discussion response")
    return {**value, "model": str(getattr(response, "model", "") or "")[:120]}


def checked_answer(result):
    answer = result.get("answer") if isinstance(result, dict) else None
    if not isinstance(answer, str) or not 1 <= len(answer.strip()) <= MAX_REPLY or explicitly_restricted(answer):
        raise ValueError("Invalid discussion answer")
    return redact(answer.strip()), str(result.get("model") or "")[:120]


class TopicUnavailable(Exception):
    """The pinned review context can no longer be used for an answer."""


class ReplyQueue:
    """Process one reply at a time, in order within each discussion."""

    def __init__(self, table, topic_fields, reply, *, thread_name):
        self.table = table
        self.topic_fields = topic_fields
        self.reply = reply
        same_topic = " AND ".join(f"prior.{field}=f.{field}" for field in topic_fields)
        self.next_turn = (f"SELECT f.* FROM {table} f WHERE f.state='queued' AND f.due<=? "
                          f"AND NOT EXISTS (SELECT 1 FROM {table} prior WHERE {same_topic} "
                          "AND prior.rowid<f.rowid AND prior.state='queued') ORDER BY f.created,f.rowid LIMIT 1")
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=thread_name)
        self.lock = threading.Lock()
        self.future = None
        self.running = False

    def wake(self, settings, store):
        with self.lock:
            if self.running and self.future and not self.future.done():
                return
            if store.db.execute(self.next_turn, (time.time(),)).fetchone():
                self.running = True
                self.future = self.pool.submit(self.run, settings)

    def run(self, settings):
        with closing(Store(settings.state)) as store:
            while True:
                with self.lock:
                    row = store.db.execute(self.next_turn, (time.time(),)).fetchone()
                    if row is None:
                        self.running = False
                        return
                try:
                    with closing(ReadStore(settings.state)) as view:
                        response = self.reply(settings, view, row, self.prior_turns(view, row))
                except TopicUnavailable:
                    with store.db:
                        store.db.execute(f"UPDATE {self.table} SET state='unavailable' WHERE id=?", (row["id"],))
                except Exception:
                    attempts = row["attempts"] + 1
                    with store.db:
                        store.db.execute(f"UPDATE {self.table} SET attempts=?,state=?,due=? WHERE id=?",
                                         (attempts, "failed" if attempts >= 3 else "queued",
                                          time.time() + 30 * attempts, row["id"]))
                else:
                    with store.db:
                        self.save_reply(store, row["id"], response)

    def prior_turns(self, store, row):
        topic = " AND ".join(f"{field}=?" for field in self.topic_fields)
        prior = store.db.execute(f"SELECT * FROM {self.table} WHERE {topic} AND rowid < "
                                 f"(SELECT rowid FROM {self.table} WHERE id=?) ORDER BY rowid DESC LIMIT 10",
                                 (*(row[field] for field in self.topic_fields), row["id"])).fetchall()
        return list(reversed(prior))

    def save_reply(self, store, identifier, response):
        answer, model = response
        store.db.execute(f"UPDATE {self.table} SET state='answered',answer=?,model=? WHERE id=?",
                         (answer, model, identifier))

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
