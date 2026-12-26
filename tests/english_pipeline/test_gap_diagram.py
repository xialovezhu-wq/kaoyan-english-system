"""Synthetic tests at the ordinary sentence and current tense publication boundaries."""
from copy import deepcopy
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import article_demo as demo, article_workspace as workspace, teaching_visuals as timeline
from english_pipeline import article_figures as figures, exam_lexicon, exam_sense_examples
from english_pipeline.article_figures import native_renderer
from english_pipeline.errors import ValidationError
from english_pipeline.util import file_sha256, object_sha256


class SentenceBoundary(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.output = self.root / "panel.html"
        self.renderer = native_renderer(self.root)
        self.data = {"sentence": "Birds do not fly.", "translation": "鸟不会飞。",
                     "rows": [[["s", "Birds", "鸟", "subject"], ["v", "do not fly", "不会飞", "predicate"]]]}

    def test_public_skeleton_covers_real_words(self):
        render = self.renderer.sentence_fragment
        render(self.data, self.output)
        for bad in ("fly", "do", "do not", "do fly", "never"):
            with self.subTest(bad=bad):
                incomplete = deepcopy(self.data)
                incomplete["rows"][0][1][1] = bad
                with self.assertRaisesRegex(ValueError, "cover"):
                    render(incomplete, self.output)
        # A hand-authored click anchor cannot disguise a missing negation.
        incomplete["rows"][0][1][1] = "fly"
        incomplete["alignment"] = {"sentence": {"v": "do not fly"}}
        with self.assertRaisesRegex(ValueError, "cover"):
            render(incomplete, self.output)
        self.assertFalse(self.output.exists())

    def test_repeated_words_require_exact_locations_and_preserve_punctuation(self):
        data = {"sentence": "We wait, we wait.", "translation": "我们一等再等。",
                "rows": [[["a", "We", "我们", "s"], ["b", "wait", "等", "v"],
                          ["c", "we", "我们", "s"], ["d", "wait", "等", "v"]]]}
        with self.assertRaisesRegex(ValueError, "cover"):
            self.renderer.sentence_fragment(data, self.output)
        data["alignment"] = {"sentence": {"b": ["wait", 0], "d": ["wait", 1]}}
        _, html = self.renderer.sentence_fragment(data, self.output)
        self.assertIn("We wait, we wait.", html)
        data["rows"][0][2][1] = "WE"
        data["alignment"]["sentence"]["c"] = "we"
        with self.assertRaisesRegex(ValueError, "cover"):
            self.renderer.sentence_fragment(data, self.output)
        protected = {"sentence": "We wait.", "translation_protected": True,
                     "rows": [[["s", "We", "我们", "s"],
                               ["v", "wait", None, "v", {"translation_protected": True}]]]}
        _, html = self.renderer.sentence_fragment(protected, self.output)
        self.assertNotIn('"translation":"等待"', html)

    def test_word_focus_and_legacy_noun_panel_keep_exact_sentence(self):
        focused = {"sentence": "We wait for rain.", "translation": "我们等雨。",
                   "rows": [[["focus", "wait", "等", "verb"]]], "initial_node": "focus"}
        with self.assertRaisesRegex(ValueError, "cover"):
            self.renderer.sentence_fragment(focused, self.output)
        repo = self.root / "synthetic" / "repo"
        demo.build_material(repo, sentences=[focused["sentence"]])
        renderer = native_renderer(repo)
        request = {"schema": "english-word-focus-v1", "source_id": demo.KEY, "unit_id": "S01",
                   "stage": "direct_explanation", "translation": focused["translation"],
                   "vocabulary": {"item": "wait", "source_form": "wait", "context_meaning": "等",
                                  "sense_cue": "Read the verb."}}
        delivery = {}
        with patch("english_pipeline.diagram_context.query_memory_context", return_value={"matched": []}):
            renderer.render(request, self.output, delivery=delivery)
        self.assertEqual(delivery["word_focus"]["context_meaning"], "等")
        self.assertIn("We wait for rain.", self.output.read_text())
        noun = {"sentence": "The chair.", "translation": "椅子。",
                "rows": [[["noun", "chair", "椅子", "noun", {"vocabulary": [
                    dict(item="chair", source_form="chair", evidence_kind="language_reference",
                         context_meaning="椅子", sense_cue="A seat.")]}]]]}
        self.renderer.sentence_fragment(noun, self.output, lexicon_db=self.root / "absent.sqlite3")

    def test_language_signal_is_rejected_before_serialization(self):
        hint = "故选 B"
        for extra in ({"note": hint},
                      {"parts": [["Birds", "鸟", "noun", {"sense_cue": hint}]]},
                      {"vocabulary": [{"item": "bird", "source_form": "Birds", "evidence_kind": "language_reference",
                                       "context_meaning": "鸟", "sense_cue": "A noun.",
                                       "meanings": [{"pos": "n.", "meaning": "鸟", "example": hint,
                                                     "translation": "例句"}]}]}):
            with self.subTest(extra=extra):
                data = deepcopy(self.data)
                data["rows"][0][0].append(extra)
                data["initial_node"] = "s"
                with self.assertRaisesRegex(ValueError, "answer"):
                    self.renderer.render(data, self.output, lexicon_db=self.root / "absent.sqlite3")
                self.assertFalse(self.output.exists())
        model = self.renderer.prepare_sentence(self.data)
        model["nodes"][0]["personal_observation"] = {"correction": "The correct answer is C."}
        with self.assertRaisesRegex(ValueError, "answer"):
            self.renderer.render_sentence(model, self.output)
        model["nodes"][0].pop("personal_observation")
        model["nodes"][0]["note"] = "A bird can fly."
        self.renderer.render_sentence(model, self.output)

    def test_review_withdrawal_checks_the_canonical_article_before_reading_evidence(self):
        repo = self.root / "synthetic" / "repo"
        demo.build_material(repo)
        renderer = native_renderer(repo)
        name = "EXAM-READING-2098-T1"
        question = {"schema": "english-question-diagram-v2", "mode": "review", "source_id": name,
                    "question_id": "Q21", "unlocked_question": name + "/Q21",
                    "options": [{"label": letter, "diagram": None} for letter in "ABCD"],
                    "review": {"tab": "stem", "summary": "Authorized review."}}
        with patch("english_pipeline.question_scope.review_withdrawn", create=True, return_value=True) as check, \
                patch.object(renderer, "review_fragment") as evidence:
            with self.assertRaisesRegex(ValueError, "withdrawn"):
                renderer.question_fragment(question, self.output)
            check.assert_called_once_with(demo.KEY, "Q21", repo=repo)
            evidence.assert_not_called()
            check.return_value = False
            evidence.return_value = "Authorized review."
            fragment = renderer.question_fragment(question, self.output)[1]
            self.assertIn(evidence.return_value, fragment)
            self.assertTrue(fragment.startswith(f"<!--english-question-review {demo.KEY} Q21 "))
            evidence.assert_called_once()
            for key in ("unlocked_question", "review"):
                question.pop(key)
            question["mode"] = "language"
            self.assertNotIn("english-question-review", renderer.question_fragment(question, self.output)[1])

    def test_current_review_replays_but_a_closed_or_changed_review_does_not(self):
        for reason in ("withdrawal", "version"):
            with self.subTest(reason=reason):
                root = self.root / reason / "synthetic"
                repo, page = root / "repo", root / "question.html"
                demo.build_material(repo)
                renderer = native_renderer(repo)
                request = {"schema": "english-question-diagram-v2", "mode": "review", "source_id": demo.KEY,
                           "question_id": "Q21", "unlocked_question": demo.KEY + "/Q21",
                           "options": [{"label": letter, "diagram": None} for letter in "ABCD"],
                           "review": {"tab": "stem", "summary": "Synthetic review."}}
                receipt = {}
                renderer.render(request, page, delivery=receipt)
                original = page.read_bytes()
                self.assertEqual(receipt["revision_sha256"], file_sha256(page))
                argv = ["diagram", "--reuse-lesson", "--output", str(page)]
                with patch.object(sys, "argv", argv), patch("english_pipeline.lesson_preview.lesson_url",
                        return_value=("http://127.0.0.1/example", file_sha256(page))) as preview:
                    stdout = StringIO()
                    with redirect_stdout(stdout):
                        renderer.main()
                    self.assertEqual(json.loads(stdout.getvalue())["revision_sha256"], receipt["revision_sha256"])
                    preview.assert_called_once()
                    if reason == "withdrawal":
                        opened = workspace.apply(repo, root, demo.conversation(root, 0),
                            {"operation": "open", "operation_id": "read", "entity_key": demo.KEY, "active_unit_id": "Q21"})
                        ctx = demo.conversation(root, 0, [("user", "stop", "先不要讲这道题")])
                        workspace.apply(repo, root, ctx, dict(
                            operation="patch", operation_id="withdraw", entity_key=demo.KEY, **workspace.scope(opened),
                            expected_revision=opened["revision"], changes=[dict(unit="Q21", role="protect")]))
                    else:
                        demo.build_material(repo, sentences=["The synthetic article changed."])
                    with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as refused:
                        renderer.main()
                    self.assertEqual(refused.exception.code, 2)
                    preview.assert_called_once()
                    self.assertEqual(page.read_bytes(), original)

    def test_only_new_comparisons_require_distinction(self):
        row = {"label": "补充对照", "text": "birth", "translation": "出生"}
        self.data["rows"][0][0].append({"comparisons": [row]})
        legacy = self.renderer.prepare_sentence(self.data)
        self.assertNotIn("status", legacy["nodes"][0]["comparisons"][0])
        self.renderer.render_sentence(legacy, self.output)
        for missing in (None, "", "   "):
            if missing is not None:
                row["distinction"] = missing
            with self.assertRaisesRegex(ValueError, "distinction"):
                self.renderer.sentence_fragment(self.data, self.output)
        row["distinction"] = "The final consonant changes."
        _, html = self.renderer.sentence_fragment(self.data, self.output)
        self.assertIn(row["distinction"], html)

    def test_only_bound_personal_contrasts_map_to_historical_cards(self):
        self.data["rows"][0][0].append({"memory_ref": {"key": "word:birds", "episode_id": "e1"}})
        episode = dict(episode_id="e1", source_article="SYN-OLDER", study_date="2099-03-02",
                       first_attempt="生育", correction="鸟")
        pair = dict(target="birds", target_meaning="鸟", other="births", other_meaning="出生",
                    status="candidate", distinction="Final consonants.", source_episode_ids=["e1"])
        point = {"key": "word:birds", "scope_match": "other_article", "visibility": "answer_free",
                 "audit": {"status": "verified"}, "latest_observation": episode,
                 "contrasts": [pair, dict(pair, other="PRIVATE", source_episode_ids=["e2"])]}
        context = {"sentence": self.data["sentence"], "memory": {"matched": [point]}, "vocabulary": []}
        node = self.renderer.prepare_sentence(self.data, context=context)["nodes"][0]
        self.assertNotIn("comparisons", node)
        (card,) = node["personal_observation"]["contrasts"]
        self.assertEqual([card[k] for k in ("target_text", "target_translation", "text", "translation",
                                           "status", "distinction", "label")],
                         ["birds", "鸟", "births", "出生", "candidate", "Final consonants.", "补充对照"])
        self.assertEqual(node["personal_observation"]["source_article"], "SYN-OLDER")
        point["visibility"] = "protected"
        with self.assertRaisesRegex(ValueError, "outside"):
            self.renderer.prepare_sentence(self.data, context=context)


class WordFocusPublication(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "synthetic"
        self.repo = self.root / "repo"
        self.page = self.root / "word.html"
        demo.build_material(self.repo, sentences=["The chair."])
        self.renderer = native_renderer(self.repo)
        self.ctx = demo.conversation(self.root, 0, [("user", "first", "链条")])
        article = workspace.read_article(self.repo, self.root, demo.KEY)
        self.binding = article["binding"]
        self.src = article["sections"]["S01"]
        self.word = dict(item="chair", source_form="chair", user_translation="链条", issue="form",
                         context_meaning="椅子", sense_cue="Look at the final letter.")
        self.request = dict(schema="english-word-focus-v1", stage="after_translation", **self.binding,
                            unit_id="S01", translation="椅子。", vocabulary=self.word)
        self.pair = dict(status="confirmed", label="你读成的词", target_text="chair", target_translation="椅子",
                         text="chain", translation="链条", distinction="Final r or n.", highlight=["r", "n"])

    def article(self):
        return figures.compile_figure(self.ctx, self.binding, "S01", self.src,
                                      {"kind": "word", "data": self.request}, reading={"text": "链条"})

    def reject_both(self, reason):
        with self.assertRaisesRegex(ValidationError, reason):
            self.article()
        delivery = {}
        with self.assertRaisesRegex(ValueError, reason):
            self.renderer.render(self.request, self.page, delivery=delivery)
        self.assertEqual(delivery, {})
        self.assertEqual(self.page.read_text(), "previous")

    def test_standalone_and_article_share_verified_comparison_requirements(self):
        self.page.write_text("previous")
        self.reject_both("word_comparison_required")
        self.word["issue"] = "sense"
        self.reject_both("word_comparison_examples_required")
        self.word["issue"] = "form"
        self.request["comparisons"] = [self.pair]
        self.reject_both("word_comparison_examples_required")
        db_path = self.repo / exam_lexicon.LEXICON_DB
        db_path.parent.mkdir(parents=True, exist_ok=True)
        catalog = self.repo / exam_sense_examples.CATALOG
        catalog.parent.mkdir(parents=True, exist_ok=True)
        rows = {}
        with closing(sqlite3.connect(db_path)) as db, db:
            db.executescript("""
                CREATE TABLE meta(name, value);
                CREATE TABLE papers(id, year, series);
                CREATE TABLE units(id, paper_id, kind, scope, text, surface_text, lemma_text);
            """)
            db.execute("INSERT INTO meta VALUES ('schema',?)", (json.dumps(exam_lexicon.SCHEMA),))
            for year, form, meaning in [(2011, "chair", "椅子"), (2012, "chain", "链条"), (2099, "chain", "链条")]:
                uid, sentence = f"{year}-I:p-section2-part-a-1-1", f"A {form}."
                db.execute("INSERT INTO papers VALUES (?,?,'I')", (year, year))
                db.execute("INSERT INTO units VALUES (?,?,'passage','main',?,?,?)",
                           (uid, year, sentence, "a " + form, "a " + form))
                rows[year] = dict(unit_id=uid, surface=form, example=sentence, meaning=meaning, translation=meaning + "。",
                                  structure={"rows": [[["n", sentence[:-1], meaning, "noun"]]], "edges": []})
        for other in ([], [rows[2099]]):
            catalog.write_text(json.dumps({"chair": [rows[2011]], "chain": other}))
            self.reject_both("word_comparison_examples_required")
        catalog.write_text(json.dumps({"chair": [rows[2011]], "chain": [rows[2012]]}))
        self.renderer.render(self.request, self.page)
        digest, _ = self.article()
        for html in (self.page.read_text(), figures.read_figure(self.root, digest).decode()):
            self.assertIn(rows[2011]["unit_id"], html)
            self.assertIn(rows[2012]["unit_id"], html)
            self.assertNotIn(rows[2099]["unit_id"], html)

    def test_legacy_reading_and_uncertain_or_reference_words_remain_available(self):
        legacy = {"sentence": "The chair.", "translation": "椅子。",
                  "rows": [[["n", "The chair", "椅子", "noun", {"vocabulary": [self.word]}]]]}
        model = self.renderer.prepare_sentence(legacy, lexicon_db=self.repo / exam_lexicon.LEXICON_DB)
        self.assertIn("链条", self.renderer.render_sentence(model, self.page)[1])
        with self.assertRaisesRegex(ValueError, "word_comparison_required"):
            self.renderer.render(legacy, self.page, lexicon_db=self.repo / exam_lexicon.LEXICON_DB)
        # A full-sentence first pass needs the form comparison but not a separate example pair.
        legacy["rows"][0][0][4]["comparisons"] = [self.pair]
        self.renderer.render(legacy, self.page, lexicon_db=self.repo / exam_lexicon.LEXICON_DB)
        self.assertIn("Final r or n.", self.page.read_text())
        self.word["issue"] = "uncertain"
        self.renderer.render(self.request, self.page)
        self.article()
        self.word.pop("issue")
        self.word.pop("user_translation")
        self.request["stage"] = "direct_explanation"
        self.renderer.render(self.request, self.page)
        self.article()

    def test_standalone_script_discovers_the_project_before_loading_article_checks(self):
        checkout = Path(__file__).resolve().parents[2]
        shutil.copytree(checkout / "english_pipeline", self.repo / "english_pipeline",
                        ignore=shutil.ignore_patterns("__pycache__"))
        for marker in ("scripts/english_learning_pipeline.py", "bank/master_bank.csv"):
            (self.repo / marker).parent.mkdir(exist_ok=True)
            (self.repo / marker).write_text("synthetic\n")
        argv = [sys.executable, "-I", "-B", "-S", self.renderer.__file__, "--input", "-", "--output", str(self.page)]
        env = {"HOME": str(self.root), "KAOYAN_ENGLISH_PROJECT_ROOT": str(self.repo)}

        def issue():
            return subprocess.run(argv, cwd=self.root, env=env, input=json.dumps(self.request),
                                  text=True, capture_output=True, timeout=20)

        result = issue()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("word_comparison_required", result.stderr)
        self.assertFalse(self.page.exists())
        self.word.pop("issue")
        self.word.pop("user_translation")
        result = issue()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["revision_sha256"], file_sha256(self.page))


class TenseScope(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "synthetic"
        self.repo = self.root / "repo"
        (self.repo / timeline.TEMPLATE).parent.mkdir(parents=True)
        (self.repo / timeline.TEMPLATE).write_bytes(
            (Path(timeline.__file__).resolve().parents[1] / timeline.TEMPLATE).read_bytes())
        self.output = self.root / "panel.html"
        self.case = dict(timeline.example_cases()[0], source_kind="option", source_id=demo.KEY,
                         unit_id="Q21-A", question_id="Q21")
        text = self.case["sentence"]
        self.binding = {"source_id": demo.KEY, "source_hash": self.case["source_hash"], "record_sha256": "c" * 64}
        self.article = {"binding": self.binding, "source_version": object_sha256(self.binding),
                        "sections": {"Q21": {"tabs": {"A": text, "B": text, "STEM": text}}}}
        self.enterContext(patch.object(workspace, "read_article", return_value=self.article))
        self.enterContext(patch.object(workspace, "RUNTIME", self.root))
        self.enterContext(patch.object(timeline, "resolve_article_source", return_value=self.binding))
        self.enterContext(patch.object(timeline, "query", side_effect=self.query))
        self.opened = workspace.apply(self.repo, self.root, demo.conversation(self.root, 0),
                                     {"operation": "open", "operation_id": "read", "entity_key": demo.KEY,
                                      "active_unit_id": "Q21"})

    def query(self, *_args, unit_id, **_kwargs):
        kind = "question" if unit_id.endswith("-STEM") else "option"
        unit = {"text": self.case["sentence"], "question_id": "Q21", "kind": kind, "answer_exposure": "answer_free"}
        return dict(self.binding, source_article="SYNTHETIC", unit=unit)

    def issue(self, message, *, case=None, previous=()):
        ctx = demo.conversation(self.root, 0, [*previous, ("user", "current", message)])
        with patch("english_pipeline.expression_receipts.live_session", return_value=ctx.session), \
             patch("english_pipeline.expression_receipts.Conversation", return_value=ctx):
            return timeline.render(self.repo, [case or self.case], self.output, None)

    def test_standalone_tense_needs_current_named_language_item(self):
        self.output.write_text("prior")
        for message in ("只记录", "我选 A", "只讲时态", "请解释 Q22 的 A 项", "请解释 Q21 的 B 项",
                        "请解释 Q21 的题干", "先不要解释 Q21 的 A 项", "请解释 Q21 的 A 项和 B 项"):
            with self.subTest(message=message):
                self.assertEqual(self.issue(message)["status"], "text_fallback")
                self.assertEqual(self.output.read_text(), "prior")
        self.assertEqual(self.issue("请解释 Q21 的 A 项时态")["status"], "rendered")
        stem = dict(self.case, source_kind="question", unit_id="Q21-STEM")
        self.assertEqual(self.issue("请解释 Q21 的题干时态", case=stem)["status"], "rendered")

    def test_withdrawal_invalidates_earlier_item_but_fresh_request_works(self):
        first = ("user", "earlier", "请解释 Q21 的 A 项时态")
        stop = ("user", "stop", "先不要讲这道题")
        ctx = demo.conversation(self.root, 0, [first, stop])
        workspace.apply(self.repo, self.root, ctx, dict(
            operation="patch", operation_id="withdraw", entity_key=demo.KEY, **workspace.scope(self.opened),
            expected_revision=self.opened["revision"], changes=[dict(unit="Q21", role="protect")]))
        self.assertEqual(self.issue(first[2])["status"], "text_fallback")
        self.assertEqual(self.issue("保持暂停", previous=[first, stop])["status"], "text_fallback")
        self.assertFalse(self.output.exists())
        self.assertEqual(self.issue("请解释 Q21 的 A 项时态", previous=[first, stop])["status"], "rendered")

    def test_in_context_requests_cannot_reuse_a_sibling_or_an_earlier_turn(self):
        text = "请解释 Q21 的 A 项时态"
        ctx = demo.conversation(self.root, 0, [("user", "prior", text), ("user", "now", text)])
        for mid, expected in (("prior", "text_fallback"), ("now", "rendered")):
            request = dict(message_id=mid, text=text)
            self.assertEqual(timeline.render(self.repo, [self.case], self.output, None,
                                            language_context=ctx, language_request=request)["status"], expected)
        bad = dict(self.case, unit_id="Q21-B")
        self.assertEqual(timeline.render(self.repo, [bad], self.output, None,
                                        language_context=ctx, language_request=request)["status"], "text_fallback")
        ctx.session = "OTHER-ROOM"
        self.assertEqual(timeline.render(self.repo, [self.case], self.output, None,
                                        language_context=ctx, language_request=request)["status"], "text_fallback")

    def test_without_an_open_page_only_a_named_source_and_question_can_authorize(self):
        with patch.object(workspace, "RUNTIME", self.root / "new"):
            for source in ("", "SYN-OTHER", demo.KEY + "-OTHER"):
                self.assertEqual(self.issue(source + " 请解释 Q21 的 A 项时态")["status"], "text_fallback")
            self.assertEqual(self.issue(demo.KEY + " 请解释 Q21 的 A 项时态")["status"], "rendered")
