"""Synthetic course display, draft alignment, offer boundaries and evidence readback."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from english_pipeline import article_figures, reading_to_writing, writing_charts, writing_common
from english_pipeline import writing_templates, writing_habits, writing_sources, writing_workspace as ws
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, file_sha256, load_json, object_sha256
from tests.english_pipeline import test_reading_counts as reading_fixture


def diagram(subject="They", action="make progress"):
    return {"sentence": f"{subject} {action}.", "translation": "他们取得了进步。",
            "rows": [[["subject", subject, "他们", "主语"], ["verb", action, "取得了进步", "谓语"]]],
            "edges": [["subject", "verb", "backbone", "主谓"]]}


def sentence(title="One", subject="They", action="make progress"):
    d = diagram(subject, action)
    return dict(title=title, body="本句说明", original_text=d["sentence"], diagram=d)


def correction():
    return dict(sentence(), original_text="They move ahead.",
                corrections=[dict(label="搭配", original="move ahead", replacement="make progress",
                                  reason="对应进步", candidates=["advance quietly"])])


class WritingStudio(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.repo / "runtime"
        self.key = "SYN-WRITING-" + "a" * 24
        clip = self.repo / "fixture.mp4"
        clip.write_bytes(b"synthetic identity")
        self.request = dict(lesson_id="L1", course="Synthetic", section="Topic", goal="Private lesson goal",
                            task_profile="kaoyan_i_chart", source_id="SYN-clip", prompt="Task one",
                            video_material={"path": str(clip), "sha256": file_sha256(clip)})
        self.asset = dict(lemma="make progress", sense="取得进步", collocation="make progress",
                          function="verb", register="neutral")

    def corpus(self):
        fixture = reading_fixture.ReadingEvidenceTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        target = self.repo / writing_common.LEXICON_DB
        target.parent.mkdir(parents=True)
        target.write_bytes(fixture.path.read_bytes())
        with closing(sqlite3.connect(target)) as db, db:
            db.execute("UPDATE units SET text='Teams make progress. They make progress.' "
                       "WHERE id='2010-I:p-section2-part-a-1-2'")

    def start(self, **extra):
        return ws.enter(self.repo, self.root, self.key, {**self.request, **extra})

    def change(self, stage="guided", notes=None, **options):
        revision = ws.current(self.root, self.key)["revision"]
        return ws.update(self.repo, self.root, self.key, revision, stage, [] if notes is None else notes, **options)

    def projection(self):
        return ws.projection(self.repo, self.root, self.key)

    def assert_rejected(self, *args, **kwargs):
        before = ws.current(self.root, self.key)
        with self.assertRaises(ValidationError):
            self.change(*args, **kwargs)
        self.assertEqual(ws.current(self.root, self.key), before)

    def test_incomplete_open_waits_without_replacing_or_reviving_a_lesson(self):
        first = ws.enter(self.repo, self.root, self.key, {})
        self.assertEqual((first["stage"], self.projection()["inventory"]), ("standby", []))
        self.assertEqual(ws.enter(self.repo, self.root, self.key, dict(self.request, video_material={})), first)
        opened = self.start()
        self.assertEqual(opened["revision"], first["revision"] + 1)
        for status in ("active", "suspended"):
            self.assertEqual(ws.current(self.root, self.key)["status"], status)
            before = ws.current(self.root, self.key)
            with self.assertRaises(ValidationError):
                ws.enter(self.repo, self.root, self.key, dict(self.request, goal=" "))
            self.assertEqual(ws.current(self.root, self.key), before)
            if status == "active":
                ws.pause(self.root, self.key)
        with self.assertRaises(ValidationError):
            ws.enter(self.repo, self.root, self.key, dict(self.request, video_material=dict(
                self.request["video_material"], sha256="0" * 64)))

    def test_queued_action_needs_coach_events_for_this_session_and_version(self):
        self.start()
        def post():
            s = self.projection()
            return ws.actions(self.root, self.key, posted=dict(
                session_id=self.key, lesson_id=s["lesson_id"], payload_revision=s["revision"],
                access_epoch=s["access_epoch"], action_id=str(uuid4()), kind="request_explanation"))["action_id"]
        first = post()
        self.assertEqual(ws.actions(self.root, self.key)["actions"][0]["status"], "queued")
        with self.assertRaises(ValidationError):
            ws.actions(self.root, self.key, ack=first)
        ws.actions(self.root, self.key, coach_read=True)
        late = post()
        with self.assertRaises(ValidationError):
            ws.actions(self.root, self.key, ack=late)
        for _ in range(2):
            self.assertEqual(ws.actions(self.root, self.key, ack=first)["status"], "coach_read")
        ws.actions(self.root, self.key, coach_read=True)
        self.change("attempt", practice=dict(phase="transfer", prompt="New task"))
        with self.assertRaises(ValidationError):
            ws.actions(self.root, self.key, ack=late)
        new = post()
        events = ws.actions(self.root, self.key, coach_read=True)
        self.assertEqual([a["action_id"] for a in events["actions"]], [new])
        self.assertEqual(events["lesson_id"], self.projection()["lesson_id"])

    def test_incremental_corrections_keep_figures_and_one_review_identity(self):
        self.start()
        a = correction()
        b = sentence("Two", "We", "wait")
        drafts = [{"id": "first", "text": "They move ahead.\n\nWe wait."}]
        state = self.change(notes=[a], review_drafts=drafts)
        first = self.projection()
        self.assertNotIn("figure", a)
        self.assertNotIn("offset", a["corrections"][0])
        self.assertEqual(first["cards"][0]["corrections"][0]["offset"], 5)
        self.assertEqual(first["cards"][0]["diagram_source"], "corrected")
        state2 = self.change(notes=[b])
        second = self.projection()
        self.assertEqual(first["cards"][0], second["cards"][0])
        self.assertEqual((state["lesson_id"],state["attempt_id"],state["access_epoch"]),
                         (state2["lesson_id"],state2["attempt_id"],state2["access_epoch"]))
        self.assertEqual(second["cards"][1]["draft_offset"], drafts[0]["text"].index("We"))
        self.assertEqual(second["cards"][1]["original_text"], "We wait.")
        self.assertEqual(second["cards"][1]["diagram_source"], "original")
        review = self.change("review")
        seen = self.projection()
        self.assertEqual(seen["review_drafts"], drafts)
        self.assertEqual(seen["cards"], second["cards"])
        self.assertNotIn("advance quietly", json.dumps(seen))
        amended = deepcopy(a)
        amended["corrections"][0]["reason"] = "新说明"
        self.change("review", [amended])
        revised = self.projection()["cards"]
        self.assertEqual(revised[1], seen["cards"][1])
        self.assertEqual(revised[0]["corrections"][0]["id"], first["cards"][0]["corrections"][0]["id"])
        self.assertEqual(revised[0]["corrections"][0]["reason"], "新说明")
        original = load_json(ws.folder(self.root,self.key) / "revisions" / f'{review["revision"]}.json')
        self.assertEqual(original, review)
        self.assert_rejected("review", [amended], review_drafts=[{"id":"first","text":"Replaced."}])

    def test_review_order_and_duplicate_unicode_spans(self):
        self.start()
        a, b = sentence(), sentence("Two", "We", "wait")
        drafts = [{"id": "first", "text": "🍀 They make progress.\nWe wait.  We wait."}]
        self.assert_rejected(notes=[a, b], review_drafts=drafts)
        b["draft_offset"] = drafts[0]["text"].index("We")
        self.assert_rejected(notes=[b, a], review_drafts=drafts)
        self.assert_rejected(notes=[a, dict(b, draft_offset=True)], review_drafts=drafts)
        self.assert_rejected(notes=[a, a], review_drafts=drafts)
        self.change(notes=[a, b, dict(b, draft_offset=drafts[0]["text"].rindex("We"))], review_drafts=drafts)
        cards = self.projection()["cards"]
        self.assertEqual([c["draft_offset"] for c in cards], [2, b["draft_offset"], drafts[0]["text"].rindex("We")])
        self.assertTrue(all(c["figure"] for c in cards))
        self.assertEqual(len({c["figure"] for c in cards}), 3)
        self.assert_rejected(notes=[dict(a, diagram=diagram("They", "wait"))])

    def test_later_draft_binding_does_not_duplicate_existing_sentences(self):
        self.start()
        a, b = sentence(), sentence("Two", "We", "wait")
        self.change(notes=[b])
        old = self.projection()["cards"][0]
        self.change(notes=[a],review_drafts=[dict(id="first",text="They make progress.\n\nWe wait.")])
        first, second = self.projection()["cards"]
        self.assertEqual(first["draft_offset"],0)
        self.assertEqual(second["figure"],old["figure"])
        self.change(notes=[dict(b,body="继续订正")])
        cards = self.projection()["cards"]
        self.assertEqual(len(cards),2)
        self.assertEqual(cards[1]["figure"],old["figure"])

    def test_diagram_source_requires_all_edits_bound_before_normalizing_whitespace(self):
        from english_pipeline.writing_card_evidence import diagram_source
        original = "🍀 They  move ahead."
        edits = [dict(offset=original.index(word),original=word,replacement=replacement)
                 for word,replacement in (("move","make"),("ahead","progress"))]
        self.assertEqual(diagram_source(original, edits, "🍀 They move ahead."), "original")
        self.assertEqual(diagram_source(original, edits, "🍀 They make progress."), "corrected")
        for variant in ("🍀 They make ahead.", "🍀 They move progress.", "They make progress.", "🍀 They make progress?"):
            self.assertIsNone(diagram_source(original, edits, variant))
        for rows in (list(reversed(edits)), edits*2, [dict(edits[0],offset=True)], [dict(edits[0],offset=7)]):
            self.assertIsNone(diagram_source(original, rows, original))
        self.start()
        state = self.change(notes=[correction()])
        state["notes"][0]["diagram"] = diagram("We","wait")
        ws.commit(ws.folder(self.root,self.key),dict(state,revision=state["revision"]+1))
        with self.assertRaises(ValidationError):
            self.projection()

    def test_additional_correction_to_same_sentence_keeps_untouched_offsets(self):
        self.start()
        first = sentence(action="move ahead")
        row = dict(label="One",original="move",replacement="go",reason="第一处")
        self.change(notes=[dict(first,corrections=[row])])
        old = self.projection()["cards"][0]["corrections"][0]
        extra = dict(label="Two",original="ahead",replacement="forward",reason="第二处")
        self.change(notes=[dict(first,corrections=[extra])])
        new = self.projection()["cards"][0]["corrections"]
        self.assertEqual(new[0], old)
        self.assertEqual([r["offset"] for r in new],[5,10])
        self.assertNotEqual(new[0]["id"],new[1]["id"])
        overlap = dict(extra,original="ve ah")
        self.assert_rejected(notes=[dict(first,corrections=[overlap])])

    def test_sentence_diagrams_cover_both_languages_in_order_and_templates_wait(self):
        state = self.start(assets=[self.asset])
        spec = ws.spec_for(self.repo, state)
        key = next(iter(spec["assets"]))
        template = dict(asset_id=key, task_profile=spec["task_profile"], source_id=ws.source_id(spec),
                        expression="They make progress. We wait.", version=2, applies_when="context", avoid_when="limit")
        atomic_write_json(self.repo / "intake/writing-view/current.json", {"modules":[template]})
        a = dict(title="One", body="示范", kind="template", diagram=diagram())
        b = dict(title="Two", body="示范", kind="template", diagram=diagram("We", "wait"))
        self.assert_rejected(notes=[dict(title="Examples", body=template["expression"])])
        self.assert_rejected(notes=[dict(title="Single", body="They make progress.")])
        for kind in ("example", "template", "rewrite", "suggestion"):
            self.assert_rejected(notes=[dict(title="A", body="说明", kind=kind)])
        self.assert_rejected(notes=[dict(a, diagram=dict(diagram(), edges=[]))])
        collapsed = dict(diagram(),rows=[[["all","They make progress.","他们取得进步","整句"]]],edges=[])
        self.assert_rejected(notes=[dict(a,diagram=collapsed)])
        self.assert_rejected(notes=[dict(a, diagram=dict(diagram(), translation="English only"))])
        self.assert_rejected(notes=[dict(a, diagram=diagram("They", "make progress. We wait"))])
        reversed_rows = diagram()
        reversed_rows["rows"][0].reverse()
        self.assert_rejected(notes=[dict(a, diagram=reversed_rows)])
        self.change("review", [a])
        partial = self.projection()
        self.assertEqual(partial["templates_awaiting_diagrams"], 1)
        self.assertNotIn(template["expression"], json.dumps(partial))
        self.change("review", [b])
        complete = self.projection()
        cards = complete["cards"][:2]
        self.assertEqual([c["template"]["part"] for c in cards], [1,2])
        self.assertNotIn("templates_awaiting_diagrams", complete)
        for c, source in zip(cards, (a,b)):
            html = article_figures.read_figure(self.root, c["figure"]).decode()
            [data] = article_figures.SENTENCE_PAYLOAD.findall(html)
            payload = json.loads(data)
            self.assertEqual(payload["sentence"], source["diagram"]["sentence"])
            self.assertEqual(payload["translation"], source["diagram"]["translation"])
            self.assertEqual(payload["edges"][0]["to"], "verb")
        self.change(notes=[dict(title="Result", body="本轮过关")])
        self.assertEqual([c["figure"] for c in self.projection()["cards"][:2]], [c["figure"] for c in cards])

    def test_handout_fixed_chunks_and_practical_advice_are_distinct(self):
        self.start(assets=[self.asset])
        verified = self.seed_source()
        note = dict(sentence(), kind="handout")
        drafts = [{"id":"handout","text":verified["source_quote"]}]
        self.assert_rejected(notes=[note], review_drafts=drafts)
        note["chunk_roles"]={"subject":"slot","verb":"fixed"}
        self.assert_rejected(notes=[note], review_drafts=[dict(drafts[0],text="Wrong source.")])
        self.change(notes=[note, dict(title="Try", body="建议", kind="suggestion", diagram=diagram("We", "wait"))],
                    review_drafts=drafts)
        cards = self.projection()["cards"]
        self.assertEqual([c["kind"] for c in cards[:2]], ["handout", "suggestion"])
        self.assertEqual(cards[0]["original_text"], verified["source_quote"])
        html = article_figures.read_figure(self.root, cards[0]["figure"]).decode()
        model = json.loads(article_figures.SENTENCE_PAYLOAD.findall(html)[0])
        self.assertEqual([n["note"] for n in model["nodes"]], ["Replaceable slot","Fixed phrase"])

    def seed_source(self):
        state = ws.current(self.root, self.key)
        spec = ws.spec_for(self.repo, state)
        asset = next(iter(spec["assets"].values()))
        asset.update(source_quote="They make progress.", source_channel="publisher_native_text",
                     reading_sources=[dict(source_id="SYN-R", unit_id="P1-S1", reference_id="2010 Text 1",
                                           paragraph_id="P1", sentence="Teams make progress.",
                                           visibility="article_language_only")])
        sha = object_sha256(spec)
        atomic_write_json(ws.lesson_file(self.repo,sha), spec)
        ws.commit(ws.folder(self.root,self.key), dict(state, revision=state["revision"]+1, source_version=sha))
        return asset

    def test_vocabulary_and_replacement_share_surface_counts_and_verified_example(self):
        self.corpus()
        self.start(assets=[self.asset])
        self.seed_source()
        note = correction()
        row = note["corrections"][0]
        example = dict(source_id="SYN-R", unit_id="P1-S1", quote="Teams make progress.", meaning_zh="团队取得进步")
        row["reading_example"] = dict(example, quote="Unverified")
        self.assert_rejected("review", [note])
        row["reading_example"] = example
        self.change("review", [note], review_drafts=[{"id":"first","text":"🍀 They move ahead."}])
        page = self.projection()
        chosen = page["cards"][0]["corrections"][0]
        self.assertEqual(chosen["reading_example"]["writing_offset"], 7)
        self.assertEqual(chosen["reading_example"]["writing_quote"], "move ahead")
        self.assertEqual(chosen["reading_example"]["meaning_zh"], "团队取得进步")
        proof = chosen["reading_evidence"]
        self.assertEqual((proof["exact"]["hits"], proof["exact"]["texts"]), (2,1))
        self.assertEqual(proof["with_word_forms"]["hits"], 70)
        self.assertEqual([proof["source"][k] for k in ("year","text_number","paragraph_number")], [2010,1,2])
        self.assertEqual(len(page["cards"][1]["reading_evidence"]), 2)
        for entry in page["cards"][1]["reading_evidence"]:
            self.assertEqual(entry["exact"], proof["exact"])
            self.assertEqual(entry["corpus_version"], proof["corpus_version"])
        self.assertNotIn("advance quietly", json.dumps(page))
        self.assertNotIn("source_paragraphs", json.dumps(page))
        self.change("review", [dict(title="Words", body="make progress · 进步\nmake progress · 再次使用")])
        repeated = self.projection()["cards"][1]["reading_evidence"]
        self.assertEqual([e["exact"] for e in repeated], [proof["exact"], proof["exact"]])

    def test_private_chart_preparation_never_escapes_to_an_offer_or_transfer(self):
        self.start(assets=[self.asset])
        self.change(notes=[sentence()])
        req = {"targets": [], "prompt_zh": "先给出的数据为87%，再写两项"}
        target = dict(prediction_id="TEST", vocabulary_check={"reference_en":"Private coaching text"})
        chart = dict(purpose="p1", id="fixture", figure="1"*64, theme="Transit")
        with patch.object(reading_to_writing,"bind_variant",return_value=(req["prompt_zh"],target)), \
             patch.object(writing_charts, "prepare",return_value=chart) as prepare:
            kwargs = {"reading_variant":req, "training_chart":{"purpose":"p1"}}
            for details in ({"notes":[dict(title="Hint",body="选好数据")]},{"page_permission":"lesson_page"},
                            {"review_drafts":[{"id":"first","text":"Private"}]}, {"question_vocabulary":{}},
                            {"practice":{"phase":"first_draft","prompt":"other"}}):
                self.assert_rejected(**kwargs, **details)
            state = self.change(**kwargs)
            self.assertEqual(prepare.call_args.kwargs["reading_target"], target)
            offered = self.projection()
            self.assertEqual([c["id"] for c in offered["cards"]], ["training-chart", "task"])
            self.assertEqual(offered["cards"][1]["body"], ws.CHART_TASKS["p1"])
            self.assertNotIn("87%", json.dumps(offered,ensure_ascii=False))
            self.assertNotIn("Private", json.dumps(offered))
            self.assertNotIn("make progress", json.dumps(offered))
            self.change("attempt")
            self.assertEqual(self.projection()["cards"], offered["cards"])
            self.assert_rejected("attempt", [sentence()])
            self.change("attempt", practice=dict(phase="transfer",prompt="Different task"))
            self.assertEqual([c["id"] for c in self.projection()["cards"]], ["task"])
            self.assertNotIn("assigned_target", ws.current(self.root,self.key))
            self.assertNotIn("training_chart", ws.current(self.root,self.key))
            self.assertNotEqual(self.projection()["access_epoch"], state["access_epoch"])

    def test_bound_chart_offer_keeps_original_figure_but_withholds_prediction_cues(self):
        from tests.english_pipeline.test_gap_wplan import ChartTests
        fixture = ChartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.repo, self.root = fixture.repo, fixture.root
        self.start()
        with patch.object(reading_to_writing, "bind_variant", return_value=("先挑出 87%。", fixture.target)):
            state = self.change(reading_variant={"targets":[]},training_chart=fixture.request)
        chart = state["training_chart"]
        self.assertIn("Public venues", writing_charts.chart_card(chart)["body"])
        for _ in range(2):
            visible, question = self.projection()["cards"]
            self.assertEqual(visible["figure"],chart["figure"])
            self.assertIn(fixture.proto, visible["body"])
            for private in ("Public venues", "P1", "L1", "private term", "87%"):
                self.assertNotIn(private, visible["body"] + question["body"])
            self.assertEqual(question["body"],ws.CHART_TASKS["p1"])
            state = self.change("attempt")
        bad = dict(chart,prediction_title="Different forecast")
        with self.assertRaises(ValidationError):
            ws._chart_card(bad,question_only=True)

    def test_authorized_term_subset_and_replay_never_auto_publish_private_preparation(self):
        self.start()
        raw = dict(targets=[], prompt_zh="请写本句")
        target = dict(prediction_id="TEST", vocabulary_check={"reference_en":"Private answer"})
        term = dict(id="item", en="walk", zh="走", stars=1, label="One star", exact_hits=2, exact_texts=1,
                    handout_ids=["item"], forecast_ids=["TEST"])
        terms = dict(revision=object_sha256([term]), items=[term])
        with patch.object(reading_to_writing, "bind_variant", return_value=(raw["prompt_zh"],target)):
            self.change(reading_variant=raw)
        self.assertEqual(self.projection()["cards"][0]["body"], raw["prompt_zh"])
        self.assertNotIn("question_vocabulary", self.projection())
        with patch.object(writing_templates, "lookup", return_value={"reading_status":"unverified"}):
            self.assert_rejected(notes=[sentence()], question_vocabulary=terms)
        with patch.object(writing_templates, "lookup", return_value={"selection":{"question_vocabulary":terms}}):
            false = [dict(term,exact_hits=23)]
            self.assert_rejected(notes=[sentence()],question_vocabulary=dict(items=false,revision=object_sha256(false)))
            self.change(notes=[sentence()],question_vocabulary=terms)
        self.assertEqual(self.projection()["question_vocabulary"],terms)
        self.assertNotIn("Private answer",json.dumps(self.projection()))
        self.change("attempt")
        self.assertNotIn("question_vocabulary",self.projection())
        self.assertNotIn("walk",json.dumps(self.projection()))

    def test_word_use_review_covers_each_whole_draft_including_correct_sentences(self):
        self.start()
        target = {"prediction_id":"P1","theme_items":[dict(id="P",span="make progress",layer="core"),
                                                      dict(id="W",span="wait",layer="core")]}
        with patch.object(reading_to_writing, "bind_variant", return_value=("请写两句", target)):
            self.change(reading_variant={"targets":[]})
        first = dict(id="first", text="They move ahead.")
        rewrite = dict(id="rewrite", text="They make progress. We wait.")
        a, b = sentence(), sentence("Two","We","wait")
        state = self.change("review", [a,b], review_drafts=[first,rewrite])
        old, new = state["question_use_review"]
        self.assertEqual([(r["scope"],r["draft_id"]) for r in (old,new)],[("draft","first"),("draft","rewrite")])
        self.assertEqual([r["status"] for r in old["items"]],["not_found","not_found"])
        self.assertEqual([r["matched_spans"][0]["offset"] for r in new["items"]],[5,23])
        row = dict(label="Verb", original="wait", replacement="stay", reason="用法")
        amended = self.change("review",[dict(b, corrections=[row])])
        self.assertEqual(amended["question_use_review"], [old,new])
        self.assertNotIn("question_use_review", self.projection())
        self.assertNotIn("question_use_review",self.change("attempt"))

    def test_word_use_review_labels_local_excerpts_and_excludes_examples(self):
        self.start()
        target = {"prediction_id":"P1","theme_items":[dict(id="P",span="make progress",layer="core"),
                                                      dict(id="W",span="wait",layer="core")]}
        with patch.object(reading_to_writing,"bind_variant",return_value=("写两句",target)):
            self.change(reading_variant={"targets":[]})
        sample = dict(sentence(),kind="example")
        suggestion = dict(title="Advice",body="说明",kind="suggestion",diagram=diagram())
        self.assertNotIn("question_use_review",self.change(notes=[sample,suggestion]))
        proof, = self.change(notes=[sentence("Two","We","wait")])["question_use_review"]
        self.assertEqual((proof["scope"],proof["note"]),("excerpt",2))
        self.assertNotIn("draft_id",proof)
        self.assertEqual(proof["items"][0]["status"],"not_found")
        self.assertEqual(proof["items"][1]["matched_spans"],[{"offset":3,"quote":"wait"}])
        self.assertNotIn("result",json.dumps(proof))

    def test_chart_feedback_requires_current_learner_original_after_offer(self):
        thread = str(uuid4())
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID=thread))
        self.key = "WRITING-" + object_sha256(thread)[:24]
        self.start()
        chart = dict(purpose="p2", id="current", figure="f"*64, theme="Transit")
        with patch.object(reading_to_writing, "bind_variant", return_value=("私下备课句", {"prediction_id":"TEST"})), \
                patch.object(writing_charts, "prepare", return_value=chart):
            state = self.change(reading_variant={"targets":[]}, training_chart={"purpose":"p2"})
        issued = datetime.fromisoformat(state["chart_offer"]["at"].replace("Z", "+00:00"))
        before = (issued - timedelta(seconds=1)).isoformat()
        after = (issued + timedelta(seconds=1)).isoformat()
        msg = dict(message_id="M", role="user", created_at=after, content="They move ahead.", metadata={})
        transcript = writing_sources.Transcript("codex", thread, [], "synthetic", [], native=thread)
        with patch.object(writing_sources, "read_source", return_value=transcript) as read:
            self.assert_rejected(notes=[dict(title="Hint",body="选第一项")])
            self.assert_rejected("review")
            self.assert_rejected("course",page_permission="lesson_page")
            read.assert_not_called()
            for row in (dict(msg,created_at=before),dict(msg,role="assistant"),dict(msg,content="> They move ahead."),
                        dict(msg,content="They did something else.")):
                transcript.messages = [row]
                self.assert_rejected(notes=[correction()])
            transcript.messages = [msg]
            state = self.change(notes=[correction()])
            self.assertEqual(state["chart_draft_receipt"]["message_id"], "M")
            self.assertNotIn("chart_draft_receipt", self.projection())
            read.reset_mock()
            self.change("review")
            read.assert_not_called()
        self.assertEqual(self.projection()["cards"][0]["figure"],chart["figure"])
        self.change("attempt")
        self.assertNotIn("move ahead",json.dumps(self.projection()))

    def test_checked_handwritten_attachment_must_match_current_submission(self):
        thread = str(uuid4())
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID=thread))
        self.key = "WRITING-" + object_sha256(thread)[:24]
        self.start()
        chart = dict(purpose="p1", id="current", figure="f"*64, theme="Transit")
        with patch.object(reading_to_writing, "bind_variant", return_value=("备课", {"prediction_id":"TEST"})), \
                patch.object(writing_charts, "prepare", return_value=chart):
            state = self.change(reading_variant={"targets":[]}, training_chart={"purpose":"p1"})
        issued = datetime.fromisoformat(state["chart_offer"]["at"].replace("Z", "+00:00"))
        message = dict(message_id="M", role="user", created_at=(issued + timedelta(seconds=2)).isoformat(),
                       content="Handwritten draft", metadata={})
        transcript = writing_sources.Transcript("codex",thread,[message],"fixture",[],native=thread)
        original = self.repo / "synthetic.png"
        original.write_bytes(b"synthetic-attachment-identity")
        source = dict(message_id="M", checked_by="current_tutor", medium="handwritten", attachment_sha256=file_sha256(original))
        with patch.object(writing_sources,"read_source",return_value=transcript), \
                patch("english_pipeline.writing_sessions.attachments_for", return_value=([{"path":str(original)}], [])):
            self.assert_rejected(notes=[correction()], draft_source=dict(source,message_id="OTHER"))
            self.assert_rejected(notes=[correction()], draft_source=dict(source,attachment_sha256="0"*64))
            result = self.change(notes=[correction()],draft_source=source)
        self.assertEqual(result["chart_draft_receipt"]["attachment_sha256"],file_sha256(original))
        self.assertNotIn(file_sha256(original),json.dumps(self.projection()))

    def test_personal_template_binding_is_private_and_rechecked(self):
        self.start()
        note = dict(title="One", body="说明", kind="template", diagram=diagram(), habit_event_id="event-A")
        binding = {"event_id":"event-A", "habit_revision":"v1", "reading_evidence":"Private proof"}
        with patch.object(writing_habits,"template_revision",return_value=binding,create=True) as read:
            self.change(notes=[note])
            self.assertNotIn("event-A",json.dumps(self.projection()))
            read.return_value = dict(binding,habit_revision="v2")
            with self.assertRaises(ValidationError):
                self.projection()
            self.change("attempt")
            self.assertNotIn("Private proof", json.dumps(self.projection()))

    def test_new_verified_choice_replaces_the_same_slot_without_reentering_the_lesson(self):
        from tests.english_pipeline.test_gap_wtemplates import WritingEvidenceTests
        materials = WritingEvidenceTests()
        self.addCleanup(materials.doCleanups)
        materials.setUp()
        self.repo = materials.repo
        self.start()

        def choose(day, d):
            phrase = d["sentence"].rstrip(".")
            message = dict(message_id=str(day),role="user",content="I choose " + phrase,
                           created_at=f"2026-01-0{day}T00:00:00Z",metadata={})
            tr = writing_sources.Transcript("codex","synthetic",[message],"fixture",[])
            chosen = writing_habits.from_transcript(tr, dict(kind="template", slot="reply",usage="Reply.",
                expression=phrase,confirmation=dict(message_id=str(day),quote=phrase)))
            writing_habits.publish(self.repo, self.repo/"intake", [chosen])
            return dict(title="Choice " + str(day), body="说明",kind="template",
                        diagram=d,habit_event_id=chosen["event_id"])

        old = choose(1, diagram())
        before = self.change(notes=[old, sentence("Other", "You", "read")])
        new = choose(2, diagram("We","wait"))
        with self.assertRaises(ValidationError):
            ws.projection(self.repo, self.root, self.key, meta_only=True)
        self.assert_rejected(notes=[old])
        current = self.change(notes=[new])
        self.assertEqual(current["attempt_id"],before["attempt_id"])
        self.assertEqual([c["title"] for c in self.projection()["cards"]], ["Choice 2","Other"])
        self.assertEqual(current["notes"][1],before["notes"][1])
        prior = load_json(ws.folder(self.root,self.key) / "revisions" / f'{before["revision"]}.json')
        self.assertEqual(prior,before)

    def test_legacy_phrase_pair_and_missing_corpus_stay_unverified(self):
        self.start()
        row = dict(label="搭配",original="move ahead",replacement="make progress",reason="用法")
        note = dict(title="Compare",body="说明",corrections=[row])
        self.change(notes=[note])
        chosen = self.projection()["cards"][0]["corrections"][0]
        self.assertEqual(chosen["reading_evidence"]["status"], "unavailable")
        self.assertIsNone(chosen["reading_evidence"]["exact"])
        self.assertNotIn("offset",chosen)
        self.assert_rejected(notes=[dict(note,corrections=[dict(row,offset=0)])])
        self.assert_rejected(notes=[dict(note,corrections=[dict(row,replacement="They make progress.")])])
        self.assert_rejected(notes=[dict(note,corrections=[dict(row,original="They move ahead.")])])

    def test_direction_receipts_deduplicate_only_identical_event_observations(self):
        identity = {**self.asset, "asset_id":"RW-test", "edition":"test", "source_id":"S1", "source_sha256":"a"*64,
                    "pdf_page":1, "source_quote":"Word", "lines":[1], "readings":[dict(source_id="S",unit_id="U",sentence="Private")]}
        atomic_write_json(self.repo / ws.COURSE / "shared-language-assets.json",{"assets":[identity]})
        row = dict(event_id="E1",outcome="correct",hint_dependence="hint",phase="revision",matched=True,task_profile="p")
        directions = {"reading_recognition":[row,row],"writing_production":[dict(row,event_id="E2")]}
        path = self.repo / "intake/writing-view/current.json"
        atomic_write_json(path,{"directions":{"RW-test":directions}})
        [asset] = ws.links(self.repo, source="S",unit="U")["assets"]
        self.assertEqual(len(asset["directions"]["reading_recognition"]),1)
        receipts = asset["direction_receipts"]
        self.assertEqual(receipts["writing_production"]["event_ids"],["E2"])
        self.assertEqual({r["plan_status"] for r in receipts.values()},{"unverified"})
        self.assertNotEqual(receipts["writing_production"]["review_key"], receipts["reading_recognition"]["review_key"])
        self.assertEqual(ws.links(self.repo,asset_id="RW-test")["assets"],[asset])
        self.assertNotIn("Private",json.dumps(asset))
        self.assertNotIn("scheduled",json.dumps(asset))

        # Plan receipts are owned by the dated course. Two equal slots on
        # one date are one review, while a later retest remains a separate day.
        from english_pipeline import writing_plan
        current = receipts["reading_recognition"]
        slot = {k:current[k] for k in ("review_key","readback_sha256")}
        old = dict(slot, readback_sha256="f"*64)
        schedule = dict(days=[dict(date="2026-12-04",language_reviews=[slot,slot]),
                              dict(date="2026-12-05",language_reviews=[old]),
                              dict(date="2026-12-07",language_reviews=[slot])])
        calendar = self.repo/writing_plan.PLAN
        atomic_write_json(calendar, schedule)
        snapshot = calendar.read_bytes()
        planned = ws.links(self.repo,asset_id="RW-test")["assets"][0]["direction_receipts"]
        self.assertEqual(planned["reading_recognition"]["planned_dates"], ["2026-12-04","2026-12-07"])
        self.assertEqual(planned["reading_recognition"]["plan_status"], "scheduled")
        self.assertEqual(planned["writing_production"]["plan_status"], "unverified")
        self.assertEqual(calendar.read_bytes(), snapshot)
        schedule["days"][0]["language_reviews"] = [slot,old]
        atomic_write_json(calendar, schedule)
        with self.assertRaises(ValidationError):
            ws.links(self.repo,asset_id="RW-test")
        atomic_write_json(calendar, {"days":[dict(date="2026-02-30", language_reviews=[slot])]})
        with self.assertRaises(ValidationError):
            ws.links(self.repo,asset_id="RW-test")
        atomic_write_json(calendar, {"days":[schedule["days"][1]]})
        changed = ws.links(self.repo,asset_id="RW-test")["assets"][0]["direction_receipts"]
        self.assertEqual(changed["reading_recognition"]["plan_status"],"unverified")
        self.assertNotIn("planned_dates", changed["reading_recognition"])

        directions["reading_recognition"][1]=dict(row,outcome="incorrect")
        atomic_write_json(path,{"directions":{"RW-test":directions}})
        with self.assertRaises(ValidationError):
            ws.links(self.repo,asset_id="RW-test")
        atomic_write_json(path,{"directions":{}})
        [empty] = ws.links(self.repo,asset_id="RW-test")["assets"]
        self.assertEqual(empty["direction_receipts"]["reading_recognition"]["event_ids"],[])
        self.assertEqual(empty["direction_receipts"]["writing_production"]["plan_status"],"unverified")
