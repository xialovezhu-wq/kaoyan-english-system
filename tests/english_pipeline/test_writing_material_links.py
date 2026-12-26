"""Exercise the daily writing reader with synthetic current and legacy catalogs."""
from datetime import date
import unittest
from unittest.mock import patch

from english_pipeline import writing_forecast as forecast, writing_themes as themes
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json
from tests.english_pipeline import test_writing_forecast as fixtures
from tests.english_pipeline.test_properties_formal_receipts import snapshot


class MaterialLinkTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.ForecastSelectionTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.repo, self.state = fixture.repo, fixture.repo / "intake"
        self.catalog = fixture.catalog
        self.catalog["effective_from"] = "2026-01-03"
        self.angle = self.catalog["directions"]["A"]
        self.angle.update(image_number=1, model_question="Q", case="C")
        self.old_day, self.day = date(2026, 1, 2), date(2026, 1, 3)
        self.plan = {"end":"2026-01-10", "large_essay_themes":{
            "from":"2026-01-02", "first_pass":[{"groups":["G"], "predictions":["OLD"]}]}}
        self.materials = {
            "predictions":[dict(id="OLD", title="Previous", image_number=1, model_question="Q", case="C")],
            "images":[{"number":2, "image":"other.png"}, {"number":1, "image":"assigned.png"}],
            "exam_models":{"Q":{"source_id":"assigned-exam"}, "R":{"source_id":"other-exam"}},
            "cases":{"C":{"url":"assigned-case"}, "D":{"url":"other-case"}}}
        self.book = {"groups":[{"id":"G", "topic":"transport", "items":[
            {"id":"long", "kind":"E", "en":"take a short break", "zh":"休息片刻"}]}], "row_counts":{"E":1}}
        atomic_write_json(self.repo / themes.BOOK, self.book)

    def write_fixture(self, *, legacy=True, plan=True):
        atomic_write_json(self.repo / forecast.CATALOG, self.catalog)
        if plan:
            atomic_write_json(self.repo / themes.COURSE / "考前逐日计划.json", self.plan)
        if legacy:
            atomic_write_json(self.repo / themes.FORECASTS, self.materials)

    def read(self, day=None, **kwargs):
        before = snapshot(self.repo)
        try:
            return themes.coach_day(self.repo, self.state, day or self.day, **kwargs)
        finally:
            self.assertEqual(snapshot(self.repo), before)

    def test_summary_and_group_do_not_expose_materials_or_prepare_private_views(self):
        self.write_fixture()
        with patch("english_pipeline.writing_templates.prepare", side_effect=AssertionError("unexpected preparation")), \
             patch.object(forecast, "selections", side_effect=AssertionError("unexpected detailed projection")):
            for row in (self.read(), self.read(group_id="G", detailed=True), self.read(self.old_day)):
                self.assertNotIn("prediction_materials", row)
                self.assertNotIn("assigned.png", str(row))
                self.assertNotIn("assigned-exam", str(row))
                self.assertNotIn("assigned-case", str(row))

    def test_assigned_current_and_legacy_links_are_independent_of_order(self):
        self.write_fixture()
        for day in (self.old_day, self.day):
            row, = self.read(day, detailed=True)["prediction_materials"]
            self.assertEqual((row["screenshot"], row["recent_exam"], row["real_example"]),
                             ("assigned.png", {"source_id":"assigned-exam"}, {"url":"assigned-case"}))
            self.assertEqual(set(row["material_status"].values()), {"linked"})
            for unrelated in ("other.png", "other-exam", "other-case"):
                self.assertNotIn(unrelated, str(row))

    def test_unavailable_or_ambiguous_images_never_fall_back_to_a_neighbor(self):
        first = {"number":1, "image":"assigned.png"}
        second = {"number":2, "image":"other.png"}
        self.angle.update(screenshot="stale.png")
        for images in ([second], [first, first], [first, second, second], [first, {"image":"mixed.png"}],
                       [{"number":True, "image":"boolean.png"}], [None], [], None):
            self.materials["images"] = images
            self.write_fixture()
            for day in (self.old_day, self.day):
                with self.subTest(images=images, day=day):
                    row, = self.read(day, detailed=True)["prediction_materials"]
                    self.assertEqual((row["screenshot"], row["material_status"]["screenshot"]), (None, "unavailable"))
        self.materials["images"] = [{"image":"legacy.png"}, {"image":"other.png"}]
        self.write_fixture()
        for day in (self.day, self.old_day):
            row, = self.read(day, detailed=True)["prediction_materials"]
            self.assertEqual(row["screenshot"], "legacy.png")

    def test_current_only_installation_without_a_legacy_catalog_or_schedule(self):
        self.write_fixture(legacy=False, plan=False)
        from english_pipeline import writing_templates as templates
        atomic_write_json(self.state / templates.BANK, {"revision":"stale"})
        with patch.object(templates, "prepare", side_effect=AssertionError("missing sources must not rebuild a bank")):
            day = self.read(detailed=True)
        self.assertNotIn("template_bank", day)
        row, = day["prediction_materials"]
        self.assertEqual(row["id"], "A")
        self.assertEqual(set(row["material_status"].values()), {"unavailable"})
        self.assertEqual(row["theme_words"][0]["reading_exact"]["go home"]["hits"], 68)

    def test_links_never_convey_answers_ungranted_content_or_stale_inline_fallbacks(self):
        self.materials["exam_models"]["Q"].update(model_answer="private model", grant={"permission":"review"})
        self.materials["cases"]["C"].update(notes="private notes", title="The correct answer is A.")
        self.write_fixture()
        for day in (self.old_day, self.day):
            row, = self.read(day, detailed=True)["prediction_materials"]
            self.assertEqual(row["recent_exam"], {"source_id":"assigned-exam"})
            self.assertEqual(row["real_example"], {"url":"assigned-case"})
            self.assertNotIn("private", str(row))
            self.assertNotIn("grant", str(row))
            self.assertNotIn("correct answer", str(row))
        self.materials["exam_models"]["Q"]["visibility"] = "hidden_until_review"
        self.materials["cases"]["C"]["answer_exposure"] = "protected"
        self.materials["images"][1]["visibility"] = "protected"
        self.angle.update(screenshot="stale.png", recent_exam="stale-exam", real_example="stale-case")
        self.write_fixture()
        row, = self.read(detailed=True)["prediction_materials"]
        self.assertEqual(set(row["material_status"].values()), {"unavailable"})
        self.assertNotIn("stale", str(row))

    def test_no_possible_phrase_window_rejects_without_opening_a_form_table(self):
        self.write_fixture(legacy=False)
        event = dict(hint_dependence="none", writing_memory=dict(stage="first_draft", theme_uses=[
            dict(id="long", result="independent_sentence", quote="We rested.")]))
        use, = event["writing_memory"]["theme_uses"]
        before = snapshot(self.repo)
        with patch("english_pipeline.writing_common.table", side_effect=AssertionError("unnecessary form lookup")):
            with self.assertRaises(ValidationError):
                themes.validate_uses(self.repo, event, ["We rested."])
            use["quote"] = "We take a short break."
            themes.validate_uses(self.repo, event, [use["quote"]])
            use["id"] = "OLD"
            with self.assertRaises(ValidationError):
                themes.validate_uses(self.repo, event, [use["quote"]])
        self.assertEqual(snapshot(self.repo), before)
