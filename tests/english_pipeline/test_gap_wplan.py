"""Synthetic schedules, versioned chart practice and original course bundles."""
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

    def test_exam_original_requires_exact_id_paper_page_and_image(self):
        source = charts.source_figure(self.repo, self.root, self.proto, "essay")
        self.assertEqual(source["source_pdf_page"], 32)
        for k, value in [("exam","I"), ("part","A"), ("year",2019), ("source_pdf_page",31),
                         ("image", "questions/copy.png"), ("id","EII-2021-B")]:
            original = self.question[k]
            self.question[k] = value
            self.catalog()
            with self.subTest(field=k), self.assertRaises(ValidationError):
                charts.source_figure(self.repo, self.root, self.proto, "essay")
            self.question[k] = original
        self.catalog()
        self.write(self.course / "questions.json", json.dumps([self.question] * 2))
        with self.assertRaises(ValidationError):
            charts.original(self.repo, self.proto)

    def test_named_old_original_is_available_but_not_a_new_daily_imitation(self):
        self.proto = "EI-2019-B"
        self.model["form"] = "图画"
        self.question.update(id=self.proto, exam="I", year=2019)
        self.catalog()
        self.assertEqual(charts.source_figure(self.repo, self.root, self.proto, "p1")["prototype"], self.proto)
        with self.assertRaises(ValidationError):
            charts._exam_model(self.repo, self.proto, self.model, daily=True)

    def prediction_figure(self, images, number):
        prediction = dict(id="P1", illustration_crop=[0,0,2,2])
        if number is not None:
            prediction.update(image_number=number)
        atomic_write_json(self.repo / FORECASTS,
                          dict(exam_models={}, images=images, predictions=[prediction]))
        return charts.source_figure(self.repo, self.root, "P1", "p1")

    def test_prediction_image_resolves_original_number_or_legacy_position(self):
        target = dict(image=self.image, sha256=self.sha)
        other = dict(image="two.png", sha256=self.write(self.course / "two.png", CROP_PNG))
        for images, number in [([other, target], 2),
                               ([dict(other, number=7), dict(target, number=1)], 1),
                               ([dict(target, number=8)], 8)]:
            with self.subTest(number=number), patch.object(charts, "_illustration_bytes", return_value=b"crop") as cropped:
                result = self.prediction_figure(images, number)
                self.assertEqual(result["source_sha256"], self.sha)
                self.assertEqual(result["source_label"], f"预测资料配图 · 截图 {number}")
                cropped.assert_called_once_with(self.course / self.image, [0,0,2,2])

    def test_prediction_image_rejects_unresolved_or_ambiguous_identity_before_rendering(self):
        original = dict(image=self.image, sha256=self.sha)
        one = dict(original, number=1)
        two = dict(original, number=2)
        for images, number in [([one, one],1), ([one, two, two],1), ([one, original],1),
                               ([dict(original, number=True)],1), ([one],True), ([one],1.0),
                               ([dict(original,number=1.0)],1), ([two],1), ([one],None), ([one],0),
                               ([original],2), ([original],False), ([original],-1), ([None],1), (None,1)]:
            with self.subTest(images=images, number=number), self.assertRaises(ValidationError):
                self.prediction_figure(images, number)
        self.assertFalse((self.root / "figures").exists())

    def test_raw_figure_reuse_binds_terms_without_exposing_them(self):
        source = dict(source_id=self.proto, purpose="p1")
        chart = charts.prepare(self.repo, self.root, KEY, source, None, reading_target=self.target)
        self.assertNotIn("private", json.dumps(charts.chart_card(chart)).lower())
        self.assertNotIn("P1", charts.chart_card(chart)["body"])
        target = deepcopy(self.target)
        target["theme_items"][0]["pdf_page"] += 1
        with self.assertRaises(ValidationError):
            charts.prepare(self.repo, self.root, KEY, dict(reuse=chart["id"], purpose="p2"), chart, reading_target=target)

    def test_next_chart_suggests_a_verified_original_without_issuing_it(self):
        suggested = charts.main(self.repo, self.root, KEY, ["next"])
        self.assertEqual(suggested, dict(action="next", chart_type="single_static", candidates=[self.proto]))
        self.assertFalse((self.root / "writing").exists())
        self.model["source_pdf_page"] += 1
        self.catalog()
        self.assertEqual(charts.main(self.repo, self.root, KEY, ["next"])["candidates"], [])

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

    def test_rotation_uses_submitted_work_not_display_revisions(self):
        def show(revision, prototype, shape, status):
            stamp = f"2026-12-02T10:{revision:02}:00Z"
            chart = dict(id=prototype, prototype=prototype, theme=prototype, values_id=prototype, chart_type=shape)
            draft = dict(id="draft", at=stamp, text="I wrote this.", sha256=text_sha256("I wrote this."),
                         conditions=dict(production_origin="human_initial"))
            micro = dict(drafts=[] if status=="seen" else [draft],
                         guided={"status":"ready_for_next" if status=="done" else "needs_practice"},
                         reviews=[{"draft_id":"draft","target_result":"met"}] if status=="done" else [])
            if status=="ai":
                draft["conditions"]["production_origin"] = "ai_or_mixed"
            atomic_write_json(self.root/"writing"/KEY/"revisions"/f"{revision}.json",
                              dict(issued_at=stamp, training_chart=chart, micro=micro))
        show(1, "a", "single_static", "done")
        show(2, "b", "double_static_static", "done")
        show(3, "c", "single_dynamic", "done")
        show(4, "d", "double_dynamic_static", "seen")
        show(5, "e", "double_dynamic_dynamic", "ai")
        rows = charts.history(self.root, KEY)
        self.assertEqual([r["id"] for r in rows if r["practiced"]], ["c","b","a"])
        self.assertEqual(charts.next_chart(rows)["chart_type"], "double_dynamic_static")
        show(6, "d", "double_dynamic_static", "attempt")
        self.assertEqual(charts.next_chart(charts.history(self.root, KEY))["chart_id"], "d")
        show(7, "d", "double_dynamic_static", "done")
        self.assertEqual(charts.next_chart(charts.history(self.root, KEY))["chart_type"], "single_static")
        show(8, "f", "single_static", "done")
        self.assertEqual(charts.next_chart(charts.history(self.root, KEY))["chart_type"], "double_dynamic_dynamic")
        self.assertEqual(len(charts.history(self.root, KEY)), 6)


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
        located = materials.locate(self.repo, self.edition, "PDF01", 1)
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
                materials.locate(self.repo, self.edition, "PDF01", 1)
            path.write_bytes(original)

    def test_old_catalog_checks_live_bundle_without_rewriting_history(self):
        materials.import_bundle(self.repo, self.bundle)
        path = materials.edition_path(self.repo, self.edition)
        old = load_json(path)
        del old["prompts"], old["prompts_index_sha256"]
        atomic_write_json(path, old)
        result = materials.import_bundle(self.repo, self.bundle, True)
        self.assertEqual(result["prompts"], 1)
        self.assertFalse(result["prompt_index_registered"])
        self.assertEqual(load_json(path), old)
        self.write(self.bundle / "prompts/q1.png", "changed")
        with self.assertRaises(ValidationError):
            materials.import_bundle(self.repo, self.bundle, True)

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
        correction, = materials.locate(self.repo, self.edition, "PDF01", 1)["corrections"]
        self.assertEqual(correction["status"], "incomplete")

    def test_correction_is_bound_to_physical_page_and_evidence(self):
        materials.import_bundle(self.repo, self.bundle)
        result = materials.locate(self.repo, self.edition, "PDF01", 1)
        self.assertEqual(result["issues"], ["issue-1"])
        correction, = result["corrections"]
        self.assertEqual(correction["pdf_page"], 1)
        self.assertEqual(correction["correction"], self.issue["correction"])
        self.assertEqual(correction["basis"], self.issue["basis"])
        self.assertEqual(correction["evidence_pages"], [1])
        self.assertEqual(correction["source_sha256"], self.prompt["source_sha256"])
        with self.assertRaises(ValidationError):
            materials.locate(self.repo, self.edition, "PDF01", 2)
