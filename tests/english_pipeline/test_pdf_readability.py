"""An index entry needs a readable first page. Fixtures do not touch study files."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, file_sha256
from scripts import english_runtime_paths as runtime


class PdfResourceTests(unittest.TestCase):
    @staticmethod
    def single_page():
        data = b"%PDF-1.4\n"
        offsets = []
        for i, obj in enumerate((b"/Type /Catalog /Pages 2 0 R", b"/Type /Pages /Kids [3 0 R] /Count 1",
                                 b"/Type /Page /Parent 2 0 R /MediaBox [0 0 100 100]"), 1):
            offsets.append(len(data))
            data += f"{i} 0 obj\n<< ".encode() + obj + b" >>\nendobj\n"
        footer = len(data)
        data += b"xref\n0 4\n0000000000 65535 f \n"
        data += b"".join(f"{off:010d} 00000 n \n".encode() for off in offsets)
        return data + f"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n{footer}\n%%EOF\n".encode()

    def test_poppler_requires_a_readable_page_in_addition_to_a_count(self):
        import subprocess
        import sys

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.pdf"
            path.write_bytes(self.single_page())
            args = ["pdfinfo", "-f", "1", "-l", "1", str(path.resolve())]
            good = b"Pages:  3\nPage    1 size: 100 x 100 pts (square)\n"
            cases = ((0, good, 3), (1, good, None), (0, b"Pages:  3\n", None),
                     (0, good.replace(b" 3", b" 0"), None), (0, b"", None))
            for code, report, pages in cases:
                with self.subTest(code=code, report=report), patch.dict(sys.modules, pypdf=None), \
                        patch.object(runtime.subprocess, "run",
                                     return_value=subprocess.CompletedProcess(args, code, report)) as run:
                    if pages is None:
                        with self.assertRaises(ValueError):
                            runtime.pdf_pages(path)
                    else:
                        self.assertEqual(runtime.pdf_pages(path), pages)
                    self.assertEqual(run.call_args.args[0], args)
                    self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "C")
            with patch.dict(sys.modules, pypdf=None), \
                    patch.object(runtime.subprocess, "run", side_effect=FileNotFoundError):
                with self.assertRaises(FileNotFoundError):
                    runtime.pdf_pages(path)

    def test_check_opens_a_real_page_and_rejects_the_header_only_fixture_without_writes(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        broken, valid = root / "broken.pdf", root / "page.pdf"
        broken.write_bytes(b"%PDF-1.7\n")
        valid.write_bytes(self.single_page())
        atomic_write_json(root / "raw/reference_sources/exam_pdf_manifest.json",
                          {"sources": [{"external_path": str(p)} for p in (broken, valid)]})
        before = {path: file_sha256(path) for path in root.rglob("*") if path.is_file()}
        with patch.multiple(runtime, ROOT=root, paths=lambda: {}, bridge_root=lambda: root, codex_home=lambda: root,
                            storage_map_root=lambda: root), \
             patch("english_pipeline.cold_storage.ensure_output", side_effect=ValidationError("synthetic volume")):
            result = runtime.check()
        bad, good = [row for row in result["resources"] if row["category"] == "original_pdf"]
        self.assertFalse(bad["available"], bad)
        # The portable runner has no installation step. Without either parser
        # an intact page must be reported as unverified, never counted as read.
        from importlib.util import find_spec
        from shutil import which

        if find_spec("pypdf") is not None or which("pdfinfo"):
            self.assertTrue(good["available"], good)
            self.assertEqual(good["pages"], 1)
        else:
            self.assertFalse(good["available"], good)
            self.assertEqual(good["error"], "FileNotFoundError")
            self.assertNotIn("pages", good)
        self.assertEqual(result["formal_write_count"], 0)
        self.assertEqual(before, {p: file_sha256(p) for p in root.rglob("*") if p.is_file()})
