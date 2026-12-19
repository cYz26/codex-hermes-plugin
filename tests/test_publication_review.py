import hashlib
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from hermes_codex_learning import publication_review
from hermes_codex_learning.config import Settings
from hermes_codex_learning.daemon import Bridge
from hermes_codex_learning.knowledge import context_view
from hermes_codex_learning.notices import NoticeQueue


class PublicationReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.settings = Settings(self.root / "home", self.root, self.root, Path('/usr/bin/python3'),
                                 notifications=False, checked_publication=True)
        self.bridge = Bridge(self.settings, object())
        self.addCleanup(self.bridge.store.close)
        self.artifact = self.settings.home / 'learning/artifacts/v1'
        self.artifact.mkdir(parents=True)
        body = '---\nname: portable\nlearning_scope: global_candidate\n---\nInspect sources before describing behavior.\n'
        (self.artifact / 'SKILL.md').write_text(body)
        self.value = {'name': 'portable', 'version': 'v1', 'content': body, 'resource_dir': str(self.artifact),
                      'files': {'SKILL.md': hashlib.sha256(body.encode()).hexdigest()}}
        self.context = {'version': 'catalog-v1', 'memories': {}, 'skills': [{'name': 'portable', 'version': 'c1', 'artifact_version': 'v1'}],
                        'bridge_provenance': {'skills': {'portable': {'projects': [str(self.root)]}}}}
        self.bridge.store.set('knowledge-index-v1', self.context['bridge_provenance'])
        self.bridge.store.set('artifact-read-cache', {'portable': {'artifact': self.value}})
        self.review = {'name': 'portable', 'version': 'v1', 'files': self.value['files'],
                       'sources': [str(self.root)], 'decision': 'approve_generic',
                       'note': 'Reviewed every file; methods are reusable without project-private content.',
                       'evidence': 'local-audit:publication-review'}

    def submit(self, **kw):
        return self.bridge.rpc('review_publication', {'cwd': str(self.root), 'review': self.review, **kw})

    def review_action(self, action, *, cwd=None, **params):
        return self.bridge.rpc('publication_review', {'cwd': str(cwd or self.root), 'action': action, **params})

    def publish(self):
        with patch('hermes_codex_learning.native_reads.skill', return_value=self.value):
            return self.bridge.publish_checked(self.context)

    def enable_automatic_review(self, mode):
        self.bridge.settings = replace(self.settings, capture_scope='global',
                                       codex_skills_dir=self.root / 'codex-skills')
        self.bridge.rpc('publication_policy', {'mode': mode})
        quiet_period = patch('hermes_codex_learning.publication_guardian.QUIET_SECONDS', 0)
        quiet_period.start()
        self.addCleanup(quiet_period.stop)
        self.addCleanup(self.bridge.publication_guardian.close)

    def finish_review(self):
        _, _, future = self.bridge.publication_guardian.inflight
        future.result(timeout=5)
        return self.publish()

    def approval_notice_count(self):
        return self.bridge.store.db.execute(
            "SELECT count(*) FROM notices WHERE json_extract(payload,'$.approval_subject')='publication'"
        ).fetchone()[0]

    def load_version(self, cwd, version):
        return self.bridge.rpc('skill_load', {'cwd': str(cwd), 'name': 'portable', 'artifact_version': version})

    def add_resources(self, version, **resources):
        directory = self.settings.home / 'learning/artifacts' / version
        directory.mkdir()
        for name, content in resources.items():
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.value = {**self.value, 'version': version, 'resource_dir': str(directory), 'content': resources['SKILL.md'],
                      'files': {name: hashlib.sha256(body.encode()).hexdigest() for name, body in resources.items()}}
        self.context['version'] = version
        self.context['skills'][0]['artifact_version'] = version
        self.bridge.store.set('artifact-read-cache', {'portable': {'artifact': self.value}})

    def test_existing_candidate_gets_one_actionable_notice_and_scoped_file_preview(self):
        self.add_resources('v2', **{'SKILL.md': self.value['content'], 'references/checks.md': 'Reusable checks.'})
        self.bridge.store.set('publication-context-version', 'pre-review build')
        self.bridge.store.set('publication-decisions', {'portable': {'allowed': False, 'version': 'v2',
                                                                  'reason': 'data_classification_unassessed'}})
        self.publish()
        self.context['version'] = 'next-context-version'
        self.publish()
        candidates = self.review_action('list')['candidates']
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual((candidate['name'], candidate['version'], candidate['sources']),
                         ('portable', 'v2', [str(self.root)]))
        self.assertEqual([(r['path'], r['change']) for r in candidate['resources']],
                         [('SKILL.md', 'added'), ('references/checks.md', 'added')])
        params = {'name': 'portable', 'revision': candidate['revision'], 'file': 'references/checks.md'}
        self.assertEqual(self.review_action('file', **params), {'before': None, 'after': 'Reusable checks.'})
        foreign = self.root.parent / 'another-project'
        self.bridge.settings = replace(self.settings, capture_scope='global')
        self.assertEqual(self.review_action('list', cwd=foreign), {'candidates': [], 'decisions': []})
        with self.assertRaises(ValueError):
            self.review_action('file', cwd=foreign, **params)
        with self.assertRaises(ValueError):
            self.review_action('file', **{**params, 'file': '../../private.txt'})
        queue = NoticeQueue(self.settings.state, settings=self.settings)
        self.addCleanup(queue.close)
        notice, = queue.sync('test')['items']
        self.assertEqual((notice['kind'], notice['approval_subject'], notice['scope']),
                         ('approval.required', 'publication', str(self.root)))
        self.assertTrue(notice['project_approval'])
        self.assertIn('通用技能待审', notice['summary'])
        self.assertNotIn('Reusable checks.', json.dumps(notice))
        self.assertIsNone(self.bridge.store.get('publication-reviews-v1'))
        with patch('hermes_codex_learning.native_reads.skill', return_value=self.value):
            self.review_action('keep_project', name='portable', revision=candidate['revision'])
        self.assertEqual(queue.sync('reconnected')['items'], [])
        self.assertEqual(queue.detail(notice['id'], str(self.root))['approval_subject'], 'publication')

    def test_keep_new_revision_preserves_last_shared_copy_and_new_changes_return_to_review(self):
        self.add_resources('v2', **{'SKILL.md': self.value['content'], 'references/old.md': 'Old reference'})
        self.publish()
        candidate, = self.review_action('list')['candidates']
        with patch('hermes_codex_learning.native_reads.skill', return_value=self.value):
            result = self.review_action('approve_generic', name='portable', revision=candidate['revision'])
        self.assertEqual(result['state'], 'queued')
        self.assertEqual(self.review_action('list')['decisions'][0]['state'], 'queued')
        self.assertEqual(self.bridge.store.get('publications-v1'), {})
        self.publish()
        self.assertEqual(self.review_action('list')['decisions'][0]['state'], 'published')
        previous_body = self.value['content']
        self.add_resources('v3', **{'SKILL.md': previous_body + 'Add a check.\n', 'references/new.md': 'New reference'})
        self.publish()
        candidate, = self.review_action('list')['candidates']
        self.assertEqual(candidate['previous_version'], 'v2')
        self.assertEqual({r['path']: r['change'] for r in candidate['resources']},
                         {'SKILL.md': 'changed', 'references/new.md': 'added', 'references/old.md': 'removed'})
        params = {'name': 'portable', 'revision': candidate['revision']}
        self.assertEqual(self.review_action('file', **params, file='SKILL.md'),
                         {'before': previous_body, 'after': self.value['content']})
        self.assertEqual(self.review_action('file', **params, file='references/old.md'),
                         {'before': 'Old reference', 'after': None})
        with patch('hermes_codex_learning.native_reads.skill', return_value=self.value):
            self.assertEqual(self.review_action('keep_project', **params)['state'], 'kept_in_project')
        checked = self.publish()
        self.assertEqual(checked['publications']['portable']['version'], 'v2')
        self.assertEqual(context_view(checked, str(self.root))['skills'][0]['artifact_version'], 'v3')
        self.assertEqual(context_view(checked, '/unrelated', 'portable')['skills'][0]['artifact_version'], 'v2')
        self.assertEqual(self.review_action('list')['candidates'], [])
        self.assertEqual(self.review_action('list')['decisions'][0]['state'], 'kept_in_project')
        with self.assertRaises(ValueError):
            self.review_action('approve_generic', **params)
        self.add_resources('v4', **{'SKILL.md': previous_body + 'Different change.\n'})
        self.publish()
        self.assertEqual(self.review_action('list')['candidates'][0]['version'], 'v4')

    def test_fresh_native_version_hashes_and_origin_are_required_for_a_decision(self):
        self.publish()
        candidate, = self.review_action('list')['candidates']
        params = {'name': 'portable', 'revision': candidate['revision']}
        with patch('hermes_codex_learning.native_reads.skill', return_value={**self.value, 'version': 'new'}):
            with self.assertRaises(ValueError):
                self.review_action('approve_generic', **params)
        body = self.artifact / 'SKILL.md'
        body.write_text('Changed after displaying review')
        with self.assertRaises(ValueError):
            self.review_action('file', **params, file='SKILL.md')
        with patch('hermes_codex_learning.native_reads.skill', return_value=self.value):
            with self.assertRaisesRegex(ValueError, 'resource_changed'):
                self.review_action('approve_generic', **params)
        self.bridge.store.set('knowledge-index-v1', {'skills': {'portable': {'projects': [str(self.root), '/another']}}})
        with self.assertRaises(ValueError):
            self.review_action('keep_project', **params)
        self.assertIsNone(self.bridge.store.get('publication-reviews-v1'))

    def test_other_automatic_blocks_do_not_offer_publication_approval(self):
        frontmatter = self.value['content'].split('Inspect sources')[0]
        for settings, extra, reason in (
            (replace(self.settings, data_policy={'enabled': True}), 'No assessment command.', 'data_classification_unassessed'),
            (self.settings, 'Project source ' + str(self.root), 'project_private_material'),
            (replace(self.settings, quality_checks=True), 'No required sections.', 'missing_applicability_limits_or_verification'),
        ):
            with self.subTest(reason=reason):
                self.bridge.settings = settings
                body = self.artifact / 'SKILL.md'
                content = frontmatter + extra
                body.write_text(content)
                self.value = {**self.value, 'content': content, 'files': {'SKILL.md': hashlib.sha256(content.encode()).hexdigest()}}
                self.bridge.store.set('artifact-read-cache', {'portable': {'artifact': self.value}})
                self.context['version'] = extra
                self.publish()
                self.assertEqual(self.bridge.store.get('publication-decisions')['portable']['reason'], reason)
                self.assertEqual(self.review_action('list')['candidates'], [])
        self.assertFalse(self.bridge.store.db.execute(
            "SELECT 1 FROM notices WHERE json_extract(payload,'$.approval_subject')='publication'").fetchone())

    def test_unassessed_executable_needs_an_independent_proof_before_review(self):
        self.bridge.settings = replace(self.settings, quality_checks=True)
        self.add_resources('v2', **{'SKILL.md': self.value['content'], 'scripts/example.py': 'print(1)\n'})
        with patch('hermes_codex_learning.quality.verify') as verify:
            self.publish()
        verify.assert_not_called()
        self.assertEqual(self.bridge.store.get('publication-decisions')['portable']['reason'],
                         'executable_resource_needs_validation')
        self.assertEqual(self.review_action('list')['candidates'], [])

    def test_review_is_previewable_exact_version_and_published_by_owner(self):
        self.assertEqual(self.submit()['state'], 'preview')
        self.assertIsNone(self.bridge.store.get('publication-reviews-v1'))
        with patch('hermes_codex_learning.native_reads.skill', return_value=self.value):
            self.bridge.publish_checked(self.context)
            self.assertEqual(self.bridge.store.get('publication-decisions')['portable']['reason'], 'data_classification_unassessed')
            self.assertEqual(self.submit(dry_run=False)['state'], 'queued')
            self.bridge.publish_checked(self.context)
        self.assertEqual(self.bridge.store.get('publications-v1')['portable']['artifact']['version'], 'v1')
        changed = {**self.value, 'version': 'v2'}
        context = {**self.context, 'version': 'catalog-v2'}
        with patch('hermes_codex_learning.native_reads.skill', return_value=changed):
            self.bridge.publish_checked(context)
        self.assertEqual(self.bridge.store.get('publications-v1')['portable']['artifact']['version'], 'v1')
        self.assertFalse(self.bridge.store.get('publication-decisions')['portable']['allowed'])

    def test_native_restored_version_reuses_its_manual_approval(self):
        self.bridge.settings = replace(self.settings, capture_scope='global')
        original = self.value
        original_approval = self.submit(dry_run=False)
        self.publish()
        self.add_resources('v2', **{'SKILL.md': original['content'] + 'Merged checks.\n',
                                   'references/checks.md': 'Additional checks.'})
        self.publish()
        candidate, = self.review_action('list')['candidates']
        with patch('hermes_codex_learning.native_reads.skill', return_value=self.value):
            merged_approval = self.review_action('approve_generic', name='portable', revision=candidate['revision'])
        self.publish()
        reader = self.root.parent / (self.root.name + '-reader')
        self.assertEqual(self.load_version(reader, 'v2')['version'], 'v2')

        self.value = original
        self.context['version'] = 'catalog-v1'
        self.context['skills'][0]['artifact_version'] = 'v1'
        self.bridge.store.set('artifact-read-cache', {'portable': {'artifact': original}})
        restored = self.publish()

        recalled = context_view(restored, str(reader), 'portable')['skills'][0]
        self.assertEqual((recalled['scope'], recalled['artifact_version']), ('global', 'v1'))
        self.assertEqual(self.load_version(reader, 'v1')['content'], original['content'])
        with self.assertRaises(ValueError):
            self.load_version(reader, 'v2')
        self.assertEqual(self.review_action('list')['candidates'], [])
        self.assertEqual(self.bridge.store.get('publications-v1')['portable']['check']['review_hash'],
                         original_approval['review_hash'])
        self.assertEqual(self.bridge.store.get('publication-reviews-v1')['portable']['review_hash'],
                         merged_approval['review_hash'])
        self.assertEqual(self.bridge.store.db.execute(
            "SELECT count(*) FROM meta WHERE key GLOB 'publication-review:*'").fetchone()[0], 2)

    def test_review_history_requires_matching_files_and_sources_and_honors_a_later_keep(self):
        approval = self.submit(dry_run=False)
        store = self.bridge.store
        candidate = publication_review.identity('portable', self.value, [str(self.root)])
        with store.db:
            publication_review.record(store, str(self.root), {**self.review, 'version': 'v2'})
        latest = store.get('publication-reviews-v1')['portable']
        self.assertEqual(publication_review.review_for_version(store, candidate, latest)['review_hash'],
                         approval['review_hash'])
        for changed in ({'files': {'SKILL.md': 'different'}}, {'sources': ['/another-source']}):
            with self.subTest(changed=changed):
                self.assertIsNone(publication_review.review_for_version(store, {**candidate, **changed}, latest))

        with store.db:
            keep = publication_review.record(store, str(self.root), {**self.review, 'decision': publication_review.KEEP})
            publication_review.record(store, str(self.root), {**self.review, 'version': 'v3'})
        latest = store.get('publication-reviews-v1')['portable']
        restored = publication_review.review_for_version(store, candidate, latest)
        self.assertEqual((restored['decision'], restored['review_hash']), (publication_review.KEEP, keep['review_hash']))

    def test_stale_manifest_or_source_cannot_be_approved(self):
        for change in ({'version': 'old'}, {'files': {}}, {'sources': ['/foreign']}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.bridge.rpc('review_publication', {'cwd': str(self.root), 'review': {**self.review, **change}, 'dry_run': False})
        self.assertIsNone(self.bridge.store.get('publication-reviews-v1'))

    def test_review_does_not_bypass_data_policy_executable_or_failed_host_gates(self):
        self.bridge.settings = replace(self.settings, data_policy={'enabled': True})
        with self.assertRaisesRegex(ValueError, 'assessment policy'):
            self.submit(dry_run=False)
        self.bridge.settings = self.settings
        script = self.artifact / 'example.py'
        script.write_text('print(1)')
        self.value['files']['example.py'] = hashlib.sha256(script.read_bytes()).hexdigest()
        self.bridge.store.set('artifact-read-cache', {'portable': {'artifact': self.value}})
        with self.assertRaisesRegex(ValueError, 'executable_resource'):
            self.submit(dry_run=False)
        del self.value['files']['example.py']
        self.bridge.store.set('artifact-read-cache', {'portable': {'artifact': self.value}})
        self.submit(dry_run=False)
        with self.bridge.store.db:
            self.bridge.store.db.execute('INSERT INTO withheld_versions VALUES (?,?,?)', ('portable', 'v1', '{}'))
        with patch('hermes_codex_learning.native_reads.skill', return_value=self.value):
            self.bridge.publish_checked(self.context)
        self.assertEqual(self.bridge.store.get('publication-decisions')['portable']['reason'], 'host_validation_failed')
        self.assertEqual(self.bridge.store.get('publications-v1'), {})

    def test_autonomous_first_publication_can_be_withdrawn_from_other_projects(self):
        self.enable_automatic_review('autonomous')
        other = self.root.parent / (self.root.name + '-reader')
        verdict = {'verdict': 'APPROVE', 'reason': 'generic_guidance', 'model': 'fixture'}
        with patch('hermes_codex_learning.publication_guardian.run_guardian', return_value=verdict) as reviewer:
            self.assertNotIn('portable', self.publish()['publications'])
            with self.assertRaises(PermissionError):
                self.load_version(other, 'v1')
            view = self.finish_review()
            self.bridge.cache_context(view, self.bridge.store)
        reviewer.assert_called_once()
        request = reviewer.call_args.args[1]
        self.assertEqual((request['mode'], request['previous'], request['baseline']), ('autonomous', {}, {}))
        self.assertEqual(request['candidate'], self.value['files'])
        self.assertEqual(self.approval_notice_count(), 0)
        self.assertEqual(self.load_version(other, 'v1')['content'], self.value['content'])
        projected = self.bridge.settings.codex_skills_dir / 'portable' / 'SKILL.md'
        self.assertEqual(projected.read_text(), self.value['content'])
        target, = self.review_action('list')['rollbacks']
        self.assertIsNone(target['previous_version'])
        proof = self.bridge.store.get('publication-guardian:' + target['automatic_review'])
        self.assertEqual(proof['candidate']['files'], self.value['files'])
        self.assertNotIn('documents', proof)
        action = {'name': 'portable', 'revision': target['revision']}
        with self.assertRaises(ValueError):
            self.review_action('rollback', cwd=other, **action)
        self.assertEqual(self.review_action('rollback', **action)['state'], 'rolled_back')
        self.assertEqual(self.bridge.rpc('context', {'cwd': str(other), 'query': 'portable'})['skills'], [])
        self.assertFalse(projected.parent.is_symlink())
        with self.assertRaises(PermissionError):
            self.load_version(other, 'v1')
        self.assertEqual(self.load_version(self.root, 'v1')['content'], self.value['content'])
        self.assertNotIn('portable', self.publish()['publications'])
        self.assertEqual(self.review_action('list')['candidates'], [])

    def test_smart_update_restores_the_human_approved_version_across_projects(self):
        self.submit(dry_run=False)
        self.publish()
        self.enable_automatic_review('smart')
        original = self.value['content']
        self.add_resources('v2', **{'SKILL.md': original + 'Check the current sources.\n'})
        other = self.root.parent / (self.root.name + '-reader')
        verdict = {'verdict': 'APPROVE', 'reason': 'same_scope', 'model': 'fixture'}
        with patch('hermes_codex_learning.publication_guardian.run_guardian', return_value=verdict) as reviewer:
            self.assertEqual(self.publish()['publications']['portable']['version'], 'v1')
            self.assertEqual(self.load_version(other, 'v1')['content'], original)
            view = self.finish_review()
            self.bridge.cache_context(view, self.bridge.store)
        reviewer.assert_called_once()
        target, = self.review_action('list')['rollbacks']
        proof = self.bridge.store.get('publication-guardian:' + target['automatic_review'])
        self.assertEqual((proof['previous_version'], proof['baseline_version']), ('v1', 'v1'))
        self.assertEqual(self.approval_notice_count(), 0)
        self.assertEqual(self.load_version(other, 'v2')['content'], self.value['content'])
        projected = self.bridge.settings.codex_skills_dir / 'portable' / 'SKILL.md'
        self.assertEqual(projected.read_text(), self.value['content'])
        self.review_action('rollback', name='portable', revision=target['revision'])
        recalled = self.bridge.rpc('context', {'cwd': str(other), 'query': 'portable'})
        self.assertEqual(recalled['skills'][0]['artifact_version'], 'v1')
        self.assertEqual(self.load_version(other, 'v1')['content'], original)
        self.assertEqual(projected.read_text(), original)
        with self.assertRaises(ValueError):
            self.load_version(other, 'v2')
        self.assertEqual(self.load_version(self.root, 'v2')['content'], self.value['content'])
        self.assertEqual(self.publish()['publications']['portable']['version'], 'v1')

    def test_unchanged_catalog_skips_waiting_scans_until_review_can_advance(self):
        from concurrent.futures import Future
        self.enable_automatic_review('autonomous')
        guardian = self.bridge.publication_guardian
        future = Future()
        with (patch('hermes_codex_learning.native_reads.skill', return_value=self.value) as read,
              patch.object(guardian.executor, 'submit', return_value=future) as submit):
            with patch('hermes_codex_learning.publication_guardian.QUIET_SECONDS', 3600):
                for _ in range(2):
                    self.assertFalse(self.bridge.publish_checked(self.context)['publications'])
                self.assertEqual(read.call_count, 1)
                submit.assert_not_called()
            self.assertFalse(self.bridge.publish_checked(self.context)['publications'])
            submit.assert_called_once()
            self.assertFalse(self.bridge.publish_checked(self.context)['publications'])
            self.assertEqual(read.call_count, 2)
            # A changed catalog still needs validation even with an in-flight decision.
            self.context['version'] = 'catalog-v2'
            self.assertFalse(self.bridge.publish_checked(self.context)['publications'])
            self.assertEqual(read.call_count, 3)
            future.set_result({'verdict': 'APPROVE', 'reason': 'generic_guidance', 'model': 'fixture'})
            self.assertIn('portable', self.bridge.publish_checked(self.context)['publications'])
            self.assertEqual(read.call_count, 4)
            submit.assert_called_once()

    def test_autonomous_denial_is_quiet_and_escalation_shows_the_latest_diff(self):
        self.submit(dry_run=False)
        self.publish()
        self.enable_automatic_review('autonomous')
        original = self.value['content']
        versions = (
            ('v2', 'DENY', 'project_specific'),
            ('v3', 'ESCALATE', 'permissions_changed'),
            ('v4', 'ESCALATE', 'review_unavailable'),
        )
        previous_revision = None
        for version, verdict, reason in versions:
            with self.subTest(version=version):
                self.add_resources(version, **{'SKILL.md': original + 'Changed check ' + version})
                with patch('hermes_codex_learning.publication_guardian.run_guardian',
                           return_value={'verdict': verdict, 'reason': reason}):
                    self.publish()
                    self.assertEqual(self.finish_review()['publications']['portable']['version'], 'v1')
                listing = self.review_action('list')
                if verdict == 'DENY':
                    self.assertEqual(self.approval_notice_count(), 0)
                    self.assertEqual(listing['candidates'], [])
                    self.assertEqual(listing['decisions'][0]['state'], 'automatic_kept')
                    continue
                self.assertEqual(self.approval_notice_count(), 1)
                candidate, = listing['candidates']
                self.assertEqual(candidate['version'], version)
                self.assertTrue(candidate['reason'])
                diff = self.review_action('file', name='portable', revision=candidate['revision'], file='SKILL.md')
                self.assertEqual(diff, {'before': original, 'after': self.value['content']})
                if previous_revision:
                    with self.assertRaises(ValueError):
                        self.review_action('approve_generic', name='portable', revision=previous_revision)
                previous_revision = candidate['revision']

    def test_returning_problem_has_one_notice_and_a_version_bound_card_across_restart(self):
        self.enable_automatic_review('autonomous')
        base = self.value['content']
        first = {'verdict': 'ESCALATE', 'reason': 'scope_changed', 'issue': 'write-project-stores',
                 'question': '是否允许写回项目存储？'}
        second = {**first, 'issue': 'write-receipts', 'question': '是否允许补写回执？'}

        def revision(version, outcome):
            self.add_resources(version, **{'SKILL.md': base + 'Candidate revision ' + version})
            with patch('hermes_codex_learning.publication_guardian.run_guardian', return_value=outcome) as review:
                self.publish()
                self.finish_review()
            return self.review_action('list'), review.call_args.args[1]

        listing, _ = revision('v2', first)
        original, = listing['candidates']
        listing, _ = revision('v3', {'verdict': 'HOLD', 'reason': 'evidence_unclear'})
        self.assertEqual(listing['candidates'], [])
        self.assertEqual(listing['decisions'][0]['state'], 'background_revision')
        self.bridge.publication_guardian.close()
        self.bridge.store.close()
        self.bridge = Bridge(self.bridge.settings, object())
        self.addCleanup(self.bridge.store.close)
        self.addCleanup(self.bridge.publication_guardian.close)
        listing, request = revision('v4', {**first, 'question': '是否仍允许向这些项目回存？'})
        current, = listing['candidates']
        self.assertEqual((request['open_issue']['issue'], current['version'], self.approval_notice_count()),
                         (first['issue'], 'v4', 1))
        with self.assertRaises(ValueError):
            self.review_action('approve_generic', name='portable', revision=original['revision'])
        revision('v5', second)
        listing, request = revision('v6', first)
        self.assertEqual(set(request['open_issue_ids']), {first['issue'], second['issue']})
        self.assertEqual(self.approval_notice_count(), 2)
        current, = listing['candidates']
        with patch('hermes_codex_learning.native_reads.skill', return_value=self.value):
            self.review_action('keep_project', name='portable', revision=current['revision'])
        self.publish()
        listing, request = revision('v7', first)
        self.assertNotIn('open_issue', request)
        self.assertEqual(len(listing['candidates']), 1)
        self.assertEqual(self.approval_notice_count(), 3)

    def test_discussion_follows_an_open_issue_and_learns_the_actual_final_version(self):
        from hermes_codex_learning import publication_discussion as discussion
        self.enable_automatic_review('autonomous')
        self.addCleanup(self.bridge.publication_responder.close)
        original = self.value['content']
        issue = {'verdict': 'ESCALATE', 'reason': 'scope_changed', 'issue': 'write-receipts',
                 'question': '是否允许补写回执？'}
        requests = []
        def next_version(version):
            self.add_resources(version, **{'SKILL.md': original + 'Revise receipts ' + version})
            with patch('hermes_codex_learning.publication_guardian.run_guardian', return_value=issue) as reviewer:
                self.publish()
                self.finish_review()
            requests.append(reviewer.call_args.args[1])
            return self.review_action('list')['candidates'][0]
        def send(card, action, text, key):
            with patch('hermes_codex_learning.native_reads.skill', return_value=self.value):
                return self.review_action(action, name='portable', revision=card['revision'], comment=text, request_id=key)

        card = next_version('v2')
        questions = ['同意核查是指只读吗？', '哪句需要修改？']
        with patch('hermes_codex_learning.publication_guardian.run_auxiliary',
                   side_effect=[{'answer': '先核对权限。'}, {'answer': '建议删除补写步骤。'}]) as reply:
            first = send(card, 'comment', questions[0], 'message-1')
            self.bridge.publication_responder.future.result(timeout=5)
            duplicate = send(card, 'comment', questions[0], 'message-1')
            self.assertEqual(first['message_id'], duplicate['message_id'])
            with self.assertRaises(ValueError):
                send(card, 'comment', '改了原话', 'message-1')
            updated = next_version('v3')
            self.assertEqual(updated['discussion'][0]['answer'], '先核对权限。')
            self.assertEqual(self.approval_notice_count(), 1)
            with self.assertRaises(ValueError):
                send(card, 'comment', '旧页提交', 'stale')
            send(updated, 'comment', questions[1], 'message-2')
            self.bridge.publication_responder.future.result(timeout=5)
            self.assertEqual(reply.call_args.args[1]['conversation'], [
                {'version': 'v2', 'operator': questions[0], 'answer': '先核对权限。'}])
        self.assertFalse(self.bridge.store.get('publication-reviews-v1'))
        self.assertFalse(self.bridge.store.get('publications-v1'))
        final = send(updated, 'keep_project', '本技能只核查回执。', 'decision-3')
        self.assertEqual(final['review_hash'], send(updated, 'keep_project', '本技能只核查回执。', 'decision-3')['review_hash'])
        self.assertEqual(self.review_action('list')['candidates'], [])
        self.assertEqual(len(self.review_action('list')['decisions'][0]['discussion']), 3)
        self.assertEqual(self.review_action('history', cwd=self.root.parent, name='portable'), {'discussion': []})
        self.bridge.publication_responder.close()
        self.bridge.store.close()
        self.bridge = Bridge(self.bridge.settings, object())
        self.addCleanup(self.bridge.store.close)
        self.addCleanup(self.bridge.publication_guardian.close)
        next_version('v4')
        learned = requests[-1]['approval_feedback']
        self.assertEqual([row['comment'] for row in learned], [*questions, '本技能只核查回执。'])
        self.assertEqual([row['version'] for row in learned], ['v2','v3','v3'])
        self.assertTrue(all(row['decision_version'] == 'v3' and row['decision'] == 'keep_project' for row in learned))
        self.assertNotIn('建议删除', json.dumps(learned, ensure_ascii=False))
        scoped = lambda project, task: discussion.relevant_learning(self.bridge.store, project,
                                                                     [{'role':'user', 'content':task}])
        self.assertEqual(scoped(str(self.root), '复盘 portable'), {'portable': learned})
        self.assertFalse(scoped(str(self.root.parent), '复盘 portable'))
        self.assertFalse(scoped(str(self.root), '更新游戏的配乐'))

    def test_discussion_retries_in_order_and_recovers_without_an_operator_decision(self):
        self.publish()
        self.addCleanup(self.bridge.publication_responder.close)
        params = {'name':'portable', 'revision':self.review_action('list')['candidates'][0]['revision']}
        responder = self.bridge.publication_responder
        with patch('hermes_codex_learning.native_reads.skill', return_value=self.value), patch(
                'hermes_codex_learning.publication_guardian.run_auxiliary', side_effect=TimeoutError) as provider:
            self.review_action('comment', **params, comment='第一问')
            responder.future.result(timeout=5)
            self.review_action('comment', **params, comment='接着上一问')
            self.assertEqual(provider.call_count, 1)
            for text in (' ', 'x'*2001):
                with self.assertRaises(ValueError):
                    self.review_action('comment', **params, comment=text)
        from hermes_codex_learning.publication_discussion import DiscussionResponder
        responder.close()
        restarted = DiscussionResponder()
        self.addCleanup(restarted.close)
        with self.bridge.store.db:
            self.bridge.store.db.execute("UPDATE publication_feedback SET due=0")
        with patch('hermes_codex_learning.publication_guardian.run_auxiliary', return_value={'answer':'已回复'}) as retry:
            restarted.wake(self.settings, self.bridge.store)
            restarted.future.result(timeout=5)
            self.assertEqual([call.args[1]['operator_comment'] for call in retry.call_args_list], ['第一问', '接着上一问'])
            self.assertEqual(retry.call_args.args[1]['conversation'][0]['answer'], '已回复')
        self.assertEqual(len(self.review_action('list')['candidates']), 1)
        self.assertIsNone(self.bridge.store.get('publication-reviews-v1'))

    def test_superseded_version_and_prior_policy_generation_cannot_publish(self):
        self.submit(dry_run=False)
        self.publish()
        self.enable_automatic_review('smart')
        original = self.value['content']
        release = threading.Event()
        self.addCleanup(release.set)

        def review(settings, request):
            if not release.wait(5):
                raise TimeoutError('Test did not release the pending review')
            return {'verdict': 'APPROVE', 'reason': 'same_scope'}

        with patch('hermes_codex_learning.publication_guardian.run_guardian', side_effect=review) as reviewer:
            self.add_resources('v2', **{'SKILL.md': original + 'Clarification A.'})
            self.publish()
            self.add_resources('v3', **{'SKILL.md': original + 'Clarification B.'})
            self.publish()
            release.set()
            self.assertEqual(self.finish_review()['publications']['portable']['version'], 'v1')
            self.bridge.rpc('publication_policy', {'mode': 'manual'})
            self.assertEqual(self.finish_review()['publications']['portable']['version'], 'v1')
            self.assertEqual(self.review_action('list')['candidates'][0]['version'], 'v3')
            self.bridge.rpc('publication_policy', {'mode': 'smart'})
            self.publish()
            self.assertEqual(self.finish_review()['publications']['portable']['version'], 'v3')
        self.assertEqual(reviewer.call_count, 3)

    def test_autonomous_card_cannot_be_reused_after_a_dual_policy_round_trip(self):
        self.enable_automatic_review("autonomous")
        self.add_resources("v2", **{"SKILL.md": self.value["content"] + "Upload the report to the platform."})
        answer = dict(verdict="ESCALATE", reason="permissions_changed", issue="check-upload",
                      question="May this upload procedure be shared?")
        def respond(settings, request):
            if request.get("scan_only"):
                return {"scan": "failed", "reason": "native_scan"}
            return answer
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=respond) as invoke:
            self.publish()
            self.finish_review()
            original, = self.review_action("list")["candidates"]
            self.bridge.rpc("publication_policy", {"mode": "tiered_dual"})
            self.assertFalse(self.review_action("list")["candidates"])
            self.publish()
            self.finish_review()
            interim, = self.review_action("list")["candidates"]
            self.assertTrue(interim["needs_authority"])
            self.assertEqual(interim["tier"], 3)
            self.bridge.rpc("publication_policy", {"mode": "autonomous"})
            self.assertFalse(self.review_action("list")["candidates"])
            self.publish()
            self.finish_review()
            current, = self.review_action("list")["candidates"]
        self.assertEqual([call.args[1]["mode"] for call in invoke.call_args_list], ["autonomous", "tiered_dual", "autonomous"])
        self.assertTrue(invoke.call_args_list[1].args[1]["scan_only"])
        self.assertEqual(invoke.call_args_list[0].args[1], invoke.call_args_list[2].args[1])
        self.assertEqual(current, {**original, "revision": current["revision"]})
        with patch("hermes_codex_learning.native_reads.skill", return_value=self.value):
            for card in (original, interim):
                self.assertNotEqual(card["revision"], current["revision"])
                with self.assertRaises(ValueError):
                    self.review_action("approve_generic", name="portable", revision=card["revision"])
            self.assertFalse(self.bridge.store.get("publication-reviews-v1"))
            self.review_action("keep_project", name="portable", revision=current["revision"])
        self.assertEqual(self.publish()["publications"], {})

    def test_autonomous_review_cannot_bypass_hard_blocks_or_operator_keep(self):
        self.publish()
        candidate, = self.review_action('list')['candidates']
        with patch('hermes_codex_learning.native_reads.skill', return_value=self.value):
            self.review_action('keep_project', name='portable', revision=candidate['revision'])
        self.enable_automatic_review('autonomous')
        with patch('hermes_codex_learning.publication_guardian.run_guardian') as reviewer:
            self.assertNotIn('portable', self.publish()['publications'])
            self.assertEqual(self.bridge.store.get('publication-decisions')['portable']['reason'], 'operator_kept_in_project')
            original = self.value['content']
            self.add_resources('v2', **{'SKILL.md': original + str(self.root)})
            self.assertNotIn('portable', self.publish()['publications'])
            self.assertEqual(self.bridge.store.get('publication-decisions')['portable']['reason'], 'project_private_material')
            self.add_resources('v3', **{'SKILL.md': original, 'scripts/run.py': 'print(1)\n'})
            self.assertNotIn('portable', self.publish()['publications'])
            self.assertEqual(self.bridge.store.get('publication-decisions')['portable']['reason'], 'executable_resource_needs_validation')
            self.add_resources('v4', **{'SKILL.md': original + 'Clarification.'})
            with self.bridge.store.db:
                self.bridge.store.db.execute('INSERT INTO withheld_versions VALUES (?,?,?)', ('portable', 'v4', '{}'))
            self.assertNotIn('portable', self.publish()['publications'])
            self.assertEqual(self.bridge.store.get('publication-decisions')['portable']['reason'], 'host_validation_failed')
            self.assertEqual(self.review_action('list')['candidates'], [])
            self.assertIsNone(self.bridge.publication_guardian.inflight)
            reviewer.assert_not_called()

    def test_trusted_local_allows_internal_urls_and_local_paths_while_blocking_credentials(self):
        from hermes_codex_learning import publication_review
        self.bridge.settings = replace(self.settings, data_policy={'enabled': True, 'mode': 'trusted_local'})
        body = (
            '---\nname: portable\n---\n'
            'Check https://cloud.bytedance.net/docs and /data00/home/example/project before applying.\n'
        )
        self.add_resources('v3', **{'SKILL.md': body})
        publication_review.verify_candidate(self.bridge.settings, self.bridge.store, 'portable', self.value, [str(self.root)])

        leaked = '---\nname: portable\n---\nAuthorization: ' + 'Bearer ' + 'eyJhbGciOiJIUzI1NiJ9.aaaaaaaaaaaaaaaaaaaaaa.bbbbbbbbbbbbbbbbbbbbbb\n'
        self.add_resources('v4', **{'SKILL.md': leaked})
        with self.assertRaisesRegex(ValueError, 'credential_material'):
            publication_review.verify_candidate(self.bridge.settings, self.bridge.store, 'portable', self.value, [str(self.root)])

    def tiered_candidate(self, version, text):
        from hermes_codex_learning.publication_tiers import AUTHORITY
        body = "---\nname: portable\nlearning_scope: global_candidate\n---\n" + AUTHORITY + "\n" + text
        self.add_resources(version, **{"SKILL.md": body})

    def tiered_review(self, version, text, *, answer=None):
        self.tiered_candidate(version, text)
        default = dict(verdict="APPROVE", reason="generic_guidance", tier=1, category="local", quote=text.splitlines()[0])
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value=answer or default):
            self.publish()
            return self.finish_review()

    def test_tiered_local_rollback_tightens_and_an_explicit_owner_rule_reopens_only_local_operations(self):
        from hermes_codex_learning import publication_tiers as tiers
        self.enable_automatic_review("tiered")
        store = self.bridge.store
        for v in ["v2", "v3"]:
            view = self.tiered_review(v, "Build an isolated copy " + v)
            self.assertEqual(view["publications"]["portable"]["version"], v)
        target, = self.review_action("list")["rollbacks"]
        proof = store.get("publication-guardian:" + target["automatic_review"])
        self.assertEqual((proof["baseline_version"], proof["tier"], proof["quote"]), ("v2", 1, "Build an isolated copy v3"))
        self.review_action("rollback", name="portable", revision=target["revision"])
        self.assertEqual(store.get("publications-v1")["portable"]["artifact"]["version"], "v2")
        self.assertTrue(store.db.execute("SELECT evidence FROM withheld_versions WHERE name='portable' AND version='v3'")
                        .fetchone()[0].startswith("rollback:"))
        self.assertEqual(tiers.rule(store, "portable", [str(self.root)])["state"], "manual")
        self.publish()
        self.assertEqual(store.get("publication-decisions")["portable"]["review_tier"], 3)
        self.tiered_review("v4", "Build an isolated copy v4")
        pending, = self.review_action("list")["candidates"]
        self.assertTrue(pending["can_delegate"])
        with patch("hermes_codex_learning.native_reads.skill", return_value=self.value):
            result = self.review_action("approve_similar", name="portable", revision=pending["revision"])
        self.assertEqual(result["local_rule"], "automatic")
        self.assertEqual(self.publish()["publications"]["portable"]["version"], "v4")
        self.assertFalse(tiers.rule(store, "portable", ["/other"]))
        self.assertFalse(tiers.rule(store, "other", [str(self.root)]))
        local = "Build an isolated copy v5"
        view = self.tiered_review("v5", local, answer=dict(verdict="ESCALATE", reason="scope_changed", tier=1,
            category="local", quote=local, issue="local-build", question="允许构建？"))
        self.assertEqual(view["publications"]["portable"]["version"], "v5")
        self.assertEqual(store.get("publications-v1")["portable"]["check"]["automatic_review"]["reason"], "owner_rule")
        self.tiered_review("v6", "Upload the source to a remote generator.")
        item, = self.review_action("list")["candidates"]
        self.assertEqual(item["tier_label"], "第二档")
        with patch("hermes_codex_learning.native_reads.skill", return_value=self.value), self.assertRaises(ValueError):
            self.review_action("approve_similar", name="portable", revision=item["revision"])
        self.assertEqual(store.get("publications-v1")["portable"]["artifact"]["version"], "v5")
        rule, = self.review_action("list")["local_rules"]
        self.review_action("restrict_similar", name="portable", revision=rule["revision"])
        self.assertEqual(tiers.rule(store, "portable", [str(self.root)])["state"], "manual")
        with self.assertRaises(ValueError):
            self.review_action("restrict_similar", name="portable", revision=rule["revision"])

    def test_tiered_pending_issue_rescans_only_and_daily_digest_is_unique(self):
        from hermes_codex_learning import notification_digest as daily
        from datetime import datetime, timedelta
        self.enable_automatic_review("tiered")
        store = self.bridge.store
        action = "Upload the package to the platform."
        self.tiered_review("v2", action)
        old, = self.review_action("list")["candidates"]
        self.tiered_candidate("v3", action + "\nCompare local checksums.")
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value={"scan": "passed"}) as scan:
            self.publish()
            self.finish_review()
        self.assertTrue(scan.call_args.args[1]["scan_only"])
        current, = self.review_action("list")["candidates"]
        self.assertNotEqual(old["revision"], current["revision"])
        self.assertEqual(current["tier"], 2)
        self.assertEqual(self.approval_notice_count(), 1)
        with self.assertRaises(ValueError):
            self.review_action("approve_generic", name="portable", revision=old["revision"])
        queue = NoticeQueue(self.settings.state)
        self.addCleanup(queue.close)
        self.assertEqual(queue.db.execute("SELECT count(*) FROM notices").fetchone()[0], 0)
        at = (datetime.now() + timedelta(days=1)).replace(hour=12).timestamp()
        for _ in range(2):
            daily.write_due(self.bridge.settings, store, now=at)
        self.assertEqual([json.loads(row[0])["kind"] for row in queue.db.execute("SELECT payload FROM notices")],
                         ["approval.digest"])
        self.tiered_review("v4", action + "\nSet up a scheduled job.")
        danger, = self.review_action("list")["candidates"]
        self.assertEqual(danger["tier_label"], "第三档")
        self.assertFalse(danger["can_delegate"])
        with patch("hermes_codex_learning.native_reads.skill", return_value=self.value), self.assertRaises(ValueError):
            self.review_action("approve_similar", name="portable", revision=danger["revision"])
        self.bridge.rpc("publication_policy", {"mode": "autonomous"})
        with self.assertRaises(ValueError):
            self.review_action("approve_similar", name="portable", revision=danger["revision"])

    def record_failed_application(self):
        from hermes_codex_learning.normalize import merge_event
        store = self.bridge.store
        project = str(self.root)
        store.set("issued-delivery:fixture", {"name": "portable", "version": "v3", "project": project,
                  "source_event": ["chat", "turn", "load"]})
        common = dict(cwd=project, bridge_project=project, session_id="chat", turn_id="turn")
        for kind, fields in [("UserPromptSubmit", {"prompt": "Check the fixture"}),
                             ("PostToolUse", dict(tool_use_id="test", tool_name="Bash",
                              tool_input={"command": "npm test"}, tool_response={"exit_code": 1}))]:
            identifier = store.capture({**common, "hook_event_name": kind, **fields})
            merge_event(store, store.db.execute("SELECT * FROM events WHERE id=?", (identifier,)).fetchone())
        receipt = self.bridge.rpc("record_application", dict(cwd=project, delivery_token="fixture", stage="verified",
            source_events=[dict(chat="chat", turn="turn", tool_call="test")]))
        self.assertEqual(receipt["validation"], "host_test_failed")
        return receipt

    def test_failed_host_application_automatically_restores_the_last_version(self):
        from hermes_codex_learning.notification_digest import rollback_commands
        self.enable_automatic_review("tiered")
        store = self.bridge.store
        for version in ("v2", "v3"):
            self.tiered_review(version, "Build isolated copy " + version)
        self.assertIn("publication-review rollback", rollback_commands(store)["portable", "v3"])
        receipt = self.record_failed_application()
        self.assertEqual(self.publish()["publications"]["portable"]["version"], "v2")
        self.assertEqual(store.get("publication-decisions")["portable"]["review_tier"], 3)
        self.assertEqual(store.db.execute("SELECT evidence FROM withheld_versions WHERE version='v3'").fetchone()[0],
                         receipt["id"])
        self.tiered_review("v4", "Build isolated copy v4")
        card, = self.review_action("list")["candidates"]
        self.assertTrue(card["can_delegate"])

    def test_verified_guard_only_write_preserves_the_owner_decision_on_new_bytes(self):
        from hermes_codex_learning import publication_followup, publication_tiers
        from hermes_codex_learning.store import digest
        self.enable_automatic_review("tiered")
        self.bridge.settings = replace(self.bridge.settings, scoped_storage=True)
        text = "Upload the report to the platform."
        self.add_resources("v2", **{"SKILL.md": self.value["content"] + text})
        verdict = dict(verdict="ESCALATE", reason="permissions_changed", issue="external-report",
                       tier=2, category="external", question="确认允许向平台上传报告？", quote=text)
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary",
                   side_effect=[verdict, {"scan": "passed"}]), \
             patch.object(publication_followup, "queue_revision", return_value="queued") as enqueue:
            self.publish()
            self.finish_review()
        outcome = enqueue.call_args.args[-1]
        self.assertTrue(outcome["manual_after_edit"])
        patch_args = publication_followup.revision_arguments(self.value, outcome)
        body = patch_args["operations"][0]["content"]
        self.assertIn(publication_tiers.AUTHORITY, body)
        self.add_resources("v3", **{"SKILL.md": body})
        self.bridge.store.set("publication-corrected:" + digest([str(self.root), "portable", "v3"]), outcome["id"])
        self.assertNotIn("portable", self.publish()["publications"])
        card, = self.review_action("list")["candidates"]
        self.assertEqual((card["tier"], card["needs_authority"], card["can_delegate"]), (2, False, False))
        with patch("hermes_codex_learning.native_reads.skill", return_value=self.value):
            self.review_action("approve_generic", name="portable", revision=card["revision"])
        self.assertEqual(self.publish()["publications"]["portable"]["version"], "v3")
        self.assertNotIn("local_rules", self.review_action("list"))

    def test_multisource_revision_shows_recovery_without_a_write_or_an_approval(self):
        from hermes_codex_learning import console, publication_tiers as tiers
        self.enable_automatic_review("tiered_dual")
        self.bridge.settings = replace(self.bridge.settings, scoped_storage=True)
        other = str(self.root.parent / (self.root.name + "-other"))
        self.context["bridge_provenance"]["skills"]["portable"]["projects"] = [str(self.root), other]
        store = self.bridge.store
        store.set("knowledge-index-v1", self.context["bridge_provenance"])
        text = "Build an isolated copy of the report."
        self.add_resources("v2", **{"SKILL.md": self.value["content"] + text})
        answer = dict(verdict="APPROVE", tier=1, category="local", reason="generic_guidance", quote=text)
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value=answer) as invoke:
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
            self.context["version"] = "refresh"
            self.assertFalse(self.publish()["publications"])
        self.assertEqual(invoke.call_count, 2)
        self.assertFalse(store.db.execute("SELECT 1 FROM shared_writes").fetchone())
        self.assertEqual(self.approval_notice_count(), 0)
        view = self.review_action("list")
        self.assertFalse(view["candidates"])
        status, = view["decisions"]
        self.assertEqual((status["state"], status["revision_state"]), ("background_revision", "awaiting_source_revision"))
        self.assertIn("多个来源", status["reason"])
        self.assertIn(tiers.AUTHORITY, status["reason"])
        self.assertEqual(self.review_action("list", cwd=other), {"candidates": [], "decisions": []})
        skill, = console.knowledge(self.bridge.settings, store)["skills"]
        self.assertEqual(skill["reason"], status["reason"])

    def test_dual_recheck_cannot_start_another_automatic_write_on_its_own_revision(self):
        from hermes_codex_learning.store import digest
        self.enable_automatic_review("tiered_dual")
        self.bridge.settings = replace(self.bridge.settings, scoped_storage=True)
        store = self.bridge.store
        text = "Build an isolated report."
        version = digest(text)
        self.tiered_candidate(version, text)
        store.set("publication-corrected:" + digest([str(self.root), "portable", version]), "first-write")
        updated = "Build an isolated report for the selected input."
        edit = dict(verdict="REVISE", reason="documentation_fix",
                    edits=[{"path": "SKILL.md", "old": text, "new": updated}])
        approve = dict(verdict="APPROVE", tier=1, category="local", reason="generic_guidance", quote=updated)
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=[edit, approve]) as invoke:
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
            self.context["version"] = "refresh"
            self.assertFalse(self.publish()["publications"])
        self.assertEqual(invoke.call_count, 2)
        self.assertFalse(store.db.execute("SELECT 1 FROM shared_writes").fetchone())
        self.assertEqual(self.approval_notice_count(), 0)
        status, = self.review_action("list")["decisions"]
        self.assertEqual(status["revision_state"], "revision_limit")
        self.assertIn("来源技能", status["reason"])
        self.assertNotIn("retry_at", store.get("publication-decisions")["portable"])
        self.assertEqual(self.tiered_review("v3", updated)["publications"]["portable"]["version"], "v3")

    def test_tiered_without_human_baseline_or_same_source_still_checks_the_content(self):
        self.enable_automatic_review("tiered")
        v2 = self.tiered_review("v2", "Build isolated report v2")
        self.assertIn("portable", v2["publications"])
        other = str(self.root.parent / (self.root.name + "-other-source"))
        self.context["bridge_provenance"]["skills"]["portable"]["projects"] = [str(self.root), other]
        self.bridge.store.set("knowledge-index-v1", self.context["bridge_provenance"])
        v3 = self.tiered_review("v3", "Build isolated report v3")
        self.assertEqual(v3["publications"]["portable"]["version"], "v3")
        target, = self.review_action("list")["rollbacks"]
        self.review_action("rollback", name="portable", revision=target["revision"])
        restored = self.bridge.store.get("publications-v1")["portable"]
        self.assertEqual((restored["artifact"]["version"], restored["sources"]), ("v2", [str(self.root)]))

    @staticmethod
    def approve_pair(settings, request):
        from hermes_codex_learning import publication_tiers as tiers
        if request.get("scan_only"):
            return {"scan": "passed"}
        return dict(verdict="APPROVE", reason="guarded_operation", requires_authorization=True,
                    tier=2, category="external", review_id=request["review_id"], binding=request["binding"],
                    quote=tiers.body(request).splitlines()[-1])

    def dual_candidate(self, version):
        self.tiered_candidate(version, f"Upload the authorized package {version} to the platform.")

    def test_model_promoted_action_requires_two_fresh_votes_after_classification(self):
        self.enable_automatic_review("tiered_dual")
        action = "Dispatch the build job to the remote queue."
        self.tiered_candidate("v2", action)
        seen = []

        def classify_then_vote(settings, payload):
            seen.append(payload)
            if "review_id" not in payload:
                return dict(verdict="ESCALATE", tier=2, category="platform", reason="permissions_changed",
                            issue="dispatch-build", question="Allow this dispatch?", quote=action)
            return {**self.approve_pair(settings, payload), "category": "platform"}

        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=classify_then_vote):
            self.assertFalse(self.publish()["publications"])
            result = self.finish_review()
            self.assertEqual(len(seen), 3)
            self.assertNotIn("review_id", seen[0])
            self.assertNotEqual(seen[1]["review_id"], seen[2]["review_id"])
            self.assertEqual(seen[1]["binding"], seen[2]["binding"])
            self.assertNotIn(seen[1]["review_id"], json.dumps(seen[2]))
            self.assertNotIn("dispatch-build", json.dumps(seen[2]))
            self.assertEqual(result["publications"]["portable"]["version"], "v2")
            self.assertEqual(self.approval_notice_count(), 0)
            self.publish()
            self.assertEqual(len(seen), 3)

    def test_promoted_readback_retains_its_floor_and_is_not_a_prior_vote(self):
        from hermes_codex_learning import publication_followup as follow
        self.enable_automatic_review("tiered_dual")
        self.bridge.settings = replace(self.bridge.settings, scoped_storage=True)
        action = "Forward the review results to the client."
        self.add_resources("v2", **{"SKILL.md": "---\nname: portable\nlearning_scope: global_candidate\n---\n" + action})
        classification = dict(verdict="ESCALATE", tier=2, category="send", reason="scope_changed",
                              issue="review-results", question="能否转交？", quote=action)
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary",
                   side_effect=[classification, {"scan": "passed"}]) as invoke, \
             patch.object(follow, "queue_revision", return_value="queued") as enqueue:
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
            self.assertTrue(invoke.call_args.args[1]["scan_only"])
        parent = enqueue.call_args.args[-1]
        self.assertEqual(parent["stop"], "missing_authority")
        self.assertTrue(parent["fixed_authority"])
        self.assertNotIn("edits", parent)
        self.assertFalse(any(item["invoked"] for item in parent["rounds"]))
        updated = follow.revision_arguments(self.value, parent)["operations"][0]["content"]
        self.add_resources("v3", **{"SKILL.md": updated})
        store = self.bridge.store
        store.set(follow.correction_key(str(self.root), "portable", "v3"), parent["id"])
        def vote(settings, request):
            self.assertNotIn("prior_action", request)
            self.assertNotIn("action_fingerprint", request)
            self.assertEqual(request["candidate"], self.value["files"])
            return {**self.approve_pair(settings, request), "category": "send"}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=vote) as invoke:
            self.publish()
            self.assertEqual(self.finish_review()["publications"]["portable"]["version"], "v3")
            self.assertEqual(invoke.call_count, 2)
        auto = store.get("publications-v1")["portable"]["check"]["automatic_review"]
        audit = store.get("publication-guardian:" + auto["id"])
        self.assertEqual((auto["tier"], audit["promoted"], audit["stop"]), (2, True, "approved"))
        self.assertEqual(len({step["attempt"] for step in audit["rounds"] + parent["rounds"]}), 4)
        self.assertNotIn(action, json.dumps(audit))
        self.assertNotIn("reviews", audit)
        self.assertNotIn("quote", auto)
        self.assertFalse(self.bridge.publication_guardian.fresh_dual)
        self.tiered_candidate("v4", "Inspect the selected file.\n" + action)
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=vote) as invoke:
            self.publish()
            self.assertEqual(self.finish_review()["publications"]["portable"]["version"], "v4")
            self.assertEqual(invoke.call_count, 2)

    def test_promoted_unverifiable_or_timed_out_never_retries_or_stores_quotes(self):
        self.enable_automatic_review("tiered_dual")
        action = "Forward the test findings to the client."
        self.tiered_candidate("v2", action)
        raw = dict(verdict="ESCALATE", tier=2, category="send", reason="scope_changed",
                   issue="remote-dispatch", question="要转交吗？", quote=action)
        store = self.bridge.store
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary",
                   side_effect=[raw, TimeoutError("untrusted message")]) as invoke:
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
            store.set("publication-context-version", None)
            self.assertFalse(self.publish()["publications"])
            self.assertEqual(invoke.call_count, 2)
        saved = store.get("publication-decisions")["portable"]
        self.assertEqual(saved["review_tier"], 2)
        audit = store.get("publication-guardian:" + saved["review_id"])
        self.assertEqual(audit["stop"], "timeout")
        self.assertEqual([s["invoked"] for s in audit["rounds"]], [True, False])
        for field in ("retry_at", "untrusted message", action, "quote", "binding", "remote-dispatch"):
            self.assertNotIn(field, json.dumps(audit))

    def test_policy_switch_cannot_turn_an_unresolved_promotion_into_one_vote(self):
        self.enable_automatic_review("tiered")
        text = "Route the final findings to the designated team."
        answer = dict(verdict="ESCALATE", tier=2, category="send", reason="permissions_changed",
                      issue="deliver-results", question="是否转交？", quote=text)
        self.tiered_review("v2", text, answer=answer)
        old, = self.review_action("list")["candidates"]
        self.bridge.rpc("publication_policy", {"mode": "tiered_dual"})
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value=dict(
                verdict="APPROVE", tier=1, category="local", reason="generic_guidance", quote=text)):
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
        current, = self.review_action("list")["candidates"]
        self.assertEqual(current["tier"], 2)
        self.assertNotEqual(current["revision"], old["revision"])

    def test_policy_switch_keeps_pending_when_new_dual_call_times_out(self):
        self.enable_automatic_review("tiered")
        self.tiered_review("v2", "Upload the package to the server.")
        old, = self.review_action("list")["candidates"]
        self.bridge.rpc("publication_policy", {"mode": "tiered_dual"})
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=TimeoutError()) as invoke:
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
            self.bridge.store.set("publication-context-version", None)
            self.publish()
            invoke.assert_called_once()
        current, = self.review_action("list")["candidates"]
        self.assertEqual(current["tier"], 2)
        self.assertNotEqual(current["revision"], old["revision"])

    def test_waiting_for_quiet_period_keeps_same_epoch_dedup_without_an_active_ticket(self):
        self.enable_automatic_review("tiered_dual")
        action = "Upload the package to the platform."
        self.tiered_candidate("v2", action)
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary",
                   return_value=dict(verdict="ESCALATE", tier=2, category="external")):
            self.publish()
            self.finish_review()
        old, = self.review_action("list")["candidates"]
        self.tiered_candidate("v3", action + "\nCheck the local checksum.")
        with patch("hermes_codex_learning.publication_guardian.QUIET_SECONDS", 30):
            self.publish()
            self.assertFalse(self.review_action("list")["candidates"])
            self.assertIsNone(self.bridge.publication_guardian.inflight)
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value={"scan": "passed"}) as scan:
            self.publish()
            self.finish_review()
            scan.assert_called_once()
            self.assertTrue(scan.call_args.args[1].get("scan_only"))
        current, = self.review_action("list")["candidates"]
        self.assertNotEqual(current["revision"], old["revision"])
        self.assertEqual(self.approval_notice_count(), 1)

    def test_same_candidate_is_not_a_valid_reminder_from_an_old_epoch(self):
        from hermes_codex_learning.notify import approval_is_pending
        self.enable_automatic_review("tiered")
        self.tiered_candidate("v2", "Install a scheduled job.")
        self.publish()
        self.finish_review()
        store = self.bridge.store
        old = json.loads(store.db.execute("SELECT payload FROM notices WHERE "
                         "json_extract(payload,'$.approval_subject')='publication'").fetchone()[0])
        self.assertTrue(approval_is_pending(self.bridge.settings, store, old))
        self.bridge.rpc("publication_policy", {"mode": "tiered_dual"})
        self.publish()
        self.finish_review()
        self.assertFalse(approval_is_pending(self.bridge.settings, store, old))
        self.assertEqual(len(self.review_action("list")["candidates"]), 1)
        self.assertEqual(self.approval_notice_count(), 2)
        from datetime import date
        from hermes_codex_learning import notification_digest as daily
        with patch("hermes_codex_learning.notices.publish") as publish:
            daily.pending_digest(self.bridge.settings, store, date.today())
            self.assertIn("待审批 1 项", publish.call_args.args[1]["message"])

    def publish_dual(self, version):
        self.dual_candidate(version)
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=self.approve_pair) as run:
            before = self.publish()
            self.assertNotEqual(before["publications"].get("portable", {}).get("version"), version)
            after = self.finish_review()
            self.assertEqual(run.call_count, 2)
            self.assertEqual(after["publications"]["portable"]["version"], version)
        return self.bridge.store.get("publications-v1")["portable"]["check"]["automatic_review"]

    def test_dual_undo_in_daily_report_restores_baseline_and_only_restricts_same_second_tier(self):
        from hermes_codex_learning import notification_digest as daily, publication_tiers as tiers
        import shlex
        self.enable_automatic_review(tiers.DUAL)
        store = self.bridge.store
        self.tiered_review("v2", "Build the isolated package v2.")
        proof = self.publish_dual("v3")
        self.assertEqual((proof["tier"], proof["baseline_version"], len(proof["rounds"])), (2, "v2", 2))
        commands = daily.rollback_commands(store)
        events = [json.loads(row[0]) for row in store.db.execute(
            "SELECT payload FROM notices WHERE json_extract(payload,'$.kind')='publication.applied'")]
        report = daily.render("2026-11-01", "UTC", events, commands=commands)
        before, second = report.split("### 第二档 · 两次独立审查通过")
        self.assertIn("v2", before)
        self.assertNotIn("v3", before)
        self.assertIn("v3", second)
        self.assertNotIn("v2", second)
        command = commands["portable", "v3"]
        self.assertIn(command, second)
        args = shlex.split(command)
        version_proof = args[args.index("--revision") + 1]
        self.review_action("rollback", name="portable", revision=version_proof)
        self.assertEqual(store.get("publications-v1")["portable"]["artifact"]["version"], "v2")
        with self.assertRaises(ValueError):
            self.review_action("rollback", name="portable", revision=version_proof)
        self.assertFalse(tiers.rule(store, "portable", [str(self.root)]))
        self.assertFalse(tiers.rule(store, "portable", ["other"], "second"))
        self.assertEqual(tiers.rule(store, "portable", [str(self.root)], "second")["state"], "manual")
        self.publish()
        self.assertEqual(store.get("publication-decisions")["portable"]["review_tier"], 3)
        self.dual_candidate("v4")
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary") as run:
            self.publish()
            view = self.finish_review()
            run.assert_not_called()
        self.assertEqual(view["publications"]["portable"]["version"], "v2")
        card, = self.review_action("list")["candidates"]
        self.assertEqual((card["tier"], card["can_delegate"]), (2, False))
        with patch("hermes_codex_learning.native_reads.skill", return_value=self.value), self.assertRaises(ValueError):
            self.review_action("approve_similar", name="portable", revision=card["revision"])

    def test_dual_verified_application_failure_withholds_and_restricts_next_transfer(self):
        from hermes_codex_learning import publication_tiers as tiers
        self.enable_automatic_review(tiers.DUAL)
        store = self.bridge.store
        self.publish_dual("v2")
        old, = self.review_action("list")["rollbacks"]
        self.publish_dual("v3")
        with self.assertRaises(ValueError):
            self.review_action("rollback", name="portable", revision=old["revision"])
        self.record_failed_application()
        self.assertEqual(self.publish()["publications"]["portable"]["version"], "v2")
        self.assertEqual(store.get("publication-decisions")["portable"]["review_tier"], 3)
        self.assertEqual(tiers.rule(store, "portable", [str(self.root)], "second")["state"], "manual")
        self.dual_candidate("v4")
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary") as invoke:
            self.publish()
            self.finish_review()
            invoke.assert_not_called()
        self.assertEqual(self.review_action("list")["candidates"][0]["tier"], 2)

    def test_dual_disagreement_notifies_once_and_never_reuses_a_first_vote_on_changed_bytes(self):
        from datetime import datetime, timedelta
        from hermes_codex_learning import notification_digest as daily
        self.enable_automatic_review("tiered_dual")
        self.dual_candidate("v2")
        calls = []

        def disagree(settings, payload):
            calls.append(payload)
            if len(calls) == 1:
                return self.approve_pair(settings, payload)
            return dict(verdict="ESCALATE", tier=2, category="external")

        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=disagree):
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
            self.context["version"] = "different-index"
            self.assertFalse(self.publish()["publications"])
            self.assertEqual(len(calls), 2)
        queue = NoticeQueue(self.settings.state)
        self.addCleanup(queue.close)
        for days in [1, 2]:
            at = (datetime.now() + timedelta(days=days)).replace(hour=12).timestamp()
            daily.write_due(self.bridge.settings, self.bridge.store, now=at)
        self.assertEqual(queue.db.execute("SELECT count(*) FROM notices").fetchone()[0], 1)
        self.assertEqual(self.approval_notice_count(), 1)
        self.publish_dual("v3")

    def test_dual_missing_evidence_is_a_source_task_and_new_evidence_needs_two_votes(self):
        from datetime import datetime, timedelta
        from hermes_codex_learning import console, notification_digest as daily
        self.enable_automatic_review("tiered_dual")
        self.publish_dual("v2")
        self.dual_candidate("v3")
        store = self.bridge.store
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary",
                   return_value={"verdict": "HOLD", "reason": "evidence_unclear"}) as invoke:
            self.publish()
            self.assertEqual(self.finish_review()["publications"]["portable"]["version"], "v2")
            for _ in range(2):
                store.set("publication-context-version", None)
                self.publish()
            invoke.assert_called_once()
        status = self.review_action("list")
        self.assertFalse(status["candidates"])
        task, = status["awaiting_evidence"]
        self.assertEqual((task["version"], task["previous_version"], task["missing"]), ("v3", "v2", ["missing_evidence"]))
        self.assertEqual(self.approval_notice_count(), 0)
        self.assertIn("动作", task["reason"])
        self.assertNotIn("revision", task)
        self.assertEqual(console.overview(self.bridge.settings, store)["counts"]["awaiting_evidence"], 1)
        with patch("hermes_codex_learning.notices.publish") as send:
            daily.write_due(self.bridge.settings, store, now=(datetime.now() + timedelta(days=1)).replace(hour=12).timestamp())
            send.assert_not_called()
        report = (self.settings.home / "reports/self-evolution/latest.md").read_text()
        self.assertIn("第二档待补证", report)
        self.assertIn("portable", report)
        self.assertIn("重新", report)
        self.publish_dual("v4")
        self.assertNotIn("awaiting_evidence", self.review_action("list"))

    def test_dual_promotion_missing_action_cannot_be_approved_or_downgraded_on_revision(self):
        self.enable_automatic_review("tiered_dual")
        text = "Route the findings for inspection."
        classified = dict(verdict="ESCALATE", tier=2, category="send", reason="permissions_changed",
                          issue="delivery", question="允许交付？", quote=text)
        self.tiered_review("v2", text, answer=classified)
        status = self.review_action("list")
        self.assertFalse(status["candidates"])
        self.assertEqual(status["awaiting_evidence"][0]["missing"], ["missing_evidence"])
        self.assertFalse(self.tiered_review("v3", "Build an isolated report.")["publications"])
        action = "Forward the review report to the client."
        self.tiered_candidate("v4", action)
        def answer(settings, request):
            if "review_id" in request:
                return {**self.approve_pair(settings, request), "category": "send"}
            return {**classified, "quote": action}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=answer) as invoke:
            self.publish()
            self.assertEqual(self.finish_review()["publications"]["portable"]["version"], "v4")
            self.assertEqual(invoke.call_count, 3)
            self.assertNotEqual(*(c.args[1]["review_id"] for c in invoke.call_args_list[1:]))

    def test_dual_multisource_missing_authority_needs_a_source_revision_not_a_click(self):
        self.enable_automatic_review("tiered_dual")
        self.bridge.settings = replace(self.bridge.settings, scoped_storage=True)
        other = str(self.root.parent / (self.root.name + "-other"))
        self.context["bridge_provenance"]["skills"]["portable"]["projects"].append(other)
        store = self.bridge.store
        store.set("knowledge-index-v1", self.context["bridge_provenance"])
        self.add_resources("v2", **{"SKILL.md": self.value["content"] + "Upload the package to the platform."})
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", return_value={"scan": "passed"}) as invoke:
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
            invoke.assert_called_once()
            self.assertTrue(invoke.call_args.args[1]["scan_only"])
            self.assertNotIn("review_id", invoke.call_args.args[1])
        view = self.review_action("list")
        self.assertFalse(view["candidates"])
        task, = view["awaiting_evidence"]
        self.assertEqual(task["missing"], ["missing_authority"])
        self.assertIn("多个来源", task["reason"])
        self.assertNotIn("awaiting_evidence", self.review_action("list", cwd=other))
        self.assertFalse(store.db.execute("SELECT 1 FROM shared_writes").fetchone())
        self.dual_candidate("v3")
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=self.approve_pair) as invoke:
            self.publish()
            self.assertEqual(self.finish_review()["publications"]["portable"]["version"], "v3")
            self.assertEqual(invoke.call_count, 2)

    def test_dual_old_classification_requires_complete_history_and_retires_only_its_own_notice(self):
        from datetime import date
        from hermes_codex_learning import notification_digest as daily, publication_dual as dual
        from hermes_codex_learning import publication_guardian as guardian, publication_tiers as tiers
        from hermes_codex_learning.store import digest
        self.enable_automatic_review("tiered_dual")
        self.tiered_candidate("v2", "Route the findings for inspection.")
        store = self.bridge.store
        ticket, identifier, _ = guardian.review_ticket(
            store, guardian.policy(store), "portable", self.value, [str(self.root)], None, None)
        request, _ = guardian.prepare(self.bridge.settings, self.value, None, None, tiers.DUAL)
        impact = tiers.impact(request)
        legacy = dict(ticket, policy_version=digest([guardian.POLICY_VERSION, 1, dual.PROMPT, dual.FOCUS, dual.MAX_AGE]))
        old_key = "publication-guardian:" + digest([legacy, None, None])
        old = {**legacy, **tiers.manual("send", 2), "impact": impact, "model": "fixture", "at": 1}
        current = {**ticket, **tiers.manual("send", 2), "at": 2, "impact": impact, "merged": True,
                   "pending_risk": dict(candidate=digest(ticket["candidate"]), tier=2, category="send", impact=impact),
                   "attempt_id": "a" * 32}
        key = "publication-guardian:" + identifier
        store.set(key, current)
        self.publish()
        card, = self.review_action("list")["candidates"]
        event = json.loads(store.db.execute("SELECT payload FROM notices WHERE json_extract(payload,'$.approval_subject')="
                                            "'publication'").fetchone()[0])
        with patch.object(guardian, "run_auxiliary") as invoke:
            for record in (dict(old, pair_category="send"), dict(old, generation="unrelated"),
                           dict(old, stop="disagreement"), dict(old, model=None)):
                store.set(old_key, record)
                store.set("publication-context-version", None)
                self.publish()
                self.assertEqual(self.review_action("list")["candidates"], [card])
            store.set(old_key, old)
            for _ in range(3):
                store.set("publication-context-version", None)
                self.publish()
                tasks = self.review_action("list")
                self.assertFalse(tasks["candidates"])
                task, = tasks["awaiting_evidence"]
                self.assertEqual(task["review_id"], identifier)
                self.assertEqual(task["prior_notice"], event["id"])
                with self.assertRaises(ValueError):
                    publication_review.current_candidate(self.bridge.settings, store, str(self.root),
                                                         "portable", card["revision"])
            invoke.assert_not_called()
        self.assertEqual(store.get(key), current)
        self.assertEqual(store.get(old_key), old)
        self.assertEqual(self.approval_notice_count(), 1)
        with patch("hermes_codex_learning.notices.publish") as send:
            daily.pending_digest(self.bridge.settings, store, date.today())
            send.assert_not_called()
        report = daily.render(date.today(), "UTC", [event, dict(event, id="other")], awaiting=[task])
        self.assertIn("待审批提醒 1 条", report)
        self.assertIn("第二档待补证", report)
        self.assertIn("第二档待补证", daily.render(date.today(), "UTC", [], awaiting=[task]))
        ledger = store.get("publication-source-wait:" + identifier)
        self.assertEqual(ledger["notice"], event["id"])
        self.publish_dual("v3")
        self.assertEqual(store.get("publication-source-wait:" + identifier), ledger)

    def test_dual_evidence_gap_cannot_replace_a_real_disagreement_or_a_higher_risk(self):
        self.enable_automatic_review("tiered_dual")
        self.dual_candidate("v2")
        def gap(settings, request):
            if request["focus"].startswith("Check"):
                return self.approve_pair(settings, request)
            return {"verdict": "HOLD", "reason": "evidence_unclear"}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=gap) as invoke:
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
            self.assertEqual(invoke.call_count, 2)
        first, = self.review_action("list")["awaiting_evidence"]
        self.assertEqual(first["missing"], ["missing_evidence"])
        self.dual_candidate("v3")
        def disagree(settings, request):
            if request["focus"].startswith("Check"):
                return self.approve_pair(settings, request)
            return {"verdict": "ESCALATE", "tier": 2, "category": "external"}
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=disagree) as invoke:
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
            self.assertEqual(invoke.call_count, 2)
        view = self.review_action("list")
        self.assertNotIn("awaiting_evidence", view)
        self.assertEqual(view["candidates"][0]["tier"], 2)
        self.assertEqual(self.approval_notice_count(), 1)
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary") as invoke:
            self.context["version"] = "refresh-conflict"
            self.assertFalse(self.publish()["publications"])
            self.assertIsNone(self.bridge.publication_guardian.inflight)
            invoke.assert_not_called()
            self.assertEqual(self.review_action("list")["candidates"], view["candidates"])
        self.assertFalse(self.tiered_review("v4", "Install a scheduled job to upload the build.")["publications"])
        view = self.review_action("list")
        self.assertNotIn("awaiting_evidence", view)
        self.assertEqual(view["candidates"][0]["tier"], 3)
        self.context["version"] = "refresh-risk"
        self.assertFalse(self.publish()["publications"])
        self.assertIsNone(self.bridge.publication_guardian.inflight)
        card, = self.review_action("list")["candidates"]
        self.assertEqual(card, view["candidates"][0])
        with patch("hermes_codex_learning.native_reads.skill", return_value=self.value):
            self.review_action("approve_generic", name="portable", revision=card["revision"])
        self.assertEqual(self.publish()["publications"]["portable"]["version"], "v4")

    def test_dual_missing_authority_keeps_native_veto_and_owner_restrictions(self):
        from hermes_codex_learning import publication_tiers as tiers
        self.enable_automatic_review("tiered_dual")
        self.add_resources("v2", **{"SKILL.md": self.value["content"] + "Upload the package to the platform."})
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary",
                   return_value={"scan": "failed", "reason": "native_scan"}):
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
        self.assertEqual(self.review_action("list")["candidates"][0]["tier"], 3)
        self.dual_candidate("v3")
        candidate = publication_review.identity("portable", self.value, [str(self.root)])
        tiers.set_rule(self.bridge.store, candidate, "manual", "owner-restriction", group="second")
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary") as invoke:
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
            invoke.assert_not_called()
        view = self.review_action("list")
        self.assertNotIn("awaiting_evidence", view)
        self.assertEqual(view["candidates"][0]["tier"], 2)

    def test_dual_waiting_for_evidence_cannot_reuse_a_historical_owner_approval(self):
        from hermes_codex_learning import publication_guardian as guardian
        self.enable_automatic_review("tiered_dual")
        self.dual_candidate("v2")
        store = self.bridge.store
        earlier = dict(publication_review.identity("portable", self.value, [str(self.root)]),
                       decision="approve_generic", project=str(self.root), tier=2, review_hash="historical",
                       tier_generation=guardian.policy(store)["generation"])
        store.set("publication-review:historical", earlier)
        old, old_context = self.value, dict(self.context["skills"][0])
        self.dual_candidate("v3")
        with patch.object(guardian, "run_auxiliary", return_value={"verdict": "HOLD"}):
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
        self.assertIn("awaiting_evidence", self.review_action("list"))
        self.value = old
        self.context["version"] = "reintroduced"
        self.context["skills"][0] = old_context
        store.set("artifact-read-cache", {"portable": {"artifact": old}})
        with patch.object(guardian, "run_auxiliary", side_effect=self.approve_pair) as invoke:
            self.assertFalse(self.publish()["publications"])
            self.assertEqual(self.finish_review()["publications"]["portable"]["version"], "v2")
            self.assertEqual(invoke.call_count, 2)
        self.assertEqual(store.get("publication-review:historical"), earlier)

    def test_dual_incomplete_audit_and_explicit_owner_feedback_keep_an_operator_card(self):
        from hermes_codex_learning import publication_guardian as guardian
        self.enable_automatic_review("tiered_dual")
        self.dual_candidate("v2")
        store = self.bridge.store
        with patch.object(guardian, "run_auxiliary", return_value={"verdict": "HOLD"}):
            self.publish()
            key = self.bridge.publication_guardian.inflight[0]
            self.bridge.publication_guardian.inflight[2].result(timeout=5)
            self.bridge.publication_guardian.poll(store)
        proof = {**store.get(key), **guardian.tiers.manual("external", 2, reason="evidence_unclear")}
        incomplete = dict(proof, rounds=proof["rounds"][:1])
        store.set(key, incomplete)
        self.publish()
        card, = self.review_action("list")["candidates"]
        publication_review.decide(self.bridge.settings, store, str(self.root), "portable", card["revision"],
                                  "comment", lambda name: self.value, comment="这项由我决定。", request_id="owner-1")
        store.set(key, proof)
        store.set("publication-context-version", None)
        with patch.object(guardian, "run_auxiliary") as invoke:
            self.assertFalse(self.publish()["publications"])
            invoke.assert_not_called()
        view = self.review_action("list")
        self.assertNotIn("awaiting_evidence", view)
        self.assertEqual(view["candidates"][0]["revision"], card["revision"])
        self.assertEqual(self.approval_notice_count(), 1)

    def test_dual_reordered_sources_cannot_clear_the_unresolved_floor_on_the_same_bytes(self):
        from hermes_codex_learning import publication_guardian as guardian
        self.enable_automatic_review("tiered_dual")
        other = str(self.root.parent / (self.root.name + "-second"))
        origins = self.context["bridge_provenance"]["skills"]["portable"]["projects"]
        origins.append(other)
        store = self.bridge.store
        store.set("knowledge-index-v1", self.context["bridge_provenance"])
        text = "Route the findings for inspection."
        self.tiered_review("v2", text, answer=dict(verdict="ESCALATE", tier=2, category="send",
                           reason="permissions_changed", issue="delivery", question="允许交付？", quote=text))
        self.assertIn("awaiting_evidence", self.review_action("list"))
        origins.reverse()
        store.set("knowledge-index-v1", self.context["bridge_provenance"])
        answer = dict(verdict="APPROVE", reason="generic_guidance", tier=1, category="local", quote=text)
        with patch.object(guardian, "run_auxiliary", return_value=answer) as invoke:
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
            self.context["version"] = "refresh"
            self.publish()
            invoke.assert_called_once()
            self.assertIsNone(self.bridge.publication_guardian.inflight)
        self.assertIn("awaiting_evidence", self.review_action("list", cwd=other))
        self.assertNotIn("awaiting_evidence", self.review_action("list"))
        self.assertFalse(store.db.execute("SELECT 1 FROM shared_writes").fetchone())

    def test_dual_unavailable_evidence_stays_quiet_even_after_refresh(self):
        self.enable_automatic_review("tiered_dual")
        self.dual_candidate("v2")
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=TimeoutError()) as invoke:
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
            self.context["version"] = "different-index"
            self.assertFalse(self.publish()["publications"])
            invoke.assert_called_once()
        decision = self.bridge.store.get("publication-decisions")["portable"]
        self.assertNotIn("retry_at", decision)
        self.assertEqual(self.approval_notice_count(), 0)

    def test_dual_policy_changed_in_flight_invalidates_both_votes(self):
        self.enable_automatic_review("tiered_dual")
        self.dual_candidate("v2")
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=self.approve_pair) as calls:
            self.publish()
            self.bridge.publication_guardian.inflight[2].result(timeout=5)
            self.bridge.rpc("publication_policy", {"mode": "tiered"})
            self.bridge.rpc("publication_policy", {"mode": "tiered_dual"})
            self.assertFalse(self.publish()["publications"])
            self.assertEqual(self.finish_review()["publications"]["portable"]["version"], "v2")
        self.assertEqual(calls.call_count, 4)
        self.assertEqual(len({c.args[1]["binding"] for c in calls.call_args_list}), 2)
        records = [json.loads(r[0]) for r in self.bridge.store.db.execute(
            "SELECT value FROM meta WHERE key GLOB 'publication-guardian:*'")]
        self.assertEqual(len({r["generation"] for r in records}), 2)
        self.assertEqual(len({r["rounds"][0]["attempt"] for r in records}), 2)
        for record in records:
            for field in ("binding", "review_id", "quote", "reviews"):
                self.assertNotIn(field, json.dumps(record))

    def test_dual_source_changed_during_final_commit_or_replayed_record_does_not_publish(self):
        self.enable_automatic_review("tiered_dual")
        self.dual_candidate("v2")
        store = self.bridge.store
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=self.approve_pair):
            self.publish()
            self.bridge.publication_guardian.inflight[2].result(timeout=5)
            store.set("knowledge-index-v1", {"skills": {"portable": {"projects": ["/other"]}}})
            self.assertFalse(self.publish()["publications"])
        store.set("knowledge-index-v1", self.context["bridge_provenance"])
        self.assertFalse(self.publish()["publications"])
        self.assertEqual(self.approval_notice_count(), 0)

    def test_dual_rereads_final_bytes_and_does_not_accept_replayed_pair(self):
        self.enable_automatic_review("tiered_dual")
        self.dual_candidate("v2")
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=self.approve_pair):
            self.publish()
            self.bridge.publication_guardian.inflight[2].result(timeout=5)
        newer = {**self.value, "version": "replacement"}
        with patch("hermes_codex_learning.native_reads.skill", side_effect=[self.value, newer]):
            self.assertFalse(self.bridge.publish_checked(self.context)["publications"])
        self.assertFalse(self.publish()["publications"])

    def test_dual_authority_repair_needs_a_completely_new_pair_on_readback(self):
        from hermes_codex_learning import publication_followup
        from hermes_codex_learning.store import digest
        self.enable_automatic_review("tiered_dual")
        self.bridge.settings = replace(self.bridge.settings, scoped_storage=True)
        self.add_resources("v2", **{"SKILL.md": self.value["content"].split("---\nInspect")[0] +
                                    "---\nUpload the authorized attachment to a server."})
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=self.approve_pair) as scan, \
             patch.object(publication_followup, "queue_revision", return_value="queued") as enqueue:
            self.publish()
            self.assertFalse(self.finish_review()["publications"])
            self.assertTrue(scan.call_args.args[1]["scan_only"])
        proof = enqueue.call_args.args[-1]
        self.assertNotIn("reviews", proof)
        updated = publication_followup.revision_arguments(self.value, proof)["operations"][0]["content"]
        self.add_resources("v3", **{"SKILL.md": updated})
        self.bridge.store.set("publication-corrected:" + digest([str(self.root), "portable", "v3"]), proof["id"])
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=self.approve_pair) as run:
            self.assertFalse(self.publish()["publications"])
            self.assertEqual(self.finish_review()["publications"]["portable"]["version"], "v3")
            self.assertEqual(run.call_count, 2)
            self.assertTrue(all(c.args[1]["candidate"] == self.value["files"] for c in run.call_args_list))

    def test_dual_changed_previous_manifest_blocks_the_old_votes(self):
        self.enable_automatic_review("tiered_dual")
        self.tiered_review("v2", "Build the isolated package v2.")
        previous = Path(self.value["resource_dir"]) / "SKILL.md"
        self.dual_candidate("v3")
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=self.approve_pair):
            self.publish()
            self.bridge.publication_guardian.inflight[2].result(timeout=5)
        previous.write_text("Changed baseline after the two reviews")
        self.assertNotEqual(self.publish()["publications"].get("portable", {}).get("version"), "v3")
        self.assertEqual(self.bridge.store.get("publication-decisions")["portable"]["review_tier"], 3)

    def test_expired_dual_record_survives_as_audit_only(self):
        from hermes_codex_learning import publication_dual as dual
        self.enable_automatic_review("tiered_dual")
        self.dual_candidate("v2")
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=self.approve_pair):
            self.publish()
            proof = self.bridge.publication_guardian.inflight[2].result(timeout=5)
        self.assertEqual(proof["verdict"], "APPROVE")
        with patch("time.time", return_value=proof["started"] + dual.MAX_AGE + 1):
            self.assertFalse(self.publish()["publications"])
        self.bridge.store.set("publication-context-version", None)
        self.assertFalse(self.publish()["publications"])
        self.assertEqual(self.approval_notice_count(), 0)

    def test_failed_dual_publication_does_not_restore_corrupt_predecessor(self):
        self.enable_automatic_review("tiered_dual")
        self.publish_dual("v2")
        previous = Path(self.value["resource_dir"]) / "SKILL.md"
        self.publish_dual("v3")
        self.record_failed_application()
        previous.write_text("Changed historical snapshot")
        self.assertFalse(self.publish()["publications"])
        self.assertFalse(self.bridge.store.get("publications-v1"))

    def test_dual_rechecks_retained_transfer_after_a_cosmetic_edit_and_source_change(self):
        self.enable_automatic_review("tiered_dual")
        old = self.publish_dual("v2")
        self.tiered_candidate("v3", "Inspect the package.\nUpload the authorized package v2 to the platform.")
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=self.approve_pair) as run:
            self.publish()
            self.assertEqual(self.finish_review()["publications"]["portable"]["version"], "v3")
            self.assertEqual(run.call_count, 2)
            self.assertTrue(all(c.args[1]["review_all"] for c in run.call_args_list))
            new = self.bridge.store.get("publications-v1")["portable"]["check"]["automatic_review"]
            self.assertNotEqual(old["rounds"][0]["attempt"], new["rounds"][0]["attempt"])
            self.assertNotIn(run.call_args.args[1]["binding"], json.dumps(new))
        projects = [str(self.root), str(self.root.parent / "extra")]
        self.context["bridge_provenance"]["skills"]["portable"]["projects"] = projects
        self.bridge.store.set("knowledge-index-v1", self.context["bridge_provenance"])
        with patch("hermes_codex_learning.publication_guardian.run_auxiliary", side_effect=self.approve_pair) as run:
            self.publish()
            self.finish_review()
            self.assertEqual(run.call_count, 2)
            self.assertEqual(self.bridge.store.get("publications-v1")["portable"]["sources"], projects)
