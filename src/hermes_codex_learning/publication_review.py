"""Project-scoped review of exact personal-library publication candidates."""
from __future__ import annotations

import json
import time
from pathlib import Path

from .policy import published_resource, sharing_check
from . import publication_discussion as discussion, publication_tiers as tiers
from .review_discussion import clean_comment, message_id
from .store import digest, dumps

UNASSESSED = 'data_classification_unassessed'
APPROVE = 'approve_generic'
KEEP = 'keep_project'
KEPT_REASON = 'operator_kept_in_project'
AUTOMATIC_KEEP = 'automatic_kept_in_project'
ROLLBACKS = 'publication-rollbacks-v1'
ROLLED_BACK = 'publication_rolled_back'
REVIEW_HISTORY_VERSION = 2
STALE = '候选版本、文件、来源或审批策略已变化，请刷新后重新审查。'


def identity(name, value, origins):
    return {'name': name, 'version': value['version'], 'files': value['files'], 'sources': sorted(origins)}


def disposition(review, candidate):
    if review and all(review.get(key) == value for key, value in candidate.items()):
        return review.get('decision')
    return None


def review_for_version(store, candidate, latest):
    """Find the most recent operator decision for this exact native artifact."""
    if disposition(latest, candidate):
        return latest
    rows = store.db.execute(
        "SELECT value FROM meta WHERE key GLOB 'publication-review:*' "
        "AND json_extract(value, '$.name') = ? AND json_extract(value, '$.version') = ? "
        "ORDER BY json_extract(value, '$.at') DESC, rowid DESC",
        (candidate['name'], candidate['version']),
    )
    for (value,) in rows:
        review = json.loads(value)
        if review.get('project') in candidate['sources'] and disposition(review, candidate) in (APPROVE, KEEP):
            return review
    return None


def enabled(settings):
    return settings.checked_publication and not settings.data_policy


def source_requirement(decision):
    """An intervening source wait invalidates older cards for the same bytes."""
    return digest([decision["source_gate"], decision.get("review_candidate"), decision.get("last_operator_review")])


def pending(settings, store, project, *, name=None):
    if not enabled(settings):
        return
    from .publication_guardian import policy
    active = policy(store)
    tiered = active["mode"] in tiers.MODES
    decisions = store.get('publication-decisions', {})
    sources = store.get('knowledge-index-v1', {}).get('skills', {})
    artifacts = store.get('artifact-read-cache', {})
    publications = store.get('publications-v1', {})
    reviews = store.get('publication-reviews-v1', {})
    for skill in [name] if name is not None else sorted(decisions):
        decision = decisions.get(skill, {})
        origins = sources.get(skill, {}).get('projects', [])
        value = artifacts.get(skill, {}).get('artifact')
        if (not origins or origins[0] != project or (not tiered and origins != [project])
                or decision.get("review_epoch") != active["generation"]
                or not value or decision.get('reason') != UNASSESSED
                or not decision.get('review_candidate')):
            continue
        candidate = identity(skill, value, origins)
        previous = publications.get(skill, {}).get('artifact', {})
        review = reviews.get(skill, {})
        processed = disposition(review, candidate)
        if (processed == APPROVE and decision.get("source_gate")
                and review.get("source_requirement") != source_requirement(decision)):
            processed = None
        if (decision['review_candidate'] != digest(candidate)
                or (previous.get('version') == value['version'] and
                    (not tiered or publications[skill]["sources"] == origins))
                or (processed and (not tiered or processed == KEEP or review.get("tier_generation") == active["generation"]))):
            continue
        # Returning to the same policy and bytes must not revive an old approval card.
        binding = [candidate, previous.get('version'), previous.get('files'), active["generation"]]
        if tiered:
            binding.extend([decision["review_tier"], decision["review_category"],
                            tiers.rule(store, skill, origins)])
            if active["mode"] == tiers.DUAL:
                binding.append(tiers.rule(store, skill, origins, "second"))
                if decision.get("source_gate"):
                    binding.append(source_requirement(decision))
        revision = digest(binding)
        yield candidate, revision, value, previous


