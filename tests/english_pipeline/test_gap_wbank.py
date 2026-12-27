"""Synthetic writing evidence, edition changes, and uncredited same-day submissions."""
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline import writing_forecast as forecast
from english_pipeline import writing_habits as habits, writing_themes as themes
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, object_sha256
from tests.english_pipeline import test_reading_counts, test_writing_session_memory


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        example = test_reading_counts.ReadingEvidenceTests()
        self.addCleanup(example.doCleanups)
        example.setUp()
        self.repo, self.path = example.repo, example.path
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE units SET text='We made progress. Work, today.'")
            db.execute("UPDATE units SET text='Teams make progress. They make progress.' "
                       "WHERE id='2010-I:p-section2-part-a-1-2'")

    def test_forecast_terms_match_span_and_report_literal_use_without_scoring(self):
        atomic_write_json(self.repo / themes.BOOK, {"groups": [], "sha256":"a"*64})
        direction = {"id":"A","term_ids":["p","w","s"]}
        catalog = {"directions":{"A":direction}, "terms":{
            tid:dict(id=tid, en=word, zh=meaning, page=4, layer=layer)
            for tid, word, meaning, layer in (("p","made progress","取得了进步","core"),
                                              ("w","work","工作","core"),("s","today","今天","scene"))},
            "source":{"sha256":"a"*64}, "rotation":["A"], "effective_from":"2026-01-01"}
        atomic_write_json(self.repo / forecast.CATALOG, catalog)
        checked = []
        with closing(sqlite3.connect(":memory:")) as db:
            saved, exempt = themes.reference_targets(self.repo, db, "We made progress at work today.",
                [{"id":"p","span":"made progress"},{"id":"w","span":"work"}], checks=checked)
        selected = themes.validate_prediction_targets(self.repo, direction, checked)
        self.assertNotIn("layer", saved[0])
        self.assertEqual(exempt, [])
        self.assertEqual(selected[0]["source_check"], "catalog_only")
        self.assertEqual(selected[0]["reading_exact"]["hits"], 68)
        self.assertEqual((selected[0]["en"], selected[0]["zh"]), ("made progress", "取得了进步"))
        extra = {**selected[0], "id":"s", "span":"today"}
        fourth = {**selected[0], "id":"z", "span":"home"}
        all_four = {**direction,"term_ids":[*direction["term_ids"],"z"]}
        themes.validate_prediction_targets(self.repo, all_four, [*selected,extra])
        with self.assertRaises(ValidationError):
            themes.validate_prediction_targets(self.repo, all_four, [*selected,extra,fourth])
        for bad in (selected[:1], selected + [extra, {**extra,"id":"z"}], [*selected, selected[0]],
                    [{**selected[0], "id":"outside"}, selected[1]], [selected[0], {**selected[1],"layer":"scene"}]):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                themes.validate_prediction_targets(self.repo, direction, bad)
        revision = "Homework mattered. We made progress."
        rows = themes.question_use_review({"prediction_id":"A","theme_items":selected}, revision)
        self.assertEqual([r["status"] for r in rows], ["literal_match", "not_found"])
        self.assertEqual(rows[0]["matched_spans"], [{"offset":revision.index("made progress"),"quote":"made progress"}])
        self.assertNotIn("result", rows[0])
        self.assertEqual(themes.question_use_review({}, revision), [])
        with closing(sqlite3.connect(":memory:")) as db:
            with self.assertRaises(ValidationError):
                themes.reference_targets(self.repo, db, "We made, progress.", [{"id":"p","span":"made, progress"}])
            catalog["terms"]["p"]["en"] = "US"
            atomic_write_json(self.repo / forecast.CATALOG, catalog)
            with self.assertRaises(ValidationError):
                themes.reference_targets(self.repo, db, "They thanked us.", [{"id":"p","span":"US"}])

    def _registered_page(self, form, text):
        # Exercise the real edition, manifest, original, physical page and native-text binding.
        from tests.english_pipeline.test_writing_vocabulary_checks import VocabularyChecks
        fixture = VocabularyChecks()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.book(form)
        fixture.register(text)
        self.repo = fixture.repo
        return fixture.text

    def test_layer_free_assignments_recover_only_current_bound_terms_without_scoring(self):
        from copy import deepcopy
        from tests.english_pipeline.test_writing_vocabulary_checks import VocabularyChecks
        fixture = VocabularyChecks()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        _, target, _ = fixture.bind()
        text = "Homework mattered. We made progress."
        self.assertEqual(themes.question_use_review(target, text), [])
        rows = themes.question_use_review(target, text, repo=fixture.repo)
        self.assertEqual([row["status"] for row in rows], ["literal_match", "not_found"])
        self.assertEqual(rows[0]["matched_spans"], [{"offset":text.index("made progress"), "quote":"made progress"}])
        self.assertNotIn("result", str(rows))
        for change in (dict(pdf_page=2), dict(printed_form="different"), dict(source_sha256="a"*64),
                       dict(span="make, progress"), dict(span="work")):
            altered = deepcopy(target)
            altered["theme_items"][0].update(change)
            with self.subTest(change=change):
                found = themes.question_use_review(altered, text, repo=fixture.repo)
                self.assertEqual([row["id"] for row in found], ["F27-W"])
        self.assertEqual(themes.question_use_review(dict(target, prediction_id="OLD"), text, repo=fixture.repo), [])

    def test_registered_page_preserves_acronym_identity_and_sentence_case(self):
        cases = [
            ("US", "They thanked us for our help.", "The US economy expanded.", []),
            ("us", "The US economy expanded.", "They thanked us.", []),
            ("WHO", "Who can help?", "The WHO responded.", []),
            ("US", "They thanked us. The US economy expanded.", "The US economy expanded.", [(4,6)]),
            ("work", "Work matters.", "We work together.", [(3,7)]),
            ("it", "It matters.", "We found it.", [(9,11)]),
        ]
        for form, text, reference, expected in cases:
            with self.subTest(form=form, text=text), closing(sqlite3.connect(":memory:")) as db:
                self._registered_page(form, text)
                target = []
                _, spans = themes.reference_targets(self.repo, db, reference, [{"id":"L","span":form}], checks=target)
                self.assertEqual((target[0]["source_check"], spans),
                                 ("verified_page" if expected else "catalog_only", expected))

    def test_only_intact_registered_source_page_can_exempt_a_rare_term(self):
        page = self._registered_page("made progress", "We made progress today.")
        def bind():
            with closing(sqlite3.connect(":memory:")) as db:
                checks = []
                _, spans = themes.reference_targets(
                    self.repo, db, "We made progress.", [{"id":"L","span":"made progress"}], checks=checks)
                return checks, spans
        target, spans = bind()
        self.assertEqual((target[0]["source_check"], spans), ("verified_page", [(3,16)]))
        page.write_text("We changed the printed text.")
        with self.assertRaises(ValidationError):
            bind()


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.repo / "intake"
        self.day = date(2026, 1, 3)
        self.forecast = {"effective_from":"2026-01-03", "edition":"new", "rotation":["A","A","B"],
                         "directions":{k:{"id":k,"title":k,"term_ids":[]} for k in ("A","B")},
                         "source":{"sha256":"a"*64}, "counts":{}, "terms":{}}
        self.group = {"id":"G","topic":"action","items":[
            {"id":k,"en":"try","zh":"尝试","kind":k} for k in ("C","R","E","S")]}
        self.plan = {"end":"2026-01-12", "large_essay_themes":{"from":"2026-01-02",
            "first_pass":[{"groups":["G"],"predictions":["OLD"]}], "review_after_days":[1,2]}}
        self.materials = {"predictions":[{"id":"OLD","title":"Prior angle","image_number":1,
                          "model_question":"Q","case":"C"}], "images":[{"image":"original.png"}],
                          "exam_models":{"Q":{"source_id":"exam"}},"cases":{"C":{"url":"source"}}}
        self.history = []
        self.enterContext(patch.object(themes, "verified_uses", side_effect=lambda *a:("ready", self.history)))
        self.enterContext(patch("english_pipeline.reading_to_writing.reading_targets", return_value={"targets":[]}))
        self.enterContext(patch.object(forecast, "selections", side_effect=lambda repo,cat,ids,obs:[
            {**cat["directions"][k],"theme_words":[], "scene_words":[]} for k in ids]))

    def coach(self, day=None):
        for path, data in ((themes.BOOK, {"groups":[self.group],"row_counts":{"C":4}}),
                           (themes.FORECASTS, self.materials), (themes.COURSE/"考前逐日计划.json", self.plan),
                           (forecast.CATALOG, self.forecast)):
            atomic_write_json(self.repo/path, data)
        return themes.coach_day(self.repo, self.state, day or self.day, detailed=True)

    def test_weighted_rotation_preserves_all_ids_and_legacy_review(self):
        self.assertEqual([forecast.assigned(self.forecast, date(2026,1,i)) for i in range(2,7)],
                         [None,"A","A","B","A"])
        result = self.coach()
        self.assertEqual([a["id"] for a in result["legacy_review_materials"]], ["OLD"])
        self.assertEqual(result["legacy_review_materials"][0]["screenshot"], "original.png")
        for bad in ([], ["A"], ["A","B","X"], "AB"):
            with self.subTest(rotation=bad), self.assertRaises(ValidationError):
                forecast.assigned({**self.forecast,"rotation":bad}, self.day)
        self.plan["large_essay_themes"]["first_pass"][0]["groups"] = []
        with self.assertRaises(ValidationError):
            self.coach()

    def test_current_materials_are_explicit_and_never_inherit_other_sources(self):
        missing = self.coach()["prediction_materials"][0]
        self.assertEqual(set(missing["material_status"].values()), {"unavailable"})
        self.assertIsNone(missing["real_example"])
        self.forecast["directions"]["A"].update(image_number=1,model_question="Q",case="C")
        hit = self.coach()["prediction_materials"][0]
        self.assertEqual((hit["screenshot"],hit["recent_exam"],hit["real_example"]),
                         ("original.png", {"source_id":"exam"}, {"url":"source"}))
        self.assertEqual(set(hit["material_status"].values()), {"linked"})
        self.forecast["directions"]["A"].update(image_number=0,model_question="other",case="unknown")
        self.assertEqual(set(self.coach()["prediction_materials"][0]["material_status"].values()), {"unavailable"})

    def test_image_number_uses_the_unique_named_row_across_editions(self):
        self.forecast["directions"]["A"]["image_number"] = 1
        first = {"number":1, "image":"right.png"}
        other = {"number":2, "image":"wrong.png"}
        self.materials["images"] = [other, first]
        day = self.coach()
        for row in (day["prediction_materials"][0], day["legacy_review_materials"][0]):
            self.assertEqual((row["screenshot"], row["material_status"]["screenshot"]), ("right.png","linked"))
        for catalog in ([other], [first, {"image":"unnumbered.png"}], [first, {**other,"number":1}],
                        [{"number":True,"image":"boolean.png"}], [None], [], None):
            with self.subTest(catalog=catalog):
                self.materials["images"] = catalog
                day = self.coach()
                for row in (day["prediction_materials"][0], day["legacy_review_materials"][0]):
                    self.assertEqual((row["screenshot"],row["material_status"]["screenshot"]), (None,"unavailable"))
        self.materials["images"] = [{"image":"old-1.png"},{"image":"old-2.png"}]
        self.forecast["directions"]["A"]["image_number"] = 2
        self.assertEqual(self.coach()["prediction_materials"][0]["screenshot"], "old-2.png")
        self.materials["images"] = [other]
        self.assertEqual(self.coach()["prediction_materials"][0]["screenshot"], "wrong.png")
        self.forecast["directions"]["A"].update(image_number=1, screenshot="stale.png")
        self.assertIsNone(self.coach()["prediction_materials"][0]["screenshot"])

    def test_same_day_rotation_does_not_erase_duplicate_id_debt(self):
        first = self.coach(date(2026,1,2))
        self.assertEqual([i["id"] for i in first["groups"][0]["candidates"]], ["E","C","R","S"])
        self.history.append({"id":"C","result":"guided_sentence","attempt":"1","day":"2026-01-03"})
        result = self.coach()
        self.assertNotIn("candidates", result["groups"][0])
        self.assertEqual(result["outstanding_items"]["G"], ["R","E","S"])
        self.assertEqual(result["deferred_today"]["G"], ["R","E","S"])
        tomorrow = self.coach(date(2026,1,4))
        self.assertEqual(set(tomorrow["outstanding_items"]["G"]), {"C","R","E","S"})
        self.assertEqual({r["id"] for r in tomorrow["groups"][0]["candidates"]}, {"C","R","E","S"})

    def test_bank_forwards_only_explicit_optional_inputs(self):
        with patch("english_pipeline.writing_templates.lookup") as lookup:
            themes.main(self.repo, ["bank", "--query", "old"])
            lookup.assert_called_once_with(self.repo, self.state, query="old", prediction=None)
            more = {"trial":{"event_id":"E"}, "candidates":[{"form":"try"}], "rewrite":{"id":"Q"}}
            args = ["bank", "--prediction","A"]
            for name, value in more.items():
                args.extend(["--"+name,json.dumps(value)])
            themes.main(self.repo, args)
            lookup.assert_called_with(self.repo, self.state, query=None,prediction="A", **more)


