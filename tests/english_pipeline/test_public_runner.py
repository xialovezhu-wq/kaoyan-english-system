"""Check public test discovery and execution without invoking the whole runner recursively."""
import io
from contextlib import redirect_stderr
import sys
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from tests import run_public as runner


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