def revision_reason(decision):
    from .publication_guardian import REASONS
    state = decision.get('revision_state')
    if missing := decision.get("missing"):
        parts = ["暂不共享此版，保留在来源项目。"]
        if "missing_evidence" in missing:
            operation = tiers.CONSEQUENCES[decision["review_category"]]
            parts.append(f"还无法核实「{operation}」的具体依据。请在来源文档中写明实际动作、对象和去向，并补全依据。")
        if len(decision["review_sources"]) > 1:
            parts.append("技能有多个来源，不能跨来源自动写回。")
        if "missing_authority" in missing:
            parts.append("正文首行缺少逐次授权前提，请补上「" + tiers.AUTHORITY + "」。")
        parts.append("来源更新后自动重新审查，第二档须两次独立同意。")
        return "".join(parts)
    if state == 'awaiting_source_revision' and decision.get('needs_authority'):
        reason = '技能有多个来源，无法自动写回。' if len(decision.get("review_sources", [])) > 1 else '无法自动写回来源技能。'
        return reason + "请在来源技能正文首行补上以下前提，再提交新版本。\n" + tiers.AUTHORITY
    return {
        'retry_scheduled': '后台将再次核对证据。',
        'awaiting_source_revision': '等待来源补充可核验的证据或提交修订。',
        'revision_limit': '自动写回后复审仍需修改，已停止自动写回。请修订来源技能并提交新版本。',
        'conflict': '候选或审批状态已更新，旧修订已停止。',
        'failed': '来源技能写回未完成，等待来源修订。',
        'uncertain': '来源写回结果待核对。',
        'pending_review': '来源技能已有原生写入提案。',
    }.get(state, REASONS.get(decision.get('review_reason'), '后台修订'))


def awaiting_evidence(settings, store, project=None):
    """Current, owner-scoped tasks, separate from both approval cards and bounded history."""
    from .publication_followup import BACKGROUND
    from .publication_guardian import policy
    active = policy(store)
    if not enabled(settings) or active["mode"] != tiers.DUAL:
        return
    skills = store.get("knowledge-index-v1", {}).get("skills", {})
    published = store.get("publications-v1", {})
    for name, decision in store.get("publication-decisions", {}).items():
        if (decision.get("reason") != BACKGROUND or not decision.get("missing")
                or decision.get("revision_state") != "awaiting_source_revision"
                or decision.get("review_epoch") != active["generation"]):
            continue
        origins = skills.get(name, {}).get("projects", [])
        if (not origins or (project is not None and origins[0] != project)
                or decision.get("review_sources") != sorted(origins)
                or settings.project_for(origins[0]) != origins[0]):
            continue
        yield {"name": name, "version": decision["version"], "tier": 2,
               "previous_version": published.get(name, {}).get("artifact", {}).get("version"),
               "state": "awaiting_source_revision", "review_id": decision["review_id"],
               "prior_notice": decision.get("review_notice"),
               "category": decision["review_category"], "missing": decision["missing"],
               "reason": revision_reason(decision)}


