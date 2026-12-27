"""Synthetic schedules, versioned chart practice and original course bundles."""
from argparse import Namespace
from contextlib import closing
from uuid import uuid4
import sqlite3
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from base64 import b64decode
import json
import os

from english_pipeline import writing_charts as charts, writing_materials as materials, writing_plan as plan
from english_pipeline.errors import ValidationError
from english_pipeline.learning_state import append_learning_event, learning_events_path, serialize_learning_events
from english_pipeline.util import atomic_write_json, file_sha256, load_json, text_sha256
from english_pipeline.writing_themes import FORECASTS
from english_pipeline import exam_lexicon, writing_sources, writing_sessions as sessions
from english_pipeline.evening_feedback import writing_prompt
from english_pipeline.util import object_sha256
from scripts import english_writing as cli


DAY = "2026-12-02"
KEY = "SYN-WRITING-" + "a" * 24
PAGE_PNG = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAMAAAADCAIAAADZSiLoAAAAE0lEQVR4nGP8//8/AxgwQSgUFgBUJAMDB977AAAAAABJRU5ErkJggg==")
CROP_PNG = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAE0lEQVR4nGP8//8/AwMDEwMYAAAkBgMBXaJOiAAAAABJRU5ErkJggg==")


class Fixtures(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.root = self.repo / "runtime"
        self.course = self.repo / materials.COURSE
        self.course.mkdir(parents=True)

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value) if isinstance(value, bytes) else path.write_text(value, encoding="utf-8")
        return file_sha256(path)


    def pair(self, day, paper, parts=""):
        tasks = plan.essay_parts(paper)
        path = sessions.essay_pair_path(self.repo, day, tasks)
        opened, submissions = {}, {}
        for task in tasks:
            part = task["part"]
            question = f'EI-{task["year"]}-{part}'
            opened[part] = dict(question_id=question, at=day + "T09:00:00+08:00",
                                prompt_sha256=object_sha256(question))
            if hasattr(self, "messages"):
                prompt = writing_prompt(self.repo, task["year"], part, "I")
                if prompt.get("image"):
                    prompt = {**prompt, "image_sha256":file_sha256(Path(prompt["image"]))}
                opened[part]["prompt_sha256"] = object_sha256(prompt)
            if part in parts:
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
        self.events = []
        self.row = dict(day=1, date=DAY, writing=dict(mode="practice", year=2025),
                        readings=[dict(year=2024, text=n, questions=5) for n in (1, 2)],
                        minor=dict(year=None, label="No specialty"))
        self.schedule = dict(version="test", start=DAY, end=DAY, days=[self.row], lessons={})

    def today(self):
        atomic_write_json(self.repo / plan.PLAN, self.schedule)
        return plan.current_plan(self.repo, DAY)

    def test_today_deduplicates_only_the_identical_bound_direction(self):
        first = {"review_key":"a"*64,"readback_sha256":"b"*64}
        other = dict(first, review_key="c"*64)
        self.row["language_reviews"] = [first,first,other]
        self.assertEqual(self.today()["language_reviews"],[first,other])
        self.assertEqual(self.row["language_reviews"],[first,first,other])
        for invalid in ([first,dict(first,readback_sha256="e"*64)], [dict(first,raw="private")],
                        [dict(first,review_key="not a key")], ["a"], None):
            self.row["language_reviews"] = invalid
            with self.subTest(value=invalid), self.assertRaises(ValidationError):
                self.today()

    def answer(self, source, number, minute, *, day=DAY, kind="answer", response="A"):
        timestamp = f"{day}T09:{minute:02}:00+08:00"
        entry = dict(event_key=f"ev{len(self.events)}", origin="daily", kind=kind, task_id=None,
                     source_commit=None, source_id=source, unit_id=f"Q{number}", observed_at=timestamp,
                     bank_ids=[], sentence_pattern_ids=[], concept_ids=[], outcome="unresolved",
                     hint_dependence="not_observed", reasoning_status="not_observed", user_response=response,
                     reasoning="", correction="NEVER PROJECT FEEDBACK")
        append_learning_event(self.events, entry, [], visibility="protected")
        path = learning_events_path(self.repo)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(serialize_learning_events(self.events))

    def test_daily_order_distinct_questions_and_replay(self):
        first, second = "EXAM-READING-2024-T1", "EXAM-READING-2024-T2"
        for n in range(21, 25):
            self.answer(first, n, n)
        self.answer(first, 21, 25)
        self.answer(first, 25, 25, day="2026-12-01")
        self.answer(first, 25, 25, kind="review")
        self.answer("EXAM-READING-2023-T1", 25, 25)
        current = self.today()
        self.assertEqual(current["current_task"]["reference_id"], first)
        self.assertEqual(current["current_task"]["questions"], [25])
        self.assertEqual(current["remaining_counts"]["reading_questions"], 6)
        self.assertFalse(current["current_task"]["question_permissions"])
        self.answer(first, 25, 25)
        self.assertEqual(self.today()["current_task"]["reference_id"], second)
        for n in range(26, 31):
            self.answer(second, n, n)
        last = self.today()
        self.assertEqual(last["current_task"]["kind"], "writing")
        self.assertEqual(last["current_task"]["part"], "B")
        self.assertEqual(last["remaining_counts"]["readings"], 0)
        self.assertEqual(last["reading_question_count"], 10)
        self.assertNotIn("NEVER PROJECT", json.dumps(last))
        self.assertEqual(last, self.today())

    def test_early_other_passage_and_nonfive_are_not_completion(self):
        for n in range(26, 31):
            self.answer("EXAM-READING-2024-T2", n, 1)
        for n in range(21, 26):
            self.answer("EXAM-READING-2024-T1", n, 2)
        item = self.today()["current_task"]
        self.assertEqual(item["reference_id"], "EXAM-READING-2024-T2")
        self.assertEqual(item["order_conflict"], list(range(26, 31)))
        for bad in [4, 6, True]:
            self.row["readings"][0]["questions"] = bad
            with self.assertRaises(ValidationError):
                self.today()
        self.row["readings"] = [self.row["readings"][1]] * 2
        with self.assertRaises(ValidationError):
            self.today()

    def test_native_article_grant_is_exact_and_revocable(self):
        from english_pipeline import article_demo as demo, article_workspace as ws, reading_preparation as reading
        self.root = self.repo / "synthetic"
        self.repo = self.root / "repo"
        demo.build_material(self.repo)
        path = self.repo / "raw/articles/exam-reading-corpus/2098/text-1.json"
        record = load_json(path)
        record["questions"] = [{**record["questions"][0], "number":n} for n in range(21,26)]
        atomic_write_json(path, record)
        for relative, content in reading.expected_files(self.repo).items():
            atomic_write_json(self.repo / reading.DEFAULT_OUTPUT / relative, content)
        self.row["readings"] = [dict(year=2098, text=1, questions=5)]
        choice, grant = ("user", "choice", "A"), ("user", "grant", demo.KEY + " Q21 给我答案和解析")
        stamp = datetime.fromisoformat(DAY + "T08:00:00+08:00").timestamp()
        with patch.object(ws, "RUNTIME", self.root), patch.object(ws.time, "time", return_value=stamp), \
             patch.dict(os.environ, {"CODEX_THREAD_ID":demo.SESSION}):
            opened = ws.apply(self.repo, self.root, demo.conversation(self.root, 0),
                              dict(entity_key=demo.KEY, operation="open", operation_id="open", active_unit_id="Q21"))
            def change(prev, messages, **fields):
                args = dict(entity_key=demo.KEY, operation="patch", operation_id=messages[-1][1],
                            expected_revision=prev["revision"], changes=[dict(unit="Q21", **fields)], **ws.scope(prev))
                return ws.apply(self.repo, self.root, demo.conversation(self.root, 0, messages), args)
            self.assertEqual(self.today()["remaining_counts"]["reading_questions"], 5)
            responded = change(opened, [choice], role="question_attempt", evidence=dict(message_id="choice", quote="A"))
            self.assertFalse(self.today()["current_task"]["question_permissions"])
            released = change(responded, [choice, grant], role="question_request", permission="review",
                              evidence=dict(message_id="grant", quote=grant[2]), unlocked_question=demo.KEY + "/Q21")
            state = self.today()
            self.assertEqual(state["current_task"]["questions"], [22,23,24,25])
            self.assertEqual(state["current_task"]["question_permissions"], {"Q21":"review"})
            self.assertNotIn("PRIVATE", json.dumps(state))
            with patch.dict(os.environ, {"CODEX_THREAD_ID":"another-session"}):
                self.assertFalse(self.today()["current_task"]["question_permissions"])
                self.assertEqual(self.today()["remaining_counts"]["reading_questions"], 4)
            change(released, [choice, grant, ("user", "protect", "Protect")], role="protect")
            self.assertEqual(self.today()["remaining_counts"]["reading_questions"], 5)
            self.assertFalse(self.today()["current_task"]["question_permissions"])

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

    def test_no_essay_date_is_inferred_from_a_preview(self):
        self.row.update(readings=[], reading_minutes=[0,0], specialty_minutes=[0,0])
        self.schedule.update(revision_basis=dict(essay_start_rule="after_course"),
                             post_course_essays=[dict(mode="practice",year=y,minutes=[45,55])
                                                 for y in range(2026,2022,-1)])
        self.assertIsNone(self.today()["practice_starts"])
        self.assertFalse((self.repo / plan.BOOKMARKS).exists())
        plan.record_essay_open(self.repo, DAY)
        plan.record_essay_open(self.repo, "2026-12-03")
        self.assertEqual(self.today()["practice_starts"], DAY)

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

    def specialty(self, section="T", questions=None, sequence=None):
        self.row["readings"] = []
        self.row["first_task"] = "minor"
        numbers = questions if questions is not None else [46, 48]
        part = dict(T="section2-part-c", N="section2-part-b", C="section1")[section]
        self.row["minor"] = dict(year=2026, section=section, questions=numbers, label="Tasks")
        self.pdf = self.repo / "sheet.pdf"
        self.html = self.repo / "sheet.html"
        evidence = self.write(self.pdf, "original PDF bytes")
        body = "".join(f'<p data-question="{n}"><span data-role="context">Context {n}.</span>'
                       f'<u>Prompt {n}.</u><span class="answer">PRIVATE {n}</span></p>' for n in range(1, 51))
        raw = (f'<section id="{part}"><div data-role="directions">Original directions</div>{body}'
               '<p>NO UNBOUND TEXT</p><script>PRIVATE</script></section><section>OTHER SECTION</section>')
        self.original = dict(pdf=self.pdf.name, sha256=evidence, verified_heading_pages={part: 4},
                             native_html=self.html.name, native_html_sha256=self.write(self.html, raw),
                             section_urls={part:"file:///whole-paper#"+part})
        self.schedule["original_papers"] = {"2026": self.original}
        if sequence:
            self.row["method_video"] = dict(key="m", start_seconds=7, end_seconds=77, sequence=sequence)
            self.schedule["method_videos"] = {"m": dict(label="Clip", up="Tutor", url="https://example.invalid/clip",
                    date_published="2026-06-10", lesson_paper_year=2025, duration_seconds=100)}

    def test_question_scope_and_hashes(self):
        self.specialty()
        result = self.today()
        source = result["exercise_source"]
        self.assertEqual(source["questions"], [46, 48])
        self.assertEqual(source["physical_page"], 4)
        self.assertEqual(source["question_view"][1]["underlined"], "Prompt 46.")
        text = json.dumps(source)
        for expected in ("Context 46", "Prompt 48", "Original directions"):
            self.assertIn(expected, text)
        for forbidden in ("PRIVATE", "Prompt 47", "Prompt 49", "NO UNBOUND", "OTHER SECTION", "whole-paper", "sheet.html", "sheet.pdf"):
            self.assertNotIn(forbidden, text)
        for path in [self.pdf, self.html]:
            raw = path.read_bytes()
            path.write_bytes(raw+b"changed")
            with self.assertRaises(ValidationError):
                self.today()
            path.write_bytes(raw)
        self.original["native_html_sha256"] = self.write(self.html, '<section id="section2-part-c"><p>No boundaries</p></section>')
        source = self.today()["exercise_source"]
        self.assertEqual(source["projection_status"], "unavailable")
        self.assertNotIn("No boundaries", json.dumps(source))

    def test_specialty_number_domains(self):
        for part, minimum, maximum in [("C", 1, 20), ("N", 41, 45), ("T", 46, 50)]:
            wanted = list(range(minimum, maximum+1))
            self.specialty(part, wanted)
            self.assertEqual(self.today()["exercise_source"]["questions"], wanted)
            for bad in [[minimum-1], [maximum+1], [minimum, minimum], [True], [], wanted[::-1]]:
                self.row["minor"]["questions"] = bad
                with self.subTest(part=part,bad=bad), self.assertRaises(ValidationError):
                    self.today()
            self.row["minor"]["questions"] = wanted
            self.row["minor"]["year"] = 2022
            with self.assertRaises(ValidationError):
                self.today()

    def test_incomplete_duplicate_unscoped_or_answer_bearing_sections_stay_closed(self):
        self.specialty(questions=[46])
        for body in ('<p data-question="47">wrong</p>', '<p data-question="46"><u>Answer: A</u></p>',
                     '<p data-question="46">Missing underline.</p>',
                     '<p data-question="46">one</p><p data-question="46">two</p>',
                     '<p data-question="46"><img src="other.png">unverified illustration</p>',
                     '<p data-question="46">incomplete<p>'):
            raw = '<section id="section2-part-c">' + body + '</section>'
            self.original["native_html_sha256"] = self.write(self.html, raw)
            with self.subTest(body=body):
                val = self.today()["exercise_source"]
                self.assertEqual(val["projection_status"], "unavailable")
                self.assertNotIn("question_view", val)

    def test_only_bound_question_images_are_projected(self):
        self.specialty(questions=[46])
        import base64
        image = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        picture = self.repo / "data.png"
        picture.write_bytes(base64.b64decode(image))
        raw = ('<section id="section2-part-c"><p data-question="46"><u>Learn.</u>'
               f'<img src="data.png" data-sha256="{file_sha256(picture)}"></p>'
               '<p data-question="47"><img src="unreleased.png"></p></section>')
        self.original["native_html_sha256"] = self.write(self.html, raw)
        source = self.today()["exercise_source"]
        self.assertEqual(source["question_view"][0]["images"], ["data:image/png;base64," + image])
        picture.write_bytes(b"changed")
        self.assertEqual(self.today()["exercise_source"]["projection_status"], "unavailable")

    def test_section_identifies_same_paper_and_hides_answer_attributes(self):
        self.specialty(questions=[46])
        raw = ('<section id="section2-part-c" data-paper-id="2026-I"><p data-question="46"><u>Task.</u>'
               '<span data-answer="true">SECRET</span><em style="display:none">Hidden</em>'
               '<span data-role="translation">Model translation.</span></p></section>')
        self.original["native_html_sha256"] = self.write(self.html, raw)
        self.assertEqual(self.today()["exercise_source"]["question_view"][0]["text"], "Task.")
        self.original["native_html_sha256"] = self.write(self.html, raw.replace("2026-I","2025-I"))
        self.assertEqual(self.today()["exercise_source"]["projection_status"], "unavailable")

    def test_screen_plan_hides_same_paper_review_until_complete(self):
        self.specialty(sequence="after")
        self.schedule["method_videos"]["m"]["lesson_paper_year"] = 2026
        self.answer("2026-I", 46, 1)
        self.assertNotIn("url", self.today()["today_method"])
        self.answer("2026-I", 48, 2)
        self.assertIn("url", self.today()["today_method"])
        self.schedule["days"][0]["method_video"]["sequence"] = "unknown"
        with self.assertRaises(ValidationError):
            self.today()

    def test_method_sequence_and_screen_years(self):
        self.specialty(sequence="after")
        self.answer("2026-I", 46, 1)
        self.answer("2025-I", 48, 2)
        self.answer("2026-I", 48, 2, kind="correction")
        state = self.today()
        self.assertNotIn("url", state["today_method"])
        self.assertEqual(state["current_task"]["questions"], [48])
        self.assertNotIn("Prompt 46", json.dumps(state["exercise_source"]))
        with patch.object(plan, "current_plan", return_value=state):
            card = plan.screen_plan(self.repo)["cards"][-1]
        self.assertNotIn("href", card)
        for value in ("2026-06-10", "示范卷 2025", "训练卷 2026"):
            self.assertIn(value, card["body"])
        self.answer("2026-I", 48, 3, response="A translation")
        ready = self.today()
        self.assertEqual(ready["first_task"], "method")
        self.assertEqual(ready["today_method"]["url"], "https://example.invalid/clip?t=7")
        self.assertEqual(ready["remaining_counts"]["specialty_questions"], 0)
        with patch.object(plan, "current_plan", return_value=ready):
            self.assertIn("href", plan.screen_plan(self.repo)["cards"][-1])

    def test_method_first_and_actual_bookmark_only(self):
        self.specialty(sequence="before")
        current = self.today()
        self.assertEqual(current["current_task"]["kind"], "method")
        self.assertNotIn("Prompt 46", json.dumps(current))
        from english_pipeline import expression_receipts
        message = dict(message_id="report", content="I finished this lesson.", created_at=DAY+"T08:00:00+08:00")
        with patch.object(expression_receipts, "live_session", return_value="syn"), \
             patch.object(expression_receipts, "Conversation") as conversation, \
             patch.object(expression_receipts, "event_ref", return_value={"message_id":"report"}):
            conversation.return_value.current_user.return_value = message
            self.assertEqual(plan.record_bookmark(self.repo, "method:m", "watched", message["content"])["formal_write_count"], 0)
            plan.record_bookmark(self.repo, "method:m", "watched", message["content"])
        self.assertEqual(self.today()["current_task"]["kind"], "minor")
        self.assertEqual(len(load_json(self.repo / plan.BOOKMARKS)["method_observations"]), 1)


    def test_before_method_requires_bound_observation_and_preserves_pause(self):
        self.specialty(sequence="before")
        watched = dict(unit="method:m", state="watched", session_id="test", message_id="report",
                       quote="Finished this clip.", observed_at=DAY+"T08:00:00+08:00")
        for unconfirmed in ([], [{"unit":"method:m","state":"watched"}], [dict(watched, message_id="")],
                            [dict(watched, unit="method:other")], [dict(watched, observed_at="2026-12-01T08:00:00+08:00")]):
            atomic_write_json(self.repo / plan.BOOKMARKS, {"method_observations":unconfirmed})
            current = self.today()
            self.assertEqual(current["first_task"], "method")
            self.assertEqual(current["today_method"]["watch_status"], "unconfirmed")
            self.assertIsNone(current["today_method"]["watched"])
            self.assertNotIn("question_view", current["exercise_source"])
        paused = dict(watched, state="paused", position=53, quote="Paused at 53 seconds.")
        atomic_write_json(self.repo / plan.BOOKMARKS, {"method_observations":[paused]})
        current = self.today()
        self.assertEqual(current["current_task"]["position"], 53)
        self.assertEqual(current["today_method"]["start_seconds"], 7)
        self.assertEqual(current["today_method"]["url"], "https://example.invalid/clip?t=53")
        atomic_write_json(self.repo / plan.BOOKMARKS, {"method_observations":[watched]})
        before = (self.repo / plan.BOOKMARKS).read_bytes()
        current = self.today()
        self.assertEqual(current["first_task"], "minor")
        self.assertEqual(current["exercise_source"]["projection_status"], "ready")
        self.assertNotIn(watched["quote"], json.dumps(current))
        self.assertEqual((self.repo / plan.BOOKMARKS).read_bytes(), before)

    def test_prior_clip_only_carries_over_when_explicitly_requested(self):
        self.specialty(sequence="before")
        self.row["method_video"]["if_unfinished_since"] = "2026-12-01"
        report = dict(unit="method:m", state="watched", session_id="fixture", message_id="m1",
                      quote="I finished yesterday.", observed_at="2026-12-01T08:00:00+08:00")
        atomic_write_json(self.repo / plan.BOOKMARKS, {"method_observations":[report]})
        self.assertEqual(self.today()["first_task"], "minor")

    def test_unconfirmed_after_scope_never_gives_a_link_or_completion(self):
        self.specialty(sequence="after")
        self.row.update(minor=dict(year=None,label="Pending classification"), writing=dict(mode="complete"))
        current = self.today()
        self.assertEqual(current["current_task"]["status"], "awaiting_question_scope")
        self.assertNotIn("url", current["today_method"])
        with patch.object(plan, "current_plan", return_value=current):
            self.assertNotIn("href", plan.screen_plan(self.repo)["cards"][-1])

    def test_inactive_material_does_not_block_the_chosen_reading_or_expose_the_paper(self):
        self.specialty()
        self.row.update(first_task="reading", readings=[dict(year=2024, text=1, questions=5)])
        self.html.write_text("changed source")
        current = self.today()
        self.assertEqual(current["current_task"]["kind"], "reading")
        self.assertEqual(current["exercise_source"]["projection_status"], "withheld")
        self.assertNotIn("question_view", current["exercise_source"])
        self.assertNotIn("sheet.html", json.dumps(current))

    def test_wrong_parent_paper_hidden_metadata_and_labelled_answers_are_not_released(self):
        self.specialty("N", [41])
        for body in ('<div data-paper-id="2025-I"><section id="section2-part-b"><p data-question="41">Task</p></section></div>',
                     '<section id="section2-part-b"><p data-question="41">Task. Answer: G</p></section>'):
            self.original["native_html_sha256"] = self.write(self.html,body)
            self.assertEqual(self.today()["exercise_source"]["projection_status"],"unavailable")
        body = ('<section id="section2-part-b"><p data-question="41">Task'
                '<span data-key="G">PRIVATE</span><span aria-hidden="TRUE">PRIVATE</span></p></section>')
        self.original["native_html_sha256"] = self.write(self.html,body)
        self.assertEqual(self.today()["exercise_source"]["question_view"][0]["text"], "Task")
        self.original["paper_id"]="2024-I"
        self.assertEqual(self.today()["exercise_source"]["projection_status"],"unavailable")


