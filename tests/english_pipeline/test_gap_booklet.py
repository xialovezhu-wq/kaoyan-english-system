"""Offline content and pagination checks using synthetic booklet data only."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from english_pipeline import recall_booklet as layout


DAY = "2099-03-04"
TEXT = "Paper boats float."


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
