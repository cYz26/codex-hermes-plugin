import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hermes_codex_learning.config import Settings
from hermes_codex_learning.daemon import Bridge
from hermes_codex_learning.lifecycle import maintenance, curation_tool_guard


class ScopedCuratorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.status = {'enabled': True, 'consolidate': True, 'last_run_at': '1970-01-01T00:00:00+00:00',
                       'interval_hours': 1, 'managed_skills': ['first', 'second', 'local', 'stale'],
                       'scoped_consolidation': True}
        self.versions = dict.fromkeys(self.status['managed_skills'], 'v1')

        def read(kind, name=None, **_):
            if kind == 'curator_status':
                return self.status
            if kind == 'skill_lifecycle':
                return {'events': [], 'cursor': 'initial'}
            if kind == 'context':
                return {'skills': [{'name': n, 'version': v} for n, v in self.versions.items()]}
            if kind == 'skill':
                return {'name': name, 'version': self.versions[name], 'files': {'SKILL.md': 'fixture'}}
            raise AssertionError(kind)

        settings = Settings(root/'home', root, root, Path('/usr/bin/python3'), capture_scope='global',
                            scoped_storage=True, checked_publication=True)
        self.bridge = Bridge(settings, SimpleNamespace(read=read))
        self.addCleanup(self.bridge.store.close)
        self.bridge.native_capabilities['skill_lifecycle'] = True
        self.bridge.store.set('knowledge-index-v1', {'skills': {
            name: {'projects': ['/p/' + name]} for name in self.versions}})
        self.bridge.store.set('publications-v1', {name: {
            'artifact': {'version': 'v1' if name != 'stale' else 'v0', 'files': {'SKILL.md': 'fixture'}},
            'sources': ['/p/' + name], 'check': {'allowed': True}}
            for name in ('first', 'second', 'stale')})

    def test_unassessed_configuration_cannot_mix_unpublished_working_copies(self):
        def run(**kwargs):
            def check(name, **extra):
                return curation_tool_guard(tool_name='skill_manage' if extra else 'skill_view',
                                           args={'name': name, **extra})
            self.assertEqual(check('local')['action'], 'block')
            self.assertEqual(check('stale')['action'], 'block')
            self.assertIsNone(check('first'))
            self.assertIsNone(check('merged', action='create'))
            self.versions['merged'] = 'v2'
            self.assertEqual(check('first', action='remove_file')['action'], 'block')
            self.assertEqual(check('first', action='delete', absorbed_into='merged')['action'], 'block')
            self.assertEqual(curation_tool_guard(tool_name='skill_manage', args={'operations': [
                {'action': 'delete', 'name': 'second', 'absorbed_into': 'merged'}]})['action'], 'block')
            return {'curator': {'completed': True}}
        self.bridge.api.maintenance = run
        with patch('hermes_codex_learning.lifecycle.curator_inputs', return_value=set(self.versions)), \
                patch('hermes_codex_learning.lifecycle._native_curator_scope', return_value=nullcontext()):
            maintenance(self.bridge)
        self.assertEqual(self.bridge.store.get('knowledge-index-v1')['skills']['merged']['projects'],
                         ['/p/first', '/p/second'])
        self.assertIsNone(curation_tool_guard(tool_name='skill_view', args={'name': 'local'}))
        pending = self.bridge.store.get('native-curator-pending')
        self.assertEqual(pending['first'], {'source_version': 'v1', 'target': 'merged', 'target_version': 'v2'})
        self.assertEqual(pending['second'], pending['first'])
        self.assertEqual(self.bridge.store.get('native-curator-status')['pending_archives'], 2)
        self.assertFalse(self.bridge.store.get('native-skill-aliases'))

    def test_legacy_policy_cannot_reuse_an_enterprise_publication_or_a_failed_version(self):
        from hermes_codex_learning.lifecycle import _curator_plan
        published = self.bridge.store.get('publications-v1')
        published['first']['check'].update(audience='enterprise', boundary_id='other')
        self.bridge.store.set('publications-v1', published)
        with self.bridge.store.db:
            self.bridge.store.db.execute('INSERT INTO withheld_versions VALUES (?,?,?)', ('second', 'v1', 'failed'))
        with patch('hermes_codex_learning.lifecycle.curator_inputs', return_value=set(self.versions)):
            scope, reason = _curator_plan(self.bridge, self.status)
        self.assertEqual(scope['owned'], set())
        self.assertEqual(reason, 'curator_no_current_publications')

    def test_forwarding_checks_unchanged_old_resources_and_both_exact_versions(self):
        from hermes_codex_learning.lifecycle import _archive_ready, _curator_plan
        self.bridge.store.set('publication-aliases', {'first': 'second'})
        self.bridge.store.set('native-curator-pending', {'first': {
            'source_version': 'v1', 'target': 'second', 'target_version': 'v1'}})
        with patch('hermes_codex_learning.lifecycle.curator_inputs', return_value=set(self.versions)), \
                patch('hermes_codex_learning.skill_reads.load', return_value={
                    'scope': 'global', 'name': 'second', 'content_hash': 'fixture'}) as load:
            plan, _ = _curator_plan(self.bridge, self.status)
            self.assertEqual(plan['archives'], {'first': 'second'})
            load.assert_called_once_with(self.bridge.settings, 'first', None, 'SKILL.md',
                                         artifact_version='v1', issue_delivery=False, _preview_target=None)
            original = {'files': {'SKILL.md': 'old', 'references/a.md': 'unchanged'}}
            target = self.bridge.store.get('publications-v1')['second']
            self.assertFalse(_archive_ready(self.bridge.settings, 'first', original, 'second', target))
            for stale in ('first', 'second'):
                self.versions[stale] = 'v2'
                plan, _ = _curator_plan(self.bridge, self.status)
                self.assertFalse(plan['archives'])
                self.versions[stale] = 'v1'

    def test_alias_preview_requires_curator_lineage_and_rejects_cycles(self):
        from hermes_codex_learning.lifecycle import _curator_plan
        store = self.bridge.store
        pair = {'source_version': 'v1', 'target': 'second', 'target_version': 'v1'}
        store.set('native-curator-pending', {'first': pair})
        with patch('hermes_codex_learning.lifecycle.curator_inputs', return_value=set(self.versions)), \
                patch('hermes_codex_learning.skill_reads.load', side_effect=lambda *a, **k: {
                    'scope': 'global', 'name': k['_preview_target'], 'content_hash': 'fixture'}) as load:
            self.assertFalse(_curator_plan(self.bridge, self.status)[0]['archives'])
            load.assert_not_called()
            index = store.get('knowledge-index-v1')
            index['skills']['second']['native_curator_inputs'] = ['first']
            index['skills']['first']['native_curator_inputs'] = ['second']
            store.set('knowledge-index-v1', index)
            self.assertEqual(_curator_plan(self.bridge, self.status)[0]['archives'], {'first': 'second'})
            self.assertFalse(store.get('publication-aliases', {}))
            store.set('native-curator-pending', {'first': pair, 'second': {**pair, 'target': 'first'}})
            self.assertFalse(_curator_plan(self.bridge, self.status)[0]['archives'])

    def test_disabled_consolidation_keeps_native_maintenance(self):
        self.status['consolidate'] = False
        self.bridge.api.maintenance = lambda **kw: {'curator': {'automatic': True}}
        self.assertEqual(maintenance(self.bridge), {'curator': {'automatic': True}})
        self.assertFalse(self.bridge.store.get('native-curator-status')['consolidate'])
