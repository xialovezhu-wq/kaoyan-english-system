from __future__ import annotations

import json
import contextlib
import io
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from english_pipeline.constants import MASTERED_HEADER, MASTER_HEADER
from english_pipeline.display_assets import (
    SimulatedDisplayAssetFailure,
    build_display_asset_plan,
    publish_display_assets,
    validate_display_asset_closure,
)
from english_pipeline.cli import main as cli_main
from english_pipeline.archive import (
    SimulatedArchiveFailure,
    VolumeContract,
    archive_committed_batch,
    reopen_archived_package,
    verify_volume_contract,
)
from english_pipeline.nightly import freeze_nightly
from english_pipeline.errors import IdempotencyConflict, ValidationError
from english_pipeline.packages import (
    SegmentCapturePending,
    complete_article_packages,
    create_conversation_package,
    package_records,
    read_package_receipt,
    recover_segment_gate,
    validate_conversation_package,
    whole_article_unit_id,
)
from english_pipeline.util import atomic_write_json, file_sha256, object_sha256, utc_now
from english_pipeline.sentence_support import (
    _source_identity_from_package,
    current_index_sha256,
    preflight_sentence_support,
    query_sentence_support,
    refresh_sentence_support,
)
from english_pipeline.util import sentence_sha256
from english_pipeline.writer import (
    SimulatedWriterCrash,
    apply_nightly,
    recover_nightly,
)


class DirectConversationPackageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        from tests.english_pipeline.cold_fixture import install_cold_fixture
        install_cold_fixture(self, self.root)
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

    def test_whole_article_identity_is_exact_and_requires_native_source_evidence(self) -> None:
        reference_id = "EXAM-READING-2015-T1"
        text = "The first claim remains uncertain.\n\nThe second claim requires examination."
        identity = {
            "source_id": "RAW-ARTICLE-20260711-021", "source_hash": "a" * 64,
            "source_kind": "explanation", "answer_exposure": "protected",
            "unit_id": reference_id, "reference_id": reference_id,
            "source_sentence": text, "sentence_sha256": sentence_sha256(text),
        }
        self.assertEqual(whole_article_unit_id(identity), reference_id)
        for kind in ("article", "explanation"):
            request = self._request("whole-article-" + kind, resolved=True)
            request["source"] = {**identity, "source_kind": kind}
            root, receipt = create_conversation_package(self.state, request)
            self.assertNotIn("source.segment_identity", receipt["missing_fields"])
            self.assertEqual(validate_conversation_package(root)["source_identity"], request["source"])
        invalid = {
            "different_reference": {"reference_id": "EXAM-READING-2015-T2"},
            "missing_reference": {"reference_id": None},
            "empty_reference": {"reference_id": " "},
            "padded_reference": {"reference_id": " EXAM-READING-2015-T1 ", "unit_id": " EXAM-READING-2015-T1 "},
            "arbitrary_unit": {"unit_id": "S99"},
            "question_kind": {"source_kind": "question"},
            "invalid_kind_type": {"source_kind": ["article"]},
            "user_text_kind": {"source_kind": "user_provided"},
            "missing_source": {"source_id": None},
            "missing_hash": {"source_hash": None},
            "invalid_hash": {"source_hash": "not-a-sha256"},
            "missing_text": {"source_sentence": " "},
            "wrong_text_hash": {"sentence_sha256": "0" * 64},
        }
        for name, changes in invalid.items():
            with self.subTest(name=name):
                source = {**identity, **changes}
                self.assertIsNone(whole_article_unit_id(source))
                request = self._request("invalid-article-" + name, resolved=True)
                request["source"] = source
                root, receipt = create_conversation_package(self.state, request)
                self.assertIn("source.segment_identity", receipt["missing_fields"])
                with self.assertRaises(ValidationError):
                    _source_identity_from_package(root)
        for field in ("sentence_id", "paragraph_id", "question_id", "knowledge_point_id"):
            with self.subTest(finer_identity=field):
                self.assertIsNone(whole_article_unit_id({**identity, field: "EXISTING-UNIT"}))

    def _request(
        self,
        key: str,
        *,
        resolved: bool,
        thread_ref: str | None = None,
        previous_token: dict | None = None,
    ) -> dict:
        request = {
            "idempotency_key": key,
            "segment_key": key,
            "thread_ref": thread_ref or f"test-thread:{key}",
            "occurred_at": "2026-08-27T09:00:00+08:00",
            "source": {
                "source_id": "RAW-ARTICLE-20260827-001",
                "source_hash": "a" * 64,
                "source_kind": "article",
                "answer_exposure": "answer_free",
                "sentence_id": "S03",
                "source_sentence": "The finding remains open to dispute.",
            },
            "conversation": [
                {"role": "user", "content": "我先理解成这个发现仍然开放。"},
                {"role": "assistant", "content": "先看 open to dispute 的整体作用。"},
                {"role": "user", "content": "这里是不是表示这个结论仍有争议？"},
                {
                    "role": "assistant",
                    "content": (
                        "这次已经解决：这里表示仍可能受到质疑。"
                        if resolved
                        else "当前还没有解决，先保留这个断点。"
                    ),
                },
            ],
            "missing_fields": [] if resolved else ["resolution.final_translation"],
        }
        if previous_token is not None:
            request["previous_token"] = previous_token
        return request

    def _completed_receipt_fixture(
        self,
        root: Path,
        key: str,
        *,
        fault_after_receipt: bool = False,
    ) -> dict:
        repo = root / "repo"
        state = repo / "intake"
        bank = repo / "bank"
        bank.mkdir(parents=True)
        (bank / "master_bank.csv").write_text(",".join(MASTER_HEADER) + "\n", encoding="utf-8")
        (bank / "mastered_items.csv").write_text(",".join(MASTERED_HEADER) + "\n", encoding="utf-8")
        (bank / "sentence_patterns.md").write_text("# Sentence Patterns\n", encoding="utf-8")
        _, package_receipt = create_conversation_package(
            state, self._request(key, resolved=True)
        )
        manifest_path, manifest = freeze_nightly(state, repo, study_date="2026-08-27")
        evidence_ref = {
            "package_id": package_receipt["package_id"],
            "package_sha256": package_receipt["package_sha256"],
            "pointer": "conversation.json#/messages/0",
            "kind": "user_message",
        }
        actions = {
            "schema_version": "english_sol_actions_v2",
            "action_set_id": f"EN-ACTIONS-{key}",
            "batch_id": manifest["batch_id"],
            "batch_manifest_sha256": file_sha256(manifest_path),
            "created_at": utc_now(),
            "producer": {"role": "sol_nightly_reviewer", "model": "gpt-5.6-sol", "prompt_version": "test"},
            "formal_write_count": 0,
            "formal_writeback": "none",
            "actions": [
                {
                    "action_id": f"SKIP-{key}",
                    "action_type": "skip_duplicate",
                    "reason": "completed duplicate fixture",
                    "evidence_refs": [evidence_ref],
                    "target": "master_bank",
                    "item": "open to dispute",
                }
            ],
            "unresolved": [],
        }
        actions_path = root / "actions.json"
        atomic_write_json(actions_path, actions)
        try:
            writer_receipt_path, writer_receipt = self._apply_with_support_fixture(
                state,
                repo,
                manifest_path=manifest_path,
                actions_path=actions_path,
                authorization=manifest["batch_id"],
                fault_after_receipt=fault_after_receipt,
            )
        except SimulatedWriterCrash as exc:
            if not fault_after_receipt:
                raise
            writer_receipt_path = Path(str(exc))
            writer_receipt = json.loads(writer_receipt_path.read_text(encoding="utf-8"))
        if not fault_after_receipt:
            self._refresh_support_fixture(
                state,
                repo,
                manifest_path,
                writer_receipt_path,
            )
        return {
            "repo": repo,
            "state": state,
            "package_receipt": package_receipt,
            "manifest_path": manifest_path,
            "manifest": manifest,
            "writer_receipt_path": writer_receipt_path,
            "writer_receipt": writer_receipt,
            "journal_path": Path(writer_receipt["journal_path"]),
        }

    def _write_support_proposal_fixture(
        self,
        state: Path,
        repo: Path,
        manifest_path: Path,
        writer_receipt_path: Path,
    ) -> Path:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        writer = json.loads(writer_receipt_path.read_text(encoding="utf-8"))
        completed = {
            package_id
            for package_id in manifest["package_ids"]
            if any(
                result.get("result") in {"would_apply", "applied", "skipped"}
                and any(
                    isinstance(ref, dict) and ref.get("package_id") == package_id
                    for ref in result.get("evidence_refs", [])
                )
                for result in writer.get("action_results", [])
            )
            and not any(
                result.get("result") == "needs_user"
                and any(
                    isinstance(ref, dict) and ref.get("package_id") == package_id
                    for ref in result.get("evidence_refs", [])
                )
                for result in writer.get("action_results", [])
            )
        }
        records = []
        for package in manifest["package_documents"]:
            if package["package_id"] not in completed:
                continue
            source = json.loads(
                (Path(package["path"]) / "source.json").read_text(encoding="utf-8")
            )["identity"]
            records.append(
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
                            "summary": "fixture learning episode",
                            "observed_date": manifest["study_date"],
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
        proposal = {
            "schema_version": "english_sentence_support_proposal_v1",
            "proposal_id": f"SUPPORT-{manifest['batch_id']}",
            "batch_id": manifest["batch_id"],
            "batch_manifest_sha256": file_sha256(manifest_path),
            "action_set_id": writer["action_set_id"],
            "expected_index_sha256": current_index_sha256(state),
            "created_at": manifest["frozen_at"],
            "producer": {
                "role": "sol_nightly_reviewer",
                "model": "test",
                "prompt_version": "direct-package-test",
            },
            "records": records,
            "formal_write_count": 0,
            "background_processing": "none",
        }
        proposal_path = manifest_path.with_suffix(".support.json")
        atomic_write_json(proposal_path, proposal)
        return proposal_path

    def _apply_with_support_fixture(
        self,
        state: Path,
        repo: Path,
        *,
        manifest_path: Path,
        actions_path: Path,
        authorization: str,
        **faults: object,
    ) -> tuple[Path, dict]:
        dry_path, dry = apply_nightly(
            state,
            repo,
            manifest_path=manifest_path,
            actions_path=actions_path,
            apply=False,
        )
        proposal_path = self._write_support_proposal_fixture(
            state, repo, manifest_path, dry_path
        )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        expected_completed = {
            package_id
            for package_id in manifest["package_ids"]
            if any(
                result.get("result") in {"would_apply", "applied", "skipped"}
                and any(
                    isinstance(ref, dict) and ref.get("package_id") == package_id
                    for ref in result.get("evidence_refs", [])
                )
                for result in dry.get("action_results", [])
            )
            and not any(
                result.get("result") == "needs_user"
                and any(
                    isinstance(ref, dict) and ref.get("package_id") == package_id
                    for ref in result.get("evidence_refs", [])
                )
                for result in dry.get("action_results", [])
            )
        }
        preflight_path, _ = preflight_sentence_support(
            state,
            manifest_path=manifest_path,
            proposal_path=proposal_path,
            dry_run_receipt_path=dry_path,
            expected_completed_ids=expected_completed,
        )
        return apply_nightly(
            state,
            repo,
            manifest_path=manifest_path,
            actions_path=actions_path,
            apply=True,
            authorization=authorization,
            support_preflight_path=preflight_path,
            **faults,
        )

    def _refresh_support_fixture(
        self,
        state: Path,
        repo: Path,
        manifest_path: Path,
        writer_receipt_path: Path,
    ) -> tuple[Path, dict]:
        writer = json.loads(writer_receipt_path.read_text(encoding="utf-8"))
        preflight = json.loads(
            Path(writer["support_preflight_receipt_path"]).read_text(encoding="utf-8")
        )
        proposal_path = state / preflight["proposal_path"]
        return refresh_sentence_support(
            state,
            repo,
            manifest_path=manifest_path,
            writer_receipt_path=writer_receipt_path,
            proposal_path=proposal_path,
        )

    def test_unresolved_and_resolved_dialogues_are_immutable_complete_packages(self) -> None:
        first_root, first_receipt = create_conversation_package(
            self.state, self._request("segment-unresolved", resolved=False)
        )
        second_root, second_receipt = create_conversation_package(
            self.state, self._request("segment-resolved", resolved=True)
        )
        self.assertEqual(first_receipt["formal_write_count"], 0)
        self.assertEqual(first_receipt["background_processing"], "none")
        self.assertIn("resolution.final_translation", first_receipt["missing_fields"])
        self.assertNotEqual(first_receipt["package_sha256"], second_receipt["package_sha256"])
        for package_root in (first_root, second_root):
            manifest = validate_conversation_package(package_root)
            conversation = json.loads((package_root / "conversation.json").read_text())
            self.assertEqual([row["sequence"] for row in conversation["messages"]], [1, 2, 3, 4])
            self.assertEqual([row["role"] for row in conversation["messages"]], ["user", "assistant", "user", "assistant"])
            self.assertEqual(manifest["formal_write_count"], 0)
            self.assertEqual(manifest["model_call_count"], 0)
            self.assertEqual(manifest["mcp_call_count"], 0)

    def test_existing_capture_cli_seals_complete_conversation_without_flush(self) -> None:
        request_path = self.root / "capture-request.json"
        atomic_write_json(request_path, self._request("cli-package", resolved=False))
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli_main(
                [
                    "capture",
                    "--repo-root", str(self.repo),
                    "--state-dir", str(self.state),
                    "--input-json", str(request_path),
                ]
            )
        self.assertEqual((code, stderr.getvalue()), (0, ""))
        receipt = json.loads(stdout.getvalue())
        self.assertEqual(receipt["schema_version"], "english_package_receipt_v2")
        self.assertNotIn("quick_flush", receipt)
        conversation = json.loads(
            (Path(receipt["package_path"]) / "conversation.json").read_text()
        )
        self.assertEqual(conversation["message_count"], 4)

    def test_capture_flags_require_explicit_answer_exposure_attestation(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli_main(
                [
                    "capture",
                    "--repo-root", str(self.repo),
                    "--state-dir", str(self.state),
                    "--idempotency-key", "missing-answer-exposure",
                    "--segment-key", "missing-answer-exposure",
                    "--thread-ref", "thread:missing-answer-exposure",
                    "--source-id", "RAW-MISSING-EXPOSURE",
                    "--article-sha256", "a" * 64,
                    "--sentence-id", "S01",
                    "--source-kind", "article",
                    "--message-json", json.dumps({"role": "user", "content": "text"}),
                ]
            )
        self.assertEqual(code, 2)
        error = json.loads(stderr.getvalue())
        self.assertIn("--answer-exposure", error["message"])

    def test_segment_token_chain_binds_package_manifest_and_previous_token(self) -> None:
        thread_ref = "codex-thread-chain"
        first_root, first = create_conversation_package(
            self.state,
            self._request("segment-001", resolved=False, thread_ref=thread_ref),
        )
        second_root, second = create_conversation_package(
            self.state,
            self._request(
                "segment-002",
                resolved=True,
                thread_ref=thread_ref,
                previous_token=first["continuation_token"],
            ),
        )
        self.assertEqual(first["segment_gate_status"], "ready")
        self.assertEqual(second["segment_gate_status"], "ready")
        self.assertEqual(second["previous_token_sha256"], first["token_sha256"])
        token = second["continuation_token"]
        for field in (
            "package_id", "package_sha256", "manifest_sha256", "segment_key",
            "captured_at", "thread_ref_sha256", "previous_token_sha256",
        ):
            self.assertEqual(token[field], second[field])
        self.assertEqual(validate_conversation_package(first_root)["formal_write_count"], 0)
        self.assertEqual(validate_conversation_package(second_root)["background_processing"], "none")
        frontier = Path(second["frontier_path"])
        rows = [json.loads(line) for line in frontier.read_text().splitlines()]
        self.assertEqual([row["segment_key"] for row in rows], ["segment-001", "segment-002"])

    def test_same_segment_key_same_payload_replays_and_different_payload_conflicts(self) -> None:
        request = self._request("stable-segment", resolved=True, thread_ref="same-key-thread")
        root, created = create_conversation_package(self.state, request)
        replay_root, replay = create_conversation_package(self.state, dict(request))
        self.assertEqual(replay_root, root)
        self.assertEqual(replay["status"], "idempotent_noop")
        changed = json.loads(json.dumps(request))
        changed["conversation"][-1]["content"] += " changed"
        with self.assertRaisesRegex(IdempotencyConflict, "already binds"):
            create_conversation_package(self.state, changed)
        rows = Path(created["frontier_path"]).read_text().splitlines()
        self.assertEqual(len(rows), 1)

    def test_new_segment_requires_exact_previous_token_before_package_write(self) -> None:
        thread_ref = "previous-token-thread"
        _, first = create_conversation_package(
            self.state,
            self._request("previous-001", resolved=True, thread_ref=thread_ref),
        )
        missing = self._request("previous-002", resolved=True, thread_ref=thread_ref)
        with self.assertRaisesRegex(ValidationError, "previous continuation token"):
            create_conversation_package(self.state, missing)
        wrong_thread = json.loads(json.dumps(first["continuation_token"]))
        wrong_thread["thread_ref_sha256"] = "f" * 64
        wrong = self._request(
            "previous-003",
            resolved=True,
            thread_ref=thread_ref,
            previous_token=wrong_thread,
        )
        with self.assertRaisesRegex(ValidationError, "previous continuation token"):
            create_conversation_package(self.state, wrong)
        self.assertEqual(len(list((self.state / "packages" / "2026-08-27").iterdir())), 1)

    def test_next_segment_reopens_previous_package_manifest_and_receipt(self) -> None:
        thread_ref = "previous-bytes-thread"
        first_root, first = create_conversation_package(
            self.state,
            self._request("bytes-001", resolved=True, thread_ref=thread_ref),
        )
        (first_root / "conversation.json").write_text("{}", encoding="utf-8")
        next_request = self._request(
            "bytes-002",
            resolved=True,
            thread_ref=thread_ref,
            previous_token=first["continuation_token"],
        )
        with self.assertRaisesRegex(SegmentCapturePending, "cannot be revalidated"):
            create_conversation_package(self.state, next_request)
        self.assertEqual(len(list((self.state / "packages" / "2026-08-27").iterdir())), 1)

    def test_cli_explicit_previous_token_gate_precedes_second_segment(self) -> None:
        common = [
            "--repo-root", str(self.repo),
            "--state-dir", str(self.state),
            "--thread-ref", "cli-chain-thread",
            "--source-id", "RAW-CLI-GATE-001",
            "--article-sha256", "a" * 64,
            "--source-kind", "article",
            "--answer-exposure", "answer_free",
            "--sentence-id", "S01",
            "--occurred-at", "2026-08-27T09:00:00+08:00",
        ]

        def call(argv: list[str]) -> tuple[int, dict | None, str]:
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli_main(argv)
            return code, json.loads(stdout.getvalue()) if stdout.getvalue() else None, stderr.getvalue()

        first_args = [
            "capture", *common,
            "--idempotency-key", "cli-chain-001",
            "--segment-key", "cli-chain-001",
            "--message-json", json.dumps({"role": "user", "content": "first"}),
        ]
        code, first, error = call(first_args)
        self.assertEqual((code, error), (0, ""))
        assert first is not None
        blocked_args = [
            "capture", *common,
            "--idempotency-key", "cli-chain-002-blocked",
            "--segment-key", "cli-chain-002-blocked",
            "--message-json", json.dumps({"role": "user", "content": "blocked"}),
        ]
        code, _, error = call(blocked_args)
        self.assertEqual(code, 2)
        self.assertIn("previous continuation token", error)
        self.assertEqual(json.loads(error)["status"], "segment_capture_pending")
        token_path = self.root / "previous-token.json"
        atomic_write_json(token_path, first["continuation_token"])
        second_args = [
            "capture", *common,
            "--idempotency-key", "cli-chain-002",
            "--segment-key", "cli-chain-002",
            "--previous-token-json", str(token_path),
            "--message-json", json.dumps({"role": "user", "content": "second"}),
        ]
        code, second, error = call(second_args)
        self.assertEqual((code, error), (0, ""))
        assert second is not None
        self.assertEqual(second["previous_token_sha256"], first["token_sha256"])

    def test_concurrent_same_segment_creates_one_package_and_one_frontier_record(self) -> None:
        request = self._request("concurrent-segment", resolved=True, thread_ref="concurrent-thread")

        def capture(_: int) -> dict:
            return create_conversation_package(self.state, request)[1]

        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(capture, range(16)))
        self.assertEqual(sum(row["status"] == "created" for row in receipts), 1)
        self.assertEqual(sum(row["status"] == "idempotent_noop" for row in receipts), 15)
        package_roots = list((self.state / "packages" / "2026-08-27").iterdir())
        self.assertEqual(len(package_roots), 1)
        frontier = next((self.state / "segment-frontier" / "2026-08-27").glob("*.jsonl"))
        self.assertEqual(len(frontier.read_text().splitlines()), 1)

    def test_staging_failure_never_exposes_half_package(self) -> None:
        request = self._request("half-package", resolved=True, thread_ref="half-package-thread")
        import english_pipeline.packages as packages_module

        original = packages_module._write_immutable
        calls = 0

        def fail_on_second(path: Path, payload: bytes) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated half-package failure")
            original(path, payload)

        with patch("english_pipeline.packages._write_immutable", side_effect=fail_on_second):
            with self.assertRaisesRegex(OSError, "half-package"):
                create_conversation_package(self.state, request)
        package_parent = self.state / "packages" / "2026-08-27"
        self.assertEqual(list(package_parent.iterdir()), [])
        self.assertFalse((self.state / "segment-frontier" / "current.json").exists())

    def test_recovery_appends_sealed_package_after_package_gate_crash(self) -> None:
        request = self._request("recover-package", resolved=True, thread_ref="recover-package-thread")
        with self.assertRaises(SegmentCapturePending):
            create_conversation_package(self.state, request, fault_after_package=True)
        self.assertFalse((self.state / "segment-frontier" / "current.json").exists())
        recovered = recover_segment_gate(self.state, thread_ref="recover-package-thread")
        self.assertEqual(recovered["appended_segment_keys"], ["recover-package"])
        replay = create_conversation_package(self.state, request)[1]
        self.assertEqual(replay["status"], "idempotent_noop")

    def test_frontier_crash_replay_and_current_loss_require_precise_recovery(self) -> None:
        request = self._request("recover-frontier", resolved=True, thread_ref="recover-frontier-thread")
        with self.assertRaises(SegmentCapturePending):
            create_conversation_package(self.state, request, fault_after_frontier_append=True)
        recovered = recover_segment_gate(self.state, thread_ref="recover-frontier-thread")
        self.assertEqual(recovered["appended_segment_keys"], [])
        replay = recover_segment_gate(self.state, thread_ref="recover-frontier-thread")
        self.assertEqual(replay["frontier_event_count"], 1)
        current = self.state / "segment-frontier" / "current.json"
        current.unlink()
        with self.assertRaisesRegex(SegmentCapturePending, "missing or stale"):
            create_conversation_package(self.state, request)
        rebuilt = recover_segment_gate(self.state, thread_ref="recover-frontier-thread")
        self.assertEqual(rebuilt["frontier_event_count"], 1)

    def test_recovery_is_thread_isolated(self) -> None:
        _, first = create_conversation_package(
            self.state,
            self._request("thread-a-1", resolved=True, thread_ref="thread-a"),
        )
        _, second = create_conversation_package(
            self.state,
            self._request("thread-b-1", resolved=True, thread_ref="thread-b"),
        )
        current_path = self.state / "segment-frontier" / "current.json"
        before = json.loads(current_path.read_text())
        recovered = recover_segment_gate(self.state, thread_ref="thread-a")
        after = json.loads(current_path.read_text())
        self.assertEqual(after["threads"][second["thread_ref_sha256"]], before["threads"][second["thread_ref_sha256"]])
        self.assertEqual(recovered["thread_ref_sha256"], first["thread_ref_sha256"])

    def test_v1_receipt_read_compatibility_synthesizes_captured_at(self) -> None:
        package_root, receipt = create_conversation_package(
            self.state,
            self._request("legacy-receipt", resolved=True),
        )
        receipt_path = package_root / "receipt.json"
        legacy = json.loads(receipt_path.read_text())
        legacy["schema_version"] = "english_package_receipt_v1"
        for field in (
            "segment_key", "request_sha256", "thread_ref_sha256", "captured_at",
            "previous_token_sha256", "continuation_token", "token_sha256", "segment_gate_status",
        ):
            legacy.pop(field, None)
        receipt_path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        normalized = read_package_receipt(package_root)
        self.assertEqual(normalized["schema_version"], "english_package_receipt_v1")
        self.assertEqual(normalized["captured_at"], receipt["captured_at"])
        validate_conversation_package(package_root)

    def test_foreground_capture_rejects_data_volume_state_root(self) -> None:
        with self.assertRaisesRegex(ValidationError, "local high-speed staging"):
            create_conversation_package(
                Path("/Volumes/T9-Data/02_英语/资料库/原始会话资料"),
                self._request("must-stay-local", resolved=False),
            )

    def test_attachment_bytes_and_hashes_are_bound(self) -> None:
        image = self.root / "question.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nsynthetic-question")
        request = self._request("with-image", resolved=True)
        request["attachments"] = [
            {"path": str(image), "role": "question_image", "message_sequence": 1}
        ]
        request["expected_attachment_roles"] = ["question_image", "explanation_image"]
        package_root, receipt = create_conversation_package(self.state, request)
        manifest = validate_conversation_package(package_root)
        attachment = manifest["attachments"][0]
        self.assertEqual(attachment["sha256"], file_sha256(image))
        self.assertEqual((package_root / attachment["path"]).read_bytes(), image.read_bytes())
        self.assertIn("attachments.explanation_image", receipt["missing_fields"])

    def test_freeze_and_writer_dry_run_use_package_evidence_refs(self) -> None:
        package_root, receipt = create_conversation_package(
            self.state, self._request("nightly-package", resolved=True)
        )
        manifest_path, manifest = freeze_nightly(
            self.state, self.repo, study_date="2026-08-27"
        )
        self.assertEqual(manifest["schema_version"], "english_nightly_manifest_v3")
        self.assertEqual(manifest["package_ids"], [receipt["package_id"]])
        self.assertNotIn("candidate_documents", manifest)
        actions = {
            "schema_version": "english_sol_actions_v2",
            "action_set_id": "EN-ACTIONS-SYNTHETIC-001",
            "batch_id": manifest["batch_id"],
            "batch_manifest_sha256": file_sha256(manifest_path),
            "created_at": utc_now(),
            "producer": {
                "role": "sol_nightly_reviewer",
                "model": "gpt-5.6-sol",
                "prompt_version": "direct-package-v2",
            },
            "formal_write_count": 0,
            "formal_writeback": "none",
            "actions": [],
            "unresolved": [
                {
                    "action_id": "UNRESOLVED-001",
                    "status": "needs_user",
                    "reason": "synthetic ambiguity retained",
                    "evidence_refs": [
                        {
                            "package_id": receipt["package_id"],
                            "package_sha256": receipt["package_sha256"],
                            "pointer": "conversation.json#/messages/0",
                            "kind": "user_message",
                        }
                    ],
                    "target": "master_bank",
                    "item": "open to dispute",
                }
            ],
        }
        actions_path = self.root / "actions.json"
        atomic_write_json(actions_path, actions)
        _, writer_receipt = apply_nightly(
            self.state,
            self.repo,
            manifest_path=manifest_path,
            actions_path=actions_path,
            apply=False,
        )
        self.assertEqual(writer_receipt["status"], "DRY_RUN_PARTIAL")
        self.assertEqual(writer_receipt["package_sha256s"], [receipt["package_sha256"]])
        resolved = writer_receipt["action_results"][0]["resolved_evidence"][0]
        self.assertEqual(resolved["resolved_type"], "conversation_message")
        self.assertEqual(resolved["resolved_role"], "user")
        self.assertRegex(resolved["resolved_node_sha256"], r"^[a-f0-9]{64}$")
        self.assertEqual(package_records(self.state, "2026-08-27")[0]["path"], str(package_root))

    def test_evidence_ref_rejects_missing_pointer_wrong_role_and_wrong_attachment_kind(self) -> None:
        question = self.root / "evidence-question.png"
        question.write_bytes(b"\x89PNG\r\n\x1a\nevidence-question")
        request = self._request("evidence-pointer-package", resolved=True)
        request["attachments"] = [
            {"path": str(question), "role": "question_image", "message_sequence": 1}
        ]
        _, receipt = create_conversation_package(self.state, request)
        manifest_path, manifest = freeze_nightly(
            self.state, self.repo, study_date="2026-08-27"
        )
        invalid_refs = [
            ("array pointer index is out of bounds", {
                "package_id": receipt["package_id"],
                "package_sha256": receipt["package_sha256"],
                "pointer": "conversation.json#/messages/99",
                "kind": "user_message",
            }),
            ("kind does not match message role", {
                "package_id": receipt["package_id"],
                "package_sha256": receipt["package_sha256"],
                "pointer": "conversation.json#/messages/1",
                "kind": "user_message",
            }),
            ("kind does not match attachment role", {
                "package_id": receipt["package_id"],
                "package_sha256": receipt["package_sha256"],
                "pointer": "manifest.json#/attachments/0",
                "kind": "explanation_image",
            }),
        ]
        for index, (expected_error, invalid_ref) in enumerate(invalid_refs, start=1):
            with self.subTest(index=index):
                actions = {
                    "schema_version": "english_sol_actions_v2",
                    "action_set_id": f"EN-ACTIONS-BAD-REF-{index}",
                    "batch_id": manifest["batch_id"],
                    "batch_manifest_sha256": file_sha256(manifest_path),
                    "created_at": utc_now(),
                    "producer": {"role": "sol_nightly_reviewer", "model": "gpt-5.6-sol", "prompt_version": "test"},
                    "formal_write_count": 0,
                    "formal_writeback": "none",
                    "actions": [
                        {
                            "action_id": f"BAD-REF-{index}",
                            "action_type": "skip_duplicate",
                            "reason": "negative evidence ref fixture",
                            "evidence_refs": [invalid_ref],
                            "target": "master_bank",
                            "item": "open to dispute",
                        }
                    ],
                    "unresolved": [],
                }
                actions_path = self.root / f"bad-ref-{index}.json"
                atomic_write_json(actions_path, actions)
                with self.assertRaisesRegex(ValidationError, expected_error):
                    apply_nightly(
                        self.state,
                        self.repo,
                        manifest_path=manifest_path,
                        actions_path=actions_path,
                        apply=False,
                    )

    def test_article_completion_is_package_snapshot_without_background_handoff(self) -> None:
        _, package_receipt = create_conversation_package(
            self.state, self._request("article-complete", resolved=True)
        )
        receipt = complete_article_packages(
            self.state,
            source_id="RAW-ARTICLE-20260827-001",
            idempotency_key="complete-article-001",
            study_date="2026-08-27",
        )
        self.assertEqual(receipt["schema_version"], "english_article_completion_receipt_v2")
        self.assertEqual(receipt["package_ids"], [package_receipt["package_id"]])
        self.assertEqual(receipt["background_processing"], "none")
        snapshot = json.loads(Path(receipt["export_json"]).read_text())
        self.assertEqual(snapshot["package_count"], 1)
        self.assertNotIn("candidates", snapshot)

    def test_archive_requires_commit_sentinel_locator_receipt_before_cleanup(self) -> None:
        explanation = self.root / "explanation.png"
        explanation.write_bytes(b"\x89PNG\r\n\x1a\nprotected-explanation")
        package_request = self._request("archive-package", resolved=True)
        package_request["attachments"] = [
            {"path": str(explanation), "role": "explanation_image", "message_sequence": 4}
        ]
        _, package_receipt = create_conversation_package(self.state, package_request)
        manifest_path, _ = freeze_nightly(
            self.state, self.repo, study_date="2026-08-27"
        )
        empty_actions = {
            "schema_version": "english_sol_actions_v2",
            "action_set_id": "EN-ACTIONS-ARCHIVE-001",
            "batch_id": json.loads(manifest_path.read_text())["batch_id"],
            "batch_manifest_sha256": file_sha256(manifest_path),
            "created_at": utc_now(),
            "producer": {"role": "sol_nightly_reviewer", "model": "gpt-5.6-sol", "prompt_version": "test"},
            "formal_write_count": 0,
            "formal_writeback": "none",
            "actions": [
                {
                    "action_id": "ARCHIVE-SKIP-001",
                    "action_type": "skip_duplicate",
                    "reason": "synthetic already-current disposition",
                    "evidence_refs": [
                        {
                            "package_id": package_receipt["package_id"],
                            "package_sha256": package_receipt["package_sha256"],
                            "pointer": "conversation.json#/messages/0",
                            "kind": "user_message",
                        }
                    ],
                    "target": "master_bank",
                    "item": "open to dispute",
                }
            ],
            "unresolved": [],
        }
        actions_path = self.root / "archive-actions.json"
        atomic_write_json(actions_path, empty_actions)
        writer_receipt_path, writer_receipt = self._apply_with_support_fixture(
            self.state,
            self.repo,
            manifest_path=manifest_path,
            actions_path=actions_path,
            authorization=empty_actions["batch_id"],
        )
        self.assertEqual(writer_receipt["workflow_status"], "FORMAL_COMMITTED_SUPPORT_PENDING")
        archive_root = self.root / "T9-Data"
        sentinel = archive_root / "00_迁移管理" / "状态" / "volume-sentinel.json"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_text(
            json.dumps(
                {
                    "volume_name": "T9-Data",
                    "volume_uuid": "TEST-UUID",
                    "expected_mount_point": str(archive_root),
                    "stop_if_mount_suffix_exists": str(self.root / "T9-Data 1"),
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        contract = VolumeContract(
            archive_root=archive_root,
            subject_relative_root=Path("02_英语/资料库/原始会话资料"),
            sentinel_relative_path=Path("00_迁移管理/状态/volume-sentinel.json"),
            sentinel_sha256=file_sha256(sentinel),
            volume_name="T9-Data",
            volume_uuid="TEST-UUID",
            rejected_mount_path=self.root / "T9-Data 1",
        )
        with self.assertRaises((ValidationError, FileNotFoundError)):
            archive_committed_batch(
                self.state,
                self.repo,
                manifest_path=manifest_path,
                writer_receipt_path=writer_receipt_path,
                contract=contract,
                cleanup_local=True,
            )
        self._refresh_support_fixture(
            self.state,
            self.repo,
            manifest_path,
            writer_receipt_path,
        )
        result = archive_committed_batch(
            self.state,
            self.repo,
            manifest_path=manifest_path,
            writer_receipt_path=writer_receipt_path,
            contract=contract,
            cleanup_local=True,
        )
        self.assertEqual(result["status"], "COMPLETE")
        row = result["package_results"][0]
        self.assertEqual(row["package_sha256"], package_receipt["package_sha256"])
        self.assertEqual(row["terminal_outcomes"], ["duplicate"])
        self.assertEqual(row["formal_ids"], [])
        self.assertTrue((self.repo / "wiki" / "raw_archives" / f"{package_receipt['package_id']}.md").is_file())
        self.assertIn(
            "formal_ids: []",
            (self.repo / "wiki" / "raw_archives" / f"{package_receipt['package_id']}.md").read_text(),
        )
        self.assertFalse(Path(package_receipt["package_path"]).exists())
        self.assertTrue(Path(result["cleanup_results"][0]["pointer_path"]).is_file())
        reopened = reopen_archived_package(
            self.repo,
            package_id=package_receipt["package_id"],
            message_sequences=[1],
            attachment_roles=["explanation_image"],
            contract=contract,
        )
        self.assertEqual(reopened["selected_messages"][0]["sequence"], 1)
        self.assertTrue(reopened["selected_attachments"][0]["protected"])
        self.assertFalse(reopened["selected_attachments"][0]["content_returned"])
        self.assertFalse(reopened["whole_volume_scanned"])
        replay = archive_committed_batch(
            self.state,
            self.repo,
            manifest_path=manifest_path,
            writer_receipt_path=writer_receipt_path,
            contract=contract,
            cleanup_local=True,
        )
        self.assertEqual(replay["cleanup_results"][0]["status"], "idempotent_noop")
        continuation_request = self._request(
            "archive-package-continuation",
            resolved=True,
            thread_ref="test-thread:archive-package",
            previous_token=package_receipt["continuation_token"],
        )
        continuation_root, continuation_receipt = create_conversation_package(
            self.state,
            continuation_request,
        )
        self.assertTrue(continuation_root.is_dir())
        self.assertEqual(continuation_receipt["segment_gate_status"], "ready")
        locator_path = self.repo / "wiki" / "raw_archives" / f"{package_receipt['package_id']}.md"
        locator_text = locator_path.read_text(encoding="utf-8")
        locator_path.write_text(
            locator_text.replace(
                row["archive_relative_path"],
                "../unsafe-archive-path",
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValidationError, "not safe relative data"):
            reopen_archived_package(
                self.repo,
                package_id=package_receipt["package_id"],
                message_sequences=[1],
                contract=contract,
            )

    def test_display_assets_split_practice_safe_and_protected_then_reopen(self) -> None:
        article = self.repo / "articles" / "display-source.md"
        article.parent.mkdir(parents=True)
        article.write_text("# Display Source\n", encoding="utf-8")
        question = self.root / "question.png"
        solution = self.root / "solution.png"
        other = self.root / "notes.bin"
        question.write_bytes(b"\x89PNG\r\n\x1a\nquestion")
        solution.write_bytes(b"\x89PNG\r\n\x1a\nsolution")
        other.write_bytes(b"archive-only")
        request = self._request("display-assets", resolved=True)
        request["source"]["source_article"] = "articles/display-source.md"
        request["attachments"] = [
            {"path": str(question), "role": "question_image"},
            {"path": str(solution), "role": "solution_image"},
            {"path": str(other), "role": "other_attachment"},
        ]
        package_root, package_receipt = create_conversation_package(self.state, request)
        receipt_path, receipt = publish_display_assets(self.state, self.repo, package_root)
        verified = validate_display_asset_closure(
            self.state,
            self.repo,
            package_root,
            receipt_path,
        )
        self.assertEqual(verified["stable_asset_count"], 2)
        self.assertFalse(verified["no_display"])
        safe = next(row for row in receipt["assets"] if row["attachment_role"] == "question_image")
        protected = next(row for row in receipt["assets"] if row["attachment_role"] == "solution_image")
        archive_only = next(row for row in receipt["assets"] if row["attachment_role"] == "other_attachment")
        self.assertTrue(safe["stable_vault_relative_path"].startswith("raw/articles/_display_assets/"))
        self.assertTrue(protected["stable_vault_relative_path"].startswith("raw/protected/conversation-assets/"))
        self.assertEqual(archive_only["disposition"], "archive_only")
        article_text = article.read_text(encoding="utf-8")
        protected_text = (self.repo / protected["host_markdown_relative_path"]).read_text(encoding="utf-8")
        self.assertIn(safe["stable_vault_relative_path"], article_text)
        self.assertNotIn(protected["stable_vault_relative_path"], article_text)
        self.assertIn(protected["stable_vault_relative_path"], protected_text)
        replay_path, replay = publish_display_assets(self.state, self.repo, package_root)
        self.assertEqual(replay_path, receipt_path)
        self.assertEqual(replay["receipt_id"], receipt["receipt_id"])
        self.assertEqual(package_receipt["package_sha256"], receipt["package_sha256"])

    def test_display_asset_collision_and_temporary_reference_fail_closed(self) -> None:
        article = self.repo / "articles" / "collision-source.md"
        article.parent.mkdir(parents=True)
        article.write_text("# Collision Source\n", encoding="utf-8")
        image = self.root / "collision.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\noriginal")
        request = self._request("display-collision", resolved=True)
        request["source"]["source_article"] = "articles/collision-source.md"
        request["attachments"] = [{"path": str(image), "role": "question_image"}]
        package_root, _ = create_conversation_package(self.state, request)
        _, plan = build_display_asset_plan(self.state, self.repo, package_root)
        destination = self.repo / plan["assets"][0]["stable_vault_relative_path"]
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"different")
        with self.assertRaisesRegex(IdempotencyConflict, "different bytes"):
            publish_display_assets(self.state, self.repo, package_root)

        destination.unlink()
        article.write_text(
            article.read_text(encoding="utf-8") + f"\n{package_root}\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValidationError, "temporary or T9"):
            publish_display_assets(self.state, self.repo, package_root)
        self.assertTrue(package_root.is_dir())

    def test_display_archive_scan_ignores_other_packages_provenance(self) -> None:
        article = self.repo / "articles" / "scoped-source.md"
        article.parent.mkdir(parents=True, exist_ok=True)
        article.write_text("# Scoped Source\n", encoding="utf-8")
        foreign = self.repo / "wiki" / "memory" / "older-evidence.md"
        foreign.parent.mkdir(parents=True, exist_ok=True)
        old_text = "/Volumes/T9-Data/old/EN-PKG-20200101-AAAAAAAAAAAAAAAA/conversation.json\n"
        foreign.write_text(old_text, encoding="utf-8")
        request = self._request("display-scoped-provenance", resolved=True)
        request["source"]["source_article"] = "articles/scoped-source.md"
        package_root, _ = create_conversation_package(self.state, request)
        _, receipt = publish_display_assets(self.state, self.repo, package_root)
        self.assertEqual(receipt["status"], "PASS")
        self.assertEqual(foreign.read_text(encoding="utf-8"), old_text)

    def test_display_archive_scan_still_rejects_current_package_references(self) -> None:
        for leak_location in ("host", "other"):
            with self.subTest(leak_location=leak_location):
                article = self.repo / "articles" / f"scoped-{leak_location}.md"
                article.parent.mkdir(parents=True, exist_ok=True)
                article.write_text("# Scoped Source\n", encoding="utf-8")
                request = self._request("display-scoped-" + leak_location, resolved=True)
                request["source"]["source_article"] = article.relative_to(self.repo).as_posix()
                package_root, package = create_conversation_package(self.state, request)
                target = article if leak_location == "host" else self.repo / "wiki" / "leak.md"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(
                    f"/Volumes/T9-Data/current/{package['package_id']}/image.png\n",
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValidationError, "temporary or T9"):
                    publish_display_assets(self.state, self.repo, package_root)
                target.unlink()

    def test_display_asset_failure_after_copy_resumes_without_overwrite(self) -> None:
        article = self.repo / "articles" / "resume-source.md"
        article.parent.mkdir(parents=True)
        article.write_text("# Resume Source\n", encoding="utf-8")
        image = self.root / "resume.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nresume")
        request = self._request("display-resume", resolved=True)
        request["source"]["source_article"] = "articles/resume-source.md"
        request["attachments"] = [{"path": str(image), "role": "source_article_image"}]
        package_root, _ = create_conversation_package(self.state, request)
        with self.assertRaises(SimulatedDisplayAssetFailure):
            publish_display_assets(
                self.state,
                self.repo,
                package_root,
                fault_at="after_stable_copy",
            )
        receipt_path, receipt = publish_display_assets(self.state, self.repo, package_root)
        self.assertTrue(receipt_path.is_file())
        self.assertEqual(receipt["assets"][0]["disposition"], "already_stable")

    def test_archive_rejects_suffix_mount_and_sentinel_drift(self) -> None:
        archive_root = self.root / "T9-Data"
        sentinel = archive_root / "00_迁移管理" / "状态" / "volume-sentinel.json"
        sentinel.parent.mkdir(parents=True)
        rejected = self.root / "T9-Data 1"
        sentinel.write_text(
            json.dumps(
                {
                    "volume_name": "T9-Data",
                    "volume_uuid": "TEST-UUID",
                    "expected_mount_point": str(archive_root),
                    "stop_if_mount_suffix_exists": str(rejected),
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        contract = VolumeContract(
            archive_root=archive_root,
            sentinel_sha256=file_sha256(sentinel),
            volume_uuid="TEST-UUID",
            rejected_mount_path=rejected,
        )
        verify_volume_contract(contract)
        rejected.mkdir()
        with self.assertRaisesRegex(ValidationError, "rejected archive mount"):
            verify_volume_contract(contract)
        rejected.rmdir()
        sentinel.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValidationError, "sentinel SHA-256 mismatch"):
            verify_volume_contract(contract)

    def test_needs_user_package_stays_local_and_is_not_archived(self) -> None:
        _, package_receipt = create_conversation_package(
            self.state, self._request("needs-user-package", resolved=False)
        )
        manifest_path, manifest = freeze_nightly(
            self.state, self.repo, study_date="2026-08-27"
        )
        ref = {
            "package_id": package_receipt["package_id"],
            "package_sha256": package_receipt["package_sha256"],
            "pointer": "conversation.json#/messages/0",
            "kind": "user_message",
        }
        actions = {
            "schema_version": "english_sol_actions_v2",
            "action_set_id": "EN-ACTIONS-NEEDS-USER",
            "batch_id": manifest["batch_id"],
            "batch_manifest_sha256": file_sha256(manifest_path),
            "created_at": utc_now(),
            "producer": {"role": "sol_nightly_reviewer", "model": "gpt-5.6-sol", "prompt_version": "test"},
            "formal_write_count": 0,
            "formal_writeback": "none",
            "actions": [],
            "unresolved": [
                {
                    "action_id": "NEEDS-USER-001",
                    "status": "needs_user",
                    "reason": "meaning remains ambiguous",
                    "evidence_refs": [ref],
                    "target": "master_bank",
                    "item": "open",
                }
            ],
        }
        actions_path = self.root / "needs-user-actions.json"
        atomic_write_json(actions_path, actions)
        writer_receipt_path, writer_receipt = self._apply_with_support_fixture(
            self.state,
            self.repo,
            manifest_path=manifest_path,
            actions_path=actions_path,
            authorization=manifest["batch_id"],
        )
        self.assertEqual(writer_receipt["package_dispositions"][package_receipt["package_id"]], "needs_user")
        self._refresh_support_fixture(
            self.state,
            self.repo,
            manifest_path,
            writer_receipt_path,
        )
        _, refrozen = freeze_nightly(
            self.state, self.repo, study_date="2026-08-27"
        )
        self.assertIn(package_receipt["package_id"], refrozen["package_ids"])
        archive_root = self.root / "T9-Data"
        sentinel = archive_root / "00_迁移管理" / "状态" / "volume-sentinel.json"
        sentinel.parent.mkdir(parents=True)
        rejected = self.root / "T9-Data 1"
        sentinel.write_text(
            json.dumps(
                {
                    "volume_name": "T9-Data",
                    "volume_uuid": "TEST-UUID",
                    "expected_mount_point": str(archive_root),
                    "stop_if_mount_suffix_exists": str(rejected),
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        contract = VolumeContract(
            archive_root=archive_root,
            sentinel_sha256=file_sha256(sentinel),
            volume_uuid="TEST-UUID",
            rejected_mount_path=rejected,
        )
        result = archive_committed_batch(
            self.state,
            self.repo,
            manifest_path=manifest_path,
            writer_receipt_path=writer_receipt_path,
            contract=contract,
            cleanup_local=True,
        )
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["retained_package_ids"], [package_receipt["package_id"]])
        self.assertTrue(Path(package_receipt["package_path"]).is_dir())
        self.assertFalse((self.repo / "wiki" / "raw_archives" / f"{package_receipt['package_id']}.md").exists())

    def test_partial_receipt_processes_only_completed_package_and_refreezes_needs_user(self) -> None:
        _, completed = create_conversation_package(
            self.state, self._request("mixed-completed", resolved=True)
        )
        needs_request = self._request("mixed-needs-user", resolved=False)
        needs_request["source"] = {**needs_request["source"], "sentence_id": "S04"}
        _, needs_user = create_conversation_package(self.state, needs_request)
        manifest_path, manifest = freeze_nightly(
            self.state, self.repo, study_date="2026-08-27"
        )
        def ref(receipt: dict) -> dict:
            return {
                "package_id": receipt["package_id"],
                "package_sha256": receipt["package_sha256"],
                "pointer": "conversation.json#/messages/0",
                "kind": "user_message",
            }
        actions = {
            "schema_version": "english_sol_actions_v2",
            "action_set_id": "EN-ACTIONS-MIXED-PARTIAL",
            "batch_id": manifest["batch_id"],
            "batch_manifest_sha256": file_sha256(manifest_path),
            "created_at": utc_now(),
            "producer": {"role": "sol_nightly_reviewer", "model": "gpt-5.6-sol", "prompt_version": "test"},
            "formal_write_count": 0,
            "formal_writeback": "none",
            "actions": [
                {
                    "action_id": "MIXED-SKIP",
                    "action_type": "skip_duplicate",
                    "reason": "completed duplicate disposition",
                    "evidence_refs": [ref(completed)],
                    "target": "master_bank",
                    "item": "open to dispute",
                }
            ],
            "unresolved": [
                {
                    "action_id": "MIXED-NEEDS",
                    "status": "needs_user",
                    "reason": "unresolved meaning",
                    "evidence_refs": [ref(needs_user)],
                    "target": "master_bank",
                    "item": "open",
                }
            ],
        }
        actions_path = self.root / "mixed-partial-actions.json"
        atomic_write_json(actions_path, actions)
        _, receipt = self._apply_with_support_fixture(
            self.state,
            self.repo,
            manifest_path=manifest_path,
            actions_path=actions_path,
            authorization=manifest["batch_id"],
        )
        self.assertEqual(receipt["status"], "PARTIAL")
        self.assertEqual(receipt["package_dispositions"][completed["package_id"]], "completed")
        self.assertEqual(receipt["package_dispositions"][needs_user["package_id"]], "needs_user")
        _, refrozen = freeze_nightly(
            self.state, self.repo, study_date="2026-08-27"
        )
        self.assertEqual(refrozen["package_ids"], [needs_user["package_id"]])

    def test_forged_completed_receipt_without_closed_journal_cannot_mark_processed(self) -> None:
        _, package_receipt = create_conversation_package(
            self.state, self._request("forged-receipt-package", resolved=True)
        )
        _, manifest = freeze_nightly(
            self.state, self.repo, study_date="2026-08-27"
        )
        forged = {
            "schema_version": "english_apply_receipt_v1",
            "receipt_id": "FORGED-RECEIPT",
            "mode": "apply",
            "status": "PARTIAL",
            "journal_path": str(self.root / "missing-journal.jsonl"),
            "package_ids": [package_receipt["package_id"]],
            "package_sha256s": [package_receipt["package_sha256"]],
            "package_dispositions": {package_receipt["package_id"]: "completed"},
            "action_results": [
                {
                    "result": "skipped",
                    "resolved_evidence": [
                        {
                            "package_id": package_receipt["package_id"],
                            "package_sha256": package_receipt["package_sha256"],
                            "resolved_node_sha256": "a" * 64,
                        }
                    ],
                }
            ],
        }
        forged_path = self.state / "receipts" / "nightly" / "2026-08-27" / "FORGED-RECEIPT.json"
        atomic_write_json(forged_path, forged)
        _, refrozen = freeze_nightly(
            self.state, self.repo, study_date="2026-08-27"
        )
        self.assertEqual(refrozen["package_ids"], [package_receipt["package_id"]])

    def test_processed_rejects_noncanonical_or_corrupt_closeout_and_resolved_hash(self) -> None:
        mutations = [
            "arbitrary_journal_path",
            "single_closed_record",
            "broken_previous_sha256",
            "broken_record_sha256",
            "forged_resolved_node_sha256",
        ]
        for index, mutation in enumerate(mutations, start=1):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as folder:
                fixture = self._completed_receipt_fixture(Path(folder), f"closeout-{index}")
                receipt_path = fixture["writer_receipt_path"]
                journal_path = fixture["journal_path"]
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                records = [
                    json.loads(line)
                    for line in journal_path.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                if mutation == "arbitrary_journal_path":
                    arbitrary = Path(folder) / "forged-journal.jsonl"
                    arbitrary.write_bytes(journal_path.read_bytes())
                    receipt["journal_path"] = str(arbitrary)
                    atomic_write_json(receipt_path, receipt)
                elif mutation == "single_closed_record":
                    core = {
                        "sequence": 1,
                        "receipt_id": receipt["receipt_id"],
                        "event_type": "receipt_closed",
                        "at": utc_now(),
                        "previous_sha256": "0" * 64,
                        "data": {
                            "receipt_path": str(receipt_path),
                            "receipt_sha256": file_sha256(receipt_path),
                        },
                    }
                    forged = {**core, "record_sha256": object_sha256(core)}
                    journal_path.write_text(
                        json.dumps(forged, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
                        encoding="utf-8",
                    )
                elif mutation == "broken_previous_sha256":
                    records[1]["previous_sha256"] = "f" * 64
                    core = {key: value for key, value in records[1].items() if key != "record_sha256"}
                    records[1]["record_sha256"] = object_sha256(core)
                    journal_path.write_text(
                        "".join(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n" for row in records),
                        encoding="utf-8",
                    )
                elif mutation == "broken_record_sha256":
                    records[1]["record_sha256"] = "e" * 64
                    journal_path.write_text(
                        "".join(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n" for row in records),
                        encoding="utf-8",
                    )
                else:
                    receipt["action_results"][0]["resolved_evidence"][0]["resolved_node_sha256"] = "d" * 64
                    atomic_write_json(receipt_path, receipt)
                    for record in records:
                        if (
                            record.get("receipt_id") == receipt["receipt_id"]
                            and record.get("event_type") == "receipt_closed"
                        ):
                            record["data"]["receipt_sha256"] = file_sha256(receipt_path)
                            core = {key: value for key, value in record.items() if key != "record_sha256"}
                            record["record_sha256"] = object_sha256(core)
                    journal_path.write_text(
                        "".join(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n" for row in records),
                        encoding="utf-8",
                    )
                _, refrozen = freeze_nightly(
                    fixture["state"], fixture["repo"], study_date="2026-08-27"
                )
                self.assertEqual(
                    refrozen["package_ids"],
                    [fixture["package_receipt"]["package_id"]],
                )

    def test_recover_after_receipt_before_close_writes_one_closeout_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            fixture = self._completed_receipt_fixture(
                Path(folder),
                "receipt-before-close",
                fault_after_receipt=True,
            )
            receipt_id = fixture["writer_receipt"]["receipt_id"]
            journal_path = fixture["journal_path"]
            before = [
                json.loads(line)
                for line in journal_path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertFalse(
                any(
                    row.get("receipt_id") == receipt_id
                    and row.get("event_type") == "receipt_closed"
                    for row in before
                )
            )
            transaction_path = next(
                fixture["state"].glob(
                    "nightly/2026-08-27/*/transactions/*/transaction.json"
                )
            )
            self.assertEqual(
                json.loads(transaction_path.read_text())["status"],
                "committed_pending_receipt",
            )
            first = recover_nightly(
                fixture["state"], fixture["repo"], transaction_path=transaction_path
            )
            self.assertEqual(
                first["recovered"][0]["status"],
                "RECOVERED_COMMIT_WITH_RECEIPT",
            )
            after_first = [
                json.loads(line)
                for line in journal_path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(
                sum(
                    row.get("receipt_id") == receipt_id
                    and row.get("event_type") == "receipt_closed"
                    for row in after_first
                ),
                1,
            )
            second = recover_nightly(
                fixture["state"], fixture["repo"], transaction_path=transaction_path
            )
            self.assertEqual(second["recovered"][0]["status"], "skipped")
            self._refresh_support_fixture(
                fixture["state"],
                fixture["repo"],
                fixture["manifest_path"],
                fixture["writer_receipt_path"],
            )
            after_second = [
                json.loads(line)
                for line in journal_path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(
                sum(
                    row.get("receipt_id") == receipt_id
                    and row.get("event_type") == "receipt_closed"
                    for row in after_second
                ),
                1,
            )
            _, refrozen = freeze_nightly(
                fixture["state"], fixture["repo"], study_date="2026-08-27"
            )
            self.assertEqual(refrozen["package_ids"], [])

            archive_root = Path(folder) / "T9-Data"
            sentinel = archive_root / "00_迁移管理" / "状态" / "volume-sentinel.json"
            sentinel.parent.mkdir(parents=True)
            rejected = Path(folder) / "T9-Data 1"
            sentinel.write_text(
                json.dumps(
                    {
                        "volume_name": "T9-Data",
                        "volume_uuid": "TEST-UUID",
                        "expected_mount_point": str(archive_root),
                        "stop_if_mount_suffix_exists": str(rejected),
                    },
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
            contract = VolumeContract(
                archive_root=archive_root,
                sentinel_sha256=file_sha256(sentinel),
                volume_uuid="TEST-UUID",
                rejected_mount_path=rejected,
            )
            archive_result = archive_committed_batch(
                fixture["state"],
                fixture["repo"],
                manifest_path=fixture["manifest_path"],
                writer_receipt_path=fixture["writer_receipt_path"],
                contract=contract,
                cleanup_local=False,
            )
            self.assertEqual(archive_result["status"], "ARCHIVE_VERIFIED")

    def test_formal_ids_are_derived_from_writer_receipt_and_written_to_locator(self) -> None:
        _, package_receipt = create_conversation_package(
            self.state, self._request("formal-id-package", resolved=True)
        )
        manifest_path, manifest = freeze_nightly(
            self.state, self.repo, study_date="2026-08-27"
        )
        evidence_ref = {
            "package_id": package_receipt["package_id"],
            "package_sha256": package_receipt["package_sha256"],
            "pointer": "source.json#/identity/source_sentence",
            "kind": "source_text",
        }
        actions = {
            "schema_version": "english_sol_actions_v2",
            "action_set_id": "EN-ACTIONS-FORMAL-ID",
            "batch_id": manifest["batch_id"],
            "batch_manifest_sha256": file_sha256(manifest_path),
            "created_at": utc_now(),
            "producer": {"role": "sol_nightly_reviewer", "model": "gpt-5.6-sol", "prompt_version": "test"},
            "formal_write_count": 0,
            "formal_writeback": "none",
            "actions": [
                {
                    "action_id": "INSERT-001",
                    "action_type": "master_bank_insert",
                    "reason": "synthetic source-backed insert",
                    "evidence_refs": [evidence_ref],
                    "row": {
                        "id": "",
                        "date": "2026-08-27",
                        "type": "词组",
                        "item": "open to dispute",
                        "source_article": "RAW-ARTICLE-20260827-001",
                        "source_sentence": "The finding remains open to dispute.",
                        "meaning": "仍有争议",
                        "usage": "be open to dispute",
                        "writing_value": "一般",
                        "tags": "reading",
                        "review_note": "source-backed synthetic fixture",
                        "appear_count": 1,
                        "last_seen": "2026-08-27",
                    },
                }
            ],
            "unresolved": [],
        }
        actions_path = self.root / "formal-id-actions.json"
        atomic_write_json(actions_path, actions)
        writer_receipt_path, writer_receipt = self._apply_with_support_fixture(
            self.state,
            self.repo,
            manifest_path=manifest_path,
            actions_path=actions_path,
            authorization=manifest["batch_id"],
        )
        assigned_id = writer_receipt["action_results"][0]["assigned_id"]
        self._refresh_support_fixture(
            self.state,
            self.repo,
            manifest_path,
            writer_receipt_path,
        )
        support_query = query_sentence_support(
            self.state,
            source_id="RAW-ARTICLE-20260827-001",
            sentence_id="S03",
        )
        self.assertEqual(support_query["status"], "ready")
        support_record = support_query["records"][0]["record"]
        self.assertEqual(support_record["formal_refs"]["vocabulary"], [assigned_id])
        self.assertNotIn("formal_content", support_record)
        self.assertNotIn("formal_row_sha256", support_record)
        _, post_commit_freeze = freeze_nightly(
            self.state, self.repo, study_date="2026-08-27"
        )
        self.assertEqual(post_commit_freeze["package_ids"], [])
        self.assertEqual(post_commit_freeze["status"], "NOOP")
        archive_root = self.root / "T9-Data"
        sentinel = archive_root / "00_迁移管理" / "状态" / "volume-sentinel.json"
        sentinel.parent.mkdir(parents=True)
        rejected = self.root / "T9-Data 1"
        sentinel.write_text(
            json.dumps(
                {
                    "volume_name": "T9-Data",
                    "volume_uuid": "TEST-UUID",
                    "expected_mount_point": str(archive_root),
                    "stop_if_mount_suffix_exists": str(rejected),
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        contract = VolumeContract(
            archive_root=archive_root,
            sentinel_sha256=file_sha256(sentinel),
            volume_uuid="TEST-UUID",
            rejected_mount_path=rejected,
        )
        result = archive_committed_batch(
            self.state,
            self.repo,
            manifest_path=manifest_path,
            writer_receipt_path=writer_receipt_path,
            contract=contract,
            cleanup_local=False,
        )
        self.assertEqual(result["package_results"][0]["formal_ids"], [assigned_id])
        locator = Path(result["package_results"][0]["locator_path"]).read_text()
        self.assertIn(assigned_id, locator)

    def test_archive_fault_boundaries_resume_without_reapplying_formal_writer(self) -> None:
        fault_points = [
            "after_stage_verify",
            "after_locator",
            "after_archive_receipt",
            "after_cleanup_intent",
            "after_pointer",
            "after_local_delete",
        ]
        for index, fault_at in enumerate(fault_points, start=1):
            with self.subTest(fault_at=fault_at), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                repo = root / "repo"
                state = repo / "intake"
                bank = repo / "bank"
                bank.mkdir(parents=True)
                (bank / "master_bank.csv").write_text(",".join(MASTER_HEADER) + "\n", encoding="utf-8")
                (bank / "mastered_items.csv").write_text(",".join(MASTERED_HEADER) + "\n", encoding="utf-8")
                (bank / "sentence_patterns.md").write_text("# Sentence Patterns\n", encoding="utf-8")
                _, package_receipt = create_conversation_package(
                    state, self._request(f"fault-{index}", resolved=True)
                )
                manifest_path, manifest = freeze_nightly(state, repo, study_date="2026-08-27")
                evidence_ref = {
                    "package_id": package_receipt["package_id"],
                    "package_sha256": package_receipt["package_sha256"],
                    "pointer": "conversation.json#/messages/0",
                    "kind": "user_message",
                }
                actions = {
                    "schema_version": "english_sol_actions_v2",
                    "action_set_id": f"EN-ACTIONS-FAULT-{index}",
                    "batch_id": manifest["batch_id"],
                    "batch_manifest_sha256": file_sha256(manifest_path),
                    "created_at": utc_now(),
                    "producer": {"role": "sol_nightly_reviewer", "model": "gpt-5.6-sol", "prompt_version": "test"},
                    "formal_write_count": 0,
                    "formal_writeback": "none",
                    "actions": [
                        {
                            "action_id": f"SKIP-{index}",
                            "action_type": "skip_duplicate",
                            "reason": "synthetic completed disposition",
                            "evidence_refs": [evidence_ref],
                            "target": "master_bank",
                            "item": "open to dispute",
                        }
                    ],
                    "unresolved": [],
                }
                actions_path = root / "actions.json"
                atomic_write_json(actions_path, actions)
                writer_receipt_path, _ = self._apply_with_support_fixture(
                    state,
                    repo,
                    manifest_path=manifest_path,
                    actions_path=actions_path,
                    authorization=manifest["batch_id"],
                )
                self._refresh_support_fixture(
                    state,
                    repo,
                    manifest_path,
                    writer_receipt_path,
                )
                writer_sha = file_sha256(writer_receipt_path)
                archive_root = root / "T9-Data"
                sentinel = archive_root / "00_迁移管理" / "状态" / "volume-sentinel.json"
                sentinel.parent.mkdir(parents=True)
                rejected = root / "T9-Data 1"
                sentinel.write_text(
                    json.dumps(
                        {
                            "volume_name": "T9-Data",
                            "volume_uuid": "TEST-UUID",
                            "expected_mount_point": str(archive_root),
                            "stop_if_mount_suffix_exists": str(rejected),
                        },
                        sort_keys=True,
                    ),
                    encoding="utf-8",
                )
                contract = VolumeContract(
                    archive_root=archive_root,
                    sentinel_sha256=file_sha256(sentinel),
                    volume_uuid="TEST-UUID",
                    rejected_mount_path=rejected,
                )
                with self.assertRaises(SimulatedArchiveFailure):
                    archive_committed_batch(
                        state,
                        repo,
                        manifest_path=manifest_path,
                        writer_receipt_path=writer_receipt_path,
                        contract=contract,
                        cleanup_local=True,
                        fault_at=fault_at,
                    )
                locator = repo / "wiki" / "raw_archives" / f"{package_receipt['package_id']}.md"
                cleanup_intent = state / "cleanup-intents" / "2026-08-27" / f"{package_receipt['package_id']}.json"
                pointer = state / "archive-pointers" / "2026-08-27" / f"{package_receipt['package_id']}.json"
                cleanup_receipt_before_resume = state / "receipts" / "archive-cleanup" / "2026-08-27" / f"{package_receipt['package_id']}.json"
                if fault_at in {"after_cleanup_intent", "after_pointer", "after_local_delete"}:
                    self.assertTrue(cleanup_intent.is_file())
                if fault_at in {"after_pointer", "after_local_delete"}:
                    self.assertTrue(pointer.is_file())
                if fault_at == "after_local_delete":
                    self.assertFalse(Path(package_receipt["package_path"]).exists())
                    self.assertFalse(cleanup_receipt_before_resume.exists())
                locator_bytes = locator.read_bytes() if locator.exists() else None
                result = archive_committed_batch(
                    state,
                    repo,
                    manifest_path=manifest_path,
                    writer_receipt_path=writer_receipt_path,
                    contract=contract,
                    cleanup_local=True,
                )
                self.assertEqual(result["status"], "COMPLETE")
                self.assertEqual(file_sha256(writer_receipt_path), writer_sha)
                if locator_bytes is not None:
                    self.assertEqual(locator.read_bytes(), locator_bytes)
                self.assertFalse(Path(package_receipt["package_path"]).exists())
                cleanup_receipt = Path(result["cleanup_results"][0]["cleanup_receipt_path"])
                self.assertEqual(json.loads(cleanup_receipt.read_text())["status"], "PASS")


if __name__ == "__main__":
    unittest.main()
