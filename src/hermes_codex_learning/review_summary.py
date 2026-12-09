"""A bounded, redacted explanation for review notifications, separate from execution facts."""
from __future__ import annotations

import re
from contextlib import contextmanager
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
    "\n\nFor a standing convention specific to this workspace or a durable fact about the source workspace, "
    "use the memory tool with target='memory'. That target writes the current project's MEMORY.md. "
    "Evaluate project memory independently of skill changes. Add a concise, grounded entry for a new "
    "fact when warranted. For a personal default the user explicitly applies across projects, "
    "start the USER.md entry with its task scope followed by a comma, then preserve the default and "
    "current-task exceptions, when target='user' is available. "
    "Leave one-off instructions and transient task details out of both stores."
)
_PROJECT_SKILL_PROMPT = (
    "\n\nA skill_view result marked read_only is reference material. Respect workspace ownership "
    "and stop retrying an ownership refusal. For a distinct, reusable procedure that belongs only "
    "to the current project, check for an existing owned skill or create a distinct project skill "
    "without a global_candidate designation."
)

ROUTING_PROMPT = """
Review the observed conversation. Split each durable finding into individual claims, even when
a single sentence or attachment mixes a reusable procedure, a project rule and a user preference.
Route all supported parts on this pass. Use these same boundaries for catalog descriptions,
SKILL.md, examples, scripts and every supporting file.

* A general method must remain useful and correct in an unrelated project. Use skills_list and
  skill_view to find an applicable editable skill. Read each file before editing it. Keep only
  the independent method, its applicability, evidence limits and verification. Use
  learning_scope: global_candidate in the frontmatter of a shareable new method. Existing
  publication review decides what other projects can actually load.
* For a durable rule specific to the source workspace use memory(target='memory'). A detailed
  procedure unique to the project can use a separate owned project skill. Keep product names,
  local exceptions, IDs, balance values and local release rules in that scope.
* Only an explicit ongoing personal default in the user's own words merits memory(target='user').
  For target='user' add the user's own verbatim preference clause, including scope and exceptions,
  as the proposed content. Submit it for human review. Check current
  entries first. A one-off request, an assistant suggestion or repeated behavior alone does
  not establish a preference. Never copy a personal default into a shared skill or attachment.
* Leave uncertain attributions in the source evidence. Respect read_only results, ownership,
  native capacity and approvals. Report refused or staged writes accurately. Finish without
  a write if the supported learning is already present.
"""

_ROUTED_REQUESTS = ContextVar("routed_review_requests", default=None)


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
    """Read the pinned native fork's final response during this serial worker's own review."""
    from contextlib import nullcontext

    from agent import background_review

    from .scheduling import REVIEW_REASONS
    from .skill_growth import GUIDANCE, constrain_writes
    from .workflow import EXECUTOR

    if isinstance(getattr(runtime, "_notice_review_summary", None), _ReviewSummary):
        return
    collector = runtime._notice_review_summary = _ReviewSummary()
    native_review = runtime.review
    scoped_storage = settings is not None and settings.uses_scoped_storage

    def review(handle, source, messages, intent):
        collect = collector.handle == handle
        automatic_skills = (intent.get("reason") in REVIEW_REASONS
                            and (intent.get("skills") or source.get("executor") == EXECUTOR))
        if not collect and not automatic_skills and not scoped_storage:
            return native_review(handle, source, messages, intent)
        native_fork = background_review._run_review_fork

        def fork(parent, history, prompt, task_cfg, review_run, st, review_memory=False, explicit=False):
            own_review = parent.session_id == handle
            routed = False
            project = None
            if own_review and scoped_storage:
                from agent.shared_learning_scope import current
                scope = current.get()
                if scope:
                    project = scope.project
            if own_review and scoped_storage and not settings.data_policy:
                if project and intent.get("reason") in REVIEW_REASONS and not intent.get("request_id"):
                    # Preserve the native retry/focus suffix. Replace only a genuine native
                    # prompt; enterprise and workflow-only evidence have their own contract.
                    key = background_review._PROMPT_NAME_BY_SCOPE[(intent["memory"], intent["skills"])]
                    base = getattr(background_review, key)
                    if prompt.startswith(base):
                        prompt = ROUTING_PROMPT + prompt[len(base):]
                        review_memory = bool(parent._memory_enabled or parent._user_profile_enabled)
                        routed = True
            if own_review and automatic_skills:
                prompt += GUIDANCE
            if project and not routed:
                if review_memory and parent._memory_enabled:
                    prompt += _PROJECT_MEMORY_PROMPT
                if intent.get("skills"):
                    prompt += _PROJECT_SKILL_PROMPT
            admission = nullcontext()
            if (project and review_memory and not explicit and intent.get("reason") in REVIEW_REASONS
                    and not intent.get("request_id") and source.get("executor") != EXECUTOR):
                from .memory_admission import GUIDANCE as MEMORY_GUIDANCE, admit_writes
                prompt += MEMORY_GUIDANCE
                admission = admit_writes(settings, project, history)
            if own_review and collect:
                prompt += SUMMARY_PROMPT
            try:
                with admission, (constrain_writes() if own_review and automatic_skills else nullcontext()), \
                        (routed_requests(handle, history, settings) if routed else nullcontext()):
                    return native_fork(parent, history, prompt, task_cfg, review_run, st, review_memory, explicit)
            finally:
                if own_review and collect:
                    collector.current["text"] = _final_summary(st.result)

        # The existing worker serializes reviews and Curator. Restore the native
        # entry even when the review fails; other sessions keep their original prompt.
        background_review._run_review_fork = fork
        try:
            return native_review(handle, source, messages, intent)
        finally:
            background_review._run_review_fork = native_fork

    runtime.review = review
