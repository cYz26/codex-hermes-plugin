"""Project views of native skill mutations; never rewrite native knowledge or policy."""
from __future__ import annotations

import time
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from contextvars import ContextVar

from .store import dumps

_CURATION_SCOPE = ContextVar('native_curation_scope', default=None)


def _allowed_change(scope, owned, action, name, target):
    if not isinstance(name, str) or not name or Path(name).name != name or ':' in name:
        return False
    if action == 'create' and name not in scope['present']:
        owned.add(name)
    if name not in owned or (target and (not isinstance(target, str) or target not in owned)):
        return False
    archives = scope.get('archives', {})
    # A denied proposal is not a deferred command. The original stays intact
    # until a subsequent native review requests the verified forwarding pair.
    if action == 'delete':
        if target and archives.get(name) == target:
            return True
        if name in scope.get('inputs', ()) and target and target != name:
            scope['pending'][name] = target
        return False
    if name in archives or name in archives.values():
        return False  # Do not change either side of a verified pair mid-run.
    if action == 'remove_file' and name in scope['present']:
        return False
    return True


def curation_tool_guard(*, tool_name, args, **kwargs):
    scope = _CURATION_SCOPE.get()
    if scope is None:
        return None
    denied = {'action': 'block', 'message': 'Use only the supplied, admitted native Curator skills; load them with skill_view.'}
    if not isinstance(args, dict):
        return denied
    if tool_name == 'skill_view':
        return None if isinstance(args.get('name'), str) and args['name'] in scope['owned'] else denied
    if tool_name == 'skills_list':
        return None if 'archives' in scope or scope['present'] <= scope['owned'] else denied
    if tool_name != 'skill_manage':
        return denied
    operations = args.get('operations', [args])
    if not isinstance(operations, list):
        return denied
    owned = set(scope['owned'])
    for op in operations:
        if not isinstance(op, dict):
            return denied
        if not _allowed_change(scope, owned, op.get('action'), op.get('name') or args.get('name'),
                               op.get('absorbed_into')):
            if op.get('action') == 'delete':
                return {'action': 'block', 'message': 'Keep the original until the merged version is published '
                        'and the old name and resources resolve to it. Do not retry in this pass.'}
            return denied
    scope['owned'] = owned
    return None


