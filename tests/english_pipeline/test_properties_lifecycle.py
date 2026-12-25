"""Lossless pending-key aggregation and recovery across overlapping operations."""

from copy import deepcopy
from itertools import permutations, product
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import memory_lifecycle as lifecycle
from english_pipeline import personal_summary
from english_pipeline.errors import IdempotencyConflict, ValidationError
from english_pipeline.util import atomic_write_json, bytes_sha256, file_sha256, object_sha256


POINT = "writing_skill:cohesion"
OTHER = "writing_skill:register"
FREE = "writing_skill:concession"
SUMMARY = "personal_summary"
INDEX = "memory_index"
TRANSACTION = "formal_transaction"


def receipt_orders():
    # An absent owner has no insertion position. A completed owner still has one.
    for phases in product((None, "ready", SUMMARY, INDEX), repeat=2):
        owners = [(rid, phase) for rid, phase in zip(("old-b", "old-a"), phases) if phase]
        yield from permutations(owners)


class PendingProjectionProperties(unittest.TestCase):
    def test_all_owner_orders_keep_every_live_id_and_only_its_own_keys(self):
        transactions = [ids for size in range(3) for ids in permutations(("tx-b", "tx-a"), size)]
        cases = overlaps = 0
        for tx, receipts, publication in product(transactions, receipt_orders(), (None, SUMMARY, INDEX)):
            cases += 1
            live = {rid: phase for rid, phase in receipts if phase != "ready"}
            overlaps += bool(tx and live)
            with self.subTest(tx=tx, receipts=receipts, publication=publication):
                owners = {
                    "pending_transactions": {
                        tid: {"affected_keys": [POINT, "word:river"], "unmapped_scope": False}
                        for tid in tx
                    },
                    "pending_receipts": {
                        rid: {"affected_keys": [POINT, "word:bank"],
                              "status": "ready" if phase == "ready" else "pending",
                              "pending_component": None if phase == "ready" else phase}
                        for rid, phase in receipts
                    },
                    "pending_publications": {
                        "pub": {"keys": [POINT, "word:shore"], "pending_component": publication}
                    } if publication else {},
                }
                # Each family also owns a private point. Its blocker must never leak to a sibling.
                expected = {}
                shared = {}
                if tx:
                    shared["transaction_ids"] = list(tx)
                    expected["word:river"] = {"reason": TRANSACTION, "transaction_ids": list(tx)}
                if live:
                    shared["receipt_ids"] = list(live)
                    expected["word:bank"] = {"reason": next(iter(live.values())), "receipt_ids": list(live)}
                if publication:
                    shared["publication_ids"] = ["pub"]
                    expected["word:shore"] = {"reason": publication, "publication_ids": ["pub"]}
                if shared:
                    reason = TRANSACTION if tx else next(iter(live.values()), publication)
                    expected[POINT] = {"reason": reason, **shared}

                # Serialization order of the three maps cannot decide blocker priority.
                for order in permutations(owners):
                    state = deepcopy({name: owners[name] for name in order})
                    state.update(pending_keys={FREE: {}}, global_pending=True)
                    for _ in range(2):
                        lifecycle._refresh_pending(state)
                        self.assertEqual(state, dict(owners, pending_keys=expected, global_pending=False), order)
        self.assertEqual((cases, overlaps), (375, 240))

    def test_unmapped_scope_blocks_globally_even_without_a_named_key(self):
        cases = 0
        for transaction, receipt, status in product((None, False, True), (None, False, True), ("ready", "pending")):
            cases += 1
            with self.subTest(transaction=transaction, receipt=receipt, status=status):
                intent = {} if transaction is None else {"unmapped_scope": transaction}
                debt = {} if receipt is None else {"unmapped_scope": receipt}
                state = {"pending_transactions": {"new": intent}, "pending_receipts": {"old": dict(debt, status=status)}}
                lifecycle._refresh_pending(state)
                self.assertEqual(state["pending_keys"], {})
                self.assertIs(state["global_pending"], transaction is not False or (status == "pending" and receipt is True))
        self.assertEqual(cases, 18)


