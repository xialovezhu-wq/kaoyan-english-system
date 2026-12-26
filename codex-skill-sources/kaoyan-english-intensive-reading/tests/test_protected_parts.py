"""Check the evidence and translation boundaries of serialized sentence diagrams."""
import importlib.util
import unittest
from pathlib import Path

if __package__:
    from .reader_fixture import install_reader_fixture
else:
    from reader_fixture import install_reader_fixture


BASE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("diagram", BASE / "scripts/render_sentence_diagram.py")
diagram = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagram)


class ProtectedPartsTests(unittest.TestCase):
    def setUp(self):
        self.output = install_reader_fixture(self).parent / "question.html"

    def assert_inactive_rejected(self, sentence, message):
        question = {"schema": "english-question-diagram-v1", "active": "stem",
                    "options": [{"label": "A", "diagram": sentence}]}
        with self.assertRaisesRegex(ValueError, message):
            diagram.render(question, self.output)
        self.assertFalse(self.output.exists())

    def test_protected_node_cannot_publish_explicit_part_translations(self):
        for part in (["wait", "等待", "verb"],
                     {"text": "wait", "translation": "等待", "role": "verb", "translation_protected": False}):
            with self.subTest(part=part):
                node = ["v", "wait", None, "verb", {"translation_protected": True, "parts": [part]}]
                for scope in ({"translation_protected": True}, {"translation": "我们……"}):
                    sentence = {"sentence": "We wait.", **scope, "rows": [[["s", "We", "我们", "subject"], node]]}
                    for layout in (sentence, diagram.normalize(sentence)):
                        self.assert_inactive_rejected(layout, "protected.*parts")

    def test_explicit_protected_parts_leave_public_siblings_intact(self):
        protected = {"translation_protected": True}
        sentence = {"sentence": "We wait.", "translation_protected": True, "rows": [[
            ["s", "We", "我们", "subject", {"parts": [["We", "我们", "pronoun"]]}],
            ["v", "wait", None, "verb", {**protected, "parts": [["wait", None, "verb", protected]]}],
        ]]}
        public, private = diagram.prepare_sentence(sentence)["nodes"]
        self.assertEqual(public["parts"][0]["translation"], "我们")
        self.assertEqual(private["parts"], [{"text": "wait", "role": "verb", **protected}])

    def test_only_explicit_confirmation_can_claim_a_misread_word(self):
        comparison = {"label": "你读成的词", "text": "weight", "translation": "重量",
                      "distinction": "The spellings differ."}
        sentence = {"sentence": "Wait.", "translation": "等一下。", "rows": [[
            ["v", "wait", "等待", "verb", {"comparisons": [comparison]}],
        ]]}
        self.assert_inactive_rejected(sentence, "status")
        for status in (None, "unknown", "candidate", "recorded_form_uncertain", "usage", "sense"):
            with self.subTest(status=status):
                comparison["status"] = status
                self.assert_inactive_rejected(sentence, "status")
        comparison["status"] = "confirmed"
        self.assertEqual(diagram.prepare_sentence(sentence)["nodes"][0]["comparisons"], [comparison])

    def test_legacy_comparisons_remain_unconfirmed(self):
        comparisons = [{"label": "补充对照", "text": "weight", "translation": "重量"},
                       {"label": "你的原译", "text": "wait", "translation": "等候"}]
        sentence = {"sentence": "Wait.", "translation": "等一下。", "rows": [[
            {"id": "v", "text": "wait", "translation": "等待", "role": "verb", "comparisons": comparisons},
        ]]}
        prepared = diagram.prepare_sentence(sentence)["nodes"][0]["comparisons"]
        self.assertEqual([c["label"] for c in prepared], ["补充对照", "你的原译"])
        self.assertTrue(all("status" not in c for c in prepared))
