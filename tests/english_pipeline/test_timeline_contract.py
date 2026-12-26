"""Verify the exported lesson and its scope in an isolated directory."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from english_pipeline import cli, teaching_visuals as timeline
from english_pipeline.errors import ValidationError
from english_pipeline.util import file_sha256


class TimelineContract(unittest.TestCase):
    def setUp(self):
        self.repo = Path(timeline.__file__).resolve().parents[1]
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.target = self.folder / "example.html"

    def issue(self, *options):
        return cli.run(cli.build_parser().parse_args([
            "render-tense-timeline", "--repo-root", str(self.repo), "--state-dir", str(self.folder / "state"),
            "--output", str(self.target), *options,
        ]))

    def test_both_example_modes_are_rendered_with_real_asset_receipts(self):
        result = self.issue("--examples")
        self.assertEqual(result["status"], "rendered")
        self.assertEqual(result["asset_sha256"], file_sha256(self.target))
        self.assertEqual(result["template_sha256"], file_sha256(self.repo / timeline.TEMPLATE))
        self.assertEqual([s["unit_id"] for s in result["sources"]], ["WRITTEN", "WRITING"])
        self.assertEqual((result["formal_write_count"], result["learning_event_write_count"]), (0, 0))
        doc = self.target.read_text()
        self.assertEqual(doc.count("<article data-case="), 2)
        self.assertIn("<mark>have written</mark>", doc)
        self.assertIn("<mark>have been writing</mark>", doc)
        self.assertNotIn("__CASES__", doc)
        self.assertNotIn("__ID__", doc)

    def test_extra_question_or_analysis_payload_never_reaches_the_render_path(self):
        case = dict(timeline.example_cases()[0], source_kind="user_provided")
        for key in ("options", "analysis", "answer", "sibling_questions"):
            with self.subTest(key=key):
                result = timeline.render(self.repo, [{**case, key: "PRIVATE"}], self.target, None)
                self.assertEqual(result["status"], "text_fallback")
                self.assertNotIn("PRIVATE", str(result))
                self.assertFalse(self.target.exists())
        source = self.folder / "request.json"
        source.write_text(json.dumps(dict(schema_version=timeline.INPUT_SCHEMA, cases=[case], options=["hidden"])))
        with self.assertRaises(ValidationError):
            self.issue("--input-json", str(source))
        self.assertFalse(self.target.exists())

    def test_unconfirmed_endpoint_stays_in_text_and_does_not_overwrite_an_earlier_lesson(self):
        self.target.write_bytes(b"old")
        case = dict(timeline.example_cases()[0], source_kind="user_provided", endpoint_status="unknown")
        result = timeline.render(self.repo, [case], self.target, None)
        self.assertEqual(result["status"], "text_fallback")
        self.assertEqual(self.target.read_bytes(), b"old")
