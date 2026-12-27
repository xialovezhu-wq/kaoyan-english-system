"""Synthetic source maintenance, publication, lookup and recovery boundaries."""
from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from english_pipeline import memory_backends as backends, memory_cli, sentence_support as support
from english_pipeline.errors import IdempotencyConflict, ValidationError
from english_pipeline.memory_query import query_memory_context
from english_pipeline.memory_store import build_memory_projection, export_safe_mirror
from english_pipeline.packages import create_conversation_package
from english_pipeline.nightly import freeze_nightly
from english_pipeline.personal_summary import SCHEMA, key_hash, publish_personal_summaries, query_personal_summary
from english_pipeline.summary_source_review import REVIEW_SCHEMA, SummarySourceReview
from english_pipeline.util import atomic_write_json, canonical_bytes, file_sha256, load_json, object_sha256
from tests.english_pipeline import test_direct_packages as packages, test_memory_store as store


class EvidenceTests(store.MemoryFixture):
    def setUp(self):
        super().setUp()
        self.repo = self.repo.resolve()
        self.state = self.repo / 'intake'
        self.chat = self.repo / 'articles/chat.json'
        atomic_write_json(self.chat, {'messages': [
            {'role': 'user', 'content': 'I thought yields meant gives.', 'created_at': '2026-09-01T00:10:00+08:00'},
            {'role': 'assistant', 'content': 'Check the noun here.'},
            {'role': 'user', 'content': 'I chose the noun.', 'created_at': '2026-09-03T00:10:00+08:00'}]})
        self.ep = self.record['episodes'][0]
        self.ep.update(episode_id='turn-0', first_attempt='I thought yields meant gives.',
                       first_attempt_hint_dependence='none', followup_status='not_observed',
                       hint_dependence='not_observed', later_observation='未观察到用户后续作答。',
                       evidence=[self.ref(self.chat, '/messages/0')])
        self.record.update(key='word:yield', aliases=[])
        self.document = {'schema_version': SCHEMA, 'records': [self.record]}

    def ref(self, path, locator):
        return dict(path=str(path.relative_to(self.repo)), sha256=file_sha256(path), locator=locator)

    def review(self, sources, **extra):
        return dict(schema_version=REVIEW_SCHEMA, purpose='explicit_summary_maintenance',
                    summary_input_sha256=object_sha256(self.document), sources=sources, **extra)

    def reviewed_source(self, path, *locators, kind='learner_dialogue'):
        return dict(path=str(path.relative_to(self.repo)), sha256=file_sha256(path), kind=kind, locators=list(locators))

    def test_date_and_every_locator_are_required_before_current_moves(self):
        self.publish()
        idx = self.state / 'personal-summary/current.json'
        before = idx.read_bytes()
        for field, value in [('study_date', None), ('study_date', '2026-02-29'), ('locator', None),
                             ('locator', '/messages/42'), ('locator', 'lines/1-789'), ('locators', ['/messages/0', '/bad'])]:
            with self.subTest(field=field, value=value):
                item = copy.deepcopy(self.record)
                item.update(key='word:other', aliases=[])
                dest = item['episodes'][0]
                if field != 'study_date':
                    dest = dest['evidence'][0]
                    dest.pop('locator')
                if value is None:
                    dest.pop(field, None)
                else:
                    dest[field] = value
                with self.assertRaises(ValidationError):
                    self.publish(item)
                self.assertEqual(before, idx.read_bytes())
        self.publish()
        self.assertEqual(len(query_personal_summary(self.state, keys=['word:yield'])['matched']), 1)

    def test_original_date_binds_each_old_reference_and_backfill(self):
        self.ep.update(study_date='2026-09-03', first_attempt='I chose the noun.', episode_id='turn-2',
                       evidence=[self.ref(self.chat, '/messages/2')])
        self.publish()
        older = copy.deepcopy(self.record)
        old = older['episodes'][0]
        old.update(episode_id='turn-0', first_attempt='I thought yields meant gives.', study_date='2026-09-01',
                   evidence=[self.ref(self.chat, '/messages/0')])
        idx = self.state / 'personal-summary/current.json'
        before = idx.read_bytes()
        for date, status in [('2026-09-01', None), ('2026-09-01', 'new_learning'),
                             ('2026-09-03', 'historical_evidence_backfill_not_new_learning')]:
            with self.subTest(date=date, status=status):
                old['study_date'] = date
                if status:
                    old['observation_status'] = status
                with self.assertRaises(ValidationError):
                    self.publish(older)
                self.assertEqual(before, idx.read_bytes())
        old.update(study_date='2026-09-01', observation_status='historical_evidence_backfill_not_new_learning')
        old['evidence'][0]['study_date'] = '2026-09-03'
        with self.assertRaises(ValidationError):
            self.publish(older)
        old['evidence'][0]['study_date'] = '2026-09-01'
        older.update(latest_episode_id='turn-2', teaching_hint='Only the early meaning.')
        self.publish(older)
        self.publish(older)
        result = query_personal_summary(self.state, keys=['word:yield'])['matched'][0]
        self.assertEqual([e['study_date'] for e in result['episodes']], ['2026-09-03', '2026-09-01'])
        self.assertEqual(result['episodes'][1]['observation_status'], old['observation_status'])
        self.assertEqual(result['teaching_hint'], self.record['teaching_hint'])

    def test_an_external_prior_observation_keeps_its_exact_date_and_locator(self):
        original = self.repo / 'articles/old-observations.json'
        atomic_write_json(original, {'observations': [
            {'episode_id': 'original', 'study_date': '2026-09-01', 'answer': 'I chose the verb.'},
            {'episode_id': 'another', 'study_date': '2026-09-01', 'answer': 'I chose the noun.'}]})
        self.ep['source_episode_id'] = 'original'
        for day, locator in [('2026-09-02', '/observations/0/answer'), ('2026-09-01', '/observations/1/answer')]:
            self.ep.update(study_date=day, evidence=[self.ref(original, locator)])
            with self.subTest(day=day, locator=locator), self.assertRaises(ValidationError):
                self.publish()
        self.ep.update(study_date='2026-09-01', evidence=[self.ref(original, '/observations/0/answer')])
        self.publish()

    def test_followup_does_not_infer_first_hint_or_performance(self):
        self.ep.pop('first_attempt_hint_dependence')
        with self.assertRaises(ValidationError):
            self.publish()
        self.ep.update(first_attempt_hint_dependence='none')
        for text in ['I independently corrected it.', '未观察到用户后续作答。实际已经独立答对。']:
            self.ep['later_observation'] = text
            with self.subTest(text=text), self.assertRaises(ValidationError):
                self.publish()
        self.ep.update(later_observation='No follow-up observed.')
        self.publish()
        self.publish()
        old = copy.deepcopy(self.record)
        old.update(key='word:legacy')
        old['episodes'][0].pop('first_attempt_hint_dependence')
        old['episodes'][0].pop('followup_status')
        self.publish(old)
        self.assertNotIn('first_attempt_hint_dependence', query_personal_summary(
            self.state, keys=['word:legacy'])['matched'][0]['episodes'][0])

    def test_unobserved_variants_do_not_admit_performance_claims_or_erase_real_followups(self):
        for index, text in enumerate(('尚未观察到本人后续作答。', 'No follow-up response was observed.')):
            self.record['key'] = f'word:variant-{index}'
            self.ep.update(later_observation=text, episode_id=f'variant-{index}')
            self.publish()
            for extra in (' The learner then answered correctly.', '稍后已独立改对。'):
                bad = copy.deepcopy(self.record)
                bad['key'] += '-bad'
                bad['episodes'][0]['later_observation'] += extra
                with self.subTest(text=text, extra=extra), self.assertRaises(ValidationError):
                    self.publish(bad)
        self.ep.update(episode_id='observed', followup_status='independent', hint_dependence='none',
                       followup_evidence_index=1, later_observation='I chose the noun.')
        self.ep['evidence'].append(self.ref(self.chat, '/messages/2'))
        self.record['key'] = 'word:observed'
        self.publish()
        result = query_personal_summary(self.state, keys=['word:observed'])['matched'][0]['episodes'][0]
        self.assertEqual((result['followup_status'], result['later_observation']), ('independent', 'I chose the noun.'))

    def media_fixture(self, filename, locators):
        import base64
        import wave
        path = self.repo / filename
        if filename.endswith('.wav'):
            with wave.open(str(path), 'wb') as out:
                out.setparams((1, 1, 8000, 0, 'NONE', 'not compressed'))
                out.writeframes(b'\x80' * 8000)
        else:
            path.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk'
                                              '+A8AAQUBAScY42YAAAAASUVORK5CYII='))
        root, receipt = create_conversation_package(self.state, dict(
            segment_key=filename, thread_ref=filename, idempotency_key=filename, occurred_at='2026-09-01T09:00:00+08:00',
            source=dict(source_id='fixture', source_hash='a' * 64, sentence_id='S01',
                        source_kind='article', answer_exposure='answer_free', source_sentence='Yields may vary.'),
            conversation=[dict(role='user', content=self.ep['first_attempt'], attachment_refs=['ATT-001'])],
            attachments=[dict(path=str(path), role='other_attachment')]))
        chat = root / 'conversation.json'
        self.ep['evidence'] = [self.ref(chat, '/messages/0')]
        original = root / load_json(root / 'manifest.json')['attachments'][0]['path']
        sources = [self.reviewed_source(chat, '/messages/0'),
                   self.reviewed_source(original, *locators, kind='source_text'),
                   self.reviewed_source(self.source_file(), 'lines/1-2', kind='formal_advice')]
        confirmation = dict(schema_version='english_summary_media_review_v1', purpose='explicit_summary_maintenance',
            summary_input_sha256=object_sha256(self.document), package_id=receipt['package_id'],
            package_sha256=receipt['package_sha256'], attachment_id='ATT-001', source_sha256=file_sha256(original),
            reviewer='local-reviewer', reviewed_at='2026-10-01T11:00:00+08:00', method='direct_inspection',
            locators=list(locators))
        return sources, confirmation

    def receipt_for_media(self, sources, confirmation):
        proof = self.repo / 'reviewer/inspection.json'
        atomic_write_json(proof, confirmation)
        sources[1]['media_review'] = dict(path='reviewer/inspection.json', sha256=file_sha256(proof))
        return proof

    def test_sealed_image_needs_a_separate_bound_inspection_receipt(self):
        sources, confirmation = self.media_fixture('scan.png', ['pages/1-1'])
        full = dict(scope='full', package_ids=[confirmation['package_id']])
        def inspect(**scope):
            return SummarySourceReview(self.repo, self.review(sources, **scope), self.document)
        partial = inspect().report['sources']
        self.assertEqual((partial[1]['read'], partial[1]['unread']), ([], ['pages/1-1']))
        self.assertTrue(partial[0]['unread_attachments'])
        with self.assertRaises(ValidationError):
            inspect(**full)
        sources[1]['media_review'] = {'viewed': True}
        with self.assertRaises(ValidationError):
            inspect(**full)
        for field, value in [('source_sha256', 'a' * 64), ('package_sha256', 'b' * 64),
                ('attachment_id', 'ATT-002'), ('purpose', 'preview'), ('summary_input_sha256', 'c' * 64),
                ('locators', ['pages/1-2']), ('reviewer', ''), ('reviewed_at', 'unverified'), ('method', 'byte_read')]:
            self.receipt_for_media(sources, {**confirmation, field: value})
            with self.subTest(field=field), self.assertRaises(ValidationError):
                inspect(**full)
        proof = self.receipt_for_media(sources, confirmation)
        checked = inspect(**full)
        self.assertEqual(checked.report['sources'][1]['read'], ['pages/1-1'])
        self.assertEqual(checked.report['sources'][1]['media_review_sha256'], file_sha256(proof))
        proof.write_text('{}')
        with self.assertRaises(ValidationError):
            checked.store(self.state / 'personal-summary')
        with self.assertRaises(ValidationError):
            inspect(**full)
        self.receipt_for_media(sources, confirmation)
        result = publish_personal_summaries(self.repo, self.state, self.document,
                                           source_review=self.review(sources, **full))
        saved = load_json(Path(result['source_review_path']))
        self.assertEqual(saved['sources'][1]['unread'], [])
        self.assertEqual(result['formal_write_count'], 0)

    def test_inspected_media_is_not_a_learner_answer_or_a_text_quote(self):
        sources, proof = self.media_fixture('work.png', ['pages/1-1'])
        sources[1]['kind'] = 'learner_record'
        self.receipt_for_media(sources, proof)
        checked = SummarySourceReview(self.repo, self.review(sources), self.document)
        media = self.ref(self.repo / sources[1]['path'], 'pages/1-1')
        with self.assertRaises(ValidationError):
            checked.validate_episode({**self.ep, 'evidence': [media]})
        with self.assertRaises(ValidationError):
            checked.validate_episode({**self.ep, 'evidence': [*self.ep['evidence'], dict(media, quote='I wrote this.')]})

    def test_coverage_of_verified_media_intervals_is_bounded_by_the_original(self):
        sources, proof = self.media_fixture('sample.wav', ['ms/0-200', 'ms/600-1000'])
        full = dict(scope='full', package_ids=[proof['package_id']])
        def check(locators, **scope):
            sources[1]['locators'] = locators
            self.receipt_for_media(sources, {**proof, 'locators': locators})
            return SummarySourceReview(self.repo, self.review(sources, **scope), self.document).report['sources'][1]
        self.assertEqual(check(proof['locators'])['unread'], ['ms/200-600'])
        for bad in [proof['locators'], ['ms/0-1001'], ['ms/0-1000', 'ms/100-100'], ['pages/1-1']]:
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                check(bad, **full)
        self.assertEqual(check(['ms/0-500', 'ms/500-1000'], **full)['unread'], [])

    def test_full_and_partial_review_report_actual_gaps(self):
        lines = self.repo / 'articles/review.md'
        lines.write_text('intro\nfirst\nmiddle\nlast\n')
        sources = [self.reviewed_source(self.chat, '/messages/0', '/messages/2'),
                   self.reviewed_source(lines, 'lines/1-1', 'lines/4-4', kind='formal_advice')]
        receipt = publish_personal_summaries(self.repo, self.state, self.document, source_review=self.review(sources))
        report = load_json(Path(receipt['source_review_path']))
        self.assertEqual(report['scope'], 'partial')
        self.assertEqual([row['unread'] for row in report['sources']], [['/messages/1'], ['lines/2-3']])
        self.assertEqual(report['sources'][0]['read'], sources[0]['locators'])
        self.assertNotIn('I thought', json.dumps(report))
        with self.assertRaises(ValidationError):
            SummarySourceReview(self.repo, self.review(sources, scope='full'), self.document)

    def test_formal_date_cannot_replace_the_original_learner_day(self):
        note = self.repo / 'articles/learner.md'
        note.write_text('I used the noun.\n')
        self.ep.update(study_date='2026-09-03', evidence=[
            self.ref(note, 'lines/1-1'), self.ref(self.source_file(), 'lines/1-1')])
        sources = [dict(self.reviewed_source(note, 'lines/1-1', kind='learner_record'), study_dates=['2026-09-01']),
                   dict(self.reviewed_source(self.source_file(), 'lines/1-1', kind='formal_advice'),
                        study_dates=['2026-09-03'])]
        with self.assertRaises(ValidationError):
            publish_personal_summaries(self.repo, self.state, self.document, source_review=self.review(sources))
        self.ep['study_date'] = '2026-09-01'
        self.assertEqual(publish_personal_summaries(self.repo, self.state, self.document,
                         source_review=self.review(sources))['status'], 'published')

    def test_unread_json_nodes_and_entire_unread_files_are_visible(self):
        records = self.repo / 'articles/records.json'
        atomic_write_json(records, {'observations': ['a', 'b', 'c'], 'notes': 'all'})
        sources = [self.reviewed_source(records, '/observations/0', '/observations/2', kind='learner_record'),
                   self.reviewed_source(self.source_file(), kind='formal_advice')]
        review = SummarySourceReview(self.repo, self.review(sources), self.document)
        self.assertCountEqual(review.report['sources'][0]['unread'], ['/observations/1', '/notes'])
        self.assertEqual(review.report['sources'][1]['unread'], ['lines/1-2'])

    def package(self, name):
        root, receipt = create_conversation_package(self.state, dict(
            segment_key=name, thread_ref=name, idempotency_key=name, occurred_at='2026-09-01T08:00:00+08:00',
            source=dict(source_id='fixture', source_hash='a' * 64, sentence_id='S01',
                        source_kind='article', answer_exposure='answer_free', source_sentence='Yields may vary.'),
            conversation=[dict(role='user', content=self.ep['first_attempt']),
                          dict(role='assistant', content='Check the original noun.'),
                          dict(role='user', content='The noun is plural.')]))
        return root / 'conversation.json', receipt['package_id']

    def test_full_review_binds_cross_package_history_before_comparison(self):
        self.publish()
        idx = self.state / 'personal-summary/current.json'
        digest = load_json(idx)['routes'][key_hash(self.record['key'])]['sha256']
        prior = idx.parent / 'objects' / (digest + '.json')
        a, p = self.package('a')
        b, q = self.package('b')
        self.ep.update(episode_id='from-package', evidence=[self.ref(a, '/messages/0')])
        originals = [self.reviewed_source(path, '/messages/0', '/messages/1', '/messages/2') for path in (a, b)]
        comparisons = [self.reviewed_source(self.source_file(), 'lines/1-2', kind='formal_advice'),
                       self.reviewed_source(prior, 'lines/1-1', kind='previous_summary')]
        before = idx.read_bytes()
        for sources in ([originals[0], *comparisons], [*comparisons, *originals],
                        [*originals, comparisons[0]], [*originals, comparisons[1]],
                        [{**originals[0], 'locators': ['/messages/0', '/messages/2']}, originals[1], *comparisons]):
            with self.subTest(sources=[s['path'] for s in sources]), self.assertRaises(ValidationError):
                publish_personal_summaries(self.repo, self.state, self.document,
                    source_review=self.review(sources, scope='full', package_ids=[p, q]))
            self.assertEqual(idx.read_bytes(), before)
        receipt = publish_personal_summaries(self.repo, self.state, self.document,
            source_review=self.review(originals + comparisons, scope='full', package_ids=[p, q]))
        report = load_json(Path(receipt['source_review_path']))
        self.assertEqual(report['scope'], 'full')
        self.assertCountEqual(report['package_ids'], [p, q])
        self.assertTrue(all(not item['unread'] for item in report['sources']))

    def source_file(self):
        return self.repo / 'articles/record.md'

    def test_message_range_cannot_be_reissued_with_fresh_id(self):
        path, _ = self.package('same-range')
        self.ep['evidence'] = [self.ref(path, '/messages/0'), self.ref(path, '/messages/1')]
        sources = [self.reviewed_source(path, '/messages/0', '/messages/1', '/messages/0/content', '/messages/2')]
        def publish():
            return publish_personal_summaries(self.repo, self.state, self.document, source_review=self.review(sources))
        publish()
        publish()
        idx = self.state / 'personal-summary/current.json'
        before = idx.read_bytes()
        self.ep['episode_id'] = 'run-date-2030'
        self.ep['evidence'] = [self.ref(path, '/messages/1'), self.ref(path, '/messages/0/content')]
        with self.assertRaises(IdempotencyConflict):
            publish()
        self.assertEqual(idx.read_bytes(), before)
        self.ep.update(episode_id='turn-2', evidence=[self.ref(path, '/messages/2')], first_attempt='The noun is plural.')
        publish()
        self.assertEqual(len(query_personal_summary(self.state, keys=['word:yield'])['matched'][0]['episodes']), 2)

    def test_extra_assistant_context_does_not_turn_one_attempt_into_two(self):
        first, _ = self.package('first-turn')
        other, _ = self.package('other-context')
        sources = [self.reviewed_source(path, '/messages/0', '/messages/1', '/messages/2') for path in (first, other)]
        def publish():
            return publish_personal_summaries(self.repo, self.state, self.document, source_review=self.review(sources))
        self.ep['evidence'] = [self.ref(first, '/messages/0')]
        publish()
        current = self.state / 'personal-summary/current.json'
        before = current.read_bytes()
        for extra in (first, other):
            self.ep.update(episode_id='duplicate', evidence=[self.ref(first, '/messages/0'), self.ref(extra, '/messages/1')])
            with self.subTest(extra=extra), self.assertRaises(IdempotencyConflict):
                publish()
            self.assertEqual(current.read_bytes(), before)
        for i, own in enumerate((first, other)):
            self.ep.update(episode_id=f'later-{i}', first_attempt='The noun is plural.',
                           evidence=[self.ref(own, '/messages/2'), self.ref(other, '/messages/1')])
            publish()
        self.assertEqual(len(query_personal_summary(self.state, keys=['word:yield'])['matched'][0]['episodes']), 3)

    def test_omitting_followup_status_cannot_author_an_unverified_success(self):
        path, _ = self.package('no-followup')
        self.ep.pop('followup_status')
        self.ep.update(evidence=[self.ref(path, '/messages/0')], later_observation='The learner passed independently.')
        sources = [self.reviewed_source(path, '/messages/0')]
        with self.assertRaises(ValidationError):
            publish_personal_summaries(self.repo, self.state, self.document, source_review=self.review(sources))
        self.ep['later_observation'] = 'No follow-up response was observed.'
        publish_personal_summaries(self.repo, self.state, self.document, source_review=self.review(sources))

    def test_prior_partial_publication_does_not_certify_a_later_full_review(self):
        atomic_write_json(self.state / 'memory/enabled.json', {'enabled': True})
        path, pid = self.package('original-full')
        self.ep['evidence'] = [self.ref(path, '/messages/0')]
        original = self.reviewed_source(path, '/messages/0')
        def publish(manifest):
            return publish_personal_summaries(self.repo, self.state, self.document, source_review=manifest)
        partial = publish(self.review([original]))
        self.assertEqual(partial['status'], 'published')
        current = self.state / 'personal-summary/current.json'
        before = current.read_bytes()
        prior = current.parent / 'objects' / (load_json(current)['routes'][key_hash(self.record['key'])]['sha256'] + '.json')
        sources = [original, self.reviewed_source(self.source_file(), 'lines/1-2', kind='formal_advice'),
                   self.reviewed_source(prior, 'lines/1-1', kind='previous_summary')]
        with self.assertRaises(ValidationError):
            publish(self.review(sources, scope='full', package_ids=[pid]))
        original['locators'].extend(['/messages/1', '/messages/2'])
        manifest = self.review(sources, scope='full', package_ids=[pid])
        checked = publish(manifest)
        self.assertTrue(checked['idempotent_replay'])
        self.assertEqual(load_json(Path(checked['source_review_path']))['scope'], 'full')
        self.assertNotEqual(checked['source_review_path'], partial['source_review_path'])
        self.assertEqual(publish(manifest)['source_review_path'], checked['source_review_path'])
        self.assertEqual(current.read_bytes(), before)

    def test_new_package_without_followup_still_needs_first_attempt_exposure(self):
        path, _ = self.package('no-hint')
        self.ep['evidence'] = [self.ref(path, '/messages/0')]
        self.ep.pop('followup_status')
        self.ep.pop('first_attempt_hint_dependence')
        sources = [self.reviewed_source(path, '/messages/0')]
        with self.assertRaises(ValidationError):
            publish_personal_summaries(self.repo, self.state, self.document, source_review=self.review(sources))
        self.ep['first_attempt_hint_dependence'] = 'not_observed'
        self.ep['study_date'] = '2026-09-05'
        with self.assertRaises(ValidationError):
            publish_personal_summaries(self.repo, self.state, self.document, source_review=self.review(sources))
        self.ep['study_date'] = '2026-09-01'
        publish_personal_summaries(self.repo, self.state, self.document, source_review=self.review(sources))

    def test_different_keys_may_share_the_same_conversation_message(self):
        path, _ = self.package('same-turn')
        self.ep['evidence'] = [self.ref(path, '/messages/0')]
        sibling = copy.deepcopy(self.record)
        sibling.update(key='word:gives')
        sibling['episodes'][0]['episode_id'] = 'gives-turn-0'
        self.document['records'].append(sibling)
        sources = [self.reviewed_source(path, '/messages/0')]
        receipt = publish_personal_summaries(self.repo, self.state, self.document, source_review=self.review(sources))
        self.assertCountEqual(receipt['updated_keys'], ['word:yield', 'word:gives'])

    def test_legacy_projection_maintenance_never_relabels_or_redates_history(self):
        for field in ('study_date', 'first_attempt_hint_dependence', 'followup_status'):
            self.ep.pop(field)
        self.ep['evidence'][0].pop('locator')
        digest = self.raw_publish(self.record)
        maintenance = dict(key=self.record['key'], base_summary_sha256=digest, teaching_hint='Read the noun again.')
        self.publish(maintenance)
        current = load_json(self.state / 'personal-summary/current.json')['routes'][key_hash(self.record['key'])]
        updated = load_json(self.state / 'personal-summary/objects' / (current['sha256'] + '.json'))
        self.assertEqual(updated['episodes'], [self.ep])
        self.assertEqual(updated['maintenance_parent_sha256'], digest)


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


class SupportRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = packages.DirectConversationPackageTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)
        self.batch = self.fixture._completed_receipt_fixture(self.fixture.root / 'case', 'support-rebuild')
        self.state = self.batch['state']
        self.index = support.current_index_path(self.state)
        self.original = self.index.read_bytes()
        self.request = dict(source_id='RAW-ARTICLE-20260827-001', sentence_id='S03')
        self.before = support.query_sentence_support(self.state, **self.request)
        self.assertTrue(self.before['records'])

    def replay(self):
        return self.fixture._refresh_support_fixture(self.state, self.batch['repo'],
                    self.batch['manifest_path'], self.batch['writer_receipt_path'])

    def test_replay_repairs_lost_current_and_reopens_the_same_record(self):
        path, receipt = self.replay()
        originals = {p: p.read_bytes() for p in (path, self.batch['writer_receipt_path'], self.batch['manifest_path'])}
        self.index.unlink()
        self.assertFalse(support.query_sentence_support(self.state, **self.request)['records'])
        self.assertEqual(self.replay(), (path, receipt))
        self.assertEqual(self.index.read_bytes(), self.original)
        self.assertEqual(support.query_sentence_support(self.state, **self.request), self.before)
        self.assertEqual(originals, {p: p.read_bytes() for p in originals})

    def test_damaged_snapshot_never_replaces_current(self):
        _, receipt = self.replay()
        self.index.unlink()
        snapshot = self.state / receipt['index_snapshot_path']
        snapshot.write_bytes(b'{}')
        with self.assertRaises(ValidationError):
            self.replay()
        self.assertFalse(self.index.exists())

    def test_capture_markdown_rebuild_preserves_the_only_event_and_protection(self):
        from english_pipeline.events import _build_event, append_event
        from english_pipeline.views import write_quick_capture_view
        day = '2026-08-27'
        source = self.request['source_id']
        request = dict(event_type='sentence_captured', idempotency_key='synthetic-note',
            occurred_at=day + 'T09:00:00+08:00', article=dict(article_id=source, source_id=source,
            source_article='articles/fixture.md', source_hash='a' * 64), candidates=[],
            source=dict(sentence_id='S03', source_kind='explanation', source_sentence='PRIVATE_EXPLANATION'),
            learning=dict(first_translation='PRIVATE_ATTEMPT', user_evidence_verbatim='PRIVATE_ATTEMPT',
                          user_evidence=[], evidence_states=[], evidence_origin='synthetic_fixture',
                          answer_protection='unlocked'))
        # Materialize the event exactly as the old writer did. The current
        # replay-only path must reopen the historical ID without appending it.
        original = _build_event(request)
        event = self.state / 'events' / day / (original['event_id'] + '.json')
        atomic_write_json(event, original)
        before = event.read_bytes()
        receipt = append_event(self.state, request)
        self.assertTrue(receipt['replayed'])
        self.assertEqual(receipt['capture_id'], original['event_id'])
        self.assertEqual(list(event.parent.glob('*.json')), [event])
        view, body = write_quick_capture_view(self.state, article_id=source, study_date=day)
        self.assertIn(receipt['capture_id'], body)
        self.assertNotIn('PRIVATE_', body)
        view.unlink()
        self.assertEqual(write_quick_capture_view(self.state, article_id=source, study_date=day), (view, body))
        self.assertEqual(view.read_text(), body)
        self.assertEqual(event.read_bytes(), before)

    def test_lost_head_is_not_an_empty_baseline_for_a_new_publication(self):
        self.index.unlink()
        with self.assertRaises(IdempotencyConflict):
            support._validate_closed_current_generation(self.state, support._empty_index(), None)
        self.assertFalse(self.index.exists())

    def test_old_replay_never_rolls_back_a_later_generation(self):
        state, repo = self.state, self.batch['repo']
        request = self.fixture._request('second', resolved=True)
        request['occurred_at'] = '2026-08-28T09:00:00+08:00'
        _, second = create_conversation_package(state, request)
        frozen, manifest = freeze_nightly(state, repo, study_date=second['study_date'])
        actions = load_json(repo.parent / 'actions.json')
        actions.update(batch_id=manifest['batch_id'], batch_manifest_sha256=file_sha256(frozen), action_set_id='EN-ACTIONS-second')
        ref = actions['actions'][0]['evidence_refs'][0]
        ref.update(package_id=second['package_id'], package_sha256=second['package_sha256'])
        actions_path = repo.parent / 'second.json'
        atomic_write_json(actions_path, actions)
        writer, _ = self.fixture._apply_with_support_fixture(state, repo, manifest_path=frozen, actions_path=actions_path,
                                                            authorization=manifest['batch_id'])
        self.fixture._refresh_support_fixture(state, repo, frozen, writer)
        latest = self.index.read_bytes()
        self.assertNotEqual(latest, self.original)
        self.replay()
        self.assertEqual(self.index.read_bytes(), latest)
        self.index.unlink()
        with self.assertRaises(IdempotencyConflict):
            self.replay()
        self.assertFalse(self.index.exists())
        self.fixture._refresh_support_fixture(state, repo, frozen, writer)
        self.assertEqual(self.index.read_bytes(), latest)