class SubmissionTests(unittest.TestCase):
    def setUp(self):
        example = test_writing_session_memory.WritingSessionTests()
        self.addCleanup(example.doCleanups)
        example.setUp()
        self.example = example
        self.repo, self.state = example.repo, example.state
        atomic_write_json(self.repo/themes.BOOK, {"groups":[],"row_counts":{}})
        atomic_write_json(self.repo/themes.FORECASTS, {"predictions":[]})
        atomic_write_json(self.repo/themes.COURSE/"考前逐日计划.json", {})

    def test_unpublished_attempt_is_separate_from_credit_and_scoped_to_beijing_day(self):
        ex = self.example
        ex.say("user","begin","Start")
        ex.begin()
        ex.say("assistant","offer","A private model.", "final_answer")
        ex.say("user","draft","We will meet tomorrow.")
        cap = ex.checkpoint(stage="first_draft", message_id="draft")["packages"][0]
        day = date(2026,11,20)
        with patch.object(themes,"verified_uses",return_value=("pending",[])):
            daily = themes.coach_day(self.repo,self.state,day,detailed=True)
            receipt = daily["today_submissions"]
            submission, = receipt["items"]
            self.assertEqual(submission["authored"], ["We will meet tomorrow."])
            self.assertEqual(submission["prompt"], "Invite a visitor to a reading session.")
            self.assertEqual(submission["package_id"], cap["package_id"])
            self.assertEqual(receipt["formal_write_count"], 0)
            self.assertNotIn("whole_sentence_items", daily)
            self.assertNotIn("A private model.", str(receipt))
            self.assertNotIn("today_submissions", themes.coach_day(self.repo,self.state,day))
            self.assertEqual(themes.coach_day(self.repo,self.state,date(2026,11,21),detailed=True)["today_submissions"]["items"], [])
            origin = self.state/"packages"/day.isoformat()/cap["package_id"]/"conversation.json"
            origin.write_text(origin.read_text().replace("tomorrow", "yesterday"))
            stale = themes.coach_day(self.repo,self.state,day,detailed=True)["today_submissions"]
            self.assertEqual((stale["status"], stale["items"]), ("partial", []))

    def test_later_classification_of_same_sealed_version_is_recovered(self):
        ex = self.example
        ex.say("user", "begin", "Start")
        ex.begin()
        ex.say("user", "draft", "A short draft.")
        initial = ex.checkpoint()["packages"]
        day = date(2026,11,20)
        self.assertEqual(themes._today_submissions(self.state, day)["status"], "no_verified_submission")
        self.assertEqual(initial, ex.checkpoint(stage="first_draft",message_id="draft")["packages"])
        row, = themes._today_submissions(self.state,day)["items"]
        self.assertEqual(row["authored"], ["A short draft."])
        self.assertEqual(row["package_id"], initial[0]["package_id"])


class TemplatePublicationTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.repo / "intake"

    def test_approved_scene_readback_binds_only_current_diagram_and_reading_bank(self):
        from english_pipeline import writing_templates as templates
        from english_pipeline.writing_sources import Transcript
        def choose(ident, phrase, day):
            row = dict(message_id=ident,role="user",content="I choose "+phrase,created_at=f"2026-01-0{day}T00:00:00Z",
                       metadata={})
            return habits.from_transcript(Transcript("codex","test",[row],"fixture",[]), dict(kind="template",
                slot="reply",usage="Request a reply.",expression=phrase,confirmation=dict(message_id=ident,quote=phrase)))
        def bank(repo, state, projection):
            current, = projection["items"]
            form = current["expression"].lower()
            found = {"hits":1,"texts":1,"examples":["2010-I:p-section2-part-a-1-1"]}
            terms = {f:found for f in [form,*form.split()]}
            return {"revision":"v-"+current["event_id"],"sources":{"habits":projection["items_sha256"],"corpus":"fixture"},
                    "habits":{current["event_id"]:{**current,"forms":[form],"words":form.split(),"phrases":[]}},
                    "themes":{}, "groups":{}, "predictions":{}, "terms":terms,"exact_terms":terms}
        self.enterContext(patch.object(templates, "enabled", return_value=True))
        self.enterContext(patch.object(templates, "refresh_locked",side_effect=bank))
        old, new = choose("old","Reply by post",1), choose("new","Reply by email",2)
        habits.publish(self.repo,self.state,[old])
        receipt = habits.publish(self.repo,self.state,[new])
        item, = habits.read_summary(self.repo,self.state,"reply",evidence=True)["items"]
        # A transcript-only choice remains in the journal, but cannot be
        # presented as an independently verified prior selection.
        self.assertEqual(item["previous_choices"], [])
        self.assertNotIn("Reply by post", str(item))
        former = habits.state_events(self.state)[old["event_id"]]["choice"]
        self.assertEqual((former["expression"],former["confirmation"]["message_id"]), ("Reply by post","old"))
        self.assertNotIn("previous_choices", habits.read_summary(self.repo,self.state,"reply")["items"][0])
        self.assertIn("Reply by email", (self.repo/templates.READER).read_text())
        self.assertNotIn("Reply by post", (self.repo/templates.READER).read_text())
        self.assertEqual(receipt["template_sync"][0]["event_id"], new["event_id"])
        self.assertEqual(receipt["template_sync"][0]["diagram_status"], "pending")
        checked = habits.template_revision(self.repo,self.state,new["event_id"],"Reply by email.")
        self.assertEqual(checked["reading_evidence"][0]["exact"]["hits"], 1)
        self.assertEqual((checked["slot"],checked["corpus_version"]), ("reply","fixture"))
        from english_pipeline.article_figures import store_asset
        root = self.repo / ".writing-reader"
        sentence = "Reply by email."
        html = '<script type="application/json" id="sentence-abc123abc123-data">' + json.dumps(
            {"sentence":sentence}) + '</script>'
        digest = store_asset(root / "figures", html.encode())
        key = "WRITING-" + object_sha256("test")[:24]
        note = dict(habit_event_id=new["event_id"], habit_binding=checked, diagram=dict(sentence=sentence), figure=digest)
        snapshot = dict(status="active",stage="review",entity_key=key,notes=[note])
        atomic_write_json(root / "writing" / key / "current.json", snapshot)
        replay = habits.publish(self.repo,self.state,[new])["template_sync"][0]
        self.assertEqual((replay["diagram_status"],replay["physical_display"]), ("verified_snapshot","unverified"))
        (root / "figures" / (digest+".html")).write_text("different figure")
        self.assertEqual(habits.publish(self.repo,self.state,[new])["template_sync"][0]["diagram_status"], "pending")
        self.assertEqual(len(habits.state_events(self.state)), 2)
        for ident, text in ((old["event_id"],"Reply by post."),(new["event_id"],"Reply by post.")):
            with self.subTest(event=ident), self.assertRaises(ValidationError):
                habits.template_revision(self.repo,self.state,ident,text)
        with patch.object(templates,"refresh_locked",side_effect=lambda *a:{**bank(*a),"sources":{"habits":"stale"}}):
            with self.assertRaises(ValidationError):
                habits.template_revision(self.repo,self.state,new["event_id"],"Reply by email.")
