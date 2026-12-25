"""Check visible tab state and protection boundaries without evaluating answers."""
import copy
import importlib.util
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .reader_fixture import install_reader_fixture
else:
    from reader_fixture import install_reader_fixture


BASE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("diagram", BASE / "scripts/render_sentence_diagram.py")
diagram = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagram)


class Tabs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tabs = []
        self.panels = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("role") == "tab":
            self.tabs.append(attrs)
        if attrs.get("role") == "tabpanel":
            self.panels.append(attrs)


class QuestionDiagramTests(unittest.TestCase):
    def setUp(self):
        self.repo = install_reader_fixture(self)
        self.sentence = {
            "sentence": "kept the room quiet.",
            "translation": "使房间保持安静。",
            "rows": [[
                {"id": "v", "text": "kept", "translation": "使保持", "role": "谓语"},
                {"id": "o", "text": "the room", "translation": "房间", "role": "宾语"},
                {"id": "c", "text": "quiet", "translation": "安静", "role": "宾补"},
            ]],
        }
        self.data = {
            "schema": "english-question-diagram-v1",
            "active": "A",
            "stem": None,
            "options": [{"label": "A", "diagram": self.sentence},
                        {"label": "B", "diagram": None},
                        {"label": "C", "diagram": None},
                        {"label": "D", "diagram": None}],
        }

    def render(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "question.html"
            diagram.render(data, path)
            content = path.read_text()
        parser = Tabs()
        parser.feed(content)
        return content, parser

    def test_only_current_panel_is_visible_with_accessible_targets(self):
        content, parsed = self.render(self.data)
        self.assertEqual(len(parsed.tabs), 5)
        self.assertEqual(len(parsed.panels), 5)
        selected = [t for t in parsed.tabs if t["aria-selected"] == "true"]
        visible = [p for p in parsed.panels if "hidden" not in p]
        self.assertEqual(len(selected), 1)
        self.assertEqual(len(visible), 1)
        self.assertEqual(selected[0]["aria-controls"], visible[0]["id"])
        self.assertEqual(visible[0]["aria-labelledby"], selected[0]["id"])
        self.assertTrue(selected[0]["id"].endswith("-A"))
        self.assertIn("kept the room quiet.", content)
        self.assertEqual(content.count("本项尚未讲解。"), 4)

    def test_defaults_to_stem_and_supports_source_option_count(self):
        data = copy.deepcopy(self.data)
        data.pop("active")
        data["options"].append({"label": "E", "diagram": None})
        _, parsed = self.render(data)
        self.assertEqual(len(parsed.tabs), 6)
        self.assertTrue(next(t for t in parsed.tabs if t["aria-selected"] == "true")["id"].endswith("-stem"))

    def test_protection_checks_apply_inside_inactive_panels(self):
        data = copy.deepcopy(self.data)
        data["active"] = "stem"
        data["options"][0]["diagram"]["translation_protected"] = True
        with self.assertRaises(ValueError):
            self.render(data)
        data["options"][0]["diagram"].pop("translation")
        data["options"][0]["diagram"]["rows"][0][0].pop("translation")
        data["options"][0]["diagram"]["rows"][0][0]["translation_protected"] = True
        content, _ = self.render(data)
        self.assertNotIn("使房间保持安静。", content)
        self.assertNotIn('"translation":"使保持"', content)

    def test_rejects_broken_selection_duplicate_labels_and_answer_metadata(self):
        for change in ["active", "duplicate", "metadata"]:
            with self.subTest(change=change):
                data = copy.deepcopy(self.data)
                if change == "active":
                    data["active"] = "Z"
                elif change == "duplicate":
                    data["options"][1]["label"] = "A"
                else:
                    data["correct_answer"] = "B"
                with self.assertRaises(ValueError):
                    self.render(data)

    def test_record_only_never_reads_review_or_writes_html(self):
        data = {"schema": "english-question-diagram-v2", "mode": "record-only",
                "source_id": "EXAM-READING-2024-T1", "question_id": "Q21"}
        with tempfile.TemporaryDirectory() as temporary, patch.object(diagram, "project_root") as read:
            path = Path(temporary) / "question.html"
            self.assertIsNone(diagram.render(data, path))
            self.assertFalse(path.exists())
            read.assert_not_called()

    def test_language_validates_scope_before_project_read(self):
        data = copy.deepcopy(self.data)
        data.update(schema="english-question-diagram-v2", mode="language",
                    source_id="EXAM-READING-2024-T1", question_id="Q21")
        with patch.object(diagram, "project_root") as read:
            with self.assertRaisesRegex(ValueError, "question language"):
                self.render({**data, "review": {"summary": "未授权"}})
            with self.assertRaisesRegex(ValueError, "unauthorized language tabs"):
                self.render({**data, "active": "stem"})
            with self.assertRaisesRegex(ValueError, "matching source"):
                self.render({**data, "mode": "review", "unlocked_question": "EXAM-READING-2023-T1/Q21"})
            read.assert_not_called()

    def test_nested_fields_cannot_ship_protected_metadata(self):
        for path in (("sentence",), ("rows", 0, 0), ("parts",), ("edges",)):
            with self.subTest(path=path):
                data = copy.deepcopy(self.data)
                sentence = data["options"][0]["diagram"]
                if path == ("sentence",):
                    target = sentence
                elif path[0] == "rows":
                    target = sentence["rows"][0][0]
                elif path[0] == "parts":
                    target = {"text": "kept", "translation": "使保持", "role": "谓语"}
                    sentence["rows"][0][0]["parts"] = [target]
                else:
                    target = {"from": "c", "to": "o", "kind": "modifier", "label": "状态"}
                    sentence["edges"] = [target]
                target["correct_answer"] = "B"
                with self.assertRaisesRegex(ValueError, "unsupported"):
                    self.render(data)

    def test_unlocked_evidence_focus_and_primary_units_are_source_bound(self):
        review = {"summary": "两句共同限定适用范围。", "primary_units": ["S01", "S02"], "evidence": [
            {"unit_id": unit, "title": unit, "translation": "已核译文", "explanation": "句中依据"}
            for unit in ("S01", "S02", "S03")]}
        review["evidence"][0]["focus"] = "only"
        data = {"source_id": "TEST", "question_id": "Q1", "unlocked_question": "TEST/Q1", "review": review}
        result = {"correct_answer": "A", "source_sentences": {
            k: {"text": t, "paragraph_id": "P01"} for k,t in
            (("S01", "Birds only sing."), ("S02", "They stop at noon."), ("S03", "A further example follows."))}}
        from english_pipeline.reading_preparation import DEFAULT_OUTPUT

        with patch("english_pipeline.reading_preparation.query_review", return_value=result) as query_review:
            rendered = diagram.review_fragment(data, "example")
            query_review.assert_called_once()
            self.assertEqual(query_review.call_args.kwargs["repo_root"], self.repo)
            self.assertEqual(query_review.call_args.args[0], self.repo / DEFAULT_OUTPUT)
            self.assertIn('"primary_units":["S01","S02"]', rendered)
            review["evidence"][0]["focus"] = "external snippet"
            with self.assertRaisesRegex(ValueError,"one exact phrase"):
                diagram.review_fragment(data,"example")
            review["primary_units"] = ["another-question"]
            with self.assertRaisesRegex(ValueError,"primary_units"):
                diagram.review_fragment(data,"example")


if __name__ == "__main__":
    unittest.main()
