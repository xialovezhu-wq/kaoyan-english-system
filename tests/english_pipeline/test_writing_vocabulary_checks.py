"""Read-only writing checks on synthetic, version-bound reference pages and corpus counts."""
from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

from english_pipeline import reading_to_writing as practice, writing_common as common
from english_pipeline import writing_forecast as forecast, writing_materials as materials
from english_pipeline import writing_templates as templates, writing_themes as themes
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, file_sha256, object_sha256
from tests.english_pipeline import test_reading_counts, test_writing_handout_rotation
from tests.english_pipeline.test_properties_formal_receipts import snapshot


def common_table(repo, version):
    with closing(sqlite3.connect(repo / common.TABLE)) as db, db:
        db.executescript("""
            CREATE TABLE meta(name, value);
            CREATE TABLE forms(surface, lemma);
            CREATE TABLE terms(item, mode, hits, papers, years, gloss);
            INSERT INTO forms VALUES ('made', 'make');
        """)
        db.executemany("INSERT INTO meta VALUES (?,?)", [("source_version",version), ("version", common.VERSION)])
        db.executemany("INSERT INTO terms VALUES (?,'lemma',8,3,'{}','[]')",
                       [(w,) for w in "we make progress at work today early go home".split()])


class VocabularyChecks(unittest.TestCase):
    def setUp(self):
        fixture = test_reading_counts.ReadingEvidenceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.repo = fixture.repo
        common_table(self.repo, "fixture")
        self.bundle = self.repo / "course"
        (self.bundle / "indexes").mkdir(parents=True)
        (self.bundle / "quality").mkdir()
        self.pdf = self.bundle / "handout.pdf"
        self.pdf.write_bytes(b"synthetic registered original")
        self.digest = file_sha256(self.pdf)
        self.text = self.bundle / "native.txt"
        self.page = self.bundle / "indexes/pages.jsonl"
        self.edition = materials.edition_path(self.repo, materials.EDITION)
        self.terms = {i:dict(id=i, en=en, zh="释义", page=1, layer=layer)
                      for i,en,layer in (("F27-P","make progress","core"),("F27-W","work","core"),
                          ("F27-E","early","core"), ("F27-T","today","core"), ("F27-S","today","scene"))}
        self.catalog = {"directions":{"A":{"id":"A","term_ids":list(self.terms)},
                                      "B":{"id":"B","term_ids":["F27-W"]}},
                        "terms":self.terms, "source":{"sha256":self.digest}}
        atomic_write_json(self.repo / forecast.CATALOG, self.catalog)
        atomic_write_json(self.repo / themes.FORECASTS, {"predictions":[{"id":"OLD"}]})
        self.book("work")
        self.items = [dict(id="F27-P", span="made progress"), dict(id="F27-W", span="work")]
        self.task = dict(prompt_zh="请描述我们在2025年的工作进展。", reference_en="We made progress at work today early.",
                         targets=[], theme_items=self.items, prediction_id="A")

    def book(self, form):
        atomic_write_json(self.repo / themes.BOOK, {"sha256":self.digest,
            "groups":[{"id":"G", "items":[{"id":"L", "en":form, "zh":"示例", "page":1}]}]})

    def register(self, text="Make progress at work."):
        self.text.write_text(text)
        (self.bundle / "page.md").write_text("Original page.")
        (self.bundle / "quality/known_errata.jsonl").write_text("")
        row = dict(source_id="S", source_sha256=self.digest, pdf_page=1, page_markdown_path="page.md",
                   native_text_path="native.txt", native_text_sha256=file_sha256(self.text))
        self.page.write_text(json.dumps(row))
        source = dict(source_id="S", sha256=self.digest, original_pdf_path="handout.pdf",
                      role="topic_vocabulary_candidates", uploaded_filename="handout.pdf", pages=1)
        manifest = self.bundle / "source_manifest.json"
        atomic_write_json(manifest, dict(bundle_id=materials.EDITION, sources=[source]))
        saved = dict(sha256=self.digest, original="handout.pdf", filename="handout.pdf", role=source["role"],
                     pages=1, issues=[], page_index={"1":"page.md"})
        atomic_write_json(self.edition, dict(schema="english_writing_reference_edition_v1", edition=materials.EDITION,
                          bundle=str(self.bundle), source_manifest_sha256=file_sha256(manifest), sources={"S":saved}))

    def bind(self, **updates):
        proof = []
        state = snapshot(self.repo)
        try:
            prompt, private = practice.bind_variant(self.repo, dict(self.task, **updates), "sentence", checks=proof)
        except Exception:
            self.assertEqual(proof, [])
            raise
        finally:
            self.assertEqual(snapshot(self.repo), state)
        return prompt, private, proof

    def test_only_an_exact_original_page_exempts_a_phrase_without_changing_saved_fields(self):
        for text in (None, "Make, progress at work.", "Progress comes with effort."):
            if text is not None:
                self.register(text)
            with self.subTest(text=text), self.assertRaises(ValidationError):
                self.bind(phrases=["made progress"])
        self.register()
        with patch.object(themes, "verified_page", wraps=materials.verified_page) as verify:
            prompt, private, checks = self.bind(phrases=["made progress"])
        self.assertEqual(verify.call_count, 1)
        self.assertEqual(prompt, self.task["prompt_zh"])
        self.assertEqual([row["source_check"] for row in checks], ["verified_page"] * 2)
        self.assertEqual([row["reading_exact"]["hits"] for row in checks], [68, 68])
        self.assertEqual([row["corpus_version"] for row in checks], ["fixture", "fixture"])
        self.assertEqual(set(private["theme_items"][0]), {"id","span","printed_form","pdf_page","source_sha256"})
        self.assertEqual(private["theme_items"][0]["span"], "made progress")
        self.assertNotIn("source_check", str(private))
        self.assertNotIn("reading_exact", str(private))

    def test_changed_original_native_bytes_and_duplicate_pages_fail_closed(self):
        self.register()
        for path in (self.pdf, self.text, self.page):
            original = path.read_bytes()
            path.write_bytes(original + (b"\n" + original if path == self.page else b"changed"))
            with self.subTest(path=path.name), self.assertRaises(ValidationError):
                self.bind()
            path.write_bytes(original)

    def test_current_direction_and_distinct_core_count_leave_legacy_and_single_target_requests_intact(self):
        third, fourth = dict(id="F27-E", span="early"), dict(id="F27-T", span="today")
        _, _, checks = self.bind(theme_items=[*self.items, third])
        self.assertEqual([r["reading_exact"]["hits"] for r in checks], [68, 68, 0])
        for edit in (dict(theme_items=[]),dict(theme_items=self.items[:1]),dict(theme_items=self.items * 2),
                     dict(theme_items=[*self.items,third,fourth]),dict(prediction_id="B"),
                     dict(theme_items=[self.items[0],dict(id="F27-S",span="today")]),
                     dict(reference_en="We made, progress at work.",theme_items=[dict(self.items[0],span="made, progress"),self.items[1]])):
            with self.subTest(edit=edit), self.assertRaises(ValidationError):
                self.bind(**edit)
        for prediction in ("OLD", None):
            _, private, _ = self.bind(prediction_id=prediction, theme_items=[self.items[1]])
            self.assertEqual(len(private["theme_items"]), 1)

    def test_acronyms_and_sentence_case_use_the_page_and_the_actual_reference(self):
        for word, page, sentence, expected in (
                ("US", "They thanked us.", "The US economy.", []),
                ("us", "The US economy.", "They thanked us.", []),
                ("WHO", "Who can help?", "The WHO responded.", []),
                ("US", "The US economy.", "The US economy.", [(4, 6)]),
                ("work", "Work matters.", "We work.", [(3, 7)])):
            self.book(word)
            self.register(page)
            with self.subTest(word=word), common.table(self.repo) as db:
                _, spans = themes.reference_targets(self.repo, db, sentence, [dict(id="L", span=word)])
                self.assertEqual(spans, expected)
        self.book("US")
        with common.table(self.repo) as db, self.assertRaises(ValidationError):
            themes.reference_targets(self.repo, db, "They thanked us.", [dict(id="L", span="US")])

    def test_chinese_cues_are_checked_before_materials_and_unlisted_words_still_need_the_table(self):
        with patch.object(themes, "reference_targets", side_effect=AssertionError("read before prompt check")):
            for addition in (" work", " ＷＯＲＫ", " We made progress.", " 𝕨𝕠𝕣𝕜", "答案是A"):
                with self.subTest(addition=addition), self.assertRaises(ValidationError):
                    self.bind(prompt_zh=self.task["prompt_zh"] + addition)
        self.register()
        with self.assertRaises(ValidationError):
            self.bind(reference_en="We made progress at work rapidly.")

    def test_only_selected_id_conflicts_block_and_missing_template_schedule_does_not_publish(self):
        atomic_write_json(self.repo / templates.GUIDE, {})
        atomic_write_json(self.repo / templates.FIRST_PASS, {"days":[]})
        self.catalog["terms"]["L"] = dict(self.terms["F27-W"], id="L")
        atomic_write_json(self.repo / forecast.CATALOG, self.catalog)
        with patch.object(templates, "preview", side_effect=AssertionError("missing schedule")):
            _, private, _ = self.bind()
            self.assertNotIn("template_sources", private)
            with self.assertRaisesRegex(ValidationError, "标识冲突"):
                self.bind(theme_items=[dict(id="L", span="work")], prediction_id="OLD")

    def test_handout_span_cannot_bridge_punctuation(self):
        self.book("made progress")
        self.register("We made progress.")
        with self.assertRaises(ValidationError):
            self.bind(theme_items=[dict(id="L", span="made, progress")],
                      prediction_id=None, reference_en="We made, progress.")

    def test_template_reference_lookup_never_publishes_or_exempts_an_unverified_original(self):
        old = test_writing_handout_rotation.HandoutRotationTests()
        self.addCleanup(old.doCleanups)
        old.setUp()
        old.fixture(guide=True)
        common_table(old.repo, "synthetic")
        before = snapshot(old.repo)
        task = dict(prompt_zh="说明我们何时回家。", reference_en="We go home.", targets=[], prediction_id="OLD")
        with patch.object(templates, "prepare", side_effect=AssertionError("unexpected publication")):
            with self.assertRaises(ValidationError):
                practice.bind_variant(old.repo, dict(task, phrases=["go home"]), "sentence")
            _, private = practice.bind_variant(old.repo, task, "sentence")
        self.assertEqual(private["template_sources"][0]["form"], "go home")
        self.assertEqual(snapshot(old.repo), before)

    def test_coach_preview_combines_stars_and_forecast_ids_only_for_the_selected_sense(self):
        fixture = test_writing_handout_rotation.HandoutRotationTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.group["items"][0].update(en="Go home", zh="t", stars=3)
        fixture.group["items"][1].update(en="go home", zh="unrelated", stars=2)
        fixture.fixture()
        brief = fixture.day(detailed=False)
        self.assertNotIn("question_vocabulary", str(brief))
        current = fixture.day()["prediction_materials"][0]["question_vocabulary"]
        fixture.fixture(guide=True)
        projected = fixture.day()["template_bank"]["selections"][0]["question_vocabulary"]
        self.assertEqual(current, projected)
        starred, unstarred = current["items"]
        self.assertEqual((starred["stars"], starred["handout_ids"], starred["forecast_ids"]), (3, ["C"], ["t"]))
        self.assertEqual(starred["label"], "讲义三星 · 预测配词")
        self.assertEqual((starred["exact_hits"], starred["exact_texts"]), (68, 68))
        self.assertEqual(unstarred["label"], "预测配词")
        self.assertNotIn("unrelated", str(current))
        self.assertEqual(current["revision"], object_sha256(current["items"]))
        self.assertNotEqual(current["revision"], object_sha256(current["items"][::-1]))
        fixture.history.append(dict(id="t", result="guided_sentence", attempt="done", day="2026-01-03"))
        filtered = fixture.day()["template_bank"]["selections"][0]["question_vocabulary"]
        self.assertEqual(filtered["items"], [unstarred])
        self.assertNotIn("question_vocabulary", str(templates.preview(fixture.repo, fixture.state)))
