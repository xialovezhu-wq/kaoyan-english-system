import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from english_pipeline import exam_lexicon as lexicon


class LexiconCountTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "synthetic.sqlite3"
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript("""
                CREATE TABLE meta(name, value);
                CREATE TABLE entries(item, data);
                CREATE TABLE ambiguities(candidate, surface, note, n);
                CREATE TABLE occurrences(surface, lemma, scope, lemma_status, unit_id);
                CREATE TABLE counts(item, mode, scope, series, year, n);
                CREATE TABLE papers(id, series, year);
                CREATE TABLE units(id, paper_id, scope, surface_text, lemma_text);
                CREATE VIRTUAL TABLE unit_fts USING fts5(surface_text, lemma_text);
                INSERT INTO papers VALUES (1, 'I', 2018), (2, 'II', 2019), (3, 'I', 2009);
                INSERT INTO units VALUES
                    (1, 1, 'main', 'make progress made progress made progress AI model',
                                   'make progress make progress make progress AI model'),
                    (2, 2, 'main', 'make | progress ai model', 'make | progress ai model'),
                    (3, 3, 'main', 'make progress', 'make progress'),
                    (4, 2, 'directions', 'make progress', 'make progress');
                INSERT INTO unit_fts SELECT surface_text, lemma_text FROM units ORDER BY rowid;
                INSERT INTO occurrences VALUES
                    ('make','make','main','verified',1), ('made','make','main','verified',1),
                    ('made','make','main','verified',1), ('saw','see','main','ambiguous_literal',2);
                INSERT INTO counts VALUES
                    ('make','surface','main','I',2018,1), ('made','surface','main','I',2018,2),
                    ('make','lemma','main','I',2018,3), ('saw','surface','main','II',2019,1);
            """)
            conn.executemany("INSERT INTO meta VALUES (?,?)", [
                ("schema", json.dumps(lexicon.SCHEMA)),
                ("manifest", json.dumps({"coverage": {}, "corpus_version": "fixture"})),
            ])
            conn.commit()

        self.scans = []
        connect = lexicon.connect

        def trace(sql):
            if "FROM unit_fts" in sql or "FROM counts WHERE" in sql:
                self.scans.append(sql)

        def traced_connect(path):
            conn = connect(path)
            conn.set_trace_callback(trace)
            return conn

        self.enterContext(patch.object(lexicon, "connect", traced_connect))

    def reference(self, item, form, mode):
        note = {"item": item, "source_form": form, "frequency_mode": mode}
        refs = lexicon.vocabulary_references([note], db=self.db)
        return refs[lexicon.vocabulary_key(note)]

    def test_identical_surface_phrase_scans_once_and_keeps_independent_counts(self):
        ref = self.reference("Make progress", " make   PROGRESS ", "surface")
        expected = {"I": 1, "II": 0, "I_legacy": 1, "I_modern": 1, "I_with_legacy_reference": 2}
        self.assertEqual(ref["counts"], expected)
        ref["counts"]["I"] = -1
        self.assertEqual(ref["exact_counts"], expected)
        ref["exact_counts"]["I"] = -2
        self.assertEqual(ref["source_form_counts"], expected)
        self.assertEqual(len(self.scans), 1)

    def test_lemma_resolution_keeps_literal_and_changed_source_forms_distinct(self):
        for item, form, resolved, counts, scans in [
            ("make progress", "make progress", "make progress", (3, 1, 1), 2),
            ("make progress", "made progress", "make progress", (3, 1, 2), 3),
            ("made", "made", "make", (3, 2, 2), 2),
            ("make", "made", "make", (3, 1, 2), 3),
        ]:
            with self.subTest(item=item, form=form):
                self.scans.clear()
                ref = self.reference(item, form, "lemma")
                self.assertEqual((ref["item"], ref["count_mode"]), (resolved, "lemma"))
                self.assertEqual(tuple(ref[k]["I"] for k in ("counts", "exact_counts", "source_form_counts")), counts)
                self.assertEqual(len(self.scans), scans)

    def test_ambiguous_word_falls_back_to_a_single_surface_scan(self):
        ref = self.reference("saw", "saw", "lemma")
        self.assertEqual(ref["count_mode"], "surface")
        self.assertEqual(ref["counts"]["II"], 1)
        self.assertEqual(len(self.scans), 1)

    def test_surface_mode_still_counts_a_different_inflection(self):
        ref = self.reference("make progress", "made progress", "surface")
        self.assertEqual(ref["counts"]["I"], 1)
        self.assertEqual(ref["exact_counts"]["I"], 1)
        self.assertEqual(ref["source_form_counts"]["I"], 2)
        self.assertEqual(len(self.scans), 2)

    def test_surface_reuse_is_local_to_the_item_scope_and_case(self):
        upper, lower = lexicon.lookup_many(["AI model", "ai model"], db=self.db, mode="surface")
        self.assertEqual((upper["counts"]["I"], upper["counts"]["II"]), (1, 0))
        self.assertEqual((lower["counts"]["I"], lower["counts"]["II"]), (0, 1))
        directions, = lexicon.lookup_many(["make progress"], db=self.db, mode="surface", scope="directions")
        self.assertEqual((directions["counts"]["I"], directions["counts"]["II"]), (0, 1))
        self.assertNotIn("exam_examples", directions)
        self.assertEqual(len(self.scans), 3)

    def test_source_validation_precedes_count_queries(self):
        with self.assertRaisesRegex(lexicon.VocabularyIdentityError, "does not match"):
            self.reference("plan", "made", "surface")
        self.assertEqual(self.reference("make", "unindexed", "lemma")["reason"], "unverified_inflection")
        self.assertEqual(self.reference("make progress", "make", "surface")["reason"], "unverified_phrase_identity")
        self.assertEqual(self.scans, [])

    def test_missing_index_does_not_mask_an_invalid_target(self):
        missing = self.db.with_name("absent.sqlite3")
        note = {"item": "make", "source_form": "make"}
        with self.assertRaisesRegex(ValueError, "unsupported vocabulary frequency mode"):
            lexicon.vocabulary_references([note, dict(note, frequency_mode="invalid")], db=missing)
        refs = lexicon.vocabulary_references([note], db=missing)
        self.assertEqual(refs[("make", "make", "lemma")]["reason"], "lexicon_unavailable")
        self.assertFalse(missing.exists())