class ChartTests(Fixtures):
    def setUp(self):
        super().setUp()
        self.proto = "EII-2020-B"
        self.image = "questions/one.png"
        self.sha = self.write(self.course / self.image, PAGE_PNG)
        self.question = dict(id=self.proto, exam="II", year=2020, part="B", image=self.image, source_pdf_page=32)
        self.model = dict(form="饼图", image=self.image, sha256=self.sha, source_pdf_page=32)
        self.catalog()
        atomic_write_json(self.course / "chart-prototype-hashes.json", {self.proto: self.sha})
        self.target = dict(theme_items=[dict(id="L1", printed_form="private form", span="private term",
                                            source_sha256="7"*64, pdf_page=4)],
                           prediction_id="P1", vocabulary_check={"reference_en": "PRIVATE MODEL SENTENCE"})
        self.request = dict(prototype=self.proto, purpose="p1", theme="Museums",
                            panels=[dict(title="Visitors", unit="%", labels=["Adults","Others"],
                                         series=[dict(name="Visitors", values=[30,70])],
                                         denominator="All visitors", date="2025-05-01")])
        render = patch.object(charts, "graphic", return_value="<svg></svg>")
        render.start()
        self.addCleanup(render.stop)

    def catalog(self):
        self.write(self.course / "questions.json", json.dumps([self.question]))
        atomic_write_json(self.repo / FORECASTS, dict(exam_models={self.proto: self.model},
                    predictions=[dict(id="P1", title="Public venues")]))

    def prepare(self):
        return charts.prepare(self.repo, self.root, KEY, self.request, None, reading_target=self.target)

    def test_raw_figure_reuse_binds_terms_without_exposing_them(self):
        source = dict(source_id=self.proto, purpose="p1")
        chart = charts.prepare(self.repo, self.root, KEY, source, None, reading_target=self.target)
        self.assertNotIn("private", json.dumps(charts.chart_card(chart)).lower())
        self.assertNotIn("P1", charts.chart_card(chart)["body"])
        target = deepcopy(self.target)
        target["theme_items"][0]["pdf_page"] += 1
        with self.assertRaises(ValidationError):
            charts.prepare(self.repo, self.root, KEY, dict(reuse=chart["id"], purpose="p2"), chart, reading_target=target)

    def test_imitation_requires_bound_lesson_and_forecast_on_guided_route(self):
        for key in ["theme_items", "prediction_id"]:
            absent = deepcopy(self.target)
            del absent[key]
            with self.assertRaises(ValidationError):
                charts.prepare(self.repo, self.root, KEY, self.request, None, reading_target=absent)
        self.target["prediction_id"] = "not-registered"
        with self.assertRaises(ValidationError):
            self.prepare()
        self.assertFalse((self.root / "figures").exists())

    def test_static_period_and_public_chart_provenance(self):
        panel = self.request["panels"][0]
        for bad in [None, "2025-02-30", "not reported", "0000"]:
            panel["date"] = bad
            with self.subTest(date=bad), self.assertRaises(ValidationError):
                self.prepare()
        panel["date"] = "2025-05-01"
        chart = self.prepare()
        card = charts.chart_card(chart)
        self.assertTrue(all(s in card["body"] for s in ("L1", "P1", "Public venues", self.proto)))
        self.assertNotIn("private", json.dumps(card).lower())
        self.assertNotIn("private", json.dumps(chart).lower())
        body = (self.root / "figures" / (chart["figure"] + ".html")).read_text()
        self.assertTrue(all(s in body for s in ("2025-05-01", "All visitors", "%", "自拟练习数据")))
        del panel["date"]
        panel["title"] = "2024年博物馆访客"
        self.prepare()
        panel["title"] = "Undated"
        with self.assertRaises(ValidationError):
            self.prepare()
        dynamic = dict(title="Visitors", unit="people", labels=["2020","2021"],
                       series=[dict(name="Users", values=[1,2])])
        charts.validate(dynamic, "line")

    def test_reuse_preserves_chart_and_term_bindings(self):
        original = self.prepare()
        reuse = dict(reuse=original["id"], purpose="p2")
        def again(target, current=original):
            return charts.prepare(self.repo, self.root, KEY, reuse, current, reading_target=target)
        self.assertEqual(again(self.target), {**original, "purpose":"p2"})
        changed = deepcopy(self.target)
        changed["prediction_id"] = "other"
        with self.assertRaises(ValidationError):
            again(changed)
        for field in ("source_sha256", "span", "printed_form", "id", "pdf_page"):
            candidate = deepcopy(self.target)
            candidate["theme_items"][0][field] = "changed"
            with self.subTest(field=field), self.assertRaises(ValidationError):
                again(candidate)
        with self.assertRaises(ValidationError):
            again(self.target, {**original, "figure":"1"*64})
        legacy = dict(id=original["id"], purpose="p1", figure=original["figure"])
        self.assertEqual(again(self.target, legacy), {**legacy, "purpose":"p2"})


