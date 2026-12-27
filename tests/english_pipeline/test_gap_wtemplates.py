"""Coach projections use synthetic evidence only, with no display or learner writes."""
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline import exam_lexicon, writing_common, writing_templates as templates, writing_theme_vocab as vocab
from english_pipeline.errors import ValidationError
from english_pipeline.util import file_sha256, object_sha256


def uid(year, number):
    return f"{year}-I:p-section2-part-a-{number}-1"


class WritingEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.state = self.repo / "intake"
        db_path = self.repo / exam_lexicon.LEXICON_DB
        db_path.parent.mkdir(parents=True)
        self.db = sqlite3.connect(db_path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE meta(name TEXT, value TEXT);
            CREATE TABLE papers(id TEXT, year INTEGER, series TEXT);
            CREATE TABLE units(id TEXT, paper_id TEXT, kind TEXT, scope TEXT, surface_text TEXT, lemma_text TEXT, text TEXT);
            CREATE TABLE phrase_cache(item TEXT);
            INSERT INTO phrase_cache VALUES ('clean air');
        """)
        self.db.executemany("INSERT INTO meta VALUES (?,?)", [
            ("schema", json.dumps(exam_lexicon.SCHEMA)), ("manifest", json.dumps({"corpus_version": "v1"}))])
        samples = {(2010, 1): "change course | change course | change courses | bank",
                   (2010, 2): "change course | bank | bank", (2010, 3): "bank",
                   (2010, 4): "clean air | air quality | good weather", (2011, 1): "clean air | clean air"}
        for year in range(2010, 2027):
            paper = f"{year}-I"
            self.db.execute("INSERT INTO papers VALUES(?,?,'I')", (paper, year))
            for number in range(1, 5):
                text = samples.get((year, number), "sample")
                self.db.execute("INSERT INTO units VALUES(?,?,'passage','main',?,?,?)",
                                (uid(year, number), paper, text, text.replace("courses", "course"),
                                 text.replace(" | ", ". ").capitalize() + "."))
        self.db.commit()
        self.book = {"groups": [{"id": "nature", "topic": "自然", "items": [
            {"id": "T", "zh": "清新空气", "en": "clean air", "kind": "E", "page": 2}]}]}
        self.guide = {"P01": {"themes": ["T"], "slots": [], "use": "test",
                               "blocks": [["clean air", "清新空气"]], "reading": ["clean air"]}}
        self.image = self.repo / templates.COURSE / "old.png"
        self.image.parent.mkdir(parents=True)
        self.image.write_bytes(b"synthetic image fixture")
        self.materials = {"predictions": [{"id": "P01", "title": "Shared title", "image_number": 1}],
                          "images": [{"number": 1, "image": "old.png", "sha256": file_sha256(self.image)}]}
        self.schedule = [{"predictions": ["P01"], "groups": ["nature"]}]
        self.choice = {"event_id": "h1", "expression": "We need clean air for [people].", "kind": "template",
                       "slot": "health", "usage": "cause", "applies_to": ["T"]}
        self.events = {"h1": {"choice": {"confirmation": {"message_id": "m"},
                                           "study_date": "2026-01-01", "session_id": "s"}}}
        self.bank = templates.compose(self.book, self.materials, self.guide, self.schedule,
                                      [self.choice], self.events, self.db)
        self.catalog = {
            "directions": {"F27-A": {"id": "F27-A", "title": "Shared title",
                                      "term_ids": ["F1", "F2", "S", "N"], "argument_items": ["a:aid"]}},
            "terms": {"F1": {"id": "F1", "en": "Clean air", "zh": "清新空气", "layer": "core"},
                      "F2": {"id": "F2", "en": "good weather", "zh": "好天气", "layer": "core"},
                      "S": {"id": "S", "en": "air quality", "zh": "空气质量", "layer": "scene"},
                      "N": {"id": "N", "en": "new scene", "zh": "新场景", "layer": "scene"}},
            "source": {"sha256": "b" * 64}, "prompt": "sample", "formats": ["A", "B"],
            "rotation": ["F27-A"], "effective_from": "2026-01-01", "edition": "test", "counts": {}}
        self.aspect = {"id": "a", "en": "clean air", "zh": "自然", "items": [
            {"id": "aid", "en": "clean air", "zh": "清新空气", "stars": 3, "page": 1},
            {"id": "bid", "en": "air quality", "zh": "空气质量", "stars": 1, "page": 1}]}
        self.bank["argument"] = {"aspects": [self.aspect], "predictions": {"P01": []}}
        self.write(templates.BOOK, self.book)
        self.write(templates.FORECASTS, self.materials)
        self.write(templates.GUIDE, self.guide)
        self.write(templates.FIRST_PASS, {"large_essay_themes": {"first_pass": self.schedule}})

    def write(self, path, value):
        path = self.repo / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def select(self, *ids, targets=(), observed=None):
        with patch("english_pipeline.reading_to_writing.reading_targets",
                   return_value={"status": "ready", "targets": list(targets)}) as read:
            result = templates.selected_angles(self.repo, self.state, self.bank, list(ids), "2026-01-03",
                                               forecast=self.catalog, observed=observed)
        self.read = read
        return result

    def test_forecast_projects_verified_scene_only(self):
        current, = self.select("F27-A")
        self.assertEqual([s["en"] for s in current["scene_words"]], ["air quality", "new scene"])
        scene, = current["reading_scenes"]
        self.assertEqual((scene["en"], scene["zh"]), ("air quality", "空气质量"))
        source = scene["reading_review"]["source"]
        self.assertEqual((source["year"], source["text"], source["paragraph"]), (2010, 4, 1))
        self.assertEqual((source["exact_hits"], source["exact_texts"]), (1, 1))
        self.assertIn("air quality", source["paragraph_text"])
        span = source["matched_span"]
        self.assertEqual(source["paragraph_text"][span["offset"]:span["offset"] + span["length"]], span["quote"])
        self.assertEqual(span["quote"], "air quality")
        self.assertIsNotNone(scene["reading_review"]["usage"])

    def test_counts_only_index_never_fabricates_or_certifies_reading_examples(self):
        with self.db:
            self.db.execute("ALTER TABLE units RENAME COLUMN text TO missing_original")
        current, = self.select("F27-A")
        self.assertEqual(current["reading_scenes"], [])
        term = current["scene_words"][0]
        self.assertEqual(term["reading_exact"]["air quality"]["hits"], 1)
        self.assertEqual(term["reading_source_status"]["air quality"], "unverified_source")
        ref = {"form":"air quality", "year":2010, "text":4, "paragraph":1}
        with self.assertRaises(ValidationError):
            vocab._verify_sources(self.db, {"entries":{"S":{"en":"air quality","source":ref}},
                                           "frequencies":{"air quality":[1,1,1,1]}})

    def test_review_and_forecast_require_a_literal_span_in_the_cited_paragraph(self):
        ident = uid(2010, 4)
        review = {"form": "air quality", "year": 2010, "text": 4, "paragraph": 1}
        data = {"entries": {"S": {"en": "air quality", "source": review}},
                "frequencies": {"air quality": [1, 1, 1, 1]}}
        with self.db:
            self.db.execute("UPDATE units SET text='🌿 Air  quality matters.' WHERE id=?", (ident,))
        vocab._verify_sources(self.db, data)
        self.assertEqual(review["matched_span"], {"quote": "Air  quality", "offset": 2, "length": 12})
        wrong_scene = {"kind": "scene", "en": "clean air", "source": deepcopy(review)}
        with self.assertRaises(ValidationError):
            vocab._verify_sources(self.db, {"entries": {"S": wrong_scene},
                                             "frequencies": {**data["frequencies"], "clean air": [3, 2, 3, 2]}})
        for text in ("An unrelated paragraph.", "air, quality", "air qualities", "chair quality", "air quality-free"):
            with self.subTest(text=text):
                with self.db:
                    self.db.execute("UPDATE units SET text=? WHERE id=?", (text, ident))
                bare = {k: review[k] for k in ("form", "year", "text", "paragraph")}
                with self.assertRaises(ValidationError):
                    vocab._verify_sources(self.db, {**data, "entries": {"S": {"en": "air quality", "source": bare}}})
                current, = self.select("F27-A")
                self.assertEqual(current["reading_scenes"], [])
                self.assertEqual(current["scene_words"][0]["reading_source_status"]["air quality"], "unverified_source")
        with self.db:
            self.db.execute("UPDATE units SET text='Different air quality context.' WHERE id=?", (ident,))
        with self.assertRaises(ValidationError):
            vocab._verify_sources(self.db, data)

    def test_selection_rejects_a_different_corpus_edition(self):
        self.bank["sources"] = {"corpus": "old"}
        with self.assertRaises(ValidationError):
            self.select("F27-A")
        prior = templates.writing_forecast.selection(self.repo, self.catalog, "F27-A")
        with self.db:
            self.db.execute("UPDATE units SET surface_text='clean air', lemma_text='clean air' WHERE id=?",
                            (uid(2010, 4),))
        with self.assertRaises(ValidationError):
            templates._forecast_scenes(self.repo, [prior], "v1")

    def test_core_only_and_unmatched_scenes_still_require_the_bank_edition(self):
        self.bank["sources"] = {"corpus": "wrong"}
        self.bank["predictions"]["P01"]["reading"] = []
        angle = self.catalog["directions"]["F27-A"]
        for ids in (["F1", "F2"], ["F1", "F2", "N"]):
            angle["term_ids"] = ids
            with self.subTest(ids=ids), self.assertRaises(ValidationError):
                self.select("F27-A")
        with self.assertRaises(ValidationError):
            self.select("P01")
        self.assertEqual(self.select(), [])
        self.bank["sources"]["corpus"] = "v1"
        current, old = self.select("F27-A", "P01")
        self.assertEqual(current["reading_scenes"], [])
        self.assertEqual(old["reading_scenes"], [])
        self.assertEqual(current["theme_words"][0]["reading_exact"]["Clean air"]["hits"], 3)
        # Legacy banks and unversioned indexes have no edition claim to cross-check.
        del self.bank["sources"]
        with self.db:
            self.db.execute("UPDATE meta SET name='old' WHERE name='manifest'")
        self.assertEqual(self.select("F27-A", "P01"), [current, old])

    def test_trial_cannot_mix_a_cached_skeleton_with_another_edition(self):
        self.bank["sources"] = {"corpus": "old"}
        with self.assertRaises(ValidationError):
            templates.template_trial(self.repo, self.bank, "h1", ["children"])

    def test_actual_inflection_rechecks_the_corpus_after_reference_binding(self):
        self.guide["P01"]["blocks"].append(["change course", "改道"])
        self.write(templates.GUIDE, self.guide)
        forms = sqlite3.connect(":memory:")
        self.addCleanup(forms.close)
        forms.executescript("CREATE TABLE forms(surface,lemma); INSERT INTO forms VALUES('courses','course');")
        switched = []
        def replace_between_reads(sql):
            if "FROM forms" in sql and not switched:
                with self.db:
                    self.db.execute("UPDATE meta SET value=? WHERE name='manifest'", (json.dumps({"corpus_version":"v2"}),))
                switched.append(True)
        forms.set_trace_callback(replace_between_reads)
        with self.assertRaises(ValidationError):
            templates.reference_blocks(self.repo, forms, "We change courses.", "P01", [])
        self.assertEqual(switched, [True])

    def test_cached_review_rechecks_the_raw_text_even_when_the_manifest_is_unchanged(self):
        source = {"form": "clean air", "year": 2010, "text": 4, "paragraph": 1}
        entries = {ident: {"id": ident, "kind": kind, "group": group, "order": i, "en": "clean air",
                           "source_en": "clean air", "zh": "清新空气", "status": "attested_original",
                           "usage": "描述空气", "source": source}
                   for i, (ident, kind, group) in enumerate([("T", "theme", "nature"), ("P", "forecast-block", "P01"),
                                                             ("R", "reading-link", "P01"), ("S", "scene", "P01")])}
        self.write(vocab.VOCAB, {"version": "writing-reading-vocabulary/1", "corpus_version": "v1",
                                 "source_hashes": {templates.BOOK.name: file_sha256(self.repo / templates.BOOK)},
                                 "entries": entries, "frequencies": {"clean air": [3, 2, 3, 2]}})
        self.bank = templates.prepare(self.repo, self.state)
        old, = self.select("P01")
        ref = old["reading_scenes"][0]["reading_review"]["source"]
        self.assertEqual(ref["matched_span"]["offset"], 0)
        with self.db:
            self.db.execute("UPDATE units SET text='We need clean air.' WHERE id=?", (uid(2010, 4),))
        with self.assertRaises(ValidationError):
            self.select("P01")
        before = self.bank["revision"]
        self.bank = templates.prepare(self.repo, self.state)
        self.assertNotEqual(self.bank["revision"], before)
        new, = self.select("P01")
        fresh = new["reading_scenes"][0]["reading_review"]["source"]
        self.assertEqual((fresh["paragraph_text"], fresh["matched_span"]["offset"]), ("We need clean air.", 8))
        self.assertEqual(ref["matched_span"]["offset"], 0)
        with self.db:
            self.db.execute("UPDATE units SET text='Unrelated sentence.' WHERE id=?", (uid(2010, 4),))
        with self.assertRaises(ValidationError):
            templates.prepare(self.repo, self.state)

    def test_image_lookup_uses_unique_numbers_and_legacy_positions_only(self):
        def compose(images, number=1):
            materials = deepcopy(self.materials)
            materials["images"] = images
            materials["predictions"][0]["image_number"] = number
            return templates.compose(self.book, materials, self.guide, self.schedule, [], {}, self.db)["predictions"]["P01"]
        first = self.materials["images"][0]
        second = {"image": "other.png", "number": 2}
        self.assertEqual(compose([second, first])["image_source"]["image"], "old.png")
        self.assertEqual(compose([second], 2)["image_source"]["image"], "other.png")
        legacy = [{"image": "a.png"}, {"image": "b.png"}]
        self.assertEqual(compose(legacy, 2)["image_source"]["image"], "b.png")
        for records, number in (([second], 1), ([first, {**second, "number": 1}], 1),
                                ([first, second, second], 1), ([first, legacy[0]], 1),
                                ([{"number": True, "image": "bad.png"}], 1), ([None], 1), (legacy, True),
                                (legacy, 3), (legacy, 0), ([], 1), (None, 1)):
            with self.subTest(records=records, number=number), self.assertRaises(ValidationError):
                compose(records, number)

    def test_native_lookup_keeps_old_and_current_material_separate_on_replay(self):
        self.write(templates.writing_forecast.CATALOG, self.catalog)
        original = templates.lookup(self.repo, self.state, prediction="P01")
        old = original["selection"]
        self.assertEqual(old["themes"][0]["id"], "T")
        self.assertEqual(old["reading_scenes"][0]["en"], "clean air")
        replay = templates.lookup(self.repo, self.state, prediction="P01", rewrite=old["rewrite_source"])
        self.assertEqual(replay["revision"], original["revision"])
        self.assertEqual(replay["selection"]["rewrite_source"], old["rewrite_source"])
        current = templates.lookup(self.repo, self.state, prediction="F27-A")["selection"]
        self.assertEqual(current["title"], old["title"])
        self.assertEqual([row["id"] for row in current["theme_words"]], ["F1", "F2"])
        self.assertNotIn("rewrite_source", current)
        with self.assertRaises(ValidationError):
            templates.lookup(self.repo, self.state, prediction="F27-A", rewrite=old["rewrite_source"])
        self.book["groups"][0]["items"][0]["en"] = "other wording"
        self.write(templates.BOOK, self.book)
        with self.assertRaises(ValidationError):
            templates.lookup(self.repo, self.state, prediction="P01", rewrite=old["rewrite_source"])

    def test_reference_blocks_count_actual_inflection_in_context(self):
        self.db.executescript("CREATE TABLE forms(surface,lemma); INSERT INTO forms VALUES('courses','course');")
        self.guide["P01"]["blocks"].append(["change course", "改道"])
        self.write(templates.GUIDE, self.guide)
        spans, bound = templates.reference_blocks(self.repo, self.db, "We change courses.", "P01", [])
        self.assertEqual(spans, [(3, 17)])
        self.assertEqual(bound[0]["form"], "change course")
        self.assertEqual(bound[0]["span"], "change courses")
        self.assertEqual(bound[0]["reading_evidence"]["exact"]["hits"], 1)
        self.assertEqual(bound[0]["source_evidence"]["exact"]["hits"], 3)
        self.assertEqual(templates.reference_blocks(self.repo, self.db, "We change, courses.", "P01", []), ([], []))

    def test_current_and_old_directions_share_habits_schedule_and_reviewed_history(self):
        history = [{"form": form, "sense": "原义", "basis": "omission", "source_id": "src",
                    "unit_id": "u", "study_date": day, "episode_id": day, "private": "not selected"}
                   for form, day in (("clean air", "2026-01-01"), ("Good weather", "2026-01-02"),
                                     ("unrelated", "2026-01-03"))]
        current, old = self.select("F27-A", "P01", targets=history)
        self.assertEqual([h["event_id"] for h in current["habits"]], ["h1"])
        self.assertEqual([t["id"] for t in current["handout_themes"]], ["T"])
        self.assertEqual(current["scheduled_groups"], old["scheduled_groups"])
        self.assertEqual([t["form"] for t in current["studied_reading"]], ["Good weather", "clean air"])
        self.assertEqual([t["form"] for t in old["studied_reading"]], ["clean air"])
        self.assertNotIn("private", current["studied_reading"][0])
        self.assertEqual(current["studied_reading"][0]["source_id"], "src")
        self.assertEqual(self.read.call_args.kwargs["day"], "2026-01-03")
        self.assertIn("clean air", self.read.call_args.kwargs["earlier_forms"])

    def test_question_vocabulary_combines_stars_and_forecast_with_a_single_revision(self):
        current, = self.select("F27-A")
        snapshot = current["question_vocabulary"]
        rows = snapshot["items"]
        self.assertEqual([row["en"].lower() for row in rows], ["clean air", "good weather"])
        self.assertEqual(rows[0]["stars"], 3)
        self.assertIn("三星", rows[0]["label"])
        self.assertIn("预测", rows[0]["label"])
        self.assertEqual(rows[0]["forecast_ids"], ["F1"])
        self.assertIn("aid", rows[0]["handout_ids"])
        self.assertEqual(rows[1]["label"], "预测配词")
        self.assertEqual((rows[0]["exact_hits"], rows[1]["exact_hits"]), (3, 1))
        self.assertEqual(snapshot["revision"], object_sha256(rows))
        self.assertNotEqual(snapshot["revision"], object_sha256(rows[::-1]))
        self.assertEqual(snapshot, templates.question_vocabulary(current))
        filtered, = self.select("F27-A", observed={"F2": {"used_today": True}})
        self.assertEqual([r["id"] for r in filtered["question_vocabulary"]["items"]], [rows[0]["id"]])

    def test_same_title_rewrite_keeps_original_image_and_ordered_terms(self):
        current, old = self.select("F27-A", "P01")
        snap = old["rewrite_source"]
        self.assertEqual(snap["prediction_id"], "P01")
        self.assertEqual(snap["image"]["sha256"], file_sha256(self.image))
        self.assertEqual([(t["id"], t["en"]) for t in snap["terms"]], [("T", "clean air")])
        self.assertNotIn("rewrite_source", current)
        for field in ("prediction_id", "image", "terms"):
            changed = deepcopy(snap)
            changed[field] = current["id"] if field == "prediction_id" else {}
            with self.assertRaises(ValidationError):
                templates.verify_rewrite(self.repo, old, changed)
        self.assertEqual(templates.verify_rewrite(self.repo, old, snap), snap)
        self.image.write_bytes(b"changed image")
        with self.assertRaises(ValidationError):
            templates.verify_rewrite(self.repo, old, snap)

    def test_scheme_six_requires_distinct_bound_terms_before_example(self):
        aspect = self.aspect
        self.assertNotIn("comparison", templates.argument_aspect(self.bank, aspect, []))
        for invalid in (None, {}, {"small": {"item": "aid"}}, {"small": {"item": "aid"}, "large": {"item": "aid"}}):
            aspect["comparison"] = invalid
            with self.assertRaises(ValidationError):
                templates.argument_aspect(self.bank, aspect, [])
        aspect["comparison"] = {k: {"item": r["id"], "en": r["en"], "zh": r["zh"]}
                                for k, r in zip(("large", "small"), aspect["items"])}
        view = templates.argument_aspect(self.bank, aspect, [])
        self.assertEqual([(r["role"], r["item"]) for r in view["comparison_bindings"]],
                         [("small", "bid"), ("large", "aid")])
        self.assertLess(list(view).index("comparison_bindings"), list(view).index("comparison"))
        steps = json.loads(json.dumps(view, sort_keys=True))["comparison_steps"]
        self.assertEqual([row["kind"] for row in steps], ["bindings", "example"])
        self.assertEqual([row["item"] for row in steps[0]["items"]], [row["item"] for row in steps[1]["items"]])
        del aspect["comparison"]
        with patch.object(templates, "prepare", return_value=self.bank), patch.object(templates, "overview", return_value={}):
            self.bank["scope"] = "test"
            with self.assertRaises(ValidationError):
                templates.lookup(self.repo, self.state, query="方案六")

    def test_template_counts_and_incoming_letter_are_bound_to_active_source(self):
        text = "# Reply\n来信出处 2020 英一 A 第 2 段\nWe need clean air for [people].\nclean air（原样 3 次）\n"
        path = self.repo / templates.COURSE / "小作文考试背诵版.md"
        path.write_text(text, encoding="utf-8")
        letter = {"line": 2, "quote": "2020 英一 A 第 2 段"}
        result = templates.template_trial(self.repo, self.bank, "h1", ["our children"], incoming_letter=letter)
        self.assertEqual(result["word_counts"], {"fixed": 5, "filled": 2, "completed": 7})
        self.assertEqual(result["incoming_letter"]["sha256"], file_sha256(path))
        self.assertEqual(result["fixed_evidence"][0]["exact"]["hits"], 0)
        self.assertEqual(result["core_evidence"][0]["exact"]["hits"], 3)
        self.assertEqual(result["recitation"]["counts"]["clean air"], {"line": 4, "exact_hits": 3})
        self.assertEqual(result["completed_evidence"][0]["form"], "we need clean air for our children")
        self.assertEqual(result["completed_evidence"][0]["exact"]["hits"], 0)
        for wrong in ({"line": 1, "quote": letter["quote"]}, {"line": 2, "quote": "2021 英一"}):
            with self.assertRaises(ValidationError):
                templates.template_trial(self.repo, self.bank, "h1", ["our children"], incoming_letter=wrong)
        with self.assertRaises(ValidationError):
            templates.template_trial(self.repo, self.bank, "h1", [], incoming_letter=letter)
        with self.assertRaises(ValidationError):
            templates.template_trial(self.repo, self.bank, "h1", ["[people]"], incoming_letter=letter)
        path.write_text(text.replace("3 次", "4 次"), encoding="utf-8")
        with self.assertRaises(ValidationError):
            templates.template_trial(self.repo, self.bank, "h1", incoming_letter=letter)

    def test_composed_sentence_reports_zero_alongside_separate_core_and_components(self):
        row = templates.projected_item(self.bank, self.bank["habits"]["h1"])
        evidence, = row["reading_evidence"]
        self.assertEqual(evidence["exact"]["hits"], 0)
        core, = evidence["cores"]
        self.assertEqual((core["form"], core["exact"]["hits"], core["exact"]["texts"]), ("clean air", 3, 2))
        text = templates.reading_frequency(evidence)
        self.assertIn("原样 0 次", text)
        self.assertIn("含归并 0 次", text)
        self.assertIn("核心 clean air", text)
        self.assertIn("2010 英一 T4 第 1 段", text)
        self.assertIn("clean 3 次", text)
        self.assertIn("同功能 未核实", text)

    def test_unknown_counts_are_not_zero(self):
        self.assertIn("未核实", templates.reading_frequency(None))
        self.assertNotIn("0 次", templates.reading_frequency(templates.proof({}, "absent")))
        zero = templates.proof(self.bank, "we need clean air for")
        self.assertIn("原样 0 次", templates.reading_frequency(zero))
        self.assertFalse(templates.frequent({"hits": 100, "texts": 20}))
        absent = self.repo / "missing"
        status = templates.lookup(absent, absent / "intake", query="clean air")
        self.assertEqual((status["reading_status"], status["reading_frequency"]), ("unverified", "未核实"))
        self.assertFalse(absent.exists())

    def test_candidate_ties_use_same_function_then_distinct_texts(self):
        yes, no = [True, True], [True, False]
        reviews = [
            {"form": "clean air", "contexts": {uid(2010, 4): [no], uid(2011, 1): [yes, yes]}},
            {"form": "bank", "contexts": {uid(2010, 1): [yes], uid(2010, 2): [yes, no], uid(2010, 3): [no]}},
            {"form": "change course", "contexts": {uid(2010, 1): [yes, yes, yes], uid(2010, 2): [no]}},
        ]
        result = templates.lookup(self.repo, self.state, candidates=[
            {**r, "sense": "test", "position": "test"} for r in reviews])["ranked_candidates"]
        self.assertEqual([r["form"] for r in result], ["change course", "bank", "clean air"])
        self.assertEqual([r["same_use"]["exact_hits"] for r in result], [2, 2, 2])
        self.assertEqual([r["same_use"]["hits"] for r in result], [3, 2, 2])
        self.assertEqual([r["same_use"]["texts"] for r in result], [1, 2, 1])
        self.assertFalse(templates.frequent(result[0]))

    def test_only_reviewed_sense_and_position_support_counts_and_ranking(self):
        yes, no_sense, no_position = [True, True], [False, True], [True, False]
        def candidate(form, contexts):
            return {"form": form, "sense": "change", "position": "verb", "contexts": contexts}
        rows = [candidate("bank", {uid(2010, 1): [no_sense], uid(2010, 2): [no_sense, no_position],
                                    uid(2010, 3): [no_position]}),
                candidate("change courses", {uid(2010, 1): [yes, yes, yes], uid(2010, 2): [yes]}),
                candidate("change course", {uid(2010, 1): [yes, yes, no_sense], uid(2010, 2): [yes]})]
        ranked = templates.compare_candidates(self.repo, rows)
        self.assertEqual([r["form"] for r in ranked], ["change course", "change courses", "bank"])
        self.assertEqual((ranked[0]["hits"], ranked[0]["same_use"]["hits"], ranked[0]["same_use"]["texts"]), (4, 3, 2))
        self.assertTrue(templates.frequent(ranked[0]))
        self.assertEqual(ranked[0]["basis"], "真题常见")
        self.assertFalse(templates.frequent(ranked[2]))
        self.assertNotIn("原例", ranked[2]["basis"])
        self.assertEqual(ranked[2]["same_use"]["hits"], 0)
        self.assertIn("同功能 3 次", templates.reading_frequency(ranked[0]))
        rows[2]["contexts"][uid(2010, 2)] = [no_position]
        low, = templates.compare_candidates(self.repo, rows[2:])
        self.assertEqual(low["basis"], "真题有原例")
        self.assertEqual((low["same_use"]["hits"], low["same_use"]["texts"]), (2, 1))
        for broken in ({"missing": [yes]}, {uid(2010, 1): [yes], uid(2010, 2): [yes]}):
            with self.assertRaises(ValidationError):
                templates.compare_candidates(self.repo, [{**rows[2], "contexts": broken}])
        with self.assertRaises(ValidationError):
            templates.compare_candidates(self.repo, [rows[1], {**rows[2], "position": "noun"}])
        with self.assertRaises(ValidationError):
            templates.compare_candidates(self.repo, [{**rows[1], "corpus_version": "outdated"}])
        with self.assertRaises(ValidationError):
            templates.compare_candidates(self.repo, rows, corpus_version="outdated")

    def test_review_reads_actual_sources_and_reports_unreviewed_active_templates(self):
        row = {"id": "T", "kind": "theme", "group": "nature", "order": 0, "en": "clean air",
               "source_en": "clean air", "zh": "清新空气", "status": "attested_original", "usage": "描述空气",
               "source": {"form": "clean air", "year": 2010, "text": 4, "paragraph": 1}}
        data = {"version": "writing-reading-vocabulary/1", "source_hashes": {
            templates.BOOK.name: file_sha256(self.repo / templates.BOOK)}, "corpus_version": "v1",
            "entries": {"T": row, "P": {**row, "id": "P", "kind": "forecast-block", "group": "P01"},
                        "R": {**row, "id": "R", "kind": "reading-link", "group": "P01"}},
            "frequencies": {"clean air": [3, 2, 3, 2]}}
        self.write(vocab.VOCAB, data)
        self.write(Path("intake/writing-view/current.json"), {"modules": [
            {"event_id": "E", "expression": "active phrase", "asset_id": "A"}]})
        loaded = vocab.load_review(self.repo)
        audit = loaded["review_inventory"]
        self.assertFalse(audit["complete"])
        self.assertEqual(audit["pending"], ["E"])
        self.assertEqual(audit["items"]["T"]["reason"], "描述空气")
        self.assertIn("Clean air", vocab.evidence(loaded, loaded["entries"]["T"])["source"]["paragraph_text"])
        data["template_reviews"] = {"E": {"expression": "active phrase", "decision": "conditional",
                                             "reason": "only for requests"}}
        self.write(vocab.VOCAB, data)
        self.assertTrue(vocab.load_review(self.repo)["review_inventory"]["complete"])
        for mutation in ("missing", "missing_forecast", "usage", "source", "count", "stale"):
            invalid = deepcopy(data)
            if mutation == "missing":
                del invalid["entries"]["T"]
            elif mutation == "missing_forecast":
                del invalid["entries"]["P"]
            elif mutation == "usage":
                invalid["entries"]["T"]["usage"] = " "
            elif mutation == "source":
                invalid["entries"]["T"]["source"]["paragraph"] = 2
            elif mutation == "stale":
                invalid["template_reviews"]["E"]["expression"] = "old"
            else:
                invalid["frequencies"]["clean air"][0] = 2
            self.write(vocab.VOCAB, invalid)
            with self.assertRaises(ValidationError, msg=mutation):
                vocab.load_review(self.repo)

    def test_review_uses_full_literal_contexts_and_the_public_reading_counts(self):
        evidence = writing_common.reading_evidence(self.repo, ["bank"], all_contexts=True)
        raw, = evidence["items"]
        # This is the third distinct passage. The normal two-example preview omits it.
        self.assertEqual(raw["exact"]["examples"][-1], uid(2010, 3))
        current = {"form": "bank", "year": 2010, "text": 3, "paragraph": 1}
        counts = [raw[mode][k] for mode in ("exact", "with_word_forms") for k in ("hits", "texts")]
        reviewed = {"entries": {"T": {"en": "bank", "source": current}}, "frequencies": {"bank": counts}}
        vocab._verify_sources(self.db, reviewed)
        self.assertEqual(current["unit_id"], uid(2010, 3))
        self.assertEqual(current["paragraph_text"], evidence["source_paragraphs"][current["unit_id"]]["text"])
        current["text"] = 4
        with self.assertRaises(ValidationError):
            vocab._verify_sources(self.db, reviewed)
