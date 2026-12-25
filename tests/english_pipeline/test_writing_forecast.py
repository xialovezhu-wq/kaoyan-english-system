"""Forecast angles share a corpus read, never mutable evidence across angles."""
from contextlib import closing
from datetime import date
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline import exam_lexicon, writing_forecast as forecast, writing_templates, writing_themes
from english_pipeline.errors import ValidationError


class ForecastSelectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.db = self.repo / exam_lexicon.LEXICON_DB
        self.db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""
                CREATE TABLE meta(name TEXT, value TEXT);
                CREATE TABLE papers(id TEXT, year INTEGER, series TEXT);
                CREATE TABLE units(id TEXT, paper_id TEXT, kind TEXT, scope TEXT, surface_text TEXT, lemma_text TEXT);
            """)
            db.execute("INSERT INTO meta VALUES('schema',?)", (json.dumps(exam_lexicon.SCHEMA),))
            for year in range(2010, 2027):
                paper = f"{year}-I"
                db.execute("INSERT INTO papers VALUES(?,?,'I')", (paper, year))
                for number in range(1, 5):
                    suffix = "1" if (year, number) == (2026, 1) else f"{number}-1"
                    db.execute("INSERT INTO units VALUES(?,?,'passage','main','go home | items us','go home | item us')",
                               (f"{paper}:p-section2-part-a-{suffix}", paper))
        self.catalog = {
            "directions": {
                "A": {"id": "A", "title": "A", "term_ids": ["s", "t", "u", "t"], "argument_items": []},
                "B": {"id": "B", "title": "B", "term_ids": ["t", "s"], "argument_items": []},
            },
            "terms": {
                "t": {"id": "t", "en": "go home", "zh": "t", "layer": "core",
                      "production_forms": ["go home", "Go  Home", "item", "home items", "go home"]},
                "s": {"id": "s", "en": "items", "zh": "s", "layer": "scene"},
                "u": {"id": "u", "en": "us", "zh": "u", "layer": "core", "production_forms": ["US", "us"]},
            },
            "source": {"sha256": "a" * 64}, "prompt": "sample", "formats": ["A", "B"],
            "rotation": ["A", "B"], "effective_from": "2026-01-01", "edition": "test", "counts": {},
        }

    def select(self, ids, observed=None):
        return writing_templates.selected_angles(self.repo, self.repo / "intake", {}, ids,
                                                 forecast=self.catalog, observed=observed)

    def test_one_read_preserves_order_layers_spellings_and_practice(self):
        queries, connections = [], []

        def traced(path):
            db = exam_lexicon.connect(path)
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
            db.set_trace_callback(queries.append)
            connections.append(db)
            return db

        observed = {"t": {"attempts": 2}}
        with patch.object(forecast, "connect", traced):
            results = self.select(["A", "B", "A"], observed)
        self.assertEqual(len(connections), 1)
        self.assertEqual(sum("FROM units" in sql for sql in queries), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            connections[0].execute("SELECT 1")
        self.assertEqual([a["id"] for a in results], ["A", "B", "A"])
        first, other, repeat = results
        self.assertIs(first["themes"], first["theme_words"])
        self.assertEqual([w["id"] for w in first["theme_words"]], ["t", "u", "t"])
        self.assertEqual([w["id"] for w in first["scene_words"]], ["s"])
        self.assertEqual(first["theme_words"][0]["practice"], observed["t"])
        self.assertIsNone(first["scene_words"][0]["practice"])
        exact = first["theme_words"][0]["reading_exact"]
        self.assertEqual(list(exact), ["go home", "Go  Home", "item", "home items"])
        self.assertEqual(exact["item"]["hits"], 0)
        self.assertEqual(exact["home items"]["hits"], 0)
        self.assertEqual([r["hits"] for r in first["theme_words"][1]["reading_exact"].values()], [0, 68])
        evidence = exact["go home"]
        self.assertEqual(evidence, {"hits": 68, "texts": 68, "years": {year: 4 for year in range(2010, 2027)},
                                    "examples": ["2010-I:p-section2-part-a-1-1", "2010-I:p-section2-part-a-2-1"]})
        self.assertIs(evidence, exact["Go  Home"])
        self.assertIs(evidence, first["theme_words"][2]["reading_exact"]["go home"])
        self.assertEqual(forecast.selection(self.repo, self.catalog, "A", observed),
                         {k: v for k, v in first.items() if k not in {"themes", "argument_aspects"}})
        evidence["years"].clear()
        evidence["examples"].clear()
        for angle in (other, repeat):
            peer = angle["theme_words"][0]["reading_exact"]["go home"]
            self.assertEqual(peer["years"][2010], 4)
            self.assertEqual(len(peer["examples"]), 2)

    def test_empty_missing_and_combined_failures_preserve_first_error(self):
        with patch.object(forecast, "connect", side_effect=PermissionError("denied")) as connect:
            self.assertEqual(forecast.selections(self.repo, self.catalog, []), [])
            with self.assertRaisesRegex(KeyError, "unknown"):
                forecast.selection(self.repo, self.catalog, "unknown")
            connect.assert_not_called()
            self.catalog["directions"]["B"]["term_ids"] = []
            with self.assertRaisesRegex(PermissionError, "denied"):
                self.select(["B"])
            with self.assertRaisesRegex(PermissionError, "denied"):
                self.select(["A", "unknown"])
        with self.assertRaisesRegex(KeyError, "unknown"):
            self.select(["A", "unknown"])
        self.catalog["directions"]["B"]["term_ids"] = ["missing"]
        with self.assertRaisesRegex(KeyError, "missing"):
            self.select(["A", "B"])
        del self.catalog["terms"]["u"]["layer"]
        with self.assertRaisesRegex(KeyError, "layer"):
            self.select(["A", "B"])

    def test_next_selection_observes_new_counts_coverage_and_schema(self):
        def hits():
            return [a["theme_words"][0]["reading_exact"]["go home"]["hits"] for a in self.select(["A", "B"])]

        self.assertEqual(hits(), [68, 68])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE units SET surface_text='go away | items us' WHERE paper_id='2010-I'")
        self.assertEqual(hits(), [64, 64])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM units WHERE paper_id='2011-I'")
        with self.assertRaises(ValidationError):
            hits()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE meta SET value='null' WHERE name='schema'")
        with self.assertRaisesRegex(ValueError, "unsupported exam vocabulary index"):
            hits()

    def test_index_replaced_during_selection_rechecks_later_angles(self):
        replacement = self.repo / "new.sqlite3"
        shutil.copyfile(self.db, replacement)
        with closing(sqlite3.connect(replacement)) as db, db:
            db.execute("UPDATE units SET surface_text='go away | items us' WHERE paper_id='2010-I'")
        stamp = self.db.stat()
        os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        count = forecast.reading_counts

        def swap_after_read(*args, **kwargs):
            result = count(*args, **kwargs)
            if replacement.exists():
                replacement.replace(self.db)
            return result

        with patch.object(forecast, "reading_counts", swap_after_read):
            selected = self.select(["A", "B", "A"])
            self.assertEqual([a["theme_words"][0]["reading_exact"]["go home"]["hits"] for a in selected],
                             [68, 64, 64])
            shutil.copyfile(self.db, replacement)
            with closing(sqlite3.connect(replacement)) as db, db:
                db.execute("UPDATE meta SET value='null' WHERE name='schema'")
            with self.assertRaisesRegex(ValueError, "unsupported exam vocabulary index"):
                self.select(["A", "B"])

    def test_day_without_template_bank_keeps_progress_filter_and_review_order(self):
        plan = {"end": "2026-01-06", "large_essay_themes": {
            "from": "2026-01-01", "first_pass": [], "review_after_days": [1, 2]}}
        for rel, data in [(writing_themes.BOOK, {"groups": [], "row_counts": {}}),
                          (writing_themes.FORECASTS, {"predictions": []}),
                          (writing_themes.COURSE / "考前逐日计划.json", plan), (forecast.CATALOG, self.catalog)]:
            path = self.repo / rel
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(json.dumps(data), encoding="utf-8")
        history = [{"id": "u", "result": "guided_sentence", "day": "2026-01-03", "attempt": "a"}]
        with patch.object(writing_themes, "verified_uses", return_value=("ready", history)), \
             patch("english_pipeline.reading_to_writing.reading_targets", return_value={"targets": []}), \
             patch.object(forecast, "reading_counts", wraps=forecast.reading_counts) as counts:
            result = writing_themes.coach_day(self.repo, self.repo / "intake", date(2026, 1, 3), detailed=True)
        self.assertEqual(counts.call_count, 1)
        self.assertEqual(counts.call_args.kwargs, {"exact": True, "by_year": True})
        self.assertNotIn("template_bank", result)
        self.assertEqual([a["id"] for a in result["prediction_materials"]], ["A", "B"])
        self.assertEqual([w["id"] for w in result["prediction_materials"][0]["theme_words"]], ["t", "t"])
