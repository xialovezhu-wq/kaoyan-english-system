"""Synthetic reading reuse, source-bound counts, and safe prompts."""
from contextlib import closing, nullcontext
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline import reading_to_writing as practice, writing_common
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, file_sha256, object_sha256
from tests.english_pipeline import test_reading_counts, test_vocab_handoff as fixtures


class PracticeTargets(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE meta(name, value);
            INSERT INTO meta VALUES ('source_version', 'synthetic');
            CREATE TABLE forms(surface, lemma);
            CREATE TABLE terms(item, mode, hits, papers, years, gloss);
            INSERT INTO terms VALUES ('we','lemma',3,3,'{}','[]'),('read','lemma',8,2,'{}','[]'),
                ('books','lemma',12,1,'{}','[]'),('read books','lemma',14,1,'{}','[]');
        """)
        self.enterContext(patch.object(writing_common, "table", return_value=nullcontext(self.db)))

    def test_hits_across_kinds_precede_coverage_article_hits_and_limit(self):
        def projection(_state):
            db = sqlite3.connect(":memory:")
            db.executescript("""
                CREATE TABLE points(point_key, answer_safe, visibility);
                CREATE TABLE episodes(point_key, episode_id, episode_json, source_ids_json);
            """)
            for term in ("we", "read", "books", "read books"):
                key = ("phrase:" if " " in term else "word:") + term
                data = dict(study_date="2026-01-02", source_id="src", unit_id="S01",
                            evidence=[dict(package_id="p")], writing_reuse=dict(
                                evidence_index=0, form=term, sense="in context", basis="omission"))
                db.execute("INSERT INTO points VALUES(?, 1, 'answer_free')", (key,))
                db.execute("INSERT INTO episodes VALUES(?, ?, ?, '[]')", (key, key, json.dumps(data)))
            return db, dict(generation="g")

        def query(*args, ids, **kwargs):
            return dict(generation="g", matched=[dict(
                key=ids[0], visibility="answer_free", latest_observation=dict(episode_id=ids[0]),
                sources=[dict(status_at_build="verified")])])

        article = dict(units=[dict(kind="article", text="We we we read books.")])
        with patch.object(practice, "open_memory_projection", projection), \
             patch.object(practice, "query_memory_context", query), \
             patch("english_pipeline.reading_preparation.query", return_value=article):
            result = practice.reading_targets(self.repo, self.repo / "intake", day="2026-01-02",
                                              common_only=True, include_article_counts=True, limit=3)
        self.assertEqual(result["available"], 4)
        self.assertEqual([r["form"] for r in result["targets"]], ["read books", "books", "read"])
        self.assertEqual(result["targets"][0]["frequency"], dict(hits=14, papers=1))
        self.assertEqual(result["targets"][0]["article_exact_hits"], 1)

    def test_public_chinese_only_even_for_partial_or_unrelated_english(self):
        task = dict(prompt_zh="请说明我们在2025年做了什么。", reference_en="We read books.", targets=[])
        prompt, private = practice.bind_variant(self.repo, task, "sentence")
        self.assertEqual(prompt, task["prompt_zh"])
        self.assertEqual(private["vocabulary_check"]["words"]["read"]["hits"], 8)
        for leak in ("read books", "只写ｂｏｏｋｓ", "We\nread", "请写 This is a hint", "read"):
            with self.subTest(leak=leak), self.assertRaises(ValidationError):
                practice.bind_variant(self.repo, dict(task, prompt_zh=prompt + leak), "sentence")
        for edit in (dict(phrases=["we read"]), dict(reference_en="We borrow books.")):
            with self.subTest(edit=edit), self.assertRaises(ValidationError):
                practice.bind_variant(self.repo, dict(task, **edit), "sentence")

    def test_published_readback_checks_every_selected_target(self):
        from english_pipeline.personal_summary import SCHEMA

        state = self.repo / "intake"
        pid = "EN-PKG-20260102-" + "A" * 16
        rid = "EN-RECEIPT-" + "B" * 16
        pub = "EN-MEMORY-" + "C" * 24
        receipt = dict(receipt_id=rid, package_dispositions={pid: "completed"})
        row = dict(status="ready", publications=[pub], binding=dict(
            receipt_content_sha256=object_sha256(receipt), writer_receipt_sha256="a" * 64))
        lifecycle = dict(pending_receipts={rid: row}, invalidated_episode_ids=["withdrawn"])
        atomic_write_json(state / "memory/lifecycle.json", lifecycle)
        summaries, expected = {}, []
        for eid in ("first", "second", "protected", "withdrawn", "other-package"):
            key = "word:" + eid
            package = pid if eid != "other-package" else "other"
            target = dict(form="read", sense="learn from a text", basis="mistranslation")
            identity = dict(episode_id=eid, source_id="article", unit_id="S01")
            episode = dict(identity, study_date="2026-01-02", evidence=[dict(package_id="other"), dict(package_id=package)],
                           writing_reuse=dict(target, evidence_index=1))
            record = dict(key=key, schema_version=SCHEMA, episodes=[episode],
                          visibility="protected" if eid == "protected" else "answer_free")
            summaries[key] = object_sha256(record)
            atomic_write_json(state / "personal-summary/objects" / (summaries[key] + ".json"), record)
            if eid in {"first", "second"}:
                expected.append(dict(identity, key=key, package_id=pid, **target))
        atomic_write_json(state / "memory/publications" / (pub + ".json"), dict(
            receipt_id=rid, publication_id=pub, status="ready", writer_receipt_sha256="a" * 64,
            summary_hashes=summaries, ready_at="2026-01-02T12:00:00Z", memory_generation="d" * 64))
        with patch.object(practice, "reading_targets") as reader:
            reader.return_value = dict(status="ready", reviewed=2, targets=expected)
            result = practice.batch_readback(self.repo, state, receipt)
            self.assertEqual(result["targets_sha256"], object_sha256(expected))
            self.assertNotIn("targets", result)
            for bad in ([], expected[:1], [expected[0], dict(expected[1], sense="other")],
                        [expected[0], dict(expected[1], unit_id="S02")]):
                reader.return_value = dict(status="ready", reviewed=len(bad), targets=bad)
                with self.subTest(targets=bad), self.assertRaises(ValidationError):
                    practice.batch_readback(self.repo, state, receipt)
            reader.return_value = dict(status="ready", reviewed=0, targets=[])
            self.assertIsNone(practice.batch_readback(self.repo, state, dict(receipt, receipt_id="legacy")))
            lifecycle["invalidated_episode_ids"].extend(["first", "second"])
            atomic_write_json(state / "memory/lifecycle.json", lifecycle)
            self.assertIsNone(practice.batch_readback(self.repo, state, receipt))


class ClosedSupport(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.VocabHandoffTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.addCleanup(self.f.tearDown)

    def test_native_reader_replays_a_published_observation_from_the_original_package(self):
        from english_pipeline.memory_lifecycle import mark_formal_memory_pending
        from english_pipeline.personal_summary import SCHEMA, publish_personal_summaries

        f = self.f
        repo, state, day = f.repo.resolve(), f.state.resolve(), "2026-09-13"
        package = f._web_package("reading-unit", "local")
        pid = package["package_id"]
        receipt = dict(schema_version="english_apply_receipt_v1", receipt_id="EN-RECEIPT-" + "A" * 16,
                       batch_id="EN-BATCH-20260913-" + "A" * 12, mode="apply", status="APPLIED",
                       completed_at="2026-09-13T12:00:00Z", package_ids=[pid], package_sha256s=[package["package_sha256"]],
                       package_dispositions={pid: "completed"}, formal_posthashes={}, formal_files_changed=False, action_results=[])
        path = state / "receipts/nightly" / day / (receipt["receipt_id"] + ".json")
        atomic_write_json(path, receipt)
        authority = dict(receipt, schema_version="english_formal_receipt_validation_v1", status="PASS", subject="english",
                         writer_receipt_sha256=file_sha256(path), writer_receipt_path=str(path))
        atomic_write_json(state / "memory/enabled.json", dict(enabled=True))
        mark_formal_memory_pending(repo, state, receipt)
        conversation = state / "packages" / day / pid / "conversation.json"
        ref = dict(path=str(conversation.relative_to(repo)), sha256=file_sha256(conversation), locator="/messages/0")
        ep = dict(episode_id="ep1", study_date=day, source_id=f.source_id, unit_id="S01", first_attempt="first translation",
                  first_attempt_hint_dependence="none", followup_status="not_observed",
                  correction="origin", later_observation="Unobserved", hint_dependence="not_observed", evidence=[ref],
                  writing_reuse=dict(basis="mistranslation", form="source", sense="origin", evidence_index=0))
        record = dict(key="word:source", aliases=[], visibility="answer_free", teaching_hint="Check the noun.", episodes=[ep])
        doc = dict(schema_version=SCHEMA, records=[record],
                   coverage=[dict(package_id=pid, disposition="covered", keys=[record["key"]])])
        self.assertEqual(publish_personal_summaries(repo, state, doc, formal_receipt=authority)["memory"]["status"], "ready")
        result = practice.batch_readback(repo, state, receipt)
        self.assertEqual((result["status"], result["available"], result["formal_write_count"]), ("ready", 1, 0))
        self.assertEqual(practice.batch_readback(repo, state, receipt), result)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        example = test_reading_counts.ReadingEvidenceTests()
        self.addCleanup(example.doCleanups)
        example.setUp()
        self.repo, self.path = example.repo, example.path
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE units SET text='We made progress. Work, today.'")
            db.execute("UPDATE units SET text='Teams make progress. They make progress.' "
                       "WHERE id='2010-I:p-section2-part-a-1-2'")

    def test_whole_core_inflections_and_original_quote(self):
        result = writing_common.main(self.repo, ["reading", "--item", "make progress on this",
                                         "--core", "make progress"])
        row, = result["items"]
        self.assertEqual((row["exact"]["hits"], row["source"], row["status"]), (0, None, "not_found"))
        core = row["core"]
        self.assertEqual((core["exact"]["hits"], core["exact"]["texts"], core["with_word_forms"]["hits"]),
                         (2, 1, 70))
        src = core["source"]
        self.assertEqual((src["year"], src["text_number"], src["paragraph_number"]), (2010, 1, 2))
        self.assertIn("make progress", src["quote"])
        self.assertIn(src["quote"], result["source_paragraphs"][src["locator"]]["text"])
        self.assertNotIn("Work, today", src["quote"])
        with self.assertRaises(ValidationError):
            writing_common.main(self.repo, ["reading", "--item", "work today", "--core", "make progress"])

    def test_lemma_only_quotes_the_actual_spelling_and_never_joins_runs(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE units SET surface_text='other', lemma_text='other', text='Other.' "
                       "WHERE id='2010-I:p-section2-part-a-1-2'")
        matched, gap = writing_common.reading_evidence(self.repo, ["make progress", "work today"])["items"]
        self.assertEqual((matched["status"], matched["exact"]["hits"], matched["with_word_forms"]["texts"]),
                         ("word_forms_only", 0, 68))
        self.assertEqual(matched["source"]["matched_form"], "made progress")
        self.assertIn("made progress", matched["source"]["quote"])
        self.assertEqual((gap["status"], gap["source"]), ("not_found", None))
        with self.assertRaises(ValidationError):
            writing_common.correction_evidence(self.repo, [dict(original="a",replacement="b",candidates="a")], turn="3")
        with self.assertRaises(ValidationError):
            writing_common.correction_evidence(self.repo, [dict(original="a",replacement="b")], turn="")

    def test_legacy_count_call_and_missing_source_text_are_safe(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE units SET text=NULL WHERE id='2010-I:p-section2-part-a-1-2'")
        before = self.path.read_bytes()
        with closing(writing_common.connect(self.path)) as source:
            literal, merged = writing_common._evidence_counts(source, ["make progress"], False)
        result, = writing_common.reading_evidence(self.repo, ["make progress"])["items"]
        self.assertEqual(result["exact"], literal["make progress"])
        self.assertEqual(result["with_word_forms"], merged["make progress"])
        self.assertEqual((result["status"], result["source"]), ("unverified_source", None))
        self.assertEqual(self.path.read_bytes(), before)

    def test_per_change_evidence_rechecks_corpus_and_turn(self):
        changes = [{"original": "move ahead", "replacement": "make progress on this",
                    "core": "make progress", "candidates": ["made progress", "move ahead", "made progress"]},
                   {"original": "went", "replacement": "made progress"},
                   {"original": "bad", "replacement": "删除多余的冠词"}]
        result = writing_common.correction_evidence(self.repo, changes, turn="lesson:3")
        self.assertEqual((result["status"], result["corpus_version"]), ("ready", "fixture"))
        first, second, other = result["items"]
        self.assertEqual(first["original"], "move ahead")
        self.assertEqual(first["core"]["exact"]["hits"], 2)
        self.assertEqual([r["form"] for r in first["candidates"]], ["made progress", "move ahead"])
        self.assertEqual((second["exact"]["hits"], second["source"]["basis"]), (68, "exact"))
        self.assertEqual((other["status"], other["exact"]), ("not_applicable", None))
        self.assertEqual(result, writing_common.correction_evidence(self.repo, changes, turn="lesson:3"))
        self.assertNotEqual(result["receipt_sha256"],
                            writing_common.correction_evidence(self.repo, changes, turn="lesson:4")["receipt_sha256"])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE meta SET value=? WHERE name='manifest'", (json.dumps({"corpus_version":"new"}),))
            db.execute("UPDATE units SET text='No passage here.' WHERE paper_id=2010")
        changed = writing_common.correction_evidence(self.repo, changes, turn="lesson:3")
        self.assertEqual(changed["corpus_version"], "new")
        self.assertNotEqual(result["receipt_sha256"], changed["receipt_sha256"])
        self.assertEqual(changed["items"][0]["core"]["status"], "unverified_source")
        self.assertIsNone(changed["items"][0]["core"]["source"])
        self.path.rename(self.repo / "offline.sqlite")
        offline = writing_common.correction_evidence(self.repo, changes, turn="lesson:3")
        self.assertEqual(offline["status"], "unavailable")
        self.assertIsNone(offline["items"][1]["exact"])
        self.assertIsNone(offline["items"][0]["core"]["exact"])
