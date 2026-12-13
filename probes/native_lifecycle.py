"""Isolated native Curator/tool/publication integration; the model decision is scripted."""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--workspace', type=Path, required=True)
    args = parser.parse_args()
    workspace = args.workspace.resolve()
    home = workspace/'home'
    home.mkdir(parents=True)
    os.environ['HERMES_HOME'] = str(home)
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root/'src'), str(args.source.resolve())]
    from hermes_cli.config import atomic_config_write
    description_limit = 96
    atomic_config_write(home/'config.yaml', {'skills': {'write_approval': False, 'index_desc_limit': description_limit},
        'curator': {'enabled': True, 'consolidate': True, 'backup': {'keep': 5}},
        'display': {'skin': 'default'}})
    from agent import curator
    from agent.learning_api import LearningFacade
    from tools.skill_manager_tool import skill_manage
    from tools import skill_usage
    from hermes_codex_learning.config import Settings
    from hermes_codex_learning.daemon import Bridge
    from hermes_codex_learning.lifecycle import maintenance
    from hermes_codex_learning.knowledge import context_view
    from hermes_codex_learning.skill_reads import load

    def body(name, rule, verified=True):
        return f'---\nname: {name}\ndescription: CSV ingestion workflow.\nlearning_scope: global_candidate\n---\nApplicability: CSV input.\nLimits: text tables.\n{rule}\n' + ('Verification: check header and row contracts.\n' if verified else '')
    def write(**kwargs):
        result = json.loads(skill_manage(**kwargs))
        assert result.get('success'), result
        return result
    for name, rule in [('learned-a', 'Normalize headers.'), ('learned-b', 'Reject malformed rows.'),
                       ('learned-pinned', 'Keep the explicit protected procedure.')]:
        write(action='create', name=name, content=body(name, rule))
        skill_usage.mark_agent_created(name)
    skill_usage.set_pinned('learned-pinned', True)
    write(action='create', name='learned-private',
          content=body('learned-private', 'Local only.').replace('global_candidate', 'project'))
    skill_usage.mark_agent_created('learned-private')
    pinned = (home/'skills/learned-pinned/SKILL.md').read_bytes()
    api = LearningFacade(home, 'lifecycle-fixture')
    settings = Settings(home, workspace/'a', args.source, Path(sys.executable), capture_scope='global',
                        checked_publication=True, quality_checks=True,
                        data_policy={'enabled': True, 'synthetic_roots': [str(workspace)]})
    bridge = Bridge(settings, api)
    bridge.native_capabilities = api.read(kind='capabilities')
    try:
        bridge.store.set('knowledge-index-v1', {'version': 1, 'memory': {}, 'skills': {
            'learned-a': {'projects': [str(workspace/'a')]},
            'learned-b': {'projects': [str(workspace/'b')]},
            'learned-private': {'projects': [str(workspace/'c')]},
            'learned-pinned': {'projects': [str(workspace/'a')]}}})
        bridge.publish()
        assert len(bridge.store.get('publications-v1')) == 3
        handle = api.open({'host': 'fixture', 'project': str(workspace/'a'), 'chat': 'fixture'})['handle']
        with api._service.db:
            api._service.db.execute('UPDATE scopes SET activity=activity-10800 WHERE id=?', (handle,))
        calls = []
        expected_prompt = curator.CURATOR_REVIEW_PROMPT.replace('{desc_limit}', str(description_limit))
        def model(prompt):
            assert expected_prompt in prompt
            assert 'learned-private' not in prompt and 'learned-pinned' not in prompt
            calls.append('native-consolidation')
            from tools.skill_provenance import set_current_write_origin, reset_current_write_origin
            from tools.skill_manager_guards import _reset_background_review_read_marks
            from tools.skills_tool import skill_view, skills_list
            token = set_current_write_origin('background_review')
            _reset_background_review_read_marks()
            try:
                assert 'learned-private' not in skills_list()
                assert not json.loads(skill_view('learned-private'))['success']
                assert not json.loads(skill_manage(action='patch', name='learned-private',
                                                   content=body('learned-private', 'Foreign.')))['success']
                for name in ('learned-a', 'learned-b'):
                    assert json.loads(skill_view(name))['success']
                if len(calls) > 1:
                    for name in ('learned-a', 'learned-b'):
                        deleted = json.loads(skill_manage(action='delete', name=name, absorbed_into='learned-combined'))
                        assert bool(deleted.get('success')) == (len(calls) == 3), deleted
                    return {'summary': 'Check forwarding.', 'final': '', 'tool_calls': []}
                write(action='create', name='learned-combined',
                      content=body('learned-combined', 'Normalize headers, then reject malformed rows.', False).replace('learning_scope: global_candidate\n', ''))
                write(action='create', name='learned-generated',
                      content=body('learned-generated', 'Use one input contract across normalization and parsing.').replace('learning_scope: global_candidate\n', ''))
                write(action='write_file', name='learned-combined', file_path='references/contracts.md',
                      file_content='Keep header normalization and row shape constraints together.')
                for name in ('learned-a', 'learned-b'):
                    assert not json.loads(skill_manage(action='delete', name=name,
                                                       absorbed_into='learned-combined'))['success']
            finally:
                reset_current_write_origin(token)
            return {'summary': 'Fixture consolidation.', 'final': '', 'tool_calls': []}
        from unittest.mock import patch
        def scheduled():
            curator.save_state({'last_run_at': (datetime.now(timezone.utc)-timedelta(days=8)).isoformat()})
            with patch.object(curator, '_run_llm_review', model):
                return maintenance(bridge)
        result = scheduled()
        if not api.read(kind='curator_status').get('scoped_consolidation'):
            assert result['reason'] == 'curator_scope_upgrade_required' and not calls
            assert result['curator']['auto_transitions']['checked']
            print(json.dumps({'passed': True, 'native_consolidations': 0, 'checks': ['legacy_prune_only']}))
            return
        assert result['curator'] and calls == ['native-consolidation']
        from agent.curator_backup import list_backups
        initial = list_backups()[0]['id']
        assert (home/'skills/learned-a/SKILL.md').exists()
        assert bridge.store.get('native-curator-pending')['learned-a']['target'] == 'learned-combined'
        assert (home/'skills/learned-pinned/SKILL.md').read_bytes() == pinned
        bridge.last_publish = 0
        bridge.publish()
        assert 'learned-combined' not in bridge.store.get('publications-v1')
        assert bridge.store.get('publication-decisions')['learned-combined']['reason'] == 'missing_applicability_limits_or_verification'
        assert 'learned-generated' in bridge.store.get('publications-v1')
        assert 'Normalize headers.' in load(settings, 'learned-a', str(workspace/'consumer'))['content']
        write(action='patch', name='learned-combined',
              content=body('learned-combined', 'Normalize headers, then reject malformed rows.'))
        bridge.last_publish = 0
        bridge.publish()
        index = bridge.store.get('knowledge-index-v1')['skills']
        assert index['learned-combined']['projects'] == [str(workspace/'a'), str(workspace/'b')]
        assert 'learned-combined' in bridge.store.get('publications-v1')
        scheduled()
        assert len(calls) == 2 and (home/'skills/learned-a/SKILL.md').exists()
        # The publication changed after the first merge proposal. The renewed
        # proposal binds both versions, but no consumer has been redirected yet.
        assert 'learned-a' not in bridge.store.get('publication-aliases', {})
        assert load(settings, 'learned-a', str(workspace/'consumer'))['name'] == 'learned-a'
        scheduled()
        assert len(calls) == 3 and not (home/'skills/learned-a/SKILL.md').exists()
        assert not bridge.store.get('native-curator-pending')
        bridge.last_publish = 0
        bridge.publish()
        assert load(settings, 'learned-a', str(workspace/'consumer'))['name'] == 'learned-combined'
        assert 'row shape' in load(settings, 'learned-b', str(workspace/'consumer'), 'references/contracts.md')['content']
        view = context_view(json.loads((settings.state/'context.json').read_text()), str(workspace/'consumer'), 'CSV')
        assert 'learned-combined' in view['recommended_skills']
        restored, message = skill_usage.restore_skill('learned-a')
        assert restored, message
        bridge.last_publish = 0
        bridge.publish()
        assert bridge.store.get('knowledge-index-v1')['skills']['learned-a']['projects'] == [str(workspace/'a')]
        assert load(settings, 'learned-a', str(workspace/'consumer'))['name'] == 'learned-a'
        from agent.curator_backup import rollback
        restored, message, _ = rollback(initial)
        assert restored, message
        bridge.last_publish = 0
        bridge.publish()
        assert bridge.store.get('knowledge-index-v1')['skills']['learned-b']['projects'] == [str(workspace/'b')]
        assert load(settings, 'learned-b', str(workspace/'consumer'))['name'] == 'learned-b'
        assert 'learned-combined' not in bridge.store.get('publications-v1')
        assert 'learned-combined' not in bridge.store.get('knowledge-index-v1')['skills']
        # No admitted inputs must skip the model, while retaining native aging
        # and protecting both sides of an unverified merge from that aging.
        bridge.store.set('publications-v1', {})
        bridge.store.set('native-curator-pending', {'learned-a': {'target': 'learned-b'}})
        old = (datetime.now(timezone.utc)-timedelta(days=90)).isoformat()
        records = [{'name': name, 'created_at': old, 'last_activity_at': old, 'state': 'active', 'use_count': 1}
                   for name in ('learned-a', 'learned-b', 'learned-private')]
        with patch.object(skill_usage, 'curated_report', return_value=records), \
                patch.object(curator, '_archive_as_curator', return_value=True) as archive, \
                patch.object(curator, '_run_llm_review') as forbidden:
            curator.save_state({'last_run_at': old})
            result = maintenance(bridge)
            assert result['curator']['auto_transitions']['checked'] == 3
            forbidden.assert_not_called()
            archive.assert_called_once_with(skill_usage, 'learned-private')
        print(json.dumps({'passed': True, 'native_consolidations': len(calls),
            'checks': ['native_prompt', 'scheduled_completion', 'pinned_package', 'merge_origins',
                       'failed_candidate_keeps_old_publication', 'alias_and_resource_read', 'recall', 'restore_scope',
                       'unpublished_hidden', 'pending_archive_guard', 'no_model_without_eligible_inputs',
                       'native_whole_library_rollback_scope'],
            'model': 'scripted decision; native Curator and skill tools are real'}))
    finally:
        bridge.store.close()
        api.close()


if __name__ == '__main__':
    main()
