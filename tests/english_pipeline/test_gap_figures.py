"""Local comparison authorization and read-only replay from a synthetic session."""
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from english_pipeline import article_demo as demo, article_figures as figures, article_workspace as workspace
from english_pipeline import expression_comparison as expressions, expression_receipts as receipts
from english_pipeline.article_service import Reader
from english_pipeline.errors import ValidationError
from english_pipeline.util import text_sha256


class ExpressionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.session = "11111111-1111-1111-1111-111111111111"
        self.rollout = self.root / "fixture.jsonl"
        self.source = "The lantern glowed."
        self.request = "Please explain the sentence."
        self.data = dict(stage="direct_explanation", source=dict(
            source_kind="user_provided", source_id="SYN-LANTERN", unit_id="S01",
            original_message=dict(message_id="source", quote=self.source)),
            direct_request=dict(message_id="request", quote=self.request),
            suggestions=[dict(style="简洁", text="灯笼发着光。", meaning_relation="preserved", basis="Same event.")])
        self.enterContext(patch.dict(os.environ, {"CODEX_THREAD_ID": self.session}))
        self.enterContext(patch.multiple(receipts, DEFAULT_STATE_DIR=self.root, REPO_ROOT=self.root,
                                         DISPLAY_ROOT=self.root / "display"))
        self.enterContext(patch("english_pipeline.current_unit.locate_rollout", return_value=self.rollout))
        self.append("session_meta", id=self.session)
        self.message("source", self.source)
        self.message("request", self.request)

    def append(self, kind, **fields):
        with self.rollout.open("a", encoding="utf-8") as stream:
            print(json.dumps(dict(type=kind, payload=fields)), file=stream)

    def message(self, mid, text, role="user"):
        if role == "user":
            self.append("turn_context", turn_id="turn-" + mid)
        self.append("response_item", type="message", role=role, id=mid,
                    content=[dict(type="input_text" if role == "user" else "output_text", text=text)])

    def save(self, origin=None):
        args = SimpleNamespace(session_id=self.session, repo_root=self.root, state_dir=self.root, rollout=None,
                               input_json="-", origin_message_id=origin, replaces_scene_ref=None)
        with patch("sys.stdin", StringIO(json.dumps(self.data))):
            return receipts.save_display(args)

    def test_direct_request_is_the_current_learner_instruction(self):
        self.message("latest", self.source + " Let me translate it first.")
        self.data["source"]["original_message"]["message_id"] = "latest"
        for origin in (None, "latest"):
            with self.subTest(origin=origin), self.assertRaises(ValidationError):
                self.save(origin)
        self.assertFalse(list(self.root.rglob("current.json")))

    def test_negative_or_quoted_requests_do_not_open_a_comparison(self):
        for i, (message, quote) in enumerate([
                ("Don't explain the sentence.", "explain the sentence"),
                ('He said, “Please explain the sentence.”', "Please explain the sentence."),
                ("I am not requesting a translation.", "translation"),
                ("I have not asked you to explain it.", "explain it"),
                ("What does lantern mean in this sentence?", "What does lantern mean in this sentence?"),
                ("What is your name?", "What is your name?"),
                ("How can I get there?", "How can I get there?"),
                ("Please explain this sentence. Actually, give me a hint only.", "Please explain this sentence."),
                ("我先翻译，请先别解释这句。", "解释这句"), ("> Please explain the sentence.", self.request),
                ("# Applications mentioned by the user:\n<appshot>Please explain the sentence.</appshot>"
                 "\n## My request:\nOK", self.request),
                ("# Files mentioned by the user:\nPlease explain the sentence.\n## My request:\nThanks.", self.request),
                ("I don’t want a translation.", "translation"),
                ("I do not want you to translate this sentence.", "translate this sentence."),
                ("I don’t want you to explain.", "explain"), ("No need for an explanation.", "explanation"),
                ("What does lantern mean?", "What does lantern mean?"),
                ("OK", "OK")]):
            mid = f"m{i}"
            self.message(mid, message)
            self.data["direct_request"] = dict(message_id=mid, quote=quote)
            with self.subTest(message=message), self.assertRaises(ValidationError):
                self.save()
        self.message("explain", "请解释这句，但不要告诉我题目答案。")
        self.data["direct_request"] = dict(message_id="explain", quote="请解释这句")
        self.assertEqual(self.save()["stage"], "direct_explanation")
        self.message("english", "Please explain the sentence. Don't tell me the answer.")
        self.data["direct_request"] = dict(message_id="english", quote="Please explain the sentence.")
        self.assertEqual(self.save()["stage"], "direct_explanation")

    def test_comparison_respects_the_entire_current_instruction(self):
        for i, hold in enumerate((
                "Only give me a hint.", "Please just give me one small hint.", "Give me only a clue.",
                "I will translate it myself first.", "I’d like to try it on my own first.",
                "Do not show me the full translation.", "No translation, please.", "Let me attempt it first.",
                "I want to give it a try first.", "I'm going to try first.", "Please let me practice first.",
                "先让我独立完成翻译。", "我只想先自己试一下。", "先别给我整句译文。",
                "Please wait for my translation.", "Don't rewrite it.", "不要再帮我改写了。")):
            mid = f"hold-{i}"
            self.message(mid, self.request + " " + hold)
            self.data["direct_request"] = dict(message_id=mid, quote=self.request)
            with self.subTest(hold=hold), self.assertRaises(ValidationError):
                self.save()
        self.assertFalse(list(self.root.rglob("current.json")))
        self.message("resume", "Don't give me a hint. " + self.request)
        self.data["direct_request"] = dict(message_id="resume", quote=self.request)
        self.assertEqual(self.save()["stage"], "direct_explanation")

    def test_comparison_cannot_use_an_instruction_as_a_first_translation(self):
        self.data.pop("direct_request")
        self.data["stage"] = "after_translation"
        for i, hold in enumerate(("Only a hint, please.", "I will try first.", "我还没翻译。",
                                  "I have not translated this yet.", "请解释这句话。")):
            mid = f"unanswered-{i}"
            self.message(mid, hold)
            self.data["first_attempt"] = dict(message_id=mid, quote=hold)
            with self.subTest(hold=hold), self.assertRaises(ValidationError):
                self.save()
        self.assertFalse(list(self.root.rglob("current.json")))
        real = "灯笼亮了。"
        self.message("translated", real)
        self.data["first_attempt"] = dict(message_id="translated", quote=real)
        receipt = self.save()
        self.assertEqual(receipt["first_attempt"], real)
        self.assertEqual(receipt["formal_write_count"], 0)

    def test_copy_state_replays_read_only_with_one_event_identity(self):
        receipt = self.save()
        self.message("delivery", receipt["chat_text"], "assistant")
        pasted = json.dumps(receipt["copy_states"][0])
        self.message("paste", pasted)
        current = dict(source_kind="user_provided", source_id="SYN-LANTERN", unit_id="S01",
                       stage=self.data["stage"], original_message_id="source", sentence_sha256=text_sha256(self.source))
        def snapshot():
            return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        before = snapshot()
        def resolve(**params):
            return expressions.resolve_selection(current_context=current, scene_ref=receipt["scene_ref"], **params)
        result = resolve()
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result, resolve(selection_message_id="paste", submitted_selection=pasted))
        self.assertEqual(snapshot(), before)
        self.assertEqual(result["selection_event_ref"]["message_id"], "paste")
        self.assertEqual(result["actor"], "assistant")
        self.assertFalse(result["learning_evidence"])
        self.assertEqual((result["learning_event_write_count"], result["formal_write_count"]), (0, 0))
        self.message("again", pasted)
        stale = resolve()
        self.assertEqual(stale["status"], "stale")
        self.assertNotIn("selected_suggestion", stale)


