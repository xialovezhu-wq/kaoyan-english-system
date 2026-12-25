"""Only an indexed turn can supply conversation evidence."""

import itertools
import tempfile
import unittest
from pathlib import Path

from english_pipeline.errors import ValidationError
from english_pipeline.packages import (
    create_conversation_package, validate_evidence_refs, validate_receipt_resolved_evidence,
)
from english_pipeline.util import load_json, object_sha256


INDEPENDENT = "independent_correct_use"


class MessageEvidenceProperties(unittest.TestCase):
    def capture(self, mode, messages, attachments=()):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo = Path(temp.name)
        image = repo / "sample.pgm"
        if attachments:
            image.write_bytes(b"P5\n1 1\n255\n\x80")
        root, receipt = create_conversation_package(repo / "intake", {
            "capture_mode": mode, "idempotency_key": mode, "segment_key": mode,
            "thread_ref": "fixture", "occurred_at": "2031-01-02T09:00:00+08:00",
            "source": {"source_id": "LAMP", "source_hash": "a" * 64, "source_kind": "article",
                       "answer_exposure": "answer_free", "sentence_id": "S01",
                       "source_sentence": "The lamp is amber.", "details": {"item/number": 1}},
            "conversation": messages,
            "attachments": [{"role": role, "path": str(image), "mime_type": "image/x-portable-graymap"}
                            for role in attachments],
        })
        identity = {key: receipt[key] for key in ("package_id", "package_sha256")}
        return root, identity, [{**identity, "path": str(root)}]

    def test_nested_examples_are_not_turns_even_when_the_entire_message_matches(self):
        roles = ("user", "assistant")
        examples = [{"sequence": i, "role": role, "content": "Same text.", "attachment_refs": [],
                     "metadata": {"evidence_tags": [INDEPENDENT]}} for i, role in enumerate(roles, 1)]
        messages = [*examples, *[{"role": role, "content": "Teaching note.",
                                  "metadata": {"examples": examples}} for role in roles]]
        for mode in ("thread_segment", "independent_unit"):
            root, identity, docs = self.capture(mode, messages)
            turns = load_json(root / "conversation.json")["messages"]
            for parent, index, kind in itertools.product((2, 3), (0, 1), ("user_message", "assistant_message", INDEPENDENT)):
                with self.subTest(mode=mode, parent=parent, index=index, kind=kind):
                    self.assertEqual(turns[parent]["metadata"]["examples"][index], turns[index])
                    pointer = f"conversation.json#/messages/{parent}/metadata/examples/{index}"
                    with self.assertRaises(ValidationError):
                        validate_evidence_refs([{**identity, "pointer": pointer, "kind": kind}], docs)

    def test_mixed_evidence_keeps_original_order_roles_and_receipt_bindings(self):
        roles = ("question_image", "solution_image", "explanation_image",
                 "user_work_image", "source_article_image", "other_attachment")
        messages = [{"role": "user", "content": "First attempt."},
                    {"role": "assistant", "content": "Check the light."},
                    {"role": "user", "content": "Amber.", "metadata": {"evidence_tags": [INDEPENDENT]}}]
        for mode in ("thread_segment", "independent_unit"):
            with self.subTest(mode=mode):
                root, identity, docs = self.capture(mode, messages, roles)
                turns = load_json(root / "conversation.json")["messages"]
                attached = load_json(root / "manifest.json")["attachments"]
                cases = [
                    ("conversation.json#/messages/2", INDEPENDENT, "conversation_message", "user", turns[2]),
                    ("source.json#/identity/details/item~1number", "source_text", "source_value", "source_text", 1),
                    ("conversation.json#/messages/0", "user_message", "conversation_message", "user", turns[0]),
                    ("conversation.json#/messages/1", "assistant_message", "conversation_message", "assistant", turns[1]),
                    *[(f"manifest.json#/attachments/{i}", role, "attachment", role, attached[i])
                      for i, role in enumerate(roles)],
                ]
                refs = [{**identity, "pointer": ptr, "kind": kind} for ptr, kind, *_ in cases]
                bindings = [{**ref, "resolved_type": node_type, "resolved_role": role,
                             "resolved_node_sha256": object_sha256(node)}
                            for ref, (_, _, node_type, role, node) in zip(refs, cases, strict=True)]
                self.assertEqual(validate_evidence_refs(refs, docs), [
                    {"binding": binding, "value": case[-1]} for binding, case in zip(bindings, cases, strict=True)])
                receipt = {"action_results": [{"result": "skipped", "evidence_refs": refs,
                                               "resolved_evidence": bindings}]}
                validate_receipt_resolved_evidence(receipt, {"package_documents": docs})
                bindings[0]["resolved_role"] = "assistant"
                with self.assertRaises(ValidationError):
                    validate_receipt_resolved_evidence(receipt, {"package_documents": docs})
