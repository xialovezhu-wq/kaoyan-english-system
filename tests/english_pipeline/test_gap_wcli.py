"""Synthetic checks at the writing CLI, frozen lesson and readback boundaries."""
from argparse import Namespace
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from english_pipeline import writing_sessions as sessions, writing_workflow as workflow
from english_pipeline import writing_workspace as workspace
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, file_sha256, load_json, object_sha256
from english_pipeline.web_review import package_root
from english_pipeline.writing_materials import COURSE
from english_pipeline.writing_sources import Transcript, digest_message
from scripts import english_writing as cli
from tests.english_pipeline.cold_fixture import install_cold_fixture


class WritingFixtures(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory())).resolve()
        install_cold_fixture(self, self.repo)
        self.state = self.repo / "intake"
        self.root = self.repo / ".writing-reader"
        self.course = self.repo / COURSE
        self.thread = "thread"
        self.key = "WRITING-" + object_sha256(self.thread)[:24]
        self.tr = Transcript("t3", self.thread, [], "synthetic", [], native=self.thread)
        self.prompt = "Describe the following chart."
        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID=self.thread))
        self.enterContext(patch.object(cli, "REPO", self.repo))
        self.enterContext(patch.object(cli, "RUNTIME", self.root))
        self.enterContext(patch.object(cli, "context", return_value=(self.repo, self.root)))

    def add(self, mid, role, text):
        item = dict(message_id=mid, role=role, content=text,
                    created_at=f"2026-11-19T03:00:{len(self.tr.messages):02d}+00:00",
                    attachment_refs=[], metadata={"original_content_blocks": [{"type": "text", "text": text}]})
        self.tr.messages.append(item)
        return item

    def textbook(self):
        image = self.course / "questions/one.png"
        image.parent.mkdir(parents=True, exist_ok=True)
        image.write_bytes(b"isolated prompt image")
        atomic_write_json(self.course/"course.json", {"course_id": "C", "modules": [{"id": "M01"}, {"id": "M02"}]})
        atomic_write_json(self.course/"questions.json", [
            dict(id="Q1", module_id="M01", image="questions/one.png", prompt=self.prompt,
                 image_sha256=file_sha256(image), part="B", year=2026, exam="I", source_pdf_page=12)])
        return dict(kind="course_question", course_id="C", module_id="M01", question_id="Q1",
                    source_file=str(image), source_sha256=file_sha256(image))

    def register(self, origin):
        return sessions.register_unit(self.repo, self.state, self.tr, task="Q1", prompt=self.prompt, first="q",
                                      origin=origin, attachments=[origin["source_file"]])

    def captured(self, result):
        return [load_json(package_root(self.state, self.repo, p["package_id"])/"source.json")["identity"]
                for p in result["packages"]]

    def saved(self, **extra):
        state = dict(entity_key=self.key, source_version="a"*64, attempt_id="attempt", access_epoch="epoch",
                     revision=3, lesson_id="WC27-B1", status="active", stage="course", notes=[])
        state.update(extra)
        atomic_write_json(workspace.folder(self.root, self.key)/"current.json", state)
        return state


class CaptureTests(WritingFixtures):
    def test_textbook_identity_rejects_unrelated_material(self):
        self.add("q", "assistant", self.prompt)
        origin = self.textbook()
        other = self.course/"questions/other.png"
        other.write_bytes(b"different source")
        for change in (dict(course_id="other"), dict(module_id="M02"), dict(question_id="Q2"),
                       dict(source_file=str(other),source_sha256=file_sha256(other)),dict(source_sha256="0"*64)):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                self.register({**origin, **change})
        self.assertEqual(self.register(origin)["task"]["origin"], origin)

    def test_question_only_and_mixed_sources_remain_separate(self):
        self.add("q", "assistant", self.prompt)
        self.add("draft", "user", "My original.")
        self.add("f", "assistant", "Example response.")
        self.register(self.textbook())
        result=sessions.checkpoint(self.repo, self.state, self.tr, closing=True)
        self.assertEqual(result["packages"], sessions.checkpoint(self.repo, self.state, self.tr, closing=True)["packages"])
        sources=self.captured(result)
        self.assertEqual([(s["source_kind"], s["answer_exposure"]) for s in sources],
                         [("question","answer_free"), ("explanation","protected")])
        self.assertEqual(sources[0]["question_id"], "Q1")
        self.assertEqual(sources[1]["writing_session"]["question_source"]["question_id"],"Q1")
        self.assertEqual(sources[1]["prior_package_ids"], [result["packages"][0]["package_id"]])
        self.assertNotIn("Example response.", json.dumps(sources[0]))

    def test_full_prompt_with_answer_never_becomes_public(self):
        self.add("q", "assistant", self.prompt+" Here is my example.")
        self.register(self.textbook())
        src, = self.captured(sessions.checkpoint(self.repo, self.state, self.tr, closing=True))
        self.assertEqual((src["source_kind"],src["answer_exposure"]),("explanation","protected"))

    def test_receive_freezes_all_stages_before_sealing(self):
        self.add("q","assistant",self.prompt)
        self.add("d","user","The draft.")
        self.add("f","assistant","12 of 20. The comparison is unclear.")
        self.add("r","user","The second version.")
        path=self.repo/"units.json"
        atomic_write_json(path,{"units":[dict(first="q",last="r",task_id="task",prompt=self.prompt,origin="fixture",
            stages={"d":"first_draft","f":"feedback","r":"revision"})]})
        args=Namespace(units=str(path),link="fixture",day=None,capture_only=True)
        result=workflow.receive(self.repo,self.state,self.tr,args)
        src,=self.captured(result["capture"])
        self.assertEqual(set(src["writing_session"]["observed_stages"]),{"d","f","r"})
        review,=result["capture"]["evidence_review"].values()
        self.assertEqual(review["unknown_help"],["d","r"])
        self.assertEqual(review["no_estimate_recorded"],["d"])
        self.assertEqual(review["unclassified"],["q"])


