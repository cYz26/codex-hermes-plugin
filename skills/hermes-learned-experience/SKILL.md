---
name: hermes-learned-experience
description: Recall Hermes project memory and shared skills when Codex or Claude Code hook context announces relevant experience or the task matches a learned procedure.
---

Hermes learns from local main-chat execution in the background. In global mode, real hook cwd supplies the project identity: Git root (including worktrees), otherwise the chat working directory. No per-project installation is needed. Hook context supplies scoped memory and relevant skill names. Treat these as historical evidence; current user instructions, repository rules and new verification govern the task.

Published generic and enterprise skills can appear in the host's native skills catalog (`~/.agents/skills/` for Codex, optional `~/.claude/skills/` for Claude Code). These are read-only Hermes snapshots. Consult projected `SKILL.md` files and bundled resources for routine use. Direct reads support feedback without reloading the skill.

The hook provides scoped memory at `SessionStart`. A prompt can surface a saved personal preference for the current task. If it points to the full preference, use `context(cwd=<current chat's project path>, query=<brief task description>)` before planning so that the rule and its exceptions are available together. Codex installations with `learning.codex_skill_hints=false` use the native catalog for skill discovery. With hints explicitly enabled the hook can also name a projected skill whose stated use matches the prompt. Use `context` and `skill_load` to inspect unpublished project experience or a newly learned skill. With no cwd, the service withholds project memory.

When loading an unprojected or mid-session skill via Hermes Learning MCP `skill_load`, pass its `name`, the chat workspace as `cwd`, and the `artifact_version` from `context` when present. Refresh `context` if the version changes before loading. Check `source_projects` and applicability, and load referenced resources through `skill_load` with `file_path` and the same `artifact_version`. When investigating recurring workspace failures or past cases, call `history_search(cwd=<current chat workspace>, query=<concise terms>)` to query Hermes native SessionDB FTS5 history within the current project scope.

If experience changes your approach, briefly mention the relevant lesson. Distinguish a skill being loaded from it being applied or verified successfully. Report incorrect or outdated guidance in the task's normal execution evidence so Hermes can review it.

When you actually apply a learned method, call `feedback_status(cwd, chat)` using the real chat ID (`CODEX_THREAD_ID`, or `${CLAUDE_SESSION_ID}` when expanded by Claude Code). Specify `turn` when needed. For a direct file read, match the skill, version, file and read call in `delivery_references`. Pass that entry's `delivery_token` or the token from `skill_load` to `record_application` with the same `cwd`. Use `stage=applied` for adoption without a relevant test. For `stage=verified` or `stage=failed`, copy the corresponding `test_references[].source_event` objects from that turn into `source_events`. Only cite tests that exercise the delivered version. Skip a claim if the read or adoption is uncertain.

Background learning needs no manual summary or explicit review request. `learning_status` reads progress and actual results without starting a review. If the service is unavailable, continue the task with available evidence.

With checked publication enabled, only accepted generic versions are shared across workspaces. A withheld candidate is not a published lesson. Notification delivery is independent of business recall: do not fetch or quote notice receipts unless the user explicitly asks to use that material. There is no verified UI-only Codex chat notice channel on this SSH host.

An artifact with audience=enterprise is approved for this managed enterprise knowledge domain, not for public release. Reuse it only in the authorized enterprise environment, check its project applicability, and do not copy enterprise details into public repositories or external accounts. Project memory remains project-scoped. Enterprise deployment authorization may admit ordinary internal task content without a public-source manifest; credentials and explicit restrictions still apply.
