"""Synthetic memory retrieval and local backend acceptance boundaries."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import patch

from english_pipeline import memory_backends as backends, memory_cli
from english_pipeline.errors import ValidationError
from english_pipeline.memory_query import query_memory_context
from english_pipeline.memory_store import build_memory_projection, export_safe_mirror
from english_pipeline.personal_summary import SCHEMA, publish_personal_summaries
from english_pipeline.util import atomic_write_json, canonical_bytes, load_json, object_sha256
from tests.english_pipeline import test_memory_store as store


class BackendTests(store.MemoryFixture):
    def setUp(self):
        super().setUp()
        self.repo = self.repo.resolve()
        self.state = self.repo / 'intake'
        self.publish()
        build_memory_projection(self.repo, self.state)
        self.mirror = Path(export_safe_mirror(self.repo, self.state)['path'])
        self.selection = self.state / 'memory/backend-selection.json'
        self.runtime = self.repo / 'test-runtime'
        real_ready = backends._load_ready
        guard = patch.object(backends, '_load_ready', side_effect=lambda _, name, mirror: real_ready(self.runtime, name, mirror))
        guard.start()
        self.addCleanup(guard.stop)

    def prepare(self, backend):
        info = backends.inspect_mirror(self.mirror)
        ready = dict(schema_version=backends.SCHEMA, backend=backend, status='ready', provider='local', api_requests=0,
                     package_version='fixture-1', index_verification=dict(status='PASS', note_count=1,
                     embedded_note_count=1, pending_chunks=0, vector_count=1), **info)
        atomic_write_json(self.runtime / 'states' / backend / info['corpus_id'] / 'ready.json', ready)
        pointer = dict(schema_version=backends.SCHEMA, backend=backend, status='ready', corpus_id=info['corpus_id'],
                       mirror_dir=str(self.mirror), ready_sha256=object_sha256(ready))
        atomic_write_json(self.runtime / 'prepared' / f"{backend}-{object_sha256(str(self.mirror))[:16]}.json", pointer)
        atomic_write_json(self.selection, dict(backend=backend, ready_sha256=pointer['ready_sha256'],
                         package_version=ready['package_version'], mirror_sha256=info['mirror_sha256']))
        return next(iter(info['members']))

    def query(self, *arguments):
        parser = argparse.ArgumentParser()
        memory_cli.add_memory_commands(parser.add_subparsers(dest='command'), parents=[])
        args = parser.parse_args(['query-memory-context', '--query', 'apposition', *arguments])
        args.repo_root, args.state_dir = self.repo, self.state
        result = memory_cli.run_memory_command(args)
        self.assertEqual(result['matched'][0]['key'], self.record['key'])
        return result['backend']

    def test_explicit_backend_cannot_bypass_local_selection_and_verification(self):
        with patch.object(backends, 'search_candidates', side_effect=AssertionError('unapproved lookup')):
            self.assertEqual(self.query('--backend', 'qmd')['status'], 'degraded')
            atomic_write_json(self.selection, dict(backend='qmd'))
            self.assertEqual(self.query()['status'], 'degraded')
            self.prepare('qmd')
            self.assertEqual(self.query('--backend', 'basic-memory')['status'], 'degraded')
            selected = load_json(self.selection)
            for field in ('package_version', 'mirror_sha256', 'ready_sha256'):
                atomic_write_json(self.selection, {**selected, field: 'other'})
                with self.subTest(field=field):
                    self.assertEqual(self.query()['status'], 'degraded')
            atomic_write_json(self.selection, selected)
            atomic_write_json(self.mirror / 'manifest.json', {})
            self.assertEqual(self.query()['status'], 'degraded')
            self.assertEqual(memory_cli._selected_backend(self.state), 'native')

    def test_failed_local_acceptance_and_scoped_qmd_never_contact_a_worker(self):
        self.prepare('qmd')
        with patch.object(backends, '_exchange', side_effect=AssertionError('worker out of scope')):
            self.assertEqual(self.query('--source-id', 'ARTICLE-A')['degraded'], 'scoped_query_native_only')
            self.assertEqual(self.query('--as-of', '2026-09-02')['degraded'], 'scoped_query_native_only')
            receipt = next((self.runtime / 'states/qmd').glob('*/ready.json'))
            pointer = next((self.runtime / 'prepared').glob('qmd-*.json'))
            row = load_json(receipt)
            row['index_verification']['pending_chunks'] = 1
            atomic_write_json(receipt, row)
            for path in [pointer, self.selection]:
                atomic_write_json(path, {**load_json(path), 'ready_sha256': object_sha256(row)})
            self.assertEqual(self.query()['status'], 'degraded')
            self.assertEqual(memory_cli._selected_backend(self.state), 'native')

    def test_ready_both_adapters_and_bounded_native_fallback(self):
        for backend in ('qmd', 'basic-memory'):
            rel = self.prepare(backend)
            args = () if backend == 'qmd' else ('--source-id', 'ARTICLE-A', '--unit-id', 'S01')
            with patch.object(backends, '_exchange', return_value=dict(status='ready', candidates=[dict(path=rel)])) as exchange:
                self.assertEqual(self.query(*args)['status'], 'ready')
                _, request, timeout = exchange.call_args.args
                self.assertGreater(timeout, 0)
                self.assertLessEqual(timeout, 2.0)
                if args:
                    self.assertEqual(request['filters']['source_ids'], {'$contains': 'ARTICLE-A'})
                    self.assertEqual(request['filters']['unit_ids'], {'$contains': 'S01'})
                with patch.object(backends, '_exchange', side_effect=TimeoutError):
                    self.assertEqual(self.query(*args)['degraded'], 'timeout')
                with patch.object(backends, '_exchange', side_effect=ConnectionRefusedError):
                    self.assertEqual(self.query(*args)['degraded'], 'not_prepared_or_not_warm')
                self.assertEqual(self.query('--key', self.record['key'])['name'], 'native')
                self.assertEqual(exchange.call_count, 1)

    def test_inconsistent_receipts_and_invalid_requests_never_contact_a_worker(self):
        self.prepare('basic-memory')
        receipt = next((self.runtime / 'states/basic-memory').glob('*/ready.json'))
        pointer = next((self.runtime / 'prepared').glob('basic-memory-*.json'))
        original = load_json(receipt)
        with patch.object(backends, '_exchange', side_effect=AssertionError('unexpected worker')):
            self.assertEqual(self.query('--unlocked-question-id', 'Q21')['degraded'], 'scoped_query_native_only')
            with self.assertRaises(ValidationError):
                self.query('--query', 'x' * 1001)
            for row in (dict(original, corpus_id='0' * 16),
                        dict(original, index_verification=dict(original['index_verification'], vector_count=True))):
                atomic_write_json(receipt, row)
                for path in (pointer, self.selection):
                    atomic_write_json(path, dict(load_json(path), ready_sha256=object_sha256(row)))
                self.assertEqual(self.query()['status'], 'degraded')

    def test_compact_budget_retains_native_fallback_status_without_partial_evidence(self):
        parser = argparse.ArgumentParser()
        memory_cli.add_memory_commands(parser.add_subparsers(dest='command'), parents=[])
        for maximum in (512, 640, 1024, 2048, 6144):
            args = parser.parse_args(['query-memory-context', '--query', 'apposition',
                                      '--backend', 'qmd', '--max-bytes', str(maximum)])
            args.repo_root, args.state_dir = self.repo, self.state
            result = memory_cli.run_memory_command(args)
            with self.subTest(maximum=maximum):
                self.assertLessEqual(len(canonical_bytes(result)), maximum)
                self.assertEqual(result['backend']['degraded'], 'backend_not_selected')
                self.assertEqual(result['formal_write_count'], 0)
                if result['matched']:
                    self.assertEqual(result['matched'][0]['latest_observation']['first_attempt'],
                                     self.record['episodes'][0]['first_attempt'])


class DiagramOrderTests(store.MemoryFixture):
    def test_only_verified_earlier_articles_and_sentences_reach_the_diagram(self):
        current = 'EXAM-READING-2020-T2'
        eligible = []
        records = []
        for n, (origin, unit, allowed) in enumerate([
                ('EXAM-READING-2019-T4', 'S50', True), ('EXAM-READING-2020-T1', 'S12', True),
                (current, 'S2', True), (current, 'S10', True), (current, 'S11', False),
                ('EXAM-READING-2020-T3', 'S01', False), ('EXAM-READING-2021-T1', 'S01', False)]):
            ep = {**self.record['episodes'][0], 'source_id': origin, 'unit_id': unit, 'episode_id': f'turn-{n}'}
            key = f'word:test-{n}'
            records.append({**self.record, 'key': key, 'aliases': [], 'episodes': [ep]})
            if allowed:
                eligible.append(key)
        publish_personal_summaries(self.repo, self.state, {'schema_version': SCHEMA, 'records': records},
                                   bootstrap_existing_formal=True)
        build_memory_projection(self.repo, self.state)
        result = query_memory_context(self.repo, self.state, diagram=True, source_id=current,
            article_container_id=current, unit_id='S10', keys=[r['key'] for r in records], max_bytes=16384)
        self.assertEqual([r['key'] for r in result['matched']], eligible)
        self.assertEqual([r['scope_match'] for r in result['matched']],
                         ['other_article', 'other_article', 'same_article', 'exact_unit'])

    def test_prior_examples_require_one_ordered_article_and_a_real_sentence(self):
        from english_pipeline.memory_query import _lexical_article

        current = 'EXAM-READING-2020-T2'
        earlier = 'EXAM-READING-2020-T1'

        def match(source, units, *, boundary=current, other=None, questions=()):
            bindings = [dict(source_ids=[source], unit_ids=units, question_ids=list(questions))]
            if other:
                bindings.append(dict(source_ids=[other], unit_ids=['S01'], question_ids=[]))
            return _lexical_article(dict(bindings=bindings, question_ids=[]), boundary, boundary, 'S10')

        for source, units, options in [
                (earlier, [earlier], {}), (earlier, ['S00'], {}), (earlier, ['Q21-A'], {}), (earlier, ['S03'], dict(questions=['Q21'])),
                (current, ['S02', 'S11'], {}), (earlier, ['S02'], dict(other=current)),
                ('RAW-ARTICLE-A', ['S01'], dict(boundary='RAW-ARTICLE-B')),
                ('EXAM-READING-2020-T0', ['S01'], {}), ('EXAM-READING-2019-T9', ['S01'], {})]:
            with self.subTest(source=source, units=units, options=options):
                self.assertIsNone(match(source, units, **options))
        self.assertEqual(match('RAW-ARTICLE-B', ['S09'], boundary='RAW-ARTICLE-B'),
                         ('same_article', 'RAW-ARTICLE-B'))
        self.assertEqual(match(earlier, [earlier, 'S11']), ('other_article', earlier))


class ScopedHistoryTests(store.MemoryFixture):
    def test_a_single_conflicting_tab_is_not_evidence_for_the_declared_question(self):
        episode = self.record['episodes'][0]
        episode.update(question_id='Q21', unit_id='Q21-STEM')
        for n, unit in enumerate(('Q22-STEM', 'review-q22', 'Q21-Q22-FULL-REVIEW')):
            self.record['episodes'].append(dict(episode, episode_id=f'other-{n}', unit_id=unit,
                                                 first_attempt='WRONG_QUESTION', study_date=f'2026-09-0{n+2}'))
        self.record['episodes'].append(dict(episode, episode_id='unbound', question_id='Q22',
                                             unit_id='Q21-STEM', first_attempt='WRONG_QUESTION'))
        self.publish()
        build_memory_projection(self.repo, self.state)
        for view in ('teaching', 'history', 'audit'):
            for unit in (None, 'Q21-STEM', 'Q22-STEM'):
                with self.subTest(view=view, unit=unit):
                    result = query_memory_context(self.repo, self.state, keys=[self.record['key']],
                        source_id='ARTICLE-A', question_id='Q21', unit_id=unit, view=view)
                    self.assertEqual(bool(result['matched']), unit != 'Q22-STEM')
                    self.assertNotIn('WRONG_QUESTION', str(result))
        for unit in ('Q21-STEM', 'Q22-STEM', 'Q22'):
            for source in ('ARTICLE-A', None):
                with self.subTest(implicit_tab=unit, source=source):
                    result = query_memory_context(self.repo, self.state, keys=[self.record['key']],
                        source_id=source, unit_id=unit, view='history')
                    self.assertEqual(bool(result['matched']), bool(source and unit == 'Q21-STEM'))
                    self.assertNotIn('WRONG_QUESTION', str(result))
        history = query_memory_context(self.repo, self.state, keys=[self.record['key']], view='history',
                                       max_bytes=16384)
        self.assertEqual(len(history['matched'][0]['episodes']), 5)

    def test_reading_witness_cannot_expand_to_another_tab_or_missing_question(self):
        from english_pipeline.memory_query import _reviewed_reading_unit

        source, article = 'ARTICLE-A', 'EXAM-READING-2019-T1'
        witness = json.dumps(dict(source_id=source, article=article, unit_id='Q21-A'))
        for questions, units, allowed in [
                (['Q21'], ['Q21-A', article], True), (['Q21'], ['Q21-A', 'Q21-B'], False),
                (['Q21'], ['Q21-A', 'Q22-A'], False), ([], ['Q21-A'], False)]:
            scope = dict(bindings=[dict(source_ids=[source, article], unit_ids=units)],
                         question_ids=questions, unit_ids=units)
            with self.subTest(questions=questions, units=units):
                self.assertEqual(_reviewed_reading_unit(witness, scope, source, 'Q21-A', 'Q21',
                                                       protected=True, authorized=True), allowed)

    def test_review_closing_while_reading_discards_the_result(self):
        self.record['visibility'] = 'protected'
        self.record['episodes'][0].update(question_id='Q21', unit_id='Q21-STEM', first_attempt='PRIVATE_REVIEW')
        self.publish()
        build_memory_projection(self.repo, self.state)
        with patch('english_pipeline.question_scope.review_withdrawn', side_effect=[False, True], create=True):
            result = query_memory_context(self.repo, self.state, keys=self.record['aliases'],
                source_id='ARTICLE-A', question_id='Q21', unlocked_question_ids=['Q21'])
        self.assertEqual(result['matched'], [])
        self.assertEqual(result['pending'], [{'reason': 'question_review_withdrawn_during_query'}])
        self.assertNotIn('PRIVATE_REVIEW', str(result))
        self.assertNotIn(self.record['key'], str(result))

    def test_withdrawal_invalidates_memory_for_this_question(self):
        from english_pipeline import article_demo as demo, article_workspace as workspace

        root = self.repo.resolve() / 'synthetic'
        repo = root / 'repo'
        state = repo / 'intake'
        demo.build_material(repo)
        (repo / 'articles/record.md').write_bytes(self.source.read_bytes())
        ctx = demo.conversation(root, 0)
        current = workspace.apply(repo, root, ctx, dict(
            operation='open', operation_id='open', entity_key=demo.KEY, active_unit_id='Q21'))
        binding = workspace.read_article(repo, root, demo.KEY)['binding']
        alias = 'articles/synthetic-1.md'
        self.record['visibility'] = 'protected'
        self.record['episodes'][0].update(source_id=demo.KEY, source_article=alias, source_hash=binding['source_hash'],
                                         question_id='Q21', unit_id='Q21-STEM', first_attempt='PRIVATE_REVIEW')
        publish_personal_summaries(repo, state, dict(schema_version=SCHEMA, records=[self.record]),
                                   bootstrap_existing_formal=True)
        build_memory_projection(repo, state)
        immutable = {p: p.read_bytes() for p in state.rglob('*') if p.is_file()}

        def save(change):
            nonlocal current
            current = workspace.apply(repo, root, ctx, dict(operation='patch', entity_key=demo.KEY,
                operation_id='patch-' + str(current['revision']), expected_revision=current['revision'],
                **workspace.scope(current), changes=[change]))

        def check(allowed):
            db_path = workspace.path_for(root, demo.KEY)
            before = db_path.read_bytes()
            for source in (demo.KEY, alias):
                for view in ('teaching', 'history', 'audit'):
                    for request in (dict(keys=self.record['aliases']), dict(ids=['E-OLD'])):
                        with self.subTest(source=source, view=view, request=request, allowed=allowed):
                            result = query_memory_context(repo, state, **request, source_id=source,
                                question_id='Q21', unlocked_question_ids=['Q21'], view=view)
                            self.assertEqual('PRIVATE_REVIEW' in str(result), allowed)
                            self.assertEqual(result['formal_write_count'], 0)
            self.assertEqual(db_path.read_bytes(), before)
            self.assertEqual({p: p.read_bytes() for p in state.rglob('*') if p.is_file()}, immutable)

        text = f'{demo.KEY} Q21 给我答案和解析'
        grant = dict(unit='Q21', role='question_request', permission='review',
                     unlocked_question=demo.KEY + '/Q21', evidence=dict(message_id='now', quote=text))
        ctx = demo.conversation(root, 0, [('user', 'now', text)])
        save(grant)
        check(True)
        save(dict(unit='Q21', role='protect'))
        check(False)
        ctx = demo.conversation(root, 0, [('user', 'hold', '先撤回。'), ('user', 'now', text)])
        save(grant)
        check(True)
        current = workspace.apply(repo, root, ctx, dict(operation='reset', operation_id='reset',
            entity_key=demo.KEY, **workspace.scope(current), expected_revision=current['revision'],
            new_source_version=current['source_version'], active_unit_id='Q21'))
        check(False)
