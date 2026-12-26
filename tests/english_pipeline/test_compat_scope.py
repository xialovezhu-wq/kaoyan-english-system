"""Keep explicit language requests separate from a choice or a different veto."""
from types import SimpleNamespace
import unittest

from english_pipeline.article_sections import new_section, prepare_block, question_language_request
from english_pipeline.errors import ValidationError


def request(text, quote, tab):
    row = dict(role="user", message_id="m1", content=text, metadata={"rollout_line": 1})
    ctx = SimpleNamespace(messages=[row], current_user=lambda: row)
    change = dict(unit="Q21", evidence=dict(message_id="m1", quote=quote))
    return question_language_request(ctx, change, "Synthetic sentence.", 0, tab, "Q21")


class LanguageCompatibility(unittest.TestCase):
    def test_mixed_message_only_adds_a_language_block(self):
        row = dict(role="user", message_id="m1", content="我选 A，翻译 B 项。", metadata={"rollout_line": 1})
        ctx = SimpleNamespace(messages=[row], current_user=lambda: row, turn_id="turn-1")
        state = dict(start_line=0, active_unit_id="Q21", access_epoch="initial")
        article = dict(binding={}, sections={"Q21": {"tabs": {"B": "The sea."}}})
        change = dict(unit="Q21", role="question_language", tab="B", text="Noun phrase.",
                      evidence=dict(message_id="m1", quote="翻译 B 项"))
        section = new_section()
        prepare_block(ctx, state, section, change, article)
        block, = section["blocks"]
        self.assertEqual((block["role"], block["tab"]), ("question_language", "B"))
        self.assertIsNone(section["grant"])
        self.assertEqual(state["access_epoch"], "initial")

    def test_direct_request_after_a_choice_needs_no_politeness_marker(self):
        for quote in ("翻译 B 项", "B 项是什么意思？", "B 项我没读懂", "解释选项Ｂ"):
            text = "我选 A，" + quote
            for evidence in (quote, text):
                with self.subTest(evidence=evidence):
                    self.assertEqual(request(text, evidence, "B")["text"], evidence)
                    with self.assertRaises(ValidationError):
                        request(text, evidence, "A")

    def test_other_target_veto_only_leaves_the_named_request(self):
        for text, quote, tab in (
            ("请翻译题干，别讲选项。", "请翻译题干", "STEM"),
            ("请解释 B 项，不要讲 C 项。", "请解释 B 项", "B"),
            ("不要讲 C 项。请解释 B 项。", "请解释 B 项", "B"),
            ("别翻译题干，翻译 B 项。", "翻译 B 项", "B"),
        ):
            with self.subTest(text=text):
                self.assertEqual(request(text, quote, tab)["text"], quote)
                for other in {"STEM", "A", "B", "C", "D"} - {tab}:
                    with self.assertRaises(ValidationError):
                        request(text, quote, other)

    def test_no_expansion_for_ambiguous_or_withheld_requests(self):
        for text, quote in (
            ("我选 B，翻译 B 项。", "翻译 B 项"),
            ("我选 A，B 项对吗？", "B 项对吗？"),
            ("我选 A，翻译 B 项，选对了吗？", "翻译 B 项"),
            ("我选 A？翻译 B 项。", "翻译 B 项"),
            ("我选 A，只记录我对 B 项的翻译。", "翻译"),
            ("我选 A，不要翻译 B 项。", "翻译 B 项"),
            ("我选 A，翻译 B 项和 C 项。", "翻译 B 项"),
            ("第22题，我选 A，翻译 B 项。", "翻译 B 项"),
            ("请解释 B 项，不要讲 B 项。", "请解释 B 项"),
            ("请解释 B 项，不要讲选项。", "请解释 B 项"),
            ("请解释 B 项，不要讲。", "请解释 B 项"),
            ("请解释 B 项，别翻译 C 项。", "翻译 C 项"),
            ("请解释 B 项，别讲 C 项和 B 项。", "请解释 B 项"),
            ("请解释 B 项，不要讲 C 项。不要解释。", "请解释 B 项"),
        ):
            with self.subTest(text=text), self.assertRaises(ValidationError):
                request(text, quote, "B")
