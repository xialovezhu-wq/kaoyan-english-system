from __future__ import annotations

import copy
import json
import unittest
from unittest.mock import patch

from english_pipeline.backlog import build_backlog_plan, execute_backlog_plan
from english_pipeline.errors import ValidationError
from english_pipeline.learning_state import validate_learning_event
from english_pipeline.packages import (
    create_conversation_package,
    validate_conversation_package,
    validate_evidence_refs,
)
from english_pipeline.sources import resolve_article_source
from english_pipeline.util import file_sha256
from english_pipeline.vocab_handoff import create_vocab_handoff
from tests.english_pipeline import test_backlog_gate as _backlog_gate
from tests.english_pipeline import test_direct_packages as _direct_packages


class CaptureBoundaryProperties(unittest.TestCase):
    """Independent synthetic checks for three unbound historical boundary cases."""

    def setUp(self):
        self.fixture = _direct_packages.DirectConversationPackageTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.repo, self.state = self.fixture.repo, self.fixture.state

    def _dated_event(self, *, source_id: str, unit_id: str, observed_at: str, response: str) -> dict:
        return {
            "event_key": "DATE01-SYNTHETIC",
            "kind": "review",
            "origin": "daily",
            "task_id": None,
            "source_commit": None,
            "source_id": source_id,
            "unit_id": unit_id,
            "bank_ids": [],
            "sentence_pattern_ids": [],
            "concept_ids": [],
            "observed_at": observed_at,
            "outcome": "unresolved",
            "hint_dependence": "not_observed",
            "reasoning_status": "not_observed",
            "user_response": response,
            "reasoning": "",
            "correction": "",
        }

    def test_example_marker_survives_wrapping_and_is_not_learner_evidence(self):
        for location in ("request", "source"):
            request = self.fixture._request("example-" + location, resolved=True)
            target = request if location == "request" else request["source"]
            target["example_only"] = True
            with self.subTest(location=location), self.assertRaises(ValidationError):
                create_conversation_package(self.state, request)

        request = self.fixture._request("annotated", resolved=True)
        request["conversation"][0]["metadata"] = {"learning_evidence": False}
        package, receipt = create_conversation_package(self.state, request)
        record = {k: receipt[k] for k in ("package_id", "package_sha256")}
        ref = dict(record, pointer="conversation.json#/messages/0", kind="user_message")
        with self.assertRaises(ValidationError):
            validate_evidence_refs([ref], [dict(record, path=str(package))])
        other = dict(ref, pointer="conversation.json#/messages/2")
        self.assertTrue(validate_evidence_refs([other], [dict(record, path=str(package))]))

    def test_cap01_attachment_revision_mismatch_is_rejected_only_when_version_is_declared(self):
        image = self.fixture.root / "revision.bin"
        image.write_bytes(b"AAAA")
        expected = file_sha256(image)
        request = self.fixture._request("CAP01-original", resolved=True)
        request["attachments"] = [{
            "path": str(image),
            "role": "question_image",
            "expected_sha256": expected,
        }]
        package, receipt = create_conversation_package(self.state, request)
        manifest = validate_conversation_package(package)
        self.assertEqual(manifest["attachments"][0]["sha256"], expected)
        self.assertEqual((package / manifest["attachments"][0]["path"]).read_bytes(), b"AAAA")

        image.write_bytes(b"BBBB")  # same length, different revision
        changed = copy.deepcopy(request)
        changed.update(idempotency_key="CAP01-replaced", segment_key="CAP01-replaced")
        changed["thread_ref"] = "thread:CAP01-replaced"
        package_paths_before = set(self.state.glob("packages/*/*"))
        with self.assertRaises(ValidationError):
            create_conversation_package(self.state, changed)
        self.assertEqual(set(self.state.glob("packages/*/*")), package_paths_before)

        unpinned = copy.deepcopy(changed)
        unpinned["idempotency_key"] = "CAP01-unpinned"
        unpinned["segment_key"] = "CAP01-unpinned"
        unpinned["thread_ref"] = "thread:CAP01-unpinned"
        unpinned["attachments"][0].pop("expected_sha256")
        replacement, replacement_receipt = create_conversation_package(self.state, unpinned)
        self.assertEqual(
            validate_conversation_package(replacement)["attachments"][0]["sha256"],
            file_sha256(image),
        )
        self.assertNotEqual(receipt["package_id"], replacement_receipt["package_id"])
        image.write_bytes(b"CCCC")
        third = copy.deepcopy(unpinned)
        third["idempotency_key"] = "CAP01-third"
        third["segment_key"] = "CAP01-third"
        third["thread_ref"] = "thread:CAP01-third"
        third_root, third_receipt = create_conversation_package(self.state, third)
        third_manifest = validate_conversation_package(third_root)
        third_attachment = third_manifest["attachments"][0]
        self.assertEqual(third_attachment["sha256"], file_sha256(image))
        self.assertEqual((third_root / third_attachment["path"]).read_bytes(), b"CCCC")
        self.assertNotIn(third_receipt["package_id"], {receipt["package_id"], replacement_receipt["package_id"]})

    def test_date01_cross_midnight_event_requires_exact_user_message_timestamp(self):
        study_date = "2026-11-20"
        observed_at = "2026-11-21T00:01:00+08:00"
        request = self.fixture._request("DATE01-cross-midnight", resolved=True)
        request.update(
            capture_mode="independent_unit",
            occurred_at="2026-11-21T00:02:00+08:00",
            study_date=study_date,
            conversation=[
                {
                    "role": "user",
                    "content": "跨日实际观察。",
                    "created_at": "2026-11-20T23:59:00+08:00",
                },
                {
                    "role": "assistant",
                    "content": "跨日后给出提示。",
                    "created_at": "2026-11-21T00:00:00+08:00",
                },
                {
                    "role": "user",
                    "content": "跨日实际观察。",
                    "created_at": observed_at,
                },
            ],
        )
        package, receipt = create_conversation_package(self.state, request)
        documents = [{
            "path": str(package),
            "package_id": receipt["package_id"],
            "package_sha256": receipt["package_sha256"],
        }]
        user_ref = {
            "package_id": receipt["package_id"],
            "package_sha256": receipt["package_sha256"],
            "pointer": "conversation.json#/messages/2",
            "kind": "user_message",
        }
        resolved = validate_evidence_refs([user_ref], documents)
        identity = json.loads((package / "source.json").read_text())["identity"]
        event = self._dated_event(
            source_id=identity["source_id"],
            unit_id=identity["sentence_id"],
            observed_at=observed_at,
            response="跨日实际观察。",
        )
        self.assertEqual(
            validate_learning_event(
                event, resolved, study_date=study_date, package_documents=documents
            ),
            "answer_free",
        )

        assistant_ref = {**user_ref, "pointer": "conversation.json#/messages/1", "kind": "assistant_message"}
        with self.assertRaises(ValidationError):
            validate_learning_event(
                event,
                validate_evidence_refs([assistant_ref], documents),
                study_date=study_date,
                package_documents=documents,
            )
        wrong_user_ref = {**user_ref, "pointer": "conversation.json#/messages/0"}
        with self.assertRaisesRegex(ValidationError, "exact bound user timestamp"):
            validate_learning_event(
                event,
                validate_evidence_refs([wrong_user_ref], documents),
                study_date=study_date,
                package_documents=documents,
            )

    def test_voc04_mixed_route_pending_package_blocks_handoff(self):
        fixture = _backlog_gate.BacklogGateTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        article = fixture.repo / "articles/2026-04-24-article.md"
        article.parent.mkdir(parents=True, exist_ok=True)
        article.write_text("A source sentence.\n", encoding="utf-8")
        binding = resolve_article_source(fixture.repo, "articles/2026-04-24-article.md")

        def package(key: str, route: str) -> dict:
            _, receipt = create_conversation_package(fixture.state, {
                "idempotency_key": key,
                "segment_key": key,
                "thread_ref": "thread:" + key,
                "occurred_at": "2026-08-25T09:00:00+08:00",
                "source": {
                    "source_id": binding["source_id"],
                    "source_hash": binding["source_hash"],
                    "source_article": "articles/2026-04-24-article.md",
                    "source_kind": "article",
                    "answer_exposure": "answer_free",
                    "review_route": route,
                    "sentence_id": "S01",
                    "source_sentence": "A source sentence.",
                },
                "conversation": [
                    {"role": "user", "content": "Synthetic user response."},
                    {"role": "assistant", "content": "Synthetic teaching."},
                ],
            })
            return receipt

        web = package("VOC04-web-complete", "web")
        local = package("VOC04-local-pending", "local")
        contract = fixture._volume_contract()
        with patch("english_pipeline.web_review_gate.managed_package", return_value=False):
            plan_path, plan = build_backlog_plan(
                fixture.state,
                fixture.repo,
                cutoff_date="2026-08-25",
                package_ids=[web["package_id"]],
                include_legacy_audit=False,
            )
            execution = execute_backlog_plan(
                fixture.state,
                fixture.repo,
                plan_path=plan_path,
                actions_provider=fixture._actions_provider(set()),
                archive_contract=contract,
                apply=True,
                authorization=plan["plan_id"],
            )
        self.assertEqual(execution["global_gate"]["status"], "COMPLETE")
        with self.assertRaisesRegex(ValidationError, local["package_id"]):
            create_vocab_handoff(
                fixture.repo,
                fixture.state,
                source_id=binding["source_id"],
                archive_contract=contract,
            )
        self.assertEqual(list((fixture.state / "vocab-handoffs").rglob("*.json")), [])
        self.assertEqual(list((fixture.state / "receipts/completion").rglob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
