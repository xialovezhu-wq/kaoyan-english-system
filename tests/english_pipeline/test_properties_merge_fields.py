"""A sentence-pattern merge adds complete strings in the proposal's order."""

import tempfile
import unittest
from itertools import product
from pathlib import Path

from english_pipeline import writer
from english_pipeline.constants import MASTER_HEADER, MASTERED_HEADER, SP_FIELDS
from english_pipeline.errors import ValidationError
from english_pipeline.formal import serialize_csv
from english_pipeline.nightly import freeze_nightly
from english_pipeline.packages import create_conversation_package
from english_pipeline.util import atomic_write_json, bytes_sha256, file_sha256


DAY = "2025-01-01"
FIELDS = ("来源与示例", "常用变体", "相关词汇/搭配")


class MergeEntriesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.state = self.repo / "intake"
        bank = self.repo / "bank"
        bank.mkdir()
        (bank / "master_bank.csv").write_bytes(serialize_csv([], MASTER_HEADER))
        (bank / "mastered_items.csv").write_bytes(serialize_csv([], MASTERED_HEADER))
        self.card = dict.fromkeys(SP_FIELDS, "old")
        self.card.update({"结构拆解": ["old"], "来源与示例": ["old"], "use_count": 1, "last_used": DAY})
        self.patterns = bank / "sentence_patterns.md"
        self.patterns.write_text(writer._render_sp_card("SP-001", self.card), encoding="utf-8")
        create_conversation_package(self.state, {
            "idempotency_key": "sample", "segment_key": "sample", "thread_ref": "synthetic",
            "occurred_at": DAY + "T09:00:00+08:00", "capture_mode": "independent_unit",
            "source": {"source_id": "sample", "source_hash": "a" * 64, "source_kind": "article",
                       "sentence_id": "S01", "answer_exposure": "answer_free"},
            "conversation": [{"role": "user", "content": "First phrase. Second phrase."}],
        })
        self.frozen, self.manifest = freeze_nightly(self.state, self.repo, study_date=DAY)
        self.actions = self.repo / "proposal.json"

    def proposal(self, *changes):
        package, = self.manifest["package_documents"]
        ref = {"package_id": package["package_id"], "package_sha256": package["package_sha256"],
               "pointer": "conversation.json#/messages/0", "kind": "user_message"}
        return {
            "schema_version": "english_sol_actions_v2", "action_set_id": "test",
            "batch_id": self.manifest["batch_id"], "batch_manifest_sha256": file_sha256(self.frozen),
            "created_at": DAY + "T10:00:00+08:00", "formal_write_count": 0, "formal_writeback": "none",
            "producer": {"role": "sol_nightly_reviewer", "model": "fixture", "prompt_version": "test"},
            "actions": [{"action_type": "sentence_pattern_merge", "action_id": str(i), "reason": "Example",
                         "evidence_refs": [ref], "existing_sp_id": "SP-001", "additions": change}
                        for i, change in enumerate(changes)], "unresolved": [],
        }

    def test_reject_non_lists_and_non_string_entries_during_validation(self):
        malformed = ("xy", "", {}, {"x": "y"}, None, 2, False, [None], [["xy"]], ["xy", {}], [1], [True])
        for field, value in product(FIELDS, malformed):
            with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                writer.validate_sol_actions(self.proposal({field: value}), self.manifest, file_sha256(self.frozen))

    def test_invalid_later_merge_stops_before_dry_run_side_effects(self):
        def snapshot():
            return {p: p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}

        atomic_write_json(self.actions, self.proposal({"常用变体": ["whole"]}, {"来源与示例": "xy"}))
        before = snapshot()
        with self.assertRaises(ValidationError):
            writer.apply_nightly(self.state, self.repo, manifest_path=self.frozen, actions_path=self.actions)
        self.assertEqual(snapshot(), before)

    def test_preserve_whole_entries_first_occurrence_order_and_scalar_updates(self):
        changes = {field: [" Second phrase. ", "old", "", "First phrase.", "Second phrase."] for field in FIELDS}
        atomic_write_json(self.actions, self.proposal(
            {"来源与示例": []}, changes, changes, {"use_count_increment": 2, "last_used": "2025-01-02"},
        ))
        original = self.patterns.read_bytes()
        _, receipt = writer.apply_nightly(self.state, self.repo, manifest_path=self.frozen, actions_path=self.actions)
        expected = {**self.card, "来源与示例": ["old", "Second phrase.", "First phrase."],
                    "常用变体": "old；Second phrase.；First phrase.", "相关词汇/搭配": "old、Second phrase.、First phrase.",
                    "use_count": 3, "last_used": "2025-01-02"}
        merged = writer._render_sp_card("SP-001", expected).encode("utf-8")
        self.assertEqual(receipt["proposed_posthashes"]["sentence_patterns"], bytes_sha256(merged))
        self.assertEqual([r["result"] for r in receipt["action_results"]],
                         ["skipped", "would_apply", "skipped", "would_apply"])
        self.assertEqual(receipt["formal_write_count"], 0)
        self.assertEqual(self.patterns.read_bytes(), original)
