"""Check public test discovery and execution without invoking the whole runner recursively."""
import io
from contextlib import redirect_stderr
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from tests import run_public as runner


class CheckedCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        for name in runner.PUBLIC_DIRS:
            (self.root / name).mkdir()
        (self.root / ".gitignore").write_text("/private/\n")
        self.timeline = self.root / "assets/english/tense_timeline.html"
        self.timeline.parent.mkdir()
        self.timeline.write_text("synthetic timeline")
        self.module = self.root / "english_pipeline/example.py"
        self.module.write_text("value = 1\n")

    def test_cache_is_fresh_and_discarded_after_every_run(self):
        cache = self.module.parent / "__pycache__"
        cache.mkdir()
        (cache / "stale.pyc").write_bytes(b"do not copy")
        (self.root / "bank").mkdir()
        before = dict(runner.public_files(self.root))
        for _ in range(2):
            with runner.checked_checkout(self.root) as copy:
                self.assertFalse((copy / "bank").exists())
                self.assertEqual(dict(runner.public_files(copy)), before)
                bytecode, = copy.rglob("*.pyc")
                self.assertTrue(bytecode.name.startswith("example."))
                self.assertEqual(int.from_bytes(bytecode.read_bytes()[4:8], "little"), 3)
            self.assertFalse(copy.exists())
        self.assertEqual(list(cache.iterdir()), [cache / "stale.pyc"])
        self.assertEqual(dict(runner.public_files(self.root)), before)

    def test_only_published_assets_enter_the_isolated_cache(self):
        other = self.timeline.with_name("ignored-local-asset.txt")
        other.write_text("local only")
        with runner.checked_checkout(self.root) as copy:
            self.assertEqual((copy / ".gitignore").read_bytes(), (self.root / ".gitignore").read_bytes())
            self.assertFalse((copy / other.relative_to(self.root)).exists())
            self.assertEqual((copy / self.timeline.relative_to(self.root)).read_bytes(), self.timeline.read_bytes())
        self.timeline.unlink()
        self.timeline.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "Linked public"):
            list(runner.public_files(self.root))

    def test_changed_source_or_copy_fails_and_cleans_up(self):
        for original in (False, True):
            with self.assertRaisesRegex(ValueError, "inputs changed"):
                with runner.checked_checkout(self.root) as copy:
                    file = self.module if original else copy / self.module.relative_to(self.root)
                    file.write_text("value = 2\n")
            self.assertFalse(copy.exists())
        with self.assertRaisesRegex(RuntimeError, "fixture failure"):
            with runner.checked_checkout(self.root) as copy:
                raise RuntimeError("fixture failure")
        self.assertFalse(copy.exists())

    def test_symlink_is_rejected_before_running_the_copy(self):
        (self.root / "tests/link.py").symlink_to(self.module)
        with self.assertRaisesRegex(ValueError, "Linked public input"):
            with runner.checked_checkout(self.root):
                self.fail("A linked file reached execution")


class PublicRunnerTests(unittest.TestCase):
    def test_coverage_requires_distinct_nonempty_matching_ids(self):
        def report(executed, discovered="abc"):
            return {"discovered": list(discovered), "executed": list(executed)}

        runner.verify_coverage([report("ac"), report("b")])
        for reports in ([], [report("", "")], [report("abc"), report("")],
                        [report("aa", "aa")], [report("ab"), report("b")],
                        [report("ab")], [report("ab"), report("c", "bac")]):
            with self.subTest(reports=reports), self.assertRaises(ValueError):
                runner.verify_coverage(reports)

    def test_actions_checks_the_index_but_an_unpacked_source_archive_need_not_have_git(self):
        with TemporaryDirectory() as td, patch.object(runner, "ROOT", Path(td)), patch.dict(
            runner.os.environ, {"GITHUB_ACTIONS": "false"}
        ):
            self.assertNotIn("--tracked", runner.instruction_command())
            with patch.dict(runner.os.environ, {"GITHUB_ACTIONS": "true"}):
                self.assertIn("--tracked", runner.instruction_command())
            Path(td, ".git").write_text("gitdir: associated-worktree")
            self.assertIn("--tracked", runner.instruction_command())

    def test_checked_cache_checks_original_instruction_paths(self):
        roots = {}

        def fake(job, base):
            name = job[0]
            roots[name] = base
            return name, ({"discovered": ["unit"], "executed": ["unit"]} if name in runner.SUITES else None)

        with TemporaryDirectory() as copy, patch.object(runner, "launch", side_effect=fake), redirect_stderr(io.StringIO()):
            runner.run_suites(1, Path(copy))
            self.assertEqual(roots["instructions"], runner.ROOT)
            for name in runner.SUITES:
                self.assertEqual(roots[name], Path(copy))

    def test_split_preserves_order_and_respects_shared_fixtures(self):
        module = ModuleType("test_writing_session_memory")
        self.enterContext(patch.dict(sys.modules, {module.__name__: module}))

        class Writing(unittest.TestCase):
            __module__ = module.__name__

            def test_writer_recovery_and_independent_new_reader(self):
                pass

            def test_other(self):
                pass

        cases = [Writing("test_other"), Writing("test_writer_recovery_and_independent_new_reader"), Writing()]
        self.assertEqual([s for s in runner.partition(cases, 4) if s], [[cases[1]], [cases[0], cases[2]]])
        for owner, hook in ((Writing, "setUpClass"), (module, "tearDownModule")):
            with patch.object(owner, hook, create=True):
                self.assertEqual([s for s in runner.partition(cases, 4) if s], [cases])
                self.assertEqual([s for s in runner.partition(cases, 4, checked_cache=True,
                                                              reader_startup=True) if s], [cases])

        for size in (4, 20):
            modules = [type("Example", (unittest.TestCase,), {"__module__": f"example_{i}"})()
                       for i in range(size)]
            for count in (1, 2, 4):
                for cached in (False, True):
                    with self.subTest(size=size, workers=count, cached=cached):
                        plain = runner.partition(modules, count, checked_cache=cached)
                        reserved = runner.partition(modules, count, checked_cache=cached, reader_startup=True)
                        self.assertTrue(all(reserved))
                        self.assertCountEqual([t for shard in reserved for t in shard], modules)
                        if cached and count == 4 and size > count:
                            self.assertLess(min(map(len, reserved)), min(map(len, plain)))
                        else:
                            self.assertEqual(reserved, plain)

    def test_worker_rejects_failures_unknown_skips_and_empty_discovery(self):
        def skipped():
            raise unittest.SkipTest(runner.BRIDGE_SKIP[1])

        def failed():
            self.fail("intentional failure")

        self.enterContext(patch.object(sys, "path", sys.path.copy()))
        for functions in ([], [skipped], [failed]):
            suite = unittest.TestSuite(unittest.FunctionTestCase(f) for f in functions)
            with self.subTest(functions=functions), redirect_stderr(io.StringIO()), \
                    patch.object(unittest.TestLoader, "discover", return_value=suite), self.assertRaises(SystemExit):
                runner.run_shard("pipeline", 0, 1, Mock())