class ReaderTests(WritingFixtures):
    def test_review_receipt_cannot_lose_an_entire_observation(self):
        from english_pipeline.writing_author import binding_path
        from english_pipeline.writing_personal import VERSION
        pid="EN-PKG-20261119-123456789ABC"
        action=dict(writing_contract=VERSION,result="applied",assigned_id="e1",learning_event_sha256="123",
                    evidence_refs=[dict(package_id=pid)],writing_binding=dict(message_id="d",attempt_id="a",stage="first_draft",point_key="p"))
        receipt=dict(mode="apply",status="APPLIED",package_ids=[pid],package_dispositions={pid:"completed"},
                     actions_sha256="a"*64,manifest_sha256="b"*64,batch_id="test",action_results=[action])
        atomic_write_json(self.state/"receipts/nightly/2026-11-19/r.json", receipt)
        atomic_write_json(binding_path(self.state,"test","a"*64), dict(manifest_sha256=receipt["manifest_sha256"],
            actions_sha256=receipt["actions_sha256"],packages={pid:dict(review=dict(messages=[
                dict(message_id="d",original_sha256="raw",disposition="observed")]))}))
        empty=json.dumps({"status":"ready","writing_habits":{"status":"empty","count":0,"path":"not-used"}})
        with patch("english_pipeline.learning_state.load_learning_events",return_value=[]), \
                patch.object(workflow.subprocess,"run",return_value=SimpleNamespace(returncode=0,stdout=empty)) as run:
            with self.assertRaises(ValidationError):
                workflow.fresh_reader(self.repo,self.state,{pid})
            run.assert_not_called()

    def test_current_context_before_data_submission(self):
        self.add("d","user","Please accept this draft.")
        sessions.register_unit(self.repo,self.state,self.tr,task="task",prompt=self.prompt,first="d",origin="fixture")
        for stage in ("first_draft","revision"):
            calls=[]
            args=workflow.parser().parse_args(["--repo",str(self.repo),"checkpoint","--stage",stage,"--message-id","d","--save-now"])
            with patch.object(workflow,"read_source",return_value=self.tr), \
                    patch.object(workflow,"active_context",side_effect=lambda *a,**kw:calls.append(("context",kw)) or {"status":"ready"}), \
                    patch.object(sessions,"checkpoint",side_effect=lambda *a,**kw:calls.append(("save",kw)) or {"status":"saved"}):
                workflow.run(args)
            self.assertEqual([c[0] for c in calls],["context","save"])
            self.assertEqual(calls[0][1]["unit"],"task")
            self.assertEqual(calls[0][1]["phase"],"after_attempt")


