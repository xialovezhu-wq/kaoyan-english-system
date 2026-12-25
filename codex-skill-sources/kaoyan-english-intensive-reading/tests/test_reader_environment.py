"""Exercise reader startup and recovery in fresh interpreters outside the checkout."""
import itertools
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


def _probe():
    scratch = Path(os.environ["TMPDIR"])
    cwd = Path.cwd()
    original_env = dict(os.environ)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    original_path = sys.path.copy()
    check = unittest.TestCase()
    accesses = []

    def guard(event, args):
        if event.startswith("socket."):
            accesses.append(event)
            raise AssertionError("Reader startup must be offline")
        if event == "open" and isinstance(args[0], (str, bytes)):
            path = Path(os.fsdecode(args[0]))
            if path.is_relative_to(scratch.parent) and not path.is_relative_to(scratch):
                accesses.append(path.name)
                raise AssertionError(f"Accessed an ambient file: {path.name}")

    sys.addaudithook(guard)
    import test_contracts  # Exercise cold import before any fixture is installed.
    from test_compact_diagram import CompactDiagramTests, diagram

    class Interrupted(Exception):
        pass

    class Session(CompactDiagramTests):
        def setUp(self):
            super().setUp()
            if stage == "setup":
                raise Interrupted

        def runTest(self):
            repo = diagram.project_root()
            self.assertTrue(repo.is_relative_to(scratch))
            self.assertNotIn("ambient bundle", diagram.shared_a2ui_bundle())
            self.assertTrue(Path.home().is_relative_to(scratch))
            self.assertTrue(Path(os.environ["CODEX_HOME"]).is_relative_to(scratch))
            for key in ("KAOYAN_ENGLISH_PROJECT_ROOT", "KAOYAN_ENGLISH_ROOT"):
                self.assertEqual(Path(os.environ[key]), repo)
            if stage == "active":
                raise Interrupted

    for stage in ("setup", "active", "restart"):
        result = unittest.TestResult()
        with patch.object(result, "addError", wraps=result.addError) as report:
            Session().run(result)
        expected = [] if stage == "restart" else [Interrupted]
        check.assertEqual(accesses, [])
        check.assertEqual(result.testsRun, 1)
        check.assertEqual(result.skipped + result.failures, [])
        check.assertEqual([call.args[1][0] for call in report.call_args_list], expected, result.errors)
        check.assertEqual(dict(os.environ), original_env)
        check.assertEqual(sys.path, original_path)
        check.assertEqual(Path.cwd(), cwd)
        check.assertEqual(list(scratch.iterdir()), [])
        print(stage)


def _decoy(repo):
    for name in ("scripts/english_learning_pipeline.py", "english_pipeline/constants.py", "bank/master_bank.csv"):
        marker = repo / name
        marker.parent.mkdir(parents=True)
        data = "id,item\n1,ambient\n" if marker.suffix == ".csv" else "# synthetic marker\n"
        marker.write_text(data, encoding="utf-8")
    return repo


class ReaderEnvironmentTests(unittest.TestCase):
    def test_startup_and_recovery_ignore_ambient_repositories(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            empty = base / "empty home"
            detached = base / "detached"
            populated = base / "home with data"
            native = _decoy(populated / "Documents/kaoyan-english")
            nested = _decoy(base / "other checkout") / "work"
            for folder in (empty, detached, nested):
                folder.mkdir()
            bundle = populated / ".codex/skills/_shared/visual-explanations/a2ui.bundle.js"
            bundle.parent.mkdir(parents=True)
            bundle.write_text("ambient bundle", encoding="utf-8")
            primary = "KAOYAN_ENGLISH_PROJECT_ROOT"
            legacy = "KAOYAN_ENGLISH_ROOT"
            overrides = {
                "unset": {},
                "missing primary": {primary: str(base / "missing"), legacy: str(native)},
                "invalid legacy": {legacy: str(detached)},
                "populated": {primary: str(native), legacy: str(nested.parent)},
            }
            for home, cwd, mode in itertools.product((empty, populated), (detached, nested), overrides):
                with self.subTest(home=home.name, cwd=cwd.name, roots=mode):
                    env = {"HOME": str(home), "CODEX_HOME": str(home / ".codex"),
                           "TMPDIR": tempfile.mkdtemp(dir=base), **overrides[mode]}
                    result = subprocess.run(
                        [sys.executable, "-I", "-B", "-S", "-c",
                         "import runpy, sys; runpy.run_path(sys.argv[1])['_probe']()", str(Path(__file__).resolve())],
                        cwd=cwd, env=env, text=True, capture_output=True, timeout=20,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), ["setup", "active", "restart"])


if __name__ == "__main__":
    unittest.main()
