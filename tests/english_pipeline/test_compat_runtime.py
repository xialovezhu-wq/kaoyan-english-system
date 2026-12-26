"""Check CLI imports and transport compatibility for separate data repositories."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from english_pipeline.errors import ValidationError
from english_pipeline.web_review import bundle, bundle_parts, checked_zip, web_reference_files
from tests.english_pipeline import test_web_review as fixtures
from tests.english_pipeline.test_transport_contracts import ASSETS


ROOT = Path(__file__).resolve().parents[2]


class RuntimeImportTests(unittest.TestCase):
    def test_entry_points_load_the_checkout_scripts_before_an_unrelated_package(self):
        with TemporaryDirectory() as td:
            home = Path(td)
            vendor = home / "vendor"
            other = vendor / "scripts"
            other.mkdir(parents=True)
            (other / "__init__.py").write_text("raise AssertionError('unrelated scripts package')\n")
            env = {
                "PYTHONPATH": str(vendor), "HOME": td, "TMPDIR": td,
                "CODEX_HOME": str(home / "codex"),
                "STUDY_BRIDGE_ROOT": str(home / "bridge"),
                "STUDY_STORAGE_MAP_ROOT": str(home / "storage"),
            }
            for script, option in (
                ("capture_current_english.py", "--session-id"),
                ("english_web_workflow.py", "prepare-return"),
                ("verify_gpt56_prompt_stack.py", "--installed-root"),
            ):
                with self.subTest(script=script):
                    result = subprocess.run(
                        [sys.executable, "-B", "-S", str(ROOT / "scripts" / script), "--help"],
                        cwd=home, env=env, text=True, capture_output=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(option, result.stdout)


class LegacyTransportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.WebReviewTests("test_empty_day_does_not_create_fake_zip")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.repo, self.state = self.fixture.repo, self.fixture.state
        self.fixture.capture("legacy-templates")
        folder = self.repo / "schema/web-transport"
        folder.mkdir(parents=True)
        self.guides = {
            "WEB_INSTRUCTIONS.txt": folder / "PROJECT_INSTRUCTIONS.txt",
            "contracts/enhancement-deliverables.md": folder / "ENHANCEMENT_DELIVERABLES.md",
        }
        for path in self.guides.values():
            path.write_bytes(b"Legacy " + path.name.encode() + b"\r\n")

    def test_old_pair_keeps_both_drafts_and_each_project_override_wins(self):
        expected = {member: path.read_bytes() for member, path in self.guides.items()}
        overrides = self.repo / "web-projects/english"
        overrides.mkdir(parents=True)
        for member in (None, *self.guides):
            if member:
                expected[member] = b"Override " + member.encode()
                (overrides / self.guides[member].name).write_bytes(expected[member])
            with self.subTest(override=member):
                result = bundle_parts(self.repo, self.state, snapshot=self.fixture.snapshot)
                part, = result["parts"]
                manifest, files = checked_zip(Path(part["zip_path"]))
                self.assertEqual({key: files[key] for key in expected}, expected)
                self.assertCountEqual(manifest["required_return_files"],
                                      ["personal-summary-draft.json", "vocab-export-draft.json"])
                for name in ("personal-summary", "vocab-export"):
                    self.assertEqual(json.loads(files[name + ".template.json"])["package_ids"], part["package_ids"])

    def test_partial_legacy_or_modern_install_never_creates_a_hold_or_export(self):
        def reject():
            for export in (bundle, bundle_parts):
                with self.assertRaisesRegex(ValidationError, "missing web transport asset"):
                    export(self.repo, self.state, snapshot=self.fixture.snapshot)
                self.assertFalse((self.state / "web-review").exists())
                self.assertEqual(self.fixture.cold_records, [])

        for path in self.guides.values():
            original = path.read_bytes()
            path.unlink()
            reject()
            path.write_bytes(b" \r\n")
            reject()
            path.write_bytes(original)
        for relative in ASSETS.values():
            path = self.repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ROOT / relative).read_bytes())
            with self.subTest(partial=relative):
                reject()
            path.unlink()

    def test_complete_modern_install_uses_generated_references_over_legacy_templates(self):
        for relative in ASSETS.values():
            path = self.repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ROOT / relative).read_bytes())
        files = web_reference_files(self.repo, self.state)
        for member in self.guides:
            self.assertIn("reference_version", json.loads(files[member]))
