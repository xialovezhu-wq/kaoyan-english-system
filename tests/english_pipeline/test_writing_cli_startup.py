"""A fresh writing reader must not depend on the desktop display service."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch


ENTRY = Path(__file__).resolve().parents[2] / "scripts/english_writing.py"


class WritingCLIStartupTests(TestCase):
    def test_memory_context_without_display_modules(self):
        # Start a new interpreter so imports from other tests cannot hide a dependency.
        program = """
import runpy, sys
sys.modules['english_pipeline.article_service'] = None
sys.modules['english_pipeline.article_workspace'] = None
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        with TemporaryDirectory() as repo:
            result = subprocess.run(
                [sys.executable, "-B", "-c", program, str(ENTRY), "memory", "--repo", repo,
                 "context", "--phase", "open_assessment"],
                text=True, capture_output=True, timeout=30,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "status": "current_prompt_only", "phase": "open_assessment", "preferences": [],
            "writing_points": [], "shared_points": [], "formal_write_count": 0,
        })

    def test_imported_entry_forwards_memory_arguments_and_exit_code(self):
        from scripts import english_writing
        args = ["--repo", "a path with spaces", "context", "--key", "writing_skill:reader_action"]
        with patch.object(sys, "argv", [str(ENTRY), "memory", *args]), \
                patch("english_pipeline.writing_workflow.main", return_value=2) as run:
            self.assertEqual(english_writing.main(), 2)
        run.assert_called_once_with(args)
