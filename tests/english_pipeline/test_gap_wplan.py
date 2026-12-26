"""Read-only essay planning against isolated schedules and draft receipts."""
from argparse import Namespace
from contextlib import closing
import sqlite3
from uuid import uuid4
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json

from english_pipeline import writing_materials as materials, writing_plan as plan
from english_pipeline.errors import ValidationError
from english_pipeline import writing_sessions as sessions
from english_pipeline.util import atomic_write_json, object_sha256, load_json, text_sha256, file_sha256
from english_pipeline import exam_lexicon, writing_sources
from english_pipeline.evening_feedback import writing_prompt
from scripts import english_writing as cli


DAY = "2026-12-02"


class Fixtures(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.course = self.repo / materials.COURSE
        self.course.mkdir(parents=True)

    def pair(self, day, paper, parts=""):
        tasks = plan.essay_parts(paper)
        path = sessions.essay_pair_path(self.repo, day, tasks)
        opened, submissions = {}, {}
        for task in tasks:
            part = task["part"]
            question = f'EI-{task["year"]}-{part}'
            opened[part] = dict(question_id=question, at=day + "T09:00:00+08:00",
                                prompt_sha256=object_sha256(question))
            if part in parts:
                prompt = writing_prompt(self.repo, task["year"], part, "I")
                if prompt.get("image"):
                    prompt = {**prompt, "image_sha256":file_sha256(Path(prompt["image"]))}
                opened[part]["prompt_sha256"] = object_sha256(prompt)
                row = self.messages[question]
                ref = dict(**opened[part], session=self.session, message_id=row["message_id"],
                           original_sha256=writing_sources.digest_message(row), offset=0, length=len(row["content"]),
                           draft_sha256=text_sha256(row["content"]), complete=True, hint_dependence="none")
                submissions[part] = {**ref, "receipt_sha256":object_sha256([day, part, ref])}
        atomic_write_json(path, dict(opened=opened, submissions=submissions))
        return path


class PlanTests(Fixtures):
    def setUp(self):
        super().setUp()
        self.row = dict(day=1, date=DAY, writing=dict(mode="practice", year=2025),
                        readings=[dict(year=2024, text=n, questions=5) for n in (1, 2)],
                        minor=dict(year=None, label="No specialty"))
        self.schedule = dict(version="test", start=DAY, end=DAY, days=[self.row], lessons={})

    def today(self):
        atomic_write_json(self.repo / plan.PLAN, self.schedule)
        return plan.current_plan(self.repo, DAY)

    def test_completed_essay_parts_and_course_bookmark(self):
        self.row["readings"] = []
        with patch("english_pipeline.writing_sessions.essay_submissions", create=True, return_value={"B": "receipt"}):
            self.assertEqual(self.today()["current_task"]["part"], "A")
        with patch("english_pipeline.writing_sessions.essay_submissions", create=True, return_value={"A": "r1", "B": "r2"}):
            self.assertIsNone(self.today()["current_task"])
        self.schedule["lessons"] = {"B1": dict(playlist="大作文", number=1, title="Intro", duration_seconds=260)}
        self.row["writing"] = dict(mode="course", lessons=["B1"], duration_seconds=260)
        bookmark = dict(unit="B1", state="paused", position=81, message_id="m", observed_at=DAY + "T12:00:00+08:00")
        atomic_write_json(self.repo / plan.BOOKMARKS, {"observations": [bookmark]})
        self.assertEqual(self.today()["current_task"]["position"], 81)

    def test_terminal_calendar_row_needs_no_paper_year_or_custom_label(self):
        self.row["writing"] = dict(mode="complete", minutes=[0, 0])
        state = self.today()
        self.assertEqual(state["status"], "post_course_complete")
        self.assertEqual(state["essay_status"], "schedule_exhausted")
        self.assertEqual(state["practice_parts"], [])
        self.assertEqual(state["current_task"]["kind"], "reading")
        self.assertTrue(state["writing_label"])

    def test_recent_daily_questions_only(self):
        for year in [2019, 2027, True, "2025"]:
            self.row["writing"] = dict(mode="practice", year=year)
            with self.assertRaises(ValidationError):
                self.today()
        self.row["writing"] = dict(mode="rewrite", tasks=[
            dict(year=y, part=p, genre="form", activity="write") for y, p in [(2020, "B"), (2026, "A")]])
        self.assertEqual(self.today()["practice_parts"], ["B", "A"])
        self.row["writing"]["tasks"][1]["year"] = 2018
        with self.assertRaises(ValidationError):
            self.today()

    def test_post_course_end_never_repeats_or_invents_a_paper(self):
        self.schedule.update(revision_basis=dict(essay_start_rule="after_course"),
                             post_course_essays=[dict(mode="practice", year=2025, minutes=[45,55])])
        self.row.update(reading_minutes=[60,90], specialty_minutes=[0,0])
        atomic_write_json(self.repo/plan.BOOKMARKS, {"first_essay_day":"2026-12-01"})
        state = self.today()
        self.assertEqual(state["status"], "post_course_complete")
        self.assertTrue(state["essay_schedule_exhausted"])
        self.assertEqual(state["essay_status"], "schedule_exhausted")
        self.assertEqual(state["practice_parts"], [])
        self.assertEqual(state["current_task"]["reference_id"], "EXAM-READING-2024-T1")
        self.assertEqual(state["remaining_counts"]["writing"], 0)
        with patch("english_pipeline.writing_sessions.essay_submissions", return_value={"B":{}}):
            partial = self.today()
        self.assertEqual(partial["writing_date"], "2026-12-01")
        self.assertEqual(partial["pending_parts"], ["A"])
        with patch("english_pipeline.writing_sessions.essay_submissions", return_value={"B":{}, "A":{}}):
            self.assertEqual(self.today()["essay_status"], "complete")
        atomic_write_json(self.repo/plan.BOOKMARKS, {"first_essay_day":DAY})
        state = self.today()
        self.assertEqual(state["status"], "planned")
        self.assertEqual(state["writing"]["year"], 2025)

    def recent_schedule(self, first):
        self.row.update(readings=[], reading_minutes=[0,0], specialty_minutes=[0,0])
        self.schedule.update(revision_basis=dict(essay_start_rule="after_course"),
                             post_course_essays=[dict(mode="practice",year=y,minutes=[45,55])
                                                 for y in range(2026,2022,-1)])
        atomic_write_json(self.repo / plan.BOOKMARKS, {"first_essay_day":first})

    def test_overdue_pair_is_identical_in_calendar_and_essay_entry(self):
        for first, scheduled_year in [("2026-12-01", 2025), ("2026-11-28", None)]:
            with self.subTest(first=first):
                self.recent_schedule(first)
                self.pair(first, self.schedule["post_course_essays"][0])
                state = self.today()
                self.assertEqual(state["status"], "planned")
                self.assertEqual(state["date"], DAY)
                self.assertEqual(state["writing_date"], first)
                self.assertEqual(state["essay_schedule_exhausted"], scheduled_year is None)
                self.assertEqual((state["scheduled_writing"] or {}).get("year"), scheduled_year)
                self.assertEqual(state["essay_status"], "pending")
                self.assertEqual(state["pending_parts"], ["B","A"])
                self.assertEqual(state["current_task"], dict(kind="writing",year=2026,part="B"))
                self.assertEqual(state["minutes"], [45,55])
                self.assertEqual(state["scheduled_minutes"], [0,0] if scheduled_year is None else [45,55])
                self.assertEqual(plan.due_essays(self.repo,state), (first, state["writing"]))
                self.assertEqual(state, self.today())
                stale = {**state,"status":"post_course_complete","writing":{"mode":"complete"}}
                self.assertEqual(plan.due_essays(self.repo,stale)[1]["year"], 2026)

    def test_short_explicit_sequence_keeps_only_its_scheduled_pairs(self):
        self.recent_schedule("2026-11-28")
        self.schedule["post_course_essays"] = [
            dict(mode="practice",year=y,minutes=[40,50]) for y in (2024, 2023)]
        self.pair("2026-11-28", self.schedule["post_course_essays"][0])
        state = self.today()
        self.assertEqual(state["writing_date"], "2026-11-28")
        self.assertEqual(state["current_task"]["year"], 2024)
        self.assertEqual(state["minutes"], [40,50])
        with patch("english_pipeline.writing_sessions.essay_submissions", return_value={"B":{}}):
            day, writing, tasks, status = plan.due_essay_progress(self.repo, state)
            self.assertEqual((day,writing["year"],status), ("2026-11-28",2024,"pending"))
            self.assertEqual([t["part"] for t in tasks], ["A"])
        with patch("english_pipeline.writing_sessions.essay_submissions", return_value={"B":{}, "A":{}}):
            state = self.today()
        self.assertEqual(state["essay_status"], "complete")
        self.assertIsNone(state["current_task"])

    def test_old_pair_uses_original_day_and_only_actual_submissions(self):
        self.recent_schedule("2026-11-28")
        evidence = {}
        def submitted(repo, day, tasks):
            return evidence.get((day, tasks[0]["year"]), {})
        with patch("english_pipeline.writing_sessions.essay_submissions", side_effect=submitted):
            for offset, day in enumerate(("2026-11-28","2026-11-29","2026-11-30","2026-12-01")):
                year = 2026 - offset
                evidence[day, year] = {"B":{}}
                state = self.today()
                self.assertEqual((state["writing_date"], state["current_task"]["year"]), (day,year))
                self.assertEqual(state["pending_parts"], ["A"])
                self.assertEqual(state["current_task"]["part"], "A")
                self.assertEqual(state["remaining_counts"]["writing"], 1)
                self.assertEqual(plan.due_essays(self.repo, state)[0], day)
                evidence[day, year]["A"] = {}
            state = self.today()
            self.assertEqual(state["status"], "post_course_complete")
            self.assertEqual(state["essay_status"], "complete")
            self.assertEqual(state["pending_parts"], [])
            self.assertIsNone(state["current_task"])
            self.assertEqual(state["remaining_counts"]["writing"], 0)
            self.assertNotIn("2022", json.dumps(state))
            self.row["readings"] = [dict(year=2024, text=1, questions=5)]
            state = self.today()
            self.assertEqual(state["current_task"]["kind"], "reading")
            with patch.object(plan, "current_plan", return_value=state):
                self.assertIn("Text 1", plan.screen_plan(self.repo)["goal"])

    def test_fixed_calendar_preserves_current_date_and_does_not_advance_future_pairs(self):
        self.recent_schedule("2026-12-01")
        self.pair("2026-12-01", self.schedule["post_course_essays"][0])
        self.schedule["revision_basis"]["essay_start_rule"] = "fixed_date"
        self.schedule["days"] = [{**self.row, "date":f"2026-12-{i+1:02d}", "writing":w}
                                 for i,w in enumerate(self.schedule.pop("post_course_essays"))]
        self.assertEqual(self.today()["writing_date"], "2026-12-01")
        with patch("english_pipeline.writing_sessions.essay_submissions", return_value={"A":{},"B":{}}) as records:
            state = self.today()
            self.assertEqual([call.args[1] for call in records.call_args_list], ["2026-12-01", DAY])
            self.assertEqual(state["essay_status"], "complete")
            self.assertEqual(state["pending_parts"], [])
            self.assertIsNone(state["current_task"])

    def test_mixed_makeup_is_only_used_when_scheduled_after_verified_pairs(self):
        self.recent_schedule("2026-11-28")
        makeup = dict(mode="rewrite", minutes=[45,55],
                      tasks=[dict(part=p, year=y)
                             for p,y in [("A",2021),("B",2022)]])
        self.schedule["post_course_essays"].append(makeup)
        def submitted(repo, day, tasks):
            return {"A":{}, "B":{}} if day < DAY else {}
        with patch("english_pipeline.writing_sessions.essay_submissions", side_effect=submitted):
            state = self.today()
        self.assertEqual(state["current_task"], dict(kind="writing", part="B", year=2022))
        self.assertEqual(state["pending_parts"], ["B","A"])
        self.assertEqual(state["writing_date"], DAY)
        self.assertEqual(state["scheduled_writing"], makeup)


class ReceiptAgendaTests(Fixtures):
    """Read the exact pair format through both CLI commands, without a submission writer."""
    def setUp(self):
        super().setUp()
        self.papers = [dict(mode="practice", year=year, minutes=[45, 60]) for year in (2026, 2025, 2024, 2023)]
        self.data = dict(version="legacy", start="2026-11-28", end=DAY, lessons={},
                         revision_basis=dict(essay_start_rule="after_course"), post_course_essays=self.papers,
                         days=[dict(day=5, date=DAY, readings=[], reading_minutes=[0, 0], specialty_minutes=[0, 0],
                                    minor={"year":None, "label":"No specialty"},
                                    writing=dict(mode="course", lessons=[], minutes=[0, 0]))])
        self.first = "2026-12-01"
        atomic_write_json(self.repo / plan.PLAN, self.data)
        atomic_write_json(self.repo / plan.BOOKMARKS, {"first_essay_day":self.first})
        self.session = str(uuid4())
        home = self.repo / "codex"
        home.mkdir()
        self.log = home / "original.jsonl"
        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID=self.session, CODEX_HOME=str(home)))
        self.enterContext(patch.object(writing_sources, "T3_DATA", self.repo / "isolated-t3"))
        with closing(sqlite3.connect(home / "state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id text primary key, rollout_path text)")
            db.execute("INSERT INTO threads VALUES(?,?)", (self.session, str(self.log)))
        rows = [dict(type="session_meta", payload={"id":self.session})]
        questions = []
        (self.course / "questions").mkdir()
        index = self.repo / exam_lexicon.LEXICON_DB
        index.parent.mkdir(parents=True)
        with closing(sqlite3.connect(index)) as db, db:
            db.execute("CREATE TABLE meta(name text, value text)")
            db.execute("INSERT INTO meta VALUES('schema',?)", (json.dumps(exam_lexicon.SCHEMA),))
            db.execute("CREATE TABLE units(id text, paper_id text, kind text, text text)")
            for paper in self.papers:
                year = paper["year"]
                db.execute("INSERT INTO units VALUES(?,?,?,?)",
                           (f"{year}-part-a-letter", f"{year}-I", "writing_prompt", f"Write a letter for {year}."))
                image = self.course / f"questions/{year}.png"
                image.write_bytes(f"synthetic question {year}".encode())
                questions.append(dict(year=year, exam="I", part="B", id=f"EI-{year}-B",
                                      image=f"questions/{year}.png", source_pdf_page=1))
                for part in "BA":
                    ident = f"EI-{year}-{part}"
                    text = f"This is the learner’s own response for {year} Part {part}."
                    rows.append(dict(type="response_item", timestamp=DAY+"T12:00:00+08:00",
                                     payload=dict(type="message", role="user", id=ident,
                                                  content=[dict(type="input_text", text=text)])))
        (self.course / "questions.json").write_text(json.dumps(questions))
        self.log.write_text("".join(json.dumps(row) + "\n" for row in rows))
        transcript = writing_sources.read_source(self.session)
        self.messages = sessions.row_by_id(transcript)
        folder = sessions.directory(self.repo / "intake", transcript)
        self.book_path = folder / "session.json"
        book = sessions.read_book(folder, transcript)
        for mid in self.messages:
            unit = sessions.durable_unit(transcript, mid, mid, "Original exam question", {"question_id": mid})
            unit["stop"] = mid
            book["units"].append(unit)
        scope = sessions.scope_rows(book, transcript)
        book["annotations"] = {mid:sessions.staged(scope, self.messages, "first_draft", mid)
                               for mid in self.messages}
        sessions.persist(folder, book)
        self.enterContext(patch.object(cli, "REPO", self.repo))
        self.enterContext(patch.object(cli, "RUNTIME", self.repo / ".writing-reader"))
        native = plan.current_plan
        self.enterContext(patch.object(plan, "current_plan", side_effect=lambda repo, day=None: native(repo, day or DAY)))
        self.context = self.enterContext(patch("english_pipeline.writing_workflow.active_context", return_value={}))
        self.prompt = self.enterContext(patch("english_pipeline.evening_feedback.writing_prompt", wraps=writing_prompt))

    def today(self):
        return cli.run(Namespace(action="today", date=DAY))

    def start(self, part=None):
        return cli.run(Namespace(action="start-today", synthetic=False, part=part))

    def files(self):
        return {p.relative_to(self.repo):p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}

    def test_legacy_calendar_does_not_rewind_or_invent_completion_without_receipts(self):
        before = self.files()
        self.assertEqual(self.today()["writing_date"], DAY)
        self.assertEqual(self.start()["current_prompt"]["question_id"], "EI-2025-B")
        self.assertEqual(self.files(), before)
        self.assertFalse((self.repo / ".writing-reader").exists())
        atomic_write_json(self.repo / plan.BOOKMARKS, {"first_essay_day":"2026-11-28"})
        self.prompt.reset_mock()
        self.assertEqual(self.today()["essay_status"], "schedule_exhausted")
        self.assertEqual(self.start()["status"], "post_course_complete")
        self.prompt.assert_not_called()

    def test_opening_is_not_submission_and_receipts_never_escape_the_cli(self):
        self.pair(self.first, self.papers[0])
        self.assertEqual(self.today()["pending_parts"], ["B", "A"])
        self.assertEqual(self.start()["current_prompt"]["question_id"], "EI-2026-B")
        self.pair(self.first, self.papers[0], "B")
        before = self.files()
        state, offered = self.today(), self.start()
        self.assertEqual((state["writing_date"], state["pending_parts"]), (self.first, ["A"]))
        self.assertEqual(offered["current_prompt"]["question_id"], "EI-2026-A")
        self.assertEqual(offered["assessment"], dict(date=self.first, missing_parts=["A"], feedback_allowed=False))
        self.assertEqual(self.context.call_args.kwargs["phase"], "open_assessment")
        self.assertEqual(self.files(), before)
        self.assertNotIn("own response", json.dumps([state, offered]))
        with patch.object(plan, "current_plan", return_value=state):
            cards = plan.screen_plan(self.repo)["cards"]
        self.assertEqual(next(c for c in cards if c["id"] == "plan-essays")["title"], "小作文")

    def test_recheck_skips_concurrently_submitted_part_and_keeps_explicit_review(self):
        self.pair(self.first, self.papers[0], "BA")
        stale = self.today()
        self.pair(DAY, self.papers[1], "B")
        with patch.object(plan, "current_plan", return_value=stale):
            self.assertEqual(self.start()["current_prompt"]["question_id"], "EI-2025-A")
        self.pair(DAY, self.papers[1], "BA")
        self.prompt.reset_mock()
        before = self.files()
        with patch.object(plan, "current_plan", return_value=stale):
            result = self.start()
        self.assertEqual(result["status"], "drafts_submitted")
        self.assertFalse(result["assessment"]["feedback_allowed"])
        self.assertNotIn("current_prompt", result)
        self.assertEqual(self.start("B")["current_prompt"]["question_id"], "EI-2025-B")
        self.assertEqual(self.files(), before)

    def test_bad_receipt_stops_before_any_prompt_or_record_change(self):
        for change in (dict(hint_dependence="guided"), dict(complete=False), dict(message_id=""),
                       dict(offset=-1), dict(prompt_sha256="0"*64), dict(original_sha256="")):
            path = self.pair(self.first, self.papers[0], "B")
            pair = load_json(path)
            ref = pair["submissions"]["B"]
            ref.pop("receipt_sha256")
            ref.update(change)
            ref["receipt_sha256"] = object_sha256([self.first, "B", ref])
            atomic_write_json(path, pair)
            before = self.files()
            with self.subTest(change=change):
                self.assert_unverified(self.start())
            self.assertEqual(self.files(), before)

    def test_two_parts_cannot_reuse_a_draft_or_overlapping_source(self):
        for field in ("draft_sha256", "original_sha256"):
            path = self.pair(self.first, self.papers[0], "BA")
            pair = load_json(path)
            ref = pair["submissions"]["A"]
            ref.pop("receipt_sha256")
            ref[field] = pair["submissions"]["B"][field]
            ref["receipt_sha256"] = object_sha256([self.first, "A", ref])
            atomic_write_json(path, pair)
            with self.subTest(field=field):
                self.assert_unverified(self.today())

    def test_new_tracker_can_start_in_the_middle_of_a_legacy_calendar(self):
        self.pair(DAY, self.papers[1], "B")
        self.assertEqual(self.start()["current_prompt"]["question_id"], "EI-2025-A")
        self.assertEqual(self.today()["pending_parts"], ["A"])
        self.assertEqual(self.today()["writing_date"], DAY)

    def assert_unverified(self, result):
        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["essay_status"], "unverified")
        self.assertNotIn("current_prompt", result)
        self.assertNotIn("lesson_context", result)
        self.assertNotIn("assessment", result)

    def test_receipt_cannot_attest_to_empty_missing_or_wrong_year_originals(self):
        for defect in ("length", "question", "session", "message", "changed_text", "beyond_end", "draft_hash", "excerpt"):
            path = self.pair(DAY, self.papers[1], "BA")
            pair = load_json(path)
            for part, ref in pair["submissions"].items():
                ref.pop("receipt_sha256")
                if defect == "length":
                    ref["length"] = 0
                if defect == "excerpt":
                    offset = int(part == "B")
                    ref.update(offset=offset, length=1, draft_sha256=text_sha256(self.messages[ref["message_id"]]["content"][offset]))
                if defect == "question":
                    other = writing_prompt(self.repo, 2023, part, "I")
                    if other.get("image"):
                        other["image_sha256"] = file_sha256(Path(other["image"]))
                    for target in (ref, pair["opened"][part]):
                        target.update(question_id=other["question_id"], prompt_sha256=object_sha256(other))
                if defect == "session":
                    ref["session"] = str(uuid4())
                if defect == "message":
                    ref["message_id"] = "absent"
                if defect == "changed_text":
                    ref["original_sha256"] = text_sha256("invented original")
                if defect == "beyond_end":
                    ref["length"] += 1
                if defect == "draft_hash":
                    ref["draft_sha256"] = text_sha256("a different draft")
                ref["receipt_sha256"] = object_sha256([DAY, part, ref])
            atomic_write_json(path, pair)
            with self.subTest(defect=defect):
                self.assert_unverified(self.today())
                self.assert_unverified(self.start())

    def test_missing_original_or_changed_question_stays_pending_on_recheck(self):
        self.pair(DAY, self.papers[1], "BA")
        stale = self.today()
        self.assertEqual(stale["essay_status"], "complete")
        image = self.course / "questions/2025.png"
        before = image.read_bytes()
        image.write_bytes(b"changed source")
        self.assert_unverified(self.start())
        image.write_bytes(before)
        self.log.unlink()
        self.assert_unverified(self.today())
        with patch.object(plan, "current_plan", return_value=stale):
            self.assert_unverified(self.start())

    def test_legacy_essay_day_never_uses_teaching_context(self):
        del self.data["revision_basis"]
        self.data["days"][0]["writing"] = self.papers[0]
        atomic_write_json(self.repo / plan.PLAN, self.data)
        self.assertEqual(self.start()["answer_view"], "question_only")
        self.assertEqual(self.context.call_args.kwargs["phase"], "open_assessment")
        self.assertFalse(self.context.call_args.kwargs["sentence_practice"])

    def test_independent_writer_must_mark_the_same_message_as_a_first_draft_for_the_question(self):
        self.pair(DAY, self.papers[1], "BA")
        original = self.book_path.read_bytes()
        for defect in ("missing_stage", "different_stage", "other_question", "old_version", "missing_book"):
            self.book_path.write_bytes(original)
            book = load_json(self.book_path)
            mid = "EI-2025-B"
            if defect == "missing_stage":
                del book["annotations"][mid]
            if defect == "different_stage":
                book["annotations"][mid]["stage"] = "question"
            if defect == "old_version":
                book["annotations"][mid]["original_sha256"] = "0"*64
            if defect == "other_question":
                unit = next(u for u in book["units"] if u["start"] == mid)
                unit["task"]["origin"]["question_id"] = "EI-2024-B"
                unit["sha256"] = object_sha256(unit["task"])
            atomic_write_json(self.book_path, book)
            if defect == "missing_book":
                self.book_path.unlink()
            before = self.files()
            with self.subTest(defect=defect):
                self.assert_unverified(self.start())
                self.assert_unverified(self.today())
                self.assertEqual(self.files(), before)