def list_pending(settings, store, project):
    if not enabled(settings):
        return {'candidates': [], 'decisions': []}
    from .publication_guardian import REASONS
    from .publication_followup import BACKGROUND
    decisions = store.get('publication-decisions', {})
    candidates = []
    for candidate, revision, _, previous in pending(settings, store, project):
        files, old_files = candidate['files'], previous.get('files', {})
        resources = []
        for path in sorted(files.keys() | old_files.keys(), key=lambda path: (path != 'SKILL.md', path)):
            before, after = old_files.get(path), files.get(path)
            change = ('added' if before is None else 'removed' if after is None else
                      'unchanged' if before == after else 'changed')
            resources.append({'path': path, 'change': change, 'sha256': after})
        item = {'name': candidate['name'], 'version': candidate['version'], 'revision': revision,
                'sources': candidate['sources'], 'previous_version': previous.get('version'), 'resources': resources}
        reason = decisions[candidate['name']].get('review_reason')
        if reason:
            item['reason'] = REASONS.get(reason, reason)
        if question := decisions[candidate['name']].get('review_question'):
            item['reason'] = question
        decision = decisions[candidate["name"]]
        if tier := decision.get("review_tier"):
            item.update(tier=tier, tier_label=tiers.LABELS[tier], category=decision["review_category"],
                        can_delegate=tier == 1 and not decision.get("needs_authority"),
                        needs_authority=decision.get("needs_authority", False))
            if item["needs_authority"]:
                item["reason"] = item.get("reason", "") + " 请先在来源技能正文首行补上以下前提，再提交新版本。\n" + tiers.AUTHORITY
        item['can_comment'] = True
        thread = discussion.history(store, project, candidate['name'], topic=discussion.topic_for(store, candidate))
        if thread:
            item['discussion'] = thread
        candidates.append(item)
    publications = store.get('publications-v1', {})
    reviews = store.get('publication-reviews-v1', {})
    recent = []
    for name, review in sorted(reviews.items(), key=lambda item: item[1]['at'], reverse=True):
        if review['project'] != project or project not in review['sources']:
            continue
        version = review['version']
        checked = decisions.get(name, {})
        reason = checked.get('reason')
        if review['decision'] == KEEP:
            state = 'kept_in_project'
        elif publications.get(name, {}).get('artifact', {}).get('version') == version:
            state = 'published'
        elif checked.get('version') == version and reason not in (None, UNASSESSED):
            state = 'withheld'
        else:
            state = 'queued' if checked.get('version') == version and reason == UNASSESSED else 'superseded'
        recent.append({'name': name, 'version': version, 'state': state, 'at': review['at'],
                       **({'reason': reason} if state == 'withheld' else {})})
        if review.get('review_hash'):
            thread = discussion.history(store, project, name, review_hash=review['review_hash'], limit=6)
            if thread:
                recent[-1]['discussion'] = thread
        if len(recent) == 10:
            break
    sources = store.get('knowledge-index-v1', {}).get('skills', {})
    for name, decision in decisions.items():
        origins = sources.get(name, {}).get('projects', [])
        if (decision.get('reason') == BACKGROUND and not decision.get("missing") and origins and origins[0] == project
                and decision.get("review_sources", [project]) == sorted(origins)):
            recent.append({'name': name, 'version': decision['version'], 'state': 'background_revision',
                           'reason': revision_reason(decision), 'revision_state': decision.get('revision_state'),
                           'at': decision.get('review_at', 0)})
        if decision.get('reason') == AUTOMATIC_KEEP and sources.get(name, {}).get('projects') == [project]:
            reason = decision.get('review_reason', '')
            recent.append({'name': name, 'version': decision['version'], 'state': 'automatic_kept',
                           'reason': REASONS.get(reason, reason), 'at': decision.get('review_at', 0),
                           'review_id': decision.get('review_id')})
    result = {'candidates': candidates, 'decisions': sorted(recent, key=lambda item: item['at'], reverse=True)[:10]}
    if tasks := list(awaiting_evidence(settings, store, project)):
        result["awaiting_evidence"] = tasks
    rules = [rule for rule in store.get(tiers.RULES, {}).values() if rule["sources"] and rule["sources"][0] == project]
    if rules:
        result["local_rules"] = [dict(rule, revision=digest(rule)) for rule in rules]
    rollbacks = [target for name, published in publications.items()
                 if (target := rollback_target(store, name, published, project))]
    if rollbacks:
        result['rollbacks'] = rollbacks
    restored = [item for versions in store.get(ROLLBACKS, {}).values() for item in versions.values()
                if item.get('project') == project]
    if restored:
        result['restored'] = sorted(restored, key=lambda item: item['at'], reverse=True)[:10]
    return result


