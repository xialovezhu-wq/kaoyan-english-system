"""Resume an interrupted synthetic archive without widening a later selection."""
from pathlib import Path
import unittest
from unittest.mock import patch

from english_pipeline import archive, backlog, writer
from english_pipeline.util import atomic_write_json, load_json, object_sha256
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

    def test_automatic_replan_only_finishes_the_remaining_cleanup(self):
        later = self.interrupt()
        # Receipt paths are canonical even if TMPDIR is an alias such as /var.
        root = self.case.fx.root.resolve()
        before = snapshot(root)
        dry = self.run_plan(later, apply=False)
        self.assertEqual(dry["day_results"][0]["would_resume"], [self.pending])
        self.assertEqual(snapshot(root), before)
        with (patch.object(backlog, "apply_nightly") as writer,
              patch.object(archive, "_cleanup_local_package", wraps=archive._cleanup_local_package) as cleanup):
            result = self.run_plan(later)
            self.assertEqual(result["status"], "COMPLETE", result["day_results"])
            self.assertEqual(result["apply_invocations"], [])
            self.assertEqual(result["day_results"][0]["would_resume"], [self.pending])
            self.assertEqual([c.kwargs["package_result"]["package_id"] for c in cleanup.call_args_list],
                             [self.pending])
            writer.assert_not_called()
        after = snapshot(root)
        for path in [self.receipt_path, *(Path(self.consumed[k]) for k in
                     ("pointer_path", "cleanup_receipt_path", "archive_receipt_path", "locator_path"))]:
            self.assertEqual(after[str(path)], before[str(path)])
        self.assertIsNotNone(backlog._trusted_consumed_pointer(self.state, fixtures.DAY, self.pending))

    def test_even_a_consumed_sibling_does_not_expand_an_explicit_subset(self):
        self.interrupt()
        self.blocked(self.case.plan(package_ids=[self.pending]))

    def test_an_automatic_plan_cannot_omit_a_still_pending_sibling(self):
        # Both archive copies are verified, but neither local cleanup has run.
        with patch.object(archive, "_cleanup_local_package", side_effect=archive.SimulatedArchiveFailure("stop")):
            result = self.run_plan(self.original, actions_provider=self.case.fx._actions_provider(set()))
        self.assertIn("archive_failed", str(result["day_results"][0]["errors"]))
        _, later = self.case.plan()
        self.assertEqual(len(later["packages"]), 2)
        later["packages"] = [row for row in later["packages"] if row["package_id"] == self.pending]
        later["daily_batches"] = backlog._daily_batches(later["packages"])
        digest = object_sha256(backlog._plan_core(later))
        later.update(plan_canonical_sha256=digest, plan_id=backlog._backlog_plan_id(fixtures.DAY, digest))
        path = self.case.fx.root / "omission.json"
        atomic_write_json(path, later)
        self.blocked((path, later))

    def test_a_missing_cleanup_proof_cannot_be_inferred_from_the_writer_receipt(self):
        later = self.interrupt()
        Path(self.consumed["cleanup_receipt_path"]).unlink()
        self.blocked(later)

    def test_changed_original_plan_bytes_block_automatic_resume(self):
        later = self.interrupt()
        original, _ = self.original
        original.write_bytes(original.read_bytes() + b"\n")
        self.blocked(later)

    def test_legacy_writer_without_origin_returns_review_path_and_original_plan_still_works(self):
        later = self.interrupt(legacy=True)
        self.assertNotIn("origin", load_json(self.receipt_path)["authorization"])
        error = self.blocked(later)
        self.assertIn(str(self.original[0]), error)
        result = self.run_plan(self.original)
        self.assertEqual(result["status"], "COMPLETE", result["day_results"])
        self.assertEqual(result["apply_invocations"], [])
