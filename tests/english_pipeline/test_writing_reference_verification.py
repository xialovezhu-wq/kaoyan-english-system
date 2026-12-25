"""Exercise the writing verifier against the builder's six-source edition, with synthetic originals."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import build_writing_reference_corpus as corpus


class WritingReferenceVerificationTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        sources = tuple(replace(s, path=root / (s.slug + ".pdf")) for s in corpus.SOURCES)
        expected = {}
        for source in sources:
            payload = ("synthetic " + source.source_id).encode()
            expected[source.source_id] = hashlib.sha256(payload).hexdigest()
            source.path.write_bytes(payload)
        raw = root / "raw" / "writing_reference"
        self.enterContext(patch.multiple(
            corpus, ROOT=root, RAW_ROOT=raw, WIKI_ROOT=root / "wiki" / "writing", SOURCES=sources,
            CORE_SOURCES=sources[:3], OCR_SOURCES=sources[3:5], PRINT_SOURCE=sources[5],
            SOURCE_BY_ID={s.source_id: s for s in sources}, EXPECTED_SHA256=expected,
        ))
        examples = {}
        candidates = {s.source_id: [] for s in corpus.CORE_SOURCES}
        for spec in corpus.APPROVED_PATTERN_SPECS:
            for ident in spec.source_candidate_ids:
                source = next(s for s in corpus.CORE_SOURCES if ident.startswith(f"WRITING-ENG-{s.slug.upper()}-"))
                examples.setdefault((source.source_id, spec.source_page), []).append(spec.verbatim)
                candidates[source.source_id].append(dict(candidate_id=ident, source_id=source.source_id,
                                                         source_page=spec.source_page, review_status="candidate",
                                                         language_status="unreviewed"))

        def core(source, page):
            lines = ["1.1 练习标题", "Sample phrase.", *examples.get((source.source_id, page), [])]
            if source is sources[2] and page == 1:
                rejected = next(s.source_candidate_id for s in corpus.APPROVED_VOCABULARY_SPECS if s.known_error_id)
                for index in range(1, 454):
                    word = "riddle with challenges" if f"WRITING-TOPIC-{index:04d}" == rejected else f"test item {index}"
                    lines.append("例子 " + word)
            return "\n".join(lines)

        maps = (corpus.HISTORICAL_BIG_PAGE_MAP, corpus.HISTORICAL_SMALL_PAGE_MAP)
        for source, mapping in zip(corpus.OCR_SOURCES, maps, strict=True):
            pages = raw / "ocr" / source.slug / "pages"
            pages.mkdir(parents=True)
            for page, entries in mapping.items():
                text = "\n".join(f"{year} Write a short response." for _, year in entries)
                (pages / f"page-{page:03d}.txt").write_text(text, encoding="utf-8")

        def info(path):
            source = next(s for s in sources if s.path == path)
            return dict(pages=corpus.EXPECTED_PAGES[source.source_id], page_size="fixture", pdf_version="fixture")

        extract = corpus.english_line_candidates

        def english(source, pages):
            generated = extract(source, pages)
            for row in generated:
                row["candidate_id"] = "synthetic-" + row["candidate_id"]
            return candidates[source.source_id] + generated

        with patch.object(corpus.subprocess, "run", side_effect=AssertionError("unexpected external tool")), \
                patch.multiple(corpus, require_tools=lambda: None, pdf_info=info, extract_text_page=core,
                               english_line_candidates=english):
            receipt = corpus.build(SimpleNamespace(date="2026-01-02", refresh_ocr=False))
        self.assertTrue(receipt["checks"] and all(row["status"] == "PASS" for row in receipt["checks"]))
        self.manifest = raw / "manifest.json"
        self.receipt = raw / "build_receipt.json"
        self.assertEqual(corpus.verify_existing()["status"], "PASS")

    def test_replacing_a_source_and_its_manifest_digest_does_not_change_the_registered_edition(self):
        baseline = self.manifest.read_bytes()
        for index, source in enumerate(corpus.SOURCES):
            with self.subTest(source=source.source_id):
                doc = json.loads(baseline)
                original = source.path.read_bytes()
                replacement = b"X" + original[1:]
                source.path.write_bytes(replacement)
                doc["sources"][index]["sha256"] = hashlib.sha256(replacement).hexdigest()
                self.manifest.write_text(json.dumps(doc), encoding="utf-8")
                try:
                    with self.assertRaises(RuntimeError):
                        corpus.verify_existing()
                    self.assertEqual(source.path.read_bytes(), replacement)
                    self.assertEqual(json.loads(self.manifest.read_bytes()), doc)
                finally:
                    source.path.write_bytes(original)
                    self.manifest.write_bytes(baseline)
        self.assertEqual(corpus.verify_existing()["status"], "PASS")

    def test_identity_mapping_page_coverage_and_build_status(self):
        baseline = self.manifest.read_bytes()
        for case in ("duplicate", "swapped", "pages", "role"):
            with self.subTest(case=case):
                doc = json.loads(baseline)
                first, second = doc["sources"][:2]
                if case == "duplicate":
                    doc["sources"][1] = first
                elif case == "swapped":
                    for field in ("external_source_path", "sha256"):
                        first[field], second[field] = second[field], first[field]
                elif case == "pages":
                    first["pages"] += 1
                else:
                    first["source_role"] = "print_asset_only"
                self.manifest.write_text(json.dumps(doc), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    corpus.verify_existing()
        self.manifest.write_bytes(baseline)
        page = next((corpus.RAW_ROOT / "ocr").glob("*/pages/page-001.txt"))
        moved = page.with_name("page-999.txt")
        with self.subTest(case="page_number"):
            page.rename(moved)
            try:
                with self.assertRaises(RuntimeError):
                    corpus.verify_existing()
            finally:
                moved.rename(page)
        receipt = json.loads(self.receipt.read_bytes())
        for checks in ([], [*receipt["checks"][:-1], {**receipt["checks"][-1], "status": "FAIL"}]):
            with self.subTest(check_count=len(checks)):
                self.receipt.write_text(json.dumps({**receipt, "checks": checks}), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    corpus.verify_existing()

    def test_relocation_and_manifest_order_do_not_change_source_identity(self):
        doc = json.loads(self.manifest.read_bytes())
        source = corpus.SOURCES[0].path
        copy = source.with_name("relocated.pdf")
        copy.write_bytes(source.read_bytes())
        doc["sources"][0]["external_source_path"] = str(copy)
        doc["sources"].reverse()
        self.manifest.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(corpus.verify_existing()["status"], "PASS")
