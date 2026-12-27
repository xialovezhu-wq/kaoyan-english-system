"""Shared handoff rules and the standalone reader's import boundary."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from english_pipeline import cli, reading_preparation, source_identity
from english_pipeline.errors import SourceHashMismatch, ValidationError
from english_pipeline.sources import resolve_article_source


class SourceIdentityTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.repo = Path(scratch.name)
        self.article = self.repo / "articles/example.md"
        self.article.parent.mkdir()
        self.handoff = self.repo / "raw/handoff.json"
        self.handoff.parent.mkdir()
        self.payload = self.handoff.with_name("source.md")
        text = (
            "visibility: practice_safe\n## Article\n### P1\nA robin sang.\n"
            "## Questions\n### 21.\nWhat sang?\n[A] Bird.\n[B] Bus.\n[C] Clock.\n[D] Drum."
        )
        self.digest = hashlib.sha256(text.encode()).hexdigest()
        self.payload.write_bytes((text.replace("\n", "  \r\n") + "\r\n").encode())
        self.article.write_text(
            f"- source_id: EXAMPLE\n- source_hash: sha256:{self.digest}\n"
            "- pipeline_handoff: raw/handoff.json\n",
            encoding="utf-8",
        )
        self.handoff.write_text(json.dumps({
            "schema_version": "english-learning-pipeline-handoff-v1",
            "source_id": "EXAMPLE",
            "source_hash": "sha256:" + self.digest,
            "canonical_payload": {
                "path": "source.md",
                "visibility": "practice_safe",
                "normalization": "UTF-8; LF line endings; trailing whitespace removed per line; no final LF",
            },
        }), encoding="utf-8")

    def test_standalone_sentence_read_does_not_load_the_writer(self):
        reading_preparation.build(self.repo, self.repo / reading_preparation.DEFAULT_OUTPUT)
        script = Path(__file__).resolve().parents[2] / "scripts/prepare_english_readings.py"
        # Use a clean interpreter because the test runner itself imports the CLI.
        probe = """
import runpy, sys
sys.argv = sys.argv[1:]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
finally:
    for name in ("english_pipeline.cli", "english_pipeline.writer", "english_pipeline.archive"):
        if name in sys.modules:
            raise RuntimeError("Unexpected dependency " + name)
"""
        run = subprocess.run(
            [sys.executable, "-B", "-c", probe, str(script), "--repo-root", str(self.repo),
             "query", "--source-id", "EXAMPLE", "--unit-id", "S01"],
            cwd=script.parents[1], text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        record = json.loads(run.stdout)
        self.assertEqual(record["source_hash"], self.digest)
        self.assertEqual(record["unit"]["text"], "A robin sang.")
        self.assertEqual(record["unit"]["answer_exposure"], "answer_free")
        self.assertEqual(record["formal_write_count"], 0)

    def test_capture_uses_the_same_normalized_source_and_rejects_drift(self):
        args = cli.build_parser().parse_args([
            "capture", "--idempotency-key", "item", "--segment-key", "item", "--thread-ref", "fixture",
            "--source-kind", "article", "--answer-exposure", "answer_free",
            "--source-article", "articles/example.md", "--source-id", "EXAMPLE",
            "--article-sha256", self.digest, "--message-json", '{"role":"user","content":"A robin."}',
        ])
        source = cli._capture_request(args, self.repo)["source"]
        self.assertEqual(source["source_hash"], self.digest)
        self.assertEqual(source["source_binding"]["canonical_path"], "raw/source.md")
        self.payload.write_bytes(self.payload.read_bytes().replace(b"robin", b"raven"))
        with self.assertRaises(SourceHashMismatch):
            cli._capture_request(args, self.repo)
        with self.assertRaises(SourceHashMismatch):
            resolve_article_source(self.repo, "articles/example.md")

    def test_ambiguous_payload_still_fails_closed(self):
        (self.repo / "source.md").write_bytes(self.payload.read_bytes())
        with self.assertRaisesRegex(ValidationError, "exactly one repository file"):
            resolve_article_source(self.repo, "articles/example.md")

    def test_cli_keeps_handoff_imports(self):
        for name in (
            "_validate_capture_source_object", "_resolve_canonical_payload", "_resolve_repo_file",
            "_article_metadata_value", "_canonical_handoff_source_bytes",
            "_SHA256_RE", "_HANDOFF_SCHEMA", "_HANDOFF_NORMALIZATION",
        ):
            with self.subTest(name=name):
                self.assertIs(getattr(cli, name), getattr(source_identity, name))