class DisplayTests(WritingFixtures):
    def setUp(self):
        super().setUp()
        self.authorized=self.saved(status="standby",stage="standby")
        self.receipt=dict(status="presented",errors=[],entity_key=self.key,observed_revision=3,
                          checks={"rendered":"pass","placed":"pass"},display_id=9,on_screen=True)
        self.owner={"entity_key":self.key,"target_display_id":9,"draft_display_id":8}
        self.ready={"html_argv":["test-html"],"writing_argv":["test-layout"]}
        self.enterContext(patch.object(cli,"ensure",return_value={}))
        self.enterContext(patch.object(cli,"register"))
        self.enterContext(patch.object(cli,"manifest",return_value=self.ready))
        self.call=self.enterContext(patch.object(cli,"call_owner",return_value=self.owner))
        self.host=self.enterContext(patch.object(cli.subprocess,"run"))
        def served(rec,route):
            state=workspace.current(self.root,self.key)
            return {**cli.metadata(state),"entity_key":route.split("/")[-2]}
        self.enterContext(patch.object(cli,"read_http",side_effect=served))
        self.enterContext(patch.object(cli,"present",return_value={"errors":[], "checks":{"saved":"pass","served":"pass"}}))

    @staticmethod
    def reply(data):
        return SimpleNamespace(returncode=0,stdout=json.dumps(data))

    def test_screen_and_revision_require_positive_proof(self):
        for change in ({"display_id":11}, {"on_screen":False}, {"observed_revision":4},
                       {"checks":{"rendered":"fail","placed":"pass"}},
                       {"checks":{"rendered":"pass","placed":"not_checked"}},
                       {"access_epoch":"other"}, {"entity_key":"other"}):
            with self.subTest(change=change):
                self.host.return_value=self.reply({**self.receipt,**change})
                self.assertEqual(cli.deliver(self.root,self.key,self.authorized,True)["status"],"pending")
        self.host.return_value=self.reply(self.receipt)
        self.assertEqual(cli.deliver(self.root,self.key,self.authorized,True)["status"],"presented")

    def test_no_takeover_and_one_verified_recovery(self):
        gone=self.reply({"errors":["tab_gone"]})
        self.host.side_effect=[gone,self.reply(self.receipt)]
        self.call.return_value={**self.owner,"entity_key":"other"}
        result=cli.deliver(self.root,self.key,self.authorized,True)
        self.assertEqual(result["status"],"pending")
        self.assertNotIn("enter",[c.args[0] for c in self.call.call_args_list])
        self.call.reset_mock()
        self.call.return_value=self.owner
        self.host.side_effect=[gone,self.reply(self.receipt)]
        self.assertEqual(cli.deliver(self.root,self.key,self.authorized,True)["status"],"presented")
        order=[c.args[0] for c in self.call.call_args_list]
        self.assertEqual(order.count("enter"),1)
        self.assertLess(order.index("status"),order.index("enter"))

    def test_micro_both_pages_or_pending_and_quiet_is_passive(self):
        state=self.saved(micro={"task":{"mode":"training"}})
        draft={**self.receipt,"entity_key":self.key+"-DRAFT","display_id":8}
        self.host.side_effect=[self.reply(draft),self.reply(self.receipt)]
        report=cli.deliver(self.root,self.key,state,True)
        self.assertEqual(report["draft_reference"]["entity_key"],self.key+"-DRAFT")
        for page in (report,report["draft_reference"]):
            self.assertEqual(page["status"],"presented")
            self.assertEqual(page["attempt_id"],state["attempt_id"])
            self.assertEqual(page["content_hash"],object_sha256(state))
        self.host.side_effect=[self.reply({**draft,"on_screen":False}),self.reply(self.receipt)]
        self.assertEqual(cli.deliver(self.root,self.key,state,True)["status"],"pending")
        self.host.reset_mock()
        self.call.reset_mock()
        cli.deliver(self.root,self.key,state,False)
        self.call.assert_not_called()
        self.host.assert_not_called()

    def test_update_returns_issued_figures_in_original_order(self):
        state=self.saved(stage="review",notes=[{"title":"a","figure":"b"*64},{"title":"b","figure":"a"*64}])
        with patch.object(cli.ws,"update",return_value=state), patch.object(cli,"deliver",return_value={}), \
                patch.object(cli.sys,"stdin",io.StringIO(json.dumps({"stage":"review","notes":[]}))):
            reply=cli.run(Namespace(action="update",revision=2,synthetic=True,update_only=True))
        self.assertEqual([(e["sentence"],e["figure"]) for e in reply["figures"]],[(1,"b"*64),(2,"a"*64)])
        self.assertEqual(reply["saved"]["revision"],3)

    def test_guided_resume_presents_the_bound_workspace(self):
        state=self.saved(micro={"guided":{"id":"g"},"task":{"mode":"training"}})
        with patch("english_pipeline.guided_points.enabled",return_value=True), \
                patch("english_pipeline.guided_points.read_scope"),patch("english_pipeline.guided_points.state_view",return_value={"id":"g"}), \
                patch.object(workflow,"active_context",return_value={"status":"ready"}), \
                patch.object(cli,"deliver",return_value={"status":"presented"}) as show:
            result=cli.run(Namespace(action="resume",synthetic=False,chat_id=None,chat_title=None,video_id=None))
        self.assertEqual(result["point"],{"id":"g"})
        show.assert_called_once_with(self.root,self.key,state,True)


