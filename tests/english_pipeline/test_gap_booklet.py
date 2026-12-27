"""Synthetic English paper, native article grants, and fake print/registry receipts only."""
from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from english_pipeline import article_workspace as workspace, recall_booklet as layout
from english_pipeline.errors import ValidationError
from english_pipeline.packages import create_conversation_package
from english_pipeline.util import atomic_write_json, file_sha256, load_json, object_sha256, text_sha256
from scripts import english_recall_paper as paper
from tests.english_pipeline.cold_fixture import install_cold_fixture


DAY = "2099-03-04"
TEXT = "Paper boats float."
NATIVE_WRAPPER = paper.call


def page(part, *blocks):
    return dict(title=part, note="说明", part=part, blocks=list(blocks))


def booklet():
    return dict(title="练习", study_date=DAY, series="SYN", terms={}, glossary={"paper": "纸", "boats": "船"},
                sentences={"S1": dict(name="主谓", en=TEXT, zh="纸船漂浮。", why="复数主语", relation="主谓",
                                      rows=[[["Paper boats", "纸船", "主语"],
                                             ["float.", "漂浮", "谓语", {"float": "漂浮"}]]], edges=[[1, 2]])},
                pages=[page("练习", dict(type="question", id="W1", text="写出搭配", lines=1),
                            dict(type="sentence_quiz", ids=["S1"])),
                       page("答案", dict(type="written_key", id="W1", text="paper boats", usage="名词短语",
                                       variants=["toy boats"], difference="保留复数"),
                            dict(type="note", text="例句：" + TEXT), dict(type="diagrams", ids=["S1"]))])


def fake_layout(test):
    # The CI environment intentionally has no system fonts or PDF libraries.
    test.enterContext(patch.object(layout, "new_canvas", side_effect=lambda _: MagicMock()))
    test.enterContext(patch.object(layout, "text_width", lambda text, font, size: len(text)*size*.55))


def render(spec):
    total, keys = layout.Book(spec, io.BytesIO(), {}).render()
    result = layout.Book(spec, io.BytesIO(), keys, total)
    if result.render() != (total, keys):
        raise AssertionError("answer page changed in the final pass")
    return result


