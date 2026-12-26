"""Synthetic article, CLI and receipt boundaries. No browser, live transcript or external storage."""
import contextlib
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import (
    cli, packages, sentence_support,
)
from english_pipeline.capture_answer_scope import validate_answer_scope
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, file_sha256, load_json


class CaptureAndCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state = self.root / "intake"
        self.parser = cli.build_parser()
        self.args = ["--repo-root", str(self.root), "--state-dir", str(self.state)]
        self.source = dict(source_id="SYN-book", source_hash="a"*64, source_kind="option",
                           question_id="Q31", unit_id="Q31-A", answer_exposure="answer_free")
        self.messages = [dict(role="user", content="I chose B. Don't tell me the answer."),
                         dict(role="assistant", content="Is B your first choice?")]

    def capture(self, source, messages, attachments=()):
        request = dict(source=source, conversation={"messages": messages}, attachments=list(attachments),
                       segment_key="one", idempotency_key="one", thread_ref="fixture",
                       occurred_at="2026-01-01T00:00:00+08:00")
        path = self.root / "request.json"
        atomic_write_json(path, request)
        return cli.run(self.parser.parse_args(["capture", *self.args, "--input-json", str(path)]))

    def test_entire_question_capture_binds_ordered_messages_and_both_original_images(self):
        images = []
        for i, role in enumerate(("question_image", "explanation_image"), 1):
            path = self.root / f"{i}.png"
            path.write_bytes(f"fixture image {i}".encode())
            images.append(dict(role=role, path=str(path), message_sequence=i))
        source = dict(self.source, answer_exposure="protected", source_kind="question", unit_id="Q31-STEM")
        receipt = self.capture(source, self.messages, images)
        self.assertEqual(self.capture(source, self.messages, images)["package_sha256"], receipt["package_sha256"])
        root = Path(receipt["package_path"])
        manifest = packages.validate_conversation_package(root)
        identity = load_json(root / "source.json")["identity"]
        self.assertEqual(identity, dict(source, source_kind="explanation"))
        self.assertEqual(manifest["files"]["source.json"]["sha256"], file_sha256(root / "source.json"))
        self.assertEqual([a["sha256"] for a in manifest["attachments"]],
                         [file_sha256(Path(i["path"])) for i in images])
        self.assertEqual([(m["sequence"], m["role"], m["content"]) for m in load_json(root / "conversation.json")["messages"]],
                         [(i, m["role"], m["content"]) for i, m in enumerate(self.messages, 1)])
        self.assertEqual(receipt["formal_write_count"], 0)
        self.assert_protected(root)

    def assert_protected(self, root):
        source = sentence_support._source_identity_from_package(root)
        with self.assertRaises(ValidationError):
            sentence_support._support_key(source)
        self.assertIn("protected", sentence_support._support_key(source, package_id=source["package_id"]))

    def test_explicit_later_answer_requires_protected_explanation_for_whole_segment(self):
        marked = self.messages + [dict(role="assistant", content="The correct answer is **B**. See the passage.")]
        for content in ("正确答案是Ｂ。证据见原文。", "Q31: B.", "Option B is correct.", marked[-1]["content"]):
            with self.subTest(content=content), self.assertRaisesRegex(ValidationError, "explanation"):
                self.capture(self.source, self.messages + [dict(role="assistant", content=content)])
        self.assertFalse(self.state.exists())
        protected = dict(self.source, answer_exposure="protected")
        with self.assertRaises(ValidationError):
            validate_answer_scope(protected, marked, [])
        root = Path(self.capture(protected, marked)["package_path"])
        self.assertEqual(load_json(root / "source.json")["identity"]["source_kind"], "explanation")
        self.assert_protected(root)

    def test_affirmative_prefix_labels_and_source_notes_do_not_hide_answer_disclosures(self):
        for text in ("Yes, the correct answer is B.", "Q31: The correct answer is B.",
                     "因此，正确答案是B。", "正确答案是 B（对应第三句）。",
                     "Answer: B (the bell).", "The correct answer is B – a bell rings.",
                     "Q31: Yes, the correct answer is **B** (see paragraph 3).",
                     "第31题：所以，正确选项为Ｂ（见原文第3段）。"):
            with self.subTest(text=text):
                messages = [*self.messages, dict(role="assistant", content=text)]
                with self.assertRaisesRegex(ValidationError, "explanation"):
                    self.capture(self.source, messages)
                protected = dict(self.source, answer_exposure="protected")
                validate_answer_scope(protected, messages, [], normalize_protected=True)
                self.assertEqual(protected, dict(self.source, answer_exposure="protected", source_kind="explanation"))
        self.assertFalse(self.state.exists())

    def test_first_choice_opt_out_and_quoted_question_are_not_answer_disclosures(self):
        for text in ("Is B the correct answer?", "The correct answer is B?", "你说“正确答案是 B”，对吗？",
                     "I won't tell you if B is correct.", "先不公布答案。", "You chose B.",
                     "Q31: The correct answer is not B.", "Yes, the correct answer is B?",
                     'Q31: "The correct answer is B."', "Yes, I won't judge whether the correct answer is B.",
                     "因此，正确答案不是 B。", "因此，正确答案是 B 吗？", "正确答案是 B（并不是）。",
                     "正确答案是 B（对应第三句）？", "因此，我先不判正误。", "因此，“正确答案是 B”只是引文。",
                     "Answer: B (not a verdict).", "The correct answer is B – that's just a guess.",
                     "Answer: B (a quote).", "The correct answer is B – no judgement yet.",
                     "正确答案是 B（只是引文）。", "Q31: The correct answer is B – is that true?"):
            with self.subTest(text=text):
                messages = [dict(role="user", content="The correct answer is B."), dict(role="assistant", content=text)]
                validate_answer_scope(self.source, messages, [])
                protected = dict(self.source, answer_exposure="protected")
                validate_answer_scope(protected, messages, [], normalize_protected=True)
                self.assertEqual(protected, dict(self.source, answer_exposure="protected"))
        for changes in (dict(question_id="Q32"), dict(source_kind="article"), dict(source_kind="question"),
                        dict(sentence_id="Q31-B"), dict(question_context={"question_id": "Q32"})):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                self.capture(dict(self.source, **changes), self.messages)
        root = Path(self.capture(self.source, self.messages)["package_path"])
        self.assertEqual(load_json(root / "source.json")["identity"], self.source)
        self.assert_protected(root)

    def test_freeze_limits_are_optional_precise_and_never_default_to_open_on_malformed_input(self):
        base = ["freeze-nightly", *self.args, "--date", "2026-01-01", "--package-id", "P", "--local-review-id", "L"]
        event = dict(package_id="P", event_key="E", user_message_pointer="conversation.json#/messages/0",
                     user_response_sha256="c"*64)
        target = self.root / "event.json"
        atomic_write_json(target, event)
        manifest = dict(package_ids=["P"], package_documents=[{}], package_sha256s=["f"*64],
                        batch_id="B", study_date="2026-01-01", status="frozen", authorization=dict(authorized=False))
        with patch.object(cli, "freeze_nightly", return_value=(target, manifest)) as freeze:
            cli.run(self.parser.parse_args(base))
            self.assertFalse(any(k.startswith("authorization_") or k == "learning_event_scope"
                                 for k in freeze.call_args.kwargs))
            result = cli.run(self.parser.parse_args(base + [
                "--scope", "master_bank", "--scope", "learning_events",
                "--authorization-fields", '{"master_bank":["item"]}',
                "--authorization-targets", '{"master_bank":["ABC"],"learning_events":["E"]}',
                "--learning-event-scope-json", str(target)]))
            self.assertEqual(result["authorization"], manifest["authorization"])
            self.assertEqual(freeze.call_args.kwargs["authorization_scope"], ["master_bank", "learning_events"])
            self.assertEqual(freeze.call_args.kwargs["authorization_fields"], {"master_bank": ["item"]})
            self.assertEqual(freeze.call_args.kwargs["authorization_targets"], {"master_bank": ["ABC"], "learning_events": ["E"]})
            self.assertEqual(freeze.call_args.kwargs["learning_event_scope"], event)
            for raw in ("null", "[]", '{"a":"b"}', '{"a":[],"a":[]}'):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    self.parser.parse_args(base + ["--authorization-targets", raw])
            self.assertEqual(freeze.call_count, 2)
            filtered = ["freeze-nightly", *self.args, "--date", "2026-01-01", "--learning-event-scope-json", str(target)]
            plan = dict(local_review_id="L", packages=[dict(package_id="P", status="pending")])
            with patch.object(cli, "build_backlog_plan", return_value=(None, plan)) as backlog:
                cli.run(self.parser.parse_args(filtered))
                self.assertEqual(backlog.call_args.kwargs["package_ids"], ["P"])
                self.assertEqual(freeze.call_args.kwargs["package_ids"], {"P"})
                with self.assertRaises(ValidationError):
                    cli.run(self.parser.parse_args(filtered + ["--package-id", "different"]))
                self.assertEqual(backlog.call_count, 1)

    def test_reopen_uses_one_exact_identifier_and_keeps_explicit_message_selection(self):
        base = ["reopen-archive", *self.args, "--message-sequence", "3"]
        with patch.object(cli, "reopen_archived_package", return_value={}) as reopen:
            cli.run(self.parser.parse_args(base + ["--package-id", "P"]))
            self.assertEqual(reopen.call_args.kwargs, dict(package_id="P", message_sequences=[3], attachment_roles=[]))
            cli.run(self.parser.parse_args(base + ["--retrieval-key", "Q31"]))
            self.assertEqual(reopen.call_args.kwargs, dict(package_id=None, retrieval_key="Q31",
                                                          message_sequences=[3], attachment_roles=[]))
            for extra in ([], ["--package-id", "P", "--retrieval-key", "Q31"]):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    self.parser.parse_args(base + extra)