class SourceDetailTests(WritingFixtures):
    def test_assessment_and_version_evidence_bound_to_originals(self):
        self.add("q","assistant",self.prompt)
        self.add("d","user","The first draft.")
        self.add("m","assistant","My demonstration.")
        self.add("f","assistant","12/20. No comparison.")
        self.add("r","user","The second draft.")
        sessions.register_unit(self.repo,self.state,self.tr,task="task",prompt=self.prompt,first="q",origin="fixture")
        marks={"d":{"stage":"first_draft","hint_dependence":"none"},"m":"model",
               "f":{"stage":"estimate","first_draft_id":"d","score_quote":"12/20","basis_quote":"No comparison."},
               "r":{"stage":"revision","hint_dependence":"explanation"}}
        for change in ({"basis_quote":""},{"score_quote":"18/20"},{"first_draft_id":"r"}):
            with self.subTest(change=change),self.assertRaises(ValidationError):
                sessions.checkpoint(self.repo,self.state,self.tr,stages={**marks,"f":{**marks["f"],**change}})
        cap=sessions.checkpoint(self.repo,self.state,self.tr,stages=marks,closing=True)
        review,=cap["evidence_review"].values()
        self.assertEqual(review["models"],["m"])
        self.assertEqual(review["revisions"],["r"])
        self.assertEqual(review["no_estimate_recorded"],[])
        src,=self.captured(cap)
        actual=src["writing_session"]["observed_stages"]
        self.assertEqual(actual["f"]["basis_quote"],"No comparison.")
        self.assertEqual(actual["f"]["first_draft_sha256"],digest_message(self.tr.messages[1]))
        self.assertEqual(actual["r"]["hint_dependence"],"explanation")
        self.assertEqual(actual["m"]["role"],"assistant")
        self.assertEqual(cap["packages"],sessions.checkpoint(self.repo,self.state,self.tr,stages=marks,closing=True)["packages"])

    def test_handwriting_uncertainty_bound_to_the_correct_attachment(self):
        from english_pipeline.util import bytes_sha256
        m=self.add("d","user","My handwritten draft")
        raw=b"sample original"
        m["metadata"]["original_content_blocks"].append({"type":"image","name":"draft.png"})
        m["original_attachments"]=[(1,raw,"image/png")]
        sessions.register_unit(self.repo,self.state,self.tr,task="task",prompt=self.prompt,first="d",origin="fixture")
        proof={"stage":"first_draft","transcription":"I [went] there.","uncertainties":["[went]"],
               "attachment_sha256":bytes_sha256(raw),"hint_dependence":"not_observed"}
        with self.assertRaises(ValidationError):
            sessions.checkpoint(self.repo,self.state,self.tr,stages={"d":{**proof,"uncertainties":["no such span"]}})
        with self.assertRaises(ValidationError):
            sessions.checkpoint(self.repo,self.state,self.tr,stages={"d":{**proof,"attachment_sha256":"0"*64}})
        src,=self.captured(sessions.checkpoint(self.repo,self.state,self.tr,stages={"d":proof}))
        self.assertEqual(src["writing_session"]["observed_stages"]["d"]["uncertainties"],["[went]"])

    def test_part_b_materials_bound_by_revision_and_attempt(self):
        self.add("q","assistant",self.prompt)
        self.add("d","user","The first draft.")
        asset=self.root/"figures/chart.html"
        asset.parent.mkdir(parents=True)
        asset.write_text("authorized chart")
        figure=file_sha256(asset)
        asset.rename(asset.with_name(figure+".html"))
        target=dict(theme_items=[dict(id="theme",pdf_page=17,span="reading",source_sha256="c"*64)],
                    prediction_id="P07",key="word:reading",source_id="passage",unit_id="S2",episode_id="e1")
        rev=self.saved(issued_at="2026-11-19T03:00:00+00:00",stage="guided",practice={"phase":"first_draft","prompt":self.prompt},
                       reading_target=target,training_chart={"id":"chart1","prototype":"EI-2025-B","figure":figure})
        revisions=workspace.folder(self.root,self.key)/"revisions"
        atomic_write_json(revisions/"3.json",rev)
        atomic_write_json(revisions/"4.json",{**rev,"revision":4,"attempt_id":"other"})
        origin=dict(kind="course",display_attempt_id=rev["attempt_id"],lesson_sha256=rev["source_version"])
        sessions.register_unit(self.repo,self.state,self.tr,task=rev["lesson_id"],prompt=self.prompt,first="q",origin=origin)
        src,=self.captured(sessions.checkpoint(self.repo,self.state,self.tr,closing=True))
        item,=src["writing_session"]["display_exposure"]
        self.assertEqual(item["revision"],3)
        self.assertEqual(item["exercise"]["theme_items"],target["theme_items"])
        self.assertEqual(item["exercise"]["prediction_id"],"P07")
        self.assertEqual(item["exercise"]["reading_links"][0]["unit_id"],"S2")
        self.assertEqual(item["exercise"]["chart"]["figure"],figure)
        self.assertEqual(item["exercise"]["task_id"],rev["lesson_id"])