def synchronize(bridge):
    from .enterprise import is_trusted_local
    store = bridge.store
    if not bridge.native_capabilities.get('skill_lifecycle'):
        return
    trusted_local = is_trusted_local(bridge.settings.data_policy)
    cursor = store.get('native-lifecycle-cursor')
    page = bridge.api.read(kind='skill_lifecycle', name=cursor)
    if not page.get('cursor_found', True):
        store.set('native-lifecycle-status', {'state': 'history_gap', 'at': time.time(),
                                             'reason': 'native_ledger_cursor_expired'})
        return  # Do not guess ancestry after the native ledger has been trimmed.
    index = store.get('knowledge-index-v1', {'memory': {}, 'skills': {}})
    skills = index.setdefault('skills', {})
    archived = store.get('archived-skill-origins', {})
    aliases = store.get('native-skill-aliases', {})
    published_aliases = store.get('publication-aliases', {})
    blocked = store.get('lifecycle-withheld', {})
    attestations = store.get('semantic-skill-attestations', {})
    publications = store.get('publications-v1', {})
    pending = store.get('native-curator-pending', {})
    cache = store.get('artifact-read-cache', {})
    for event in page.get('events', []):
        name, action = event['skill'], event['action']
        target = event.get('absorbed_into')
        if action in {'archive', 'delete'}:
            pending.pop(name, None)
            if name in skills:
                archived[name] = {'origin': dict(skills[name]), 'attestation': attestations.get(name, {}),
                                  'version': cache.get(name, publications.get(name, {})).get('artifact', {}).get('version')}
            if target:
                origin = skills.get(name) or archived.get(name, {}).get('origin', {})
                if not origin.get('projects') and not trusted_local:
                    blocked[target] = {'reason': 'unknown_merge_source', 'event': event['id']}
                    continue
                current = skills.setdefault(target, {'projects': []})
                current['projects'] = sorted(set(current['projects']) | set(origin.get('projects', [])))
                current['native_lineage'] = sorted(set(current.get('native_lineage', [])) | {name})
                if not trusted_local:
                    boundaries = {value for value in (
                        attestations.get(name, archived.get(name, {}).get('attestation', {})).get('boundary_id'),
                        attestations.get(target, {}).get('boundary_id'),
                        publications.get(name, {}).get('check', {}).get('boundary_id'),
                        publications.get(target, {}).get('check', {}).get('boundary_id')) if value}
                    if len(boundaries) > 1:
                        blocked[target] = {'reason': 'incompatible_enterprise_boundaries', 'event': event['id']}
                    elif boundaries:
                        # Scope ancestry is not a validation certificate for the new content.
                        attestations[target] = {'boundary_id': boundaries.pop(), 'native_event': event['id']}
                aliases[name] = target
        elif action == 'restore':
            pending.pop(name, None)
            if name in archived:
                skills[name] = dict(archived[name]['origin'])
                if archived[name].get('attestation'):
                    attestations[name] = archived[name]['attestation']
            if name in aliases and published_aliases.get(name) == aliases[name]:
                published_aliases.pop(name, None)
            aliases.pop(name, None)
    values = {'knowledge-index-v1': index, 'archived-skill-origins': archived,
              'native-skill-aliases': aliases, 'lifecycle-withheld': blocked,
              'native-curator-pending': pending,
              'publication-aliases': published_aliases,
              'semantic-skill-attestations': attestations,
              'native-lifecycle-cursor': page.get('cursor', cursor),
              'native-lifecycle-status': {'state': 'catching_up' if page.get('has_more') else 'ready',
                                          'at': time.time(), 'events': len(page.get('events', [])),
                                          'withheld': blocked}}
    with store.db:
        for key, value in values.items():
            store.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, dumps(value)))
    return page


def aliases_for(store, publications):
    links = store.get('native-skill-aliases', {})
    result = {}
    for name in links:
        target, seen = name, set()
        while target in links and target not in seen:
            seen.add(target)
            target = links[target]
        if target not in seen and target in publications:
            result[name] = target
    return result


def recover_archived(bridge, context):
    """Native whole-library rollback may restore packages without restore events."""
    from .native_reads import skill
    store = bridge.store
    index = store.get('knowledge-index-v1', {'skills': {}})
    archived = store.get('archived-skill-origins', {})
    if not archived:
        return
    links = store.get('native-skill-aliases', {})
    published_links = store.get('publication-aliases', {})
    proofs = store.get('semantic-skill-attestations', {})
    for item in context.get('skills', []):
        name = item['name']
        prior = archived.get(name, {})
        if not prior.get('version') or (name in index.get('skills', {}) and name not in links):
            continue
        if skill(bridge.api, name=name)['version'] != prior['version']:
            continue
        index.setdefault('skills', {})[name] = prior['origin']
        if published_links.get(name) == links.get(name):
            published_links.pop(name, None)
        links.pop(name, None)
        if prior.get('attestation'):
            proofs[name] = prior['attestation']
    with store.db:
        for key, value in {'knowledge-index-v1': index, 'native-skill-aliases': links,
                           'publication-aliases': published_links, 'semantic-skill-attestations': proofs}.items():
            store.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, dumps(value)))


def curator_inputs(status):
    from agent.curator import get_disabled_skill_names
    from tools import skill_usage

    disabled = get_disabled_skill_names()
    return {name for name in status.get('managed_skills', [])
            if name not in disabled and not skill_usage.is_bundled(name)
            and not skill_usage.get_record(name).get('pinned')}


