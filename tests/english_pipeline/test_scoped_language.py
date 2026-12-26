"""Question-language evidence can narrow a request, never move it to another item."""
from types import SimpleNamespace
import unittest

from english_pipeline.article_sections import question_language_request
from english_pipeline.errors import ValidationError


def request(text, tab, quote=None, *, unit="Q21", wrapper=""):
    row = dict(role="user", message_id="m1", content=wrapper + text, metadata={"rollout_line": 1})
    ctx = SimpleNamespace(messages=[row], current_user=lambda: row)
    change = dict(unit=unit, evidence=dict(message_id="m1", quote=text if quote is None else quote))
    return question_language_request(ctx, change, "Unrelated source.", 0, tab, unit)


class ScopedLanguage(unittest.TestCase):
    def test_scoped_translation_and_retained_answer_hold(self):
        wrapper = "# Applications mentioned by the user:\n<appshot>第22题 选项C</appshot>\n## My request:\n"
        for text, tab in (
            ("只翻译 B 项，不要告诉我正确答案", "B"),
            ("Ｑ２１，翻译Ｂ项", "B"), ("这个词是什么意思？", "C"),
            ("只讲题干，不用解释答案", "STEM"), ("请解释一下选项c里的词义", "C"),
            ("今天 a.m. 在这里是什么意思？", "B"),
        ):
            with self.subTest(text=text):
                self.assertEqual(request(text, tab, wrapper=wrapper)["text"], text)

    def test_positive_request_is_independent_of_choice_and_declined_hints(self):
        full = "我选 A，先别告诉我对错，只翻译 B 项。"
        self.assertEqual(request(full, "B", "只翻译 B 项")["text"], "只翻译 B 项")
        request("请解释 B 项，不要给提示。", "B")
        request("请解释（B）的意思", "B")
        request("Q21 B 是什么意思？", "B")
        request("22题，翻译B项", "B", unit="Q22")

    def test_implicit_labels_cannot_leak_to_another_tab(self):
        for text, tab in (
            ("请解释（B）的意思", "C"), ("Q21 B 是什么意思？", "STEM"),
            ("B是什么意思？", "A"), ("22题，翻译B项", "B"), ("第22小题，翻译B项", "B"),
            ("翻译 B 和 C", "B"), ("只翻译[E]", "A"), ("A. 对吗？", "A"),
            ("不要讲 B 项的意思", "B"), ("我不想让你翻译 B 项", "B"),
        ):
            with self.subTest(text=text), self.assertRaises(ValidationError):
                request(text, tab)

    def test_ordinal_glosses_respect_source_question_and_line(self):
        from english_pipeline.question_scope import language_scope
        for text in ("第21题，选项有：\n1. 主席\n2. 大海", "（A）主席\n（B）大海", "A是主席\nB是大海"):
            with self.subTest(text=text):
                self.assertIs(language_scope(text, "大海", "Q21", "A"), False)
                self.assertIs(language_scope(text, "大海", "Q21", "B"), True)

    def test_hidden_negation_question_or_wrong_tab_outside_the_quote_blocks_feedback(self):
        for text, tab, excerpt in (
            ("第22题，翻译B项", "B", "翻译B项"),
            ("Q210 题干是什么意思", "STEM", "题干是什么意思"),
            ("不需要帮我翻译 D 项", "D", "翻译 D 项"),
            ("别帮我把 B 项翻译了", "B", "B 项翻译"),
            ("只解释 B 项的词义", "C", "词义"),
            ("翻译 C 项和 B 项", "B", "翻译 C 项和 B 项"),
            ("只翻译题干", "A", "只翻译题干"),
            ("只记录我对 C 项的翻译", "C", "翻译"),
            ("翻译[Ａ]", "D", "翻译[Ａ]"),
            ("请解释选项 B2 的意思", "B", "请解释选项 B2 的意思"),
        ):
            with self.subTest(text=text), self.assertRaises(ValidationError):
                request(text, tab, excerpt)

    def test_independent_glosses_are_bound_to_the_evidence_line(self):
        text = "请解释以下选项\nA. 太快\nB. 展开调查"
        for tab, quote in (("A", "A. 太快"), ("B", "B. 展开调查")):
            self.assertEqual(request(text, tab, quote)["text"], quote)
        with self.assertRaises(ValidationError):
            request("A. 没看懂这个词\nB. 没看懂这个词", "B", "没看懂这个词")

    def test_verdict_only_and_record_only_are_not_language_authority(self):
        for text in ("A. 正确", "A. 我选这个", "我的A项选对了吗？", "我选 A，只记录。", "A. 这个是对的吗？"):
            with self.subTest(text=text), self.assertRaises(ValidationError):
                request(text, "A")


class ScopeInputContract(unittest.TestCase):
    def test_tab_identifier_is_canonical_even_if_the_user_types_lowercase(self):
        from english_pipeline.question_scope import language_scope
        for unit, tab in (("Q21", "a"), ("S21", "A"), ("Q21 extra", "A"), (True, "A"),
                          ("Q21", []), ("Q21", "Z")):
            with self.subTest(unit=unit, tab=tab):
                self.assertIs(language_scope("请解释a项", "请解释a项", unit, tab), False)
        self.assertIs(language_scope("请解释a项", "请解释a项", "Q21", "A"), True)

    def test_number_outside_a_long_quote_and_separate_labels(self):
        from english_pipeline.question_scope import language_scope
        suffix = "请翻译B项"
        self.assertIs(language_scope("第32题，" + "背景" * 6400 + suffix, suffix, "Q21", "B"), False)
        self.assertIs(language_scope("A. 正确", "A. 正确", "Q21", "A"), False)
        self.assertIs(language_scope("Ｑ２１，Ｂ． 改变看法", "Ｂ． 改变看法", "Q21", "B"), True)