class EssayTests(WritingFixtures):
    def setUp(self):
        super().setUp()
        self.tasks=[dict(part="B",year=2022),dict(part="A",year=2021)]
        self.day="2026-11-19"
        self.plan=dict(status="planned",date=self.day,study_course=None,essay_start_rule="after_course",
                       practice_starts="2026-11-15",practice_parts=["B","A"],
                       writing=dict(mode="practice",tasks=self.tasks))
        raw=dict(post_course_essays=[dict(mode="practice",year=y) for y in range(2026,2022,-1)]+[self.plan["writing"]])
        atomic_write_json(self.course/"考前逐日计划.json",raw)
        self.enterContext(patch("english_pipeline.writing_plan.current_plan",return_value=self.plan))
        self.enterContext(patch("english_pipeline.writing_sources.read_source",return_value=self.tr))
        self.enterContext(patch.object(workflow,"active_context",return_value={"status":"ready"}))
        self.enterContext(patch("english_pipeline.util.utc_now",return_value="2026-11-19T02:59:58+00:00"))
        self.prompts=self.enterContext(patch("english_pipeline.evening_feedback.writing_prompt",
            side_effect=lambda repo,year,part,paper:dict(question_id=f"EI-{year}-{part}", directions=f"Prompt {year} {part}")))

    def start(self,part=None):
        return cli.run(Namespace(action="start-today",synthetic=False,part=part))

    def submission(self,part,mid,**change):
        row=self.add(mid,"user","I have written my complete response for "+part+".")
        return {**dict(part=part,message_id=mid,original_sha256=digest_message(row),
                      complete=True,hint_dependence="none"),**change}

    def submit(self,items):
        with patch.object(cli.sys,"stdin",io.StringIO(json.dumps({"essay_submissions":items}))):
            return cli.run(Namespace(action="submit",synthetic=False))

    def test_recent_papers_first_then_mixed_years(self):
        self.assertEqual(self.start()["current_prompt"]["question_id"],"EI-2026-B")
        with patch.object(sessions,"essay_submissions",return_value={"A":{},"B":{}}):
            self.assertEqual(self.start("A")["current_prompt"]["question_id"],"EI-2021-A")
            self.assertEqual(self.start("B")["current_prompt"]["question_id"],"EI-2022-B")

    def test_no_feedback_until_two_actual_drafts(self):
        self.plan["practice_starts"]=self.day
        self.plan["writing"]=dict(mode="practice",year=2026)
        self.start("B")
        self.start("A")
        self.assertEqual(sessions.essay_submissions(self.repo,self.day,[dict(part=p,year=2026) for p in "BA"]),{})
        first=self.submission("B","large")
        with self.assertRaises(ValidationError):
            self.submit([{**first,"complete":False}])
        with self.assertRaises(ValidationError):
            self.submit([{**first,"hint_dependence":"hint"}])
        with self.assertRaises(ValidationError):
            self.submit([{**first,"original_sha256":"x"}])
        self.assertEqual(self.submit([first])["missing_parts"],["A"])
        self.assertEqual(self.submit([first])["missing_parts"],["A"])
        with self.assertRaises(ValidationError):
            self.submit([{**first,"part":"A"}])
        with patch.object(cli.sys,"stdin",io.StringIO('{"stage":"review","notes":[]}')), \
                patch.object(cli.ws,"update") as update,self.assertRaises(ValidationError):
            cli.run(Namespace(action="update",synthetic=False,revision=1))
        update.assert_not_called()
        second=self.submission("A","small")
        result=self.submit([second])
        self.assertEqual(result["status"],"ready_for_feedback")
        self.assertEqual(result["missing_parts"],[])
        self.assertNotIn("complete response",json.dumps(result))