def rollback_target(store, name, publication, project):
    auto = publication.get('check', {}).get('automatic_review')
    if (not isinstance(auto, dict) or not auto.get('id') or 'previous_version' not in auto
            or not publication.get("sources") or publication["sources"][0] != project
            or (publication["sources"] != [project] and auto.get("tier") not in (1, 2))):
        return None
    version = publication['artifact']['version']
    previous = auto['previous_version'] or None
    versions = store.get(ROLLBACKS, {}).get(name, {})
    if previous == version and auto.get("tier") in (1, 2):
        # A source-only change has no distinct bytes to restore.
        previous = None
    if version in versions or previous == version:
        return None
    previous_identity = None
    if previous:
        old = store.get('publication-history:' + name, {}).get(previous, {})
        if ((old.get("sources") != [project] and auto.get("tier") not in (1, 2))
                or old.get('artifact', {}).get('version') != previous
                or old.get('check', {}).get('allowed') is not True or previous in versions
                or store.get('lifecycle-withheld', {}).get(name)
                or store.db.execute('SELECT 1 FROM shared_skill_removals WHERE name=?', (name,)).fetchone()
                or store.db.execute('SELECT 1 FROM withheld_versions WHERE name=? AND version=?',
                                    (name, previous)).fetchone()):
            return None
        previous_identity = identity(name, old['artifact'], old['sources'])
        if auto.get("tier") == 2 and digest(previous_identity) != auto.get("predecessor"):
            return None
    return {'name': name, 'version': version, 'previous_version': previous, 'automatic_review': auto['id'],
            'revision': digest([identity(name, publication['artifact'], publication['sources']), previous_identity, auto['id']])}


def verified_predecessor(settings, store, name, publication):
    """A failed transfer document must not revive a different or unreadable historical snapshot."""
    from .publication_guardian import verified_documents

    target = rollback_target(store, name, publication, publication["sources"][0])
    if target and target["previous_version"]:
        previous = store.get("publication-history:" + name, {})[target["previous_version"]]
        if verified_documents(settings, previous["artifact"])[1] is None:
            return previous
    return None


def restrict_rule(settings, store, project, name, revision):
    if not enabled(settings) or not isinstance(name, str) or not isinstance(revision, str):
        raise ValueError(STALE)
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        for rule in store.get(tiers.RULES, {}).values():
            if (rule["name"] == name and rule["sources"][:1] == [project]
                    and rule["state"] == "automatic" and digest(rule) == revision):
                tiers.set_rule(store, rule, "manual", "operator-restriction:" + revision)
                return {"name": name, "local_rule": "manual"}
        raise ValueError(STALE)


def rollback(settings, store, project, name, revision):
    """Withdraw this exact automatic publication and restore its predecessor when one exists."""
    if not enabled(settings) or not isinstance(name, str) or not isinstance(revision, str):
        raise ValueError(STALE)
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        publications = store.get('publications-v1', {})
        publication = publications.get(name, {})
        target = rollback_target(store, name, publication, project)
        if not target or target['revision'] != revision:
            raise ValueError('共享版本已变化，请刷新后重新确认回滚。')
        history_key = 'publication-history:' + name
        history = store.get(history_key, {})
        previous = target['previous_version']
        if previous:
            restored = history[previous]
            artifact = restored['artifact']
            root = Path(artifact['resource_dir'])
            if root.is_symlink() or root.resolve().parent != (settings.home / 'learning/artifacts').resolve():
                raise ValueError('上一个共享版本的快照无法验证。')
            try:
                for path in artifact['files']:
                    published_resource(restored, path)
            except (OSError, ValueError):
                raise ValueError('上一个共享版本的快照无法验证。') from None
            publications[name] = restored
        else:
            del publications[name]
        result = {**target, 'state': 'rolled_back', 'project': project, 'at': time.time()}
        # Withholding, policy tightening and restoring the publication commit together.
        evidence = "rollback:" + revision
        store.db.execute("INSERT OR IGNORE INTO withheld_versions VALUES (?,?,?)",
                         (name, target["version"], evidence))
        group = "second" if publication["check"]["automatic_review"].get("tier") == 2 else "local"
        tiers.set_rule(store, identity(name, publication["artifact"], publication["sources"]), "manual", evidence,
                       group=group)
        rollbacks = store.get(ROLLBACKS, {})
        rollbacks.setdefault(name, {})[target['version']] = result
        history[target['version']] = {**publication, 'retired_at': result['at']}
        decisions = store.get('publication-decisions', {})
        if decisions.get(name, {}).get('version') == target['version']:
            decisions[name] = {'allowed': False, 'reason': ROLLED_BACK, 'version': target['version'],
                               'review_tier': 3, 'review_category': 'withdrawn'}
        aliases = {alias: source for alias, source in store.get('publication-aliases', {}).items()
                   if source != name}
        updates = {'publications-v1': publications, history_key: history, ROLLBACKS: rollbacks,
                   'publication-decisions': decisions, 'publication-aliases': aliases,
                   'publication-context-version': None, 'publication-notified:' + name: previous}
        store.db.executemany('INSERT OR REPLACE INTO meta VALUES (?,?)',
                             [(key, dumps(value)) for key, value in updates.items()])
        return result


