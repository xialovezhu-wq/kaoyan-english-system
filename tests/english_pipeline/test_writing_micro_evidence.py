"""Synthetic, offline checks of writing corrections and post-reading example selection."""
from argparse import Namespace
from copy import deepcopy
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from english_pipeline import writing_common as common, writing_workspace as ws, writing_practice as practice
from english_pipeline import writing_practice_cli as micro
from english_pipeline.errors import ValidationError
from english_pipeline.reading_writing_tasks import SURFACES
from english_pipeline.util import atomic_write_json, file_sha256, object_sha256, text_sha256
from scripts import english_writing as cli
from tests.english_pipeline import test_reading_counts as corpus, test_example_evidence as examples
from tests.english_pipeline.test_gap_wstudio import diagram


class CorrectionBatchTests(TestCase):
    def setUp(self):
        case = corpus.ReadingEvidenceTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.repo, self.path = case.repo, case.path
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE units SET text='We made progress. Work, today.'")
            db.execute("UPDATE units SET text='Teams make progress. They make progress.' "
                       "WHERE id='2010-I:p-section2-part-a-1-2'")
        self.root = self.repo / "reader"
        thread = str(uuid4())
        self.key = "SYN-WRITING-" + object_sha256(thread)[:24]
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID=thread))
        self.enterContext(patch.object(cli,"context",return_value=(self.repo, self.root)))
        self.show = self.enterContext(patch.object(cli,"deliver",return_value={"status":"update_only"}))
        original = self.repo / "lesson.mp4"
        original.write_bytes(b"synthetic course video")
        ws.enter(self.repo, self.root, self.key, dict(lesson_id="L1", course="Course", section="Examples",
                 source_id="SYN-video", task_profile="kaoyan_i_chart", goal="Show a difference.", prompt="Try.",
                 video_material=dict(path=str(original),sha256=file_sha256(original))))
        correction = dict(label="phrase", original="move ahead", replacement="make progress on this", reason="Scope",
                          core="make progress", candidates=["made progress", "move ahead"])
        self.notes = [dict(title="Contrast", body="A phrase", original_text="Teams move ahead.",
                           diagram=diagram("Teams", "move ahead"), corrections=[correction]),
                      dict(title="Tense", body="Past", corrections=[
                          dict(label="tense", original="make progress", replacement="made progress",reason="Past"),
                          dict(label="editing", original="，", replacement="。", reason="Punctuation")])]

    def update(self, revision, notes, stage="guided"):
        args = Namespace(action="update", revision=revision, synthetic=True, update_only=True)
        with patch.object(cli.sys, "stdin", StringIO(json.dumps(dict(stage=stage,notes=notes)))):
            return cli.run(args)

    def test_corrections_are_read_before_commit_and_candidates_stay_private(self):
        calls = []
        lookup, commit = common.correction_evidence, ws.commit
        def read(*args, **kwargs):
            calls.append(("read", kwargs["turn"]))
            return lookup(*args, **kwargs)
        def write(folder, state):
            calls.append(("save", state["revision"]))
            return commit(folder,state)
        with patch.object(common,"correction_evidence",side_effect=read), patch.object(ws,"commit",side_effect=write):
            result = self.update(1,self.notes)
        self.assertEqual(calls,[("read",self.key+":2"),("save",2)])
        report = result["correction_evidence"]
        first, second, punctuation = report["items"]
        self.assertEqual((report["status"],report["corpus_version"]),("ready","fixture"))
        self.assertEqual((first["original"], first["replacement"]),("move ahead","make progress on this"))
        self.assertEqual([item["form"] for item in first["candidates"]], ["made progress","move ahead"])
        self.assertEqual((first["core"]["exact"]["hits"], first["core"]["exact"]["texts"]), (2,1))
        self.assertEqual((second["exact"]["hits"],second["with_word_forms"]["hits"]),(68,70))
        self.assertEqual((second["source"]["year"],second["source"]["text_number"]), (2010,1))
        self.assertIn("made progress",second["source"]["quote"])
        self.assertEqual((punctuation["status"],punctuation["exact"]),("not_applicable",None))
        saved = ws.current(self.root,self.key)
        self.assertEqual(result["saved"],ws.metadata(saved))
        self.assertEqual(saved["notes"][0]["corrections"][0]["offset"],6)
        self.assertEqual(saved["correction_evidence"], report)
        view = ws.projection(self.repo,self.root,self.key)
        self.assertNotIn("correction_evidence",view)
        self.assertNotIn('"candidates"',json.dumps(view))
        self.assertNotIn('"original_evidence"',json.dumps(view))
        public = view["cards"][0]["corrections"][0]
        self.assertNotIn("core", public)
        self.assertEqual(public["reading_evidence"]["core"]["form"], "make progress")
        self.assertEqual(public["replacement"], first["replacement"])
        self.assertEqual(public["reading_evidence"]["exact"]["hits"], first["exact"]["hits"])
        next_report = self.update(2,self.notes,"review")["correction_evidence"]
        self.assertEqual(next_report["turn"],self.key+":3")
        self.assertNotEqual(next_report["receipt_sha256"],report["receipt_sha256"])
        self.assertFalse((self.repo/"bank/learning_events.jsonl").exists())

    def test_legacy_correction_with_no_corpus_and_ordinary_note_are_still_accepted(self):
        self.path.unlink()
        row = self.notes[0]["corrections"][0]
        row.pop("core")
        row.pop("candidates")
        result = self.update(1,self.notes)
        proof = result["correction_evidence"]
        self.assertEqual(proof["status"], "unavailable")
        self.assertIsNone(proof["items"][0]["exact"])
        self.assertIsNone(proof["items"][1]["source"])
        # #110 preserves prior corrections on incremental updates. Refresh
        # their internal proof without returning private candidates as new work.
        next_result = self.update(2,[dict(title="Reading", body="Continue.")])
        self.assertEqual(ws.current(self.root,self.key)["correction_evidence"]["turn"],self.key+":3")
        self.assertNotIn("correction_evidence", next_result)
        self.assertEqual(next_result["saved"]["revision"],3)

    def test_stale_revision_malformed_candidates_and_wrong_receipt_do_not_publish(self):
        before = ws.current(self.root, self.key)
        with patch.object(common,"correction_evidence",side_effect=AssertionError("stale lookup")), self.assertRaises(ValidationError):
            self.update(0,self.notes)
        bad = deepcopy(self.notes)
        bad[0]["corrections"][0]["candidates"] = "not a list"
        with self.assertRaises(ValidationError):
            self.update(1,bad)
        for how in ("turn", "order", "digest"):
            proof = common.correction_evidence(self.repo, [r for n in self.notes for r in n["corrections"]],
                                                turn=self.key+":2")
            del proof["receipt_sha256"]
            if how == "turn":
                proof["turn"] = self.key + ":1"
            if how == "order":
                proof["items"].reverse()
            proof["receipt_sha256"] = "wrong" if how == "digest" else object_sha256(proof)
            with self.subTest(how=how), patch.object(common,"correction_evidence",return_value=proof), self.assertRaises(ValidationError):
                self.update(1,self.notes)
        self.show.assert_not_called()
        self.assertEqual(ws.current(self.root,self.key),before)


