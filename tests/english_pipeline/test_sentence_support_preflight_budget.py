"""Preflight must account for each intermediate source pointer, including replacements."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from english_pipeline import sentence_support as support
from english_pipeline.errors import ValidationError
from english_pipeline.util import canonical_bytes, file_sha256, sentence_sha256

DAY = "2024-01-01"
BATCH = "EN-BATCH-20240101-AAAAAAAAAAAA"
DIGEST = "a" * 64


def identity(source, unit, text="Synthetic signal."):
    return {"source_id": source, "source_hash": DIGEST, "segment_type": "sentence", "segment_id": unit,
            "sentence_id": unit, "paragraph_id": None, "question_id": None, "knowledge_point_id": None,
            "source_kind": "article", "answer_exposure": "answer_free", "source_sentence": text,
            "sentence_sha256": sentence_sha256(text)}


def published(source, unit, text="Synthetic signal.", size=3000):
    data = identity(source, unit, text)
    return {"support_key": support._support_key(data), "record_kind": "sentence", "status": "ready",
            "source_identity": data, "record_path": f"sentence-support/objects/{DIGEST}.json",
            "record_sha256": DIGEST, "record_bytes": size, "history_complete_through": DAY,
            "latest_refresh_study_date": DAY, "history_coverage_status": "complete_local_date"}


def source_bytes(source, rows):
    # Independent oracle: encode the complete output, with the published path and newline.
    return len(canonical_bytes({"schema_version": "english_sentence_support_source_pointer_v1",
                                "lookup_sha256": DIGEST, "source_id": source, "entry_count": len(rows),
                                "entries": rows, "updated_batch_id": BATCH, "pointer_payload_sha256": DIGEST})) + 1


def prior_for_size(source, additions, target):
    base = [published(source, f"OLD{i:02d}", "x", size=11000) for i in range(16)]
    extra, tail = divmod(target - source_bytes(source, base + additions), len(base))
    return [published(source, f"OLD{i:02d}", "x" * (1 + extra + (i < tail)), size=11000)
            for i in range(len(base))]


class SourcePreflightTests(unittest.TestCase):
    def preview(self, prior, changes):
        """Only the validated inputs are supplied. Run real record projection and receipt creation."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest, proposal, dry = (root / name for name in ("manifest", "proposal", "dry"))
            rows = []
            for number, (source, unit, text) in enumerate(changes):
                data = identity(source, unit, text if text is not None else "Protected source.")
                if text is None:
                    data["answer_exposure"] = "protected"
                rows.append({"package_id": f"EN-PKG-20240101-{number:016X}", "package_sha256": DIGEST,
                             "source_identity": data, "record_kind": "sentence" if text else "protected_sidecar",
                             "history_episodes": [], "teaching_cues": {key: [] for key in support._CUE_FIELDS},
                             "vocabulary_candidates": [], "evidence_refs": [],
                             "paragraph_context": {"text": None, "locator": None, "evidence_refs": []}})
            ids = [row["package_id"] for row in rows]
            manifest.write_bytes(canonical_bytes({
                "schema_version": "english_nightly_manifest_v3", "study_date": DAY, "batch_id": BATCH,
                "package_ids": ids, "postformal_contract_version": "sentence-support-v1",
                "required_postformal_closures": ["sentence_support"],
                "sentence_support_history_scope": {"mode": "full_local_date", "selected_package_ids": ids,
                                                   "all_local_package_ids": ids},
            }))
            proposal.write_bytes(b"{}")
            dry.write_bytes(canonical_bytes({"mode": "dry_run", "status": "DRY_RUN_NO_ACTION",
                                             "manifest_sha256": file_sha256(manifest), "action_set_id": "set",
                                             "actions_sha256": DIGEST, "receipt_id": "EN-RECEIPT-" + "A" * 16}))

            def existing(roots, source):
                return {"entries": prior[source]} if source in prior else None

            with patch.object(support, "_validate_proposal", return_value=({"expected_index_sha256": None}, rows)), \
                    patch.object(support, "_validate_closed_current_generation", return_value=root), \
                    patch.object(support, "_load_source_pointer_from_chain", side_effect=existing):
                try:
                    _, receipt = support.preflight_sentence_support(
                        root, manifest_path=manifest, proposal_path=proposal, dry_run_receipt_path=dry,
                        expected_completed_ids=set(ids))
                except ValidationError:
                    self.assertFalse(support.support_preflight_receipt_path(root, DAY, BATCH).exists())
                    raise
                self.assertEqual(receipt["record_count"], len(rows))
                self.assertEqual(receipt["formal_write_count"], 0)
                self.assertEqual(receipt["status"], "PASS")
                return [row["projected_record_bytes"] for row in receipt["projected_records"]]

    def test_record_count_is_per_source_and_per_distinct_sentence(self):
        prior = {source: [published(source, f"S{i}") for i in range(127)] for source in ("A", "B")}
        a = ("A", "NEW", "One signal.")
        for extra in ([], [a], [a, a], [a, ("B", "NEW", "Two signals.")],
                      [a, ("A", "SIDE", None)]):
            with self.subTest(extra=extra):
                self.preview(prior, extra)
        with self.assertRaises(ValidationError):
            self.preview(prior, [a, ("A", "SECOND", "Another signal.")])

    def test_source_bytes_use_final_paths_and_count_utf8_and_escaping(self):
        source = 'Reading "A" · 例'
        addition = ("S01", "S02")
        text = 'A "signal" at the café.'
        new = [published(source, unit, text) for unit in addition]
        for delta in (-1, 0, 1):
            with self.subTest(delta=delta):
                target = support.MAX_SOURCE_POINTER_BYTES + delta
                prior = prior_for_size(source, new, target)
                self.assertEqual(source_bytes(source, prior + new), target)
                changes = [(source, unit, text) for unit in addition]
                if delta > 0:
                    with self.assertRaises(ValidationError):
                        self.preview({source: prior}, changes)
                else:
                    self.preview({source: prior}, changes)

    def test_second_update_uses_published_previous_locator_at_a_digit_boundary(self):
        # A 10,005-byte preflight record becomes 9,995 bytes in objects/.
        small = self.preview({}, [("A", "NEW", "x")] * 2)
        text = "x" * (1 + 10005 - small[1])
        final = published("A", "NEW", text, size=9995)
        prior = prior_for_size("A", [final], support.MAX_SOURCE_POINTER_BYTES)
        self.assertEqual(source_bytes("A", prior + [final]), support.MAX_SOURCE_POINTER_BYTES)
        sizes = self.preview({"A": prior}, [("A", "NEW", text)] * 2)
        self.assertEqual(sizes[1], 10005)

    def test_earlier_overflow_cannot_be_hidden_by_a_later_shrink(self):
        new = published("A", "NEW")
        prior = {"A": prior_for_size("A", [new], support.MAX_SOURCE_POINTER_BYTES + 1)}
        grow = ("A", "NEW", "Synthetic signal.")
        shrink = ("A", "OLD00", "Shorter signal.")
        with self.assertRaises(ValidationError):
            self.preview(prior, [grow, shrink])
        self.preview(prior, [shrink, grow])
