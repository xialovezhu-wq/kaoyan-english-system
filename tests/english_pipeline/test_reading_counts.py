"""Exercise exact and inflection-aware writing evidence on synthetic reading texts."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline import exam_lexicon, writing_common as common
from english_pipeline.errors import ValidationError


class ReadingEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.path = self.repo / exam_lexicon.LEXICON_DB
        self.path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE meta(name TEXT, value TEXT);
                CREATE TABLE papers(id INTEGER, year INTEGER, series TEXT);
                CREATE TABLE units(id TEXT, paper_id INTEGER, kind TEXT, scope TEXT,
                                   surface_text TEXT, lemma_text TEXT, text TEXT);
            """)
            db.executemany("INSERT INTO meta VALUES(?,?)", [
                ("schema", json.dumps(exam_lexicon.SCHEMA)),
                ("manifest", json.dumps({"corpus_version": "fixture"})),
            ])
            for year in range(2010, 2027):
                db.execute("INSERT INTO papers VALUES(?,?,'I')", (year, year))
                for text in range(1, 5):
                    suffix = "1" if (year, text) == (2026, 1) else f"{text}-1"
                    uid = f"{year}-I:p-section2-part-a-{suffix}"
                    db.execute("INSERT INTO units VALUES(?,?,'passage','main',"
                               "'made progress | work | today','make progress | work | today','Original')",
                               (uid, year))
            db.execute("INSERT INTO units VALUES('2010-I:p-section2-part-a-1-2',2010,'passage','main',"
                       "'make progress make progress','make progress make progress','Extra paragraph')")

    def test_one_scan_preserves_both_counts_and_ordered_contexts(self):
        sql = []

        def traced(path):
            db = exam_lexicon.connect(path)
            db.set_trace_callback(sql.append)
            return db

        with patch.object(common, "connect", traced):
            result = common.reading_evidence(
                self.repo, ["made progress", "make progress", "work today", "Made progress"], all_contexts=True
            )
        made, make, split = result["items"]
        self.assertEqual([r["form"] for r in result["items"]], ["made progress", "make progress", "work today"])
        self.assertEqual((made["exact"]["hits"], made["with_word_forms"]["hits"]), (68, 70))
        uid = "2010-I:p-section2-part-a-1-2"
        self.assertEqual(make["exact"], {"hits": 2, "texts": 1, "examples": [uid]})
        self.assertEqual(make["with_word_forms"]["texts"], 68)
        self.assertEqual(len(make["with_word_forms"]["examples"]), 69)
        self.assertEqual(make["with_word_forms"]["examples"][1], uid)
        self.assertEqual([split[k]["hits"] for k in ("exact", "with_word_forms")], [0, 0])
        self.assertEqual(result["source_paragraphs"][uid]["text"], "Extra paragraph")
        self.assertEqual(result["source_paragraphs"]["2026-I:p-section2-part-a-1"]["text_number"], 1)
        self.assertEqual(result["corpus_version"], "fixture")
        self.assertEqual(sum("FROM units u JOIN papers" in query for query in sql), 1)

    def test_ambiguous_lemma_and_default_example_limit(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE units SET surface_text='saw wood | see', lemma_text='saw wood | see' "
                       "WHERE id='2010-I:p-section2-part-a-1-2'")
            db.execute("UPDATE units SET surface_text='saw it', lemma_text='see it' "
                       "WHERE id='2010-I:p-section2-part-a-2-1'")
        saw, see, made = common.reading_evidence(self.repo, ["saw", "see", "made"])["items"]
        self.assertEqual((saw["with_word_forms"]["hits"], see["with_word_forms"]["hits"]), (2, 2))
        self.assertEqual(see["exact"]["hits"], 1)
        self.assertEqual(len(made["exact"]["examples"]), 2)
        self.assertIsNot(made["exact"]["examples"], made["with_word_forms"]["examples"])

    def test_initial_structure_errors_precede_earlier_lemma_token_mismatch(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE units SET surface_text='| work', lemma_text='extra | work' "
                       "WHERE id='2010-I:p-section2-part-a-1-1'")
            db.execute("UPDATE units SET id='2011-I:p-section2-part-a-1' WHERE id='2011-I:p-section2-part-a-1-1'")
        with self.assertRaisesRegex(ValidationError, "篇号"):
            common.reading_evidence(self.repo, ["work"])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE units SET id='2011-I:p-section2-part-a-1-1', lemma_text='one | two' "
                       "WHERE id='2011-I:p-section2-part-a-1'")
        with self.assertRaisesRegex(ValueError, "shorter"):
            common.reading_evidence(self.repo, ["work"])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE units SET kind='option' WHERE id='2011-I:p-section2-part-a-1-1'")
        with self.assertRaisesRegex(ValidationError, "68 篇"):
            common.reading_evidence(self.repo, ["work"])
        with closing(exam_lexicon.connect(self.path)) as db:
            with self.assertRaisesRegex(ValueError, "longer"):
                common.reading_counts(db, ["work"])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE units SET kind='passage', lemma_text='make progress | work | today' "
                       "WHERE id='2011-I:p-section2-part-a-1-1'")
        with self.assertRaisesRegex(ValueError, "longer"):
            common.reading_evidence(self.repo, ["work"])
        with closing(exam_lexicon.connect(self.path)) as db:
            exact = common.reading_counts(db, ["work"], exact=True, by_year=True)
        self.assertEqual(exact["work"]["years"], {year: 4 for year in range(2010, 2027)})