def _archive_ready(settings, old, original, target, published, *, preview=False):
    """Exercise an existing or proposed alias through the consumer's publication reader."""
    from .skill_reads import load
    artifact = published['artifact']
    for path, checksum in artifact['files'].items():
        item = load(settings, old, None, path, artifact_version=artifact['version'], issue_delivery=False,
                    _preview_target=target if preview else None)
        if item['name'] != target or item['scope'] != 'global' or item['content_hash'] != checksum:
            return False
    # A rewritten overview is expected. Previous resource paths must still
    # resolve to the original bytes, including references used by older clients.
    return 'SKILL.md' in artifact['files'] and all(
        path == 'SKILL.md' or artifact['files'].get(path) == checksum
        for path, checksum in original['files'].items())


def _curator_plan(bridge, status):
    """Only an approved, current publication can enter the global model pass."""
    from .enterprise import boundary, is_trusted_local
    from .native_reads import skill
    store = bridge.store
    published = store.get('publications-v1', {})
    aliases = store.get('publication-aliases', {})
    pending = store.get('native-curator-pending', {})
    blocked = store.get('lifecycle-withheld', {})
    origins = store.get('knowledge-index-v1', {}).get('skills', {})
    before = {s['name']: s['version'] for s in bridge.api.read(kind='context').get('skills', [])}
    scope = {'owned': set(), 'inputs': set(), 'present': set(before) | set(aliases) | set(origins),
             'source_versions': {}, 'before': before, 'shareable': True, 'archives': {}, 'pending': {}}
    if not bridge.settings.checked_publication:
        return scope, 'curator_checked_publication_required'
    candidates = curator_inputs(status) & set(before)
    excluded = {row[0] for row in store.db.execute('SELECT name FROM shared_skill_removals')}
    withheld = set(map(tuple, store.db.execute('SELECT name,version FROM withheld_versions')))
    scope['present'].update(excluded)
    candidates -= excluded | set(blocked)
    policy = bridge.settings.data_policy
    approved = boundary(policy)
    audience = 'local' if is_trusted_local(policy) else 'enterprise' if approved else 'public'
    proofs = store.get('semantic-skill-attestations', {})
    for name in sorted(candidates & published.keys()):
        record = published[name]
        check = record.get('check', {})
        if (not check.get('allowed') or not record.get('sources') or name in aliases
                or set(record['sources']) != set(origins.get(name, {}).get('projects', []))
                or check.get('audience', 'public') != audience
                or check.get('boundary_id') != (approved or {}).get('id')
                or (proofs.get(name, {}).get('boundary_id') and not approved)):
            continue
        try:
            current = skill(bridge.api, name=name)
        except (ValueError, OSError):
            continue
        version = current['version']
        if version == record['artifact']['version'] and (name, version) not in withheld:
            scope['source_versions'][name] = version
    # Do not archive either end of an ambiguous chain or cycle in the same pass.
    pending_targets = {pair['target'] for pair in pending.values()}
    for name in sorted((candidates & pending.keys()) - pending_targets):
        pair = pending[name]
        target = aliases.get(name, pair.get('target'))
        if (not target or target in pending or target != pair.get('target') or target not in scope['source_versions']
                or scope['source_versions'][target] != pair.get('target_version')):
            continue
        # Normally the durable alias is only created AFTER the confirmed
        # absorbed_into event. Preview it only for a current source and a
        # published Curator output that actually inherited that input.
        preview = name not in aliases
        if preview and (name not in scope['source_versions']
                        or name not in origins.get(target, {}).get('native_curator_inputs', [])):
            continue
        try:
            current = skill(bridge.api, name=name)
            if (current['version'] == pair['source_version'] and (name, current['version']) not in withheld
                    and _archive_ready(bridge.settings, name, current, target, published[target], preview=preview)):
                scope['archives'][name] = target
                scope['source_versions'][name] = current['version']
        except (ValueError, RuntimeError, OSError):
            continue
    reason = curation_admission(bridge, sorted(scope['source_versions']))
    if reason:
        scope['archives'].clear()
        scope['source_versions'].clear()
    scope['inputs'] = set(scope['source_versions'])
    scope['owned'] = set(scope['inputs'])
    return scope, reason or (None if scope['inputs'] else 'curator_no_current_publications')


