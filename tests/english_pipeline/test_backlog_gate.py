from __future__ import annotations

import json
import contextlib
import io
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from english_pipeline import backlog
from english_pipeline.archive import (
    SimulatedArchiveFailure,
    VolumeContract,
    archive_committed_batch,
)
from english_pipeline.backlog import (
    LEGACY_EVIDENCE_SCHEMA_VERSION,
    audit_legacy_capture_events,
    build_backlog_plan,
    execute_backlog_plan,
    load_legacy_event_retirements,
    preview_legacy_event_retirement,
    retire_legacy_capture_events,
    shanghai_current_date,
    write_backlog_gate,
)
from english_pipeline.constants import MASTERED_HEADER, MASTER_HEADER
from english_pipeline.cli import main as cli_main
from english_pipeline.errors import (
    AuthorizationError,
    IdempotencyConflict,
    ValidationError,
)
from english_pipeline.nightly import freeze_nightly
from english_pipeline.packages import create_conversation_package
from english_pipeline.sentence_support import (
    current_index_sha256,
    preflight_sentence_support,
)
from english_pipeline.util import (
    atomic_write_json,
    file_sha256,
    load_json,
    object_sha256,
    sentence_sha256,
    utc_now,
)
from english_pipeline.writer import SimulatedWriterCrash, apply_nightly


class BacklogGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.state = self.repo / "intake"
        bank = self.repo / "bank"
        bank.mkdir(parents=True)
        (bank / "master_bank.csv").write_text(
            ",".join(MASTER_HEADER) + "\n", encoding="utf-8"
        )
        (bank / "mastered_items.csv").write_text(
            ",".join(MASTERED_HEADER) + "\n", encoding="utf-8"
        )
        (bank / "sentence_patterns.md").write_text(
            "# Sentence Patterns\n", encoding="utf-8"
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _package(self, key: str, study_date: str) -> dict:
        _, receipt = create_conversation_package(
            self.state,
            {
                "idempotency_key": key,
                "segment_key": key,
                "thread_ref": f"thread:{key}",
                "occurred_at": f"{study_date}T09:00:00+08:00",
                "source": {
                    "source_id": f"RAW-{key}",
                    "source_hash": "a" * 64,
                    "source_kind": "article",
                    "answer_exposure": "answer_free",
                    "sentence_id": "S01",
                    "source_sentence": f"Source sentence {key}.",
                },
                "conversation": [
                    {"role": "user", "content": f"user {key}"},
                    {"role": "assistant", "content": f"assistant {key}"},
                ],
            },
        )
        return receipt

    def _volume_contract(self) -> VolumeContract:
        archive_root = self.root / "T9-Data"
        sentinel = archive_root / "00_迁移管理" / "状态" / "volume-sentinel.json"
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel_payload = {
            "volume_name": "TEST-T9",
            "volume_uuid": "TEST-UUID",
            "expected_mount_point": str(archive_root),
            "stop_if_mount_suffix_exists": str(self.root / "T9-Data 1"),
        }
        atomic_write_json(sentinel, sentinel_payload)
        return VolumeContract(
            archive_root=archive_root,
            sentinel_sha256=file_sha256(sentinel),
            volume_name="TEST-T9",
            volume_uuid="TEST-UUID",
            rejected_mount_path=self.root / "T9-Data 1",
        )

    def _actions_provider(self, needs_user_ids: set[str]):
        action_root = self.root / "actions"

        def provider(study_date: str, manifest_path: Path, manifest: dict) -> Path:
            actions = []
            unresolved = []
            for package in manifest["package_documents"]:
                ref = {
                    "package_id": package["package_id"],
                    "package_sha256": package["package_sha256"],
                    "pointer": "conversation.json#/messages/0",
                    "kind": "user_message",
                }
                if package["package_id"] in needs_user_ids:
                    unresolved.append(
                        {
                            "action_id": f"NEEDS-{package['package_id']}",
                            "status": "needs_user",
                            "reason": "fixture ambiguity",
                            "evidence_refs": [ref],
                            "target": "master_bank",
                            "item": package["package_id"],
                        }
                    )
                else:
                    actions.append(
                        {
                            "action_id": f"SKIP-{package['package_id']}",
                            "action_type": "skip_duplicate",
                            "reason": "fixture already current",
                            "evidence_refs": [ref],
                            "target": "master_bank",
                            "item": package["package_id"],
                        }
                    )
            document = {
                "schema_version": "english_sol_actions_v2",
                "action_set_id": f"ACTIONS-{manifest['batch_id']}",
                "batch_id": manifest["batch_id"],
                "batch_manifest_sha256": file_sha256(manifest_path),
                "created_at": utc_now(),
                "producer": {
                    "role": "sol_nightly_reviewer",
                    "model": "test",
                    "prompt_version": "backlog-gate-test",
                },
                "formal_write_count": 0,
                "formal_writeback": "none",
                "actions": actions,
                "unresolved": unresolved,
            }
            path = action_root / f"{manifest['batch_id']}.actions.json"
            atomic_write_json(path, document)
            support_records = []
            for package in manifest["package_documents"]:
                if package["package_id"] in needs_user_ids:
                    continue
                source = load_json(Path(package["path"]) / "source.json")["identity"]
                support_records.append(
                    {
                        "package_id": package["package_id"],
                        "package_sha256": package["package_sha256"],
                        "record_kind": "sentence",
                        "source_identity": {
                            "source_id": source["source_id"],
                            "source_hash": source["source_hash"],
                            "segment_type": "sentence",
                            "segment_id": source["sentence_id"],
                            "sentence_id": source["sentence_id"],
                            "paragraph_id": source.get("paragraph_id"),
                            "question_id": source.get("question_id"),
                            "knowledge_point_id": source.get("knowledge_point_id"),
                            "source_kind": source.get("source_kind", "article"),
                            "answer_exposure": source.get("answer_exposure", "unknown"),
                            "source_sentence": source["source_sentence"],
                            "sentence_sha256": sentence_sha256(source["source_sentence"]),
                        },
                        "evidence_refs": [
                            {
                                "package_id": package["package_id"],
                                "package_sha256": package["package_sha256"],
                                "pointer": "conversation.json#/messages/0",
                                "kind": "user_message",
                            }
                        ],
                        "paragraph_context": {
                            "text": None,
                            "locator": None,
                            "evidence_ref_indexes": [],
                        },
                        "history_episodes": [
                            {
                                "state": "guided",
                                "summary": "fixture package completed formal curation",
                                "observed_date": study_date,
                                "evidence_ref_indexes": [0],
                            }
                        ],
                        "teaching_cues": {
                            "correct_observations": [],
                            "first_breaks": [],
                            "structure_cues": [],
                            "meaning_constraints": [],
                            "effective_explanations": [],
                            "next_read_actions": [],
                        },
                        "vocabulary_candidates": [],
                    }
                )
            support = {
                "schema_version": "english_sentence_support_proposal_v1",
                "proposal_id": f"SUPPORT-{manifest['batch_id']}",
                "batch_id": manifest["batch_id"],
                "batch_manifest_sha256": file_sha256(manifest_path),
                "action_set_id": document["action_set_id"],
                "expected_index_sha256": current_index_sha256(self.state),
                "created_at": utc_now(),
                "producer": document["producer"],
                "records": support_records,
                "formal_write_count": 0,
                "background_processing": "none",
            }
            atomic_write_json(
                action_root / f"{manifest['batch_id']}.support.json",
                support,
            )
            return path

        return provider

    def _state_tree_hash(self) -> str:
        return object_sha256(
            {
                path.relative_to(self.state).as_posix(): file_sha256(path)
                for path in sorted(self.state.rglob("*"))
                if path.is_file()
            }
        )

    def _preview_fixture(self, count=8):
        docs = sorted((self._package(f"preview-{i}", "2026-08-25") for i in range(count)),
                      key=lambda item: item["package_id"])
        folder = self.state / "receipts/nightly/2026-08-25"
        for number in range(10):
            atomic_write_json(folder / f"dry-{number}.json", {"mode": "dry_run", "package_ids": []})
        return docs, folder

    def _plan_cli(self, *flags, command="plan-local-intake", persist=False, error=False, state=None):
        state = self.state if state is None else state
        args = [command, "--repo-root", str(self.repo), "--state-dir", str(state),
                "--cutoff-date", "2026-08-27", *flags]
        if not persist:
            args.append("--no-persist")
        out, err = io.StringIO(), io.StringIO()
        opens = []
        original = Path.open
        receipts = (state / "receipts/nightly").resolve()

        def record(path, *args, **kwargs):
            parent = path.parent.parent
            if parent.name == receipts.name and parent.resolve() == receipts:
                opens.append(receipts / path.parent.name / path.name)
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", record), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(args)
        if error:
            self.assertEqual((code, out.getvalue()), (2, ""))
            self.assertEqual(json.loads(err.getvalue())["error_type"], "ValidationError")
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        plan = json.loads(out.getvalue())
        plan.pop("created_at")
        return plan, opens

    def test_receipt_hints_are_local_to_one_read_only_cli_preview(self):
        docs, folder = self._preview_fixture()
        before = self._state_tree_hash()
        original, full_reads = self._plan_cli(command="plan-backlog")
        expected = sorted(folder.resolve().glob("*.json"))
        self.assertTrue(expected)
        self.assertEqual(set(full_reads), set(expected))
        direct = self.state.resolve()
        # Keep a different spelling even on machines where the temp root has no symlink.
        alias = direct / ".." / direct.name
        self.assertNotEqual(direct, alias)
        self.assertTrue(direct.samefile(alias))
        for state in (direct, alias):
            with self.subTest(state=state):
                preview, reads = self._plan_cli(state=state)
                self.assertEqual(preview, original)
                self.assertEqual(set(reads), set(expected))
                self.assertLess(len(reads), len(full_reads))
                self.assertEqual(self._state_tree_hash(), before)
                _, subset_reads = self._plan_cli("--package-id", docs[-1]["package_id"], state=state)
                self.assertEqual(subset_reads, expected)
        with patch.object(backlog, "_ReceiptPreview", side_effect=AssertionError("preview only")):
            stored, stored_reads = self._plan_cli(persist=True)
            self.assertEqual(stored["plan_id"], original["plan_id"])
            self.assertEqual(stored_reads, full_reads)
            self._plan_cli(command="plan-backlog")
            build_backlog_plan(self.state, self.repo, persist=False, local_authoring=True)
            self._plan_cli("--local-review-id", "invalid", error=True)

    def test_preview_skips_index_when_a_full_recheck_cannot_save_reads(self):
        docs, _ = self._preview_fixture(count=5)
        with patch.object(backlog._ReceiptPreview, "documents", side_effect=AssertionError("use full scan")):
            self.assertEqual(self._plan_cli(), self._plan_cli(command="plan-backlog"))
            self._package("sixth", "2026-08-25")
            flags = [arg for doc in docs for arg in ("--package-id", doc["package_id"])]
            self.assertEqual(self._plan_cli(*flags), self._plan_cli(*flags, command="plan-backlog"))
        native, original_reads = self._plan_cli(command="plan-backlog")
        preview, reads = self._plan_cli()
        self.assertEqual(preview, native)
        self.assertTrue(reads)
        self.assertLess(len(reads), len(original_reads))

    def test_preview_does_not_open_receipts_for_damaged_or_recovering_packages(self):
        docs, _ = self._preview_fixture()
        for doc in docs[:4]:
            (Path(doc["package_path"]) / "source.json").write_text("{}")
        day = self.state / "nightly/2026-08-25"
        batch = "EN-BATCH-20260825-ABCDEFABCDEF"
        atomic_write_json(day / (batch + ".manifest.json"), {
            "schema_version": "english_nightly_manifest_v2", "package_ids": [d["package_id"] for d in docs[4:]]})
        atomic_write_json(day / batch / "transactions/fixture/transaction.json", {
            "batch_id": batch, "study_date": day.name, "status": "prepared"})
        plan, reads = self._plan_cli()
        self.assertEqual(reads, [])
        self.assertEqual([row["status"] for row in plan["packages"]], ["failed"] * 4 + ["recovery_required"] * 4)

    def test_preview_falls_back_in_receipt_order_for_dense_malformed_and_bounded_inputs(self):
        docs, folder = self._preview_fixture()
        for path in folder.glob("*.json"):
            atomic_write_json(path, {"package_ids": [d["package_id"] for d in docs]})
        self.assertEqual(self._plan_cli(), self._plan_cli(command="plan-backlog"))
        for path in folder.glob("*.json"):
            atomic_write_json(path, {"package_ids": [docs[0]["package_id"]]})
        for attr, limit in (("MAX_PATHS", 9), ("MAX_IDS", 9), ("MAX_RECEIPT_BYTES", 1)):
            with self.subTest(limit=attr), patch.object(backlog._ReceiptPreview, attr, limit):
                self.assertEqual(self._plan_cli(), self._plan_cli(command="plan-backlog"))
        for invalid in ("{", "[]", '{"package_ids":{}}'):
            (folder / "dry-4.json").write_text(invalid)
            self.assertEqual(self._plan_cli(), self._plan_cli(command="plan-backlog"))

    def test_preview_keeps_partial_cleanup_proof_and_detects_same_size_receipt_replacement(self):
        docs, _ = self._preview_fixture()
        completed, held = docs[-2:]
        path, plan = build_backlog_plan(self.state, self.repo, cutoff_date="2026-08-27",
                                        package_ids=[completed["package_id"], held["package_id"]])
        result = execute_backlog_plan(
            self.state, self.repo, plan_path=path, actions_provider=self._actions_provider({held["package_id"]}),
            archive_contract=self._volume_contract(), apply=True, authorization=plan["plan_id"])
        self.assertFalse(Path(completed["package_path"]).exists())
        expected, reads = self._plan_cli(command="plan-backlog")
        self.assertEqual(expected["packages"][-1]["status"], "needs_user")
        preview, reduced = self._plan_cli()
        self.assertEqual(preview, expected)
        self.assertTrue(reduced)
        self.assertLess(len(reduced), len(reads))

        receipt = Path(result["day_results"][0]["writer_receipt_path"])
        saved, times = receipt.read_bytes(), receipt.stat()
        altered = saved.replace(held["package_id"].encode(), docs[0]["package_id"].encode())
        self.assertEqual(len(saved), len(altered))
        later = receipt.with_name("zzz.json")
        atomic_write_json(later, {"package_ids": []})

        def replace(data):
            receipt.write_bytes(data)
            os.utime(receipt, ns=(times.st_atime_ns, times.st_mtime_ns))

        # Change a receipt before its hash, then after the scan has moved past it.
        for trigger in (receipt, later):
            for start, end, status in ((saved, altered, "pending"), (altered, saved, "needs_user")):
                with self.subTest(trigger=trigger.name, status=status):
                    replace(start)
                    changed = False

                    def change_during_hash(path):
                        nonlocal changed
                        if path == trigger and not changed:
                            replace(end)
                            changed = True
                        return file_sha256(path)

                    with patch.object(backlog, "file_sha256", change_during_hash):
                        actual, _ = self._plan_cli()
                    self.assertTrue(changed)
                    reference, _ = self._plan_cli(command="plan-backlog")
                    self.assertEqual(reference["packages"][-1]["status"], status)
                    self.assertEqual(actual["packages"][-1]["status"], status)
                    self.assertEqual(actual, reference)

        changes = []

        def keep_changing(path):
            if path == later:
                replace(saved if changes else altered)
                changes.append(path)
            return file_sha256(path)

        with patch.object(backlog, "file_sha256", keep_changing):
            self._plan_cli(error=True)
        self.assertEqual(len(changes), 2)

    def test_preview_refuses_a_plan_when_receipts_change_again_during_retry(self):
        _, folder = self._preview_fixture()
        sample = backlog._ReceiptPreview.snapshot
        changes = []

        def insert(preview):
            path = folder / f"new-{len(changes)}.json"
            atomic_write_json(path, {"package_ids": []})
            changes.append(path)
            return sample(preview)

        with patch.object(backlog._ReceiptPreview, "snapshot", insert):
            self._plan_cli(error=True)
        self.assertEqual(len(changes), 2)
        self.assertFalse((self.state / "backlog").exists())

    def _legacy_event(self, event_id: str, study_date: str) -> tuple[Path, Path]:
        event = {
            "schema_version": "english_capture_event_v2",
            "event_id": event_id,
            "event_type": "sentence_captured",
            "occurred_at": f"{study_date}T09:00:00+08:00",
            "request_sha256": "b" * 64,
            "formal_write_count": 0,
        }
        event_path = self.state / "events" / study_date / f"{event_id}.json"
        receipt_path = (
            self.state / "receipts" / "capture" / study_date
            / f"CAPTURE-{event_id[4:]}.json"
        )
        atomic_write_json(event_path, event)
        atomic_write_json(
            receipt_path,
            {
                "schema_version": "english_capture_receipt_v2",
                "capture_id": event_id,
                "event_sha256": object_sha256(event),
                "formal_write_count": 0,
            },
        )
        return event_path, receipt_path

    def test_cutoff_orders_original_dates_excludes_future_and_narrows_only_explicitly(self) -> None:
        d1 = self._package("d1-one", "2026-08-25")
        d2 = self._package("d2-one", "2026-08-26")
        future = self._package("future-one", "2026-08-28")
        _, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
        )
        self.assertEqual(
            [row["study_date"] for row in plan["daily_batches"]],
            ["2026-08-25", "2026-08-26"],
        )
        self.assertEqual(
            [row["package_id"] for row in plan["packages"]],
            [d1["package_id"], d2["package_id"]],
        )
        self.assertEqual(plan["future_excluded"], [{"package_id": future["package_id"], "study_date": "2026-08-28"}])
        _, today = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-26",
            only_today=True,
            include_legacy_audit=False,
            persist=False,
        )
        self.assertEqual([row["package_id"] for row in today["packages"]], [d2["package_id"]])
        _, subset = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            package_ids=[d1["package_id"]],
            include_legacy_audit=False,
            persist=False,
        )
        self.assertEqual([row["package_id"] for row in subset["packages"]], [d1["package_id"]])

    def test_default_cutoff_is_current_shanghai_date(self) -> None:
        expected = shanghai_current_date(
            datetime.fromisoformat("2026-08-27T01:00:00+00:00")
        )
        self.assertEqual(expected, "2026-08-27")
        _, plan = build_backlog_plan(
            self.state,
            self.repo,
            include_legacy_audit=False,
            persist=False,
        )
        self.assertEqual(plan["cutoff_date"], shanghai_current_date())

    def test_empty_backlog_is_noop_and_retains_user_removed_legacy_audit(self) -> None:
        event_id = "EVT-20260820-AAAAAAAAAAAAAAAA"
        self._legacy_event(event_id, "2026-08-20")
        preview = preview_legacy_event_retirement(self.state, [event_id])
        retirement = retire_legacy_capture_events(
            self.state,
            [event_id],
            apply=True,
            authorization=preview["retirement_id"],
        )
        self.assertEqual(retirement["package_write_count"], 0)
        self.assertEqual(retirement["formal_write_count"], 0)
        plan_path, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
        )
        assert plan_path is not None
        self.assertEqual(plan["status"], "NOOP")
        self.assertEqual(plan["packages"], [])
        self.assertEqual(plan["daily_batches"], [])
        self.assertEqual(
            plan["legacy_reachability_audit"]["counts"],
            {"eligible": 0, "needs_user": 0, "user_removed": 1},
        )
        execution = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
        )
        self.assertEqual(execution["status"], "NOOP")
        self.assertEqual(execution["support_refresh_status"], "NOOP_NO_PACKAGES")
        self.assertEqual(execution["day_results"], [])
        self.assertEqual(execution["apply_invocations"], [])
        self.assertEqual(
            execution["legacy_reachability_audit"],
            plan["legacy_reachability_audit"],
        )
        self.assertEqual(execution["global_gate"]["status"], "NOOP")
        self.assertEqual(
            execution["global_gate"]["legacy_reachability_audit"],
            plan["legacy_reachability_audit"],
        )
        gate_path, gate = write_backlog_gate(self.state, plan_path=plan_path)
        self.assertTrue(gate_path.is_file())
        self.assertEqual(gate["status"], "NOOP")
        self.assertEqual(gate["completed"], [])
        self.assertFalse((self.state / "packages").exists())

    def test_d1_partial_continues_d2_archives_completed_and_repeat_never_reapplies(self) -> None:
        d1_done = self._package("d1-done", "2026-08-25")
        d1_needs = self._package("d1-needs", "2026-08-25")
        d2_done = self._package("d2-done", "2026-08-26")
        plan_path, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
        )
        assert plan_path is not None
        first = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            actions_provider=self._actions_provider({d1_needs["package_id"]}),
            archive_contract=self._volume_contract(),
            apply=True,
            authorization=plan["plan_id"],
        )
        self.assertEqual([row["study_date"] for row in first["day_results"]], ["2026-08-25", "2026-08-26"])
        self.assertEqual(len(first["apply_invocations"]), 2)
        self.assertEqual(
            {row["package_id"] for row in first["global_gate"]["completed"]},
            {d1_done["package_id"], d2_done["package_id"]},
        )
        self.assertEqual(
            [row["package_id"] for row in first["global_gate"]["needs_user"]],
            [d1_needs["package_id"]],
        )
        self.assertTrue(Path(d1_needs["package_path"]).is_dir())
        self.assertFalse(Path(d1_done["package_path"]).exists())
        self.assertFalse(Path(d2_done["package_path"]).exists())
        second = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            actions_provider=self._actions_provider({d1_needs["package_id"]}),
            archive_contract=self._volume_contract(),
            apply=True,
            authorization=plan["plan_id"],
        )
        self.assertEqual(second["apply_invocations"], [])
        self.assertEqual(
            {row["package_id"] for row in second["global_gate"]["already_consumed"]},
            {d1_done["package_id"], d2_done["package_id"]},
        )

    def test_default_run_is_dry_run_and_no_archive_cannot_complete(self) -> None:
        package = self._package("dry-run", "2026-08-25")
        plan_path, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
        )
        assert plan_path is not None
        before = self._state_tree_hash()
        dry = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            actions_provider=self._actions_provider(set()),
        )
        after = self._state_tree_hash()
        self.assertEqual(dry["mode"], "dry_run")
        self.assertEqual(dry["apply_invocations"], [])
        self.assertEqual(before, after)
        self.assertEqual(dry["day_results"][0]["would_freeze"], [package["package_id"]])
        self.assertTrue(Path(package["package_path"]).is_dir())
        applied = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            actions_provider=self._actions_provider(set()),
            apply=True,
            authorization=plan["plan_id"],
            archive=False,
        )
        self.assertEqual(
            [row["package_id"] for row in applied["global_gate"]["archive_pending"]],
            [package["package_id"]],
        )
        self.assertEqual(applied["global_gate"]["completed"], [])

    def test_completion_requires_reread_archive_locator_pointer_and_cleanup(self) -> None:
        package = self._package("strict-completion", "2026-08-25")
        plan_path, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
        )
        assert plan_path is not None
        completed = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            actions_provider=self._actions_provider(set()),
            archive_contract=self._volume_contract(),
            apply=True,
            authorization=plan["plan_id"],
        )
        self.assertEqual(
            [row["package_id"] for row in completed["global_gate"]["completed"]],
            [package["package_id"]],
        )
        pointer_path = (
            self.state
            / "archive-pointers"
            / "2026-08-25"
            / f"{package['package_id']}.json"
        )
        pointer = load_json(pointer_path)
        support_index = load_json(
            self.state / "sentence-support" / "current" / "index.json"
        )
        writer_closeout = load_json(
            Path(completed["day_results"][0]["writer_receipt_path"])
        )
        support_generation = self.state / support_index["generation_path"]
        evidence_paths = {
            "sentence_support_receipt": Path(
                completed["day_results"][0]["support_refresh_receipt_path"]
            ),
            "sentence_support_preflight_receipt": Path(
                writer_closeout["support_preflight_receipt_path"]
            ),
            "sentence_support_generation_pointer": next(
                (support_generation / "sentences").glob("*/*.json")
            ),
            "archive_receipt": Path(pointer["archive_receipt_path"]),
            "locator": Path(pointer["archive_locator_path"]),
            "cleanup_intent": (
                self.state
                / "cleanup-intents"
                / "2026-08-25"
                / f"{package['package_id']}.json"
            ),
            "pointer": pointer_path,
            "cleanup_receipt": (
                self.state
                / "receipts"
                / "archive-cleanup"
                / "2026-08-25"
                / f"{package['package_id']}.json"
            ),
        }
        original_bytes = {
            label: path.read_bytes() for label, path in evidence_paths.items()
        }
        for label, evidence_path in evidence_paths.items():
            with self.subTest(evidence=label):
                evidence_path.write_text("{}\n", encoding="utf-8")
                gated = execute_backlog_plan(
                    self.state,
                    self.repo,
                    plan_path=plan_path,
                )
                self.assertEqual(gated["apply_invocations"], [])
                self.assertEqual(gated["global_gate"]["completed"], [])
                self.assertEqual(
                    [
                        row["package_id"]
                        for row in gated["global_gate"]["archive_pending"]
                    ],
                    [package["package_id"]],
                )
                evidence_path.write_bytes(original_bytes[label])
        restored = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
        )
        self.assertEqual(restored["global_gate"]["archive_pending"], [])
        self.assertEqual(
            [
                row["package_id"]
                for row in restored["global_gate"]["already_consumed"]
            ],
            [package["package_id"]],
        )

    def test_support_failure_is_postcommit_pending_and_resume_never_reapplies(self) -> None:
        package = self._package("support-pending", "2026-08-25")
        plan_path, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
        )
        assert plan_path is not None
        normal_provider = self._actions_provider(set())

        with patch(
            "english_pipeline.backlog.refresh_sentence_support",
            side_effect=OSError("simulated support publication failure"),
        ):
            pending = execute_backlog_plan(
                self.state,
                self.repo,
                plan_path=plan_path,
                actions_provider=normal_provider,
                archive_contract=self._volume_contract(),
                apply=True,
                authorization=plan["plan_id"],
            )
        self.assertEqual(len(pending["apply_invocations"]), 1)
        self.assertEqual(pending["support_refresh_status"], "PENDING")
        self.assertEqual(
            pending["global_gate"]["archive_pending"][0]["pending_component"],
            "support_refresh",
        )
        self.assertTrue(Path(package["package_path"]).is_dir())
        self.assertFalse(
            (
                self.state
                / "receipts"
                / "display-assets"
                / "2026-08-25"
                / f"{package['package_id']}.json"
            ).exists()
        )

        def support_provider(
            study_date: str,
            manifest_path: Path,
            manifest: dict,
            writer_receipt_path: Path,
            writer_receipt: dict,
        ) -> Path:
            del writer_receipt_path, writer_receipt
            actions_path = normal_provider(study_date, manifest_path, manifest)
            return actions_path.with_name(f"{manifest['batch_id']}.support.json")

        resumed = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            support_provider=support_provider,
            archive_contract=self._volume_contract(),
            apply=True,
            authorization=plan["plan_id"],
        )
        self.assertEqual(resumed["apply_invocations"], [])
        self.assertEqual(resumed["support_refresh_status"], "PASS")
        self.assertEqual(
            [row["package_id"] for row in resumed["global_gate"]["completed"]],
            [package["package_id"]],
        )

    def test_answer_leaking_support_proposal_stops_before_formal_apply(self) -> None:
        _, package = create_conversation_package(
            self.state,
            {
                "idempotency_key": "support-answer-leak",
                "segment_key": "support-answer-leak",
                "thread_ref": "thread:support-answer-leak",
                "occurred_at": "2026-08-25T09:00:00+08:00",
                "source": {
                    "source_id": "RAW-ANSWER-LEAK",
                    "source_hash": "a" * 64,
                    "source_kind": "article",
                    "answer_exposure": "answer_free",
                    "sentence_id": "S01",
                    "source_sentence": "A source sentence remains answer-free.",
                },
                "conversation": [
                    {"role": "user", "content": "B is correct."},
                    {"role": "assistant", "content": "Do not reveal an answer."},
                ],
            },
        )
        plan_path, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
        )
        assert plan_path is not None
        result = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            actions_provider=self._actions_provider(set()),
            apply=True,
            archive=False,
            authorization=plan["plan_id"],
        )
        self.assertEqual(result["apply_invocations"], [])
        self.assertTrue(Path(package["package_path"]).is_dir())
        self.assertTrue(
            any(
                error.startswith("support_preflight_failed:ValidationError")
                for error in result["day_results"][0]["errors"]
            )
        )

    def test_oversized_merged_support_record_stops_before_formal_apply(self) -> None:
        self._package("support-oversize", "2026-08-25")
        plan_path, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
        )
        assert plan_path is not None
        normal_provider = self._actions_provider(set())

        def oversized_provider(
            study_date: str, manifest_path: Path, manifest: dict
        ) -> Path:
            actions_path = normal_provider(study_date, manifest_path, manifest)
            support_path = actions_path.with_name(
                f"{manifest['batch_id']}.support.json"
            )
            support = load_json(support_path)
            large_cues = [
                {
                    "text": f"{index:02d}-" + "x" * 990,
                    "evidence_state": "guided",
                    "evidence_ref_indexes": [0],
                }
                for index in range(8)
            ]
            for record in support["records"]:
                record["teaching_cues"] = {
                    key: list(large_cues)
                    for key in (
                        "correct_observations",
                        "first_breaks",
                        "structure_cues",
                        "meaning_constraints",
                        "effective_explanations",
                        "next_read_actions",
                    )
                }
            atomic_write_json(support_path, support)
            return actions_path

        formal_before = file_sha256(self.repo / "bank" / "master_bank.csv")
        result = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            actions_provider=oversized_provider,
            apply=True,
            archive=False,
            authorization=plan["plan_id"],
        )
        self.assertEqual(result["apply_invocations"], [])
        self.assertEqual(
            file_sha256(self.repo / "bank" / "master_bank.csv"), formal_before
        )
        self.assertTrue(
            any(
                "projected record exceeds 12 KiB" in error
                for error in result["day_results"][0]["errors"]
            )
        )

    def test_new_plan_discovers_support_debt_after_local_cleanup(self) -> None:
        package = self._package("support-debt-discovery", "2026-08-25")
        plan_path, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
        )
        assert plan_path is not None
        completed = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            actions_provider=self._actions_provider(set()),
            archive_contract=self._volume_contract(),
            apply=True,
            authorization=plan["plan_id"],
        )
        self.assertFalse(Path(package["package_path"]).exists())
        support_path = Path(
            completed["day_results"][0]["support_refresh_receipt_path"]
        )
        original = support_path.read_bytes()
        support_path.write_text("{}\n", encoding="utf-8")
        _, debt_plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
            persist=False,
        )
        self.assertEqual(debt_plan["status"], "READY")
        self.assertEqual(len(debt_plan["packages"]), 1)
        debt = debt_plan["packages"][0]
        self.assertEqual(debt["package_id"], package["package_id"])
        self.assertEqual(debt["status"], "archive_pending")
        self.assertEqual(debt["pending_component"], "support_refresh")
        support_path.write_bytes(original)

    def test_unused_freeze_does_not_reopen_archived_package_support(self) -> None:
        package = self._package("archived-with-unused-freeze", "2026-08-25")
        pending = self._package("unused-freeze-companion", "2026-08-25")
        draft_path, _ = freeze_nightly(
            self.state,
            self.repo,
            study_date="2026-08-25",
            package_ids={package["package_id"], pending["package_id"]},
        )
        plan_path, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            package_ids=[package["package_id"]],
            include_legacy_audit=False,
        )
        assert plan_path is not None
        completed = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            actions_provider=self._actions_provider(set()),
            archive_contract=self._volume_contract(),
            apply=True,
            authorization=plan["plan_id"],
        )
        self.assertTrue(draft_path.is_file())
        self.assertFalse(Path(package["package_path"]).exists())
        _, refreshed = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
            persist=False,
        )
        self.assertEqual(
            [(row["package_id"], row["status"]) for row in refreshed["packages"]],
            [(pending["package_id"], "pending")],
        )

        # A real failure in the committed batch must still appear exactly once.
        support_path = Path(
            completed["day_results"][0]["support_refresh_receipt_path"]
        )
        original = support_path.read_bytes()
        support_path.write_text("{}\n", encoding="utf-8")
        _, debt_plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
            persist=False,
        )
        debts = [
            row for row in debt_plan["packages"]
            if row["package_id"] == package["package_id"]
        ]
        self.assertEqual(len(debts), 1)
        self.assertEqual(debts[0]["status"], "archive_pending")
        self.assertEqual(debts[0]["pending_component"], "support_refresh")
        support_path.write_bytes(original)

    def test_v3_manifest_cannot_drop_required_support_contract(self) -> None:
        package = self._package("missing-support-contract", "2026-08-25")
        manifest_path, manifest = freeze_nightly(
            self.state,
            self.repo,
            study_date="2026-08-25",
            package_ids={package["package_id"]},
        )
        manifest.pop("required_postformal_closures")
        atomic_write_json(manifest_path, manifest)
        actions_path = self._actions_provider(set())(
            "2026-08-25", manifest_path, manifest
        )
        with self.assertRaisesRegex(ValidationError, "postformal closure contract"):
            apply_nightly(
                self.state,
                self.repo,
                manifest_path=manifest_path,
                actions_path=actions_path,
                apply=False,
            )

    def test_after_local_delete_archive_failure_resumes_without_reapply(self) -> None:
        package = self._package("archive-resume", "2026-08-25")
        plan_path, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
        )
        assert plan_path is not None
        formal = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            actions_provider=self._actions_provider(set()),
            archive=False,
            apply=True,
            authorization=plan["plan_id"],
        )
        self.assertEqual(len(formal["apply_invocations"]), 1)
        day = formal["day_results"][0]
        contract = self._volume_contract()
        with self.assertRaises(SimulatedArchiveFailure):
            archive_committed_batch(
                self.state,
                self.repo,
                manifest_path=Path(day["manifest_path"]),
                writer_receipt_path=Path(day["writer_receipt_path"]),
                contract=contract,
                fault_at="after_local_delete",
            )
        self.assertFalse(Path(package["package_path"]).exists())
        cleanup_receipt = (
            self.state
            / "receipts"
            / "archive-cleanup"
            / "2026-08-25"
            / f"{package['package_id']}.json"
        )
        self.assertFalse(cleanup_receipt.exists())
        pending = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
        )
        self.assertEqual(pending["apply_invocations"], [])
        self.assertEqual(
            [row["package_id"] for row in pending["global_gate"]["archive_pending"]],
            [package["package_id"]],
        )
        resumed = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            actions_provider=self._actions_provider(set()),
            archive_contract=contract,
            apply=True,
            authorization=plan["plan_id"],
        )
        self.assertEqual(resumed["apply_invocations"], [])
        self.assertTrue(cleanup_receipt.is_file())
        self.assertEqual(
            [row["package_id"] for row in resumed["global_gate"]["completed"]],
            [package["package_id"]],
        )

    def test_precompleted_d1_package_is_not_refrozen_and_d2_remains_in_order(self) -> None:
        d1_done = self._package("precompleted-d1", "2026-08-24")
        d1_pending = self._package("remaining-d1", "2026-08-24")
        d2_pending = self._package("remaining-d2", "2026-08-25")
        first_plan_path, first_plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            package_ids=[d1_done["package_id"]],
            include_legacy_audit=False,
        )
        assert first_plan_path is not None
        execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=first_plan_path,
            actions_provider=self._actions_provider(set()),
            archive_contract=self._volume_contract(),
            apply=True,
            authorization=first_plan["plan_id"],
        )
        _, backlog = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
            persist=False,
        )
        self.assertEqual(
            [row["package_id"] for row in backlog["packages"]],
            [d1_pending["package_id"], d2_pending["package_id"]],
        )
        self.assertNotIn(d1_done["package_id"], [row["package_id"] for row in backlog["packages"]])

    def test_committed_pending_receipt_recovers_without_second_apply(self) -> None:
        package = self._package("committed-resume", "2026-08-23")
        plan_path, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
        )
        assert plan_path is not None
        manifest_path, manifest = freeze_nightly(
            self.state,
            self.repo,
            study_date="2026-08-23",
            package_ids={package["package_id"]},
        )
        actions_path = self._actions_provider(set())("2026-08-23", manifest_path, manifest)
        dry_path, dry = apply_nightly(
            self.state,
            self.repo,
            manifest_path=manifest_path,
            actions_path=actions_path,
            apply=False,
        )
        support_proposal = actions_path.with_name(
            f"{manifest['batch_id']}.support.json"
        )
        expected_completed = {
            package_id
            for package_id, disposition in dry["package_dispositions"].items()
            if disposition == "completed"
        }
        preflight_path, _ = preflight_sentence_support(
            self.state,
            manifest_path=manifest_path,
            proposal_path=support_proposal,
            dry_run_receipt_path=dry_path,
            expected_completed_ids=expected_completed,
        )
        with self.assertRaises(SimulatedWriterCrash):
            apply_nightly(
                self.state,
                self.repo,
                manifest_path=manifest_path,
                actions_path=actions_path,
                apply=True,
                authorization=manifest["batch_id"],
                fault_after_receipt=True,
                support_preflight_path=preflight_path,
            )
        transaction = next(
            (self.state / "nightly").glob("*/*/transactions/*/transaction.json")
        )
        self.assertEqual(json.loads(transaction.read_text())["status"], "committed_pending_receipt")
        resumed = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            actions_provider=self._actions_provider(set()),
            support_dir=actions_path.parent,
            apply=True,
            authorization=plan["plan_id"],
            archive=False,
        )
        self.assertEqual(resumed["apply_invocations"], [])
        self.assertTrue(resumed["day_results"][0]["recovery"])
        self.assertEqual(resumed["day_results"][0]["support_status"], "PASS")
        self.assertEqual(json.loads(transaction.read_text())["status"], "closed")
        self.assertEqual(
            [row["package_id"] for row in resumed["global_gate"]["archive_pending"]],
            [package["package_id"]],
        )

    def test_damaged_d1_remains_failed_while_d2_continues(self) -> None:
        damaged = self._package("damaged-d1", "2026-08-21")
        safe = self._package("safe-d2", "2026-08-22")
        (Path(damaged["package_path"]) / "conversation.json").write_text(
            "{}", encoding="utf-8"
        )
        plan_path, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
        )
        assert plan_path is not None
        result = execute_backlog_plan(
            self.state,
            self.repo,
            plan_path=plan_path,
            actions_provider=self._actions_provider(set()),
            archive_contract=self._volume_contract(),
            apply=True,
            authorization=plan["plan_id"],
        )
        self.assertEqual(
            [row["package_id"] for row in result["global_gate"]["failed"]],
            [damaged["package_id"]],
        )
        self.assertEqual(
            [row["package_id"] for row in result["global_gate"]["completed"]],
            [safe["package_id"]],
        )

    def test_legacy_event_requires_complete_authoritative_sidecar_and_never_migrates(self) -> None:
        event_date = "2026-08-20"
        event_id = "EVT-20260820-AAAAAAAAAAAAAAAA"
        event = {
            "schema_version": "english_capture_event_v2",
            "event_id": event_id,
            "event_type": "sentence_captured",
            "occurred_at": f"{event_date}T09:00:00+08:00",
            "request_sha256": "b" * 64,
            "formal_write_count": 0,
        }
        event_path = self.state / "events" / event_date / f"{event_id}.json"
        atomic_write_json(event_path, event)
        atomic_write_json(
            self.state / "receipts" / "capture" / event_date / f"CAPTURE-{event_id[4:]}.json",
            {
                "schema_version": "english_capture_receipt_v2",
                "capture_id": event_id,
                "event_sha256": object_sha256(event),
                "formal_write_count": 0,
            },
        )
        missing = audit_legacy_capture_events(self.state, cutoff_date="2026-08-27")
        self.assertEqual(missing["events"][0]["status"], "needs_user")
        evidence_core = {
            "schema_version": LEGACY_EVIDENCE_SCHEMA_VERSION,
            "authority": "authoritative_preserved_evidence",
            "source_event_id": event_id,
            "source_event_sha256": object_sha256(event),
            "complete_conversation": True,
            "thread_ref": "legacy-thread",
            "segment_key": "legacy-segment",
            "source": {
                "source_id": "RAW-LEGACY-001",
                "source_hash": "c" * 64,
                "source_kind": "article",
                "answer_exposure": "answer_free",
                "sentence_id": "S01",
            },
            "conversation": [
                {"role": "user", "content": "preserved user"},
                {"role": "assistant", "content": "preserved assistant"},
            ],
            "attachments": [],
        }
        atomic_write_json(
            self.state / "legacy-package-evidence" / event_date / f"{event_id}.json",
            {**evidence_core, "evidence_sha256": object_sha256(evidence_core)},
        )
        complete = audit_legacy_capture_events(self.state, cutoff_date="2026-08-27")
        self.assertEqual(complete["events"][0]["status"], "eligible-for-explicit-migration")
        self.assertFalse(complete["migration_performed"])
        self.assertFalse((self.state / "packages").exists())

    def test_legacy_retirement_preview_and_wrong_authorization_are_zero_write(self) -> None:
        first_id = "EVT-20260820-AAAAAAAAAAAAAAAA"
        second_id = "EVT-20260821-BBBBBBBBBBBBBBBB"
        self._legacy_event(first_id, "2026-08-20")
        self._legacy_event(second_id, "2026-08-21")
        before = self._state_tree_hash()
        preview = preview_legacy_event_retirement(
            self.state,
            [second_id, first_id],
        )
        self.assertEqual(preview["mode"], "preview")
        self.assertEqual(preview["event_count"], 2)
        self.assertEqual(
            [row["event_id"] for row in preview["events"]],
            [first_id, second_id],
        )
        self.assertTrue(
            preview["retirement_id"].startswith("EN-LEGACY-RETIRE-")
        )
        self.assertEqual(
            preview["registry_path"],
            str(
                self.state.resolve() / "legacy-event-retirements"
                / f"{preview['retirement_id']}.json"
            ),
        )
        self.assertIsNone(preview["registry_file_sha256"])
        self.assertEqual(before, self._state_tree_hash())
        with self.assertRaises(AuthorizationError):
            retire_legacy_capture_events(
                self.state,
                [second_id, first_id],
                apply=True,
                authorization="wrong",
            )
        self.assertEqual(before, self._state_tree_hash())
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli_main(
                [
                    "retire-legacy-events",
                    "--repo-root", str(self.repo),
                    "--state-dir", str(self.state),
                    "--event-id", first_id,
                ]
            )
        self.assertEqual((code, stderr.getvalue()), (0, ""))
        cli_preview = json.loads(stdout.getvalue())
        self.assertEqual(cli_preview["mode"], "preview")
        self.assertEqual(before, self._state_tree_hash())

    def test_legacy_retirement_exact_subset_is_atomic_idempotent_and_nonmutating(self) -> None:
        selected_id = "EVT-20260820-AAAAAAAAAAAAAAAA"
        remaining_id = "EVT-20260821-BBBBBBBBBBBBBBBB"
        selected_paths = self._legacy_event(selected_id, "2026-08-20")
        remaining_paths = self._legacy_event(remaining_id, "2026-08-21")
        protected_paths = [
            *selected_paths,
            *remaining_paths,
            self.repo / "bank" / "master_bank.csv",
            self.repo / "bank" / "mastered_items.csv",
            self.repo / "bank" / "sentence_patterns.md",
        ]
        protected_hashes = {str(path): file_sha256(path) for path in protected_paths}
        preview = preview_legacy_event_retirement(self.state, [selected_id])
        registry_root = self.state / "legacy-event-retirements"
        with patch(
            "english_pipeline.backlog.atomic_write_json",
            side_effect=OSError("simulated publication failure"),
        ):
            with self.assertRaises(OSError):
                retire_legacy_capture_events(
                    self.state,
                    [selected_id],
                    apply=True,
                    authorization=preview["retirement_id"],
                )
        self.assertEqual(list(registry_root.glob("*.json")), [])
        applied = retire_legacy_capture_events(
            self.state,
            [selected_id],
            apply=True,
            authorization=preview["retirement_id"],
        )
        self.assertEqual(applied["mode"], "apply")
        self.assertFalse(applied["idempotent"])
        self.assertEqual(applied["disposition"], "user_removed")
        self.assertEqual(applied["authority"], "explicit_user_request")
        self.assertEqual(applied["package_write_count"], 0)
        self.assertEqual(applied["formal_write_count"], 0)
        self.assertFalse(applied["migration_performed"])
        registry_path = Path(applied["registry_path"])
        first_registry_hash = file_sha256(registry_path)
        repeated = retire_legacy_capture_events(
            self.state,
            [selected_id],
            apply=True,
            authorization=preview["retirement_id"],
        )
        self.assertTrue(repeated["idempotent"])
        self.assertEqual(file_sha256(registry_path), first_registry_hash)
        self.assertEqual(len(load_legacy_event_retirements(self.state)), 1)
        audit = audit_legacy_capture_events(self.state, cutoff_date="2026-08-27")
        self.assertEqual(audit["source_event_count"], 2)
        self.assertEqual(audit["event_count"], 2)
        self.assertEqual(audit["actionable_event_count"], 0)
        self.assertEqual(
            audit["counts"],
            {"eligible": 0, "needs_user": 1, "user_removed": 1},
        )
        statuses = {row["event_id"]: row["status"] for row in audit["events"]}
        self.assertEqual(statuses[selected_id], "user_removed")
        self.assertEqual(statuses[remaining_id], "needs_user")
        _, plan = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            persist=False,
        )
        self.assertEqual(plan["legacy_reachability_audit"]["events"], audit["events"])
        self.assertFalse((self.state / "packages").exists())
        self.assertEqual(
            {str(path): file_sha256(path) for path in protected_paths},
            protected_hashes,
        )

    def test_legacy_retirement_rejects_overlap_and_event_drift_fails_closed(self) -> None:
        first_id = "EVT-20260820-AAAAAAAAAAAAAAAA"
        second_id = "EVT-20260821-BBBBBBBBBBBBBBBB"
        first_event_path, _ = self._legacy_event(first_id, "2026-08-20")
        self._legacy_event(second_id, "2026-08-21")
        preview = preview_legacy_event_retirement(self.state, [first_id])
        retire_legacy_capture_events(
            self.state,
            [first_id],
            apply=True,
            authorization=preview["retirement_id"],
        )
        with self.assertRaises(IdempotencyConflict):
            preview_legacy_event_retirement(self.state, [first_id, second_id])
        self.assertEqual(
            len(list((self.state / "legacy-event-retirements").glob("*.json"))),
            1,
        )
        drifted_event = load_json(first_event_path)
        drifted_event["request_sha256"] = "c" * 64
        atomic_write_json(first_event_path, drifted_event)
        audit = audit_legacy_capture_events(self.state, cutoff_date="2026-08-27")
        self.assertEqual(audit["counts"]["user_removed"], 0)
        self.assertEqual(audit["counts"]["needs_user"], 2)
        self.assertGreater(len(audit["retirement_registry_errors"]), 0)
        self.assertTrue(all(not row["actionable"] for row in audit["events"]))
        with self.assertRaises(ValidationError):
            load_legacy_event_retirements(self.state)

    def test_legacy_retirement_registry_tamper_and_receipt_drift_fail_closed(self) -> None:
        event_id = "EVT-20260820-AAAAAAAAAAAAAAAA"
        _, receipt_path = self._legacy_event(event_id, "2026-08-20")
        preview = preview_legacy_event_retirement(self.state, [event_id])
        applied = retire_legacy_capture_events(
            self.state,
            [event_id],
            apply=True,
            authorization=preview["retirement_id"],
        )
        registry_path = Path(applied["registry_path"])
        original_registry = load_json(registry_path)
        tampered_registry = dict(original_registry)
        tampered_registry["retirement_sha256"] = "0" * 64
        atomic_write_json(registry_path, tampered_registry)
        tampered_audit = audit_legacy_capture_events(
            self.state, cutoff_date="2026-08-27"
        )
        self.assertEqual(tampered_audit["events"][0]["status"], "needs_user")
        self.assertGreater(len(tampered_audit["retirement_registry_errors"]), 0)
        atomic_write_json(registry_path, original_registry)
        receipt = load_json(receipt_path)
        receipt["tampered"] = True
        atomic_write_json(receipt_path, receipt)
        drift_audit = audit_legacy_capture_events(
            self.state, cutoff_date="2026-08-27"
        )
        self.assertEqual(drift_audit["events"][0]["status"], "needs_user")
        self.assertEqual(drift_audit["counts"]["user_removed"], 0)
        self.assertGreater(len(drift_audit["retirement_registry_errors"]), 0)

    def test_cli_no_persist_and_default_run_are_read_only(self) -> None:
        self._package("cli-read-only", "2026-08-22")
        before_plan = self._state_tree_hash()
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli_main(
                [
                    "plan-backlog",
                    "--repo-root", str(self.repo),
                    "--state-dir", str(self.state),
                    "--cutoff-date", "2026-08-27",
                    "--no-persist",
                    "--no-legacy-audit",
                ]
            )
        self.assertEqual((code, stderr.getvalue()), (0, ""))
        summary = json.loads(stdout.getvalue())
        self.assertIsNone(summary["plan_path"])
        self.assertEqual(before_plan, self._state_tree_hash())
        plan_path, _ = build_backlog_plan(
            self.state,
            self.repo,
            cutoff_date="2026-08-27",
            include_legacy_audit=False,
        )
        assert plan_path is not None
        before_run = self._state_tree_hash()
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli_main(
                [
                    "run-backlog",
                    "--repo-root", str(self.repo),
                    "--state-dir", str(self.state),
                    "--plan", str(plan_path),
                ]
            )
        self.assertEqual((code, stderr.getvalue()), (0, ""))
        execution = json.loads(stdout.getvalue())
        self.assertEqual(execution["mode"], "dry_run")
        self.assertEqual(before_run, self._state_tree_hash())
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli_main(
                [
                    "run-backlog",
                    "--repo-root", str(self.repo),
                    "--state-dir", str(self.state),
                    "--plan", str(plan_path),
                    "--apply",
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("authorization equal to plan_id", stderr.getvalue())
        self.assertEqual(before_run, self._state_tree_hash())


if __name__ == "__main__":
    unittest.main()
