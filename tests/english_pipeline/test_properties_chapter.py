"""Check the two chapter readers that borrow a nested package fixture."""
from contextlib import ExitStack
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import cold_storage
from tests.english_pipeline import cold_fixture, test_followup_chapters as chapters


class ChapterFixtureProperties(unittest.TestCase):
    def test_each_setup_interruption_restores_the_caller_before_retry(self):
        install = cold_fixture.install_cold_fixture
        install(self, Path(self.enterContext(TemporaryDirectory())))
        central = cold_storage._central
        interruptions = list(product((1, 2), (RuntimeError, unittest.SkipTest)))
        for method in (
            "test_inventory_scans_each_message_once_per_heading_mode",
            "test_project_still_uses_learner_offsets_and_excludes_assets_and_restricted_text",
        ):
            case = chapters.FollowupChaptersTests(method)
            # Reuse the same case for a normal run after all four interruptions.
            for stop, fault in [*interruptions, (None, None)]:
                with self.subTest(method=method, stop=stop, fault=fault), ExitStack() as guard:
                    active = []

                    def interrupted(child, root):
                        # This fallback runs after the assertions, even on a regression.
                        guard.callback(child.temporary.cleanup)
                        guard.callback(child.doCleanups)
                        register = child.addCleanup

                        def after_registration(*args, **kwargs):
                            register(*args, **kwargs)
                            active.append(sum((cold_storage.COLD_ROOT is not self.cold_root,
                                               cold_storage._central is not central)))
                            if len(active) == stop:
                                raise fault("interrupted fixture installation")

                        with patch.object(child, "addCleanup", after_registration):
                            install(child, root)

                    with patch.object(cold_fixture, "install_cold_fixture", interrupted):
                        result = case.run()
                    self.assertEqual(result.testsRun, 1)
                    self.assertEqual(active, [1, 2][:stop])
                    self.assertFalse(result.failures)
                    self.assertEqual(len(result.errors), int(fault is RuntimeError))
                    self.assertEqual(len(result.skipped), int(fault is unittest.SkipTest))
                    self.assertIs(cold_storage.COLD_ROOT, self.cold_root)
                    self.assertIs(cold_storage._central, central)
                    self.assertIs(cold_storage._central(), self.cold_api)
