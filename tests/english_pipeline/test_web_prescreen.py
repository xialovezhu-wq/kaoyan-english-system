from __future__ import annotations

import copy
from contextlib import ExitStack
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline.util import canonical_bytes, file_sha256
from english_pipeline.web_review import bundle, checked_zip, inventory, prepare_return, zipped
from english_pipeline.web_prescreen import prescreen_return
from tests.english_pipeline import test_web_review as fixture_module


class EnglishPrescreenTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture_module.WebReviewTests('test_empty_day_does_not_create_fake_zip')
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.repo, self.state = self.fixture.repo, self.fixture.state
        self.package, self.capture = self.fixture.capture('prescreen-test')
        bundled = bundle(self.repo, self.state, date='2026-08-27', snapshot=self.fixture.snapshot)
        self.original, files = checked_zip(Path(bundled['zip_path']))
        self.advice = json.loads(files['advice.template.json'])
        item = self.advice['items'][0]
        item.update(decision='propose', reason='用户已独立掌握本句结构。')
        item['support_record']['history_episodes'] = [{
            'state': 'independent', 'summary': '用户已经独立掌握本句结构。',
            'observed_date': '2026-08-27', 'evidence_ref_indexes': [0]}]
        self.manifest = {'schema_version': 'english_web_return_v1',
            'contract_version': 'english-web-review-v1', 'subject': 'english',
            'bundle_id': bundled['bundle_id'], 'source_commit': 'a' * 40,
            'input_zip_sha256': bundled['zip_sha256']}
        self.calls = []

    def fake_runner(self, **kwargs):
        self.calls.append(kwargs)
        return {'status': 'complete', 'advisory_only': True,
                'not_flagged_is_not_approved': True, 'report_path': str(kwargs['output_dir'] / 'report.json'),
                'checked_count': sum(i['evidence_complete'] for i in kwargs['items']),
                'needs_review_count': 1, 'not_screened_count': sum(not i['evidence_complete'] for i in kwargs['items']),
                'api_requests': 0, 'cache_hits': 1}

    def run_adapter(self, **extra):
        return prescreen_return(repo=self.repo, state=self.state, original=self.original,
            manifest=self.manifest, items=self.advice['items'], return_id='EN-RETURN-' + '1' * 24,
            return_sha256='1' * 64, output_dir=self.fixture.root / 'prescreen',
            runner=self.fake_runner, **extra)

    def write_return(self):
        files = {'advice.json': canonical_bytes(self.advice)}
        files['manifest.json'] = canonical_bytes({**self.manifest, 'files': inventory(files)})
        path = self.fixture.root / 'prescreen-return.zip'; path.write_bytes(zipped(files))
        return path

    def test_exact_original_conversation_with_roles_and_hash_is_sent(self):
        result = self.run_adapter()
        self.assertTrue(result['advisory_only'])
        request = self.calls[-1]
        self.assertEqual(request['source_version'], 'a' * 40)
        self.assertEqual(len(request['items']), 2)
        for claim in request['items']:
            self.assertTrue(claim['evidence_complete'])
            proof = claim['evidence'][0]
            self.assertEqual(proof['sha256'], file_sha256(self.package / 'conversation.json'))
            self.assertEqual(proof['text'].encode(), (self.package / 'conversation.json').read_bytes())
            self.assertEqual([m['role'] for m in json.loads(proof['text'])['messages']], ['user', 'assistant'])

    def test_wrong_role_pointer_is_not_screened_and_does_not_fail_prepare(self):
        self.advice['items'][0]['support_record']['evidence_refs'][0].update(
            pointer='conversation.json#/messages/1', kind='user_message')
        self.run_adapter()
        claim = self.calls[-1]['items'][1]
        self.assertFalse(claim['evidence_complete'])
        self.assertIn('ValidationError', claim['evidence_problem'])
        self.assertEqual(claim['evidence'], [])

    def test_reference_cannot_reopen_another_package_outside_return(self):
        other_root, other = self.fixture.capture('outside-scope', source='OTHER-SOURCE')
        self.advice['items'][0]['support_record']['evidence_refs'][0].update(
            package_id=other['package_id'], package_sha256=other['package_sha256'])
        from english_pipeline.web_review import package_root
        with patch('english_pipeline.web_review.package_root', wraps=package_root) as locate:
            self.run_adapter()
        self.assertTrue(all(call.args[2] != other['package_id'] for call in locate.call_args_list))
        self.assertEqual(self.calls[-1]['items'][1]['evidence_problem'], 'evidence_outside_return_scope')

    def test_missing_or_oversized_context_is_explicit_not_truncated(self):
        with patch('english_pipeline.web_prescreen.MAX_SOURCE_BYTES', 10):
            self.run_adapter()
        for row in self.calls[-1]['items']:
            self.assertFalse(row['evidence_complete'])
            self.assertEqual(row['evidence_problem'], 'evidence_exceeds_adapter_budget')
            self.assertEqual(row['evidence'], [])

    def test_default_isolated_repo_never_loads_real_service(self):
        with patch('english_pipeline.web_prescreen._runner', side_effect=AssertionError('No real API')):
            result = prescreen_return(repo=self.repo, state=self.state, original=self.original,
                manifest=self.manifest, items=self.advice['items'], return_id='EN-RETURN-' + '1' * 24,
                return_sha256='1' * 64, output_dir=self.fixture.root / 'prescreen')
        self.assertEqual(result['status'], 'not_screened')
        self.assertEqual(result['api_requests'], 0)

    def test_hook_adds_only_sidecar_envelope_and_keeps_native_bytes(self):
        source = self.write_return()
        expected_advice = copy.deepcopy(self.advice)
        with patch('english_pipeline.web_prescreen.PRODUCTION_REPO', self.repo), \
                patch('english_pipeline.web_prescreen._runner', return_value=self.fake_runner):
            first = prepare_return(self.repo, self.state, source)
            root = Path(first['review_template']).parent
            prepared_bytes = (root / 'prepared.json').read_bytes()
            template_bytes = (root / 'review.template.json').read_bytes()
            second = prepare_return(self.repo, self.state, source)
        self.assertEqual(first['status'], 'PREPARED')
        self.assertTrue(first['evidence_prescreen']['advisory_only'])
        self.assertEqual(first['return_id'], second['return_id'])
        self.assertEqual(prepared_bytes, (root / 'prepared.json').read_bytes())
        self.assertEqual(template_bytes, (root / 'review.template.json').read_bytes())
        self.assertNotIn('evidence_prescreen', json.loads(prepared_bytes))
        template = json.loads(template_bytes)
        self.assertEqual(template['items'][0], {**expected_advice['items'][0], 'local_decision': 'needs_user'})
        self.assertEqual(first['formal_write_count'], 0)

    def test_api_failure_does_not_change_native_prepare_or_expose_message(self):
        source = self.write_return()
        def fail(**kwargs):
            raise TimeoutError('fake-sensitive-provider-detail')
        with patch('english_pipeline.web_prescreen.PRODUCTION_REPO', self.repo), \
                patch('english_pipeline.web_prescreen._runner', return_value=fail):
            result = prepare_return(self.repo, self.state, source)
        self.assertEqual(result['status'], 'PREPARED')
        self.assertEqual(result['evidence_prescreen']['status'], 'not_screened')
        self.assertEqual(result['evidence_prescreen']['not_screened_count'], 2)
        self.assertNotIn('fake-sensitive-provider-detail', json.dumps(result))
        self.assertEqual(result['formal_write_count'], 0)

    def test_already_formal_items_have_no_new_prescreen_claims(self):
        self.advice['items'][0]['formal_status'] = 'already_formal'
        self.run_adapter()
        self.assertEqual(self.calls[-1]['items'], [])

    def test_shared_core_roundtrip_uses_bound_evidence_and_cache_without_writes(self):
        from english_pipeline.runtime_paths import bridge_root
        bridge = str(bridge_root())
        if not (Path(bridge) / "study_evidence_prescreen.py").is_file():
            self.skipTest("optional external Study-Pro-Bridge evidence prescreener is not configured")
        if bridge not in sys.path:
            self.enterContext(patch.object(sys, 'path', [bridge, *sys.path]))
        if 'study_evidence_prescreen' not in sys.modules:
            self.addCleanup(sys.modules.pop, 'study_evidence_prescreen', None)
        from study_evidence_prescreen import EvidencePrescreener
        calls = []
        def transport(endpoint, payload):
            self.assertEqual(endpoint, 'decisions'); calls.append(payload)
            return {'model': 'gpt-6-luna', 'answers': [
                {'name': q['name'], 'type': 'choice', 'choice': 'insufficient',
                 'probabilities': {'supported': 0.1, 'contradicted': 0.1, 'insufficient': 0.8}}
                for q in payload['questions']], 'usage': {'input_tokens': 100}}
        engine = EvidencePrescreener(self.fixture.root / 'shared-cache', transport=transport)
        kwargs = {'repo': self.repo, 'state': self.state, 'original': self.original,
                  'manifest': self.manifest, 'items': self.advice['items'],
                  'return_id': 'EN-RETURN-' + '1' * 24, 'return_sha256': '1' * 64,
                  'output_dir': self.fixture.root / 'shared-report', 'runner': engine.screen}
        before = {p.name: file_sha256(p) for p in (self.repo / 'bank').iterdir() if p.is_file()}
        first = prescreen_return(**kwargs)
        second = prescreen_return(**kwargs)
        self.assertEqual(first['needs_review_count'], 2)
        self.assertEqual(first['api_requests'], 1)
        self.assertEqual(second['api_requests'], 0)
        self.assertEqual(second['cache_hits'], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(before, {p.name: file_sha256(p) for p in (self.repo / 'bank').iterdir() if p.is_file()})
        self.assertTrue(second['advisory_only'])
        self.assertEqual(second['formal_write_count'], 0)


class PrescreenFixtureTests(unittest.TestCase):
    def test_interrupted_setup_restores_the_callers_patches(self):
        from english_pipeline import cold_storage, web_prescreen
        from tests.english_pipeline.cold_fixture import install_cold_fixture

        install_cold_fixture(self, Path(self.enterContext(tempfile.TemporaryDirectory())))
        central = cold_storage._central
        blocker = patch.object(web_prescreen, '_runner', side_effect=AssertionError('unexpected service'))
        service = blocker.start()
        self.addCleanup(blocker.stop)
        nested = fixture_module.WebReviewTests
        setup, teardown = nested.setUp, nested.tearDown
        method = 'test_exact_original_conversation_with_roles_and_hash_is_sent'
        for stage, fault, counts in (
            ('setup', RuntimeError, (1, 0, 0)),
            ('setup', unittest.SkipTest, (0, 0, 1)),
            ('body', AssertionError, (0, 1, 0)),
            ('body', unittest.SkipTest, (0, 0, 1)),
            ('body', None, (0, 0, 0)),
        ):
            with self.subTest(stage=stage, fault=fault), ExitStack() as guard:
                events = []
                case = EnglishPrescreenTests(method)
                original_body = getattr(case, method)

                def start(fixture):
                    # A failing regression must also release the synthetic fixture.
                    guard.callback(fixture.doCleanups)
                    setup(fixture)
                    guard.callback(fixture.temp.cleanup)
                    fixture.addCleanup(events.append, 'cleanup')
                    self.assertIsNot(cold_storage._central, central)
                    self.assertIs(cold_storage.COLD_ROOT, fixture.cold_root)
                    events.append('setup')
                    if stage == 'setup':
                        raise fault('injected setup interruption')

                def finish(fixture):
                    self.assertIs(cold_storage._central(), fixture.cold_api)
                    events.append('teardown')
                    teardown(fixture)

                def body():
                    original_body()
                    events.append('body')
                    if fault:
                        raise fault('injected body interruption')

                setattr(case, method, body)
                with patch.object(nested, 'setUp', start), patch.object(nested, 'tearDown', finish):
                    result = case.run()
                self.assertEqual(result.testsRun, 1)
                self.assertEqual((len(result.errors), len(result.failures), len(result.skipped)), counts)
                expected = ['setup', 'cleanup'] if stage == 'setup' else ['setup', 'body', 'teardown', 'cleanup']
                self.assertEqual(events, expected)
                self.assertIs(cold_storage.COLD_ROOT, self.cold_root)
                self.assertIs(cold_storage._central, central)
                self.assertIs(cold_storage._central(), self.cold_api)
                self.assertIs(web_prescreen._runner, service)
                service.assert_not_called()


if __name__ == '__main__':
    unittest.main()