class CorrectionTests(WritingFixtures):
    def test_corrections_bind_fresh_habits_arguments_and_current_corpus(self):
        from english_pipeline import writing_templates
        self.saved()
        body=dict(stage="review",notes=[dict(title="one",body="feedback",
                  corrections=[dict(original="up",replacement="increase",reason="meaning",label="one")])])
        turns=[]
        def context(*a,**kw):
            turns.append("context")
            return dict(status="ready",writing_habits={"status":"ready","sha256":"personal"})
        def arguments(*a,**kw):
            turns.append("argument")
            return dict(argument_aspects=[dict(id="A",items=[dict(id="i")])])
        def update(*a,**kw):
            turns.append("update")
            evidence={"turn":self.key+":3","status":"ready","corpus_version":"new","items":[{"form":"increase"}]}
            evidence["receipt_sha256"]=object_sha256(evidence)
            return self.saved(stage="review",revision=4,notes=body["notes"],correction_evidence=evidence)
        def run():
            with patch.object(cli.sys,"stdin",io.StringIO(json.dumps(body))):
                return cli.run(Namespace(action="update",synthetic=False,revision=3,update_only=True))
        with patch.object(workflow,"active_context",side_effect=context),patch.object(writing_templates,"enabled",return_value=True), \
                patch.object(writing_templates,"lookup",side_effect=arguments),patch.object(cli.ws,"update",side_effect=update), \
                patch.object(cli,"deliver",return_value={}):
            receipt=run()
        self.assertEqual(turns,["context","argument","update"])
        basis=receipt["correction_basis"]
        self.assertEqual(basis["habits_sha256"],"personal")
        self.assertEqual(basis["replacements"][0]["arguments"],["A:i"])
        self.assertEqual(basis["reading"]["corpus_version"],"new")
        stale=workspace.current(self.root,self.key)
        stale["correction_evidence"]["turn"]=self.key+":2"
        stale["correction_evidence"]["receipt_sha256"]=object_sha256({k:v for k,v in stale["correction_evidence"].items()
                                                                      if k!="receipt_sha256"})
        with patch.object(workflow,"active_context",side_effect=context),patch.object(writing_templates,"enabled",return_value=False), \
                patch.object(cli.ws,"update",return_value=stale),patch.object(cli,"deliver") as deliver:
            self.saved()
            with self.assertRaises(ValidationError):
                run()
            deliver.assert_not_called()

    def test_review_pair_rejects_old_revision_or_unlinked_selection(self):
        from scripts import english_writing_review as review
        note={"figure":"b"*64,"corrections":[{"id":"reason-1","replacement":"led"}]}
        state=self.saved(stage="guided",notes=[note],training_chart={"id":"new"})
        binding={**cli.metadata(state),"lesson_id":state["lesson_id"]}
        report=dict(binding=binding,document_sha256={"overview":"a","detail":"b"},errors=[],
                    paired_verified=True,checks=[{"mark":"reason-1"}],sentences=[{"figure":note["figure"]}])
        def response(value):
            return SimpleNamespace(returncode=0,stdout=json.dumps(value))
        def send(changes):
            with patch.object(review,"start_review",create=True,return_value={"binding":binding}), \
                    patch.object(cli.subprocess,"run",side_effect=[response(report),response({**report,**changes})]):
                return cli._review_pair({"writing_review_argv":["test"]},self.key,state,{**binding,"cards":[note]})
        self.assertEqual(send({})["status"],"presented")
        for change in ({"binding":{**binding,"revision":2}},{"paired_verified":False},
                       {"checks":[{"mark":"reason-2"}]},{"sentences":[{"figure":"old"}]},
                       {"document_sha256":{"overview":"old","detail":"b"}}):
            with self.subTest(change=change),self.assertRaises(ValidationError):
                send(change)

    def test_disabled_guidance_returns_to_v2_and_keeps_history(self):
        from english_pipeline.writing_practice import attempts
        from english_pipeline.reading_writing_tasks import task_contract
        task=task_contract(dict(task_type="genre",task_id="WC27-B1",task_version="1",rubric_version="1",context_id="WC27-B1",
            prompt=self.prompt,task_genre="sentence",context_basis="Describe the figure.",target_description="Describe the trend.",
            opportunity_reason="Guided exercise.",target_skill_id="writing_skill:reader_action",mode="training",
            task_relation="same_task",opportunity="not_applicable",teaching_mode="guided_course_point",
            course_point={"lesson_id":"WC27-B1","target_kind":"function"},surfaces={k:dict(cue="function",support="none",
            text=self.prompt if k=="prompt" else "") for k in ("prompt","sidebar","adjacent")}))
        old=self.saved(source_version=object_sha256(task),micro={"guided":{"practice_id":"original"},"task":task,
            "events":[],"drafts":[],"request_hash":object_sha256(task),"unsubmitted":"learner draft"})
        atomic_write_json(workspace.folder(self.root,self.key)/"revisions/3.json",old)
        atomic_write_json(workspace.lesson_file(self.repo,old["source_version"]),task)
        with patch.dict("os.environ",KAOYAN_ENGLISH_GUIDED_POINTS="off"), \
                patch.object(workflow,"active_context",return_value={"status":"ready"}), \
                patch.object(cli,"_present_lesson",side_effect=lambda r,rt,k,a,s,c:s):
            result=cli.run(Namespace(action="resume",synthetic=False))
        self.assertNotIn("guided",result["micro"])
        self.assertEqual(result["micro"]["task"]["teaching_mode"],"reading_micro")
        self.assertEqual(attempts(self.root,self.key)[old["attempt_id"]],old)
        self.assertEqual(result["micro"]["unsubmitted"],"learner draft")


class ReferenceTests(WritingFixtures):
    def read(self):
        from english_pipeline.article_service import Reader
        reader=SimpleNamespace(server=SimpleNamespace(server_port=1,repo=self.repo,root=self.root),
            headers={"Host":"127.0.0.1:1"},path=f"/english/a/{self.key}-DRAFT/projection",
            respond=lambda status,doc:doc)
        return Reader.read_route(reader)

    def test_course_reference_only_exposes_authorized_material(self):
        state=self.saved()
        projected={**cli.metadata(state),"course":"Course","section":"Unit","goal":"Visible goal",
                   "cards":[{"id":"note-1","body":"not the prompt"}]}
        with patch.object(workspace,"projection",return_value=projected):
            self.assertEqual(self.read()["reference"]["draft"]["text"],"Visible goal")
        state=self.saved(training_chart={"id":"chart"},reading_target={"vocabulary_check":{"reference_en":"hidden"}})
        projected.update(cli.metadata(state),cards=[{"id":"task","body":"delayed prompt"}])
        with patch.object(workspace,"projection",return_value=projected):
            response=json.dumps(self.read())
            self.assertNotIn("delayed prompt",response)
            self.assertNotIn("hidden",response)
            projected["revision"]=2
            with self.assertRaises(ValidationError):
                self.read()

    def test_recall_mirror_cannot_disclose_old_draft_or_anchor(self):
        from english_pipeline import writing_practice as practice
        self.saved(micro={"drafts":[{"id":"d","text":"prior answer","sha256":"hash"}],"task":{},
                          "focus_anchor":{"quote":"prior answer"}})
        with patch.object(practice,"recalling_parent",return_value=True,create=True):
            self.assertEqual(self.read()["reference"],{"draft":None,"anchor":None})
        with patch.object(practice,"recalling_parent",return_value=False,create=True):
            self.assertEqual(self.read()["reference"]["draft"]["text"],"prior answer")

    def test_visible_words_do_not_include_teacher_candidates(self):
        from english_pipeline.article_service import _writing_card_text
        card=dict(title="vocabulary",body="body",reading_evidence=[{"form":"active","source":{"quote":"a passage"},
            "candidates":["secret"]}],corrections=[{"original":"were","replacement":"was","reason":"singular",
            "reading_example":{"quote":"shown"},"reading_evidence":{"source":{"quote":"comparison"}}}])
        result=_writing_card_text(card)
        for word in ("active","vocabulary","passage","comparison","shown"):
            self.assertIn(word,result)
        self.assertNotIn("secret",result)