def writer_receipt(letter, point):
    return {
        "schema_version": "english_apply_receipt_v1", "mode": "apply", "status": "APPLIED",
        "receipt_id": "EN-RECEIPT-" + letter * 16, "batch_id": "EN-BATCH-20261106-" + letter * 12,
        "completed_at": "2026-11-06T01:00:00Z", "formal_files_changed": True,
        "formal_prehashes": {"learning_events": bytes_sha256(b"")},
        "formal_posthashes": {"learning_events": bytes_sha256(letter.encode())},
        "manifest_sha256": object_sha256(["manifest", letter]), "actions_sha256": object_sha256(["actions", letter]),
        "package_ids": [], "package_sha256s": [], "package_dispositions": {},
        "action_results": [{"result": "applied", "writing_contract": "english-writing-observation/2",
                            "writing_binding": {"point_key": point}}],
    }


class RecoveryProperties(unittest.TestCase):
    def test_recover_and_resolve_the_new_intent_in_either_order(self):
        cases = 0
        for fault, resolution, recover_first in product(("build", "pages"), ("adopt", "rollback"), (False, True)):
            cases += 1
            with self.subTest(fault=fault, resolution=resolution, recover_first=recover_first), TemporaryDirectory() as tmp:
                self.exercise(Path(tmp), fault, resolution, recover_first)
        self.assertEqual(cases, 8)

    def exercise(self, repo, fault, resolution, recover_first):
        state = repo / "intake"
        atomic_write_json(state / "memory/enabled.json", {"enabled": True})
        old, new, other = (writer_receipt("A", POINT), writer_receipt("B", POINT), writer_receipt("C", OTHER))
        rid, tid, unrelated = (r["receipt_id"] for r in (old, new, other))
        receipt_path = state / "receipts/nightly/2026-11-06" / f"{rid}.json"
        atomic_write_json(receipt_path, old)
        verified = {"schema_version": "english_formal_receipt_validation_v1", "status": "PASS",
                    "subject": "english", "receipt_id": rid, "writer_receipt_sha256": file_sha256(receipt_path)}
        lifecycle.mark_formal_memory_pending(repo, state, old)
        lifecycle.mark_formal_memory_pending(repo, state, other)
        independent = lifecycle.read_lifecycle(state)["pending_receipts"][unrelated]

        record = {"schema_version": personal_summary.SCHEMA, "key": POINT, "episodes": [], "aliases": []}
        document = {"schema_version": personal_summary.SCHEMA, "records": [record]}
        plan = lifecycle.preflight_summary_memory(repo, state, document, {POINT: record}, formal_receipt=verified)
        pid = plan["publication_id"]
        lifecycle.stage_summary_memory(state, plan)
        digest = object_sha256(record)
        summary = state / "personal-summary"
        atomic_write_json(summary / "objects" / f"{digest}.json", record)
        pointer = summary / "current.json"
        atomic_write_json(pointer, {"routes": {personal_summary.key_hash(POINT): {"key": POINT, "sha256": digest}}})
        original_pointer = pointer.read_bytes()

        path = state / "nightly/2026-11-06" / new["batch_id"] / "transactions" / tid / "transaction.json"
        intent = {"receipt_id": tid, "batch_id": new["batch_id"], "study_date": "2026-11-06", "status": "prepared",
                  "formal_paths": {"learning_events": str((repo / "bank/learning_events.jsonl").resolve())},
                  "prehashes": new["formal_prehashes"], "proposed_hashes": new["formal_posthashes"]}
        fields = {k: new[k] for k in ("actions_sha256", "manifest_sha256", "action_results", "package_ids", "package_sha256s")}

        def pending(*, recovered=False, resolved=False):
            life = lifecycle.read_lifecycle(state)
            self.assertEqual(life["pending_receipts"][unrelated], independent)
            self.assertEqual(life["pending_receipts"][rid]["status"], "ready" if recovered else "pending")
            self.assertEqual(life["pending_receipts"][rid]["publications"], [pid])
            self.assertEqual(list(life["pending_publications"]), [] if recovered else [pid])
            self.assertEqual(list(life["pending_transactions"]), [] if resolved else [tid])
            adopted = resolved and resolution == "adopt"
            self.assertEqual(set(life["pending_receipts"]), {rid, unrelated} | ({tid} if adopted else set()))
            held = ([] if recovered else [rid]) + ([tid] if adopted else [])
            expected = {OTHER: {"reason": SUMMARY, "receipt_ids": [unrelated]}}
            reason = TRANSACTION if not resolved else INDEX if not recovered else SUMMARY
            if not resolved or held:
                entry = {"reason": reason}
                if not resolved:
                    entry["transaction_ids"] = [tid]
                    self.assertIs(life["pending_transactions"][tid]["formal_evidence"], False)
                if held:
                    entry["receipt_ids"] = held
                if not recovered:
                    entry["publication_ids"] = [pid]
                expected[POINT] = entry
            self.assertEqual(life["pending_keys"], expected)
            self.assertFalse(life["global_pending"])
            status = lifecycle.memory_closeout_status(state)
            self.assertEqual(status["pending_keys"], sorted(expected))
            self.assertEqual(status["pending_component"], reason)
            self.assertEqual(status["formal_write_count"], 0)
            for key in (POINT, OTHER, FREE):
                block = lifecycle.summary_read_block(state, key, digest, [])
                self.assertEqual(block, "memory_update_pending" if key in expected else None)
            self.assertEqual(pointer.read_bytes(), original_pointer)
            self.assertFalse((repo / "bank/learning_events.jsonl").exists())

        def resolve():
            if resolution == "adopt":
                return lifecycle.mark_formal_memory_pending(repo, state, new)
            rolled_back = dict(intent, status="recovered_rollback")
            return lifecycle.release_rolled_back_memory_intent(repo, state, path, rolled_back)

        def recover():
            result = lifecycle.recover_memory_closeout(repo, state, rid)
            self.assertEqual(result["status"], "ready")
            self.assertEqual([row["publication_id"] for row in result["recovered"]], [pid])
            self.assertEqual(result["formal_apply_invocation_count"], 0)

        with (patch("english_pipeline.memory_store.build_memory_projection",
                    return_value={"status": "ready", "generation": "fixture"}) as build,
              patch("english_pipeline.memory_store.export_safe_mirror", return_value={"status": "ready"}),
              patch("english_pipeline.memory_store.publish_managed_pages", return_value={"status": "published"}) as pages,
              patch("english_pipeline.writer.apply_nightly", side_effect=AssertionError("unexpected formal write"))):
            interrupted = build if fault == "build" else pages
            interrupted.side_effect = OSError("interrupted")
            result = lifecycle.finish_summary_memory(repo, state, pid)
            self.assertEqual((result["status"], result["pending_component"]), ("pending", INDEX))
            interrupted.side_effect = None
            self.assertEqual(lifecycle.read_lifecycle(state)["pending_keys"][POINT],
                             {"reason": INDEX, "receipt_ids": [rid], "publication_ids": [pid]})
            first = lifecycle.mark_transaction_memory_pending(repo, state, path, intent, **fields)
            self.assertEqual(first["formal_write_count"], 0)
            pending()
            before = lifecycle.read_lifecycle(state)
            self.assertEqual(lifecycle.mark_transaction_memory_pending(repo, state, path, intent, **fields), first)
            self.assertEqual(lifecycle.mark_formal_memory_pending(repo, state, old)["pending_component"], INDEX)
            with self.assertRaises(IdempotencyConflict):
                changed = dict(fields, actions_sha256=object_sha256("other actions"))
                lifecycle.mark_transaction_memory_pending(repo, state, path, intent, **changed)
            with self.assertRaises(ValidationError):
                lifecycle.mark_formal_memory_pending(repo, state, dict(new, batch_id=old["batch_id"]))
            self.assertEqual(lifecycle.read_lifecycle(state), before)

            if recover_first:
                recover()
                pending(recovered=True)
                resolve()
            else:
                resolve()
                pending(resolved=True)
                recover()
            pending(recovered=True, resolved=True)
            before = lifecycle.read_lifecycle(state)
            self.assertEqual(lifecycle.recover_memory_closeout(repo, state, rid)["recovered"], [])
            self.assertEqual(lifecycle.mark_formal_memory_pending(repo, state, old)["status"], "ready")
            self.assertEqual(resolve()["formal_write_count"], 0)
            self.assertEqual(lifecycle.read_lifecycle(state), before)
            self.assertEqual(build.call_count, 2)
