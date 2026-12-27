"""Offline daily material selection across editions, with no publication or learner writes."""
from contextlib import closing
from datetime import date
import json
import sqlite3
import unittest
from unittest.mock import patch

from english_pipeline import writing_forecast as forecast, writing_templates as templates, writing_themes as themes
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json
from tests.english_pipeline import test_writing_forecast as fixtures
from tests.english_pipeline.test_properties_formal_receipts import snapshot


class HandoutRotationTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.ForecastSelectionTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.repo, self.state = fixture.repo, fixture.repo / "intake"
        self.catalog = fixture.catalog
        self.catalog.update(rotation=["A", "A", "B"], effective_from="2026-01-03")
        self.catalog["directions"]["A"].update(image_number=2, title="Transport")
        self.group = {"id":"G", "topic":"action", "items":[
            {"id":kind, "kind":kind, "en":"try", "zh":"尝试"} for kind in ("C","R","E","S")]}
        self.plan = {"end":"2026-01-10", "large_essay_themes":{
            "from":"2026-01-02", "review_after_days":[1, 2],
            "first_pass":[{"groups":["G"],"predictions":["OLD"]},
                          {"groups":["G"],"predictions":["DISPLACED"]}]}}
        self.materials = {"predictions":[
            {"id":"OLD","title":"Transport","image_number":1,"model_question":"Q","case":"C",
             "answer":"private answer", "grant":{"permission":"review"}},
            {"id":"DISPLACED","title":"Never introduced","image_number":3}],
            "images":[{"number":2,"image":"current.png"}, {"number":1,"image":"original.png"},
                      {"number":3,"image":"never.png"}],
            "exam_models":{"Q":{"source_id":"exam","model_answer":"private text"}},
            "cases":{"C":{"url":"case"}}}
        self.history = []
        self.status = "ready"
        self.enterContext(patch.object(themes, "verified_uses", side_effect=lambda *a:(self.status, self.history)))
        with closing(sqlite3.connect(fixture.db)) as db, db:
            db.execute("INSERT INTO meta VALUES('manifest',?)", (json.dumps({"corpus_version":"synthetic"}),))
            db.execute("CREATE TABLE phrase_cache(item TEXT)")

    def fixture(self, *, legacy=True, current=True, guide=False):
        atomic_write_json(self.repo / themes.BOOK, {"groups":[self.group], "row_counts":{"C":4}})
        atomic_write_json(self.repo / templates.FIRST_PASS, self.plan)
        if current:
            atomic_write_json(self.repo / forecast.CATALOG, self.catalog)
        if legacy:
            atomic_write_json(self.repo / themes.FORECASTS, self.materials)
        if guide:
            atomic_write_json(self.repo / templates.GUIDE, {p["id"]:dict(
                themes=["C"], slots=[], use="action", reading=["go home"], blocks=[["go home", "回家"]])
                for p in self.materials["predictions"]})

    def day(self, number=3, detailed=True):
        before = snapshot(self.repo)
        try:
            return themes.coach_day(self.repo, self.state, date(2026, 1, number), detailed=detailed)
        finally:
            self.assertEqual(before, snapshot(self.repo))

    def test_weighted_rotation_preserves_all_ids_and_legacy_review(self):
        self.fixture()
        self.assertEqual([forecast.assigned(self.catalog, date(2026,1,i)) for i in range(2,7)],
                         [None,"A","A","B","A"])
        self.assertEqual(self.day(2)["prediction_materials"][0]["id"], "OLD")
        current = self.day()
        self.assertEqual(current["schedule"]["primary_prediction"], "A")
        self.assertEqual([r["id"] for r in current["prediction_materials"]], ["A"])
        self.assertEqual(current["prediction_materials"][0]["screenshot"], "current.png")
        self.assertEqual(current["schedule"]["rounds"][1]["legacy_review"], ["OLD"])
        previous, = current["legacy_review_materials"]
        self.assertEqual((previous["id"], previous["screenshot"]), ("OLD", "original.png"))
        self.assertEqual(previous["recent_exam"], {"source_id":"exam"})
        self.assertNotIn("grant", str(previous))
        self.assertNotIn("private", str(previous))
        self.assertNotIn("legacy_review_materials", self.day(detailed=False))
        for invalid in ([], ["A"], ["A","B","X"], "AB", [True,"B"]):
            with self.subTest(rotation=invalid), self.assertRaises(ValidationError):
                forecast.assigned({**self.catalog,"rotation":invalid}, date(2026,1,3))
        self.plan["large_essay_themes"]["first_pass"][0]["groups"] = []
        self.plan["large_essay_themes"]["first_pass"][1]["groups"] = []
        self.fixture()
        with self.assertRaises(ValidationError):
            self.day()

    def test_no_legacy_catalog_keeps_current_materials_and_unresolved_old_ids(self):
        self.fixture(legacy=False)
        atomic_write_json(self.state / templates.BANK, {"revision":"stale"})
        with patch.object(templates, "preview", side_effect=AssertionError("source unavailable")):
            row = self.day()
        self.assertEqual(row["legacy_review_status"], "unavailable")
        self.assertEqual(row["legacy_review_materials"], [])
        self.assertEqual(row["legacy_unavailable_predictions"], ["OLD"])
        self.assertEqual(row["legacy_outstanding_predictions"], ["OLD"])
        self.assertEqual(row["template_bank_status"], "unavailable")
        self.assertEqual(row["prediction_materials"][0]["id"], "A")
        self.assertEqual(row["prediction_materials"][0]["theme_words"][0]["reading_exact"]["go home"]["hits"], 68)
        self.assertNotIn("stale", str(row))

    def test_unfinished_work_survives_the_last_fixed_review_but_displaced_topics_do_not(self):
        self.fixture()
        row = self.day(6)
        self.assertEqual(row["legacy_outstanding_predictions"], ["OLD"])
        self.assertEqual([x["id"] for x in row["legacy_review_materials"]], ["OLD"])
        self.assertNotIn("DISPLACED", str(row))
        self.history.append(dict(id="OLD", result="guided_sentence", attempt="closed", day="2026-01-06"))
        self.assertEqual(self.day(6)["legacy_outstanding_predictions"], [])
        self.assertEqual(self.day(6)["legacy_review_materials"], [])
        self.assertEqual(self.day(7)["legacy_outstanding_predictions"], ["OLD"])
        self.status = "pending"
        row = self.day(6)
        self.assertIsNone(row["legacy_outstanding_predictions"])
        self.assertIsNone(row["outstanding_items"])
        self.assertIsNone(row["deferred_today"])

    def test_switch_after_calendar_end_keeps_the_original_due_date(self):
        self.plan["end"] = "2026-01-02"
        self.fixture()
        row = self.day()
        self.assertEqual(row["schedule"]["rounds"][1]["legacy_review"], ["OLD"])
        self.assertEqual([m["id"] for m in row["legacy_review_materials"]], ["OLD"])

    def test_verified_legacy_attempt_is_not_lost_when_the_calendar_is_missing(self):
        self.plan = {}
        self.fixture()
        self.history.append(dict(id="OLD", result="needs_work", attempt="earlier", day="2026-01-02"))
        row = self.day()
        self.assertEqual(row["legacy_outstanding_predictions"], ["OLD"])
        self.assertEqual(row["legacy_review_materials"][0]["practice"]["last_result"], "needs_work")
        self.assertEqual(row["prediction_materials"][0]["id"], "A")

    def test_future_catalog_never_replaces_the_active_template_or_relabels_its_edition(self):
        direction = self.catalog["directions"].pop("A")
        self.catalog["directions"]["OLD"] = dict(direction, id="OLD", title="Future topic")
        self.catalog["rotation"] = ["OLD", "B"]
        self.fixture(guide=True)
        old = self.day(2)
        self.assertNotIn("forecast_edition", old["template_bank"])
        self.assertEqual(old["template_bank"]["selections"][0]["title"], "Transport")
        self.assertNotIn("Future topic", str(old))
        with self.assertRaisesRegex(ValidationError, "编号重叠"):
            self.day(3)

    def test_same_day_rotation_does_not_erase_duplicate_id_debt(self):
        self.fixture()
        self.assertEqual([x["id"] for x in self.day(2)["groups"][0]["candidates"]], ["E","C","R","S"])
        self.history.append(dict(id="C", result="guided_sentence", attempt="done", day="2026-01-03"))
        row = self.day()
        self.assertNotIn("candidates", row["groups"][0])
        self.assertEqual(row["outstanding_items"]["G"], ["R","E","S"])
        self.assertEqual(row["deferred_today"]["G"], ["R","E","S"])
        tomorrow = self.day(4)
        self.assertEqual(set(tomorrow["outstanding_items"]["G"]), {"C","R","E","S"})
        self.assertEqual({x["id"] for x in tomorrow["groups"][0]["candidates"]}, {"C","R","E","S"})

    def test_missing_guide_falls_back_to_current_and_legacy_materials_without_rebuilding(self):
        self.fixture()
        atomic_write_json(self.state / templates.BANK, {"revision":"unverified", "reading":"private text"})
        with patch.object(templates, "preview", side_effect=AssertionError("missing guide")):
            for number, expected in ((2, "OLD"), (3, "A")):
                row = self.day(number)
                self.assertEqual(row["template_bank_status"], "unavailable")
                self.assertNotIn("template_bank", row)
                self.assertEqual(row["prediction_materials"][0]["id"], expected)
                self.assertNotIn("private text", str(row))

    def test_complete_templates_are_previewed_without_writing_a_bank_or_handbook(self):
        self.fixture(guide=True)
        with patch.object(templates, "atomic_write_json", side_effect=AssertionError("unexpected bank write")), \
             patch.object(templates, "exclusive_lock", side_effect=AssertionError("unexpected lock")), \
             patch("english_pipeline.writing_coach.managed", side_effect=AssertionError("unexpected handbook")):
            for number, expected in ((2, "OLD"), (3, "A")):
                row = self.day(number)
                bank = row["template_bank"]
                self.assertEqual(bank["storage"], "preview")
                self.assertEqual(bank["selections"][0]["id"], expected)
                self.assertNotIn("reader", bank)
                self.assertNotIn("path", bank)
        self.assertFalse((self.repo / templates.READER).exists())
        self.assertFalse((self.state / templates.BANK).exists())

    def test_reading_an_existing_bank_does_not_repair_or_publish_the_handbook(self):
        self.fixture(guide=True)
        bank = templates.preview(self.repo, self.state)
        atomic_write_json(self.state / templates.BANK, bank)
        with patch.object(templates, "compose", side_effect=AssertionError("cached bank should be reused")), \
             patch("english_pipeline.writing_coach.managed", side_effect=AssertionError("unexpected handbook")):
            self.assertEqual(self.day()["template_bank"]["revision"], bank["revision"])
        self.assertFalse((self.repo / templates.READER).exists())
