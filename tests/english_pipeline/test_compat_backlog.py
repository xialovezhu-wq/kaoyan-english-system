"""Resume an interrupted synthetic archive without widening a later selection."""
from pathlib import Path
import unittest
from unittest.mock import patch

from english_pipeline import archive, backlog, writer
from english_pipeline.util import load_json
from tests.english_pipeline import test_backlog_scope_contract as fixtures
from tests.english_pipeline.test_properties_formal_receipts import snapshot


class PartialCleanupScopeTests(unittest.TestCase):
    def setUp(self):
        case = fixtures.BacklogScopeContract()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.case = case
        self.state, self.repo = case.state, case.repo
        self.contract = case.fx._volume_contract()
        self.done, self.pending = sorted(
            case.fx._package(key, fixtures.DAY)["package_id"] for key in ("primary", "sibling"))
        self.original = case.plan()

    def run_plan(self, selection, *, apply=True, **kwargs):
        path, plan = selection
        return backlog.execute_backlog_plan(
            self.state, self.repo, plan_path=path, apply=apply, authorization=plan["plan_id"],
            archive_contract=self.contract, **kwargs)

    def interrupt(self, *, legacy=False):
        cleanup, save = archive._cleanup_local_package, writer.atomic_write_json

        def stop_after_one(*args, **kwargs):
            if kwargs["package_result"]["package_id"] == self.pending:
                raise archive.SimulatedArchiveFailure("fixture interruption")
            return cleanup(*args, **kwargs)

        def save_receipt(path, document):
            # Reproduce an older receipt before its transaction and journal are sealed.
            if legacy and document.get("schema_version") == "english_apply_receipt_v1" and document["mode"] == "apply":
                document["authorization"].pop("origin", None)
            return save(path, document)

        with (patch.object(archive, "_cleanup_local_package", side_effect=stop_after_one),
              patch.object(writer, "atomic_write_json", side_effect=save_receipt)):
            result = self.run_plan(self.original, actions_provider=self.case.fx._actions_provider(set()))
        day, = result["day_results"]
        self.assertIn("fixture interruption", str(day["errors"]))
        self.assertEqual(len(result["apply_invocations"]), 1)
        self.receipt_path = Path(day["writer_receipt_path"])
        self.consumed = backlog._trusted_consumed_pointer(self.state, fixtures.DAY, self.done)
        self.assertIsNotNone(self.consumed)
        plan = self.case.plan()
        self.assertEqual([r["package_id"] for r in plan[1]["packages"]], [self.pending])
        return plan

    def blocked(self, selection):
        before = snapshot(self.case.fx.root)
        with (patch.object(backlog, "_ensure_support_refresh") as refresh,
              patch.object(backlog, "archive_committed_batch") as publish,
              patch.object(backlog, "apply_nightly") as writer):
            for apply in (False, True):
                result = self.run_plan(selection, apply=apply)
                day, = result["day_results"]
                self.assertEqual(day["would_resume"], [])
                self.assertTrue(day["errors"][0].startswith("resume_scope_failed:"))
                self.assertEqual(result["status"], "PARTIAL")
            refresh.assert_not_called()
            publish.assert_not_called()
            writer.assert_not_called()
        self.assertEqual(snapshot(self.case.fx.root), before)
        return day["errors"][0]

    def test_legacy_writer_without_origin_returns_review_path_and_original_plan_still_works(self):
        later = self.interrupt(legacy=True)
        self.assertNotIn("origin", load_json(self.receipt_path)["authorization"])
        error = self.blocked(later)
        self.assertIn(str(self.original[0]), error)
        result = self.run_plan(self.original)
        self.assertEqual(result["status"], "COMPLETE", result["day_results"])
        self.assertEqual(result["apply_invocations"], [])
