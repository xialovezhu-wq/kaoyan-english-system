"""Capture and historical support must agree on question and answer-image boundaries."""
import json
from pathlib import Path
import tempfile
import unittest

from english_pipeline import cli, current_unit
from english_pipeline.errors import ValidationError
from english_pipeline.packages import create_conversation_package, validate_conversation_package
from english_pipeline.sentence_support import _source_identity_from_package, _support_key, _validate_proposal
from english_pipeline.util import atomic_write_json, load_json


class CaptureIdentityTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.repo / "intake"
        self.source = dict(source_id="SYN-article", source_hash="a" * 64, source_kind="article",
                           answer_exposure="answer_free", sentence_id="S01", source_sentence="A short sentence.")
        self.image = self.repo / "fixture.png"
        self.image.write_bytes(b"synthetic image")
        self.parser = cli.build_parser()
        self.serial = 0

    def request(self, source, role=None):
        self.serial += 1
        key = f"synthetic-{self.serial}"
        return dict(segment_key=key, idempotency_key=key, thread_ref=key, occurred_at="2026-01-01T09:00:00+08:00",
                    source=source, conversation=[dict(role="user", content="A synthetic response.")],
                    attachments=[dict(path=str(self.image), role=role)] if role else [])

    def capture(self, request):
        path = self.repo / "request.json"
        atomic_write_json(path, request)
        args = self.parser.parse_args(["capture", "--repo-root", str(self.repo), "--state-dir", str(self.state),
                                       "--input-json", str(path)])
        return cli.run(args)

    def historical(self, request):
        root, receipt = create_conversation_package(self.state, request)
        before = (root / "receipt.json").read_bytes()
        projected = _source_identity_from_package(root)
        self.assertEqual(validate_conversation_package(root)["source_identity"], request["source"])
        self.assertEqual(projected["package_sha256"], receipt["package_sha256"])
        self.assertEqual((root / "receipt.json").read_bytes(), before)
        return projected

    def test_question_parts_and_invalid_question_ids_cannot_become_ordinary_sentences(self):
        for changes in (dict(unit_id="Q21-STEM"), dict(sentence_id="Q21-A"), dict(unit_id="q21-b"),
                        dict(question_id=21), dict(question_id=False), dict(question_id=["Q21"]),
                        dict(question_id="  ")):
            with self.subTest(changes=changes):
                request = self.request(dict(self.source, **changes))
                with self.assertRaises(ValidationError):
                    self.capture(request)
                old = self.historical(request)
                self.assertEqual(old["answer_exposure"], "protected")
                with self.assertRaises(ValidationError):
                    _support_key(old)

    def test_direct_flags_reject_question_option_as_user_sentence(self):
        args = self.parser.parse_args(["capture", "--sentence-id", "Q21-D", "--source-kind", "user_provided",
                                      "--answer-exposure", "answer_free", "--segment-key", "fixture",
                                      "--idempotency-key", "fixture", "--thread-ref", "fixture",
                                      "--message-json", '{"role":"user","content":"Synthetic."}'])
        with self.assertRaises(ValidationError):
            cli._capture_request(args, self.repo)

    def test_current_unit_uses_structured_identifiers_only(self):
        def source(unit, kind):
            args = current_unit.parser().parse_args(["--repo-root", str(self.repo), "--unit-id", unit,
                    "--source-kind", kind, "--answer-exposure", "answer_free", "--source-text", "Q21-A in prose."])
            return current_unit.source_for(args)

        for unit in ("Q21", "Q21-STEM", "Q21-A", "q21-d"):
            with self.subTest(unit=unit), self.assertRaises(ValidationError):
                source(unit, "article")
        self.assertEqual(source("Q21-STEM", "question")["question_id"], "Q21")
        self.assertEqual(source("Q21-A", "option")["question_id"], "Q21")
        self.assertNotIn("question_id", source("S21", "article"))

    def test_prepared_unit_cannot_drop_a_false_or_numeric_question_id(self):
        args = current_unit.parser().parse_args(["--repo-root", str(self.repo), "--source-id", "SYN-article",
                "--unit-id", "S01", "--source-kind", "article", "--answer-exposure", "answer_free"])
        sent = dict(source_id="SYN-article", source_hash="a" * 64, reference_id="EXAM-READING-2018-T4",
                    source_article="articles/synthetic.md")
        for value in (False, 21):
            unit = dict(unit_id="S01", sentence_id="S01", text="A sentence.", kind="article", question_id=value)
            with self.subTest(value=value), self.assertRaises(ValidationError):
                current_unit.source_for(args, (dict(sent, unit=unit), {"call_id": "fixture"}))

    def test_solution_and_explanation_images_require_the_same_capture_protection(self):
        for role in ("solution_image", "explanation_image"):
            with self.subTest(role=role):
                unsafe = self.request(self.source, role)
                with self.assertRaises(ValidationError):
                    self.capture(unsafe)
                old = self.historical(unsafe)
                self.assertEqual(old["answer_exposure"], "protected")
                safe = self.request(dict(self.source, answer_exposure="protected"), role)
                receipt = self.capture(safe)
                self.assertEqual(_source_identity_from_package(Path(receipt["package_path"]))["answer_exposure"],
                                 "protected")

    def test_current_unit_requires_protection_for_both_answer_image_roles(self):
        for role in ("solution_image", "explanation_image"):
            rollout = self.repo / (role + ".jsonl")
            rows = [dict(type="session_meta", payload=dict(id=role)),
                    dict(type="response_item", timestamp="2026-01-01T00:00:00Z",
                         payload=dict(type="message", role="user", id="m1",
                                      content=[dict(type="input_text", text="Synthetic message.")]))]
            rollout.write_text("".join(json.dumps(r) + "\n" for r in rows))
            args = current_unit.parser().parse_args(["--repo-root", str(self.repo), "--session-id", role,
                    "--rollout", str(rollout), "--start-line", "2", "--unit-id", "S01", "--source-kind", "article",
                    "--source-text", "A sentence.", "--answer-exposure", "answer_free",
                    "--attachment", role + ":" + str(self.image)])
            with self.subTest(role=role), self.assertRaises(ValidationError):
                current_unit.run(args)
        self.assertFalse(list(self.state.glob("packages/*/*")))

    def test_legacy_mixed_package_only_supports_unlinked_messages(self):
        from tests.english_pipeline.test_direct_packages import DirectConversationPackageTests
        fixture = DirectConversationPackageTests()
        for role, link in (("explanation_image", "message_sequence"), ("solution_image", "attachment_refs")):
            with self.subTest(role=role, link=link):
                request = self.request(self.source, role)
                request["conversation"].append(dict(role="assistant", content="Attached material."))
                if link == "message_sequence":
                    request["attachments"][0]["message_sequence"] = 2
                else:
                    request["conversation"][1]["attachment_refs"] = ["ATT-001"]
                root, receipt = create_conversation_package(self.state, request)
                pid = receipt["package_id"]
                document = dict(path=str(root), package_id=pid, package_sha256=receipt["package_sha256"])
                manifest = dict(batch_id="mixed", package_ids=[pid], package_documents=[document],
                                study_date="2026-01-01", frozen_at="2026-01-01T09:01:00+08:00")
                mf, dry = self.repo / "mixed.json", self.repo / "dry.json"
                atomic_write_json(mf, manifest)
                atomic_write_json(dry, dict(action_set_id="dry", action_results=[
                    dict(result="would_apply", evidence_refs=[dict(package_id=pid)])]))
                path = fixture._write_support_proposal_fixture(self.state, self.repo, mf, dry)

                def validate():
                    return _validate_proposal(path, mf, manifest, expected_action_set_id="dry",
                                              expected_completed_ids={pid})[1]

                self.assertEqual(validate()[0]["record_kind"], "sentence")
                proposal = load_json(path)
                ref = proposal["records"][0]["evidence_refs"][0]
                for pointer, kind, reason in (("conversation.json#/messages/1", "assistant_message", "linked to an answer image"),
                                              ("manifest.json#/attachments/0", role, "protected attachments")):
                    ref.update(pointer=pointer, kind=kind)
                    atomic_write_json(path, proposal)
                    with self.subTest(pointer=pointer), self.assertRaisesRegex(ValidationError, reason):
                        validate()

    def test_valid_article_question_and_writing_bindings_keep_their_existing_routes(self):
        base = {k: v for k, v in self.source.items() if k != "sentence_id"}
        ref = "EXAM-READING-2018-T4"
        cases = [
            (dict(self.source, question_id=None, source_sentence="Q21-STEM occurs in prose."), "sentence", True),
            (dict(self.source, question_id="Q21"), "sentence", False),
            (dict(base, unit_id=ref, reference_id=ref), "article", False),
            (dict(base, source_kind="question", unit_id="Q21-STEM", question_id="Q21"), "question", False),
            (dict(base, source_kind="option", unit_id="Q21-D", question_id="Q21"), "question", False),
            (dict(base, source_kind="explanation", answer_exposure="protected", unit_id="WR-1",
                  knowledge_point_id="WR-1", writing_session={"host": "codex"}), "knowledge_point", False),
        ]
        for source, segment, ordinary in cases:
            with self.subTest(source=source):
                request = self.request(source, "question_image")
                receipt = self.capture(request)
                self.assertEqual(self.capture(request)["package_sha256"], receipt["package_sha256"])
                record = _source_identity_from_package(Path(receipt["package_path"]))
                self.assertEqual(record["segment_type"], segment)
                self.assertEqual(record["answer_exposure"], source["answer_exposure"])
                self.assertEqual("protected" not in _support_key(record, package_id=record["package_id"]), ordinary)
