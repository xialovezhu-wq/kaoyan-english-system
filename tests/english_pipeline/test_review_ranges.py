"""Offline corpus guards. All databases, captures and answer blocks here are invented."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import reading_preparation as reading
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, load_json
from tests.english_pipeline import test_properties_reading as papers


class ProtectedTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.source = "synthetic-review"
        fixture = papers.ReadingProperties()
        fixture.repo = self.repo
        fixture._paper(self.source, {"Q31":"A","Q32":"B","Q33":"D"})
        self.output = self.repo / reading.DEFAULT_OUTPUT
        self.path = self.repo / f"raw/protected/exam-reading-analysis/{self.source}.json"
        self.record = load_json(self.path)
        self.record["full_source_analysis_text"] = "private-full-source"
        self.record["questions"][0]["analysis_text"] = 'Earlier private analysis with \"quotes\" and } ]'
        self.record["questions"][1]["analysis_text"] = 'Chosen, quoted "分析" with { } and a new\nline.'
        self.record["questions"][2]["analysis_text"] = "Later private analysis"
        atomic_write_json(self.path, self.record)

    def query(self, grant="synthetic-review/Q32"):
        return reading.query_review(self.output, repo_root=self.repo, source_id=self.source, question_id="Q32",
                                    unlocked_question=grant)

    def test_legacy_reader_decodes_only_granted_block_and_its_key(self):
        decode = json.loads
        parsed = []

        def inspect(data, *args, **kwargs):
            parsed.append(str(data))
            return decode(data, *args, **kwargs)

        for compact in (False, True):
            self.path.write_text(json.dumps(self.record, ensure_ascii=compact, indent=None if compact else 2))
            with patch.object(json, "loads", side_effect=inspect):
                result = self.query()
            self.assertEqual(result["analysis_text"], self.record["questions"][1]["analysis_text"])
            self.assertEqual(result["correct_answer"], "B")
            for hidden in ("Earlier private", "Later private", "private-full-source"):
                self.assertNotIn(hidden, "".join(parsed))
                self.assertNotIn(hidden, str(result))

    def test_no_wrong_grant_or_duplicate_questions_or_key_drift(self):
        with patch.object(reading, "load_json", side_effect=AssertionError("no source read before a grant")):
            with self.assertRaises(ValidationError):
                self.query(self.source + "/Q31")
        for invalid in (dict(self.record, questions=self.record["questions"] * 2),
                        dict(self.record, answer_key={"32":"D"}), dict(self.record, year=2098)):
            atomic_write_json(self.path, invalid)
            with self.assertRaises(ValidationError):
                self.query()
        atomic_write_json(self.path, self.record)
        self.assertEqual(self.query()["correct_answer"], "B")

    def test_prepared_reader_seeks_only_one_question_and_refuses_stale_ranges(self):
        alias = "EXAM-READING-2099-T3"
        self.record["reference_id"] = alias
        atomic_write_json(self.path, self.record)
        index_path = self.path.with_name("index.json")
        index = load_json(index_path)
        index["records"][0]["reference_id"] = alias
        atomic_write_json(index_path, index)
        companion = self.path.with_suffix(".md")
        companion.write_text("Publisher companion")
        (self.repo / "articles").mkdir()
        (self.repo / "articles/test.md").write_text("# " + alias)
        atomic_write_json(self.repo / "raw/articles/exam-reading-corpus/2099/text-3.json", dict(
            schema="exam_reading_practice_safe_v1", visibility="practice_safe", source_id=self.source,
            reference_id=alias, article_path="articles/test.md", passage_paragraphs=["Synthetic passage."],
            protected_analysis_path=companion.relative_to(self.repo).as_posix(),
            questions=[dict(number=n, prompt="Prompt", options={k:"option" for k in "ABCD"}) for n in (31,32,33)]))
        self.output = self.repo / "prepared"
        self.assertEqual(reading.build(self.repo, self.output)["protected_reference_count"], 1)
        for path in self.output.rglob("*.json"):
            self.assertNotIn("private", path.read_text())
            self.assertNotIn("Chosen, quoted", path.read_text())
        locator = load_json(self.output / "protected-reference-index.json")
        layout = locator["entries"][0]["question_ranges"]
        permitted = [*layout["header"].values(), layout["questions"]["32"], layout["keys"]["32"]]
        seen = []
        original = Path.open

        def tracked(path, *args, **kwargs):
            file = original(path, *args, **kwargs)
            if path == self.path:
                read = file.read

                def bounded(n=-1):
                    seen.append([file.tell(), file.tell() + n])
                    self.assertIn(seen[-1], permitted)
                    return read(n)

                file.read = bounded
            return file

        with patch.object(Path, "open", tracked), patch("english_pipeline.review_ranges._locations",
                                                        side_effect=AssertionError("rescanned source")):
            first, second = self.query(), self.query()
            self.assertEqual(first, second)
            self.assertCountEqual(seen, permitted * 2)
        self.record["questions"][1]["analysis_text"] = self.record["questions"][1]["analysis_text"].replace("Chosen", "Edited")
        atomic_write_json(self.path, self.record)
        with self.assertRaises(ValidationError):
            self.query()
