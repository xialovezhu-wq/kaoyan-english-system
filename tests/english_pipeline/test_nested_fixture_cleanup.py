import unittest
from contextlib import ExitStack
from unittest.mock import patch

from english_pipeline import cold_storage
from tests.english_pipeline import (
    test_direct_packages as direct,
    test_formal_model_review as formal,
    test_memory_lifecycle as memory,
    test_reading_review as reading,
    test_writing_session_memory as writing,
)


class NestedFixtureCleanupTests(unittest.TestCase):
    def test_setup_failure_restores_the_callers_patches(self):
        nested = direct.DirectConversationPackageTests
        original = nested.setUp
        cases = (
            formal.FormalModelReviewTests("test_empty_batch_does_not_call_either_provider"),
            memory.MemoryLifecycleTests("writer_fixture"),
            reading.ReadingReviewTests("test_original_diagram_and_byte_spans"),
            writing.WritingSessionTests("test_paginated_codex_source_keeps_only_the_active_prefix"),
        )
        for case in cases:
            with self.subTest(entry=type(case).__name__), ExitStack() as guard:
                # Restore the synthetic fixture even when the code under test leaks its patches.
                def interrupt(fixture):
                    guard.callback(fixture.doCleanups)
                    original(fixture)
                    guard.callback(fixture.tearDown)
                    raise RuntimeError("interrupted nested setup")

                before = cold_storage.COLD_ROOT, cold_storage._central
                with patch.object(nested, "setUp", interrupt):
                    outcome = case.run()
                self.assertEqual(len(outcome.errors), 1)
                self.assertIn("RuntimeError: interrupted nested setup", outcome.errors[0][1])
                self.assertIs(cold_storage.COLD_ROOT, before[0])
                self.assertIs(cold_storage._central, before[1])
