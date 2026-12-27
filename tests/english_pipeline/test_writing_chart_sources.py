"""Run the chart reader and renderer against synthetic originals and dated submissions."""
from base64 import b64decode, b64encode
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from english_pipeline import writing_charts as charts
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, bytes_sha256, file_sha256, text_sha256
from english_pipeline.writing_themes import FORECASTS


KEY = "SYN-WRITING-" + "a" * 24
PNG = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAMAAAADCAIAAADZSiLoAAAAE0lEQVR4nGP8//8/AxgwQSgUFgBUJAMDB977AAAAAABJRU5ErkJggg==")


class ChartSourceTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.root = self.repo / "runtime"
        self.course = self.repo / charts.COURSE
        self.image = self.course / "questions/one.png"
        self.image.parent.mkdir(parents=True)
        self.image.write_bytes(PNG)
        self.sha = bytes_sha256(PNG)
        self.question = dict(id="EII-2020-B", exam="II", year=2020, part="B", source_pdf_page=32,
                             image="questions/one.png", image_sha256=self.sha)
        self.model = dict(form="饼图", image=self.question["image"], sha256=self.sha, source_pdf_page=32)
        self.catalog()
        self.panel = dict(title="Visits", unit="%", labels=["Adults", "Children"],
                          series=[dict(name="Visits", values=[30, 70])], denominator="All visits", date="2024-02-29")

    def catalog(self, rows=None):
        ident = self.question["id"]
        atomic_write_json(self.course / "questions.json", [self.question] if rows is None else rows)
        atomic_write_json(self.course / "chart-prototype-hashes.json", {ident:self.sha})
        atomic_write_json(self.repo / FORECASTS, dict(exam_models={ident:self.model}, predictions=[]))

    def render(self, **details):
        request = dict(purpose="p1", **details)
        return charts.prepare(self.repo, self.root, KEY, request, None)

    def html(self, chart):
        path = self.root / "figures" / (chart["figure"] + ".html")
        self.assertEqual(file_sha256(path), chart["figure"])
        return path.read_text(encoding="utf-8")

    def recommend(self):
        paths = lambda: {p:(p.stat().st_mtime_ns, file_sha256(p)) for p in self.repo.rglob("*") if p.is_file()}
        before = paths()
        result = charts.main(self.repo, self.root, KEY, ["next"])
        self.assertEqual(paths(), before)
        return result

    def test_original_and_recommendation_require_the_same_registered_question(self):
        ident = self.question["id"]
        self.assertEqual(self.recommend(), dict(action="next", chart_type="single_static", candidates=[ident]))
        self.assertFalse(self.root.exists())
        chart = self.render(source_id=ident)
        self.assertEqual((chart["source_pdf_page"], chart["source_sha256"]), (32, self.sha))
        self.assertIn(b64encode(PNG).decode(), self.html(chart))
        self.assertEqual(charts.original(self.repo, ident), charts.PROTOTYPES[ident])
        self.image.with_name("copy.png").write_bytes(PNG)
        for rows in ([], [self.question] * 2, [dict(self.question, id="EI-2020-B")],
                     [dict(self.question, exam="I")], [dict(self.question, part="A")],
                     [dict(self.question, year=2019)], [dict(self.question, year=2020.0)],
                     [dict(self.question, source_pdf_page=31)], [dict(self.question, source_pdf_page=True)],
                     [dict(self.question, image="questions/copy.png")], [dict(self.question, image_sha256="0"*64)]):
            with self.subTest(rows=rows):
                self.catalog(rows)
                self.assertEqual(self.recommend()["candidates"], [])
                with self.assertRaises(ValidationError):
                    self.render(source_id=ident)
                with self.assertRaises(ValidationError):
                    charts.original(self.repo, ident)

    def test_same_bytes_cannot_override_an_escaped_path_changed_page_or_digest(self):
        ident = self.question["id"]
        (self.course / "outside.png").write_bytes(PNG)
        for changes in (dict(pdf_page=30), dict(source_pdf_page=32.0), dict(sha256="0"*64),
                        dict(id="EI-2020-B"), dict(year=2020.0), dict(image="questions/../outside.png")):
            with self.subTest(changes=changes):
                row = dict(self.question, image=changes.get("image", self.question["image"]))
                atomic_write_json(self.course / "questions.json", [row])
                atomic_write_json(self.repo / FORECASTS, dict(exam_models={ident:{**self.model, **changes}}))
                with self.assertRaises(ValidationError):
                    self.render(source_id=ident)
        self.catalog()
        self.image.write_bytes(PNG + b"changed")
        with self.assertRaises(ValidationError):
            self.render(source_id=ident)
        self.assertEqual(self.recommend()["candidates"], [])
        self.assertFalse(self.root.exists())

    def test_named_old_question_is_available_for_review_only(self):
        for year in (2019, 2027):
            ident = f"EI-{year}-B"
            self.question.update(id=ident, exam="I", year=year)
            self.model.update(form="图画", chart_type="single_static")
            self.catalog()
            if year == 2019:
                chart = self.render(source_id=ident)
                self.assertEqual((chart["source_pdf_page"], chart["prototype"]), (32, ident))
            self.assertEqual(self.recommend()["candidates"], [])
            with self.assertRaises(ValidationError):
                self.render(prototype=ident, theme="Example", image_png=b64encode(PNG).decode())

    def test_static_dates_are_validated_before_rendering_and_provenance_is_visible(self):
        def prepare(panel):
            return self.render(prototype=self.question["id"], theme="Museum", panels=[panel])

        undated = {k:v for k, v in self.panel.items() if k != "date"}
        with patch.object(charts, "graphic", return_value="<svg></svg>") as draw:
            for panel in [undated, dict(undated, title="2025年2月30日参观人数"),
                          *(dict(self.panel, date=d) for d in ("0000", "2025-02-29", "2025-13", None, 2025))]:
                with self.subTest(panel=panel), self.assertRaises(ValidationError):
                    prepare(panel)
            with self.assertRaises(ValidationError):
                prepare(dict(self.panel, denominator=""))
            draw.assert_not_called()
            self.assertFalse(self.root.exists())
            body = self.html(prepare(self.panel))
            for phrase in ("2024-02-29", "All visits", "%", "自拟练习数据", charts.PROTOTYPES[self.question["id"]][0]):
                self.assertIn(phrase, body)
            body = self.html(prepare(dict(undated, title="2024年博物馆访客")))
            self.assertEqual(body.count("2024年"), 1)
            self.question.update(id="EI-2026-B", year=2026, exam="I")
            self.catalog()
            with self.assertRaises(ValidationError):
                self.render(prototype="EI-2026-B", theme="Museum", panels=[self.panel, undated])
            self.render(prototype="EI-2026-B", theme="Museum", panels=[self.panel, self.panel])

    def test_time_series_uses_its_own_years_and_legacy_prototype_catalog(self):
        self.question.update(id="EI-2025-B", year=2025, exam="I")
        self.catalog()
        (self.repo / FORECASTS).unlink()
        panel = dict(title="Counts", unit="visits", labels=["2022", "2025年"],
                     series=[dict(name=name, values=[1, 2]) for name in ("First", "Second")])
        body = self.html(self.render(prototype="EI-2025-B", theme="Museum", panels=[panel]))
        self.assertIn("<td>2022</td>", body)
        self.assertIn("<td>2025年</td>", body)
        self.assertNotIn("数据日期", body)
        for years in (["0000", "2020"], ["2021", "2021年"], ["2021", "2019"]):
            with self.subTest(years=years), self.assertRaises(ValidationError):
                self.render(prototype="EI-2025-B", theme="Museum", panels=[dict(panel, labels=years)])

    def predict(self, images, number, copies=1):
        prediction = dict(id="P1", illustration_crop=[0, 0, 2, 2], image_number=number)
        atomic_write_json(self.repo / FORECASTS, dict(exam_models={}, predictions=[prediction]*copies, images=images))
        return self.render(source_id="P1")

    def test_numbered_prediction_is_order_independent_and_legacy_catalog_is_positional(self):
        target = dict(image=self.question["image"], sha256=self.sha)
        other = dict(image="unassigned.png", sha256="0"*64)
        with patch.object(charts, "_illustration_bytes", return_value=b"jpeg") as cropped:
            for images, number in (([other, target], 2), ([dict(other, number=1), dict(target, number=8)], 8),
                                   ([dict(other, number=7), dict(target, number=1)], 1), ([dict(target, number=8)], 8)):
                cropped.reset_mock()
                chart = self.predict(images, number)
                self.assertEqual(chart["source_sha256"], self.sha)
                self.assertIn(f"截图 {number}", self.html(chart))
                self.assertEqual(chart["source_label"], f"预测资料配图 · 截图 {number}")
                cropped.assert_called_once_with(self.image, [0, 0, 2, 2])

    def test_unresolved_forecast_and_image_ids_fail_before_rendering(self):
        item = dict(image=self.question["image"], sha256=self.sha)
        one, two = dict(item, number=1), dict(item, number=2)
        for images, number in (([one, one], 1), ([one, two, two], 1), ([one, item], 1), ([two], 1),
                               ([one], True), ([one], 1.0), ([one], None), ([item], 0), ([item], 2), (None, 1),
                               ([dict(item, number=True)], 1), ([dict(item,number=1.0)], 1), ([one], 0),
                               ([item], False), ([item], -1), ([None], 1)):
            with self.subTest(images=images, number=number), self.assertRaises(ValidationError):
                self.predict(images, number)
        with self.assertRaises(ValidationError):
            self.predict([one], 1, copies=2)
        self.assertFalse(self.root.exists())

    def submit(self, revision, ident, kind, *, status="done", origin="human_initial", **changes):
        stamp = f"2026-12-02T10:{revision:02}:00Z"
        chart = dict(id=ident, prototype=ident, theme=ident, values_id=ident, chart_type=kind)
        draft = dict(id="draft", at=stamp, text="My draft.", sha256=text_sha256("My draft."),
                     conditions=dict(production_origin=origin))
        draft.update(changes)
        micro = dict(drafts=[] if status == "seen" else [draft],
                     guided={"status":"ready_for_next" if status == "done" else "needs_practice"},
                     reviews=[{"draft_id":"draft", "target_result":"met"}] if status == "done" else [])
        atomic_write_json(self.root / "writing" / KEY / "revisions" / f"{revision}.json",
                          dict(issued_at=stamp, training_chart=chart, micro=micro))

    def test_rotation_counts_submissions_once_and_resumes_unfinished_work(self):
        self.submit(1, "a", "single_static")
        self.submit(2, "b", "double_static_static")
        self.submit(3, "c", "single_dynamic")
        self.submit(4, "d", "double_dynamic_static", status="seen")
        self.submit(5, "e", "double_dynamic_dynamic", origin="ai_or_mixed")
        self.submit(6, "g", "single_static", sha256="0"*64)
        self.submit(7, "h", "single_static", medium="handwritten", verification="unverified")
        self.submit(8, "i", "single_static", medium="copied")
        rows = charts.main(self.repo, self.root, KEY, ["history"])
        self.assertEqual([r["id"] for r in rows if r["practiced"]], ["c", "b", "a"])
        self.assertEqual(self.recommend()["chart_type"], "double_dynamic_static")
        self.submit(9, "d", "double_dynamic_static", status="attempt")
        self.assertEqual(self.recommend()["chart_id"], "d")
        self.submit(10, "d", "double_dynamic_static", origin="human_revision")
        self.assertEqual(self.recommend()["chart_type"], "single_static")
        self.submit(11, "f", "single_static", medium="handwritten", verification="checked_original")
        self.assertEqual(self.recommend()["chart_type"], "double_dynamic_dynamic")
        self.assertEqual(len(charts.history(self.root, KEY)), 9)

    def test_rotation_uses_actual_times_and_only_the_current_draft_review(self):
        self.submit(1, "a", "single_static", at="2026-12-02T18:00:00+08:00")
        self.submit(2, "b", "single_dynamic", at="2026-12-02T10:10:00Z", id="unreviewed")
        self.assertEqual(self.recommend()["chart_id"], "b")

    def test_rotation_reads_the_native_exercise_without_rewriting_the_submission(self):
        from uuid import uuid4
        from english_pipeline import guided_points as points, writing_practice as practice, writing_workspace as workspace

        message = dict(message_id="SYN-message", content="Report the share.")
        prompt = "Describe one category."
        task = dict(lesson_id="SYN-course", lesson_point_id="SYN-chart", point_version="1", rubric_version="1",
                    practice_id="SYN-practice", goal=message["content"], target_kind="function",
                    target_skill_id="writing_skill:reader_action", question=prompt,
                    source=dict(kind="reported_video", link="SYN", excerpt=message["content"]),
                    criteria={"share":dict(description="Reports a share.", required=True, evidence="meaning")},
                    qualified_variants=["A percentage.", "A fraction."], counterexamples=["No number."],
                    reading_variant={"id":"SYN-variant"}, training_chart=dict(source_id=self.question["id"], purpose="p1"))
        self.enterContext(patch("english_pipeline.article_workspace.RUNTIME", self.root))
        self.enterContext(patch.dict("os.environ", KAOYAN_ENGLISH_GUIDED_POINTS="on"))
        with patch.object(points, "native_message", return_value=message), \
             patch("english_pipeline.reading_to_writing.bind_variant", return_value=(prompt, {"vocabulary_check":True})):
            points.begin(self.repo, self.root, KEY, task, "SYN")

        def current():
            return workspace.current(self.root, KEY)

        def post(kind, *, native=None, **fields):
            state = current()
            request = dict(kind=kind, action_id=str(uuid4()), attempt_id=state["attempt_id"],
                           revision=state["revision"], **fields)
            practice.operate(self.repo, self.root, KEY, request, coach=native is not None, native=native)

        question = points.displayed_question(current())
        self.assertEqual(question["text"], workspace.CHART_TASKS["p1"])
        with self.assertRaises(ValidationError):
            post("question_seen", question_id=question["id"], question_sha256=text_sha256(prompt))
        post("question_seen", question_id=question["id"], question_sha256=text_sha256(question["text"]))
        post("submit", question_id=question["id"], text="Adults made up 30%.", medium="typed")
        self.assertEqual(self.recommend()["chart_type"], "single_static")
        raw = current()["micro"]["guided"]["incoming"]
        packet = points.unclassified(current(), raw)
        decision = dict(kind="answer", action="advance", feedback="Share checked.", reason="Target met.",
                        strategy="verify_share", criteria={"share":dict(status="met", reason="Located.", quote="30%")})
        post("point_turn", native={"_turn":raw}, decision=decision, packet_sha256=packet["packet_sha256"])
        draft = current()["micro"]["drafts"][0]
        self.assertEqual(draft["conditions"]["production_origin"], "human_initial")
        self.assertEqual(self.recommend()["chart_type"], "double_static_static")
        row, = charts.history(self.root, KEY)
        self.assertEqual((row["practiced_at"], row["completed"]), (raw["at"], True))
        self.assertEqual(current()["micro"]["drafts"], [draft])

        # Mutate isolated copies only. A stale review cannot complete this chart,
        # and a response predating its question cannot count as a submission.
        for field in ("question_id", "attempt_id", "response_id", "response_sha256"):
            stale = current()
            stale["micro"]["reviews"][0]["lesson_decision"]["binding"][field] = "other"
            with self.subTest(binding=field):
                self.assertEqual(charts._practice(stale), (raw["at"], False))
        early = current()
        early["micro"]["drafts"][0]["at"] = "2001-01-01T00:00:00Z"
        self.assertEqual(charts._practice(early), (None, False))

    def test_recommendation_requires_displayable_sources_and_never_guesses_unknown_forms(self):
        ident = self.question["id"]
        for field in ("form", "image", "sha256"):
            incomplete = {k:v for k, v in self.model.items() if k != field}
            atomic_write_json(self.repo / FORECASTS, dict(exam_models={ident:incomplete}))
            with self.subTest(field=field):
                self.assertEqual(self.recommend()["candidates"], [])
                with self.assertRaises(ValidationError):
                    self.render(source_id=ident)
        self.catalog()
        self.submit(1, "unclassified", None)
        self.assertEqual(self.recommend()["candidates"], [ident])
        self.assertIsNone(charts.history(self.root, KEY)[0]["chart_type"])
