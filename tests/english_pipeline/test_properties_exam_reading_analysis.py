from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def load_builder(path: Path):
    spec = importlib.util.spec_from_file_location("exam_reading_analysis_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class ExamReadingAnalysisProperties(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.module = load_builder(Path(__file__).resolve().parents[2] / "scripts/build_exam_reading_analysis.py")
        self.module.ROOT = self.root
        self.module.CORPUS_ROOT = self.root / "raw/articles/exam-reading-corpus"
        self.module.OUTPUT_ROOT = self.root / "raw/protected/exam-reading-analysis"
        self.module.PAGE_ROOT = self.module.OUTPUT_ROOT / "source-pages"
        self.module.TMP_ROOT = self.root / "tmp"
        source_dir = self.root / "sources"
        source_dir.mkdir()
        self.sources = {}
        answer_keys = {}
        records = []
        for year in range(2010, 2025):
            source = source_dir / f"analysis-{year}.pdf"
            source.write_bytes(f"synthetic source {year}".encode())
            self.sources[year] = source
            answer_keys[str(year)] = {}
            page_md = self.module.page_md_path(year, 1)
            # Use the actual page writer with synthetic command output. A scan
            # can legitimately have OCR text and an empty PDF text layer.
            with patch.object(self.module, "run", side_effect=[
                None, SimpleNamespace(stdout='[{"text":"synthetic OCR"}]'), SimpleNamespace(stdout=""),
            ]):
                self.module.render_and_ocr_page(
                    year=year, page=1, source_pdf=source, source_hash=self.module.sha256(source),
                    dpi=150, refresh=True, generated_date="2026-12-25",
                )
            for text_no in range(1, 5):
                numbers = list(self.module.EXPECTED_QUESTIONS[text_no])
                answer_keys[str(year)][str(text_no)] = {
                    "answers": ["A"] * 5,
                    "evidence_pages": [1] * 5,
                    "verification_status": "source_verified",
                    "verification_method": "synthetic",
                    "source_sha256": self.module.sha256(source),
                }
                record = {
                    "analysis_id": f"EXAM-ANALYSIS-{year}-T{text_no}",
                    "reference_id": f"SYN-REF-{year}-{text_no}",
                    "year": year,
                    "text_no": text_no,
                    "question_numbers": numbers,
                    "answer_key": {str(number): "A" for number in numbers},
                    "source_sha256": self.module.sha256(source),
                    "source_pdf": str(source),
                    "visibility": "hidden_until_review",
                    "extraction_status": "preprocessed_complete",
                    "preprocessed_source_pages": [1],
                    "source_page_paths": [str(page_md.relative_to(self.root))],
                    "full_source_analysis_text": "f" * 500,
                    "questions": [
                        {
                            "question_number": number,
                            "analysis_text": "analysis " + ("x" * 130),
                            "correct_answer": "A",
                            "analysis_source_pages": [1],
                            "answer_evidence_page": 1,
                            "answer_evidence_pages": [1],
                            "anchor_score": 0.5,
                            "verification_status": "source_verified",
                        }
                        for number in numbers
                    ],
                }
                path = self.module.text_json_path(year, text_no)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(record), encoding="utf-8")
                self.module.text_md_path(year, text_no).write_text("synthetic markdown\n", encoding="utf-8")
                records.append(record)
        self.module.OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
        (self.module.OUTPUT_ROOT / "verified_answer_keys.json").write_text(
            json.dumps({"visibility": "hidden_until_review", "answer_keys": answer_keys})
        )
        manifest_path = self.root / "raw/reference_sources/exam_pdf_manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps({"sources": [
            {"year": year, "role": "answer_analysis_hidden_source", "external_path": str(path), "sha256": self.module.sha256(path)}
            for year, path in self.sources.items()
        ]}))
        practice = self.module.CORPUS_ROOT / "2010/text-1.json"
        practice.parent.mkdir(parents=True, exist_ok=True)
        practice.write_text(json.dumps({
            "schema": "exam_reading_practice_safe_v1",
            "reference_id": "SYN-REF-2010-1",
            "source_id": "SYN-SOURCE-2010-1",
            "ingest_date": "2026-12-25",
            "year": 2010,
            "exam": "synthetic exam",
            "section": "synthetic section",
            "text_no": 1,
            "visibility": "practice_safe",
            "truth_pdf": "synthetic-truth.pdf",
            "truth_pages": [1, 2],
            "truth_extraction": {"passage": "synthetic", "questions": "synthetic"},
            "analysis_pdf": "synthetic-analysis.pdf",
            "analysis_page_range": "1-2",
            "analysis_anchor_status": "synthetic",
            "answer_visibility": "hidden_until_review",
            "protected_analysis_path": "raw/protected/exam-reading-analysis/2010/text-1.md",
            "analysis_preprocess_status": "preprocessed_complete",
            "raw_path": "raw/articles/exam-reading-corpus/2010/text-1.json",
            "article_path": "articles/synthetic-2010-text-1.md",
            "passage_paragraphs": ["Synthetic passage."],
            "questions": [{"number": 21, "prompt": "safe synthetic prompt", "options": {letter: f"safe {letter}" for letter in "ABCD"}}],
            "quality": {"question_numbers": [21], "options_per_question": [4]},
        }))
        self.module.build_index("2026-12-25")
        self.addCleanup(self.temporary.cleanup)

    def assert_verify_rejects(self, path, mutate, message):
        original = path.read_bytes()
        payload = json.loads(original)
        mutate(payload)
        path.write_text(json.dumps(payload), encoding="utf-8")
        try:
            with self.assertRaisesRegex(SystemExit, message):
                self.module.verify()
        finally:
            path.write_bytes(original)

    def test_build03_index_details_match_verified_records_not_just_totals(self):
        self.assertEqual(self.module.verify()["structural_gate"], "PASS")
        index_path = self.module.OUTPUT_ROOT / "index.json"
        index = json.loads(index_path.read_text())
        self.assertEqual((index["record_count"], index["question_count"]), (60, 300))
        index["records"] = index["records"][:1]
        index_path.write_text(json.dumps(index))
        with self.assertRaisesRegex(SystemExit, "protected index records differ"):
            self.module.verify()

    def test_round_trip_keeps_cross_page_analysis_and_separate_answer_evidence(self):
        m = self.module
        audit = m.OUTPUT_ROOT / "verified_answer_keys.json"
        keys = json.loads(audit.read_bytes())
        keys["answer_keys"]["2010"]["1"].update(
            source_pdf=str(self.sources[2010]), verification_status="source_verified_high",
            evidence_pages={"21": [1], "22": [1], "23": [1, 2], "24": [2], "25": [2]},
        )
        m.write_json(audit, keys)
        practice = m.load_practice_record(2010, 1)
        practice["analysis_pdf"] = str(self.sources[2010])
        practice["questions"] = [
            dict(practice["questions"][0], number=number, prompt=f"Which synthetic {word} describes the example?")
            for number, word in enumerate(("artist", "tower", "island", "farm", "rainbow"), 21)
        ]
        m.write_json(m.record_path(2010, 1), practice)
        lines = []
        for question in practice["questions"]:
            lines.extend([{"text": f"{question['number']}. {question['prompt']}"}, {"text": "synthetic analysis " * 10}])
        calls = []
        for block in (lines[:2], [{"text": "Continuation on page 2."}, *lines[2:]]):
            calls.extend([None, SimpleNamespace(stdout=json.dumps(block)), SimpleNamespace(stdout="")])
        with patch.object(m, "pdf_page_count", return_value=2), patch.object(m, "run", side_effect=calls):
            payload = m.build_text_record(
                year=2010, text_no=1, answer_keys=keys["answer_keys"], refresh_ocr=True,
                dpi=150, generated_date="2026-12-25",
            )
        q21, q22, q23 = payload["questions"][:3]
        self.assertEqual(q21["analysis_source_pages"], [1, 2])
        self.assertEqual((q22["answer_evidence_page"], q22["analysis_source_pages"]), (1, [2]))
        self.assertEqual((q23["answer_evidence_page"], q23["answer_evidence_pages"]), (2, [1, 2]))
        m.build_index("2026-12-25")
        self.assertEqual(m.verify()["referenced_source_page_evidence_files"], 16)
        record = m.text_json_path(2010, 1)
        first, second = payload["source_page_paths"]
        self.assert_verify_rejects(record, lambda data: data["questions"][2].update(answer_evidence_page=1),
                                   "evidence pages differ")
        self.assert_verify_rejects(record, lambda data: data["questions"][0].update(verification_method="other"),
                                   "unverified answer")
        self.assert_verify_rejects(record, lambda data: data.pop("source_page_paths"), "source page paths")
        for paths in ([], [first], [first, first], [second, first], [first, second, first],
                      [first, second.replace(".md", ".json")], [first, None]):
            with self.subTest(paths=paths):
                self.assert_verify_rejects(record, lambda data: data.update(source_page_paths=paths), "source page paths")
        for pages in ([2, 1], [1, 1], [0, 1], [True, 2], []):
            with self.subTest(pages=pages):
                self.assert_verify_rejects(record, lambda data: data.update(preprocessed_source_pages=pages),
                                           "preprocessed source pages")

    def test_page_identity_and_actual_extraction_are_required(self):
        page = self.module.page_json_path(2010, 1)
        for field, value in (
            ("pdf_page", True), ("pdf_page", 2), ("year", 2011), ("source_id", "other page"),
            ("source_pdf", "other source"), ("source_sha256", "other hash"), ("visibility", "practice_safe"),
            ("extraction_method", " "), ("vision_ocr_text", " "), ("pdf_text_layer", None), ("quality", None),
        ):
            with self.subTest(field=field, value=value):
                self.assert_verify_rejects(page, lambda data: data.update({field: value}), "page evidence")
        self.assert_verify_rejects(page, lambda data: data.pop("pdf_text_layer"), "page evidence")
        page.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "page JSON"):
            self.module.verify()

    def test_audit_needs_explicit_status_method_and_per_question_pages(self):
        audit = self.module.OUTPUT_ROOT / "verified_answer_keys.json"
        def entry(payload):
            return payload["answer_keys"]["2010"]["1"]
        for field in ("verification_status", "verification_method", "evidence_pages", "source_sha256"):
            with self.subTest(missing=field):
                self.assert_verify_rejects(audit, lambda data: entry(data).pop(field), "answer audit")
        for field, value in (
            ("verification_status", "pending"), ("verification_method", " "), ("verification_method", None),
            ("evidence_pages", [None, 1, 1, 1, 1]), ("evidence_pages", [True] * 5),
            ("evidence_pages", [1.5] * 5), ("source_pdf", "another source"),
        ):
            with self.subTest(field=field, value=value):
                self.assert_verify_rejects(audit, lambda data: entry(data).update({field: value}), "answer audit")
        for bare in ("AAAAA", ["A"] * 5):
            with self.subTest(bare=type(bare)):
                self.assert_verify_rejects(audit, lambda data: data["answer_keys"]["2010"].update({"1": bare}),
                                           "answer audit")
        # Agreement between two empty lists cannot count as verified evidence.
        record = self.module.text_json_path(2010, 1)
        payload = json.loads(record.read_bytes())
        payload["questions"][0]["answer_evidence_pages"] = []
        self.module.write_json(record, payload)
        self.assert_verify_rejects(audit, lambda data: entry(data).update(evidence_pages=[None, 1, 1, 1, 1]),
                                   "answer audit")

    def test_builder_never_promotes_unaudited_keys_or_guesses_an_evidence_page(self):
        m = self.module
        key = json.loads((m.OUTPUT_ROOT / "verified_answer_keys.json").read_bytes())["answer_keys"]["2010"]["1"]
        practice = m.load_practice_record(2010, 1)
        practice["analysis_pdf"] = str(self.sources[2010])
        output = m.text_json_path(2010, 1)
        original = output.read_bytes()
        with patch.object(m, "load_practice_record", return_value=practice), patch.object(m, "run") as run:
            for entry in ("AAAAA", ["A"] * 5, dict(key, verification_status="pending"),
                          dict(key, verification_method=""), dict(key, evidence_pages=[None] * 5)):
                with self.subTest(entry=type(entry)), self.assertRaisesRegex(ValueError, "answer audit"):
                    m.build_text_record(year=2010, text_no=1, answer_keys={"2010": {"1": entry}},
                                        refresh_ocr=True, dpi=150, generated_date="2026-12-25")
            with patch.object(m, "pdf_page_count", return_value=1), self.assertRaisesRegex(ValueError, "outside PDF"):
                m.build_text_record(year=2010, text_no=1, answer_keys={"2010": {"1": dict(key, evidence_pages=[2] * 5)}},
                                    refresh_ocr=True, dpi=150, generated_date="2026-12-25")
            run.assert_not_called()
        self.assertEqual(output.read_bytes(), original)

    def test_supported_audit_aliases_and_strict_question_page_types(self):
        m = self.module
        audit = m.OUTPUT_ROOT / "verified_answer_keys.json"
        keys = json.loads(audit.read_bytes())
        entry = keys["answer_keys"]["2010"]["1"]
        entry["letters"] = entry.pop("answers")
        entry["method"] = entry.pop("verification_method")
        entry["status"] = entry.pop("verification_status")
        entry.pop("evidence_pages")
        entry["pages"] = {str(number): ["1"] if number % 2 else 1 for number in range(21, 26)}
        m.write_json(audit, keys)
        self.assertEqual(m.verify()["verified_answer_key_gate"], "PASS")
        record = m.text_json_path(2010, 1)
        for field, value in (
            ("answer_evidence_page", 2), ("answer_evidence_page", True), ("answer_evidence_pages", [True]),
            ("analysis_source_pages", [1.0]), ("analysis_source_pages", [[1]]),
        ):
            with self.subTest(field=field, value=value):
                self.assert_verify_rejects(record, lambda data: data["questions"][0].update({field: value}),
                                           "source page|evidence page")

    def test_build04_recursive_practice_protection_rejects_nested_analysis(self):
        practice = self.module.CORPUS_ROOT / "2010/text-1.json"
        payload = json.loads(practice.read_text())
        payload["questions"][0]["SENSITIVE-FREE-KEY"] = [{"analysis_text": "protected"}]
        practice.write_text(json.dumps(payload))
        with self.assertRaisesRegex(SystemExit, "practice answer leak") as raised:
            self.module.verify()
        self.assertNotIn("SENSITIVE-FREE-KEY", str(raised.exception))

    def test_build04_practice_shape_and_required_fields_are_controlled(self):
        practice = self.module.CORPUS_ROOT / "2010/text-1.json"
        valid_question = {"number": 21, "prompt": "safe synthetic prompt", "options": {letter: f"safe {letter}" for letter in "ABCD"}}
        for value, message in (
            (None, "practice record must be a JSON object"),
            ({**json.loads(practice.read_text()), "questions": None}, "practice questions must be a JSON list"),
            ({**json.loads(practice.read_text()), "questions": [None]}, "practice question must be a JSON object"),
            ({**json.loads(practice.read_text()), "questions": [valid_question, 3]}, "practice question must be a JSON object"),
        ):
            original = practice.read_bytes()
            practice.write_text(json.dumps(value), encoding="utf-8")
            try:
                with self.assertRaisesRegex(SystemExit, message):
                    self.module.verify()
            finally:
                practice.write_bytes(original)

    def test_build03_missing_record_fields_are_aggregated(self):
        record = self.module.text_json_path(2010, 1)
        for field in ("extraction_status", "question_numbers", "preprocessed_source_pages"):
            self.assert_verify_rejects(record, lambda payload, field=field: payload.pop(field), "missing required fields")

    def test_build03_index_types_are_strict_and_slot_bound(self):
        index = self.module.OUTPUT_ROOT / "index.json"
        for field, value in (
            ("text_no", True),
            ("source_pages", [True]),
            ("year", 2010.0),
            ("question_numbers", [21.0, 22, 23, 24, 25]),
        ):
            self.assert_verify_rejects(
                index,
                lambda payload, field=field, value=value: payload["records"][0].update({field: value}),
                "protected index records differ",
            )
        for field, value in (("record_count", 60.0), ("question_count", 300.0)):
            self.assert_verify_rejects(
                index,
                lambda payload, field=field, value=value: payload.update({field: value}),
                r"protected index (record_count|question_count) invalid",
            )
        self.assert_verify_rejects(
            self.module.text_json_path(2010, 1),
            lambda payload: payload.update(year=2011),
            "record year is not the path year",
        )

    def test_build03_index_failure_does_not_echo_untrusted_value(self):
        index = self.module.OUTPUT_ROOT / "index.json"
        original = index.read_bytes()
        payload = json.loads(original)
        payload["records"][0]["reference_id"] = "SENSITIVE-SYNTHETIC-SENTINEL"
        index.write_text(json.dumps(payload), encoding="utf-8")
        try:
            with self.assertRaisesRegex(SystemExit, "JSON values differ") as raised:
                self.module.verify()
            self.assertNotIn("SENSITIVE-SYNTHETIC-SENTINEL", str(raised.exception))
        finally:
            index.write_bytes(original)

    def test_build03_practice_record_is_read_once_for_binding_and_shape(self):
        practice = self.module.CORPUS_ROOT / "2010/text-1.json"
        original_read_text = Path.read_text
        reads = []

        def tracked_read_text(path, *args, **kwargs):
            if path == practice:
                reads.append(path)
            return original_read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", new=tracked_read_text):
            self.assertEqual(self.module.verify()["structural_gate"], "PASS")
        self.assertEqual(reads, [practice])


if __name__ == "__main__":
    unittest.main()
