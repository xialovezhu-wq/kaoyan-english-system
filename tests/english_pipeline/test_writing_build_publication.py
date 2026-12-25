"""A writing-reference build must finish validation and rendering before publication."""
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import build_writing_reference_corpus as corpus


@contextmanager
def synthetic_build(fault=None):
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        sources = tuple(replace(s, path=root / f"{i}.pdf") for i, s in enumerate(corpus.SOURCES))
        for source in sources:
            source.path.write_bytes(source.source_id.encode())
        hashes = {s.source_id: sha256(s.path.read_bytes()).hexdigest() for s in sources}
        if fault == "source":
            hashes[sources[-1].source_id] = "0" * 64
        patterns = [replace(p, verbatim="Sample sentence.", source_page=i,
                            source_candidate_ids=(f"WRITING-ENG-{sources[0].slug.upper()}-{i:05d}",))
                    for i, p in enumerate(corpus.APPROVED_PATTERN_SPECS, 1)]
        if fault == "approval":
            patterns[-1] = replace(patterns[-1], verbatim="Absent from the source.")
        vocabulary = [replace(v, source_candidate_id=f"WRITING-TOPIC-{i:04d}")
                      for i, v in enumerate(corpus.APPROVED_VOCABULARY_SPECS, 1)]
        terms = ["riddle with challenges" if v.known_error_id else v.normalized for v in vocabulary]
        terms.extend(f"Extra phrase {i}" for i in range(60))
        topics = "\n".join(f"示例{i} {term}" for i, term in enumerate(terms))

        def extract(source, page):
            return topics if source == sources[2] and page == 1 else "1. 标题\nSample sentence."

        # Supply only the external converter outputs. The builder handles the OCR cache itself.
        maps = {s.path: m for s, m in zip(sources[3:5],
                (corpus.HISTORICAL_BIG_PAGE_MAP, corpus.HISTORICAL_SMALL_PAGE_MAP))}

        def convert(command, **kwargs):
            if command[0] == "pdftoppm":
                convert.page = maps[Path(command[-2])][int(command[2])]
                return
            if command[0] != "tesseract":
                raise AssertionError(command)
            return SimpleNamespace(stdout="\n".join(f"{y} Sample prompt" for _, y in convert.page).encode())

        info = {s.path: dict(pages=corpus.EXPECTED_PAGES[s.source_id], page_size="test", pdf_version="test")
                for s in sources}
        with (patch.multiple(corpus, ROOT=root, RAW_ROOT=root / "raw/writing_reference",
                             WIKI_ROOT=root / "wiki/writing", SOURCES=sources, CORE_SOURCES=sources[:3],
                             OCR_SOURCES=sources[3:5], PRINT_SOURCE=sources[-1], EXPECTED_SHA256=hashes,
                             SOURCE_BY_ID={s.source_id: s for s in sources},
                             APPROVED_PATTERN_SPECS=patterns, APPROVED_VOCABULARY_SPECS=vocabulary,
                             require_tools=lambda: None, pdf_info=info.__getitem__, extract_text_page=extract),
              patch.object(corpus.subprocess, "run", convert)):
            yield SimpleNamespace(date="2026-01-01", refresh_ocr=True)


def snapshot():
    return {p.relative_to(corpus.ROOT): (p.stat().st_ino, p.stat().st_mtime_ns,
                                         sha256(p.read_bytes()).digest() if p.is_file() else None)
            for p in corpus.ROOT.rglob("*")}


class WritingBuildPublicationTests(unittest.TestCase):
    def test_failure_leaves_new_and_existing_targets_untouched(self):
        for existing, fault in product((False, True), ("source", "approval", "render", "encoding", "candidates")):
            with self.subTest(existing=existing, fault=fault), synthetic_build(fault) as args:
                if existing:
                    for name in ("manifest.json", "build_receipt.json",
                                 f"ocr/{corpus.OCR_SOURCES[0].slug}/pages/page-001.txt"):
                        path = corpus.RAW_ROOT / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(b"previous version")
                if fault == "candidates":
                    for name in corpus.UNREVIEWED_CANDIDATE_PATHS:
                        path = corpus.ROOT / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(b"existing candidate layer")
                before = snapshot()
                with patch.object(corpus, "approved_whitelist_markdown", wraps=corpus.approved_whitelist_markdown) as render:
                    if fault == "render":
                        render.side_effect = RuntimeError("render failed")
                    if fault == "encoding":
                        render.return_value = "\ud800"
                    error = UnicodeEncodeError if fault == "encoding" else RuntimeError
                    with self.assertRaises(error) as caught:
                        corpus.build(args)
                if fault in {"source", "candidates"}:
                    checks = json.loads(str(caught.exception))
                    self.assertEqual(sum(c["status"] == "FAIL" for c in checks), 1)
                self.assertEqual(snapshot(), before)

    def test_success_publishes_the_checked_candidates_and_complete_receipt(self):
        for cached in (False, True):
            with self.subTest(cached=cached), synthetic_build() as args:
                if cached:
                    args.refresh_ocr = False
                    page = corpus.RAW_ROOT / "ocr" / corpus.OCR_SOURCES[0].slug / "pages/page-001.txt"
                    page.parent.mkdir(parents=True)
                    page.write_bytes(b"2001 First cached prompt\n2002 Second cached prompt\n")
                    before = snapshot()[page.relative_to(corpus.ROOT)]
                receipt = corpus.build(args)
                if cached:
                    self.assertEqual(snapshot()[page.relative_to(corpus.ROOT)], before)
                self.assertEqual(json.loads((corpus.RAW_ROOT / "build_receipt.json").read_bytes()), receipt)
                self.assertEqual({c["status"] for c in receipt["checks"]}, {"PASS"})
                self.assertEqual(receipt["unreviewed_candidate_hashes"],
                                 {p: sha256((corpus.ROOT / p).read_bytes()).hexdigest()
                                  for p in corpus.UNREVIEWED_CANDIDATE_PATHS})
                for layer, count in (("core", 129), ("ocr", 33)):
                    self.assertEqual(len(list((corpus.RAW_ROOT / layer).glob("*/pages/*.txt"))), count)
                self.assertEqual(len(list(corpus.WIKI_ROOT.glob("*.md"))), 7)
                self.assertEqual(receipt["prompt_candidate_count"], 78)
                self.assertEqual(corpus.verify_existing()["status"], "PASS")
