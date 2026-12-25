import tempfile
import unittest
from pathlib import Path

from english_pipeline.article_source import read_article, supplied_material
from english_pipeline.errors import ValidationError
from english_pipeline.exam_sense_examples import matching_sentences
from english_pipeline.reading_preparation import _sentences


class SentenceSegmentationTests(unittest.TestCase):
    def test_initials_use_the_actual_preceding_character(self):
        for text, expected in [
            (". Next.", [".", "Next."]),
            ("A. B. Clark met Dr. Fox. See Fig. 2.", ["A. B. Clark met Dr. Fox.", "See Fig. 2."]),
            ("A.B.C. News arrived. Go.", ["A.B.C. News arrived.", "Go."]),
            ("πA. Next. 7Y. Done.", ["πA.", "Next.", "7Y.", "Done."]),
            ("新X. Test. Then Q. Brown left.", ["新X.", "Test.", "Then Q. Brown left."]),
            ("Wait?! (Go.) 7 tests. lowercase follows.", ["Wait?!", "(Go.)", "7 tests. lowercase follows."]),
        ]:
            with self.subTest(text=text):
                self.assertEqual(_sentences(text), expected)

    def test_quote_state_includes_skipped_candidates_and_unmatched_closers(self):
        for text, expected in [
            ('They said "Start. Go!" Next.', ['They said "Start. Go!"', "Next."]),
            ('An open "quote. Keep going. Still here.', ['An open "quote. Keep going. Still here.']),
            ('He asked “Dr. Fox said "Go. Now." Leave.” Next.', ['He asked “Dr. Fox said "Go. Now." Leave.”', "Next."]),
            ("She said “Hello. “Wait.” Go now.” Next.", ["She said “Hello. “Wait.” Go now.”", "Next."]),
            ("One.” “Two. Three.” Four.", ["One.”", "“Two.", "Three.”", "Four."]),
        ]:
            with self.subTest(text=text):
                self.assertEqual(_sentences(text), expected)

    def test_only_lossless_boundaries_are_accepted(self):
        self.assertEqual(_sentences("Dr.\nFox left. Next."), ["Dr.\nFox left.", "Next."])
        for gap in ("  ", "\n", "\r\n", "\t", "\u00a0", "\u2028"):
            with self.subTest(gap=gap):
                with self.assertRaisesRegex(ValidationError, "^sentence segmentation is not lossless$"):
                    _sentences("Done." + gap + "Next.")

    def test_long_paragraph_preserves_each_ordered_sentence(self):
        expected = [f"Team {i} finished the check." for i in range(200)]
        self.assertEqual(_sentences(" ".join(expected)), expected)

    def test_dictionary_examples_keep_their_original_token_offsets(self):
        row = {"text": "They saw the bird. The saw broke.",
               "surface_text": "they saw the bird | the saw broke",
               "lemma_text": "they see the bird | the saw break"}
        self.assertEqual(list(matching_sentences(row, "see")), [("They saw the bird.", "saw")])
        self.assertEqual(list(matching_sentences(row, "saw")), [("The saw broke.", "saw")])

    def test_temporary_article_preserves_existing_source_and_unit_bindings(self):
        text = "He met Dr. N. Patel. “Stay. Wait.” Next.\n\nπA. Other."
        message = dict(role="user", message_id="m", content=text, metadata={"rollout_line": 1})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = supplied_material(root, [message], "session", {"message_id": "m", "quote": text})
            article = read_article(root, root, key)
        self.assertEqual(key, "TEMP-c584257ad69d523c009d29a3c9c530f0")
        self.assertEqual(article["source_version"], "60034f51d967d42df945b2e5eacd7ad041b0336441d810215600077d12d28c69")
        self.assertEqual([(uid, s["paragraph_id"], s["text"]) for uid, s in article["sections"].items()], [
            ("S01", "P01", "He met Dr. N. Patel."), ("S02", "P01", "“Stay. Wait.”"),
            ("S03", "P01", "Next."), ("S04", "P02", "πA."), ("S05", "P02", "Other."),
        ])

    def test_protected_text_stays_out_of_temporary_articles(self):
        text = "They checked the report. The correct answer is B."
        message = dict(role="user", message_id="m", content=text, metadata={"rollout_line": 1})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(ValidationError, "^article_original_must_be_answer_free$"):
                supplied_material(root, [message], "session", {"message_id": "m", "quote": text})
            self.assertFalse((root / "materials").exists())
