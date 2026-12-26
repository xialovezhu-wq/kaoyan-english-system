"""Reopen exact messages from sealed, synthetic packages on a temporary volume."""
import json
import tempfile
import unittest
from pathlib import Path

from english_pipeline import archive, reading_preparation
from english_pipeline.errors import ValidationError
from english_pipeline.packages import create_conversation_package
from english_pipeline.util import atomic_write_json, file_sha256, load_json, text_sha256
from tests.english_pipeline import test_properties_reading as reading_fixtures
from tests.english_pipeline.cold_fixture import install_cold_fixture


IMAGE = "data:image/png;base64,U1lOVEhFVElDLUlNQUdF"
PRIVATE = "synthetic-publisher-annotation"
PLAIN = "The café opens on Mondays.\nThe sign is blue."


class ArchiveMessageScope(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        install_cold_fixture(self, self.root)
        self.repo = self.root / "repo"
        self.volume = self.root / "volume"
        sentinel = self.volume / "identity.json"
        atomic_write_json(sentinel, {"volume_name": "fixture", "volume_uuid": "fixture"})
        self.contract = archive.VolumeContract(
            archive_root=self.volume, subject_relative_root=Path("english"),
            sentinel_relative_path=Path(sentinel.name), sentinel_sha256=file_sha256(sentinel),
            volume_name="fixture", volume_uuid="fixture", rejected_mount_path=self.root / "missing",
        )

    def seal(self, name, messages, *, source=None, attachments=()):
        identity = dict(source_id="SYN-ARTICLE", source_hash="a" * 64, source_kind="article",
                        sentence_id="S01", answer_exposure="answer_free", source_sentence="A synthetic source.")
        identity.update(source or {})
        image = self.root / "fixture.png"
        image.write_bytes(b"synthetic image bytes")
        local, receipt = create_conversation_package(self.repo / "intake", {
            "idempotency_key": name, "segment_key": name, "thread_ref": name,
            "occurred_at": "2026-08-27T09:00:00+08:00", "source": identity,
            "conversation": messages, "attachments": [dict(item, path=str(image)) for item in attachments],
        })
        package_id = receipt["package_id"]
        target = self.volume / "english" / receipt["study_date"] / package_id
        archive._stage_and_finalize_package(local, target, batch_id="fixture",
                                            expected_package_sha256=receipt["package_sha256"])
        archive.write_and_verify_locator(
            self.repo, package_id=package_id, formal_ids=[], archive_relative_path=target.relative_to(self.volume).as_posix(),
            manifest_sha256=file_sha256(target / "manifest.json"), package_sha256=receipt["package_sha256"],
            verified_at=receipt["captured_at"], retrieval_keys=archive._retrieval_keys_for_package(target, []),
        )
        return target

    def reopen(self, package, sequences, roles=None):
        return archive.reopen_archived_package(
            self.repo, package_id=package.name, message_sequences=sequences, attachment_roles=roles,
            contract=self.contract,
        )

    def test_exact_ordinary_text_excludes_original_blocks_identifiers_and_neighbors(self):
        package = self.seal("ordinary", [
            {"role": "user", "content": PLAIN, "message_id": PRIVATE, "metadata": {
                "original_content_blocks": [{"type": "input_text", "text": PLAIN},
                                            {"type": "input_image", "image_url": IMAGE}],
                "annotation": PRIVATE}},
            {"role": "assistant", "content": PRIVATE},
            {"role": "user", "content": "A second ordinary message."},
        ])
        before = archive._tree_hashes(self.root)
        result = self.reopen(package, [3, 1])
        self.assertNotIn(IMAGE, json.dumps(result))
        self.assertNotIn(PRIVATE, json.dumps(result))
        self.assertEqual(result["selected_messages"], [
            dict(sequence=3, role="user", content="A second ordinary message.", protected=False, content_returned=True),
            dict(sequence=1, role="user", content=PLAIN, protected=False, content_returned=True),
        ])
        self.assertEqual(self.reopen(package, [])["selected_messages"], [])
        self.assertEqual(archive._tree_hashes(self.root), before)
        original = load_json(package / "conversation.json")
        self.assertEqual(original["messages"][0]["metadata"]["original_content_blocks"][1]["image_url"], IMAGE)
        self.assertEqual(result["formal_write_count"], 0)
        self.assertFalse(result["whole_volume_scanned"])

    def test_receipt_schema_keeps_exact_unit_locators_and_projects_only_safe_fields(self):
        package = self.seal("by-unit", [{"role": "user", "content": PLAIN}], source={"unit_id": "UNIT-CHECK-17"})
        receipt = self.reopen(package, [1])
        spec = load_json(Path(archive.__file__).resolve().parents[1] /
                         "schema/english_pipeline/archive-reopen-receipt-v1.schema.json")
        self.assertIs(spec["additionalProperties"], False)
        self.assertEqual(set(receipt) - spec["properties"].keys(), set())
        self.assertTrue(set(spec["required"]) <= receipt.keys())
        self.assertIn("UNIT-CHECK-17", receipt["retrieval_keys"])
        self.assertEqual(set(receipt["retrieval_keys"]), set(archive._retrieval_keys_for_package(package, [])))
        self.assertTrue(all(isinstance(k, str) for k in receipt["retrieval_keys"]))

    def test_no_archive_selection_can_unlock_protected_question_text(self):
        for index, source in enumerate((
            {"answer_exposure": "protected"}, {"source_kind": "question"}, {"source_kind": "option"},
            {"source_kind": "explanation"}, {"question_id": "Q21"}, {"unit_id": "Q21-A"},
            {"answer_exposure": None}, {"question_id": False}, {"sentence_id": " q21-stem "},
        )):
            with self.subTest(source=source):
                package = self.seal(f"question-{index}", [
                    {"role": "user", "content": PRIVATE},
                    {"role": "assistant", "content": PRIVATE, "metadata": {
                        "question_review": True, "unlocked_question": "SYN-ARTICLE/Q21",
                        "original_content_blocks": [{"type": "input_image", "image_url": IMAGE}]}},
                ], source=source, attachments=[{"role": "question_image"}])
                result = self.reopen(package, [2, 1], ["question_image"])
                self.assertNotIn(PRIVATE, json.dumps(result))
                self.assertNotIn(IMAGE, json.dumps(result))
                self.assertEqual(result["selected_messages"], [
                    dict(sequence=2, role="assistant", protected=True, content_returned=False),
                    dict(sequence=1, role="user", protected=True, content_returned=False),
                ])
                attachment, = result["selected_attachments"]
                self.assertEqual(attachment, dict(attachment_id="ATT-001", role="question_image",
                                                  protected=True, content_returned=False))

    def test_one_question_review_never_unlocks_archived_messages_or_its_neighbor(self):
        source = "synthetic-archive"
        package = self.seal("two-questions", [
            {"role": "assistant", "content": f"{source}/{qid}/analysis",
             "metadata": {"question_id": qid, "unlocked_question": f"{source}/{qid}"}}
            for qid in ("Q31", "Q32")
        ], source=dict(source_id=source, source_hash=text_sha256(source),
                       source_kind="explanation", answer_exposure="protected"))
        paper = reading_fixtures.ReadingProperties()
        paper.repo = self.repo
        paper._paper(source, {"Q31": "A", "Q32": "B"})
        output = self.repo / reading_preparation.DEFAULT_OUTPUT
        before = self.reopen(package, [1, 2])
        self.assertNotIn("/analysis", json.dumps(before))
        review = reading_preparation.query_review(output, repo_root=self.repo, source_id=source,
                                                  question_id="Q31", unlocked_question=f"{source}/Q31")
        self.assertEqual(review["analysis_text"], f"{source}/Q31/analysis")
        self.assertNotIn("Q32", json.dumps(review))
        for question, grant in (("Q32", f"{source}/Q31"), ("Q31", "")):
            with self.assertRaises(ValidationError):
                reading_preparation.query_review(output, repo_root=self.repo, source_id=source,
                                                 question_id=question, unlocked_question=grant)
        self.assertEqual(self.reopen(package, [1, 2]), before)

    def test_ordinary_attachment_locator_survives_but_embedded_answer_marker_only_restricts(self):
        package = self.seal("marked", [
            {"role": "user", "content": PLAIN, "attachment_refs": ["ATT-001"]},
            {"role": "assistant", "content": PRIVATE, "metadata": {"original_content_blocks": [
                {"type": "input_image", "role": "solution_image", "image_url": IMAGE}]}},
            {"role": "assistant", "content": PRIVATE, "metadata": {"visibility": "hidden_until_review"}},
            {"role": "user", "content": "", "metadata": {"original_content_blocks": [
                {"type": "input_image", "image_url": IMAGE}]}},
            {"role": "assistant", "content": PRIVATE, "metadata": {"question_id": "Q22"}},
            {"role": "assistant", "content": PRIVATE, "metadata": {"unlocked_question": "SYN-ARTICLE/Q21"}},
        ], attachments=[{"role": "user_work_image", "mime_type": "image/png"}])
        result = self.reopen(package, [1, 2, 3, 4, 5, 6], ["user_work_image"])
        self.assertNotIn(IMAGE, json.dumps(result))
        self.assertNotIn(PRIVATE, json.dumps(result))
        first, *withheld = result["selected_messages"]
        self.assertEqual(first["content"], PLAIN)
        self.assertTrue(all(not row["content_returned"] and "content" not in row for row in withheld))
        attachment, = result["selected_attachments"]
        self.assertEqual(attachment["mime_type"], "image/png")
        self.assertEqual(file_sha256(self.volume / attachment["archive_relative_path"]), attachment["sha256"])
        self.assertFalse(attachment["content_returned"])

    def test_both_attachment_link_directions_protect_only_the_linked_messages(self):
        package = self.seal("linked", [
            {"role": "user", "content": PLAIN},
            {"role": "assistant", "content": PRIVATE, "attachment_refs": ["ATT-001"]},
            {"role": "user", "content": PRIVATE, "metadata": {
                "original_content_blocks": [{"type": "input_image", "image_url": IMAGE}]}},
        ], attachments=[{"role": "solution_image"}, {"role": "explanation_image", "message_sequence": 3}])
        for roles in (None, ["solution_image", "explanation_image"]):
            with self.subTest(roles=roles):
                result = self.reopen(package, [1, 2, 3], roles)
                self.assertNotIn(PRIVATE, json.dumps(result))
                self.assertNotIn(IMAGE, json.dumps(result))
                first, *protected = result["selected_messages"]
                self.assertEqual(first["content"], PLAIN)
                for row in [*protected, *result["selected_attachments"]]:
                    self.assertTrue(row["protected"])
                    self.assertFalse(row["content_returned"])
                    self.assertNotIn("content", row)

    def test_unbound_solution_and_direct_answer_or_image_payload_are_withheld(self):
        for index, (text, attachments) in enumerate((
            (PRIVATE, [{"role": "solution_image"}]),
            ("The correct answer is B.", []),
            (f"![figure]({IMAGE})", []),
        )):
            with self.subTest(index=index):
                package = self.seal(f"withheld-{index}", [{"role": "assistant", "content": text}],
                                    attachments=attachments)
                result = self.reopen(package, [1])
                self.assertNotIn(text, json.dumps(result))
                self.assertFalse(result["selected_messages"][0]["content_returned"])

    def test_invalid_or_absent_sequence_cannot_select_the_first_message(self):
        package = self.seal("invalid", [{"role": "user", "content": PLAIN}])
        for sequences in (True, [True], [0], [2], [1, 2]):
            with self.subTest(sequences=sequences), self.assertRaises(ValidationError):
                self.reopen(package, sequences)
