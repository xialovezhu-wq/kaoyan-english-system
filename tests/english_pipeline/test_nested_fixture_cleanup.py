import importlib
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from english_pipeline import cold_storage
class NestedFixtureCleanupTests(unittest.TestCase):
    def test_setup_failure_restores_the_callers_patches(self):
        direct = importlib.import_module("tests.english_pipeline.test_direct_packages")
        nested = direct.DirectConversationPackageTests
        original = nested.setUp
        cases = (
            ("FormalModelReviewTests", "tests.english_pipeline.test_formal_model_review",
             "test_empty_batch_does_not_call_either_provider", lambda case: case.setUp()),
            ("MemoryLifecycleTests", "tests.english_pipeline.test_memory_lifecycle",
             "writer_fixture", lambda case: (case.setUp(), case.writer_fixture())),
            ("ReadingReviewTests", "tests.english_pipeline.test_reading_review",
             "test_original_diagram_and_byte_spans", lambda case: case.setUp()),
            ("WritingSessionTests", "tests.english_pipeline.test_writing_session_memory",
             "test_paginated_codex_source_keeps_only_the_active_prefix", lambda case: case.setUp()),
        )
        for stage in (0, 1, 2):
            for outcome in ("error", "skip", "normal"):
                for outer_substitute in (False, True):
                    for label, module_name, method_name, invoke in cases:
                        with self.subTest(stage=stage, outcome=outcome,
                                          outer_substitute=outer_substitute, entry=label), ExitStack() as guard:
                            module = importlib.import_module(module_name)
                            case = getattr(module, label)(method_name)
                            outer_value = object() if outer_substitute else None
                            if outer_substitute:
                                guard.enter_context(patch.object(cold_storage, "_central", outer_value))
                            before = cold_storage.COLD_ROOT, cold_storage._central

                            def interrupt(fixture):
                                original(fixture)
                                fixture.doCleanups()
                                for target in ("COLD_ROOT", "_central")[:stage]:
                                    value = (fixture.root / "synthetic-cold") if target == "COLD_ROOT" else object()
                                    patcher = patch.object(cold_storage, target, value)
                                    patcher.start()
                                    fixture.addCleanup(patcher.stop)
                                guard.callback(fixture.doCleanups)
                                guard.callback(fixture.tearDown)
                                if outcome == "error":
                                    raise OSError("interrupted nested setup")
                                if outcome == "skip":
                                    raise unittest.SkipTest("interrupted nested setup")

                            with patch.object(nested, "setUp", interrupt):
                                if outcome == "normal":
                                    invoke(case)
                                    case.doCleanups()
                                else:
                                    result = case.run()
                                    if outcome == "error":
                                        self.assertEqual(len(result.errors), 1)
                                        self.assertEqual(result.skipped, [])
                                        self.assertIn("OSError: interrupted nested setup", result.errors[0][1])
                                    else:
                                        self.assertEqual(result.errors, [])
                                        self.assertEqual(len(result.skipped), 1)
                            self.assertIs(cold_storage.COLD_ROOT, before[0])
                            self.assertIs(cold_storage._central, outer_value if outer_substitute else before[1])