def current_candidate(settings, store, project, name, revision):
    if not isinstance(name, str) or not name or not isinstance(revision, str):
        raise ValueError(STALE)
    item = next(pending(settings, store, project, name=name), None)
    if item is None or item[1] != revision:
        raise ValueError(STALE)
    return item


def preview_file(settings, store, project, name, revision, path):
    _, _, value, previous = current_candidate(settings, store, project, name, revision)
    if not isinstance(path, str) or not path or path not in value['files'].keys() | previous.get('files', {}).keys():
        raise ValueError('这个文件不在待审清单中。')
    try:
        after = published_resource({'artifact': value}, path)['content'] if path in value['files'] else None
    except (OSError, ValueError) as exc:
        raise ValueError(STALE) from exc
    before = None
    if path in previous.get('files', {}):
        try:
            before = published_resource({'artifact': previous}, path)['content']
        except (OSError, ValueError):
            return {'before': None, 'after': after, 'previous_unavailable': True}
    return {'before': before, 'after': after}


def verify_candidate(settings, store, name, value, origins):
    if not Path(value['resource_dir']).resolve().is_relative_to((settings.home / 'learning/artifacts').resolve()):
        raise ValueError('Candidate is outside the native artifact directory')
    from .enterprise import boundary as enterprise_boundary, is_trusted_local
    trusted_local = is_trusted_local(settings.data_policy)
    enterprise = enterprise_boundary(settings.data_policy)
    intent = store.get('native-candidate-intents', {}).get(name, {})
    native_review_candidate = trusted_local or (settings.review_protocol == 'native' and bool(enterprise))
    check = sharing_check(value, origins, [], executable_candidate=settings.quality_checks,
                          enterprise=bool(enterprise or trusted_local),
                          native_candidate=native_review_candidate or (intent.get('version') == value['version'] and bool(intent.get('sources'))),
                          allow_absolute_paths=trusted_local)
    if not check['allowed']:
        raise ValueError('Candidate failed sharing checks: ' + check['reason'])


def record(store, project, review, *, dry_run=False):
    approvals = store.get('publication-reviews-v1', {})
    name, version = review['name'], review['version']
    saved = approvals.get(name)
    decision = disposition(saved, {key: review[key] for key in ('name', 'version', 'files', 'sources')})
    if (decision == APPROVE and review.get("tier_generation")
            and (saved.get("tier_generation") != review["tier_generation"] or
                 review.get("source_requirement") and saved.get("source_requirement") != review["source_requirement"])):
        decision = None
    if decision and decision != review['decision']:
        raise ValueError('这个版本已处理，请刷新查看结果。')
    review_hash = saved['review_hash'] if decision else digest(review)
    state = 'preview' if dry_run else 'queued' if review['decision'] == APPROVE else 'kept_in_project'
    if not dry_run and not decision:
        approvals[name] = {**review, 'review_hash': review_hash, 'at': time.time(), 'project': project}
        store.db.executemany('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                             [('publication-review:' + review_hash, dumps(approvals[name])),
                              ('publication-reviews-v1', dumps(approvals))])
        current = store.get('publication-decisions', {}).get(name, {})
        if current.get('version') == version:
            candidate = {key: review[key] for key in ('name', 'version', 'files', 'sources')}
            store.db.execute('UPDATE publication_feedback SET decision=?,review_hash=? '
                             'WHERE project=? AND name=? AND topic=? AND review_hash IS NULL',
                             (review['decision'], review_hash, project, name, discussion.topic_for(store, candidate)))
    return {'state': state, 'name': name, 'version': version, 'review_hash': review_hash,
            'publication': 'not_inferred'}


