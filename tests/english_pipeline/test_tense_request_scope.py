"""Only the current learner's named question item may supply a tense lesson."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import article_demo as demo, article_workspace as workspace, teaching_visuals as timeline
from english_pipeline import article_figures as figures
from english_pipeline.errors import ValidationError
from english_pipeline.util import object_sha256


class TenseScope(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "synthetic"
        self.repo = self.root / "repo"
        (self.repo / timeline.TEMPLATE).parent.mkdir(parents=True)
        (self.repo / timeline.TEMPLATE).write_bytes(
            (Path(timeline.__file__).resolve().parents[1] / timeline.TEMPLATE).read_bytes())
        self.output = self.root / "panel.html"
        self.case = dict(timeline.example_cases()[0], source_kind="option", source_id=demo.KEY,
                         unit_id="Q21-A", question_id="Q21")
        text = self.case["sentence"]
        self.binding = {"source_id": demo.KEY, "source_hash": self.case["source_hash"], "record_sha256": "c" * 64}
        self.article = {"binding": self.binding, "source_version": object_sha256(self.binding),
                        "sections": {"Q21": {"tabs": {"A": text, "B": text, "STEM": text}}}}
        self.enterContext(patch.object(workspace, "read_article", return_value=self.article))
        self.enterContext(patch.object(workspace, "RUNTIME", self.root))
        self.enterContext(patch.object(timeline, "resolve_article_source", return_value=self.binding))
        self.enterContext(patch.object(timeline, "query", side_effect=self.query))
        self.opened = workspace.apply(self.repo, self.root, demo.conversation(self.root, 0),
                                     {"operation": "open", "operation_id": "read", "entity_key": demo.KEY,
                                      "active_unit_id": "Q21"})

    def query(self, *_args, unit_id, **_kwargs):
        kind = "question" if unit_id.endswith("-STEM") else "option"
        unit = {"text": self.case["sentence"], "question_id": "Q21", "kind": kind, "answer_exposure": "answer_free"}
        return dict(self.binding, source_article="SYNTHETIC", unit=unit)

    def issue(self, message, *, case=None, previous=()):
        ctx = demo.conversation(self.root, 0, [*previous, ("user", "current", message)])
        with patch("english_pipeline.expression_receipts.live_session", return_value=ctx.session), \
             patch("english_pipeline.expression_receipts.Conversation", return_value=ctx):
            return timeline.render(self.repo, [case or self.case], self.output, None)

    def test_standalone_tense_needs_current_named_language_item(self):
        self.output.write_text("prior")
        for message in ("只记录", "我选 A", "只讲时态", "请解释 Q22 的 A 项", "请解释 Q21 的 B 项",
                        "请解释 Q21 的题干", "先不要解释 Q21 的 A 项", "请解释 Q21 的 A 项和 B 项"):
            with self.subTest(message=message):
                self.assertEqual(self.issue(message)["status"], "text_fallback")
                self.assertEqual(self.output.read_text(), "prior")
        self.assertEqual(self.issue("请解释 Q21 的 A 项时态")["status"], "rendered")
        stem = dict(self.case, source_kind="question", unit_id="Q21-STEM")
        self.assertEqual(self.issue("请解释 Q21 的题干时态", case=stem)["status"], "rendered")

    def test_withdrawal_invalidates_earlier_item_but_fresh_request_works(self):
        first = ("user", "earlier", "请解释 Q21 的 A 项时态")
        stop = ("user", "stop", "先不要讲这道题")
        ctx = demo.conversation(self.root, 0, [first, stop])
        workspace.apply(self.repo, self.root, ctx, dict(
            operation="patch", operation_id="withdraw", entity_key=demo.KEY, **workspace.scope(self.opened),
            expected_revision=self.opened["revision"], changes=[dict(unit="Q21", role="protect")]))
        self.assertEqual(self.issue(first[2])["status"], "text_fallback")
        self.assertEqual(self.issue("保持暂停", previous=[first, stop])["status"], "text_fallback")
        self.assertFalse(self.output.exists())
        self.assertEqual(self.issue("请解释 Q21 的 A 项时态", previous=[first, stop])["status"], "rendered")

    def test_in_context_requests_cannot_reuse_a_sibling_or_an_earlier_turn(self):
        text = "请解释 Q21 的 A 项时态"
        ctx = demo.conversation(self.root, 0, [("user", "prior", text), ("user", "now", text)])
        for mid, expected in (("prior", "text_fallback"), ("now", "rendered")):
            request = dict(message_id=mid, text=text)
            self.assertEqual(timeline.render(self.repo, [self.case], self.output, None,
                                            language_context=ctx, language_request=request)["status"], expected)
        bad = dict(self.case, unit_id="Q21-B")
        self.assertEqual(timeline.render(self.repo, [bad], self.output, None,
                                        language_context=ctx, language_request=request)["status"], "text_fallback")
        ctx.session = "OTHER-ROOM"
        self.assertEqual(timeline.render(self.repo, [self.case], self.output, None,
                                        language_context=ctx, language_request=request)["status"], "text_fallback")

    def test_without_an_open_page_only_a_named_source_and_question_can_authorize(self):
        with patch.object(workspace, "RUNTIME", self.root / "new"):
            for source in ("", "SYN-OTHER", demo.KEY + "-OTHER"):
                self.assertEqual(self.issue(source + " 请解释 Q21 的 A 项时态")["status"], "text_fallback")
            self.assertEqual(self.issue(demo.KEY + " 请解释 Q21 的 A 项时态")["status"], "rendered")

    def test_compiler_forwards_the_current_learner_quote_to_the_timeline(self):
        text = "请解释 Q21 的 A 项时态"
        ctx = demo.conversation(self.root, 0, [("user", "prior", text), ("user", "now", text)])

        def compile_for(message):
            return figures.compile_figure(ctx, self.binding, "Q21-A", {"text": self.case["sentence"]},
                                          {"kind": "tense", "data": {"cases": [self.case]}},
                                          reading={"message_id": message, "text": text})
        with patch("english_pipeline.expression_receipts.Conversation",
                   side_effect=AssertionError("should reuse the article's own conversation")):
            with self.assertRaisesRegex(ValidationError, "timeline_unavailable"):
                compile_for("prior")
            self.assertFalse(list((self.root / "figures").glob("*.html")))
            digest, words = compile_for("now")
        self.assertFalse(words)
        self.assertIn(b"<mark>have written</mark>", figures.read_figure(self.root, digest))
