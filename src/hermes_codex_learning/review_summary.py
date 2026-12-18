"""A bounded, redacted explanation for review notifications, separate from execution facts."""
from __future__ import annotations

import re
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar

from .review_input import is_pending_tool_reply
from .enterprise import scrub

MAX_SUMMARY_CHARS = 1200

SUMMARY_PROMPT = (
    "\n\nFinish this same review with a concise explanation in 2–3 sentences, in Simplified Chinese: "
    "the problem or correction that prompted the review, the reusable conclusion with its supporting "
    "evidence, and its applicability or limitations. Summarize only the supplied evidence; if it "
    "contains only workflow metadata, say that task-specific evidence is unavailable. Do not repeat "
    "the full memory/skill changes, include private reasoning, or call tools just to prepare this "
    "explanation. Publication and subsequent task validation are reported separately from execution "
    "receipts; do not claim that they have occurred."
)

_PROJECT_MEMORY_PROMPT = (
    "\n\nWorkspace boundary: MEMORY.md belongs to this project. USER.md proposals require "
    "the user's own verbatim, explicitly ongoing personal default, including scope and exceptions, "
    "and human review. One-off requests and assistant suggestions do not qualify."
)
_PROJECT_SKILL_PROMPT = (
    "\n\nWorkspace boundary: respect read_only and ownership refusals. Keep project-only methods "
    "in an owned project skill. Only portable methods may declare learning_scope: global_candidate "
    "for publication review. Never include personal defaults or project-specific details in shared "
    "skills, descriptions or attachments. Leave findings outside this review's scope in the evidence."
)

_ROUTED_REQUESTS = ContextVar("routed_review_requests", default=None)
_SCOPED_REVIEW = ContextVar("project_review", default=False)


def review_tool_guard(*, tool_name=None, **event):
    """Keep file access on the same published snapshots as the scoped skill tools."""
    if _SCOPED_REVIEW.get() and tool_name in {"read_file", "search_files"}:
        return {"action": "block", "message": "Project review requires skill_view. "
                "For attachments use skill_view(name, file_path=...). Do not retry raw file access."}
    return preference_guard(tool_name=tool_name, **event)


@contextmanager
def routed_requests(handle, history, settings):
    from .review_relevance import task_evidence
    evidence, _ = task_evidence(history)
    messages = [v["text"] for v in evidence.values()
                if (v["role"], v["scope"], v["kind"]) == ("user", "own", "request")]
    token = _ROUTED_REQUESTS.set((handle, messages, settings, {}))
    try:
        yield
    finally:
        _ROUTED_REQUESTS.reset(token)


def preference_guard(*, session_id=None, tool_name=None, args=None, **_):
    context = _ROUTED_REQUESTS.get()
    if (context is None or context[0] != session_id or tool_name != "memory" or not isinstance(args, dict)
            or args.get("target") != "user"):
        return None
    ops = args.get("operations") or [args]
    if not isinstance(ops, list):
        return None
    from .routing_audit import confirmed_preference
    from tools import write_approval
    _, messages, settings, verified = context
    for op in ops:
        content = op.get("content") if isinstance(op, dict) else None
        if (not isinstance(content, str) or not content.strip() or op.get("action") != "add"
                or not any(content in t for t in messages)):
            return {"action": "block", "message": "个人偏好待审需要用户本人明确表达的长期原话，保留适用范围和例外。一次性要求留在会话。"}
        if any(p.get("target") == "user" and any(o.get("action") == "add" and o.get("content") == content
               for o in p.get("operations") or [p]) for p in
               (r["payload"] for r in write_approval.list_pending("memory"))):
            return {"action": "block", "message": "这条个人偏好已在待审队列中，请继续处理其他条目。"}
        if content not in verified:
            verified[content] = confirmed_preference(settings, content, messages)
        if not verified[content]:
            return {"action": "block", "message": "原话及其上下文未能确认完整的长期个人偏好。保留来源证据，继续处理其他条目。"}
    return None


