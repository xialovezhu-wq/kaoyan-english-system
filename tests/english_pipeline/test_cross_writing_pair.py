"""Offline replay from native writing revisions through both review documents and their display checks."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import os
import re
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from english_pipeline import article_service, article_figures, reading_to_writing, writing_habits, writing_sources
from english_pipeline import writing_workspace as ws
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, bytes_sha256, file_sha256, object_sha256
from english_pipeline.writing_themes import FORECASTS
from scripts import english_writing as cli, english_writing_review as service, writing_review_pair as pair
from tests.english_pipeline import test_gap_wstudio as studio, test_gap_wtemplates as bank
from tests.english_pipeline import test_display_correction_binding as display
from tests.english_pipeline.test_gap_wplan import PAGE_PNG


class CrossWritingPair(unittest.TestCase):
    def setUp(self):
        self.f = studio.WritingStudio()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.thread = str(uuid4())
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID=self.thread))
        self.f.key = self.key = "WRITING-" + object_sha256(self.thread)[:24]
        self.repo, self.root = self.f.repo, self.f.root
        self.enterContext(patch.object(service, "REPO", self.repo))
        self.enterContext(patch.object(service, "RUNTIME", self.root))
        self.source = service.ReviewSource(self.key)
        self.display = display.fake_owner()

    def route(self, path="projection"):
        def respond(status, data, *args):
            self.assertEqual(status, 200)
            return data
        request = SimpleNamespace(server=SimpleNamespace(server_port=1, repo=self.repo, root=self.root),
                                  headers={"Host": "127.0.0.1:1"}, path=f"/english/a/{self.key}/{path}",
                                  respond=respond)
        return article_service.Reader.read_route(request)

    def checked_pair(self):
        """Only the transport is simulated. Neither page, revision, figure nor binding is stubbed."""
        projection = self.route()
        state = ws.current(self.root, self.key)
        bundle = self.source.snapshot()
        binding, review = bundle["binding"], bundle["review"]
        self.display.check_binding(binding, projection, review)
        self.assertEqual(binding["token"], object_sha256(review))
        self.assertEqual({k: binding[k] for k in ws.metadata(state)}, ws.metadata(state))
        self.assertEqual(set(bundle["pages"]), {"/overview", "/detail"})
        for route, raw in bundle["pages"].items():
            self.assertEqual(bytes_sha256(raw), binding["documents"][route[1:]])
            payload, = re.findall(r'<script type="application/json" id="review-data">(.*?)</script>', raw.decode(), re.S)
            self.assertEqual(json.loads(payload), review)
            self.assertNotIn(b"advance quietly", raw)
        figures = [n["figure"] for n in state["notes"] if n.get("figure")]
        self.assertEqual([c["figure"] for c in review["cards"] if c.get("figure")], figures)
        for sha in figures:
            self.assertEqual(sha, bytes_sha256(article_figures.read_figure(self.root, sha)))
        # Reach the normal CLI path. No browser owner is installed in these fixtures.
        # A useful, bound pair must exist even though device placement remains pending.
        def read_http(_connection, path):
            self.assertTrue(path.startswith(f"/english/a/{self.key}/"))
            return self.route(path.rsplit("/", 1)[-1])

        layout = {"entity_key": self.key, "target_display_id": "fixture-left"}
        with patch.object(service, "health", side_effect=self.source.health), \
                patch.object(service.subprocess, "Popen", side_effect=AssertionError("no service launch")), \
                patch.object(cli, "ensure", return_value={}), patch.object(cli, "register"), \
                patch.object(cli, "display_home", return_value=self.root), \
                patch.object(cli, "manifest", return_value={"fixture": True}), \
                patch.object(cli, "call_owner", return_value=layout), patch.object(cli, "read_http", side_effect=read_http):
            receipt = cli.deliver(self.root, self.key, state, True)
        self.assertEqual(receipt["status"], "pending")
        self.assertEqual(receipt["errors"], ["writing_review_display_unavailable"])
        self.assertEqual(receipt["binding"], binding)
        return bundle

    def reject_pair(self, projection):
        with self.assertRaises(ValidationError):
            pair.render_pair(projection, lambda sha: article_figures.read_figure(self.root, sha), service.assets())

    def test_unmodified_original_diagram_and_two_corrections_remain_valid(self):
        self.f.start()
        note = studio.sentence(action="move ahead")
        note["corrections"] = [dict(label="One", original="move", replacement="go", reason="第一处"),
                               dict(label="Two", original="ahead", replacement="forward", reason="第二处")]
        self.f.change(notes=[note], review_drafts=[dict(id="first", text="They move ahead.")])
        bundle = self.checked_pair()
        card, = bundle["review"]["cards"]
        self.assertEqual(card["model"]["sentence"], "They move ahead.")
        self.assertEqual([r["offset"] for r in card["corrections"]], [5, 10])
        self.assertEqual(bundle["pages"]["/overview"].count(b'class="draft-mark"'), 2)
        note["diagram"] = studio.diagram(action="go forward")
        self.f.change(notes=[note])
        revised, = self.checked_pair()["review"]["cards"]
        self.assertEqual(revised["diagram_source"], "corrected")
        self.assertEqual(revised["model"]["sentence"], "They go forward.")
        self.assertEqual(revised["corrections"], card["corrections"])
        partial = self.route()
        partial["cards"][0]["corrections"].pop()
        self.reject_pair(partial)

    def test_incremental_corrections_and_changed_reasons_keep_original_offsets(self):
        self.f.start()
        note = studio.correction()
        draft = {"id": "first", "text": "They move ahead.\n\nWe wait."}
        self.f.change(notes=[note], review_drafts=[draft])
        first = self.checked_pair()
        self.f.change(notes=[studio.sentence("Two", "We", "wait")])
        self.f.change("review")
        recalled = self.checked_pair()
        note["corrections"][0]["reason"] = "新说明"
        self.f.change("review", [note])
        current = self.checked_pair()
        old, new = (b["review"]["cards"][0] for b in (first, current))
        self.assertEqual(current["review"]["drafts"][0]["text"], draft["text"])
        self.assertEqual(new["original_text"], "They move ahead.")
        self.assertEqual(new["model"]["sentence"], "They make progress.")
        self.assertEqual(new["corrections"][0]["id"], old["corrections"][0]["id"])
        self.assertEqual(new["corrections"][0]["offset"], 5)
        self.assertEqual(new["corrections"][0]["reason"], "新说明")
        self.assertEqual(current["review"]["cards"][1], recalled["review"]["cards"][1])
        self.assertNotEqual(current["binding"]["token"], recalled["binding"]["token"])
        with self.assertRaises(display.DisplayError):
            self.display.check_binding(recalled["binding"], self.route(), recalled["review"])

    def test_verified_reading_example_survives_both_pages_and_cannot_be_swapped(self):
        self.f.corpus()
        self.f.start(assets=[self.f.asset])
        self.f.seed_source()
        note = studio.correction()
        note["corrections"][0]["reading_example"] = dict(
            source_id="SYN-R", unit_id="P1-S1", quote="Teams make progress.", meaning_zh="团队取得进步")
        self.f.change("review", [note], review_drafts=[{"id": "first", "text": "🍀 They move ahead."}])
        self.f.change("review", [dict(title="Words", body="make progress · 进步\nmake progress · 再次使用")])
        bundle, page = self.checked_pair(), self.route()
        row = bundle["review"]["cards"][0]["corrections"][0]
        public = page["cards"][0]["corrections"][0]
        for key in ("reading_evidence", "reading_example"):
            self.assertEqual(row[key], public[key])
        self.assertEqual(row["reading_example"]["writing_offset"], 7)
        self.assertEqual(row["reading_evidence"]["exact"]["hits"], 2)
        self.assertEqual(row["reading_evidence"]["with_word_forms"]["hits"], 70)
        self.assertEqual(bundle["review"]["cards"][1]["reading_evidence"], page["cards"][1]["reading_evidence"])
        material, = bundle["review"]["materials"]
        self.assertEqual(material["reading_evidence"], page["cards"][2]["reading_evidence"])
        shifted = deepcopy(page)
        shifted["cards"][0]["corrections"][0]["reading_example"]["writing_offset"] += 1
        self.reject_pair(shifted)
        for field in ("reading_example", "reading_evidence"):
            changed = deepcopy(page)
            changed["cards"][0]["corrections"][0].pop(field)
            with self.subTest(field=field), self.assertRaises(display.DisplayError):
                self.display.check_binding(bundle["binding"], changed, bundle["review"])

    def test_handout_and_independent_suggestion_have_distinct_sources(self):
        self.f.start(assets=[self.f.asset])
        verified = self.f.seed_source()
        self.f.change(notes=[
            dict(studio.sentence(), kind="handout", chunk_roles={"subject": "slot", "verb": "fixed"}),
            dict(title="Try", body="建议", kind="suggestion", diagram=studio.diagram("We", "wait"))],
            review_drafts=[{"id": "handout", "text": verified["source_quote"]}])
        review = self.checked_pair()["review"]
        self.assertEqual([(d["id"], d["text"]) for d in review["drafts"]], [("handout", "They make progress.")])
        handout, suggestion = review["cards"]
        self.assertEqual(handout["draft_id"], "handout")
        self.assertEqual(suggestion["model"]["sentence"], "We wait.")
        self.assertIsNone(suggestion["draft_id"])
        self.assertIsNone(suggestion["draft_offset"])
        self.assertEqual(suggestion["kind"], "suggestion")

    def test_legacy_phrase_without_an_original_sentence_does_not_invent_a_draft(self):
        self.f.start()
        row = dict(label="搭配", original="move ahead", replacement="make progress", reason="用法")
        self.f.change(notes=[dict(title="Compare", body="说明", corrections=[row])])
        bundle = self.checked_pair()
        card, = bundle["review"]["cards"]
        chosen, = card["corrections"]
        self.assertIsNone(card["draft_id"])
        self.assertIsNone(card["figure"])
        self.assertNotIn("offset", chosen)
        self.assertEqual(chosen["reading_evidence"]["status"], "unavailable")
        self.assertIsNone(chosen["reading_evidence"]["exact"])
        self.assertEqual(bundle["review"]["drafts"], [dict(id="lesson", label="Lesson notes", text="说明")])
        self.assertIsNone(card.get("original_text"))
        self.assertIsNone(card.get("model"))
        self.assertIn(b"phrase-mark", bundle["pages"]["/overview"])
        self.assertNotIn(b'class="draft-mark"', bundle["pages"]["/overview"])
        forged = self.route()
        forged["cards"][0]["corrections"][0]["offset"] = 0
        self.reject_pair(forged)

    def test_wrong_figure_wrong_draft_missing_offset_and_revoked_access_fail_closed(self):
        self.f.start()
        self.f.change(notes=[studio.correction(), dict(studio.sentence("Two", "We", "wait"), draft_id="rewrite")],
                      review_drafts=[dict(id="first", text="They move ahead."), dict(id="rewrite", text="We wait.")])
        self.checked_pair()
        page = self.route()
        for case in ("wrong_figure", "wrong_draft", "missing_offset", "wrong_replacement"):
            changed = deepcopy(page)
            card = changed["cards"][0]
            if case == "wrong_figure":
                card["figure"] = changed["cards"][1]["figure"]
            elif case == "wrong_draft":
                card["draft_id"] = "rewrite"
            elif case == "missing_offset":
                card["corrections"][0].pop("offset")
            else:
                card["corrections"][0]["replacement"] = "go on"
            with self.subTest(case=case):
                self.reject_pair(changed)
        self.f.change("attempt", practice=dict(phase="transfer", prompt="A different task"))
        task = self.route()
        self.assertNotIn("make progress", json.dumps(task))
        self.assertNotIn("move ahead", json.dumps(task))
        self.reject_pair(task)
        with self.assertRaises(ValidationError):
            self.source.snapshot()

    def test_submitted_chart_is_not_parsed_as_a_sentence_diagram(self):
        self.f.start()
        image = self.repo / ws.COURSE / "questions/one.png"
        image.parent.mkdir(parents=True, exist_ok=True)
        image.write_bytes(PAGE_PNG)
        proto = "EII-2020-B"
        record = dict(id=proto, exam="II", year=2020, part="B", image="questions/one.png", source_pdf_page=32)
        atomic_write_json(self.repo / ws.COURSE / "questions.json", [record])
        atomic_write_json(self.repo / FORECASTS, {"exam_models": {proto: dict(record, sha256=file_sha256(image), form="饼图")}})
        with patch.object(reading_to_writing, "bind_variant", return_value=("私下备课句", {"prediction_id": "TEST"})):
            issued = self.f.change(reading_variant={"targets": []}, training_chart={"source_id": proto, "purpose": "p2"})
        self.reject_pair(self.route())
        after = datetime.fromisoformat(issued["chart_offer"]["at"].replace("Z", "+00:00")) + timedelta(seconds=1)
        msg = dict(message_id="M", role="user", created_at=after.isoformat(), content="They move ahead.", metadata={})
        transcript = writing_sources.Transcript("codex", self.thread, [msg], "fixture", [], native=self.thread)
        with patch.object(writing_sources, "read_source", return_value=transcript):
            self.f.change(notes=[studio.correction()])
        bundle = self.checked_pair()
        self.assertEqual(bundle["review"]["training_chart"], self.route()["cards"][0])
        self.assertEqual(len(bundle["review"]["cards"]), 1)
        self.assertEqual(bundle["review"]["cards"][0]["model"]["sentence"], "They make progress.")

    def test_replaced_template_expires_both_cached_pages_without_a_new_lesson_revision(self):
        materials = bank.WritingEvidenceTests()
        self.addCleanup(materials.doCleanups)
        materials.setUp()
        shutil.copytree(materials.repo, self.repo, dirs_exist_ok=True)

        def choose(ident, phrase, day):
            message = dict(message_id=ident, role="user", content="I choose " + phrase,
                           created_at=f"2026-01-0{day}T00:00:00Z", metadata={})
            tr = writing_sources.Transcript("codex", self.thread, [message], "fixture", [])
            return writing_habits.from_transcript(tr, dict(kind="template", slot="reply", usage="Reply.",
                expression=phrase, confirmation=dict(message_id=ident, quote=phrase)))

        old = choose("old", "They make progress", 1)
        writing_habits.publish(self.repo, self.repo / "intake", [old])
        self.f.start()
        self.f.change(notes=[dict(title="One", body="说明", kind="template", diagram=studio.diagram(),
                                  habit_event_id=old["event_id"])])
        approved = self.checked_pair()
        self.assertNotIn(old["event_id"], json.dumps(approved["review"]))
        new = choose("new", "We wait", 2)
        writing_habits.publish(self.repo, self.repo / "intake", [new])
        self.assertEqual(ws.current(self.root, self.key)["revision"], approved["binding"]["revision"])
        for read in (self.route, self.source.snapshot, self.source.health):
            with self.subTest(read=read.__name__), self.assertRaises(ValidationError):
                read()
        self.f.change(notes=[dict(title="Two", body="说明", kind="template", diagram=studio.diagram("We", "wait"),
                                  habit_event_id=new["event_id"])])
        replaced = self.checked_pair()
        self.assertEqual(replaced["binding"]["attempt_id"], approved["binding"]["attempt_id"])
        self.assertNotEqual(replaced["binding"]["token"], approved["binding"]["token"])
        for page in replaced["pages"].values():
            self.assertIn(b"We wait.", page)
            self.assertNotIn(b"They make progress.", page)
