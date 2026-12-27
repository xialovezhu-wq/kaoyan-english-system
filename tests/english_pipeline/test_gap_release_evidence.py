"""Public-index checks always use disposable data, including deliberately misleading filenames."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from english_pipeline import packages
from english_pipeline.constants import MASTER_HEADER
from scripts.verify_gpt56_prompt_stack import tracked_violations


class ReleaseEvidenceCheck(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        subprocess.run(["git", "init", "-q", "--template="], cwd=self.root, check=True)
        (self.root / "examples").mkdir()
        (self.root / "scripts").mkdir()

    def stage(self, name, data):
        target = self.root / name
        target.write_bytes(data)
        subprocess.run(["git", "add", "-f", "--", name], cwd=self.root, check=True)
        return target

    def test_staged_evidence_stays_blocked_when_the_worktree_is_cleaned_up(self):
        record = {"schema_version": packages.CONVERSATION_SCHEMA_VERSION,
                  "messages": [{"role": "user", "content": "PRIVATE-SYNTHETIC-MARKER"}]}
        hidden = self.stage("scripts/sample.py", json.dumps({"nested": [record]}).encode())
        hidden.write_bytes(b"print(42)\n")
        errors = tracked_violations(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("scripts/sample.py", errors[0])
        self.assertNotIn("PRIVATE-SYNTHETIC-MARKER", str(errors))
        self.stage("scripts/sample.py", b"print(42)\n")
        self.assertEqual(tracked_violations(self.root), [])

    def test_renamed_materials_binary_inputs_and_unmarked_examples(self):
        samples = [b"%PDF-1.7\n", b"PK\x03\x04rest", b"SQLite format 3\0", b"\xff\xf1",
                   b"unlabelled\0media", (",".join(MASTER_HEADER) + "\r\n").encode(),
                   b'{"role":"user","content":"a"}\n{"role":"assistant","content":"b"}\n']
        for i, sample in enumerate(samples):
            self.stage(f"scripts/label{i}.py", sample)
        self.stage("examples/live.json", b'{"work":{"original":"draft"}}')
        self.stage("examples/mixed.json", b'{"synthetic":true,"learning_evidence":true}')
        errors = tracked_violations(self.root)
        self.assertEqual(len(errors), len(samples) + 2)
        self.assertTrue(all(any(f"label{i}.py" in line for line in errors) for i in range(len(samples))))

    def test_large_ignored_index_still_checks_both_ends_and_the_remaining_sources(self):
        self.stage(".gitignore", b"held-*/\n")
        self.stage("scripts/keep.py", b"assert True\n")
        self.stage("scripts/misplaced.py", b'{"role":"user","content":"synthetic sample"}')
        names = [f"held-{n:04d}/source file and long note-{n:04d}.py" for n in range(640)]
        names.extend(["held-a/first\nsecond.py", "held-a/a\tb.py", "held-b/例子.py"])
        for name in names:
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"assert True\n")
        subprocess.run(["git", "add", "-f", "."], cwd=self.root, check=True)
        # Bound the subprocess so a saturated stdin/stdout pair cannot stall the suite.
        check = (
            "from pathlib import Path;import json,sys;"
            "from scripts.verify_gpt56_prompt_stack import tracked_violations;"
            "print(json.dumps(tracked_violations(Path(sys.argv[1]))))"
        )
        proc = subprocess.run([sys.executable, "-B", "-c", check, str(self.root)],
                              cwd=Path(__file__).resolve().parents[2],
                              timeout=12, capture_output=True, text=True, check=True)
        self.assertCountEqual(json.loads(proc.stdout), [
            *("excluded file in public index: " + name for name in names),
            "unapproved material in public index: scripts/misplaced.py",
        ])

    def test_explicit_synthetic_examples_and_real_schemas_remain_publishable(self):
        for i, item in enumerate([{"example_only": True, "subject": "english"},
                                  {"synthetic": True, "learning_evidence": False}]):
            self.stage(f"examples/unit{i}.json", json.dumps(item).encode())
        self.stage("scripts/hints.json", b'{"schema_version": {"const":"english_conversation_v1"}}')
        self.stage("scripts/snippet.py", b"from pathlib import Path\n")
        self.assertEqual(tracked_violations(self.root), [])