@contextmanager
def _native_curator_scope(bridge, scope, protected):
    from .shared_storage import native_scope
    from agent.shared_learning_scope import current

    def visible(name):
        return isinstance(name, str) and name in scope['owned']

    def can_edit(action, name, target):
        return 'archives' in scope and _allowed_change(scope, scope['owned'], action, name, target)

    def read(name, file_path=None):
        return None if visible(name) else {'success': False, 'error': 'Not in this Curator pass'}

    with native_scope(bridge.settings, None, (can_edit, visible, read)):
        current.get().curator_protected = frozenset(protected)
        yield


def _legacy_prune(bridge, host_idle):
    """Older native versions cannot narrow the LLM catalogue. Keep native pruning."""
    from agent import curator
    from hermes_cli.plugins_loader import _plugin_home_scope
    service = bridge.api._service
    with _plugin_home_scope(bridge.settings.home), service.lock:
        last = service.db.execute('SELECT MAX(activity) FROM scopes').fetchone()[0]
        idle = min(host_idle, max(0, time.time() - (last or time.time())))
        run = None
        if (curator.should_run_now() and idle >= curator.get_min_idle_hours() * 3600 and curator._claim_run()):
            try:
                run = curator.run_curator_review(synchronous=True, trigger='scheduled', consolidate=False)
            finally:
                curator._release_run_claim()
        return {'curator': run, 'idle_seconds': idle, 'reason': 'curator_scope_upgrade_required'}


def _may_consolidate(status, host_idle):
    """Avoid snapshotting the entire library between native idle intervals."""
    if host_idle < status.get('min_idle_hours', 0) * 3600:
        return False
    try:
        last = datetime.fromisoformat(status['last_run_at'])
    except (TypeError, ValueError, KeyError):
        return False  # Native maintenance seeds the first run.
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return time.time() - last.timestamp() >= status['interval_hours'] * 3600


def maintenance(bridge, **kwargs):
    # Snapshot the native ledger cursor before any native writer runs.
    page = synchronize(bridge)
    if (page and page.get('has_more')) or bridge.store.get('native-lifecycle-status', {}).get('state') == 'history_gap':
        return {'curator': None, 'reason': 'native_lifecycle_reconciliation_required'}
    scope, reason, legacy, status = None, None, False, {}
    pending = bridge.store.get('native-curator-pending', {})
    bridge.store.set('state', 'maintaining')
    bridge.store.set('loop-progress', {'phase':'maintaining', 'scope':'native_library', 'updated_at':time.time()})
    if bridge.native_capabilities.get('skill_lifecycle'):
        status = bridge.api.read(kind='curator_status')
        bridge.store.set('native-curator-status', status)
        if hasattr(bridge, 'latest_activity'):
            activity = bridge.latest_activity()
        else:
            activity = max((row['activity'] for row in bridge.latest_turns()), default=None)
        if activity is not None:
            kwargs['host_idle_seconds'] = max(0, time.time()-activity)
        if status.get('enabled') and not status.get('paused') and status.get('consolidate'):
            legacy = not status.get('scoped_consolidation')
            if legacy:
                reason = 'curator_scope_upgrade_required'
            elif _may_consolidate(status, kwargs.get('host_idle_seconds', float('inf'))):
                scope, reason = _curator_plan(bridge, status)
    token = _CURATION_SCOPE.set(scope)
    if scope:
        bridge.store.set('native-curator-checkpoint', {'before': scope['before'], 'at': time.time()})
    try:
        if legacy:
            result = _legacy_prune(bridge, kwargs.get('host_idle_seconds', float('inf')))
        elif status.get('scoped_consolidation') and (status.get('consolidate') or pending):
            # Even when a native interval boundary is crossed during this call,
            # an unprepared model pass sees no candidates. Native pruning still runs.
            protected = set(pending) | {pair['target'] for pair in pending.values()}
            with _native_curator_scope(bridge, scope or {'owned': set()}, protected):
                result = bridge.api.maintenance(**kwargs)
        else:
            result = bridge.api.maintenance(**kwargs)
    finally:
        _CURATION_SCOPE.reset(token)
    if scope and scope['inputs'] and result.get('curator'):
        inherit_curator_inputs(bridge, scope)
    if scope:
        bridge.store.set('native-curator-checkpoint', None)
    synchronize(bridge)
    if bridge.native_capabilities.get('skill_lifecycle'):
        after = bridge.api.read(kind='curator_status')
        if reason:
            after['deferred_reason'] = reason
        after['pending_archives'] = len(bridge.store.get('native-curator-pending', {}))
        bridge.store.set('native-curator-status', after)
    return result


