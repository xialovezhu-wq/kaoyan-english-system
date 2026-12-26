"""Synthetic writing evidence, edition changes, and uncredited same-day submissions."""
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline import writing_common as common, writing_forecast as forecast
from english_pipeline import writing_habits as habits, writing_history as history, writing_themes as themes
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, file_sha256, object_sha256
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

    def test_whole_core_inflections_and_original_quote(self):
        result = common.main(self.repo, ["reading", "--item", "make progress on this",
                                         "--core", "make progress"])
        row, = result["items"]
        self.assertEqual((row["exact"]["hits"], row["source"], row["status"]), (0, None, "not_found"))
        core = row["core"]
        self.assertEqual((core["exact"]["hits"], core["exact"]["texts"], core["with_word_forms"]["hits"]),
                         (2, 1, 70))
        src = core["source"]
        self.assertEqual((src["year"], src["text_number"], src["paragraph_number"]), (2010, 1, 2))
        self.assertIn("make progress", src["quote"])
        self.assertIn(src["quote"], result["source_paragraphs"][src["locator"]]["text"])
        self.assertNotIn("Work, today", src["quote"])
        with self.assertRaises(ValidationError):
            common.main(self.repo, ["reading", "--item", "work today", "--core", "make progress"])

    def test_lemma_only_quotes_the_actual_spelling_and_never_joins_runs(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE units SET surface_text='other', lemma_text='other', text='Other.' "
                       "WHERE id='2010-I:p-section2-part-a-1-2'")
        matched, gap = common.reading_evidence(self.repo, ["make progress", "work today"])["items"]
        self.assertEqual((matched["status"], matched["exact"]["hits"], matched["with_word_forms"]["texts"]),
                         ("word_forms_only", 0, 68))
        self.assertEqual(matched["source"]["matched_form"], "made progress")
        self.assertIn("made progress", matched["source"]["quote"])
        self.assertEqual((gap["status"], gap["source"]), ("not_found", None))
        with self.assertRaises(ValidationError):
            common.correction_evidence(self.repo, [dict(original="a",replacement="b",candidates="a")], turn="3")
        with self.assertRaises(ValidationError):
            common.correction_evidence(self.repo, [dict(original="a",replacement="b")], turn="")

    def test_per_change_evidence_rechecks_corpus_and_turn(self):
        changes = [{"original": "move ahead", "replacement": "make progress on this",
                    "core": "make progress", "candidates": ["made progress", "move ahead", "made progress"]},
                   {"original": "went", "replacement": "made progress"},
                   {"original": "bad", "replacement": "删除多余的冠词"}]
        result = common.correction_evidence(self.repo, changes, turn="lesson:3")
        self.assertEqual((result["status"], result["corpus_version"]), ("ready", "fixture"))
        first, second, other = result["items"]
        self.assertEqual(first["original"], "move ahead")
        self.assertEqual(first["core"]["exact"]["hits"], 2)
        self.assertEqual([r["form"] for r in first["candidates"]], ["made progress", "move ahead"])
        self.assertEqual((second["exact"]["hits"], second["source"]["basis"]), (68, "exact"))
        self.assertEqual((other["status"], other["exact"]), ("not_applicable", None))
        self.assertEqual(result, common.correction_evidence(self.repo, changes, turn="lesson:3"))
        self.assertNotEqual(result["receipt_sha256"],
                            common.correction_evidence(self.repo, changes, turn="lesson:4")["receipt_sha256"])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE meta SET value=? WHERE name='manifest'", (json.dumps({"corpus_version":"new"}),))
            db.execute("UPDATE units SET text='No passage here.' WHERE paper_id=2010")
        changed = common.correction_evidence(self.repo, changes, turn="lesson:3")
        self.assertEqual(changed["corpus_version"], "new")
        self.assertNotEqual(result["receipt_sha256"], changed["receipt_sha256"])
        self.assertEqual(changed["items"][0]["core"]["status"], "unverified_source")
        self.assertIsNone(changed["items"][0]["core"]["source"])
        self.path.rename(self.repo / "offline.sqlite")
        offline = common.correction_evidence(self.repo, changes, turn="lesson:3")
        self.assertEqual(offline["status"], "unavailable")
        self.assertIsNone(offline["items"][1]["exact"])
        self.assertIsNone(offline["items"][0]["core"]["exact"])

    def test_forecast_terms_match_span_and_report_literal_use_without_scoring(self):
        atomic_write_json(self.repo / themes.BOOK, {"groups": [], "sha256":"a"*64})
        direction = {"id":"A","term_ids":["p","w","s"]}
        catalog = {"directions":{"A":direction}, "terms":{
            tid:dict(id=tid, en=word, zh=meaning, page=4, layer=layer)
            for tid, word, meaning, layer in (("p","made progress","取得了进步","core"),
                                              ("w","work","工作","core"),("s","today","今天","scene"))},
            "source":{"sha256":"a"*64}, "rotation":["A"], "effective_from":"2026-01-01"}
        atomic_write_json(self.repo / forecast.CATALOG, catalog)
        with closing(sqlite3.connect(":memory:")) as db:
            selected, exempt = themes.reference_targets(self.repo, db, "We made progress at work today.",
                [{"id":"p","span":"made progress"},{"id":"w","span":"work"}])
        self.assertEqual(exempt, [])
        self.assertEqual(selected[0]["source_check"], "catalog_only")
        self.assertEqual(selected[0]["reading_exact"]["hits"], 68)
        self.assertEqual((selected[0]["en"], selected[0]["zh"]), ("made progress", "取得了进步"))
        themes.validate_prediction_targets(direction, selected)
        extra = {**selected[0], "id":"s", "span":"today"}
        fourth = {**selected[0], "id":"z", "span":"home"}
        all_four = {**direction,"term_ids":[*direction["term_ids"],"z"]}
        themes.validate_prediction_targets(all_four, [*selected,extra])
        with self.assertRaises(ValidationError):
            themes.validate_prediction_targets(all_four, [*selected,extra,fourth])
        for bad in (selected[:1], selected + [extra, {**extra,"id":"z"}], [*selected, selected[0]],
                    [{**selected[0], "id":"outside"}, selected[1]], [selected[0], {**selected[1],"layer":"scene"}]):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                themes.validate_prediction_targets(direction, bad)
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
        from english_pipeline.writing_materials import EDITION, edition_path
        book = {"groups":[{"id":"B","items":[{"id":"p","page":2,"en":form,"zh":"合成词条"}]}],
                "sha256":"a"*64}
        atomic_write_json(self.repo / themes.BOOK, book)
        bundle = self.repo / "book"
        (bundle / "indexes").mkdir(parents=True, exist_ok=True)
        page = bundle / "page.txt"
        page.write_text(text)
        atomic_write_json(edition_path(self.repo, EDITION), {"bundle":str(bundle), "sources":{
            "S":{"sha256":book["sha256"], "page_index":{"2":"page.md"}}}})
        row = {"source_id":"S", "source_sha256":book["sha256"], "pdf_page":2,
               "native_text_path":"page.txt", "native_text_sha256":file_sha256(page)}
        (bundle / "indexes/pages.jsonl").write_text(json.dumps(row))
        return page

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
                target, spans = themes.reference_targets(self.repo, db, reference, [{"id":"p","span":form}])
                self.assertEqual((target[0]["source_check"], spans),
                                 ("verified_page" if expected else "catalog_only", expected))

    def test_only_intact_registered_source_page_can_exempt_a_rare_term(self):
        page = self._registered_page("made progress", "We made progress today.")
        def bind():
            with closing(sqlite3.connect(":memory:")) as db:
                return themes.reference_targets(self.repo, db, "We made progress.", [{"id":"p","span":"made progress"}])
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

    def test_scoped_history_keeps_handout_and_superseded_selection_separate(self):
        from english_pipeline import writing_sessions as sessions, writing_feedback as feedback
        from english_pipeline.personal_summary import key_hash
        from english_pipeline.web_review import package_root
        ex = self.example
        ex.say("user", "begin", "Start")
        ex.say("user", "draft", "Reply by post.")
        ex.say("user", "choose1", "Use the earlier wording.")
        ex.say("assistant", "advice", "Choose a faster channel.", "final_answer")
        ex.say("user", "revision", "Reply by email.")
        ex.say("user", "choose2", "Use this revised wording.")
        source = {"source_id":"lecture", "pdf_page":9, "sha256":"e"*64}
        lesson = {"lesson_id":"SYN-LETTER","assets":{"a":{"source_quote":"Please send your reply.",
                   "source_channel":"publisher_native_text", "source":source}}}
        attachment = self.repo/"lesson.json"
        atomic_write_json(attachment, lesson)
        sessions.register_unit(self.repo, self.state, ex.source(), first="begin", task="SYN-LETTER",
            prompt="Request a reply.", origin={"kind":"course","source":source,"lesson_sha256":object_sha256(lesson)},
            attachments=[attachment])
        cap = ex.checkpoint(stage="first_draft",message_id="draft")["packages"][0]
        pid = cap["package_id"]
        root = package_root(self.state,self.repo,pid)
        def pick(ident, mid, phrase, quote):
            return habits.from_package(self.repo,self.state,root,dict(kind="phrase",slot="reply",usage="request a reply",
                expression=phrase,confirmation=dict(message_id=ident,quote=quote),
                reference=dict(message_id=mid,quote=phrase)))
        old = pick("choose1","draft","Reply by post.","Use the earlier wording.")
        new = pick("choose2","revision","Reply by email.","Use this revised wording.")
        habits.publish(self.repo,self.state,[old,new],"sealed")
        def cite(ident, phrase):
            return {"package_id":pid,"message_id":ident,"quote":phrase}
        key = "writing_skill:reader_action"
        pair = feedback.comparison(self.repo,self.state,root,dict(point_key=key,original=cite("draft","Reply by post."),
            feedback=cite("advice","Choose a faster channel."),revision=cite("revision","Reply by email."),
            result="addressed",reason="Different channel."))
        writer = {"mode":"apply", "package_dispositions":{pid:"completed"}}
        atomic_write_json(self.state/"receipts/nightly/2026-11-20/fixture.json", writer)
        atomic_write_json(self.state/"personal-summary/current.json", {"routes":{key_hash(key):{"sha256":"p"}}})
        self.enterContext(patch("english_pipeline.writing_author.reviewed", return_value={
            pid:{"package_sha256":cap["sha256"], "review":{"feedback_reviews":[pair]}}}))
        self.enterContext(patch("english_pipeline.writing_author.verified_writer"))
        self.enterContext(patch("english_pipeline.writing_feedback.reviewed_first_source", return_value=None))
        self.enterContext(patch("english_pipeline.learning_state.load_learning_events",return_value=[]))
        result = history.version_readback(self.repo,self.state,pid)
        item, = result["comparisons"]
        self.assertEqual([c["event_id"] for c in item["current_choices"]], [new["event_id"]])
        self.assertEqual([c["event_id"] for c in item["previous_choices"]], [old["event_id"]])
        self.assertEqual(item["previous_choices"][0]["confirmation"]["message_id"], "choose1")
        self.assertEqual(item["feedback"]["message_id"], "advice")
        self.assertEqual([item["previous"]["quote"],item["revision"]["quote"]], ["Reply by post.","Reply by email."])
        quote, = result["handout_quotes"]
        self.assertEqual((quote["source"],quote["quote"],quote["package_id"]),
                         (source,"Please send your reply.",pid))
        life = {"invalidated_episode_ids":[], "pending_keys":{key:True}}
        with patch("english_pipeline.memory_store.read_lifecycle",return_value=life):
            withheld = history.version_readback(self.repo,self.state,pid)
        self.assertEqual(withheld["comparisons"][0]["status"], "withheld")
        self.assertEqual(withheld["handout_quotes"], [])
        self.assertNotIn("Reply by post.", str(withheld))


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
        former, = item["previous_choices"]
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