SKILL = "writing_skill:reader_action"


class ReadingSentenceTests(TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.repo / ".writing-reader"
        self.session = str(uuid4())
        self.key = "WRITING-" + object_sha256(self.session)[:24]
        self.enterContext(patch.dict(os.environ, KAOYAN_ENGLISH_MICRO_WRITING="on"))

    def task(self, label="first", previous=None):
        prompt = "Write to the " + label + " group."
        return dict(task_id=label, task_version="1", rubric_version="1", task_type="genre",
                    task_genre="letter", target_skill_id=SKILL, target_description="Request a reply.",
                    mode="open" if previous else "training", previous_attempt=previous, prompt=prompt,
                    context_id=label, context_basis="Visit for " + label, task_relation="new_context",
                    observed_scope_complete=True, opportunity="applicable", opportunity_reason="A reply is needed.",
                    surfaces={k: dict(text=prompt if k == "prompt" else "", cue="none", support="none")
                              for k in SURFACES})

    def command(self, action, payload=None, *flags, expected=0):
        out = StringIO()
        with patch("sys.stdin", StringIO(json.dumps(payload))), redirect_stdout(out):
            code = micro.main([action, "--repo", str(self.repo), "--runtime", str(self.root),
                             "--session", self.session, *flags])
        self.assertEqual(code, expected, out.getvalue())
        return json.loads(out.getvalue())

    def current(self):
        return ws.current(self.root, self.key)

    def post(self, kind, *, coach=False, native=None, **fields):
        state = self.current()
        payload = dict(kind=kind, action_id=str(uuid4()), revision=state["revision"],
                       attempt_id=state["attempt_id"], **fields)
        return practice.operate(self.repo, self.root, self.key, payload, coach=coach, native=native)

    def feedback(self, text="Add a deadline.", **fields):
        draft = self.current()["micro"]["drafts"][-1]
        anchor = dict(draft_id=draft["id"], draft_sha256=draft["sha256"], quote=draft["text"])
        return self.post("feedback", coach=True, target_skill_id=SKILL, anchor=anchor, direction=text, **fields)

    def reading_task(self):
        case = examples.ExampleEvidence()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.repo = case.root
        self.root = self.repo / ".writing-reader"
        from english_pipeline import article_demo, article_source, article_workspace
        sentence = "We learned about local culture."
        context = article_demo.conversation(self.root, 0, [("user","source",sentence)])
        source_id = article_source.supplied_material(self.root, context.messages, context.session,
                                                   dict(message_id="source", quote=sentence))
        article_workspace.apply(self.repo, self.root, context,
                                dict(entity_key=source_id, operation="open", operation_id="open",
                                     active_unit_id="S01", originals="article"))
        article = article_source.read_article(self.repo, self.root, source_id)
        self.done = self.repo / "intake/receipts/completion/2026-12-01/read-1.json"
        atomic_write_json(self.done, dict(schema_version="english_article_completion_receipt_v2",
                                          completion_id="read-1",source_id=source_id,package_ids=["synthetic"]))
        ref = dict(source_id=source_id, unit_id="S01", source_hash=article["binding"]["source_hash"],
                   sentence_sha256=article["sections"]["S01"]["text_sha256"], completion_id="read-1",
                   completion_day="2026-12-01", completion_sha256=file_sha256(self.done))
        foundation = dict(item="culture", pos="noun", meaning="shared practices", user_wording="the culture in my town",
                          proposal=dict(examples.PROPOSAL),
                          naturalness_check=dict(status="passed", reason="Local culture fits the source and audience.",
                                                 example_sha256=text_sha256(examples.EXAMPLE)))
        task = dict(self.task(), task_type="relation", task_genre="sentence", source_ref=ref,
                    sentence_foundation=foundation)
        return case, dict(task=task, reading_completed=True)

    def test_generated_sentence_uses_live_selector_and_an_exact_naturalness_review(self):
        case, request = self.reading_task()
        unchanged = request["task"]["sentence_foundation"]
        for change in ("unselected", "pending", "stale_example", "mastered", "unapproved"):
            bad = deepcopy(request)
            foundation = bad["task"]["sentence_foundation"]
            if change == "unselected":
                foundation["proposal"]["writing_pattern_ref"] = "outside"
            elif change == "pending":
                foundation["naturalness_check"]["status"] = "pending_model_review"
            elif change == "stale_example":
                foundation["proposal"]["example"] += " Today."
            elif change == "mastered":
                path = self.repo / "bank/mastered_items.csv"
                original = path.read_text()
                from scripts import select_bbdc_foundation as selector
                path.write_text(original + ",".join("culture" if k == "item" else "" for k in selector.MASTERED_HEADER) + "\n")
            elif change == "unapproved":
                case.patterns[0]["status"] = "candidate"
                case.inputs()
            with self.subTest(change=change), self.assertRaises(ValidationError):
                practice.start(self.repo, self.root, self.key, bad)
            if change == "mastered":
                path.write_text(original)
            if change == "unapproved":
                case.patterns[0]["status"] = "corrected"
                case.inputs()
        opened = practice.start(self.repo, self.root, self.key, request)
        self.assertEqual(opened["status"], "offered")
        self.assertEqual(practice.start(self.repo, self.root, self.key, request)["status"], "already_offered")
        saved = self.current()["micro"]["task"]["sentence_foundation"]
        self.assertEqual(saved["proposal"], unchanged["proposal"])
        self.assertEqual(saved, unchanged)
        self.assertEqual(opened["sentence_check"]["selector_status"], "pending_model_review")
        self.assertEqual(opened["sentence_check"]["formal_write_count"], 0)
        self.assertNotIn(unchanged["proposal"]["example"], json.dumps(self.command("read")))
        self.post("submit", text="Our culture is changing.", base_draft=None)
        with self.assertRaises(ValidationError):
            self.feedback(example="An unreviewed sentence.")
        self.feedback(example=unchanged["proposal"]["example"])

    def test_open_and_non_lexical_reading_tasks_keep_their_existing_entry(self):
        self.enterContext(patch.object(practice, "completion"))
        self.enterContext(patch.object(practice, "source_return", return_value={"text": "A claim."}))
        ref = dict(source_id="SYN-story", unit_id="S1", completion_id="read-1")
        with patch("scripts.select_bbdc_foundation.check_example") as select:
            spec = dict(self.task(), task_type="evidence", task_genre="source_response", source_ref=ref)
            result = practice.start(self.repo, self.root, self.key, dict(task=spec, reading_completed=True))
            self.assertEqual(result["status"], "offered")
            task = dict(self.task("new", result["attempt_id"]), task_genre="sentence", source_ref=ref)
            self.post("submit", text="The evidence is limited.", base_draft=None)
            offered = practice.start(self.repo, self.root, self.key,
                                     dict(task=task, reading_completed=True, expected_revision=self.current()["revision"]))
            self.assertEqual(offered["status"], "offered")
            select.assert_not_called()

    def test_source_readback_and_old_no_example_task_preserve_drafts(self):
        _, request = self.reading_task()
        foundation = request["task"].pop("sentence_foundation")
        with patch("scripts.select_bbdc_foundation.check_example", side_effect=AssertionError("no generated example")):
            self.assertEqual(self.command("start", {**request, "reading_completed":False})["status"], "reading_in_progress")
            self.assertEqual(self.command("start", request)["status"], "offered")
            self.assertEqual(self.command("start", request)["status"], "already_offered")
            self.post("submit", text="A learner response.", base_draft=None)
            self.assertEqual(self.feedback()["status"], "saved")
        before = self.current()
        with self.assertRaises(ValidationError):
            self.feedback(example=examples.EXAMPLE)
        self.assertEqual(self.current(),before)
        self.assertEqual(self.feedback(example=examples.EXAMPLE, sentence_foundation=foundation)["status"], "saved")
        current = self.current()
        self.assertEqual(current["micro"]["drafts"],before["micro"]["drafts"])
        self.assertNotIn("sentence_foundation", current["micro"]["task"])
        self.assertEqual(current["micro"]["events"][-1]["sentence_foundation"]["proposal"], foundation["proposal"])
        self.assertNotIn("sentence_foundation", json.dumps(self.command("read")))
        self.assertNotIn(examples.EXAMPLE, json.dumps(self.command("read")))

    def test_revoked_completion_and_changed_selector_do_not_release_a_new_example(self):
        case, request = self.reading_task()
        for key in ("source_hash", "sentence_sha256", "completion_sha256"):
            stale = deepcopy(request)
            stale["task"]["source_ref"][key] = "0"*64
            with self.subTest(key=key), self.assertRaises(ValidationError):
                practice.start(self.repo,self.root,self.key,stale)
        self.assertEqual(self.command("start", request)["status"], "offered")
        self.post("submit",text="A first draft.",base_draft=None)
        before = self.current()
        case.patterns[0]["status"] = "candidate"
        case.inputs()
        with self.assertRaises(ValidationError):
            self.feedback(example=examples.EXAMPLE)
        self.assertEqual(self.current(), before)
        case.patterns[0]["status"] = "corrected"
        case.inputs()
        self.done.write_text("{}")
        with self.assertRaises(ValidationError):
            self.feedback(example=examples.EXAMPLE)
        self.assertEqual(self.current(), before)