def inherit_curator_inputs(bridge, scope):
    """Conservative provenance: every admitted input may inform any revised output."""
    from .enterprise import is_trusted_local
    store = bridge.store
    trusted_local = is_trusted_local(bridge.settings.data_policy)
    index = store.get('knowledge-index-v1', {'skills': {}})
    # Only the original library is input evidence; newly created names are outputs.
    inputs = set(scope['before']) & scope['inputs']
    inputs &= set(index.get('skills', {}))
    origins = sorted({p for name in inputs for p in index['skills'][name].get('projects', [])})
    proofs = store.get('semantic-skill-attestations', {})
    publications = store.get('publications-v1', {})
    boundaries = {b for name in inputs for b in (proofs.get(name, {}).get('boundary_id'),
        publications.get(name, {}).get('check', {}).get('boundary_id')) if b}
    blocked = store.get('lifecycle-withheld', {})
    candidates = store.get('native-candidate-intents', {})
    pending = store.get('native-curator-pending', {})
    catalog = bridge.api.read(kind='context').get('skills', [])
    versions = {item['name']: item['version'] for item in catalog}
    for name, target in scope.get('pending', {}).items():
        if (versions.get(name) == scope['before'].get(name) and target in versions
                and name in scope['source_versions']):
            from .native_reads import skill
            pending[name] = {'target': target, 'source_version': scope['source_versions'][name],
                             'target_version': skill(bridge.api, name=target)['version']}
    for item in catalog:
        name = item['name']
        if item['version'] == scope['before'].get(name):
            continue
        if trusted_local:
            index.setdefault('skills', {})[name] = {'projects': origins,
                'native_curator_inputs': sorted(inputs), 'basis': 'admitted_native_curator_inputs'}
            continue
        if not origins or len(boundaries) > 1:
            blocked[name] = {'reason': 'curator_input_scope_unresolved'}
            continue
        index.setdefault('skills', {})[name] = {'projects': origins,
            'native_curator_inputs': sorted(inputs), 'basis': 'admitted_native_curator_inputs'}
        proofs[name] = {'boundary_id': next(iter(boundaries))} if boundaries else {}
        if scope.get('shareable'):
            from .native_reads import skill
            candidates[name] = {'version': skill(bridge.api, name=name)['version'],
                                'sources': scope['source_versions']}
    with store.db:
        for key, value in {'knowledge-index-v1': index, 'semantic-skill-attestations': proofs,
                           'lifecycle-withheld': blocked, 'native-candidate-intents': candidates,
                           'native-curator-pending': pending}.items():
            store.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, dumps(value)))


def reconcile_interrupted_curation(bridge, context):
    checkpoint = bridge.store.get('native-curator-checkpoint')
    if not checkpoint:
        return
    blocked = bridge.store.get('lifecycle-withheld', {})
    for item in context.get('skills', []):
        if item.get('version') != checkpoint['before'].get(item['name']):
            blocked[item['name']] = {'reason': 'native_curator_result_unconfirmed', 'at': checkpoint['at']}
    bridge.store.set('lifecycle-withheld', blocked)
    bridge.store.set('native-curator-interrupted', checkpoint)
    bridge.store.set('native-curator-checkpoint', None)