def decide(settings, store, project, name, revision, decision, read_current, *, comment=None, request_id=None):
    if decision not in (APPROVE, KEEP, tiers.DELEGATE, discussion.COMMENT):
        raise ValueError('需要明确批准共享或保留在本项目。')
    if not enabled(settings):
        raise ValueError('当前部署未启用个人技能共享审批。')
    text = clean_comment(comment, required=decision == discussion.COMMENT)
    identifier = message_id(project, name, revision, decision, text, request_id)
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        existing = store.db.execute('SELECT * FROM publication_feedback WHERE id=?', (identifier,)).fetchone()
        if existing:
            if existing['comment'] != text:
                raise ValueError('同一请求标识已用于其他审批意见。')
            return discussion.receipt(existing)
        candidate, _, _, previous = current_candidate(settings, store, project, name, revision)
        value = read_current(name)
        if identity(name, value, candidate['sources']) != candidate:
            raise ValueError(STALE)
        verify_candidate(settings, store, name, value, candidate['sources'])
        if (store.get('lifecycle-withheld', {}).get(name) or store.db.execute(
                'SELECT 1 FROM withheld_versions WHERE name=? AND version=?', (name, candidate['version'])).fetchone()):
            raise ValueError(STALE)
        if text:
            from .publication_guardian import comparison_baseline, policy
            published = store.get('publications-v1', {}).get(name)
            baseline = comparison_baseline(store, name, published, candidate["sources"], policy(store)["mode"])
            discussion.append(store, project, candidate, revision, identifier, decision, text, previous, baseline)
        if decision == discussion.COMMENT:
            return {'state': 'comment_saved', 'answer_state': 'queued', 'message_id': identifier,
                    'name': name, 'version': candidate['version']}
        from .publication_guardian import policy
        active = policy(store)
        check = store.get("publication-decisions", {}).get(name, {})
        delegate = decision == tiers.DELEGATE
        if delegate and (active["mode"] not in tiers.MODES or check.get("review_tier") != 1):
            raise ValueError("只能委托同一来源技能中第一档的本地操作。")
        extra = {}
        if active["mode"] in tiers.MODES:
            if decision != KEEP and check.get("needs_authority"):
                raise ValueError("共享不授予执行权，请先补齐逐次授权前提。")
            extra.update(tier_generation=active["generation"], tier=check["review_tier"], delegate=delegate)
            if active["mode"] == tiers.DUAL and check.get("source_gate"):
                extra["source_requirement"] = source_requirement(check)
        result = record(store, project, {**candidate, **extra, 'decision': APPROVE if delegate else decision,
                                          'note': text or 'Operator decision in scoped publication review',
                                          'evidence': 'desktop-publication-review:' + revision})
        if delegate:
            tiers.set_rule(store, candidate, "automatic", result["review_hash"])
            result["local_rule"] = "automatic"
        if text:
            result['message_id'] = identifier
        return result


def submit(settings, store, project, review, *, dry_run=True):
    if settings.data_policy:
        raise ValueError('Use the configured data assessment policy for this deployment')
    if not isinstance(review, dict) or set(review) != {'name', 'version', 'files', 'sources', 'decision', 'note', 'evidence'}:
        raise ValueError('Provide name, version, full files manifest, sources, decision, note and evidence')
    if any(not isinstance(review.get(key), str) or not review[key].strip() or len(review[key]) > 4000
           for key in ('name', 'version', 'note', 'evidence')):
        raise ValueError('Review identity, note and evidence must be nonempty bounded text')
    if review['decision'] != APPROVE:
        raise ValueError('Use an explicit approval for the operator classification file')
    with store.db:
        if not dry_run:
            store.db.execute('BEGIN IMMEDIATE')
        value = store.get('artifact-read-cache', {}).get(review['name'], {}).get('artifact')
        origins = store.get('knowledge-index-v1', {}).get('skills', {}).get(review['name'], {}).get('projects', [])
        if project not in origins or not value or not disposition(review, identity(review['name'], value, origins)):
            raise ValueError('Candidate version, files or source projects changed; review the current candidate')
        verify_candidate(settings, store, review['name'], value, origins)
        from .publication_guardian import policy
        if policy(store)["mode"] in tiers.MODES:
            raise ValueError("分档模式请通过最新审批卡核对版本与逐次授权前提。")
        return record(store, project, review, dry_run=dry_run)
