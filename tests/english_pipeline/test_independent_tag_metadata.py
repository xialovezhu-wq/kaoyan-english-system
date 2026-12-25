"""Check independent-use tags before a new formal action, preserving old receipts."""

import tempfile
import unittest
from pathlib import Path

from english_pipeline.errors import ValidationError
from english_pipeline.packages import create_conversation_package, validate_receipt_resolved_evidence
from english_pipeline.util import file_sha256, load_json, object_sha256
from english_pipeline.writer import validate_sol_actions


TAG = "independent_correct_use"


class IndependentTagTests(unittest.TestCase):
    def test_new_actions_require_an_exact_tag_without_reinterpreting_a_receipt(self):
        cases = [
            (TAG, True), ([TAG], True), (["review", TAG], True),
            ("not_" + TAG, False), (TAG + "_draft", False), (TAG.upper(), False),
            ([TAG + "_draft"], False), ([TAG, False], False), ({TAG: False}, False),
            (None, False), (0, False), (False, False), ([], False),
        ]
        messages = [{"role": "user", "content": "My answer.", "metadata": {"evidence_tags": tags}}
                    for tags, _ in cases]
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        source = {"source_id": "lamp", "sentence_id": "S01", "source_kind": "article",
                  "source_hash": "a" * 64, "source_sentence": "A lamp.", "answer_exposure": "answer_free"}
        root, cap = create_conversation_package(Path(temp.name) / "intake", {
            "capture_mode": "independent_unit", "thread_ref": "fixture", "segment_key": "tags",
            "idempotency_key": "tags", "occurred_at": "2031-01-02T09:00:00Z",
            "source": source, "conversation": messages})
        identity = {k: cap[k] for k in ("package_id", "package_sha256")}
        manifest = {"schema_version": "english_nightly_manifest_v3", "batch_id": "fixture",
                    "package_sha256s": [identity["package_sha256"]], "package_documents": [{
                        **identity, "path": str(root), "manifest_sha256": file_sha256(root / "manifest.json")}]}
        digest = object_sha256(manifest)
        original = (root / "conversation.json").read_bytes()
        for i, (tags, valid) in enumerate(cases):
            for kind in ("user_message", TAG):
                with self.subTest(tags=tags, kind=kind):
                    ref = {**identity, "pointer": f"conversation.json#/messages/{i}", "kind": kind}
                    action = {"action_id": "one", "action_type": "skip_duplicate", "item": "lamp",
                              "target": "bank", "reason": "Same source.", "evidence_refs": [ref]}
                    doc = {"schema_version": "english_sol_actions_v2", "batch_id": "fixture",
                           "action_set_id": "draft", "batch_manifest_sha256": digest,
                           "created_at": "2031-01-02T09:00:00Z", "producer": {"role": "sol_nightly_reviewer"},
                           "formal_write_count": 0, "formal_writeback": "none", "actions": [action], "unresolved": []}
                    if kind == TAG and not valid:
                        with self.assertRaises(ValidationError):
                            validate_sol_actions(doc, manifest, digest)
                        continue
                    validate_sol_actions(doc, manifest, digest)
                    node = load_json(root / "conversation.json")["messages"][i]
                    binding = {**ref, "resolved_type": "conversation_message", "resolved_role": "user",
                               "resolved_node_sha256": object_sha256(node)}
                    self.assertEqual(action["_resolved_evidence"], [{"binding": binding, "value": node}])
                    validate_receipt_resolved_evidence({"action_results": [{
                        "result": "skipped", "evidence_refs": [ref], "resolved_evidence": [binding]}]}, manifest)
        self.assertEqual((root / "conversation.json").read_bytes(), original)