def curation_admission(bridge, names):
    """Apply the existing content policy to the native library before an LLM sees it."""
    from .native_reads import skill
    from .policy import admit
    from .enterprise import boundary, is_trusted_local
    policy, store = bridge.settings.data_policy, bridge.store
    if not policy:
        return None
    trusted_local = is_trusted_local(policy)
    approved = boundary(policy)
    index = store.get('knowledge-index-v1', {}).get('skills', {})
    proofs = store.get('semantic-skill-attestations', {})
    publications = store.get('publications-v1', {})
    for name in names:
        origins = index.get(name, {}).get('projects', [])
        if not origins and not trusted_local:
            return 'curator_unknown_source'
        if not trusted_local:
            required = {value for value in (proofs.get(name, {}).get('boundary_id'),
                        publications.get(name, {}).get('check', {}).get('boundary_id')) if value}
            if required and (not approved or required != {approved['id']}):
                return 'curator_enterprise_boundary_not_active'
        value = skill(bridge.api, name=name)
        root = Path(value['resource_dir'])
        try:
            resources = {path: (root/path).read_text() for path in value['files']}
        except (OSError, UnicodeError):
            return 'curator_resource_not_assessed'
        for project in (origins or [str(bridge.settings.project)]):
            payload = {'resources': resources}
            assessment = admit(payload, policy, project, purpose='curation')
            if not assessment.get('allowed'):
                return 'curator_' + assessment.get('reason', 'content_not_admitted')
            if assessment.get('payload', payload) != payload:
                return 'curator_resource_requires_redaction'
    return None


def configure(bridge):
    """Apply the explicit operator request on the write owner, preserving scope."""
    from .enterprise import MODE, boundary, make_boundary
    from .store import atomic_json
    policy, store = bridge.settings.data_policy, bridge.store
    request = store.get('native-curator-config-request', {})
    status = bridge.api.read(kind='curator_status')
    approved = boundary(policy)
    record = None
    if policy.get('mode') == MODE:
        try:
            record = json.loads(Path(policy['enterprise_boundary']).read_text())
        except (OSError, ValueError):
            pass
        if (not approved and request.get('authorized_boundary') and record == request['authorized_boundary']
                and request.get('configuration_scope_hash') == status.get('configuration_scope_hash')):
            approved = request['authorized_boundary']
    if policy.get('mode') == MODE and not approved:
        store.set('native-curator-config-request', None)
        store.set('native-curator-config-result', {'state': 'refused', 'reason': 'enterprise_boundary_not_active'})
        return
    if request.get('configuration_scope_hash') and request['configuration_scope_hash'] != status['configuration_scope_hash']:
        store.set('native-curator-config-result', {'state': 'refused', 'reason': 'configuration_changed'})
        store.set('native-curator-config-request', None)
        return
    store.set('native-curator-config-request', {**request, 'authorized_boundary': record,
                                               'configuration_scope_hash': status['configuration_scope_hash']})
    backup = bridge.settings.state/'before-native-curator.json'
    if not backup.exists():
        atomic_json(backup, {'enabled': status['enabled'], 'consolidate': status['consolidate'],
                            'enterprise_boundary': approved})
    result = bridge.api.configure_curator()
    after = bridge.api.read(kind='curator_status')
    if after['configuration_scope_hash'] != status['configuration_scope_hash']:
        raise RuntimeError('Native Curator configuration changed unrelated settings; enterprise binding was not updated')
    if approved:
        # The same operator-authorized deployment changed only Curator flags.
        # Refresh its config digest without changing identity or learning scope.
        atomic_json(Path(policy['enterprise_boundary']), make_boundary(bridge.settings))
    store.set('native-curator-status', after)
    store.set('native-curator-config-result', {'state': 'applied', **result})
    store.set('native-curator-config-request', None)