class BoundaryTests(WritingFixtures):
    def test_missing_material_link_is_not_a_complete_exercise(self):
        base={"lesson_id":"B1","practice":{"prompt":"Outline the trend."}}
        for invalid in (dict(additional_targets=[{"key":"word:policy","episode_id":"e1"}]),
                        dict(theme_items=[{"id":"term","span":"reading","source_sha256":"a"*64}]),
                        dict(prediction_id=" ")):
            with self.subTest(invalid=invalid),self.assertRaises(ValidationError):
                sessions.exercise_source({**base,"reading_target":invalid})
        with self.assertRaises(ValidationError):
            sessions.exercise_source({**base,"training_chart":{"id":"chart","prototype":"EI-2025-B"}})

    def test_editing_receipt_does_not_complete_an_essay(self):
        tasks=[dict(part=p,year=2026) for p in "BA"]
        date="2026-11-19"
        path=sessions.essay_pair_path(self.repo,date,tasks)
        ref={"question_id":"q","prompt_sha256":"x","at":"then"}
        atomic_write_json(path,{"opened":{"B":ref},"submissions":{"B":dict(**ref,complete=True,hint_dependence="none")}})
        with self.assertRaises(ValidationError):
            sessions.essay_submissions(self.repo,date,tasks)

    def test_message_scope_not_guessed_for_an_unrelated_unit(self):
        self.add("d","user","An earlier original.")
        self.add("x","user","Another task.")
        sessions.register_unit(self.repo,self.state,self.tr,task="task",prompt=self.prompt,first="d",stop="d",origin="fixture")
        with patch.object(workflow,"active_context") as context,self.assertRaises(ValidationError):
            workflow.submission_context(self.repo,self.state,self.tr,"x")
        context.assert_not_called()

    def test_single_request_for_both_drafts_needs_distinct_original_spans(self):
        day="2026-11-19"
        tasks=[dict(part=p,year=2026) for p in "BA"]
        with patch("english_pipeline.util.utc_now",return_value="2026-11-19T02:59:58+00:00"):
            for p in "BA":
                sessions.open_essay(self.repo,self.key,day,tasks,p,{"question_id":"2026-"+p})
        row=self.add("d","user","Full essay.\nShort letter.")
        ref=dict(message_id="d",original_sha256=digest_message(row),complete=True,hint_dependence="none")
        with patch("english_pipeline.writing_sources.read_source",return_value=self.tr):
            repeated=[dict(**ref,part=p) for p in "BA"]
            with self.assertRaises(ValidationError):sessions.essay_progress(self.repo,self.key,repeated)
            self.assertEqual(sessions.essay_progress(self.repo,self.key)["missing_parts"],["B","A"])
            entries=[dict(**ref,part="B",quote="Full essay."),dict(**ref,part="A",quote="Short letter.",offset=12)]
            self.assertEqual(sessions.essay_progress(self.repo,self.key,entries)["status"],"ready_for_feedback")

    def test_context_scene_options_passed_without_changing_default(self):
        args=workflow.parser().parse_args(["--repo",str(self.repo),"context","--scene","contrast","--prediction","P1","--reading-micro"])
        with patch.object(workflow,"context",return_value={}) as context:
            workflow.run(args)
        self.assertEqual(context.call_args.kwargs["scene"],"contrast")
        self.assertEqual(context.call_args.kwargs["prediction"],"P1")
        self.assertIs(context.call_args.kwargs["reading_micro"],True)