class BundleTests(Fixtures):
    def setUp(self):
        super().setUp()
        self.bundle = self.repo / "bundle"
        self.edition = "test-edition"
        atomic_write_json(self.repo / "raw/writing_reference/manifest.json", {"sources":[]})
        atomic_write_json(self.course / "sources.json", {"sources":[]})
        sha = self.write(self.bundle/"source.pdf", "original PDF")
        source = dict(source_id="PDF01", sha256=sha, original_pdf_path="source.pdf", pages=1,
                      role="prompt_collection_image_heavy", uploaded_filename="original.pdf",
                      material_edition_label="year", version_label="v1")
        self.manifest = dict(bundle_id=self.edition, source_count=1, total_pdf_pages=1, sources=[source],
                             missing_materials=[], prompt_count=1)
        page = dict(source_id="PDF01", source_sha256=sha, pdf_page=1, page_markdown_path="pages/p1.md",
                    page_image_path="pages/p1.png", page_image_sha256=self.write(self.bundle/"pages/p1.png", PAGE_PNG))
        self.write(self.bundle/"pages/p1.md", "page content")
        self.write(self.bundle/"indexes/pages.jsonl", json.dumps(page))
        self.issue = dict(id="issue-1", source_id="PDF01", affected_pages=[1], evidence_pages=[1],
                          correction="Use the printed second label.", basis="Publisher note on the same physical page.")
        self.write(self.bundle/"quality/known_errata.jsonl", json.dumps(self.issue))
        self.prompt = dict(prompt_id="q1", source_id="PDF01", source_sha256=sha, pdf_page=1,
                           page_image_path=page["page_image_path"], page_image_sha256=page["page_image_sha256"],
                           crop_path="prompts/q1.png", crop_sha256=self.write(self.bundle/"prompts/q1.png", CROP_PNG),
                           prompt_path="prompts/q1.md", prompt_sha256=self.write(self.bundle/"prompts/q1.md", "Write one essay."))
        self.save()

    def save(self):
        atomic_write_json(self.bundle/"source_manifest.json", self.manifest)
        self.write(self.bundle/"indexes/prompts.jsonl", json.dumps(self.prompt))

    def test_prompt_version_and_artifacts(self):
        result = materials.import_bundle(self.repo, self.bundle)
        self.assertEqual(result["prompts"], 1)
        self.assertEqual(materials.import_bundle(self.repo, self.bundle, True)["status"], "verified_existing")
        located = materials.verified_page(self.repo, self.edition, "PDF01", 1)
        self.assertEqual(located["prompt_refs"]["q1"]["crop"]["sha256"], self.prompt["crop_sha256"])
        for field, invalid in [("source_sha256","b"*64), ("source_id","PDF02"), ("pdf_page",2),
                               ("page_image_path","prompts/q1.png"), ("crop_sha256","7"*64),
                               ("prompt_path","pages/p1.md"), ("crop_path","prompts/missing.png")]:
            orig = self.prompt[field]
            self.prompt[field] = invalid
            self.save()
            with self.subTest(field=field), self.assertRaises(ValidationError):
                materials.import_bundle(self.repo, self.bundle, True)
            self.prompt[field] = orig
        self.save()
        for name in ("pages/p1.png", "prompts/q1.png", "prompts/q1.md"):
            path = self.bundle/name
            original = path.read_bytes()
            path.write_text("tampered")
            with self.subTest(artifact=name), self.assertRaises(ValidationError):
                materials.import_bundle(self.repo, self.bundle, True)
            with self.subTest(lookup=name), self.assertRaises(ValidationError):
                materials.verified_page(self.repo, self.edition, "PDF01", 1)
            path.write_bytes(original)

    def test_missing_or_duplicate_prompts_never_register_but_source_only_is_valid(self):
        index = self.bundle/"indexes/prompts.jsonl"
        for body in ["", json.dumps(self.prompt)+"\n"+json.dumps(self.prompt)]:
            self.write(index, body)
            with self.assertRaises(ValidationError):
                materials.import_bundle(self.repo, self.bundle)
        index.unlink()
        with self.assertRaises(ValidationError):
            materials.import_bundle(self.repo, self.bundle)
        self.assertFalse(materials.edition_path(self.repo, self.edition).exists())
        self.manifest["sources"][0]["role"] = "topic_vocabulary_candidates"
        self.manifest.pop("prompt_count")
        atomic_write_json(self.bundle/"source_manifest.json", self.manifest)
        self.assertEqual(materials.import_bundle(self.repo, self.bundle)["prompts"], 0)

    def test_corrupt_crop_matching_its_own_digest_is_not_an_image(self):
        self.prompt["crop_sha256"] = self.write(self.bundle/"prompts/q1.png", "not an image")
        self.save()
        with self.assertRaises(ValidationError):
            materials.import_bundle(self.repo, self.bundle)

    def test_wrong_errata_edition_cannot_document_a_correction(self):
        changed = {**self.issue, "source_sha256":"3"*64}
        self.write(self.bundle/"quality/known_errata.jsonl", json.dumps(changed))
        with self.assertRaises(ValidationError):
            materials.import_bundle(self.repo, self.bundle)
        unverified = {k:v for k,v in self.issue.items() if k not in {"correction","basis"}}
        self.write(self.bundle/"quality/known_errata.jsonl", json.dumps(unverified))
        materials.import_bundle(self.repo, self.bundle)
        correction, = materials.verified_page(self.repo, self.edition, "PDF01", 1)["corrections"]
        self.assertEqual(correction["status"], "incomplete")

    def test_correction_is_bound_to_physical_page_and_evidence(self):
        materials.import_bundle(self.repo, self.bundle)
        result = materials.verified_page(self.repo, self.edition, "PDF01", 1)
        self.assertEqual(result["issues"], ["issue-1"])
        correction, = result["corrections"]
        self.assertEqual(correction["pdf_page"], 1)
        self.assertEqual(correction["correction"], self.issue["correction"])
        self.assertEqual(correction["basis"], self.issue["basis"])
        self.assertEqual(correction["evidence_pages"], [1])
        self.assertEqual(correction["source_sha256"], self.prompt["source_sha256"])
        with self.assertRaises(ValidationError):
            materials.verified_page(self.repo, self.edition, "PDF01", 2)


    def register_fixture(self, *, prompts=False):
        # Use the existing registration path only to prepare legacy synthetic inputs.
        materials.import_bundle(self.repo, self.bundle)
        path = materials.edition_path(self.repo, self.edition)
        if not prompts:
            catalog = load_json(path)
            catalog.pop("prompts", None)
            catalog.pop("prompts_index_sha256", None)
            atomic_write_json(path, catalog)
        path.with_suffix(".lock").unlink(missing_ok=True)
        return path

    def verify(self):
        return materials.import_bundle(self.repo, self.bundle, verify_only=True)

    def test_preflight_never_creates_catalog_or_locks(self):
        path = materials.edition_path(self.repo, self.edition)
        with self.assertRaises(ValidationError):
            self.verify()
        self.assertFalse(path.parent.exists())
        self.register_fixture()
        before = {p:p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}
        with patch.object(materials, "exclusive_lock", side_effect=AssertionError("unexpected lock")), \
             patch.object(materials, "atomic_write_json", side_effect=AssertionError("unexpected registration")), \
             patch.object(cli, "REPO", self.repo):
            report = self.verify()
            self.assertEqual((report["prompts"],report["prompt_index_registered"]),(1,False))
            result = cli.run(Namespace(action="page",edition=self.edition,source="PDF01",page=1))
        self.assertNotIn("prompt_refs", result)
        self.assertEqual(result["formal_write_count"], 0)
        self.assertEqual(result["corrections"][0]["status"], "documented")
        self.assertEqual(result["corrections"][0]["source_sha256"], self.prompt["source_sha256"])
        self.assertEqual({p:p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}, before)
        self.assertNotIn("corrections", materials.locate(self.repo, self.edition, "PDF01", 1))

    def test_registered_prompt_requires_matching_page_image_crop_and_text(self):
        self.register_fixture(prompts=True)
        ref = materials.verified_page(self.repo, self.edition, "PDF01", 1)
        self.assertEqual(ref["prompt_refs"]["q1"]["crop"]["sha256"], self.prompt["crop_sha256"])
        for name in ("source.pdf", "pages/p1.png", "prompts/q1.png", "prompts/q1.md", "indexes/prompts.jsonl"):
            path = self.bundle / name
            old = path.read_bytes()
            path.write_bytes(old+b" ")
            with self.subTest(name=name), self.assertRaises(ValidationError):
                materials.verified_page(self.repo, self.edition, "PDF01", 1)
            path.write_bytes(old)

    def test_unregistered_index_is_rechecked_without_rewriting_history(self):
        path = self.register_fixture()
        prior = path.read_bytes()
        for field, invalid in [("source_sha256","b"*64), ("source_id","PDF02"), ("pdf_page",2),
                               ("page_image_path","prompts/q1.png"), ("crop_sha256","7"*64),
                               ("prompt_path","pages/p1.md"), ("crop_path","prompts/missing.png")]:
            original = self.prompt[field]
            self.prompt[field] = invalid
            self.save()
            with self.subTest(field=field), self.assertRaises(ValidationError):
                self.verify()
            self.prompt[field] = original
        self.prompt["crop_sha256"] = self.write(self.bundle/"prompts/q1.png", "not an image")
        self.save()
        with self.assertRaises(ValidationError):
            self.verify()
        self.assertEqual(prior, path.read_bytes())

    def test_unconfirmed_correction_stays_incomplete(self):
        del self.issue["correction"]
        self.write(self.bundle/"quality/known_errata.jsonl", json.dumps(self.issue))
        self.register_fixture()
        page = materials.verified_page(self.repo, self.edition, "PDF01", 1)
        self.assertEqual(page["corrections"][0]["status"], "incomplete")

    def test_wrong_edition_cannot_document_an_erratum(self):
        path = self.register_fixture()
        self.issue["source_sha256"] = "3"*64
        self.write(self.bundle/"quality/known_errata.jsonl", json.dumps(self.issue))
        saved = load_json(path)
        saved["sources"]["PDF01"]["issues"] = [self.issue]
        atomic_write_json(path, saved)
        with self.assertRaises(ValidationError):
            self.verify()
        with self.assertRaises(ValidationError):
            materials.verified_page(self.repo, self.edition, "PDF01", 1)

    def two_sources(self):
        """Three questions across two PDFs, including another page of the requested PDF."""
        pages_path = self.bundle / "indexes/pages.jsonl"
        pages = materials.lines(pages_path)
        prompts = [self.prompt]
        source = self.manifest["sources"][0]
        source["pages"] = 2
        other = {**source, "source_id":"PDF02", "pages":1, "original_pdf_path":"other.pdf",
                 "uploaded_filename":"other.pdf", "sha256":self.write(self.bundle / "other.pdf", "other PDF")}
        self.manifest.update(sources=[source, other], source_count=2, total_pdf_pages=3, prompt_count=3)
        for record, number, ident in ((source, 2, "q2"), (other, 1, "q3")):
            page = dict(source_id=record["source_id"], source_sha256=record["sha256"], pdf_page=number,
                        page_markdown_path=f"pages/{ident}.md", page_image_path=f"pages/{ident}.png",
                        page_image_sha256=self.write(self.bundle / f"pages/{ident}.png", PAGE_PNG))
            self.write(self.bundle / page["page_markdown_path"], "Unrelated lesson text")
            pages.append(page)
            prompts.append(dict(**page, prompt_id=ident, crop_path=f"prompts/{ident}.png",
                                crop_sha256=self.write(self.bundle / f"prompts/{ident}.png", CROP_PNG),
                                prompt_path=f"prompts/{ident}.md",
                                prompt_sha256=self.write(self.bundle / f"prompts/{ident}.md", "Unrelated task")))
        atomic_write_json(self.bundle / "source_manifest.json", self.manifest)
        self.write(pages_path, "\n".join(map(json.dumps, pages)))
        index = self.bundle / "indexes/prompts.jsonl"
        self.write(index, "\n".join(map(json.dumps, prompts)))
        return self.register_fixture(prompts=True)

    def test_requested_page_survives_unavailable_other_source_and_other_page(self):
        self.two_sources()
        self.assertEqual(self.verify()["prompts"], 3)
        with patch.object(cli, "REPO", self.repo):
            request = Namespace(action="page", edition=self.edition, source="PDF01", page=1)
            expected = cli.run(request)
            self.assertEqual(set(expected["prompt_refs"]), {"q1"})
            for name in ("other.pdf", "pages/q2.md", "pages/q3.png", "prompts/q2.png", "prompts/q3.md"):
                with self.subTest(missing=name):
                    path = self.bundle / name
                    prior = path.read_bytes()
                    path.unlink()
                    with patch.object(materials, "import_bundle", side_effect=AssertionError("full audit")):
                        self.assertEqual(cli.run(request), expected)
                    with self.assertRaises((OSError, ValidationError)):
                        self.verify()
                    path.write_bytes(prior)
        self.assertEqual(self.verify()["prompts"], 3)

    def test_requested_page_file_opens_are_limited_to_its_assets_and_shared_indexes(self):
        from collections import Counter
        import builtins
        import io
        target = self.two_sources()
        opened = Counter()

        def count_calls(open_file):
            def recording(file, *args, **kwargs):
                if isinstance(file, (str, Path)) and Path(file).resolve().is_relative_to(self.repo.resolve()):
                    opened[Path(file).resolve()] += 1
                return open_file(file, *args, **kwargs)
            return recording

        with patch.object(io, "open", count_calls(io.open)), patch.object(builtins, "open", count_calls(builtins.open)):
            result = materials.verified_page(self.repo, self.edition, "PDF01", 1)
        self.assertEqual(result["pdf_page"], 1)
        expected = Counter({target.resolve():2})  # Snapshot and final registration readback.
        expected.update((self.bundle / name).resolve() for name in (
            "source_manifest.json", "source.pdf", "indexes/pages.jsonl", "pages/p1.md",
            "quality/known_errata.jsonl", "indexes/prompts.jsonl", "pages/p1.png", "prompts/q1.png", "prompts/q1.md"))
        self.assertEqual(opened, expected)
        self.assertEqual((len(opened), sum(opened.values())), (10, 11))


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
        book["annotations"] = {mid:sessions.staged(scope, self.messages,
            {"stage":"first_draft", "hint_dependence":"none", "complete":True}, mid, transcript=transcript, marks={})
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
        self.assertEqual(self.files(), before)
        self.assertFalse((self.repo / ".writing-reader").exists())
        self.assertEqual(self.start()["current_prompt"]["question_id"], "EI-2025-B")
        after = self.files()
        self.assertEqual({k:v for k,v in after.items() if k.parts[0] != ".writing-reader"}, before)
        path = sessions.essay_pair_path(self.repo, DAY, plan.essay_parts(self.papers[1]))
        self.assertEqual(load_json(path)["submissions"], {})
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