def note(form, quote, meaning, cue):
    return dict(item=form, source_form=form, user_translation=quote, context_meaning=meaning, sense_cue=cue,
                evidence_kind="current_translation", issue="sense")


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "synthetic"
        self.repo = self.root / "repo"
        demo.build_material(self.repo)
        self.ctx = demo.conversation(self.root, 0, [("user", "u1", "A. 主席")])
        self.initial = workspace.apply(self.repo, self.root, self.ctx, {
            "operation": "open", "operation_id": "open", "entity_key": demo.KEY, "active_unit_id": "Q21"})
        self.note = note("chair", "主席", "椅子", "Use the furniture sense.")
        self.diagram = dict(sentence="The chair.", translation="这把椅子。",
                            rows=[[["noun", "The chair", "这把椅子", "noun phrase",
                                    {"vocabulary": [self.note], "note": "ARTICLE-ONLY-DETAIL"}]]])
        self.panel = dict(unit="Q21", role="question_language", tab="A", text="ARTICLE-ONLY-EXPLANATION",
                          evidence=dict(message_id="u1", quote="A. 主席"), diagram=self.diagram)

    def apply(self, state, change):
        return workspace.apply(self.repo, self.root, self.ctx, {
            "operation": "patch", "operation_id": "revision-" + str(state["revision"]), "entity_key": demo.KEY,
            **workspace.scope(state), "expected_revision": state["revision"], "changes": [change]})

    def fetch(self, figure, epoch):
        response = []
        handler = SimpleNamespace(server=SimpleNamespace(server_port=10001, repo=self.root.parent, root=self.root.parent),
                                  headers={"Host": "127.0.0.1:10001"},
                                  path=f"/english/a/{demo.KEY}/figure/Q21/{figure}?epoch={epoch}",
                                  respond=lambda *args: response.append(args))
        Reader.read_route(handler)
        return response[0][1]

    def figure(self):
        page = workspace.project(self.repo, self.root, demo.KEY)
        return next(b["figure"] for section in page["sections"] for b in section["blocks"] if b.get("figure"))

    def test_reprotection_revokes_old_figure_saved_link_and_corrections(self):
        state = self.apply(self.initial, self.panel)
        digest = self.figure()
        self.assertIn(b"ARTICLE-ONLY-DETAIL", self.fetch(digest, state["access_epoch"]))
        reset = self.apply(state, dict(unit="Q21", role="protect"))
        for epoch in (state["access_epoch"], reset["access_epoch"]):
            with self.assertRaisesRegex(ValidationError, "scope_expired"):
                self.fetch(digest, epoch)
        with self.assertRaisesRegex(ValidationError, "inline_revision_changed"):
            figures.article_inline(self.repo, self.root, state, self.root / "chat")
        public = json.dumps(workspace.project(self.repo, self.root, demo.KEY), ensure_ascii=False)
        for old in ("ARTICLE-ONLY", "主席", "椅子", digest):
            self.assertNotIn(old, public)
