"""Synthetic exchanges, in-page assets and immutable article revisions. No display or learner store."""
from contextlib import closing
from copy import deepcopy
from io import StringIO
import json
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from english_pipeline import article_demo as demo, article_figures as figures, article_workspace as workspace
from english_pipeline import exam_lexicon, expression_comparison as expressions, expression_receipts as receipts
from english_pipeline.article_service import Reader
from english_pipeline.errors import ValidationError
from english_pipeline.lesson_display import REVISION_DIR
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


def model_with_notes(*notes):
    model = dict(schema="english-sentence-diagram-v1", sentence="Silver cranes fly.", translation="银色的鹤在飞。",
                 nodes=[dict(id="subject", text="Silver cranes", translation="银色的鹤", parts=[],
                             vocabulary=list(notes)), dict(id="verb", text="fly", translation="飞", parts=[])],
                 edges=[])
    feedback, _ = figures.reading_feedback(model, {"text": "银子和起重机"}, [])
    if feedback:
        model["reading_feedback"] = feedback
    return model


class CorrectionTests(unittest.TestCase):
    def setUp(self):
        self.silver = note("Silver", "银子", "银色的", "It modifies cranes.")
        self.cranes = note("cranes", "起重机", "鹤", "They can fly.")
        self.model = model_with_notes(self.silver, self.cranes)

    def test_structural_rows_keep_each_words_meaning_and_cue(self):
        point = dict(node="subject", kind="structure", span="Silver cranes", quote="银子和起重机",
                     correction="A modifier and a noun")
        feedback, _ = figures.reading_feedback(self.model, {"text": point["quote"]}, [point])
        row, = feedback
        for word in (self.silver, self.cranes):
            self.assertIn(word["context_meaning"], row["correction"])
            self.assertIn(word["sense_cue"], row["cue"])
        self.model["reading_feedback"] = feedback
        self.assertEqual(figures.reading_feedback_check(self.model)["covered"], 2)
        row["cue"] = self.silver["sense_cue"]
        self.assertEqual(figures.reading_feedback_check(self.model)["missing"],
                         [dict(node="subject", source_form="cranes")])

    def test_explicit_mistakes_are_deduplicated_but_omissions_are_counted(self):
        both = [dict(node="subject", **w) for w in (self.silver, self.cranes)]
        partial = model_with_notes(self.silver)
        receipt = figures.reading_feedback_check(partial, both + both)
        self.assertEqual(receipt, dict(status="incomplete", expected=2, covered=1,
                                       missing=[dict(node="subject", source_form="cranes")]))
        with self.assertRaises(ValidationError):
            figures.validate_sentence_revision(None, partial, both)
        figures.validate_sentence_revision(None, self.model, both)
        with self.assertRaises(ValidationError):
            figures.validate_sentence_revision(None, self.model, both, kind="word")
        with self.assertRaises(ValidationError):
            figures.validate_sentence_revision(None, partial, [{"source_form": "cranes"}])

    def test_repair_cannot_erase_an_existing_correction_or_reading_point(self):
        prior = model_with_notes(self.silver)
        point = dict(kind="structure", node="verb", span="fly", quote="起重机", correction="verb")
        prior["reading_feedback"].append(point)
        with self.assertRaises(ValidationError):
            figures.validate_sentence_revision(prior, self.model)
        self.model["reading_feedback"].append(point)
        figures.validate_sentence_revision(prior, self.model)
        with self.assertRaises(ValidationError):
            figures.validate_sentence_revision(self.model, prior)
        self.model["reading_feedback"][0]["quote"] = "不是银子"
        self.assertEqual(figures.reading_feedback_check(self.model)["covered"], 1)

    def test_repair_preserves_previously_explained_cues(self):
        prior = model_with_notes(self.silver)
        updated = model_with_notes(dict(self.silver, sense_cue="new cue"), self.cranes)
        with self.assertRaisesRegex(ValidationError, "existing_reading_cue_changed"):
            figures.validate_sentence_revision(prior, updated)
        figures.validate_sentence_revision(prior, self.model)

    def test_revision_keeps_reference_endpoints_even_if_nodes_are_renamed(self):
        self.model["edges"] = [dict(kind="reference", **{"from": "verb", "to": "subject"}, label="refers to")]
        new = deepcopy(self.model)
        new["nodes"][1]["id"] = "renamed"
        new["edges"][0]["from"] = "renamed"
        figures.validate_sentence_revision(self.model, new)
        for replacement in ([], [dict(kind="reference", **{"from": "subject", "to": "renamed"}, label="reversed")]):
            new["edges"] = replacement
            with self.assertRaises(ValidationError):
                figures.validate_sentence_revision(self.model, new)

    def test_confirmed_pair_needs_two_glosses_highlights_and_the_same_node(self):
        word = dict(self.cranes, issue="form")
        model = model_with_notes(word)
        diagnosis = [dict(word, comparison_text="crates", comparison_translation="箱子")]
        model["nodes"][0]["note"] = "crates means 箱子"
        with self.assertRaises(ValidationError):
            figures.validate_sentence_revision(None, model, diagnosis)
        pair = dict(status="confirmed", label="你读成的词", text="crates", translation="箱子",
                    distinction="Compare n and t.", target_text="cranes", target_translation="鹤", highlight=["n", "t"])
        model["nodes"][0]["comparisons"] = [pair]
        figures.validate_sentence_revision(None, model, diagnosis)
        for changed in (dict(highlight=[]), dict(highlight=["t", "n"]), dict(status="candidate"),
                        dict(target_translation="other"), dict(translation="other"), dict(distinction="  ")):
            candidate = deepcopy(model)
            candidate["nodes"][0]["comparisons"][0].update(changed)
            with self.subTest(changed=changed), self.assertRaises(ValidationError):
                figures.validate_sentence_revision(None, candidate, diagnosis)
        with self.assertRaises(ValidationError):
            figures.validate_sentence_revision(model, model_with_notes(word))
        ordinary = model_with_notes(self.cranes)
        ordinary["nodes"][0]["comparisons"] = [dict(pair, highlight=[])]
        with self.assertRaises(ValidationError):
            figures.validate_sentence_revision(None, ordinary)

    def test_word_focus_needs_examples_for_both_sides_but_uncertainty_does_not(self):
        model = model_with_notes(self.cranes)
        with self.assertRaises(ValidationError):
            figures.validate_sentence_revision(None, model, kind="word")
        node = model["nodes"][0]
        node["comparisons"] = [dict(target_text="cranes", target_translation="鹤", text="crates", translation="箱子",
                                   status="candidate", label="补充对照", distinction="n or t", highlight=["n", "t"])]
        other = dict(item="crates", source_form="crates", context_meaning="箱子", evidence_kind="language_reference")
        node["comparison_vocabulary"] = [other]
        for entry in (node["vocabulary"][0], other):
            with self.assertRaises(ValidationError):
                figures.validate_sentence_revision(None, model, kind="word")
            example = "Two " + entry["source_form"] + "."
            entry["exam_usages"] = [dict(unit_id="2001-I:p-section2-part-a-1-1", example=example,
                                         translation="两个。", surface=entry["source_form"], meaning=entry["context_meaning"],
                                         diagram=dict(sentence=example, translation="两个。", nodes=[dict(id="example")]))]
        figures.validate_sentence_revision(None, model, kind="word")
        figures.validate_sentence_revision(None, model_with_notes(dict(self.cranes, issue="uncertain")), kind="word")
        figures.validate_sentence_revision(None, model_with_notes(), kind="word")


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

    def test_question_relation_projection_keeps_feedback_but_omits_article_details(self):
        state = self.apply(self.initial, self.panel)
        chat = self.root / "chat"
        result = figures.article_inline(self.repo, self.root, state, chat)
        inline = (chat / REVISION_DIR / (result["revision_sha256"] + ".html")).read_text()
        model, = [json.loads(chunk) for chunk in figures.SENTENCE_PAYLOAD.findall(inline)]
        self.assertTrue(model["relation_only"])
        self.assertTrue(result["reading_feedback_required"])
        self.assertEqual(result["reading_feedback_by_tab"]["A"]["covered"], 1)
        self.assertEqual(model["reading_feedback"][0]["quote"], "主席")
        self.assertEqual(model["translation"], self.diagram["translation"])
        self.assertNotIn("vocabulary", model["nodes"][0])
        self.assertNotIn("ARTICLE-ONLY", inline)
        self.assertNotIn("The sea.", inline)
        for label in ("题干", "A", "B", "C", "D"):
            self.assertIn(">" + label + "</button>", inline)
        self.assertIn("ARTICLE-ONLY-DETAIL", self.fetch(self.figure(), state["access_epoch"]).decode())

    def figure(self):
        page = workspace.project(self.repo, self.root, demo.KEY)
        return next(b["figure"] for section in page["sections"] for b in section["blocks"] if b.get("figure"))

    def test_confirmed_option_pair_cannot_be_replaced_with_an_explanation(self):
        self.panel["confirmed_mistakes"] = [dict(self.note, comparison_text="chain", comparison_translation="链条")]
        self.panel["text"] = "Compare chair with chain."
        with self.assertRaisesRegex(ValidationError, "incomplete_reading_feedback"):
            self.apply(self.initial, self.panel)
        self.assertFalse(list((self.root / "figures").glob("*.html")))
        self.assertEqual(workspace.project(self.repo, self.root, demo.KEY)["revision"], self.initial["revision"])

    def sentence_with_feedback(self, *, merged=False):
        first = "米拉把一个小笔记本放在窗边，以便记下她看到的飞机。"
        ctx = demo.conversation(self.root, 0, [("user", "u1", first)])
        source = "Mira placed a small notebook beside the window so that she could record the birds she noticed."
        verb = "could record the birds she noticed"
        word = note("birds", "飞机", "鸟", "Look for what Mira saw outside the window.")
        diagram = dict(sentence=source, translation="米拉把小本放在窗边，以便记下看到的鸟。",
                       rows=[[["purpose", source.split(verb)[0].strip(), "米拉把小本放在窗边，以便她", "purpose"],
                              ["verb", verb, "能记下看到的鸟", "predicate",
                               {"vocabulary": [word], "note": "ARTICLE-ONLY-WORD-DETAIL"}]]],
                       edges=[["purpose", "verb", "logic", "purpose"]])
        points = ([dict(kind="structure", node="verb", span=verb, quote="记下她看到的飞机",
                        correction="The final clause modifies birds.")] if merged else [])
        state = workspace.apply(self.repo, self.root, ctx, {
            "operation": "patch", "operation_id": "sentence", "entity_key": demo.KEY,
            **workspace.scope(self.initial), "originals": ["S01"], "active_unit_id": "S01",
            "expected_revision": self.initial["revision"],
            "changes": [dict(unit="S01", role="first_attempt", evidence=dict(message_id="u1", quote=first)),
                        dict(unit="S01", role="figure", data=diagram, reading_points=points)]})
        return state, word

    def test_sentence_receipt_matches_saved_chat_correction_without_lexical_details(self):
        state, word = self.sentence_with_feedback()
        chat = self.root / "chat"
        result = figures.article_inline(self.repo, self.root, state, chat)
        data = (chat / REVISION_DIR / (result["revision_sha256"] + ".html")).read_text()
        graph, = [json.loads(chunk) for chunk in figures.SENTENCE_PAYLOAD.findall(data)]
        self.assertEqual(result["reading_feedback_check"], dict(status="pass", expected=1, covered=1, missing=[]))
        self.assertTrue(graph["relation_only"])
        row, = graph["reading_feedback"]
        self.assertEqual((row["node"], row["span"], row["quote"], row["correction"], row["cue"]),
                         ("verb", "birds", "飞机", "鸟", word["sense_cue"]))
        self.assertNotIn("ARTICLE-ONLY", data)
        self.assertNotIn("vocabulary", graph["nodes"][1])
        self.assertIn(b"ARTICLE-ONLY-WORD-DETAIL", figures.read_figure(self.root, self.figure()))

    def test_merged_structural_row_counts_words_against_the_original_article(self):
        state, word = self.sentence_with_feedback(merged=True)
        chat = self.root / "chat"
        result = figures.article_inline(self.repo, self.root, state, chat)
        data = (chat / REVISION_DIR / (result["revision_sha256"] + ".html")).read_text()
        graph, = [json.loads(chunk) for chunk in figures.SENTENCE_PAYLOAD.findall(data)]
        row, = graph["reading_feedback"]
        self.assertEqual(row["kind"], "structure")
        for field, text in (("span", "birds"), ("quote", "飞机"), ("correction", "鸟"), ("cue", word["sense_cue"])):
            self.assertIn(text, row[field])
        self.assertEqual(result["reading_feedback_check"]["covered"], 1)

    def test_tab_serialization_cannot_silently_drop_a_correction(self):
        self.assert_rejects_dropped_feedback(self.apply(self.initial, self.panel))

    def test_sentence_serialization_cannot_silently_drop_a_correction(self):
        state, _ = self.sentence_with_feedback()
        self.assert_rejects_dropped_feedback(state)

    def assert_rejects_dropped_feedback(self, state):
        renderer = figures.native_renderer(self.repo)
        render = renderer.render_sentence
        def drop_feedback(graph, path):
            return render({k: v for k, v in graph.items() if k != "reading_feedback"}, path)
        with patch.object(renderer, "render_sentence", side_effect=drop_feedback), patch.object(
                figures, "native_renderer", return_value=renderer):
            with self.assertRaisesRegex(ValidationError, "inline_feedback_mismatch"):
                figures.article_inline(self.repo, self.root, state, self.root / "damaged-chat")

    def test_same_sentence_followup_preserves_source_order_and_referent(self):
        first = "米拉记下了她看到的鸟。"
        ctx = demo.conversation(self.root, 0, [("user", "u1", first)])
        source = "Mira placed a small notebook beside the window so that she could record the birds she noticed."
        diagram = dict(sentence=source, translation="米拉把小本放在窗边，以便记下看到的鸟。",
                       rows=[[["m", "Mira", "米拉", "subject"],
                              ["purpose", "placed a small notebook beside the window so that", "把小本放在窗边，以便", "purpose"]],
                             [["she", "she", "她", "subject"],
                              ["verb", "could record the birds she noticed", "能记下看到的鸟", "predicate"]]],
                       alignment={"sentence": {"she": ["she", 0]}},
                       edges=[["she", "m", "reference", "same person"], ["she", "verb", "backbone", "subject"]])
        def publish(previous, changes):
            return workspace.apply(self.repo, self.root, ctx, {
                "operation": "patch", "operation_id": "revision-" + str(previous["revision"]), "entity_key": demo.KEY,
                **workspace.scope(previous), "originals": ["S01"], "active_unit_id": "S01",
                "expected_revision": previous["revision"], "changes": changes})
        figure = dict(unit="S01", role="figure", data=diagram)
        saved = publish(self.initial, [dict(unit="S01", role="first_attempt", evidence=dict(message_id="u1", quote=first)),
                                       figure])
        diagram["rows"][1][0].append({"note": "ARTICLE-ONLY-FOLLOWUP"})
        updated = publish(saved, [figure])
        chat = self.root / "chat"
        result = figures.article_inline(self.repo, self.root, updated, chat)
        inline = (chat / REVISION_DIR / (result["revision_sha256"] + ".html")).read_text()
        model, = [json.loads(chunk) for chunk in figures.SENTENCE_PAYLOAD.findall(inline)]
        self.assertEqual("".join(part for _, part in model["aligned_text"]["sentence"]), source)
        self.assertEqual(model["translation"], diagram["translation"])
        self.assertEqual((model["edges"][0]["from"], model["edges"][0]["to"]), ("she", "m"))
        self.assertNotIn("ARTICLE-ONLY-FOLLOWUP", inline)
        self.assertIn(b"ARTICLE-ONLY-FOLLOWUP", figures.read_figure(self.root, self.figure()))
        diagram["edges"].pop(0)
        with self.assertRaisesRegex(ValidationError, "reading_reference_lost"):
            publish(updated, [figure])
        self.assertEqual(workspace.project(self.repo, self.root, demo.KEY)["revision"], updated["revision"])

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

    def test_nested_answer_signals_fail_before_storage_and_on_historical_read(self):
        def inject(repo, model, *args, **kwargs):
            model["nodes"][0]["vocabulary"][0]["exam_usages"] = [
                {"example": "An old example.", "translation": "正确答案是 C。", "diagram": {"nodes": []}}]
        with patch.object(figures.exam_sense_examples, "attach", side_effect=inject):
            with self.assertRaises(ValidationError):
                self.apply(self.initial, self.panel)
        self.assertFalse(list((self.root / "figures").glob("*.html")))
        model = model_with_notes()
        model["nodes"][0]["personal_observation"] = {"contrasts": [{"distinction": "Correct answer is C."}]}
        self.assert_historical_rejected(model)

    def assert_historical_rejected(self, model):
        renderer = figures.native_renderer(self.repo)
        # A legacy asset predates the current renderer's publication checks.
        html = ('<script type="application/json" id="sentence-0123456789ab-data">'
                + renderer.safe_json(model) + '</script>')
        digest = figures.store_asset(self.root / "figures", html.encode())
        with self.assertRaises(ValidationError):
            figures.read_figure(self.root, digest)

    def test_legacy_protected_sentence_keeps_only_its_explicit_public_sibling(self):
        renderer = figures.native_renderer(self.repo)
        model = renderer.prepare_sentence(dict(sentence="We wait.", translation_protected=True, rows=[[
            ["s", "We", "我们", "subject"], ["v", "wait", None, "verb", {"translation_protected": True}],
        ]]))
        html = ('<script type="application/json" id="sentence-0123456789ab-data">'
                + renderer.safe_json(model) + '</script>').encode()
        digest = figures.store_asset(self.root / "figures", html)
        self.assertEqual(figures.read_figure(self.root, digest), html)
        self.assertIn("我们", html.decode())
        for change in ("full", "hidden", "detail", "cue"):
            altered = deepcopy(model)
            if change == "full":
                altered["translation"] = "FULL-TRANSLATION"
            elif change == "hidden":
                altered["nodes"][1]["parts"][0]["translation"] = "HIDDEN"
            elif change == "detail":
                altered["nodes"][0]["personal_observation"] = {"correction": "HIDDEN"}
            else:
                altered["nodes"][0]["parts"][0]["sense_cue"] = "HIDDEN"
            with self.subTest(change=change):
                self.assert_historical_rejected(altered)
        self.assertEqual(figures.read_figure(self.root, digest), html)

    def test_protected_nodes_cannot_embed_folded_meanings_history_or_corrections(self):
        for field, value in (("vocabulary", [self.note]), ("comparison_vocabulary", [self.note]),
                             ("personal_observation", {"correction": "private"}),
                             ("breakdown", {"sentence": "secret"}), ("comparisons", [{"text": "secret"}])):
            with self.subTest(field=field):
                model = model_with_notes()
                node = model["nodes"][0]
                node.pop("translation")
                node.update(translation_protected=True, **{field: value})
                self.assert_historical_rejected(model)
        model = model_with_notes(note("cranes", "起重机", "鹤", "They can fly."))
        node = model["nodes"][0]
        node.pop("vocabulary")
        node["parts"] = [dict(text="Silver", translation_protected=True)]
        self.assert_historical_rejected(model)

    def test_pre_versioned_feedback_can_be_delivered_without_rewriting_the_old_lesson(self):
        from english_pipeline.util import object_sha256
        from scripts.english_article import inline_delivery

        self.apply(self.initial, self.panel)
        renderer = figures.native_renderer(self.repo)
        raw = figures.read_figure(self.root, self.figure())
        payload, = figures.SENTENCE_PAYLOAD.findall(raw.decode())
        current = json.loads(payload)
        self.assertEqual(current["reading_feedback_version"], 2)
        for style in ("meanings", "structure"):
            old = deepcopy(current)
            old.pop("reading_feedback_version")
            row, = old["reading_feedback"]
            word, = old["nodes"][0]["vocabulary"]
            if style == "meanings":
                # In previous lessons a complete bilingual example could replace the cue.
                word.pop("sense_cue")
                word["meanings"] = [dict(pos="n.", meaning="椅子", example="A chair.", translation="椅子。")]
                row["cue"] = ""
            else:
                row.update(kind="structure", span="The chair", correction="A noun. chair＝椅子。")
                row.pop("cue")
            with self.subTest(style=style):
                # The ordinary authoring route must still refuse either new omission.
                with self.assertRaisesRegex(ValidationError, "incomplete_reading_feedback"):
                    figures.validate_sentence_revision(None, old)
                html = renderer.render_sentence(old, self.root / "legacy.html")[1].encode()
                digest = figures.store_asset(self.root / "figures", html)
                with workspace.database(self.root, demo.KEY, write=True) as db:
                    state = workspace.head(db)
                    section = workspace.saved_section(db, state, "Q21")
                    block, = section["blocks"]
                    block["figure"] = digest
                    block.pop("figure_kind", None)
                    state["section_hashes"]["Q21"] = object_sha256(section)
                    db.execute("UPDATE sections SET body=? WHERE unit=? AND revision=?",
                               (json.dumps(section), "Q21", state["sections"]["Q21"]))
                    db.execute("UPDATE revisions SET manifest=? WHERE revision=?",
                               (json.dumps(state), state["revision"]))
                database = workspace.path_for(self.root, demo.KEY)
                before = database.read_bytes()
                receipt = workspace.metadata(state)
                chat = self.root / "chat"
                with patch.object(figures, "compile_figure", side_effect=AssertionError("unexpected rebuild")):
                    result = figures.article_inline(self.repo, self.root, receipt, chat)
                checked = result["reading_feedback_check"]
                self.assertEqual((checked["policy"], checked["covered"]), ("legacy_saved_feedback", 1))
                shown = dict(entity_key=demo.KEY, operation_id="check", requested_revision=state["revision"],
                             observed_revision=state["revision"], errors=[],
                             checks=dict.fromkeys(("saved", "served", "rendered", "placed"), "pass"))
                self.assertEqual(inline_delivery(result, shown, receipt, "present", "check")["delivery_status"], "ready")
                delivered = (chat / REVISION_DIR / (result["revision_sha256"] + ".html")).read_text()
                graph, = [json.loads(body) for body in figures.SENTENCE_PAYLOAD.findall(delivered)]
                self.assertEqual(graph["reading_feedback"], old["reading_feedback"])
                self.assertEqual(figures.read_figure(self.root, digest), html)
                self.assertEqual(database.read_bytes(), before)
                for invalid in (dict(old, reading_feedback_version=2), dict(old, reading_feedback=[]),
                                dict(old, reading_feedback=[dict(row, quote="someone else")]),
                                dict(old, reading_feedback=[dict(row, correction="unrelated")])):
                    self.assertEqual(figures._saved_feedback_check(invalid)["status"], "incomplete")

    def test_missing_cue_cannot_be_hidden_by_an_unrelated_gloss(self):
        self.note.pop("sense_cue")
        self.note["meanings"] = [dict(pos="n.", meaning="chair", example="A chair.", translation="椅子。")]
        with self.assertRaises((ValidationError, ValueError)):
            self.apply(self.initial, self.panel)
        self.assertFalse(list((self.root / "figures").glob("*.html")))

    def test_word_focus_compiles_only_verified_earlier_example_pairs(self):
        with workspace.database(self.root, demo.KEY) as db:
            article = workspace.verified(self.repo, self.root, workspace.head(db))
        binding = article["binding"]
        config = dict(schema="english-word-focus-v1", stage="after_translation", **binding, unit_id="S03",
                      translation="茶凉时，她还没离开椅子就写了两页。", vocabulary=self.note,
                      comparisons=[dict(status="candidate", label="补充对照", target_text="chair",
                                        target_translation="椅子", text="chain", translation="链条",
                                        distinction="Final r or n.", highlight=["r", "n"])])
        path = self.repo / exam_lexicon.LEXICON_DB
        path.parent.mkdir(parents=True, exist_ok=True)
        examples = {}
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE meta(name, value);
                CREATE TABLE papers(id, year, series);
                CREATE TABLE units(id, paper_id, kind, scope, text, surface_text, lemma_text);
            """)
            db.execute("INSERT INTO meta VALUES ('schema',?)", (json.dumps(exam_lexicon.SCHEMA),))
            for year, form, gloss in [(2011, "chair", "椅子"), (2012, "chain", "链条"), (2099, "chain", "链条")]:
                uid, sentence = f"{year}-I:p-section2-part-a-1-1", f"A {form}."
                db.execute("INSERT INTO papers VALUES (?,?,'I')", (year, year))
                db.execute("INSERT INTO units VALUES (?,?,'passage','main',?,?,?)",
                           (uid, year, sentence, "a " + form, "a " + form))
                examples[year] = dict(unit_id=uid, surface=form, example=sentence, meaning=gloss, translation=gloss + "。",
                                      structure=dict(rows=[[["n", sentence[:-1], gloss, "noun"]]], edges=[]))
        self.enterContext(patch("english_pipeline.diagram_context.query_memory_context", return_value={}))
        def publish(other):
            return figures.compile_figure(self.ctx, binding, "S03", article["sections"]["S03"],
                                          {"kind": "word", "data": config}, reading={"text": "主席"},
                                          exam_usages={"chair": [examples[2011]], "chain": [other]})
        for other in (examples[2099], dict(examples[2012], example="An invented chain.")):
            with self.assertRaises(ValidationError):
                publish(other)
        self.assertFalse(list((self.root / "figures").glob("*.html")))
        digest, words = publish(examples[2012])
        self.assertEqual([w["source_form"] for w in words], ["chair"])
        data = figures.read_figure(self.root, digest).decode()
        for year in (2011, 2012):
            self.assertIn(examples[year]["unit_id"], data)
        self.assertNotIn(examples[2099]["unit_id"], data)

    def test_historical_contrast_is_lookup_only_and_not_a_new_attempt(self):
        model = model_with_notes()
        node = model["nodes"][0]
        node["personal_observation"] = dict(key="phrase:Silver cranes", correction="prior", contrasts=[
            dict(target_text="silver", target_translation="银色的", text="quicksilver", translation="水银",
                 distinction="A different metal."),
            dict(target="cranes", target_meaning="鹤", other="storks", other_meaning="鹳", distinction="Other birds.")])
        # New cards expose both sides. An old saved panel without the marker only
        # offered its correction, even if its hidden data already held contrasts.
        renderer = figures.native_renderer(self.repo)
        current = renderer.render_sentence(model, self.root / "current.html")[1].encode()
        legacy = current.replace(b"<!--reading-history-contrasts-v1-->\n", b"")
        self.assertNotEqual(current, legacy)
        visible = list(figures.reading_lookup_texts(model, history_cards=True))
        for term in ("quicksilver", "storks"):
            self.assertIn(term, visible)
            self.assertTrue(figures.reading_figure_has_word(current, term))
            self.assertFalse(figures.reading_figure_has_word(legacy, term))
        self.assertEqual(figures.reading_feedback_check(model)["status"], "not_applicable")