class LayoutTests(unittest.TestCase):
    def setUp(self):
        fake_layout(self)

    def test_index_matches_final_pages_and_visible_details(self):
        spec = booklet()
        spec["terms"]["T1"] = dict(en="boats", zh="小船", help="复数名词")
        spec["pages"][0]["blocks"].append(dict(type="term_quiz", ids=["T1"]))
        spec["pages"][1]["blocks"].append(dict(type="term_key", ids=["T1"]))
        book = render(spec)
        self.assertEqual(book.keys, {"S1": 2, "W1": 2, "T1": 2})
        self.assertEqual(book.asked, {"S1": 1, "W1": 1, "T1": 1})
        text = [call.args[2] for call in book.c.drawString.call_args_list]
        for value in (TEXT, "纸船漂浮。", "用法：名词短语", "可接受变体：toy boats", "与原写的区别：保留复数",
                      "float 漂浮", "复数名词", "1 · 主语", "2 · 谓语"):
            self.assertIn(value, text)
        self.assertTrue(book.c.drawPath.called)
        self.assertIn("答案 2 页", [call.args[2] for call in book.c.drawRightString.call_args_list])

    def test_writing_lines_and_actual_page_breaks(self):
        for value in (0, -1, True, .5):
            for sentence in (False, True):
                spec = booklet()
                target = spec["sentences"]["S1"] if sentence else spec["pages"][0]["blocks"][0]
                target["lines"] = value
                with self.subTest(value=value, sentence=sentence), self.assertRaises(ValueError):
                    render(spec)
        for mode in ("same", "flow", "early", "missing", "duplicate"):
            spec = booklet()
            first, last = spec["pages"]
            if mode == "same":
                first["blocks"].extend(last["blocks"])
                spec["pages"] = [first]
            elif mode == "flow":
                last.update(flow=True, part=first["part"])
            elif mode == "early":
                spec["pages"].reverse()
            elif mode == "missing":
                last["blocks"].pop(0)
            else:
                last["blocks"].append(last["blocks"][0])
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                render(spec)

    def test_sentence_layout_rejects_unlinked_examples_and_broken_roles_or_edges(self):
        for field, invalid in (("zh", " "), ("why", ""), ("relation", ""), ("en", "Other words."),
                               ("edges", []), ("edges", [[0, 2]]), ("edges", [[True, 2]]),
                               ("edges", [[1, 3]]), ("edges", [[1, 1]]), ("rows", [[]])):
            spec = booklet()
            spec["sentences"]["S1"][field] = invalid
            with self.subTest(field=field, invalid=invalid), self.assertRaises(ValueError):
                render(spec)
        for n in (0, 1, 2):
            spec = booklet()
            spec["sentences"]["S1"]["rows"][0][0][n] = ""
            with self.subTest(n=n), self.assertRaises(ValueError):
                render(spec)
        for change in ("note", "term", "omit", "gloss"):
            spec = booklet()
            if change == "note":
                spec["pages"][1]["blocks"][1]["text"] += " Other boats sink."
            elif change == "term":
                spec["terms"]["T"] = dict(en="boats", zh="船", help="Other boats sink.")
                spec["pages"][1]["blocks"].append(dict(type="term_key", ids=["T"]))
            elif change == "omit":
                spec["pages"][1]["blocks"].pop()
            else:
                del spec["glossary"]["boats"]
            with self.subTest(change=change), self.assertRaises(ValueError):
                render(spec)

    def chart(self, **kwargs):
        chart = dict(type="chart", shape="bar", title="调查", unit="人", basis="到场人数",
                     labels=["2020", "2021"], data=[["甲", [160, 280]], ["乙", [120, 30]]],
                     constraints=["只描述人数", "不超过两句"])
        chart.update(kwargs)
        spec = booklet()
        spec["pages"][0]["blocks"].insert(0, chart)
        return render(spec)

    def test_charts_keep_units_series_bases_and_constraints_in_the_pdf_layout(self):
        book = self.chart()
        bars = [c.args[2] for c in book.c.drawCentredString.call_args_list]
        self.assertIn("280", bars)
        self.assertFalse(any("%" in text for text in bars))
        self.assertLessEqual(max(c.args[3] for c in book.c.rect.call_args_list), 56)
        text = [c.args[2] for c in book.c.drawString.call_args_list]
        self.assertIn("单位：人　口径：到场人数", text)
        self.assertIn("限制：只描述人数；不超过两句", text)
        book = self.chart(unit="%", basis={"甲": "在校生", "乙": "毕业生"}, data=[["甲", [10, 20]], ["乙", [30, 40]]])
        self.assertIn("30%", [c.args[2] for c in book.c.drawCentredString.call_args_list])
        self.assertIn("单位：%　分母：甲：在校生；乙：毕业生", [c.args[2] for c in book.c.drawString.call_args_list])
        self.assertEqual(self.chart(shape="pie", unit="%", data=[["甲", 30], ["乙", 70]]).c.wedge.call_count, 2)

    def test_invalid_charts_do_not_become_percentages(self):
        for override in (dict(unit=""), dict(basis=""), dict(constraints=None), dict(constraints=[" "]),
                         dict(basis={"甲": "缺乙"}), dict(data=[["甲", [12]]]), dict(unit="%"),
                         dict(data=[["甲", [1, float("nan")]]]), dict(data=[["甲", [1, True]]]),
                         dict(shape="pie", unit="%", data=[["甲", 10], ["乙", 20]]),
                         dict(shape="pie", unit="%", data=[["甲", 40], ["乙", 60]],
                              basis={"甲": "在校生", "乙": "毕业生"})):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.chart(**override)

    def test_term_quiz_must_have_space_and_a_nonempty_explanation(self):
        spec = booklet()
        spec["terms"]["T"] = dict(zh="纸船", en="paper boats", help="复数")
        quiz = dict(type="term_quiz", ids=["T"])
        spec["pages"][0]["blocks"].append(quiz)
        spec["pages"][1]["blocks"].append(dict(type="term_key", ids=["T"]))
        for n in (True, 0, -2, 100):
            quiz["columns"] = n
            with self.subTest(columns=n), self.assertRaises(ValueError):
                render(spec)
        quiz["columns"] = 2
        spec["terms"]["T"]["help"] = " "
        with self.assertRaises(ValueError):
            render(spec)

    def test_one_token_cannot_overflow_a_narrow_column(self):
        spec = booklet()
        spec["terms"] = {f"T{i}": dict(zh="国际化", en="internationalization", help="名词") for i in range(6)}
        for part, kind in zip(spec["pages"], ("term_quiz", "term_key")):
            part["blocks"].append(dict(type=kind, ids=list(spec["terms"]), columns=6))
        with self.assertRaises(ValueError):
            render(spec)
        for part in spec["pages"]:
            part["blocks"][-1]["columns"] = 2
        self.assertEqual(len(render(spec).keys), 8)

    def test_cue_examples_and_answer_only_papers_are_checked_before_rendering(self):
        for field in ("cue", "chart", "glossary", "title"):
            spec = booklet()
            other = "Other birds fly."
            if field == "cue":
                spec["sentences"]["S1"]["cue"] = other
            elif field == "chart":
                spec["pages"][0]["blocks"].append(dict(type="chart", title="鸟", shape="bar", unit="只",
                    data=[["数", [10]]], labels=["2020"], basis="总数", constraints=[other]))
            elif field == "glossary":
                spec["glossary"]["boats"] = other
            else:
                spec["pages"][0]["title"] = other
            with self.subTest(field=field), self.assertRaises(ValueError):
                render(spec)
        spec = booklet()
        spec["pages"].pop(0)
        with self.assertRaises(ValueError):
            render(spec)

    def test_keys_are_typed_and_extra_illustrations_do_not_require_an_extra_question(self):
        spec = booklet()
        spec["pages"][0]["blocks"].pop()
        spec["coverage"] = {"P1": ["W1", "S1"], "P2": ["W1"]}
        self.assertEqual(render(spec).keys, {"W1": 2, "S1": 2})
        for kind in ("diagrams", "term_key"):
            spec = booklet()
            spec["sentences"]["W1"] = spec["sentences"]["S1"]
            spec["terms"]["W1"] = dict(zh="船", en="boats", help="复数")
            spec["pages"][1]["blocks"][0] = dict(type=kind, ids=["W1"])
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                layout.validate_spec(spec)
        spec = booklet()
        spec["pages"][1]["blocks"][-1] = dict(type="written_key", id="S1", text=TEXT)
        with self.assertRaises(ValueError):
            layout.validate_spec(spec)

    def test_every_coverage_id_is_known_and_every_exercise_has_a_unit(self):
        spec = booklet()
        for coverage in (None, [], {}, {"P": "W1"}, {"P": []}, {"P": ["W1", None]},
                         {"P": ["W1", "S1", "unknown"]}, {"P": ["W1"]}, {"P": ["W1", []]}):
            spec["coverage"] = coverage
            with self.subTest(coverage=coverage), self.assertRaises(ValueError):
                layout.validate_spec(spec)
        spec["coverage"] = {"P": ["W1"], "Q": ["S1", "W1"]}
        layout.validate_spec(spec)
        spec["pages"][0]["blocks"].pop()
        spec["coverage"] = {"P": ["W1"], "Q": ["S1"]}
        with self.assertRaises(ValueError):
            layout.validate_spec(spec)

    def test_unknown_blocks_and_missing_references_stop_before_the_canvas(self):
        for block in (None, {}, {"type": []}, {"type": "mystery"}, {"type": "term_quiz", "ids": ["T2"]},
                      {"type": "sentence_quiz", "ids": ["S2"]}):
            spec = booklet()
            spec["pages"][0]["blocks"].append(block)
            with self.subTest(block=block), self.assertRaises(ValueError):
                render(spec)
        layout.new_canvas.assert_not_called()

    def test_explicit_answers_and_verbatim_keys_do_not_belong_on_the_exercise_page(self):
        for text in ("Q31: D", "正确答案是Ｄ", "Answer: B", "paper boats"):
            spec = booklet()
            spec["pages"][0]["blocks"].append(dict(type="note", text=text))
            with self.subTest(text=text), self.assertRaises(ValueError):
                layout.validate_spec(spec)
        for ident in ("正确答案是D", "paper-boats", "paper_boats"):
            spec = booklet()
            for section in spec["pages"]:
                section["blocks"][0]["id"] = ident
            with self.subTest(ident=ident), self.assertRaises(ValueError):
                layout.validate_spec(spec)

    def test_matching_sentence_and_term_keys_cannot_be_used_as_prompts(self):
        for field in ("cue", "zh"):
            for text in (TEXT, "提示：PAPER  boats float", "请先核对：答案是D"):
                spec = booklet()
                spec["sentences"]["S1"][field] = text
                with self.subTest(field=field, text=text), self.assertRaisesRegex(ValueError, "预先给出答案"):
                    layout.validate_spec(spec)
        for word, translation in (("toy boats", "toy boats"), ("toy boats", "抓住 toy boats 这个短语"),
                                  ("boats", "boats"), ("boats", "请先核对：答案是D")):
            spec = booklet()
            spec["terms"]["T1"] = dict(en=word, zh=translation, help="复数")
            for section, kind in zip(spec["pages"], ("term_quiz", "term_key")):
                section["blocks"].append(dict(type=kind, ids=["T1"]))
            with self.subTest(word=word, translation=translation), self.assertRaisesRegex(ValueError, "预先给出答案"):
                layout.validate_spec(spec)
        layout.new_canvas.assert_not_called()

    def test_cover_and_exercise_annotations_are_checked_even_without_a_numbered_block(self):
        for field in ("part", "title", "note"):
            spec = booklet()
            cover = page("封面")
            cover[field] = "Q31: D"
            spec["pages"].insert(0, cover)
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "预先给出答案"):
                layout.validate_spec(spec)
        for field in ("text", "guide", "note", "label"):
            for leak in ("请先核对：答案是D", "可直接写 paper boats", "可直接写 'paper boats'", "提示：Answer: B"):
                spec = booklet()
                blocks = spec["pages"][0]["blocks"]
                if field in ("note", "label"):
                    blocks.insert(0, dict(type=field, text=leak))
                else:
                    blocks[0][field] = leak
                with self.subTest(field=field, leak=leak), self.assertRaisesRegex(ValueError, "预先给出答案"):
                    layout.validate_spec(spec)

    def test_partial_terms_unrelated_hints_and_post_exercise_notes_remain_available(self):
        spec = booklet()
        spec["pages"].insert(0, page("封面", dict(type="note", text="先做题，再翻页核对。")))
        _, exercise, solution = spec["pages"]
        exercise["note"] = "检查：答案是D吗？"
        exercise["blocks"][0].update(text="Write a phrase.", guide="newspaper boats / paper boatswain")
        spec["sentences"]["S1"]["cue"] = "Use boats as the subject."
        spec["terms"]["T1"] = dict(en="boats", zh="小船的复数", help="复数")
        exercise["blocks"].append(dict(type="term_quiz", ids=["T1"]))
        solution.update(title="Q31: D", note="请先核对：答案是D")
        solution["blocks"].insert(0, dict(type="note", text="可直接写 paper boats"))
        solution["blocks"].append(dict(type="term_key", ids=["T1"]))
        spec["pages"].append(page("答后核对", dict(type="note", text="请先核对：答案是D")))
        book = render(spec)
        self.assertEqual(book.keys, {"W1": 3, "S1": 3, "T1": 3})
        printed = [call.args[2] for call in book.c.drawString.call_args_list]
        self.assertIn("可直接写 paper boats", printed)
        self.assertIn("请先核对：答案是D", printed)

    def test_legacy_word_groups_instructions_and_explicit_chart_units(self):
        spec = booklet()
        sentence = spec["sentences"]["S1"]
        sentence.update(rows=[[[TEXT, "纸船漂浮。", "主谓", {"float": "漂浮"}]]], edges=[])
        spec["pages"][0]["blocks"][0].update(text="Write the phrase.", guide="Use two words.")
        spec["pages"][0]["blocks"].append(dict(
            type="chart", shape="bars", title="调查", basis="到场人数（%）",
            labels=[2020, 2021], data=[["甲", [40, 60]]]))
        book = render(spec)
        self.assertIn("40%", [call.args[2] for call in book.c.drawCentredString.call_args_list])
        chart = spec["pages"][0]["blocks"][-1]
        chart["basis"] = "单位：人；口径：到场人数"
        self.assertEqual(layout.chart_details(chart)[1:], ("", 60))
        chart["basis"] = "到场人数"
        with self.assertRaises(ValueError):
            layout.chart_details(chart)
        chart["unit"] = "percentage points"
        self.assertEqual(layout.chart_details(chart)[1:], ("", 60))
        chart.update(unit="%", shape="pie", data=[["甲", 100]], basis={"甲": []})
        with self.assertRaises(ValueError):
            layout.chart_details(chart)
        for malformed in (None, {"甲": 1}, "12", [], ["甲", 1, 2]):
            chart["data"] = [malformed]
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                layout.chart_details(chart)

    def test_labelled_lowercase_examples_require_an_illustration(self):
        for text in ("例句：other boats sink.", "Example: other boats sink."):
            spec = booklet()
            spec["pages"][1]["blocks"].append(dict(type="note", text=text))
            with self.subTest(text=text), self.assertRaises(ValueError):
                layout.validate_spec(spec)

    def test_existing_renderer_arguments_and_json_receipt_preserve_a_previous_output_on_error(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "paper.json"
            output = Path(folder) / "proof.pdf"
            spec = dict(booklet(), coverage={"P": ["W1", "S1"]})
            source.write_text(json.dumps(spec))
            def fake_canvas(stream):
                canvas = MagicMock()
                canvas.save.side_effect = lambda: stream.write(b"synthetic proof")
                return canvas
            layout.new_canvas.side_effect = fake_canvas
            self.enterContext(patch.object(layout, "fonts"))
            self.enterContext(patch.object(sys, "argv", [layout.__file__, str(source), str(output)]))
            with redirect_stdout(io.StringIO()) as result:
                layout.main()
            self.assertEqual(json.loads(result.getvalue()), {"pages": 2, "answer_pages": {"W1": 2, "S1": 2}})
            self.assertEqual(output.read_bytes(), b"synthetic proof")
            spec["coverage"]["P"].append("unknown")
            source.write_text(json.dumps(spec))
            output.write_bytes(b"prior proof")
            with self.assertRaises(ValueError):
                layout.main()
            self.assertEqual(output.read_bytes(), b"prior proof")
            self.assertEqual(set(Path(folder).iterdir()), {source, output})


class PaperTests(unittest.TestCase):
    def setUp(self):
        fake_layout(self)
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state = self.root / "intake"
        self.directory = self.state / "evening-feedback" / DAY
        self.ledger = self.directory / "paper-recall.json"
        self.runtime = self.root / "articles-fixture"
        install_cold_fixture(self, self.root)
        self.enterContext(patch.object(workspace, "RUNTIME", self.runtime))
        self.enterContext(patch.object(paper, "ROOT", self.root))
        self.enterContext(patch.object(paper, "STATE", self.state))
        self.enterContext(patch.object(paper, "PRINTER", self.root / "fake-printer"))
        self.enterContext(patch.object(paper, "call", side_effect=self.fake_call))
        self.enterContext(patch.object(paper.subprocess, "run", side_effect=AssertionError("no real commands")))
        self.renderer = self.root / "english_pipeline/recall_booklet.py"
        self.renderer.parent.mkdir()
        self.renderer.write_text("synthetic renderer")
        self.source = dict(source_id="SYN-ARTICLE", source_kind="article", source_hash="a"*64, unit_id="S01",
                           sentence_id="S01", answer_exposure="answer_free", source_sentence=TEXT)
        _, receipt = create_conversation_package(self.state, dict(
            capture_mode="independent_unit", study_date=DAY, occurred_at=DAY+"T12:00:00+08:00",
            thread_ref="synthetic", idempotency_key="test", segment_key="test", source=self.source,
            conversation=[dict(role="user", content="纸船", created_at=DAY+"T12:00:00+08:00")]))
        self.pid = receipt["package_id"]
        self.package = {**self.source, "package_id": self.pid, "sha256": receipt["package_sha256"]}
        self.scope = dict(study_date=DAY, receipts=["receipt-one"], pending={}, packages=[self.package])
        self.enterContext(patch.object(paper, "collect_day", return_value=self.scope))
        self.spec = booklet()
        self.spec["coverage"] = {self.pid: ["W1", "S1"]}
        self.args = SimpleNamespace(day=DAY, command="submit", wait=0, replace_proof=False, manual_duplex=False,
                                    content=self.cold_root / "source.json", workdir=self.cold_root / "paper",
                                    pdf_python="fake-python", reviewed_proof=None, paper_reloaded=False)
        self.jobs, self.calls = [], []
        self.counts, self.status_error, self.lost_reply = None, False, False
        self.observation = "awaiting_observation"
        self.refresh()

    def refresh(self):
        self.scope["scope_sha256"] = object_sha256([self.scope["packages"], self.scope["receipts"]])
        self.spec["scope_sha256"] = self.scope["scope_sha256"]
        index = self.root / "review/personalized" / DAY / "index.html"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_text("current synthetic feedback")
        atomic_write_json(self.directory / "current.json", dict(
            status="READY", study_date=DAY, writer_receipts=self.scope["receipts"],
            brief=[{"title": "Synthetic summary", "units": 1}],
            scope_sha256=self.scope["scope_sha256"], page=str(index), page_sha256=file_sha256(index)))

    def fake_call(self, cmd):
        if cmd[0] == "fake-python":
            self.calls.append("render")
            book = render(load_json(Path(cmd[2])))
            pdf = Path(cmd[3])
            pdf.write_bytes(b"synthetic-pdf")
            result = dict(pages=book.page, answer_pages=book.keys)
            if "--manual-duplex" in cmd:
                for side in ("front", "back"):
                    path = pdf.with_name(side+".pdf")
                    path.write_bytes(side.encode())
                    result[side] = str(path)
            return result
        self.assertEqual(cmd[1], str(self.root / "fake-printer"))
        action, path = cmd[2], Path(cmd[3])
        self.calls.append(action)
        if action == "prepare":
            folder = Path(cmd[-1]) / ("proof-" + str(self.calls.count("prepare")))
            folder.mkdir()
            sheets = 1 if self.args.manual_duplex else 2
            (folder / "physical.urf").write_bytes(b"bitmap")
            for n in range(1, sheets+1):
                for prefix in ("sheet", "read"):
                    (folder / f"{prefix}-{n:03}.png").write_bytes(f"{prefix}-{n}".encode())
            atomic_write_json(folder / "proof.json", dict(
                operation=folder.name, document=str(path), pdf_sha256=file_sha256(path),
                urf_sha256=file_sha256(folder / "physical.urf"), copies=1, media="A4", sides="one-sided",
                pages=[{"synthetic": i} for i in range(sheets)]))
            return {"sheets": sheets, "prepared": str(folder)}
        receipt = path / "job.json"
        if action == "submit":
            self.assertFalse(receipt.exists(), "a submitted job must never be sent again")
            native = dict(operation=path.name, phase="submitted", job_id=90+self.calls.count("submit"))
            atomic_write_json(receipt, native)
            if self.lost_reply:
                raise ValueError("lost native reply")
            return native
        self.assertEqual(action, "status")
        if self.status_error:
            raise ValueError("native job identity unknown")
        native = load_json(receipt)
        count = str(len(load_json(path / "proof.json")["pages"]))
        impressions, sheets = self.counts or (count, count)
        native.update(phase="completed", counter_check="verified", physical_confirmation=self.observation,
                      receipt={"job-impressions-completed": impressions, "job-media-sheets-completed": sheets})
        atomic_write_json(receipt, native)
        return native

    def plan(self):
        return paper.plan(DAY, self.directory, self.jobs)

    def prepare(self):
        atomic_write_json(self.args.content, self.spec)
        return paper.prepare(self.args, self.plan(), self.directory, self.jobs)

    def finish(self):
        self.jobs = load_json(self.ledger)["jobs"]
        return paper.finish(self.args, self.directory, self.jobs)

    def reviewed(self):
        job = self.prepare()["job"]
        self.args.reviewed_proof = job["proof_sha256"]
        return job

    def test_missing_foreign_and_withdrawn_sources_stop_before_layout(self):
        for change in ("foreign", "wrong_unit", "extra", "hidden_answer", "sentence", "withdrawn", "wrong_day"):
            spec, p = deepcopy(self.spec), deepcopy(self.package)
            if change == "foreign":
                spec["pages"][0]["blocks"][0]["source"] = {"package_id": "other-batch"}
            elif change == "wrong_unit":
                spec["sentences"]["S1"]["unit_id"] = "S02"
            elif change == "extra":
                spec["pages"][1]["blocks"].append(dict(type="written_key", id="EXTRA", text="other"))
            elif change == "hidden_answer":
                spec["pages"][1]["blocks"].append(dict(type="note", text="Q23: D"))
            elif change == "sentence":
                s = spec["sentences"]["S1"]
                s["en"] = spec["pages"][1]["blocks"][1]["text"] = "Other boats float."
                s["rows"][0][0][0] = "Other boats"
                spec["glossary"]["other"] = "其他"
            elif change == "withdrawn":
                p["withdrawn_episodes"] = ["episode"]
            else:
                spec["study_date"] = "2099-03-05"
            with self.subTest(change=change), self.assertRaises(ValueError):
                paper.check_sources(spec, dict(self.plan(), packages=[p]))
        self.assertEqual(self.calls, [])

    def test_author_and_output_must_be_in_verified_cold_storage(self):
        original = self.args.content
        self.args.content = self.root / "unapproved.json"
        with self.assertRaises(ValidationError):
            paper.prepare(self.args, self.plan(), self.directory, self.jobs)
        self.args.content = original
        self.args.workdir = self.root / "unapproved"
        with self.assertRaises(ValidationError):
            self.prepare()
        self.assertFalse(self.args.workdir.exists())
        self.assertEqual(self.calls, [])

    def test_new_variants_and_figures_need_a_verifiable_source(self):
        s = self.spec["sentences"]["S1"]
        s["en"] = self.spec["pages"][1]["blocks"][1]["text"] = "Other boats float."
        s["rows"][0][0][0] = "Other boats"
        self.spec["glossary"]["other"] = "其他"
        s["source"] = dict(package_id=self.pid, quote=TEXT)
        with self.assertRaises(ValueError):
            paper.check_sources(self.spec, self.plan())
        s["source"]["authored_variant"] = True
        self.assertEqual(set(paper.check_sources(self.spec, self.plan())), {self.pid})
        image = self.cold_root / "figure.png"
        image.write_bytes(b"synthetic-figure")
        block = dict(type="figure", path=str(image))
        self.spec["pages"][0]["blocks"].insert(0, block)
        with self.assertRaises(ValueError):
            paper.check_sources(self.spec, self.plan())
        block["source"] = {**s["source"], "figure_sha256": file_sha256(image)}
        self.assertEqual(set(paper.check_sources(self.spec, self.plan())), {self.pid})
        image.write_bytes(b"different-figure")
        with self.assertRaises(ValueError):
            paper.check_sources(self.spec, self.plan())
        self.assertEqual(self.calls, [])

    def test_terms_use_whole_forms_in_the_actual_package(self):
        self.spec["terms"]["T"] = dict(zh="纸", en="paper", help="名词")
        self.spec["coverage"][self.pid].append("T")
        self.spec["pages"][0]["blocks"].append(dict(type="term_quiz", ids=["T"]))
        self.spec["pages"][1]["blocks"].append(dict(type="term_key", ids=["T"]))
        self.assertEqual(set(paper.check_sources(self.spec, self.plan())), {self.pid})
        self.spec["terms"]["T"]["en"] = "ape"
        with self.assertRaises(ValueError):
            paper.check_sources(self.spec, self.plan())

    def test_each_shared_written_key_needs_evidence_in_every_covered_package(self):
        for unit, text in (("S02", "Other birds fly."), ("S01", TEXT)):
            source = dict(self.source, unit_id=unit, sentence_id=unit, source_sentence=text)
            _, receipt = create_conversation_package(self.state, dict(
                capture_mode="independent_unit", study_date=DAY, occurred_at=DAY+"T12:05:00+08:00",
                thread_ref=unit, idempotency_key="second-"+unit, segment_key="second-"+unit, source=source,
                conversation=[dict(role="user", content="回忆", created_at=DAY+"T12:05:00+08:00")]))
            pid = receipt["package_id"]
            self.scope["packages"] = [self.package, dict(source, package_id=pid, sha256=receipt["package_sha256"])]
            self.spec["coverage"] = {self.pid: ["W1", "S1"], pid: ["W1"]}
            self.refresh()
            if unit == "S02":
                with self.assertRaises(ValueError):
                    self.prepare()
                self.assertEqual(self.calls, [])
            else:
                self.assertEqual(set(self.prepare()["job"]["packages"]), {self.pid, pid})

    def test_missing_prompts_and_answer_bearing_identifiers_stop_before_output(self):
        saved = deepcopy(self.spec)
        self.spec["pages"] = self.spec["pages"][1:]
        with self.assertRaises(ValueError):
            self.prepare()
        self.spec = saved
        for label in ("Q31: D", "正确答案是D"):
            self.spec["coverage"][self.pid][0] = label
            for part in self.spec["pages"]:
                part["blocks"][0]["id"] = label
            with self.subTest(label=label), self.assertRaises(ValueError):
                self.prepare()
        self.assertEqual(self.calls, [])

    def question(self, permission="review", epoch="epoch", unit="Q31"):
        self.package.update(question_id="Q31", unit_id="Q31", source_kind="question", answer_exposure="protected")
        self.spec.update(coverage={self.pid: ["W1"]}, sentences={})
        self.spec["pages"] = [page("练习", dict(type="question", id="W1", text="回忆本题", lines=1)),
                              page("答案", dict(type="written_key", id="W1", text="B" if permission == "answer" else "Q31: B"))]
        self.refresh()
        binding = dict(source_id=self.source["source_id"], source_hash=self.source["source_hash"], record_sha256="r")
        article = dict(binding=binding, source_version=object_sha256(binding), sections={"Q31": {}})
        self.enterContext(patch.object(workspace, "read_article", return_value=article))
        grant = dict(permission=permission, source_binding=binding, unit=unit, message_id="user-intent")
        section = dict(grant=grant, blocks=[dict(role="answer", actor="source", text="B", grant=object_sha256(grant))])
        with workspace.database(self.runtime, binding["source_id"], write=True, create=True) as db:
            rev = db.execute("SELECT count(*) FROM revisions").fetchone()[0]+1
            state = dict(entity_key=binding["source_id"], originals=["Q31"], attempt_id="attempt", access_epoch=epoch,
                         source_version=article["source_version"], sections={"Q31": rev},
                         section_hashes={"Q31": object_sha256(section)})
            db.execute("INSERT INTO sections VALUES (?,?,?)", ("Q31", rev, json.dumps(section)))
            db.execute("INSERT INTO revisions VALUES (?,?,?,?,?,?,?,?,?)",
                       (rev, "attempt", epoch, f"op-{rev}", "hash", json.dumps(state), "session", "turn", 0))

    def test_current_grant_is_exact_and_verdict_is_not_an_answer(self):
        for permission, unit in (("verdict", "Q31"), ("review", "Q32")):
            self.question(permission, unit=unit)
            with self.subTest(permission=permission, unit=unit):
                refused = self.prepare()
                self.assertEqual(refused["status"], "NO_PRINTABLE_UNITS")
                self.assertEqual(refused["withheld"], {self.pid: "question_scope_unavailable"})
                with self.assertRaises(ValueError):
                    paper.check_sources(self.spec, dict(refused, packages=[self.package]))
        self.question("review")
        for answer in ("Q32: D", "Q31: A"):
            self.spec["pages"][1]["blocks"][0]["text"] = answer
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                self.prepare()
        self.question("answer")
        self.spec["pages"][1]["blocks"][0]["usage"] = "解释"
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(self.calls, [])
        self.question("answer")
        self.reviewed()
        self.assertEqual(self.finish()["status"], "PRINTED")

    def test_review_rejects_conflicting_prose_and_front_page_choices(self):
        self.question("review")
        prompt = self.spec["pages"][0]["blocks"][0]
        key = self.spec["pages"][1]["blocks"][0]
        for answer in ("正确答案是 A，因为上下文支持。", "B，正确答案是 A", "The correct answer is A"):
            key["text"] = answer
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                self.prepare()
        key["text"] = "正确答案是 B，因为上下文支持。"
        for guide in ("B", "Ｂ", "(B)", "Q31: B", "正确答案是 B"):
            prompt["guide"] = guide
            with self.subTest(guide=guide), self.assertRaises(ValueError):
                self.prepare()
        del prompt["guide"]
        self.assertEqual(self.calls, [])
        self.assertEqual(self.prepare()["status"], "INSPECT_SHEETS")

    def test_locked_neighbor_is_not_covered_or_reported_as_printed(self):
        locked = dict(self.package, package_id="fixture-locked", source_id="SYN-OTHER",
                      question_id="Q35", source_kind="question", answer_exposure="protected")
        self.scope["packages"].append(locked)
        self.refresh()
        planned = self.plan()
        self.assertEqual(planned["packages"], [self.package])
        self.assertEqual(planned["withheld"], {"fixture-locked": "question_scope_unavailable"})
        self.reviewed()
        self.assertEqual(self.finish()["job"]["packages"], [self.pid])
        self.assertEqual(self.plan()["status"], "NO_PRINTABLE_UNITS")
        self.assertEqual(self.plan()["withheld"], planned["withheld"])

    def test_later_batch_does_not_change_existing_proof_or_print_twice(self):
        prepared = self.reviewed()
        new = dict(self.package, package_id="new-batch")
        self.scope["packages"].append(new)
        self.scope["receipts"] = [*self.scope["receipts"], "receipt-two"]
        self.refresh()
        job = self.finish()["job"]
        self.assertEqual(job["packages"], [self.pid])
        self.assertEqual(job["writer_receipts"], ["receipt-one"])
        self.assertEqual(job["scope_sha256"], prepared["scope_sha256"])
        self.assertEqual(self.plan()["packages"], [new])
        self.assertEqual(self.calls.count("submit"), 1)

    def test_stale_feedback_or_different_day_cannot_be_reused(self):
        current = self.directory / "current.json"
        original = load_json(current)
        for field, value in (("study_date", "2099-03-03"), ("writer_receipts", ["other"]),
                             ("page", str(self.root / "different")), ("page_sha256", "old")):
            with self.subTest(field=field):
                atomic_write_json(current, {**original, field: value})
                self.assertEqual(self.plan()["status"], "AWAITING_EVENING_FEEDBACK")
        self.assertEqual(self.calls, [])

    def test_republished_feedback_in_the_same_scope_invalidates_the_proof(self):
        self.reviewed()
        self.calls.clear()
        current = self.directory / "current.json"
        old = load_json(current)
        page_path = Path(old["page"])
        page_path.write_text("revised feedback under the same writer receipt")
        atomic_write_json(current, dict(old, page_sha256=file_sha256(page_path)))
        with self.assertRaises(ValueError):
            self.finish()
        self.assertEqual(self.calls, [])
        self.args.replace_proof = True
        self.reviewed()
        self.assertEqual(self.finish()["status"], "PRINTED")

    def test_revocation_or_new_attempt_after_proof_prevents_any_dispatch(self):
        self.question()
        self.reviewed()
        self.calls.clear()
        for permission, epoch in (("verdict", "changed"), ("review", "new")):
            self.question(permission, epoch=epoch)
            with self.subTest(permission=permission, epoch=epoch), self.assertRaises(ValueError):
                self.finish()
            self.assertEqual(self.calls, [])
        self.assertEqual(load_json(self.ledger)["jobs"][0]["phase"], "prepared")

    def test_unreviewed_or_replaced_proof_cannot_print_and_replay_has_no_second_send(self):
        instructions = self.prepare()
        first = instructions["job"]
        self.assertNotIn("reviewed_proof_sha256", first)
        self.assertEqual([Path(path).name for path in instructions["inspect"]],
                         ["sheet-001.png", "read-001.png", "sheet-002.png", "read-002.png"])
        self.assertEqual(instructions["after_inspection_argv"][-2:], ["--reviewed-proof", first["proof_sha256"]])
        self.assertEqual(self.finish()["status"], "INSPECT_SHEETS")
        self.args.replace_proof = True
        other = self.prepare()["job"]
        self.assertNotEqual(first["prepared"], other["prepared"])
        self.args.reviewed_proof = first["proof_sha256"]
        self.assertEqual(self.finish()["status"], "INSPECT_SHEETS")
        self.assertNotIn("submit", self.calls)
        self.args.reviewed_proof = other["proof_sha256"]
        result = self.finish()
        self.assertEqual(result["status"], "PRINTED")
        self.assertEqual(self.finish(), result)
        self.assertEqual(self.calls.count("submit"), 1)
        self.assertEqual(result["job"]["reviewed_proof_sha256"], other["proof_sha256"])
        self.assertEqual(result["job"]["answer_pages"], {"W1": 2, "S1": 2})
        self.assertEqual(result["job"]["coverage"], self.spec["coverage"])
        self.assertEqual(result["job"]["writer_receipts"], self.scope["receipts"])
        feedback = result["job"]["feedback"]
        self.assertEqual(feedback["brief"], [{"title": "Synthetic summary", "units": 1}])
        self.assertEqual(file_sha256(Path(feedback["page"])), feedback["page_sha256"])
        self.assertEqual(file_sha256(Path(result["job"]["pdf"])), result["job"]["pdf_sha256"])
        self.assertEqual(self.plan()["latest_job"], result["job"])

    def test_each_physical_preview_and_source_is_bound_to_the_review(self):
        job = self.reviewed()
        for path in [Path(job["prepared"]) / name for name in ("sheet-002.png", "read-001.png", "physical.urf")] + [
                Path(job["author_copy"]), Path(job["author"]), Path(job["pdf"])]:
            data = path.read_bytes()
            path.write_bytes(data+b"changed")
            with self.subTest(path=path.name), self.assertRaises(ValueError):
                self.finish()
            path.write_bytes(data)
        self.assertNotIn("submit", self.calls)

    def test_existing_native_receipt_is_queried_first_even_without_hot_id(self):
        folder = Path(self.reviewed()["prepared"])
        self.calls.clear()
        atomic_write_json(folder / "job.json", dict(phase="submitting", operation=folder.name))
        self.status_error = True
        self.assertEqual(self.finish()["status"], "CHECK_JOB")
        self.assertEqual(self.calls, ["status"])
        self.status_error = False
        self.assertEqual(self.finish()["status"], "CHECK_JOB")
        atomic_write_json(folder / "job.json", dict(phase="submitted", operation=folder.name, job_id=17))
        self.assertEqual(self.finish()["job"]["job_id"], 17)
        self.assertEqual(self.calls, ["status"]*3)

    def test_original_operation_and_uncertain_dispatch_survive_a_missing_native_file(self):
        folder = Path(self.reviewed()["prepared"])
        self.calls.clear()
        receipt = folder / "job.json"
        atomic_write_json(receipt, dict(phase="submitted", operation="other", job_id=712))
        self.assertEqual(self.finish()["status"], "CHECK_JOB")
        receipt.rename(folder / "missing-native-fixture.json")
        self.assertEqual(self.finish()["status"], "CHECK_JOB")
        self.assertEqual(self.calls, [])

    def test_legacy_submission_recovers_without_a_new_review_or_resend(self):
        folder = self.cold_root / "legacy"
        atomic_write_json(folder / "proof.json", dict(pages=[{}, {}]))
        atomic_write_json(folder / "job.json", dict(phase="submitted", operation="past", job_id=19))
        atomic_write_json(self.ledger, {"jobs": [dict(prepared=str(folder), sheets=2, phase="prepared")]})
        result = self.finish()
        self.assertEqual(result["status"], "PRINTED")
        self.assertEqual(result["job"]["job_id"], 19)
        self.assertEqual(self.calls, ["status"])
        self.assertEqual(self.finish(), result)
        self.assertEqual(self.calls, ["status"])

    def test_legacy_completed_front_never_recommends_replacing_or_resending_it(self):
        front, back = self.cold_root / "legacy-front", self.cold_root / "legacy-back"
        atomic_write_json(front / "job.json", dict(phase="completed", job_id=11))
        atomic_write_json(back / "proof.json", dict(operation="back"))
        old = dict(prepared=str(front), back_prepared=str(back), sheets=2, manual_duplex=True,
                   front_phase="completed", front_job_id=11, phase="awaiting_paper_reload",
                   content_sha256="old-digest", pdf=str(self.cold_root / "original.pdf"))
        atomic_write_json(self.ledger, {"jobs": [old]})
        self.args.paper_reloaded = True
        result = self.finish()
        self.assertEqual((result["status"], result["reason"]), ("CHECK_JOB", "LEGACY_DUPLEX_BACK_UNVERIFIED"))
        self.assertEqual(result["originals_to_verify"]["front_receipt"], str(front / "job.json"))
        self.assertEqual(result["originals_to_verify"]["back_proof"], str(back / "proof.json"))
        self.assertNotIn("next_action", result)
        self.assertEqual(self.calls, [])
        self.assertEqual(load_json(self.ledger)["jobs"], [old])

    def test_lost_submit_reply_recovers_without_a_second_send(self):
        job = self.reviewed()
        self.calls.clear()
        self.lost_reply = True
        self.status_error = True
        self.assertEqual(self.finish()["status"], "CHECK_JOB")
        self.assertEqual(load_json(self.ledger)["jobs"][0]["phase"], "submitting")
        self.args.replace_proof = True
        with self.assertRaises(ValueError):
            self.prepare()
        self.status_error = False
        self.assertEqual(self.finish()["status"], "PRINTED")
        self.assertEqual(self.calls, ["submit", "status", "status"])
        self.assertEqual(self.jobs[-1]["proof_sha256"], job["proof_sha256"])

    def test_known_native_preflight_rejection_permits_one_explicit_retry(self):
        job = self.reviewed()
        reason = "Printer configuration or availability changed since preflight"
        failed = SimpleNamespace(returncode=1, stdout="",
                                 stderr=f"{reason} (history case: submit-{text_sha256(reason)[:12]})\n")
        with patch.object(paper, "call", NATIVE_WRAPPER), patch.object(paper.subprocess, "run", return_value=failed):
            result = self.finish()
        self.assertEqual(result["status"], "PREFLIGHT_REJECTED")
        self.assertEqual(result["job"]["phase"], "prepared")
        self.assertFalse((Path(job["prepared"]) / "job.json").exists())
        self.args.reviewed_proof = None
        self.assertEqual(self.finish()["status"], "PRINTED")
        self.assertEqual(self.finish()["status"], "PRINTED")
        self.assertEqual(self.calls.count("submit"), 1)

    def test_unknown_failure_without_native_receipt_is_never_automatically_retried(self):
        self.reviewed()
        failed = SimpleNamespace(returncode=1, stdout="", stderr="printer not accepting")
        with patch.object(paper, "call", NATIVE_WRAPPER), patch.object(paper.subprocess, "run", return_value=failed):
            self.assertEqual(self.finish()["status"], "CHECK_JOB")
        self.assertEqual(self.finish()["status"], "CHECK_JOB")
        self.assertNotIn("submit", self.calls)
        self.args.replace_proof = True
        with self.assertRaises(ValueError):
            self.prepare()

    def test_rejection_without_a_readable_unchanged_proof_cannot_rearm_dispatch(self):
        job = self.reviewed()
        def lost_proof(cmd):
            (Path(job["prepared"]) / "read-001.png").write_bytes(b"changed")
            raise paper.PreflightRejected("rejection")
        with patch.object(paper, "call", side_effect=lost_proof):
            self.assertEqual(self.finish()["status"], "CHECK_JOB")
        self.assertEqual(self.finish()["status"], "CHECK_JOB")
        self.assertNotIn("submit", self.calls)

    def test_counters_and_physical_observation_remain_distinct(self):
        self.reviewed()
        self.counts = ("2", "1")
        result = self.finish()
        self.assertEqual(result["status"], "CHECK_JOB")
        j = result["job"]
        self.assertEqual((j["phase"], j["cups_phase"], j["counter_check"]), ("check_counters", "completed", "mismatch"))
        self.assertEqual((j["sheets"], j["impressions_completed"], j["sheets_completed"]), (2, 2, 1))
        self.assertEqual(j["physical_confirmation"], "awaiting_observation")
        self.counts = ("2", None)
        j = self.finish()["job"]
        self.assertEqual((j["counter_check"], j["sheets_completed"]), ("unreported", None))
        self.args.command = "status"
        self.observation = "fixture-observed"
        j = self.finish()["job"]
        self.assertEqual(j["physical_confirmation"], self.observation)
        self.assertIsNone(j["sheets_completed"])
        self.assertEqual(self.calls.count("submit"), 1)

    def test_duplex_reuses_one_review_but_waits_for_actual_reload(self):
        self.args.manual_duplex = True
        self.reviewed()
        self.assertEqual(self.finish()["status"], "AWAITING_PAPER_RELOAD")
        self.args.reviewed_proof = None
        self.assertEqual(self.finish()["status"], "AWAITING_PAPER_RELOAD")
        self.assertEqual(self.calls.count("submit"), 1)
        self.args.paper_reloaded = True
        job = self.finish()["job"]
        self.assertEqual(job["phase"], "completed")
        self.assertEqual((job["front_job_id"], job["back_job_id"]), (91, 92))
        for side in ("front", "back"):
            self.assertEqual(job[side+"_impressions_completed"], 1)
            self.assertEqual(job[side+"_sheets_completed"], 1)
            self.assertEqual(job[side+"_physical_confirmation"], "awaiting_observation")
        self.assertEqual(self.calls.count("submit"), 2)

    def test_registry_readback_failure_repairs_only_missing_artifacts(self):
        register = self.cold_api.register_tree
        def broken(path, **kwargs):
            receipt = register(path, **kwargs)
            if path.is_dir():
                atomic_write_json(Path(receipt["receipt_path"]), {"root": "elsewhere"})
            return receipt
        with patch.object(self.cold_api, "register_tree", side_effect=broken):
            result = self.prepare()
        self.assertEqual(result["status"], "REGISTRATION_PENDING")
        before = self.calls.copy()
        job = result["job"]
        self.assertEqual(set(job["registration_due"]), {"proof"})
        self.assertEqual(self.finish()["status"], "INSPECT_SHEETS")
        self.assertEqual(self.calls, before)
        self.assertEqual([r["path"] for r in self.cold_records], [job["author"], job["output"], job["output"]])
        self.args.reviewed_proof = job["proof_sha256"]
        with patch.object(self.cold_api, "register_tree", side_effect=OSError("offline")):
            self.assertEqual(self.finish()["status"], "REGISTRATION_PENDING")
        self.assertEqual(self.plan()["status"], "RESUME_PRINT")
        receipt = self.finish()
        self.assertEqual(receipt["status"], "PRINTED")
        self.assertEqual(self.calls.count("submit"), 1)
        for item in receipt["job"]["registrations"].values():
            self.assertEqual(file_sha256(Path(item["receipt_path"])), item["receipt_sha256"])

    def test_status_registers_only_changed_or_unverified_native_receipts(self):
        self.reviewed()
        job = self.finish()["job"]
        self.assertEqual(len(self.cold_records), 3)
        self.args.command = "status"
        for _ in range(3):
            self.assertEqual(self.finish()["job"]["registrations"], job["registrations"])
        self.assertEqual(len(self.cold_records), 3)
        self.observation = "user_confirmed"
        changed = self.finish()["job"]["registrations"]["front_receipt"]
        self.assertNotEqual(changed["artifact_sha256"], job["registrations"]["front_receipt"]["artifact_sha256"])
        self.assertEqual(len(self.cold_records), 4)
        Path(changed["receipt_path"]).write_text("{}")
        restored = self.finish()["job"]["registrations"]["front_receipt"]
        self.assertNotEqual(restored["receipt_path"], changed["receipt_path"])
        self.assertEqual(restored["artifact_sha256"], changed["artifact_sha256"])
        self.assertEqual(len(self.cold_records), 5)
        self.assertEqual(self.finish()["job"]["registrations"]["front_receipt"], restored)
        self.assertEqual(len(self.cold_records), 5)
        self.assertEqual(self.calls.count("submit"), 1)
