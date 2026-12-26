"""Exercise question-language receipts from a synthetic learner turn to saved HTML."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import article_demo as demo, article_figures as figures, article_workspace as workspace
from english_pipeline.errors import ValidationError
from english_pipeline.lesson_display import REVISION_DIR


class InlineLanguageReceiptTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "synthetic"
        self.repo = self.root / "repo"
        self.chat = self.root / "chat"
        self.enterContext(patch.dict(os.environ, {"STUDY_DISPLAY_HOME": str(self.root / "no-display")}))
        self.enterContext(patch("english_pipeline.article_sections.query_review",
                                side_effect=AssertionError("Language feedback must not open review")))
        demo.build_material(self.repo)
        self.initial = workspace.apply(self.repo, self.root, demo.conversation(self.root, 0), {
            "operation": "open", "operation_id": "open", "entity_key": demo.KEY, "active_unit_id": "Q21",
        })
        self.ctx = demo.conversation(self.root, 0, [("user", "u1", "A. 主席\nB. 大海")])

    def panel(self, tab, attempt=None, block_id="main"):
        noun, meaning, quote = {"A": ("chair", "椅子", "A. 主席"), "B": ("sea", "大海", "B. 大海")}[tab]
        word = dict(item=noun, source_form=noun, context_meaning=meaning, sense_cue="Check the noun.")
        if attempt is None:
            word.update(evidence_kind="language_reference")
        else:
            word.update(user_translation=attempt, issue="sense")
        return dict(unit="Q21", role="question_language", tab=tab, block_id=block_id, text="Noun phrase.",
                    evidence=dict(message_id="u1", quote=quote),
                    diagram=dict(sentence=f"The {noun}.", translation=meaning,
                                 rows=[[["noun", noun, meaning, "noun", {"vocabulary": [word]}]]]))

    def save(self, *changes):
        previous = workspace.project(self.repo, self.root, demo.KEY, meta_only=True)
        return workspace.apply(self.repo, self.root, self.ctx, {
            "operation": "patch", "operation_id": f"teach-{previous['revision']}", "entity_key": demo.KEY,
            **workspace.scope(previous), "expected_revision": previous["revision"],
            "changes": list(changes),
        })

    def inline(self, state, **options):
        result = figures.article_inline(self.repo, self.root, state, self.chat, **options)
        path = self.chat / REVISION_DIR / (result["revision_sha256"] + ".html")
        return result, path.read_text(encoding="utf-8")

    def test_word_quote_must_belong_to_the_selected_excerpt(self):
        # Both excerpts are in the same fixture message, but only B says 大海.
        with self.assertRaisesRegex(ValidationError, "evidence_mismatch"):
            self.save(self.panel("A", "大海"))
        page = workspace.project(self.repo, self.root, demo.KEY)
        self.assertEqual(page["content_hash"], self.initial["content_hash"])
        self.assertFalse(list((self.root / "figures").glob("*.html")))

    def test_authoring_a_different_node_cannot_move_a_word_between_options(self):
        change = self.panel("A", "主席")
        change["diagram"]["rows"] = self.panel("B", "主席")["diagram"]["rows"]
        with self.assertRaisesRegex(ValidationError, "evidence_mismatch"):
            self.save(change)

    def followup(self, attempt, quote):
        self.ctx = demo.conversation(self.root, 0, [
            ("user", "u1", "A. 主席\nB. 大海"), ("user", "u2", "只翻译 A 项"),
        ])
        change = self.panel("A", attempt)
        change["reading_evidence"] = dict(message_id="u1", quote=quote)
        change["evidence"] = dict(message_id="u2", quote="只翻译 A 项")
        return change

    def test_a_followup_can_cite_the_original_reading_separately(self):
        for quote in ("A. 主席", "主席"):
            with self.subTest(quote=quote):
                result, _ = self.inline(self.save(self.followup("主席", quote)))
                self.assertEqual(result["reading_feedback_check"]["status"], "pass")

    def test_separate_reading_evidence_cannot_move_another_options_quote(self):
        for quote in ("B. 大海", "大海"):
            with self.subTest(quote=quote), self.assertRaisesRegex(ValidationError, "reading_evidence_outside_question_tab"):
                self.save(self.followup("大海", quote))
        self.assertEqual(workspace.project(self.repo, self.root, demo.KEY)["content_hash"],
                         self.initial["content_hash"])

    def test_numbered_and_parenthesized_earlier_options_stay_separate(self):
        for text in ("第21题，选项有：\n1. 主席\n2. 大海", "（A）主席\n（B）大海", "A是主席\nB是大海"):
            change = self.followup("大海", "大海")
            self.ctx = demo.conversation(self.root, 0, [("user", "u1", text), ("user", "u2", "只翻译 A 项")])
            with self.subTest(text=text), self.assertRaisesRegex(ValidationError, "reading_evidence_outside_question_tab"):
                self.save(change)
        self.assertEqual(workspace.project(self.repo, self.root, demo.KEY)["content_hash"],
                         self.initial["content_hash"])

    def test_a_missing_attempt_can_support_only_reference_vocabulary(self):
        def compile_without_attempt(attempt):
            return figures.compile_figure(self.ctx, {"source_id": demo.KEY}, "Q21-A", {"text": "The chair."},
                                          {"data": self.panel("A", attempt)["diagram"]})

        with self.assertRaisesRegex(ValidationError, "evidence_mismatch"):
            compile_without_attempt("主席")
        digest, words = compile_without_attempt(None)
        self.assertEqual(words, [])
        payload, = figures.SENTENCE_PAYLOAD.findall(figures.read_figure(self.root, digest).decode())
        self.assertNotIn("reading_feedback", json.loads(payload))
        self.assertNotIn("user_translation", payload)

    def test_a_saved_row_outside_the_original_is_incomplete(self):
        _, html = self.inline(self.save(self.panel("A", "主席")))
        payload, = figures.SENTENCE_PAYLOAD.findall(html)
        old_model = dict(json.loads(payload), sentence="The sea.")
        self.assertEqual(figures.reading_feedback_check(old_model), {
            "status": "incomplete", "expected": 1, "covered": 0,
            "missing": [{"node": "noun", "source_form": "chair"}],
        })

    def test_receipts_use_the_selected_block_and_only_taught_tabs(self):
        saved = self.save(self.panel("A", "主席"), self.panel("B"), self.panel("A", block_id="later"))
        result, html = self.inline(saved, block_id="main")
        checked = dict(status="pass", expected=1, covered=1, missing=[])
        no_attempt = dict(status="not_applicable", expected=0, covered=0, missing=[])
        self.assertEqual(result["reading_feedback_check"], checked)
        self.assertEqual(result["reading_feedback_by_tab"], {"A": checked, "B": no_attempt})
        a, b = [json.loads(raw) for raw in figures.SENTENCE_PAYLOAD.findall(html)]
        row, = a["reading_feedback"]
        self.assertEqual((row["span"], row["quote"], row["correction"]), ("chair", "主席", "椅子"))
        self.assertNotIn("reading_feedback", b)
        self.assertNotIn("SYN-PRIVATE-EXPLANATION", html)
        self.assertNotIn("The train.", html)
        for options in ({"tab": "B"}, {"tab": "A", "block_id": "later"}):
            self.assertEqual(self.inline(saved, **options)[0]["reading_feedback_check"], no_attempt)
        with self.assertRaisesRegex(ValidationError, "inline_language_figure_unavailable"):
            self.inline(saved, tab="C")
        with self.assertRaisesRegex(ValidationError, "inline_revision_changed"):
            self.inline(self.initial)

    def test_article_link_survives_unavailable_node_links(self):
        saved = self.save(self.panel("A", "主席"))
        url = "http://127.0.0.1:54321/article?unit=Q21&tab=A"
        with patch.object(figures.subprocess, "run", side_effect=AssertionError("No display is configured")):
            result, html = self.inline(saved, article_url=url)
        self.assertIn('href="http://127.0.0.1:54321/article?unit=Q21&amp;tab=A"', html)
        self.assertEqual(result["reading_feedback_check"]["covered"], 1)
