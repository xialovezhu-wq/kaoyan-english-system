"""Synthetic, local reading lessons. Exercise scope, replay, projections and frozen evidence."""
from copy import deepcopy
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import article_demo as demo, article_figures as figures, article_workspace as workspace
from english_pipeline.article_capture import article_attachments
from english_pipeline.errors import ValidationError
from english_pipeline.lesson_display import REVISION_DIR, inline_revision
from english_pipeline.packages import create_conversation_package, validate_evidence_refs
from english_pipeline.question_scope import language_scope, requested_tabs, review_withdrawn
from english_pipeline.reading_review_evidence import ReadingEvidence
from english_pipeline.util import file_sha256, object_sha256


def diagram(source, meaning):
    return dict(sentence=source, translation=meaning, rows=[[["phrase", source, meaning, "phrase"]]])


def cite(quote, message="now"):
    return dict(message_id=message, quote=quote)


class Lesson(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "synthetic"
        self.repo = self.root / "repo"
        demo.build_material(self.repo)
        self.ctx = demo.conversation(self.root, 0)
        self.key = demo.KEY
        self.state = workspace.apply(self.repo, self.root, self.ctx, dict(
            operation="open", operation_id="open", entity_key=self.key, active_unit_id="Q21",
            originals=["S01", "Q21"]))
        self.article = workspace.read_article(self.repo, self.root, self.key)
        self.sentence = self.article["sections"]["S01"]["text"]
        self.tabs = self.article["sections"]["Q21"]["tabs"]

    def turn(self, text, *prior):
        self.ctx = demo.conversation(self.root, 0, [*prior, ("user", "now", text)])

    def save(self, *changes):
        request = dict(operation="patch", operation_id="patch-" + str(self.state["revision"]),
                       entity_key=self.key, **workspace.scope(self.state),
                       expected_revision=self.state["revision"], changes=list(changes),
                       active_unit_id=changes[-1]["unit"])
        self.state = workspace.apply(self.repo, self.root, self.ctx, request)
        return request

    def page(self):
        return workspace.project(self.repo, self.root, self.key)

    def section(self, unit):
        return next(section for section in self.page()["sections"] if section["id"] == unit)

    def denied(self, *changes):
        before = self.page()
        with self.assertRaises(ValidationError):
            self.save(*changes)
        self.assertEqual(self.page(), before)

    def panel(self, tab, quote):
        return dict(unit="Q21", role="question_language", tab=tab, text="Language only.",
                    evidence=cite(quote), diagram=diagram(self.tabs[tab], {"STEM": "提到了哪个细节？",
                        "A": "椅子", "B": "海", "C": "火车", "D": "月亮"}[tab]))

    def test_verbatim_sentence_stem_and_option_are_language_only(self):
        lesson = ("user", "instruction", "接下来直接讲解我贴的原文。")
        self.turn(self.sentence, lesson)
        grant = dict(unit="S01", role="direct_request", evidence=cite(self.sentence))
        self.denied(dict(grant, role="first_attempt"))
        self.denied(grant)
        self.save(grant, dict(unit="S01", role="figure", data=diagram(self.sentence, "米拉放了一本笔记本。")))
        section = self.section("S01")
        self.assertEqual(section["stage"], "direct_explanation")
        self.assertEqual([b["role"] for b in section["blocks"]], ["figure"])
        for tab in ("STEM", "B"):
            self.turn(self.tabs[tab], lesson)
            self.denied(dict(unit="Q21", role="question_attempt", evidence=cite(self.tabs[tab])))
            self.denied(self.panel("C", self.tabs[tab]))
            self.save(self.panel(tab, self.tabs[tab]))
        blocks = self.section("Q21")["blocks"]
        self.assertEqual([(b["role"], b["tab"]) for b in blocks],
                         [("question_language", "STEM"), ("question_language", "B")])
        self.assertNotIn("SYN-PRIVATE", str(self.page()))

    def test_independent_turn_and_reprotected_source_do_not_infer_permission(self):
        full = dict(unit="S01", role="figure", data=diagram(self.sentence, "米拉放了一本笔记本。"))
        for hold in ("我先自己翻译。", "只给一个提示。", "只记录。", "Let me try first.",
                     "Only give me a hint.", "Please just give me one small hint.", "Give me only a clue.",
                     "I will translate it myself first.", "I’d like to try it on my own first.",
                     "Do not show me the full translation.", "Please don’t explain it yet.", "No translation, please.",
                     "先让我独立完成翻译。", "我只想先自己试一下。", "只给我一点提示。", "先别给我整句译文。"):
            with self.subTest(hold=hold):
                self.turn(self.sentence, ("user", "hold", hold))
                self.denied(dict(unit="S01", role="direct_request", evidence=cite(self.sentence)), full)
                self.turn(self.tabs["A"], ("user", "hold", hold))
                self.denied(self.panel("A", self.tabs["A"]))
                # A clipped positive quote cannot discard a qualification in the same message.
                initial = "Please translate this sentence."
                self.turn(initial + "\n" + hold)
                self.denied(dict(unit="S01", role="direct_request", evidence=cite(initial), extent="sentence"), full)
        self.assertEqual(self.section("S01")["stage"], "before_translation")
        self.assertFalse(self.section("S01")["blocks"])
        self.assertNotIn("米拉放了一本笔记本", str(self.page()))
        self.turn("不要翻译。\n" + self.tabs["A"])
        self.denied(self.panel("A", self.tabs["A"]))
        self.turn("只看原文。")
        self.save(dict(unit="Q21", role="protect"))
        self.turn(self.tabs["A"], ("user", "previous", "只看原文。"))
        self.denied(self.panel("A", self.tabs["A"]))

    def test_a_fresh_full_request_can_follow_one_hint_but_a_local_question_cannot(self):
        hold = ("user", "hold", "Only give me a hint.")
        cue = dict(unit="S01", role="hint", text="Look at so that.")
        for independent in ("I will translate it myself first.", "先让我独立完成翻译。", "Please don’t explain this sentence."):
            self.turn(independent)
            self.denied(dict(unit="S01", role="direct_request", evidence=cite(independent)), cue)
        for decline, clipped in (("Don’t give me a hint.", "give me a hint"), ("不要给我提示。", "给我提示")):
            self.turn(decline)
            self.denied(dict(unit="S01", role="direct_request", evidence=cite(clipped)), cue)
        self.ctx = demo.conversation(self.root, 0, [hold])
        self.save(dict(unit="S01", role="direct_request", extent="point", evidence=cite(hold[2], "hold")), cue)
        self.assertEqual([b["role"] for b in self.section("S01")["blocks"]], ["hint"])
        full = dict(unit="S01", role="figure", data=diagram(self.sentence, "米拉放了一本笔记本。"))
        pasted = dict(unit="S01", role="direct_request", evidence=cite(self.sentence))
        for aside in ("Please explain this word.", "What does ‘translate it’ mean?", "Please explain Q21."):
            self.turn(self.sentence, hold, ("user", "aside", aside))
            self.denied(pasted, full)
        for explicit in ("Please translate the whole sentence now.", "现在请直接翻译整句。"):
            self.turn(self.sentence, hold, ("user", "resume", explicit))
            self.save(pasted, full)
            self.assertIn("figure", [b["role"] for b in self.section("S01")["blocks"]])
        command = "Don't give me a hint. Please explain this sentence now."
        self.turn(command, ("user", "first", "先让我独立完成翻译。"))
        self.save(dict(unit="S01", role="direct_request", extent="sentence", evidence=cite(command)), full)
        self.assertEqual(self.section("S01")["stage"], "direct_explanation")
        self.assertNotIn("first_attempt", [b["role"] for b in self.section("S01")["blocks"]])

    def test_explicit_batch_is_atomic_and_each_current_gloss_keeps_its_label(self):
        self.turn("请解释以下选项：\nA. 我没看懂这个词\nB. 大海")
        a = self.panel("A", "A. 我没看懂这个词")
        b = self.panel("B", "B. 大海")
        self.denied(a)
        self.denied(dict(a, evidence=cite("我没看懂这个词")), b)
        self.denied(a, dict(b, evidence=cite("A. 我没看懂这个词")))
        self.denied(a, {k: v for k, v in b.items() if k != "diagram"})
        request = self.save(a, b)
        self.assertEqual({b["tab"] for b in self.section("Q21")["blocks"]}, {"A", "B"})
        self.assertEqual(workspace.apply(self.repo, self.root, self.ctx, request)["status"], "idempotent")
        self.assertFalse(self.section("Q21")["blocks"][0].get("choice"))

    def test_original_is_never_correction_evidence_and_new_tab_must_be_bilingual(self):
        text = self.tabs["A"]
        self.turn(text)
        panel = self.panel("A", text)
        word = dict(item="chair", source_form="chair", context_meaning="椅子", user_translation="chair",
                    issue="sense", sense_cue="Here it is furniture.")
        panel["diagram"]["rows"][0][0].append({"vocabulary": [word]})
        self.denied(panel)
        partial = self.panel("A", text)
        partial["diagram"].pop("translation")
        partial["diagram"]["translation_protected"] = True
        self.denied(partial)
        self.turn("第22题我选 A。")
        self.denied(dict(unit="Q21", role="question_attempt", evidence=cite("A")))
        self.turn("只给我一个提示，A项是什么意思？")
        self.denied(self.panel("A", "A项是什么意思？"))

    def test_joint_instruction_and_separate_followup_keep_existing_figures(self):
        text = "请翻译题干和 A、B 项。"
        self.turn(text)
        self.denied(self.panel("A", text))
        self.save(*(self.panel(tab, text) for tab in ("STEM", "A", "B")))
        before = {b["tab"]: b["figure"] for b in self.section("Q21")["blocks"]}
        self.assertEqual(self.section("Q21")["active_tab"], "STEM")
        text = "Please explain the tense in option A of Q21."
        self.turn(text)
        self.save(dict(unit="Q21", role="question_language", tab="A", text="Noun.", evidence=cite(text)))
        self.assertEqual({b["tab"]: b["figure"] for b in self.section("Q21")["blocks"]}, before)
        self.denied(self.panel("B", text))
        text = "请解释C项"
        self.turn(text)
        self.denied(dict(unit="Q21", role="question_language", tab="C", text="Noun.", evidence=cite(text)))

    def test_numbered_reported_question_preserves_its_stem_and_option_labels(self):
        stem = "第21题，哪一处细节？选项有："
        self.turn(stem + "\n1. 主席\n2. 大海")
        self.denied(self.panel("A", "1. 主席"))
        self.denied(self.panel("STEM", stem), self.panel("A", "2. 大海"), self.panel("B", "1. 主席"))
        self.save(self.panel("STEM", stem), self.panel("A", "1. 主席"), self.panel("B", "2. 大海"))
        self.assertEqual([b["tab"] for b in self.section("Q21")["blocks"]], ["STEM", "A", "B"])

    def test_legacy_language_block_is_provisional_without_an_original_scope_or_figure(self):
        from english_pipeline.article_sections import new_section, prepare_block, validate_patch
        state = dict(active_unit_id="Q21", start_line=0, access_epoch="initial")
        section = new_section()
        self.turn(self.tabs["B"])
        with self.assertRaises(ValidationError):
            prepare_block(self.ctx, state, section, self.panel("B", self.tabs["B"]), self.article)
        self.turn("翻译 B 项。")
        block = dict(unit="Q21", role="question_language", tab="B", text="Noun.", evidence=cite("翻译 B 项"))
        prepare_block(self.ctx, state, section, block, self.article)
        self.assertEqual(section["blocks"][0]["tab"], "B")
        self.assertIsNone(section["grant"])
        self.assertEqual(state["access_epoch"], "initial")
        with self.assertRaisesRegex(ValidationError, "question_language_diagram_required"):
            validate_patch(self.ctx, state, self.article, [block], {"Q21": section})

    def test_veto_of_a_different_tab_never_requires_its_diagram(self):
        for text, quote in (("别翻译题干，翻译 B 项。", "翻译 B 项"),
                            ("请解释 B 项，不要讲 C 项。", "请解释 B 项"),
                            ("我选 A，翻译 B 项。", "翻译 B 项")):
            self.turn(text)
            self.denied(self.panel("B", quote), self.panel("C", quote))
            self.save(self.panel("B", quote))
            self.assertEqual([(b["role"], b["tab"]) for b in self.section("Q21")["blocks"]],
                             [("question_language", "B")])

    def test_requested_tabs_and_checked_panels_agree_on_bilingual_batches(self):
        for text, expected in (("请翻译题干和所有选项。", list(self.tabs)),
                               ("Please translate the stem and all options.", list(self.tabs)),
                               ("Please translate all four options.", list("ABCD")),
                               ("请翻译四个选项。", list("ABCD")),
                               ("Explain A and B.", list("AB"))):
            with self.subTest(text=text):
                self.turn(text)
                self.assertEqual(requested_tabs(text), set(expected))
                self.assertEqual([t for t in self.tabs if language_scope(text, text, "Q21", t, batch=True)], expected)
                self.assertFalse(any(language_scope(text, text, "Q21", t) for t in self.tabs))
                self.denied(self.panel(expected[0], text))
                self.save(*(self.panel(t, text) for t in expected))
                self.assertNotIn("SYN-PRIVATE", str(self.page()))
                self.assertTrue(all(b["role"] == "question_language" for b in self.section("Q21")["blocks"]))

    def test_only_the_affirmative_request_can_name_a_tab(self):
        for text, quote in (("Please explain option A, not option B.", "Please explain option A"),
                            ("Explain option A but not option B.", "Explain option A"),
                            ("Please explain option A, do not explain option B.", "Please explain option A"),
                            ("I chose option B. Please translate option A.", "Please translate option A"),
                            ("请解释 A 项，不要讲 B 项。", "请解释 A 项")):
            self.turn(text)
            for evidence in (text, quote):
                with self.subTest(text=text, quote=evidence):
                    self.assertEqual(requested_tabs(text), {"A"})
                    self.denied(self.panel("B", evidence))
                    self.save(self.panel("A", evidence))
                    self.assertEqual([b["tab"] for b in self.section("Q21")["blocks"]], ["A"])
        for text in ("Don't explain option A.", "Please explain option A, not option A.",
                     "Please explain why option A is correct.", "I chose option A.",
                     "Q22. Explain option A.", "Please translate all four options for question 22."):
            self.turn(text)
            self.denied(self.panel("A", text))
        self.turn("Q22\nI choose A.")
        self.denied(dict(unit="Q21", role="question_attempt", evidence=cite("A")))
        self.turn("Q21\nI choose A.\nQ22\nI choose B.")
        self.save(dict(unit="Q21", role="question_attempt", evidence=cite("A")))
        self.assertNotIn("SYN-PRIVATE", str(self.page()))

    def test_explicit_holds_and_local_points_are_bound_to_the_same_object(self):
        for text in ("Please don’t explain this sentence.", "Please explain this sentence. Actually, give me a hint only."):
            self.turn(text)
            self.denied(dict(unit="S01", role="direct_request", extent="sentence", evidence=cite(text)),
                        dict(unit="S01", role="figure", data=diagram(self.sentence, "整句译文")))
        def local(word, meaning):
            return dict(unit="S01", role="vocabulary", block_id=word, text=meaning, diagram=diagram(word, meaning))
        text = "What does placed mean?"
        self.turn(text)
        direct = dict(unit="S01", role="direct_request", extent="point", evidence=cite(text))
        self.denied(direct, dict(unit="S01", role="hint", text="Look at so that."), local("placed", "放置"))
        text = "Please explain just one word."
        self.turn(text)
        self.denied(dict(direct, evidence=cite(text)), local("placed", "放置"), local("notebook", "笔记本"))
        self.turn(self.sentence, ("user", "prior", "第21题只给一个提示。"))
        self.save(dict(unit="S01", role="direct_request", evidence=cite(self.sentence)),
                  dict(unit="S01", role="figure", data=diagram(self.sentence, "米拉放下了笔记本。")))

    def test_point_only_checks_plain_text_and_every_embedded_layer(self):
        for local in ("placed 是什么意思？", "What does placed mean?"):
            self.turn(local)
            self.denied(dict(unit="S01", role="direct_request", extent="sentence", evidence=cite(local)),
                        dict(unit="S01", role="figure", data=diagram(self.sentence, "整句译文")))
        request = "只讲 placed 这个词的词义。"
        self.turn(request)
        self.save(dict(unit="S01", role="direct_request", extent="point", evidence=cite(request)))
        full = "米拉在窗旁放了一本笔记本，以便记录她注意到的鸟。"
        for role in ("translation", "structure", "explanation", "hint", "vocabulary"):
            self.denied(dict(unit="S01", role=role, text=full))
        good = dict(unit="S01", role="vocabulary", text="placed = 放置", diagram=diagram("placed", "放置"))
        for bad in (dict(good, text=full), dict(good, diagram=diagram("placed", full)),
                    dict(good, diagram=diagram("notebook", "笔记本")),
                    dict(good, diagram=diagram(self.sentence.rstrip("."), full))):
            self.denied(bad)
        for hidden in ({"note": full}, {"vocabulary": [{"context_meaning": full}]},
                       {"parts": [["placed", "放置", "verb", {"sense_cue": full}]]}):
            data = deepcopy(good)
            data["diagram"]["rows"][0][0].append(hidden)
            self.denied(data)
        self.save(good)
        block, = self.section("S01")["blocks"]
        payload, = figures.SENTENCE_PAYLOAD.findall(figures.read_figure(self.root, block["figure"]).decode())
        self.assertEqual(json.loads(payload)["sentence"], "placed")
        self.assertNotIn(full, payload + str(self.page()))

    def test_one_local_hint_no_reuse_of_unrestricted_blocks(self):
        text = "只给一个提示。"
        self.turn(text)
        cue = dict(unit="S01", role="hint", text="先看 so that 的作用。")
        self.denied(dict(unit="S01", role="direct_request", extent="sentence", evidence=cite(text)))
        self.save(dict(unit="S01", role="direct_request", extent="point", evidence=cite(text)), cue)
        self.denied(dict(cue, block_id="another", text="再看上半句。"))
        self.denied(dict(unit="S01", role="vocabulary", text="放置", diagram=diagram("placed", "放置")))
        with workspace.database(self.root, self.key) as db:
            section = workspace.saved_section(db, workspace.head(db), "S01")
        section["blocks"].append(dict(role="explanation", actor="assistant", id="old", text="OLD-FULL"))
        blocks = workspace.public_blocks(section, self.article["binding"], "S01")
        self.assertEqual([b["text"] for b in blocks], [cue["text"]])

    def test_repair_adds_one_correction_without_losing_the_other(self):
        quote = "米拉摆弄一把小椅子。"
        self.turn(quote)
        first = dict(unit="S01", role="first_attempt", evidence=cite(quote))
        one = dict(item="place", source_form="placed", context_meaning="放置", user_translation="摆弄",
                   issue="sense", sense_cue="A verb of position.")
        two = dict(item="notebook", source_form="notebook", context_meaning="笔记本", user_translation="椅子",
                   issue="sense", sense_cue="An object for writing.")

        def change(*words):
            model = diagram(self.sentence, "米拉把笔记本放在窗边。")
            model["rows"][0][0].append({"vocabulary": list(words)})
            return dict(unit="S01", role="figure", data=model)

        self.save(first, change(one))
        self.denied(change(two))
        self.denied(change(dict(one, sense_cue="Unrelated rewrite."), two))
        self.save(change(one, two))
        block = self.section("S01")["blocks"][-1]
        payload, = figures.SENTENCE_PAYLOAD.findall(figures.read_figure(self.root, block["figure"]).decode())
        self.assertEqual([(p["quote"], p["cue"]) for p in json.loads(payload)["reading_feedback"]],
                         [(w["user_translation"], w["sense_cue"]) for w in (one, two)])

    def review(self):
        text = f"{self.key} Q21 给我答案和解析"
        self.turn(text)
        grant = dict(unit="Q21", role="question_request", permission="review",
                     unlocked_question=self.key + "/Q21", evidence=cite(text))
        self.save(grant)
        return grant

    def test_review_is_scoped_to_one_real_tab(self):
        self.review()
        for tab in (None, "Q21", "a", "E", "A,B"):
            self.denied(dict(unit="Q21", role="review_figure", review=dict(tab=tab, summary="Check the noun.")))
        for tab, expected in (("stem", "STEM"), ("B", "B")):
            self.save(dict(unit="Q21", role="review_figure", review=dict(tab=tab, summary="Check the noun.")))
            block, = [b for b in self.section("Q21")["blocks"] if b["role"] == "review_figure"]
            self.assertEqual(block["tab"], expected)
            self.assertNotIn(block, [b for b in self.section("Q21")["blocks"] if b.get("tab", "A") == "A"])

    def test_legacy_question_without_sentence_stage_still_requires_the_exact_live_grant(self):
        self.review()
        with workspace.database(self.root, self.key, write=True) as db:
            state = workspace.head(db)
            section = workspace.saved_section(db, state, "Q21")
            section.pop("stage")
            state["section_hashes"]["Q21"] = object_sha256(section)
            db.execute("UPDATE sections SET body=? WHERE unit=? AND revision=?",
                       (json.dumps(section), "Q21", state["sections"]["Q21"]))
            db.execute("UPDATE revisions SET manifest=? WHERE revision=?", (json.dumps(state), state["revision"]))
        self.assertEqual(self.section("Q21")["stage"], "before_translation")
        self.assertEqual([b["role"] for b in self.section("Q21")["blocks"]], ["answer"])
        binding = self.article["binding"]
        self.assertEqual([b["role"] for b in workspace.public_blocks(section, binding, "Q21")], ["answer"])
        self.assertEqual(workspace.public_blocks(section, binding, "Q22"), [])
        self.assertEqual(workspace.public_blocks(section, dict(binding, source_id=demo.OTHER), "Q21"), [])
        self.assertEqual(workspace.public_blocks(dict(section, grant=None), binding, "Q21"), [])

    def test_withdrawal_invalidates_standalone_diagram_and_memory_for_this_question(self):
        from tests.english_pipeline.test_memory_query import MemoryQueryTests
        fixture = MemoryQueryTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        (self.repo / "articles/record.md").write_bytes(fixture.source.read_bytes())
        fixture.repo, fixture.state = self.repo, self.repo / "intake"
        fixture.record["visibility"] = "protected"
        path = "articles/synthetic-1.md"
        fixture.record["episodes"][0].update(source_id=self.key, source_article=path,
                                             source_hash=self.article["binding"]["source_hash"],
                                             question_id="Q21", first_attempt="PRIVATE-READING")
        fixture.build()
        kwargs = dict(keys=[fixture.record["key"]], question_id="Q21", source_id=self.key,
                      unlocked_question_ids=["Q21"])
        grant = self.review()
        renderer = figures.native_renderer(self.repo)
        data = dict(schema="english-question-diagram-v2", mode="review", source_id=self.key,
                    question_id="Q21", unlocked_question=self.key + "/Q21",
                    options=[dict(label=label) for label in "ABCD"], review=dict(tab="stem", summary="LOOK-HERE"))
        self.assertIn("PRIVATE-READING", str(fixture.query(**kwargs)))
        self.assertIn("PRIVATE-READING", str(fixture.query(**dict(kwargs, source_id=path))))
        self.assertIn("LOOK-HERE", renderer.question_fragment(data, self.root / "q.html")[1])
        self.save(dict(unit="Q21", role="protect"))
        self.denied(grant)
        self.assertTrue(review_withdrawn(self.key, "Q21", repo=self.repo))
        for alias in (path, str(self.repo / path), "EXAM-READING-2098-T1",
                      "raw/articles/exam-reading-corpus/2098/text-1.json"):
            self.assertTrue(review_withdrawn(alias, "Q21", repo=self.repo))
        self.assertFalse(review_withdrawn(demo.OTHER, "Q21", repo=self.repo))
        self.assertFalse(review_withdrawn(self.key, "Q22", repo=self.repo))
        self.assertFalse(self.section("Q21")["blocks"])
        for view in ("teaching", "history", "audit"):
            self.assertNotIn("PRIVATE-READING", str(fixture.query(**kwargs, view=view)))
            self.assertNotIn("PRIVATE-READING", str(fixture.query(**dict(kwargs, source_id=path), view=view)))
        with self.assertRaisesRegex(ValueError, "withdrawn"):
            renderer.question_fragment(data, self.root / "q.html")
        self.turn(grant["evidence"]["quote"], ("user", "hold", "先撤回。"))
        self.save(grant)
        self.assertFalse(review_withdrawn(self.key, "Q21", repo=self.repo))
        self.assertIn("PRIVATE-READING", str(fixture.query(**kwargs)))
        self.assertIn("PRIVATE-READING", str(fixture.query(**dict(kwargs, source_id=path))))

    def test_legacy_review_command_cannot_reopen_a_revoked_question_or_alias(self):
        from scripts import prepare_english_readings as cli
        def run(source, *, closed):
            argv = ["prepare_english_readings.py", "--repo-root", str(self.repo), "query-review",
                    "--source-id", source, "--question-id", "Q21", "--unlocked-question", source + "/Q21"]
            out, err = StringIO(), StringIO()
            with patch("sys.argv", argv), redirect_stdout(out), redirect_stderr(err):
                if closed:
                    with patch.object(cli, "query_review", side_effect=AssertionError("review read after withdrawal")):
                        with self.assertRaises(SystemExit) as exc:
                            cli.main()
                        self.assertEqual(exc.exception.code, 2)
                    self.assertIn("withdrawn", err.getvalue())
                    self.assertEqual(out.getvalue(), "")
                else:
                    self.assertEqual(cli.main(), 0)
                    self.assertIn("SYN-PRIVATE-EXPLANATION", json.loads(out.getvalue())["analysis_text"])
        grant = self.review()
        names = (self.key, "EXAM-READING-2098-T1")
        for source in names:
            run(source, closed=False)
        self.save(dict(unit="Q21", role="protect"))
        for source in names:
            run(source, closed=True)
        run(demo.OTHER, closed=False)
        self.turn(grant["evidence"]["quote"], ("user", "earlier", "先撤回。"))
        self.save(grant)
        for source in names:
            run(source, closed=False)

    def test_capture_pins_inline_revision_and_refuses_ambiguous_stable_link(self):
        sentence = "Blue birds sing."
        self.turn(sentence)
        self.state = workspace.apply(self.repo, self.root, self.ctx, dict(
            operation="open", operation_id="open-temp", original_message=cite(sentence)))
        self.key = self.state["entity_key"]
        source = {**workspace.read_article(self.repo, self.root, self.key)["binding"], "unit_id": "S01"}
        def version(meaning):
            return dict(unit="S01", role="figure", data=diagram(sentence, meaning))
        with patch.object(workspace.time, "time", return_value=1000):
            self.save(dict(unit="S01", role="direct_request", evidence=cite(sentence)), version("旧版内容"))
        receipt = figures.article_inline(self.repo, self.root, self.state, self.root / "chat")
        revision = self.root / "chat" / REVISION_DIR / (receipt["revision_sha256"] + ".html")
        with patch.object(workspace.time, "time", return_value=2000):
            self.save(version("新版内容"))
        message = dict(role="assistant", content="http://127.0.0.1:4321/english/a/" + self.key,
                       metadata={"turn_id": self.ctx.turn_id})

        def recover(msg, attachments=()):
            outputs, missing = article_attachments(self.root, source, [msg], self.ctx.session, self.root,
                                                   attachments=attachments)
            return "\n".join(path.read_text() for _, path in outputs), missing

        body, gaps = recover(message)
        self.assertFalse(body)
        self.assertIn("attachments.article_projection.display_revision_ambiguous", gaps)
        posted = dict(message, created_at="1970-01-01T00:25:00+00:00")
        exact = dict(message, content=message["content"] + "\n" + receipt["visualize_reference"],
                     attachment_refs=["ATT-001"])
        member = dict(path=str(revision), expected_sha256=file_sha256(revision))
        for body, gaps in (recover(posted), recover(exact, [member])):
            self.assertEqual(gaps, [])
            self.assertIn("旧版内容", body)
            self.assertNotIn("新版内容", body)

    def test_review_excludes_another_revision_of_the_same_sentence_from_frozen_evidence(self):
        sentence = "Blue birds sing."
        source = dict(source_id="SAMPLE-SOURCE", source_hash="a" * 64, source_kind="article",
                      answer_exposure="answer_free", sentence_id="S01", source_sentence=sentence)
        members = []
        for meaning in ("OLD-DRAFT", "OFFERED"):
            model = dict(schema="english-sentence-diagram-v1", sentence=sentence, translation=meaning, nodes=[])
            asset = ('<script type="application/json" id="sentence-0123456789ab-data">'
                     + json.dumps(model) + "</script>").encode()
            current = inline_revision(self.root, asset)
            path = self.root / REVISION_DIR / (current["revision_sha256"] + ".html")
            members.append(dict(path=str(path), role="other_attachment", mime_type="text/html"))
        state = self.repo / "intake"
        target, receipt = create_conversation_package(state, dict(
            capture_mode="independent_unit", idempotency_key="sample", segment_key="sample", source=source,
            thread_ref="synthetic", occurred_at="2026-08-27T09:00:00+08:00", attachments=members,
            conversation=[dict(role="user", content="About the birds.", metadata={"turn_id": "t"}),
                          dict(role="assistant", content=current["visualize_reference"], metadata={"turn_id": "t"},
                               attachment_refs=["ATT-001", "ATT-002"])]))
        identity = {k: receipt[k] for k in ("package_id", "package_sha256")}
        docs = [dict(**identity, path=str(target), manifest_sha256=receipt["manifest_sha256"])]
        manifest = dict(package_documents=docs, source_snapshot={receipt["package_id"]: source})
        reader = ReadingEvidence(self.repo, state, manifest)
        user = dict(**identity, pointer="conversation.json#/messages/0", kind="user_message")
        prior = dict(**identity, pointer="manifest.json#/attachments/0", kind="other_attachment")
        for refs in ([user], [user, prior]):
            action = dict(_resolved_evidence=validate_evidence_refs(refs, docs), event={"unit_id": "S01"})
            excerpts, _, errors, *_ = reader.project(action, "birds", 2200)
            displayed = [e["text"] for e in excerpts if e["role"] == "assistant_display"]
            self.assertIn("OFFERED", str(displayed))
            self.assertNotIn("OLD-DRAFT", str(excerpts))
            self.assertEqual(errors, [] if len(refs) == 1 else ["reading_figure_outside_cited_delivery"])
        reader.conversations[receipt["package_id"]][1]["content"] = "http://127.0.0.1:4321/english/a/SAMPLE-SOURCE"
        excerpts, _, errors, *_ = reader.project(action, "birds", 2200)
        self.assertIn("ambiguous_reading_figure_revision", errors)
        self.assertFalse([e for e in excerpts if e["role"] == "assistant_display"])