class ScheduledEssayTests(WritingFixtures):
    """Exercise the real daily resolver, opener and first-draft receipts together."""
    def setUp(self):
        super().setUp()
        from english_pipeline import writing_plan
        self.day="2026-11-19"
        self.papers=[dict(mode="practice",year=year,minutes=[45,60]) for year in range(2026,2022,-1)]
        self.data=dict(version="example",start="2026-11-15",end=self.day,lessons={},
            revision_basis={"essay_start_rule":"after_course"},post_course_essays=self.papers,
            days=[dict(day=5,date=self.day,reading_minutes=[0,0],specialty_minutes=[0,0],
                       readings=[],minor={"year":None,"label":"No specialty"},
                       writing={"mode":"course","lessons":[],"minutes":[0,0]})])
        self.schedule=self.repo/writing_plan.PLAN
        self.bookmarks=self.repo/writing_plan.BOOKMARKS
        atomic_write_json(self.schedule,self.data)
        atomic_write_json(self.bookmarks,{"first_essay_day":"2026-11-15"})
        native_plan=writing_plan.current_plan
        self.enterContext(patch.object(writing_plan,"current_plan",side_effect=lambda repo,day=None:native_plan(repo,day or self.day)))
        self.enterContext(patch("english_pipeline.writing_sources.read_source",return_value=self.tr))
        self.enterContext(patch.object(workflow,"active_context",return_value={"status":"ready"}))
        self.enterContext(patch("english_pipeline.util.utc_now",return_value="2026-11-19T02:59:58+00:00"))
        self.prompts=self.enterContext(patch("english_pipeline.evening_feedback.writing_prompt",
            side_effect=lambda repo,year,part,paper:dict(question_id=f"EI-{year}-{part}",directions=f"Prompt {year} {part}")))

    def today(self):
        return cli.run(Namespace(action="today",date=self.day))

    def start(self,part=None):
        return cli.run(Namespace(action="start-today",synthetic=False,part=part))

    def submit(self,part,year):
        mid=f"draft-{year}-{part}"
        row=self.add(mid,"user",f"My original response to the {year} {part} task.")
        return sessions.essay_progress(self.repo,self.key,[dict(part=part,message_id=mid,
            original_sha256=digest_message(row),complete=True,hint_dependence="none")])

    def test_backlog_stays_due_after_calendar_and_advances_only_on_submission(self):
        schedule_bytes=self.schedule.read_bytes()
        for year,day in ((2026,"2026-11-15"),(2025,"2026-11-16")):
            for part in ("B","A"):
                selected=self.today()
                self.assertEqual(selected["status"],"planned")
                self.assertEqual(selected["date"],self.day)
                self.assertEqual(selected["current_task"]["year"],year)
                self.assertEqual(selected["current_task"]["part"],part)
                self.assertEqual(cli._due_essays(self.repo,selected)[0],day)
                offered=self.start()
                self.assertEqual(offered["assessment"]["date"],day)
                self.assertEqual(offered["current_prompt"]["question_id"],f"EI-{year}-{part}")
                self.assertEqual(self.today()["current_task"],selected["current_task"])
                self.submit(part,year)
        self.assertEqual(self.schedule.read_bytes(),schedule_bytes)

    def test_no_automatic_reissue_after_both_drafts_and_explicit_review_still_works(self):
        atomic_write_json(self.bookmarks,{"first_essay_day":self.day})
        for part in ("B","A"):
            self.assertEqual(self.start()["first_part"],part)
            self.submit(part,2026)
        self.assertIsNone(self.today()["current_task"])
        self.prompts.reset_mock()
        result=self.start()
        self.assertEqual(result["status"],"ready_for_feedback")
        self.assertNotIn("current_prompt",result)
        self.prompts.assert_not_called()
        self.assertEqual(self.start("A")["current_prompt"]["question_id"],"EI-2026-A")
        self.assertEqual(self.today()["remaining_counts"]["writing"],0)

    def test_mixed_year_backlog_uses_its_own_date_and_part_order(self):
        def mixed(a,b):
            return dict(mode="practice",minutes=[40,55],tasks=[
                dict(part="A",year=a,genre="letter",activity="write"),
                dict(part="B",year=b,genre="figure",activity="write")])
        self.data["start"]="2026-11-14"
        self.papers.extend([mixed(2021,2022),mixed(2020,2021)])
        atomic_write_json(self.schedule,self.data)
        atomic_write_json(self.bookmarks,{"first_essay_day":"2026-11-14"})
        for year in (2026,2025,2024,2023):
            for part in ("B","A"):
                self.assertEqual(self.start()["current_prompt"]["question_id"],f"EI-{year}-{part}")
                self.submit(part,year)
        for part,year in (("B",2022),("A",2021)):
            selected=self.today()
            self.assertEqual(selected["writing_date"],"2026-11-18")
            self.assertEqual(selected["current_task"],dict(kind="writing",part=part,year=year))
            result=self.start()
            self.assertEqual(result["current_prompt"]["question_id"],f"EI-{year}-{part}")
            self.assertEqual(result["assessment"]["date"],selected["writing_date"])
            self.submit(part,year)
        self.assertEqual(self.today()["writing_date"],self.day)
        self.assertEqual(self.start()["current_prompt"]["question_id"],"EI-2021-B")

    def test_recheck_does_not_reopen_a_concurrently_submitted_part(self):
        from english_pipeline import writing_plan
        atomic_write_json(self.bookmarks,{"first_essay_day":self.day})
        self.start()
        stale=self.today()
        self.submit("B",2026)
        with patch.object(writing_plan,"current_plan",return_value=stale):
            result=self.start()
        self.assertEqual(result["first_part"],"A")
        self.assertEqual(result["assessment"]["missing_parts"],["A"])

    def test_last_late_pair_closes_the_schedule_without_creating_a_new_prompt(self):
        from english_pipeline import writing_plan
        for year in (2026,2025,2024,2023):
            for part in ("B","A"):
                selected=self.today()
                self.assertEqual(self.start()["current_prompt"]["question_id"],f"EI-{year}-{part}")
                self.submit(part,year)
        self.prompts.reset_mock()
        with patch.object(writing_plan,"current_plan",return_value=selected):
            self.assertEqual(self.start()["status"],"post_course_complete")
        self.assertEqual(self.today()["status"],"post_course_complete")
        self.assertEqual(self.today()["remaining_counts"]["writing"],0)
        self.assertEqual(self.start()["status"],"post_course_complete")
        self.prompts.assert_not_called()