def summary_text(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    # Redact before clipping so a cut credential cannot escape the existing filter.
    text = scrub(value).strip()
    # Chinese prose can touch a key without a Unicode word boundary.
    text = re.sub(r"\b(?:sk-[a-zA-Z0-9_-]{12,}|gh[pousr]_[a-zA-Z0-9_]{16,})",
                  "[REDACTED]", text, flags=re.ASCII)
    if is_pending_tool_reply(text) or text.lstrip("⚠️ ").startswith("No reply:"):
        return None
    if len(text) > MAX_SUMMARY_CHARS:
        text = text[:MAX_SUMMARY_CHARS - 1].rstrip() + "…"
    return text


def _final_summary(result) -> str | None:
    if not isinstance(result, dict) or any(result.get(key) for key in ("failed", "interrupted", "error")):
        return None
    return summary_text(result.get("final_response"))


class _ReviewSummary:
    def __init__(self):
        self.handle = None
        self.current = None

    @contextmanager
    def capture(self, handle):
        previous = self.handle, self.current
        self.handle, self.current = handle, {"text": None}
        try:
            yield self.current
        finally:
            self.handle, self.current = previous


@contextmanager
def capture_review_summary(api, handle):
    """Keep the explanation in the notification path, outside native receipts and MCP state."""
    runtime = getattr(getattr(api, "_service", None), "runtime", None)
    collector = getattr(runtime, "_notice_review_summary", None)
    if not isinstance(collector, _ReviewSummary):
        yield {"text": None}
        return
    with collector.capture(handle) as captured:
        yield captured


def install_summary_capture(runtime, settings=None) -> None:
    """Extend the selected native prompt without changing the native trigger or tool scope."""
    from .scheduling import REVIEW_REASONS
    from .skill_growth import GUIDANCE, constrain_writes
    from .workflow import EXECUTOR

    if isinstance(getattr(runtime, "_notice_review_summary", None), _ReviewSummary):
        return
    collector = runtime._notice_review_summary = _ReviewSummary()
    scoped_storage = settings is not None and settings.uses_scoped_storage

    @contextmanager
    def review_context(parent, history, prompt, st, intent, source):
        handle = parent.session_id
        collect = collector.handle == handle
        automatic = intent.get("reason") in REVIEW_REASONS and not intent.get("request_id")
        workflow = source.get("executor") == EXECUTOR
        project = None
        if scoped_storage and not workflow:
            from agent.shared_learning_scope import current
            scope = current.get()
            if scope:
                project = scope.project

        # Hermes owns the base prompt, retry/focus suffix and dispatch whitelist.
        # In particular, enabling memory in the profile never promotes a skill nudge.
        with ExitStack() as guards:
            if project:
                guards.callback(_SCOPED_REVIEW.reset, _SCOPED_REVIEW.set(True))
                prompt += ("\n\nFor project isolation, use skill_view for skills and attachments, and "
                           "skills_list where available. Raw file reads and searches are unavailable here.")
            if automatic and intent.get("skills"):
                guards.enter_context(constrain_writes())
                if not workflow:
                    prompt += GUIDANCE
            if project and intent.get("skills"):
                prompt += _PROJECT_SKILL_PROMPT
            if project and intent.get("memory"):
                if parent._memory_enabled or parent._user_profile_enabled:
                    prompt += _PROJECT_MEMORY_PROMPT
                if automatic and not settings.data_policy:
                    guards.enter_context(routed_requests(handle, history, settings))
                if automatic and parent._memory_enabled:
                    from .memory_admission import GUIDANCE as MEMORY_GUIDANCE, admit_writes
                    prompt += MEMORY_GUIDANCE
                    refusals = collector.current.setdefault("memory_refusals", []) if collect else None
                    guards.enter_context(admit_writes(settings, project, history, audit_log=refusals))
            yield prompt + SUMMARY_PROMPT if collect else prompt
        if collect:
            collector.current["text"] = _final_summary(st.result)

    if hasattr(runtime, "review_context"):
        runtime.review_context = review_context
    else:
        _install_legacy_context(runtime, review_context, scoped_storage)


def _install_legacy_context(runtime, review_context, scoped_storage):
    """Older pinned adapters lack the per-runtime context. Keep their serial fallback local."""
    from agent import background_review
    native_review = runtime.review

    @contextmanager
    def scoped_catalog():
        if not scoped_storage:
            yield
            return
        from agent.shared_learning_scope import current
        scope = current.get()
        if getattr(scope, "visible_skill", None) is None:
            yield
            return
        # Older adapters only filter skills_list/skill_view. The system prompt
        # would otherwise consume the unscoped profile-wide disk snapshot.
        from agent import prompt_builder
        original = prompt_builder.build_skills_system_prompt

        def filtered(*args, **kwargs):
            return "" if current.get() is scope else original(*args, **kwargs)

        prompt_builder.build_skills_system_prompt = filtered
        try:
            yield
        finally:
            prompt_builder.build_skills_system_prompt = original

    def review(handle, source, messages, intent):
        native_fork = background_review._run_review_fork

        def fork(parent, history, prompt, task_cfg, review_run, st, review_memory=False, explicit=False):
            if parent.session_id != handle:
                return native_fork(parent, history, prompt, task_cfg, review_run, st, review_memory, explicit)
            selected = {**intent, "memory": review_memory}
            with review_context(parent, history, prompt, st, selected, source) as effective:
                return native_fork(parent, history, effective, task_cfg, review_run, st, review_memory, explicit)

        background_review._run_review_fork = fork
        try:
            with scoped_catalog():
                return native_review(handle, source, messages, intent)
        finally:
            background_review._run_review_fork = native_fork

    runtime.review = review
