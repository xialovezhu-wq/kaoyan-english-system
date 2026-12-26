"""Synthetic short-writing checks, isolated from installed readers and display owners."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from english_pipeline import guided_point_cli as point_cli, guided_points as points
from english_pipeline import writing_coach as coach, writing_practice as practice
from english_pipeline import writing_practice_cli as cli, writing_practice_evidence as evidence
from english_pipeline import writing_workspace as ws
from english_pipeline.errors import ValidationError
from english_pipeline.reading_writing_tasks import SURFACES
from english_pipeline.util import text_sha256
from english_pipeline.writing_sources import Transcript
from tests.english_pipeline import test_guided_input_contract as guided_fixture


SKILL = "writing_skill:reader_action"
CHINESE = "用两句描述原图。博物馆占 20%，图书馆占 35%。"
REFERENCE = "Museums account for 20%. Libraries account for 35%."


class WritingGuards(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.repo / ".writing-reader"
        self.session = str(uuid4())
        self.key = point_cli.workspace_key(self.session)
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
            code = cli.main([action, "--repo", str(self.repo), "--runtime", str(self.root),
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

    def start_draft(self):
        self.command("start", dict(task=self.task()))
        self.post("submit", text="Please reply.", base_draft=None)
        return self.current()

    def feedback(self, text="Add a deadline.", **fields):
        draft = self.current()["micro"]["drafts"][-1]
        anchor = dict(draft_id=draft["id"], draft_sha256=draft["sha256"], quote=draft["text"])
        return self.post("feedback", coach=True, target_skill_id=SKILL, anchor=anchor, direction=text, **fields)

    def visible(self):
        tr = Transcript("codex", self.session, [], "synthetic", [], native=self.session)
        return evidence.visible_rows(self.repo, tr).messages

    def test_prepared_feedback_is_not_a_seen_turn(self):
        self.start_draft()
        receipt = self.feedback()
        self.assertNotIn("Add a deadline.", [r["content"] for r in self.visible()])
        pending = self.command("read")["micro"]["pending_feedback_ids"]
        self.assertEqual(pending, [receipt["id"]])
        with self.assertRaises(ValidationError):
            self.post("feedback_seen", feedback_ids=[str(uuid4())])
        self.post("feedback_seen", feedback_ids=pending)
        self.assertEqual(self.command("read")["micro"]["pending_feedback_ids"], [])
        seen, = [r for r in self.visible() if r["content"] == "Add a deadline."]
        self.assertEqual(seen["message_id"], "WRUI-" + receipt["id"])
        self.assertEqual(seen["created_at"], self.current()["micro"]["events"][-1]["at"])

    def test_only_current_rendered_fields_can_be_acknowledged(self):
        self.start_draft()
        old = self.feedback()
        current = self.feedback("Use a time limit.", example="Reply by Monday.")
        self.post("example")
        self.post("exposure", coach=True, surface="chat", support="hint", text="Native chat quote.")
        pending = self.command("read")["micro"]["pending_feedback_ids"]
        self.assertEqual(len(pending), 2)
        self.assertIn(current["id"], pending)
        self.assertNotIn(old["id"], pending)
        with self.assertRaises(ValidationError):
            self.post("feedback_seen", feedback_ids=[old["id"]])
        projected = self.command("read")["micro"]
        example_id = projected["exposed"][0]["id"]
        self.assertCountEqual(pending, [projected["feedback"]["id"], example_id])
        self.post("feedback_seen", feedback_ids=[current["id"]])
        self.assertEqual(self.command("read")["micro"]["pending_feedback_ids"], [example_id])
        self.assertNotIn("Reply by Monday.", [r["content"] for r in self.visible()])
        self.post("feedback_seen", feedback_ids=[example_id])
        contents = [r["content"] for r in self.visible()]
        self.assertIn("Reply by Monday.", contents)
        self.assertNotIn("Native chat quote.", contents)
        self.assertNotIn("Add a deadline.", contents)

    def test_two_active_hints_survive_revisions_and_do_not_block_learner_choices(self):
        state = self.start_draft()
        first = self.feedback()
        self.post("submit", base_draft=state["micro"]["drafts"][-1]["id"], text="Please reply soon.")
        self.feedback("Give a date.", example="Reply by Tuesday.")
        saved = self.current()
        with self.assertRaises(ValidationError):
            self.feedback("Name a day of the week.")
        self.assertEqual(saved, self.current())
        self.post("example")
        self.assertEqual(self.command("read")["micro"]["exposed"][-1]["text"], "Reply by Tuesday.")
        self.assertEqual(len([e for e in self.current()["micro"]["events"] if e["kind"] == "feedback"]), 2)
        self.assertEqual(first["revision"], state["revision"] + 1)

    def test_reader_self_reports_do_not_establish_complete_observation(self):
        prior = self.start_draft()
        self.command("start", dict(task=self.task("fresh", prior["attempt_id"]), expected_revision=prior["revision"]))
        self.post("submit", text="Please reply by Wednesday.", base_draft=None)
        first = practice.summarize(self.current()["micro"])["first"]
        self.assertEqual(first["answer_support"], "unknown")
        self.assertEqual(first["eligibility"], "eligibility_pending")
        self.assertEqual(self.command("report")["current"]["independent_initial"], 0)

    def test_disabled_reader_preserves_existing_revisions_and_review_queue(self):
        from english_pipeline.review_status import append_review_status_record, eligible_review_bank_rows
        prior = self.start_draft()
        self.feedback()
        draft = prior["micro"]["drafts"][0]
        self.post("submit", base_draft=draft["id"], text="Please reply by Thursday.")
        current = self.command("read")
        before = self.command("report")
        revisions = ws.folder(self.root, self.key) / "revisions"
        saved = {f.name: f.read_bytes() for f in revisions.glob("*.json")}
        items = [{"item": "notice"}, {"item": "reply"}]
        records = [append_review_status_record([], event_type="exclude_from_review", item="notice",
                        bank_id="SYN", study_date="2026-12-01", source_capture_event_ids=["SYN-reading"],
                        sentence_evidence=[], reason="Previously reviewed.")]
        queue = eligible_review_bank_rows(items, records)
        self.assertEqual(queue, [{"item": "reply"}])
        with patch.dict(os.environ, KAOYAN_ENGLISH_MICRO_WRITING="off"):
            self.assertEqual(self.command("start", dict(task=self.task("second")))["status"], "disabled")
            self.assertEqual(self.command("read"), current)
            self.assertEqual(self.command("report"), before)
            self.assertEqual(eligible_review_bank_rows(items, records), queue)
            original = practice.projection(self.repo, self.root, prior, ws.metadata(prior))["micro"]
            self.assertEqual([d["text"] for d in original["drafts"]], ["Please reply."])
            self.assertIsNone(original["feedback"])
            frozen = practice.attempts(self.root, self.key)[prior["attempt_id"]]
            self.assertEqual([d["text"] for d in frozen["micro"]["drafts"]],
                             ["Please reply.", "Please reply by Thursday."])
            self.assertEqual({f.name: f.read_bytes() for f in revisions.glob("*.json")}, saved)

    def guided(self):
        case = guided_fixture.GuidedInputContract()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.post("point_control", control="pause")
        request = dict(case.spec, point_version="2", practice_id="SYN-zh", revision=case.current()["revision"],
                       reading_variant={"prompt_zh": CHINESE, "reference_en": REFERENCE, "targets": []})
        target = dict(vocabulary_check={"reference_en": REFERENCE}, theme_items=[dict(span="museums")])
        with patch("english_pipeline.reading_to_writing.bind_variant", return_value=(CHINESE, target)):
            points.begin(case.repo, case.runtime, case.key, request, case.session)
        return case

    def scaffold(self, case, text="博物馆怎么写？"):
        first = case.submit("I forgot.")
        lesson = dict(case.decision(first["text"], advance=False), action="scaffold")
        lesson["next"]["question"] = text
        return case.apply(first, lesson)

    def test_recall_one_chinese_chunk_only(self):
        for prompt in ("What do we call the library?", "博物馆怎么写？图书馆呢？", "第一处。第二处。", "请回忆 Museums。",
                       "请回忆。\nAnd now translate the following sentence.", "请写 Museums account for twenty percent."):
            with self.subTest(prompt=prompt), self.assertRaises(ValidationError):
                self.scaffold(self.guided(), prompt)
        self.scaffold(self.guided())

    def test_reassemble_exact_frozen_two_sentence_prompt_without_explanation(self):
        case = self.guided()
        receipt = self.scaffold(case)
        second = case.submit("museums", receipt["id"])
        ready = dict(case.decision(second["text"]), action="repair", feedback="Private correction.", strategy="reassemble",
                     next=dict(criteria=["deadline"], question="另写一句手机销量上涨了 99%。", expected="Other task."))
        proof = case.apply(second, ready)
        state = case.current()
        q = points.current_question(state["micro"]["guided"])
        self.assertEqual((q["text"], q["purpose"]), (CHINESE, "parent_output"))
        display = ws.projection(case.repo, case.runtime, case.key)["micro"]
        self.assertEqual(display["prompt"], CHINESE)
        self.assertEqual((display["guided"]["feedback"], display["guided"]["outbound_id"]), ("", None))
        self.assertNotIn("Private correction.", json.dumps(display))
        self.assertNotIn(REFERENCE, json.dumps(display))
        self.assertNotIn("goal", display)
        self.assertEqual(display["drafts"], [])
        self.assertTrue(practice.recalling_parent(state["micro"]))
        with self.assertRaises(ValidationError):
            case.post("feedback_seen", feedback_id=proof["id"])
        final = case.submit(REFERENCE)
        case.apply(final, case.decision(final["text"]))
        self.assertEqual(case.current()["micro"]["guided"]["status"], "ready_for_next")

    def test_same_draft_rereads_both_scene_sources_and_independent_attempt_hides_them(self):
        habits = dict(status="ready", count=1, items=[dict(slot="timing", expression="by Friday")])
        aspect = dict(id="reader", zh="读者", en="reader", items=[dict(id="time", en="time", zh="时间", stars=3)])
        selection = dict(revision="one", selection=dict(argument_aspects=[aspect]))
        with patch("english_pipeline.writing_habits.read_summary", return_value=habits) as personal, \
             patch("english_pipeline.writing_templates.enabled", return_value=True), \
             patch("english_pipeline.writing_templates.lookup", return_value=selection) as bank, \
             patch.object(coach, "query_memory_context", return_value=dict(matched=[])):
            for revision in ("one", "two"):
                selection["revision"] = revision
                answer = coach.context(self.repo, self.repo / "intake", keys=[SKILL], phase="after_attempt",
                                       source="SYN", unit="S1", scene="timing", prediction="P1")
                self.assertEqual(answer["writing_habits"]["items"][0]["expression"], "by Friday")
                self.assertEqual(answer["argument_aspects"][0]["items"][0]["id"], "time")
                self.assertEqual(answer["aspect_source"]["revision"], revision)
            self.assertEqual([c.kwargs["query"] for c in personal.call_args_list], ["timing", "timing"])
            self.assertEqual([c.kwargs["prediction"] for c in bank.call_args_list], ["P1", "P1"])
            hidden = coach.context(self.repo, self.repo / "intake", phase="open_assessment", scene="timing")
            self.assertNotIn("argument_aspects", hidden)
            self.assertNotIn("writing_habits", hidden)
            self.assertEqual(personal.call_count, 2)
            self.assertEqual(bank.call_count, 2)

    def test_post_reading_only_queries_three_selected_points_combined(self):
        requested = [SKILL, "writing_skill:register", "word:reply", "word:others"]
        def memory(*args, **kw):
            return {"matched":[dict(key=k, audit={"status":"verified"}, summary_sha256="synthetic",
                                    latest_observation=dict(linked_keys=["word:other"])) for k in kw["keys"]]}
        with patch.object(coach, "query_memory_context", side_effect=memory) as query, \
             patch("english_pipeline.reading_to_writing.reading_targets") as pool:
            result = coach.context(self.repo, self.repo / "intake", keys=requested[:2], shared=requested[2:],
                                   reading_micro=True)
            self.assertEqual([k for c in query.call_args_list for k in c.kwargs["keys"]], requested[:3])
            self.assertEqual([p["key"] for p in result["writing_points"] + result["shared_points"]], requested[:3])
            self.assertNotIn("observation", result["shared_points"][0])
            pool.assert_not_called()
            query.reset_mock()
            coach.context(self.repo, self.repo / "intake", reading_micro=True)
            query.assert_not_called()

    def reading_task(self):
        from tests.english_pipeline import test_example_evidence as examples
        case = examples.ExampleEvidence()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.repo = case.root
        self.root = self.repo / ".writing-reader"
        self.enterContext(patch.object(practice, "completion", return_value="read-1"))
        self.enterContext(patch.object(practice, "source_return",
                                       return_value={"text": "We learned about local culture."}))
        foundation = dict(item="culture", pos="noun", meaning="shared practices", user_wording="the culture in my town",
                          proposal=dict(examples.PROPOSAL),
                          naturalness_check=dict(status="passed", reason="Local culture fits the source and audience.",
                                                 example_sha256=text_sha256(examples.EXAMPLE)))
        ref = dict(source_id="SYN-story", unit_id="S1", completion_id="read-1")
        task = dict(self.task(), task_type="relation", task_genre="sentence", source_ref=ref,
                    sentence_foundation=foundation)
        return case, dict(task=task, reading_completed=True)

    def test_generated_sentence_uses_live_selector_and_an_exact_naturalness_review(self):
        case, request = self.reading_task()
        unchanged = request["task"]["sentence_foundation"]
        for change in ("missing", "unselected", "pending", "stale_example", "mastered", "unapproved"):
            bad = deepcopy(request)
            foundation = bad["task"]["sentence_foundation"]
            if change == "missing":
                del bad["task"]["sentence_foundation"]
            elif change == "unselected":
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
        self.assertEqual(saved["selector_status"], "pending_model_review")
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

    def reader_route(self, path):
        from english_pipeline.article_service import Reader
        request = SimpleNamespace(server=SimpleNamespace(server_port=1, repo=self.repo, root=self.root),
                                  headers={"Host": "127.0.0.1:1"}, path=path,
                                  respond=lambda status, data: (status, json.loads(json.dumps(data))))
        status, page = Reader.read_route(request)
        self.assertEqual(status, 200, page)
        return page

    def page_fixtures(self):
        state = self.current()
        main = self.reader_route(f"/english/a/{self.key}/projection")
        meta = ws.metadata(state)
        mirror = self.reader_route(f"/english/a/{self.key}-DRAFT/projection")
        receipt = dict(meta, status="presented", errors=[], stage="micro",
                       draft_reference=dict(meta, entity_key=self.key + "-DRAFT", stage="reference",
                                            status="presented", errors=[]))
        return state, main, mirror, receipt

    def present(self, state, main, mirror, receipt, refresh=False):
        with patch("english_pipeline.article_service.ensure", return_value={}), \
             patch("english_pipeline.article_service.read_http", side_effect=[main, mirror]), \
             patch("scripts.english_writing.call_owner", return_value={"status":"entered"}) as enter, \
             patch("scripts.english_writing.deliver", return_value=receipt) as show:
            result = cli.present_practice(self.repo, self.root, self.key, state, self.session, refresh=refresh)
            self.assertEqual(enter.call_count, 0 if refresh else 1)
            show.assert_called_once_with(self.root, self.key, state, True)
            return result

    def test_reader_route_template_is_bound_without_weakening_content_checks(self):
        from english_pipeline.article_service import writing_version
        self.start_draft()
        state, main, mirror, receipt = self.page_fixtures()
        self.assertEqual(main["reader_template"], writing_version())
        self.assertEqual(mirror["reference"]["draft"]["text"], "Please reply.")
        self.assertEqual(self.present(state, main, mirror, receipt)["presentation_status"], "presented")
        for change in ("stale_template", "missing_template", "unrelated_field", "wrong_prompt"):
            altered = deepcopy(main)
            if change == "stale_template":
                altered["reader_template"] = "stale"
            elif change == "missing_template":
                del altered["reader_template"]
            elif change == "unrelated_field":
                altered["extra"] = "unreviewed"
            else:
                altered["micro"]["prompt"] = "A different assignment."
            with self.subTest(change=change):
                self.assertEqual(self.present(state, altered, mirror, receipt)["presentation_status"], "pending")

    def test_reader_routes_and_paired_delivery_keep_open_scope_proof(self):
        from english_pipeline import article_service
        from scripts import english_writing
        prior = self.start_draft()
        self.command("start", dict(task=self.task("new", prior["attempt_id"]), expected_revision=prior["revision"]))
        state = self.current()
        route = lambda rec, path: self.reader_route(path)
        pages = []

        def host(argv, *, input, **_):
            entity = json.loads(input)["entity_key"]
            pages.append(entity)
            observed = self.reader_route(f"/english/a/{entity}/revision")
            body = dict(status="presented", errors=[], entity_key=entity, observed_revision=observed["revision"],
                        checks=dict(rendered="pass", placed="pass"),
                        window=dict(on_screen=True, display_id=2 if entity.endswith("-DRAFT") else 1))
            return SimpleNamespace(stdout=json.dumps(body), returncode=0)

        layout = dict(entity_key=self.key, target_display_id=1, draft_display_id=2)
        with patch.object(article_service, "ensure", return_value={}), patch.object(article_service, "read_http", route), \
             patch.object(english_writing, "ensure", return_value={}), patch.object(english_writing, "read_http", route), \
             patch.object(english_writing, "register"), patch.object(english_writing, "display_home"), \
             patch.object(english_writing, "manifest", return_value={"html_argv":["fixture"]}), \
             patch.object(english_writing, "call_owner", return_value=layout), \
             patch.object(english_writing.subprocess, "run", side_effect=host):
            result = cli.present_practice(self.repo, self.root, self.key, state, self.session)
        self.assertEqual(result["presentation_status"], "presented", result)
        self.assertCountEqual(pages, [self.key, self.key + "-DRAFT"])
        observed = ws.folder(self.root, self.key) / "observations" / (state["attempt_id"] + ".json")
        self.assertEqual(json.loads(observed.read_text())["metadata"], ws.metadata(state))

    def test_both_live_pages_must_match_the_authorized_revision_and_stage(self):
        self.start_draft()
        for target in ("display", "mirror", "served", "reference"):
            for field in ("attempt_id", "revision", "access_epoch", "stage", "source_version", "content_hash", "entity_key"):
                with self.subTest(target=target, field=field):
                    state, main, mirror, receipt = self.page_fixtures()
                    value = {"display": receipt, "mirror": receipt["draft_reference"],
                             "served": main, "reference": mirror}[target]
                    value[field] = "wrong"
                    result = self.present(state, main, mirror, receipt)
                    self.assertEqual(result["presentation_status"], "pending")
        state, main, mirror, receipt = self.page_fixtures()
        del receipt["draft_reference"]
        self.assertEqual(self.present(state, main, mirror, receipt)["presentation_status"], "pending")
        self.assertEqual(self.present(*self.page_fixtures())["presentation_status"], "presented")

    def test_content_refresh_does_not_reenter_layout_or_drop_the_existing_attempt(self):
        original = self.start_draft()
        self.feedback()
        result = self.present(*self.page_fixtures(), refresh=True)
        self.assertEqual(result["presentation_status"], "presented")
        self.assertEqual(result["display"]["attempt_id"], original["attempt_id"])
        self.assertEqual(result["display"]["revision"], original["revision"] + 1)

    def test_open_reader_records_independence_only_for_a_verified_current_scope(self):
        for case in ("complete", "new_help", "gap", "stale", "missing_mirror", "other_session"):
            with self.subTest(case=case):
                self.session = str(uuid4())
                self.key = point_cli.workspace_key(self.session)
                old = self.start_draft()
                self.command("start", dict(task=self.task("new", old["attempt_id"]), expected_revision=old["revision"]))
                state, main, mirror, receipt = self.page_fixtures()
                if case == "missing_mirror":
                    del receipt["draft_reference"]
                self.present(state, main, mirror, receipt)
                if case == "stale":
                    self.post("save_draft", text="An unfinished draft.")
                rows = [dict(message_id="one", role="user", created_at=state["started_at"], content="Please let me try.")]
                if case == "new_help":
                    rows.append(dict(message_id="two", role="assistant", created_at=state["started_at"],
                                     content="A new unreviewed hint.", metadata={}))
                tr = Transcript("codex", self.session, rows, "synthetic", ["unknown"] if case == "gap" else [],
                                native=str(uuid4()) if case == "other_session" else self.session)
                with patch("english_pipeline.writing_sources.read_source", return_value=tr):
                    self.post("submit", text="Please reply by Thursday.", base_draft=None)
                micro = self.current()["micro"]
                first = practice.summarize(micro)["first"]
                self.assertEqual(first["eligibility"], "eligible" if case == "complete" else "eligibility_pending")
                self.assertEqual("scope_observation" in micro["drafts"][0], case == "complete")
                self.assertEqual(micro["drafts"][0]["observed_scope_complete"], case == "complete")

    def test_served_chart_prompt_and_actual_file_must_match(self):
        case = self.guided()
        state = case.current()
        page = ws.projection(case.repo, case.runtime, case.key)
        figure = text_sha256("original chart")
        path = case.runtime / "figures" / (figure + ".html")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original chart")
        state["training_chart"] = {"figure": figure}
        page["cards"] = [dict(id="training-chart", figure=figure)]
        cli.verify_training_chart(case.runtime, state, page)
        self.assertNotIn(REFERENCE, json.dumps(page))
        for failure in ("file", "prompt", "figure", "frozen_prompt"):
            altered = deepcopy(page)
            saved = deepcopy(state)
            if failure == "file":
                path.write_text("modified chart")
            elif failure == "prompt":
                altered["micro"]["prompt"] = "新颖但错误的题目。"
            elif failure == "figure":
                altered["cards"][0]["figure"] = text_sha256("another")
            else:
                saved["micro"]["task"]["prompt"] = "错误的原题。"
            with self.subTest(failure=failure), self.assertRaises(ValidationError):
                cli.verify_training_chart(case.runtime, saved, altered)
            path.write_text("original chart")
        regular = {"training_chart": {"figure": figure}, "practice": {"prompt": CHINESE}}
        page["cards"].append({"id": "task", "body": CHINESE})
        cli.verify_training_chart(case.runtime, regular, page)
        page["cards"][-1]["body"] = "请描述别的图。"
        with self.assertRaises(ValidationError):
            cli.verify_training_chart(case.runtime, regular, page)

    def test_after_two_hints_only_the_learner_can_request_one_explanation_or_example(self):
        self.start_draft()
        self.feedback()
        self.feedback("Give the recipient a date.")
        self.assertTrue(self.command("read")["micro"]["hint_limit"])
        self.post("pause", text="Please reply by")
        self.assertTrue(self.command("read")["micro"]["paused"])
        with self.assertRaises(ValidationError):
            self.feedback()
        self.post("resume")
        self.assertEqual(self.command("read")["micro"]["unsubmitted"], "Please reply by")
        self.post("explain", text="Please reply by")
        self.assertTrue(self.command("read")["micro"]["explanation_requested"])
        self.feedback("The time goes after by.")
        with self.assertRaises(ValidationError):
            self.feedback("Another unsolicited hint.")
        self.post("request_example", text="Please reply by")
        with self.assertRaises(ValidationError):
            self.feedback("No example.")
        self.feedback("A complete example is ready.", example="Please reply by Thursday.")
        self.post("example")
        self.assertEqual(self.command("read")["micro"]["exposed"][-1]["text"], "Please reply by Thursday.")
        self.assertEqual(len(self.current()["micro"]["drafts"]), 1)
        with self.assertRaises(ValidationError):
            self.feedback()

    def test_assessment_visibility_is_bound_to_the_latest_review_of_the_visible_draft(self):
        first = self.start_draft()["micro"]["drafts"][0]
        anchor = dict(draft_id=first["id"], draft_sha256=first["sha256"], quote=first["text"])
        fields = dict(reviewer="synthetic", rubric_version="1", target_skill_id=SKILL, language_findings=[])
        ids = []
        for reason in ("earlier", "current"):
            criteria = {k: dict(status="met", reason=reason, anchor=anchor) for k in ("purpose", "audience")}
            ids.append(self.post("assess", coach=True, draft_id=first["id"], review=dict(fields, criteria=criteria))["id"])
        self.assertEqual(self.command("read")["micro"]["pending_feedback_ids"], ids[1:])
        self.assertEqual([r["id"] for r in self.command("read")["micro"]["reviews"]], ids)
        self.post("feedback_seen", feedback_ids=ids[1:])
        self.assertEqual(len([r for r in self.visible() if "current" in r["content"]]), 1)
        self.assertFalse(any("earlier" in r["content"] for r in self.visible()))
        self.post("submit", base_draft=first["id"], text="Please reply today.")
        self.assertEqual(self.command("read")["micro"]["pending_feedback_ids"], [])

    def test_replayed_feedback_and_seen_ack_are_idempotent(self):
        state = self.start_draft()
        draft = state["micro"]["drafts"][0]
        request = dict(action_id=str(uuid4()), revision=state["revision"], attempt_id=state["attempt_id"],
                       target_skill_id=SKILL, direction="Give a deadline.",
                       anchor=dict(draft_id=draft["id"], draft_sha256=draft["sha256"], quote=draft["text"]))
        receipt = self.command("feedback", request, "--update-only")
        self.assertEqual(receipt["id"], self.command("feedback", request, "--update-only")["id"])
        self.assertFalse(self.command("read")["micro"]["hint_limit"])
        ack = dict(kind="feedback_seen", action_id=str(uuid4()), revision=receipt["revision"],
                   attempt_id=state["attempt_id"], feedback_ids=[receipt["id"]])
        save = practice.operate(self.repo, self.root, self.key, ack)
        self.assertEqual(save, practice.operate(self.repo, self.root, self.key, ack))
        self.assertEqual(len([r for r in self.visible() if r["content"] == request["direction"]]), 1)
        self.feedback("Use an exact date.")
        self.assertTrue(self.command("read")["micro"]["hint_limit"])

    def test_coach_materials_refresh_on_new_feedback_without_entering_the_reader(self):
        with patch("english_pipeline.writing_coach.scene_materials", return_value={"private": "coach-only"}) as lookup:
            state = self.start_draft()
            draft = state["micro"]["drafts"][0]
            for scene in ("reply date", "next action"):
                req = dict(scene=scene, action_id=str(uuid4()), revision=self.current()["revision"],
                           attempt_id=state["attempt_id"], target_skill_id=SKILL, direction="Check the date.",
                           anchor=dict(draft_id=draft["id"], draft_sha256=draft["sha256"], quote=draft["text"]))
                result = self.command("feedback", req)
                self.assertEqual(result["coach_materials"]["private"], "coach-only")
                self.assertNotIn("coach-only", json.dumps(self.command("read")))
            self.assertEqual([c.kwargs["scene"] for c in lookup.call_args_list],
                             ["Request a reply.", "reply date", "next action"])
            independent = dict(task=self.task("fresh", state["attempt_id"]), expected_revision=self.current()["revision"])
            self.assertNotIn("coach_materials", self.command("start", independent))
            self.assertEqual(lookup.call_count, 3)

    def test_changed_chart_cannot_mark_a_planned_question_sent(self):
        case = self.guided()
        state = case.current()
        figure = text_sha256("verified chart")
        path = case.runtime / "figures" / (figure + ".html")
        path.parent.mkdir(parents=True)
        path.write_text("changed chart")
        state.update(training_chart=dict(figure=figure, purpose="sentence", theme="visits"),
                     revision=state["revision"] + 1)
        ws.commit(ws.folder(case.runtime, case.key), state)
        question = points.current_question(state["micro"]["guided"])
        delivery = dict(question_id=question["id"], question_sha256=text_sha256(question["text"]))
        with self.assertRaises(ValidationError):
            case.post("question_seen", **delivery)
        self.assertEqual(points.current_question(case.current()["micro"]["guided"])["status"], "planned")
        path.write_text("verified chart")
        case.post("question_seen", **delivery)
        self.assertEqual(points.current_question(case.current()["micro"]["guided"])["status"], "sent")

    def chart_fixture(self, case, purpose):
        from base64 import b64decode
        from english_pipeline.writing_charts import picture_asset
        image = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAMAAAADCAIAAADZSiLoAAAAE0lEQVR4nGP8//8/AxgwQSgUFgBUJAMDB977AAAAAABJRU5ErkJggg==")
        figure = picture_asset(case.runtime, image, "image/png", "Synthetic visits")
        return dict(figure=figure, purpose=purpose, theme="visits", id="fixture-chart")

    def test_guided_chart_freezes_a_neutral_assignment_before_publication(self):
        for purpose in ("p1", "p2", "p3", "essay", "sentence"):
            with self.subTest(purpose=purpose):
                case = self.guided()
                case.post("point_control", control="pause")
                request = dict(case.spec, point_version="3", practice_id="SYN-chart", revision=case.current()["revision"],
                               reading_variant={"prompt_zh": CHINESE, "reference_en": REFERENCE, "targets": []},
                               training_chart={"purpose": purpose})
                target = dict(vocabulary_check={"reference_en": REFERENCE})
                with patch("english_pipeline.reading_to_writing.bind_variant", return_value=(CHINESE, target)), \
                     patch("english_pipeline.writing_charts.prepare", return_value=self.chart_fixture(case, purpose)):
                    points.begin(case.repo, case.runtime, case.key, request, case.session)
                state = case.current()
                page = ws.projection(case.repo, case.runtime, case.key)
                expected = ws.CHART_TASKS.get(purpose, CHINESE)
                self.assertEqual(state["micro"]["task"]["prompt"], expected)
                self.assertEqual(state["micro"]["task"]["surfaces"]["prompt"]["text"], expected)
                self.assertEqual(page["micro"]["prompt"], expected)
                self.assertEqual(page["micro"]["guided"]["question"]["text"], expected)
                if purpose != "sentence":
                    self.assertNotIn(CHINESE, json.dumps(page, ensure_ascii=False))
                self.assertNotIn(REFERENCE, json.dumps(page))
                cli.verify_training_chart(case.runtime, state, page)

    def test_legacy_chart_uses_the_displayed_question_for_delivery_and_v2_resume(self):
        from scripts.english_writing import _resume_short_writing
        case = self.guided()
        state = case.current()
        state.update(training_chart=self.chart_fixture(case, "p1"), revision=state["revision"] + 1)
        state = ws.commit(ws.folder(case.runtime, case.key), state)
        expected = ws.CHART_TASKS["p1"]
        page = ws.projection(case.repo, case.runtime, case.key)
        self.assertEqual(page["micro"]["prompt"], expected)
        self.assertNotIn(CHINESE, json.dumps(page, ensure_ascii=False))
        self.assertEqual(state["micro"]["task"]["prompt"], CHINESE)
        question = page["micro"]["guided"]["question"]
        with self.assertRaises(ValidationError):
            case.post("question_seen", question_id=question["id"], question_sha256=text_sha256(CHINESE))
        case.post("question_seen", question_id=question["id"], question_sha256=question["sha256"])
        self.assertEqual(case.current()["micro"]["events"][-1]["visible_text"], expected)
        with patch.dict(os.environ, KAOYAN_ENGLISH_GUIDED_POINTS="off"):
            resumed, _ = _resume_short_writing(case.repo, case.runtime, case.key, case.current())
            self.assertNotIn("guided", resumed["micro"])
            public = ws.projection(case.repo, case.runtime, case.key)
            self.assertEqual(public["micro"]["prompt"], expected)
            cli.verify_training_chart(case.runtime, resumed, public)
            public["micro"]["prompt"] = CHINESE
            with self.assertRaises(ValidationError):
                cli.verify_training_chart(case.runtime, resumed, public)
            public["micro"]["prompt"] = expected
            wrong = dict(resumed, source_version="wrong")
            with self.assertRaises(ValidationError):
                cli.verify_training_chart(case.runtime, wrong, public)
            general = dict(training_chart=state["training_chart"], practice={"prompt": CHINESE})
            old = dict(cards=[*public["cards"], dict(id="task", body=expected)])
            cli.verify_training_chart(case.runtime, general, old)

    def test_only_the_frozen_reading_sentence_can_resume_without_new_selection(self):
        from scripts.english_writing import _resume_short_writing
        case = self.guided()
        case.post("point_control", control="pause")
        ref = dict(source_id="SYN-story", unit_id="S1", completion_id="read-1")
        request = dict(case.spec, point_version="4", practice_id="SYN-linked", revision=case.current()["revision"],
                       reading_variant={"prompt_zh": CHINESE, "reference_en": REFERENCE, "targets": []},
                       source_ref=ref)
        target = dict(vocabulary_check={"reference_en": REFERENCE})
        original = {"text": "Visitors attended two public institutions."}
        with patch("english_pipeline.reading_to_writing.bind_variant", return_value=(CHINESE, target)), \
             patch("english_pipeline.reading_writing_tasks.source_return", return_value=original), \
             patch.object(practice, "source_return", return_value=original), \
             patch.object(practice, "completion", return_value="read-1") as completed, \
             patch("scripts.select_bbdc_foundation.check_example") as selector:
            points.begin(case.repo, case.runtime, case.key, request, case.session)
            previous = case.current()
            same = practice.continuation_task(previous)
            base = dict(task=same, expected_revision=previous["revision"], reading_completed=True)
            with self.assertRaises(ValidationError):
                practice.start(case.repo, case.runtime, case.key, base, continuation=previous)
            with patch.dict(os.environ, KAOYAN_ENGLISH_GUIDED_POINTS="off"):
                changed = deepcopy(base)
                changed["task"]["prompt"] = changed["task"]["surfaces"]["prompt"]["text"] = "请写新的句子。"
                with self.assertRaises(ValidationError):
                    practice.start(case.repo, case.runtime, case.key, changed, continuation=previous)
                with self.assertRaises(ValidationError):
                    practice.start(case.repo, case.runtime, case.key, dict(base, continuation=previous))
                self.assertEqual(case.current(), previous)
                resumed, _ = _resume_short_writing(case.repo, case.runtime, case.key, previous)
                self.assertEqual(resumed["micro"]["task"]["prompt"], CHINESE)
                self.assertEqual(resumed["micro"]["task"]["source_ref"], ref)
                self.assertEqual(resumed["micro"]["task"]["surfaces"]["adjacent"]["support"], "unknown")
                self.assertEqual(resumed["micro"]["relation"], "same_task")
                with self.assertRaises(ValidationError):
                    practice.start(case.repo, case.runtime, case.key, base, continuation=previous)
            completed.assert_called_with(case.repo, ref, case.runtime)
            selector.assert_not_called()

    def scene_fixture(self, *, selected=True):
        from english_pipeline import writing_habits as habits, writing_templates as templates
        from english_pipeline.util import file_sha256
        from tests.english_pipeline.test_gap_wplan import PAGE_PNG
        from tests.english_pipeline.test_gap_wtemplates import WritingEvidenceTests
        case = WritingEvidenceTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.image.write_bytes(PAGE_PNG)
        case.materials["images"][0]["sha256"] = file_sha256(case.image)
        case.write(templates.FORECASTS, case.materials)
        case.write(templates.BOOK, dict(case.book, row_counts={"E": 1}))
        case.write(templates.FIRST_PASS, {"end":"2026-01-01",
                                         "large_essay_themes":{"from":"2026-01-01","first_pass":case.schedule}})
        for term in case.catalog["terms"].values():
            term.update(group="nature", category="topic")
        case.write(templates.writing_forecast.CATALOG, case.catalog)
        aspects = [dict(case.aspect, id=key, use="Use in a sentence.", frame_en="A claim.", frame_zh="论点。",
                        items=[dict(case.aspect["items"][0], id=key + "id")]) for key in "abcdef"]
        case.write(templates.ARGUMENTS, dict(
            source=dict(title="Synthetic", printed_pages=[1], annotation_note="", uncertain_marks=""),
            predictions={"P01": [dict(aspect="a", items=["aid"], focus="cause")]}, aspects=aspects))
        if selected:
            choice = dict(case.choice, **case.events["h1"]["choice"], at="2026-01-01T01:00:00Z",
                          action="select", host="codex")
            habits.publish(case.repo, case.state, [choice])
        return case

    def test_scene_keeps_authorized_habits_when_original_corpus_is_missing(self):
        from english_pipeline.exam_lexicon import LEXICON_DB
        for selected in (False, True):
            with self.subTest(active_habits=selected):
                case = self.scene_fixture(selected=selected)
                case.db.close()
                path = case.repo / LEXICON_DB
                path.rename(path.with_suffix(".offline"))
                scene = coach.scene_materials(case.repo, case.state, scene="health", prediction="P01")
                self.assertEqual(scene["writing_habits"]["status"], "ready" if selected else "empty")
                self.assertEqual([r["expression"] for r in scene["writing_habits"]["items"]],
                                 [case.choice["expression"]] if selected else [])
                self.assertEqual(scene["aspect_source"]["status"], "unavailable")
                self.assertEqual(scene["aspect_source"]["reading_status"], "unverified")
                self.assertNotIn("revision", scene["aspect_source"])
                self.assertNotIn("template_bank", scene)
                self.assertFalse(scene.get("argument_aspects"))
                lesson = coach.context(case.repo, case.state, scene="health", prediction="P01")
                self.assertEqual(lesson["writing_habits"]["items"], scene["writing_habits"]["items"])
                self.assertEqual(lesson["aspect_source"], scene["aspect_source"])
                self.assertNotIn("template_bank", lesson)
                self.assertFalse(path.exists())

    def test_scene_rechecks_legacy_image_and_separates_current_forecast(self):
        from english_pipeline.util import file_sha256
        case = self.scene_fixture()
        old = coach.scene_materials(case.repo, case.state, scene="health", prediction="P01")
        self.assertEqual(old["aspect_source"]["status"], "ready")
        self.assertEqual(old["aspect_source"]["image_sha256"], file_sha256(case.image))
        self.assertEqual(old["aspect_source"]["revision"], old["template_bank"]["revision"])
        self.assertEqual(old["argument_aspects"][0]["items"][0]["id"], "aid")
        offline = case.image.with_suffix(".offline")
        case.image.rename(offline)
        for change in ("missing", "different"):
            if change == "different":
                case.image.write_bytes(b"changed source")
            with self.subTest(change=change):
                scene = coach.scene_materials(case.repo, case.state, scene="health", prediction="P01")
                self.assertEqual(scene["aspect_source"]["status"], "unavailable")
                self.assertNotIn("revision", scene["aspect_source"])
                self.assertFalse(scene.get("argument_aspects"))
                self.assertEqual(scene["writing_habits"], old["writing_habits"])
        current = coach.scene_materials(case.repo, case.state, scene="health", prediction="F27-A")
        self.assertEqual(current["aspect_source"]["status"], "ready")
        self.assertNotIn("image_sha256", current["aspect_source"])
        offline.replace(case.image)
        self.assertEqual(coach.scene_materials(case.repo, case.state, scene="health", prediction="P01"), old)
        all_aspects = coach.scene_materials(case.repo, case.state, scene="health")
        self.assertEqual(len(all_aspects["argument_aspects"]), 6)

    def test_missing_legacy_image_manifest_never_inherits_a_verified_revision(self):
        from english_pipeline import writing_templates as templates
        case = self.scene_fixture()
        case.write(templates.FORECASTS, {"predictions":case.materials["predictions"]})
        answer = coach.scene_materials(case.repo, case.state, scene="health", prediction="P01")
        self.assertEqual(answer["aspect_source"]["status"], "unavailable")
        self.assertEqual(answer["aspect_source"]["image_status"], "unverified")
        self.assertNotIn("revision", answer["aspect_source"])
        self.assertEqual(answer["writing_habits"]["items"][0]["expression"], case.choice["expression"])

    def test_guided_question_alone_does_not_confirm_offscreen_feedback(self):
        case = self.guided()
        feedback = self.scaffold(case)
        q = points.current_question(case.current()["micro"]["guided"])
        case.post("question_seen", question_id=q["id"], question_sha256=text_sha256(q["text"]))
        question_only = points.state_view(case.current())
        self.assertEqual(question_only["question"]["status"], "sent")
        self.assertFalse(question_only["feedback_seen"])
        self.assertEqual(question_only["outbound_id"], feedback["id"])
        case.post("feedback_seen", feedback_id=feedback["id"])
        self.assertTrue(points.state_view(case.current())["feedback_seen"])
