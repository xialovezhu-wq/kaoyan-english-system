"""Check plan scope, authorization and refresh reports against temporary evidence."""

import os
import socket
import unittest
from pathlib import Path
from unittest.mock import patch

from english_pipeline import backlog
from english_pipeline.errors import IdempotencyConflict, ValidationError
from english_pipeline.util import atomic_write_json, file_sha256, load_json, object_sha256
from tests.english_pipeline import test_backlog_gate as fixtures
from tests.english_pipeline.cold_fixture import install_cold_fixture


OLD = "2026-08-24"
DAY = "2026-08-25"
FUTURE = "2026-08-26"


class BacklogScopeContract(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.BacklogGateTests()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.fx.root)}, clear=True))
        for owner, name in ((socket.socket, "connect"), (socket, "getaddrinfo")):
            self.enterContext(patch.object(owner, name, side_effect=AssertionError("offline fixture")))
        install_cold_fixture(self, self.fx.root)
        self.state, self.repo = self.fx.state, self.fx.repo

    def tree(self):
        return {path.relative_to(self.fx.root): file_sha256(path) if path.is_file() else None
                for path in self.fx.root.rglob("*")}

    def plan(self, **options):
        return backlog.build_backlog_plan(self.state, self.repo, cutoff_date=DAY, **options)

    def execute(self, path, plan, *, apply=False, **options):
        return backlog.execute_backlog_plan(
            self.state, self.repo, plan_path=path, apply=apply,
            authorization=plan["plan_id"], archive=False, **options,
        )

    def test_only_today_intersects_subset_before_worklist_preview_and_freeze(self):
        old = self.fx._package("old", OLD)["package_id"]
        today = self.fx._package("selected", DAY)["package_id"]
        self.fx._package("other", DAY)
        future = self.fx._package("future", FUTURE)["package_id"]
        missing_old = "EN-PKG-20260823-FFFFFFFFFFFFFFFF"
        options = dict(only_today=True, package_ids=[old, missing_old, today, future])
        before = self.tree()
        path, preview = self.plan(**options, persist=False, local_authoring=True)
        self.assertIsNone(path)
        self.assertEqual(before, self.tree())
        path, plan = self.plan(**options, local_authoring=True)
        self.assertEqual(plan["plan_id"], preview["plan_id"])
        self.assertEqual(plan["future_excluded"], [{"package_id": future, "study_date": FUTURE}])
        worklist = load_json(self.state / "local-review" / plan["local_review_id"] / "authorization.json")
        for document in (worklist, plan):
            self.assertEqual([row["package_id"] for row in document["packages"]], [today])
        self.assertEqual(plan["daily_batches"], [{
            "study_date": DAY, "package_ids": [today], "package_statuses": {today: "pending"},
        }])
        before = self.tree()
        with patch.object(backlog, "freeze_nightly") as freeze, patch.object(backlog, "apply_nightly") as writer:
            dry = self.execute(path, plan)
            self.assertEqual(dry["day_results"][0]["would_freeze"], [today])
            self.assertEqual(dry["support_refresh_status"], "NOT_RUN")
            freeze.assert_not_called()
            writer.assert_not_called()
        self.assertEqual(self.tree(), before)
        applied = self.execute(path, plan, apply=True)
        self.assertEqual(applied["day_results"][0]["errors"], ["actions_required"])
        manifest = load_json(Path(applied["day_results"][0]["manifest_path"]))
        self.assertEqual(manifest["package_ids"], [today])
        self.assertEqual(applied["support_refresh_status"], "NOT_RUN")
        self.assertFalse((self.state / "nightly" / OLD).exists())

    def test_out_of_day_missing_and_consumed_ids_keep_empty_intersection_empty(self):
        self.fx._package("other", DAY)
        missing = "EN-PKG-20260824-FFFFFFFFFFFFFFFF"
        consumed = "EN-PKG-20260824-AAAAAAAAAAAAAAAA"
        atomic_write_json(self.state / "archive-pointers" / OLD / f"{consumed}.json", {})
        with patch.object(backlog, "_trusted_consumed_pointer", return_value={"package_sha256": "a" * 64}):
            _, through = self.plan(package_ids=[missing, consumed], persist=False)
            self.assertEqual({p["package_id"]: p["status"] for p in through["packages"]},
                             {missing: "failed", consumed: "already_consumed"})
            path, plan = self.plan(package_ids=[missing, consumed], only_today=True, local_authoring=True)
        self.assertNotIn("local_review_id", plan)
        self.assertEqual((plan["status"], plan["packages"], plan["daily_batches"]), ("NOOP", [], []))
        before = self.tree()
        execution = self.execute(path, plan, apply=True)
        self.assertEqual(execution["status"], "NOOP")
        self.assertEqual(execution["support_refresh_status"], "NOOP_NO_PACKAGES")
        self.assertEqual(self.tree(), before)

    def test_authorized_id_cannot_be_transplanted_to_a_different_valid_plan(self):
        first = self.fx._package("first", DAY)["package_id"]
        second = self.fx._package("second", DAY)["package_id"]
        _, allowed = self.plan(package_ids=[first])
        _, other = self.plan(package_ids=[second])
        forged = self.fx.root / "swapped.json"
        atomic_write_json(forged, {**other, "plan_id": allowed["plan_id"]})
        before = self.tree()
        for apply in (False, True):
            with self.subTest(apply=apply), self.assertRaises(ValidationError):
                self.execute(forged, allowed, apply=apply)
        with self.assertRaises(IdempotencyConflict):
            self.plan(package_ids=[second], output=forged)
        self.assertEqual(before, self.tree())

    def test_old_self_consistent_plan_cannot_replay_an_excluded_day(self):
        old = self.fx._package("old", OLD)["package_id"]
        _, plan = self.plan(package_ids=[old])
        plan["selection"]["only_today"] = True
        digest = object_sha256({k: v for k, v in plan.items()
                                if k not in {"created_at", "plan_id", "plan_canonical_sha256"}})
        plan.update(plan_canonical_sha256=digest, plan_id="EN-BACKLOG-20260825-" + digest[:16].upper())
        path = self.fx.root / "old-plan.json"
        atomic_write_json(path, plan)
        before = self.tree()
        with self.assertRaises(ValidationError):
            self.execute(path, plan, apply=True)
        self.assertEqual(before, self.tree())

    def test_missing_package_appearing_later_requires_a_new_plan(self):
        with patch.object(self.fx, "state", self.fx.root / "other" / "intake"):
            pid = self.fx._package("later", DAY)["package_id"]
        path, plan = self.plan(only_today=True, package_ids=[pid])
        self.assertEqual(plan["packages"][0]["reason"], "exact_subset_package_not_found")
        self.assertEqual(self.fx._package("later", DAY)["package_id"], pid)
        before = self.tree()
        for apply in (False, True):
            execution = self.execute(path, plan, apply=apply)
            self.assertEqual(execution["day_results"][0]["would_freeze"], [])
            self.assertEqual(execution["global_gate"]["failed"][0]["package_id"], pid)
            self.assertEqual(execution["support_refresh_status"], "NOT_RUN")
        self.assertEqual(before, self.tree())
        _, fresh = self.plan(only_today=True, package_ids=[pid], persist=False)
        self.assertNotEqual(fresh["plan_id"], plan["plan_id"])
        self.assertEqual(fresh["packages"][0]["status"], "pending")

    def test_rebound_valid_manifest_cannot_replace_the_authorized_bytes(self):
        original = self.fx._package("changed", DAY)
        path, plan = self.plan()
        root = Path(original["package_path"])
        manifest, receipt = load_json(root / "manifest.json"), load_json(root / "receipt.json")
        atomic_write_json(root / "manifest.json", {**manifest, "extra_provenance": {"revision": 2}})
        receipt["manifest_sha256"] = file_sha256(root / "manifest.json")
        receipt["continuation_token"]["manifest_sha256"] = receipt["manifest_sha256"]
        receipt["token_sha256"] = object_sha256(receipt["continuation_token"])
        atomic_write_json(root / "receipt.json", receipt)
        current = backlog.validate_conversation_package(root)
        self.assertEqual(current["package_canonical_sha256"], original["package_sha256"])
        self.assertNotEqual(receipt["manifest_sha256"], original["manifest_sha256"])
        before = self.tree()
        for apply in (False, True):
            result = self.execute(path, plan, apply=apply)
            self.assertEqual(result["day_results"][0]["would_freeze"], [])
            self.assertEqual(result["global_gate"]["failed"][0]["reason"], "planned_package_binding_changed")
        self.assertEqual(self.tree(), before)

    def test_invalid_preflight_never_claims_a_refresh(self):
        self.fx._package("preflight", DAY)
        path, plan = self.plan()

        def invalid(day, manifest_path, manifest):
            actions = self.fx._actions_provider(set())(day, manifest_path, manifest)
            support = actions.with_name(manifest["batch_id"] + ".support.json")
            atomic_write_json(support, {**load_json(support), "batch_id": "wrong"})
            return actions

        with patch.object(backlog, "refresh_sentence_support") as refresh:
            result = self.execute(path, plan, apply=True, actions_provider=invalid)
            refresh.assert_not_called()
        day, = result["day_results"]
        self.assertTrue(day["errors"][0].startswith("support_preflight_failed:ValidationError:"))
        self.assertIsNone(day["support_refresh_receipt_path"])
        self.assertEqual(result["apply_invocations"], [])
        self.assertEqual(result["support_refresh_status"], "NOT_RUN")

    def test_successful_day_does_not_hide_an_earlier_missing_action_set(self):
        self.fx._package("early", OLD)
        self.fx._package("later", DAY)
        path, plan = self.plan()
        provider = self.fx._actions_provider(set())

        def actions(day, manifest_path, manifest):
            return None if day == OLD else provider(day, manifest_path, manifest)

        result = self.execute(path, plan, apply=True, actions_provider=actions)
        first, second = result["day_results"]
        self.assertEqual(first["errors"], ["actions_required"])
        self.assertEqual(second["support_status"], "PASS")
        self.assertTrue(Path(second["support_refresh_receipt_path"]).is_file())
        self.assertEqual(result["support_refresh_status"], "PENDING")

    def test_batch_failure_does_not_reclassify_a_prior_needs_user_on_the_same_day(self):
        held = self.fx._package("held", DAY)["package_id"]
        path, plan = self.plan()
        initial = self.execute(path, plan, apply=True, actions_provider=self.fx._actions_provider({held}))
        self.assertEqual(initial["global_gate"]["needs_user"][0]["package_id"], held)
        pending = self.fx._package("new", DAY)["package_id"]
        path, plan = self.plan()

        def blocked(*args):
            raise ValueError("missing review")

        result = self.execute(path, plan, apply=True, actions_provider=blocked)
        gate = result["global_gate"]
        self.assertEqual(result["day_results"][0]["would_freeze"], [pending])
        self.assertEqual([row["package_id"] for row in gate["failed"]], [pending])
        self.assertEqual(gate["needs_user"], initial["global_gate"]["needs_user"])
        self.assertEqual(result["support_refresh_status"], "NOT_RUN")

    def test_shared_recovery_is_blocked_in_both_preview_and_apply(self):
        selected = self.fx._package("selected", DAY)["package_id"]
        self.fx._package("sibling", DAY)
        _, manifest = backlog.freeze_nightly(self.state, self.repo, study_date=DAY)
        batch = manifest["batch_id"]
        transaction = self.state / "nightly" / DAY / batch / "transactions" / "synthetic" / "transaction.json"
        atomic_write_json(transaction, {"study_date": DAY, "batch_id": batch, "status": "committed_pending_receipt"})
        path, plan = self.plan(package_ids=[selected])
        self.assertEqual(plan["packages"][0]["status"], "recovery_required")
        before = self.tree()
        with patch.object(backlog, "recover_nightly") as recover:
            for apply in (False, True):
                result = self.execute(path, plan, apply=apply)
                day, = result["day_results"]
                self.assertEqual(day["would_resume"], [])
                self.assertTrue(day["errors"][0].startswith("recovery_scope_failed:"))
            recover.assert_not_called()
        self.assertEqual(before, self.tree())

    def test_shared_closeout_cannot_resume_an_unselected_sibling(self):
        selected = self.fx._package("selected", DAY)["package_id"]
        self.fx._package("sibling", DAY)
        path, plan = self.plan()
        commit = self.execute(path, plan, apply=True, actions_provider=self.fx._actions_provider(set()))
        self.assertEqual(commit["support_refresh_status"], "PASS")
        self.assertEqual(len(commit["global_gate"]["archive_pending"]), 2)
        path, plan = self.plan(package_ids=[selected])
        before = self.tree()
        with patch.object(backlog, "_ensure_support_refresh") as refresh, \
                patch.object(backlog, "archive_committed_batch") as archive:
            dry = self.execute(path, plan)
            self.assertEqual(dry["day_results"][0]["would_resume"], [])
            result = backlog.execute_backlog_plan(self.state, self.repo, plan_path=path, apply=True,
                                                  authorization=plan["plan_id"])
            refresh.assert_not_called()
            archive.assert_not_called()
        self.assertEqual(self.tree(), before)
        self.assertTrue(result["day_results"][0]["errors"][0].startswith("resume_scope_failed:"))
        self.assertEqual(result["support_refresh_status"], "NOT_RUN")
        self.assertEqual(result["global_gate"]["archive_pending"][0]["package_id"], selected)
        self.assertEqual(dry["day_results"][0]["errors"], result["day_results"][0]["errors"])
