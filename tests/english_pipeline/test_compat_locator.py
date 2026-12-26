"""Resume only a byte-exact historical locator interrupted before the archive receipt."""
import os
from pathlib import Path
import socket
import unittest
from unittest.mock import patch

from english_pipeline import archive, backlog
from english_pipeline.errors import IdempotencyConflict, ValidationError
from english_pipeline.util import atomic_write_json, file_sha256, load_json
from tests.english_pipeline import test_direct_packages as native


class InterruptedLocatorTests(unittest.TestCase):
    def setUp(self):
        case = native.DirectConversationPackageTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        self.enterContext(patch.dict(os.environ, {"HOME": str(case.root)}, clear=True))
        for owner, name in ((socket.socket, "connect"), (socket, "getaddrinfo")):
            self.enterContext(patch.object(owner, name, side_effect=AssertionError("offline fixture")))
        request = case._request("locator", resolved=True)
        request["source"]["unit_id"] = "UNIT-17"
        with patch.object(case, "_request", return_value=request):
            fixture = case._completed_receipt_fixture(case.root / "batch", "locator")
        self.state = fixture["state"]
        batch = fixture["manifest"]
        self.day, self.pid = batch["study_date"], batch["package_ids"][0]
        self.writer = fixture["writer_receipt_path"]
        self.writer_hash = file_sha256(self.writer)
        self.local = Path(fixture["package_receipt"]["package_path"])
        self.intent = self.state / "archive-intents" / self.day / (batch["batch_id"] + ".json")
        self.receipt = self.state / "receipts/archive" / self.day / self.intent.name
        self.locator = fixture["repo"] / "wiki/raw_archives" / (self.pid + ".md")
        volume = case.root / "volume"
        sentinel = volume / "identity.json"
        atomic_write_json(sentinel, dict(volume_name="fixture", volume_uuid="fixture"))
        self.archived = volume / "english" / self.day / self.pid
        contract = archive.VolumeContract(
            archive_root=volume, subject_relative_root=Path("english"),
            sentinel_relative_path=Path(sentinel.name), sentinel_sha256=file_sha256(sentinel),
            volume_name="fixture", volume_uuid="fixture", rejected_mount_path=case.root / "missing",
        )
        self.args = dict(state_dir=self.state, repo_root=fixture["repo"], contract=contract,
                         manifest_path=fixture["manifest_path"], writer_receipt_path=self.writer)
        with self.assertRaises(archive.SimulatedArchiveFailure):
            archive.archive_committed_batch(**self.args, fault_at="after_locator")
        self.assertFalse(self.receipt.exists())
        self.current = self.locator.read_bytes()
        self.assertEqual(self.current.count(b'  - "UNIT-17"\n'), 1)
        self.previous = self.current.replace(b'  - "UNIT-17"\n', b"")

    def legacy(self):
        # Recreate exactly the two output differences from the prior writer.
        intent = load_json(self.intent)
        self.assertEqual(intent.pop("locator_policy"), "include_unit_id_v1")
        atomic_write_json(self.intent, intent)
        self.locator.write_bytes(self.previous)

    def reject(self):
        before = self.locator.read_bytes()
        with self.assertRaises((IdempotencyConflict, ValidationError)):
            archive.archive_committed_batch(**self.args)
        self.assertFalse(self.receipt.exists())
        self.assertTrue(self.local.is_dir())
        self.assertEqual(self.locator.read_bytes(), before)
        self.assertEqual(file_sha256(self.writer), self.writer_hash)

    def test_exact_old_locator_preserves_its_bytes_and_receipt_keys_through_cleanup_and_retry(self):
        self.legacy()
        intent_hash = file_sha256(self.intent)
        original = archive._tree_hashes(self.local)
        with self.assertRaises(archive.SimulatedArchiveFailure):
            archive.archive_committed_batch(**self.args, fault_at="after_archive_receipt")
        receipt = load_json(self.receipt)
        row, = receipt["package_results"]
        self.assertEqual(row["retrieval_keys"], sorted([self.pid, self.day, "RAW-ARTICLE-20260827-001", "S03"]))
        self.assertEqual(row["locator_sha256"], file_sha256(self.locator))
        self.assertEqual(receipt["archive_intent_sha256"], intent_hash)
        first_hash = file_sha256(self.receipt)
        for _ in range(2):
            result = archive.archive_committed_batch(**self.args)
            self.assertEqual(result["status"], "COMPLETE")
            self.assertEqual(result["formal_write_count"], 0)
            self.assertEqual(self.locator.read_bytes(), self.previous)
            self.assertEqual(file_sha256(self.receipt), first_hash)
            self.assertEqual(file_sha256(self.writer), self.writer_hash)
            self.assertEqual(archive._tree_hashes(self.archived), original)
            self.assertIsNotNone(backlog._trusted_consumed_pointer(self.state, self.day, self.pid))

    def test_current_intent_cannot_resume_a_locator_without_its_new_unit_key(self):
        self.locator.write_bytes(self.previous)
        self.reject()
        self.locator.write_bytes(self.current)
        result = archive.archive_committed_batch(**self.args)
        self.assertIn("UNIT-17", result["package_results"][0]["retrieval_keys"])

    def test_legacy_intent_cannot_authorize_any_other_old_locator_or_different_archive(self):
        self.legacy()
        for altered in (
            self.previous + b"changed\n",
            self.previous.replace(b'  - "S03"\n', b""),
            self.previous.replace(b"RAW-ARTICLE-20260827-001", b"RAW-ARTICLE-20260827-002"),
            self.previous.replace(b"archive_verified_at: \"", b"archive_verified_at: \"other-"),
            self.previous.replace(b"raw_archive_manifest_sha256: \"", b"raw_archive_manifest_sha256: \"0"),
        ):
            self.assertNotEqual(altered, self.previous)
            self.locator.write_bytes(altered)
            self.reject()
        self.locator.write_bytes(self.previous)
        (self.archived / "unexpected").write_bytes(b"different archive")
        self.reject()

    def test_absent_legacy_locator_is_created_with_current_keys(self):
        self.legacy()
        self.locator.unlink()
        result = archive.archive_committed_batch(**self.args)
        self.assertEqual(self.locator.read_bytes(), self.current)
        self.assertIn("UNIT-17", result["package_results"][0]["retrieval_keys"])
