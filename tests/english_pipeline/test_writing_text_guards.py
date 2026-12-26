"""Synthetic regressions for writing choices, hidden references and observed help."""
from contextlib import closing, nullcontext
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from english_pipeline import reading_to_writing, reading_writing_tasks as tasks, writing_common
from english_pipeline import writing_habits, writing_practice as practice, writing_workspace
from english_pipeline.errors import ValidationError
from english_pipeline.writing_sources import Transcript


class WritingTextGuards(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def pick(self, expression, confirmation="I choose that one.", reference="By email"):
        rows = [dict(message_id="offer", role="assistant", created_at="2026-01-01T00:00:00Z",
                     content="By email or by post?"),
                dict(message_id="pick", role="user", created_at="2026-01-01T00:01:00Z", content=confirmation)]
        raw = dict(kind="phrase", slot="reply", usage="Method of replying.", expression=expression,
                   confirmation=dict(message_id="pick", quote=confirmation))
        if reference:
            raw["reference"] = dict(message_id="offer", quote=reference)
        return writing_habits.from_transcript(Transcript("codex", "synthetic", rows, "fixture", []),
                                              raw, repo=self.repo)

    def test_choice_binds_to_the_cited_span_not_the_entire_offer(self):
        choice = self.pick("by email")
        self.assertEqual(choice["reference"]["quote"], "By email")
        for unrelated in ("by post", "by phone", "mail"):
            with self.subTest(expression=unrelated), self.assertRaises(ValidationError):
                self.pick(unrelated)

    def test_direct_selection_still_needs_the_learners_own_quote(self):
        self.assertIsNone(self.pick("by post", "I choose by post.", None)["reference"])
        with self.assertRaises(ValidationError):
            self.pick("by post", "I choose by email.", None)

    def test_private_reference_cannot_appear_in_either_prompt_format(self):
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE meta(name, value);
            INSERT INTO meta VALUES ('source_version', 'synthetic');
            CREATE TABLE forms(surface, lemma);
            CREATE TABLE terms(item, mode, hits, years, gloss);
            INSERT INTO terms VALUES ('we','lemma',3,'{}','[]'),('read','lemma',3,'{}','[]'),
                                     ('books','lemma',3,'{}','[]');
        """)
        self.enterContext(patch.object(writing_common, "table", return_value=nullcontext(db)))
        target = dict(key="syntax:fixture", episode_id="ep1", source_id="source", unit_id="S1",
                      form="subject + verb + object", sense="sentence pattern")
        self.enterContext(patch.object(reading_to_writing, "reading_targets",
                                       return_value=dict(study_date="2026-01-01", targets=[target])))
        cue = "请写一句话说明我们读书。"
        for selection in (dict(targets=[]), dict(key=target["key"], episode_id="ep1")):
            variant = dict(selection, prompt_zh=cue, reference_en="We read books.")
            prompt, private = reading_to_writing.bind_variant(self.repo, variant, "sentence")
            self.assertEqual(prompt, cue)
            self.assertEqual(private["vocabulary_check"]["reference_en"], variant["reference_en"])
            for leak in ("We read books.", "WE  READ\nbooks", "We read books。"):
                with self.subTest(selection=selection, leak=leak), self.assertRaises(ValidationError):
                    reading_to_writing.bind_variant(self.repo, dict(variant, prompt_zh=cue + leak), "sentence")

    def task(self):
        prompt = "Write to the group about a visit."
        return dict(task_id="SYN-visit", task_version="1", rubric_version="1", context_id="visit",
                    task_type="genre", task_genre="letter", target_skill_id="writing_skill:reader_action",
                    target_description="Request a reply.", prompt=prompt, context_basis="A visit.",
                    opportunity="applicable", opportunity_reason="A reply is needed.", mode="open",
                    task_relation="new_context", observed_scope_complete=True,
                    surfaces={k: dict(text=prompt if k == "prompt" else "", cue="none", support="none")
                              for k in tasks.SURFACES})

    def test_invalid_surface_support_cannot_be_frozen_as_unassisted(self):
        for surface in tasks.SURFACES:
            for value in ("typo", None, []):
                spec = self.task()
                spec["surfaces"][surface]["support"] = value
                with self.subTest(surface=surface, value=value), self.assertRaises(ValidationError):
                    tasks.task_contract(spec)

    def test_unknown_help_is_conservative_without_erasing_stronger_evidence(self):
        for value in ("typo", None, [], "unknown"):
            with self.subTest(value=value):
                events = [{"support": "none"}, {"support": value}]
                self.assertEqual(practice.help_level(events), "unknown")
                self.assertEqual(practice.help_level(events + [{"support": "example"}]), "example")
        self.assertEqual(practice.help_level([{"kind": "save_draft"}, {"support": "none"}]), "none")

    def test_only_reviewed_surfaces_can_count_as_an_unassisted_open_draft(self):
        self.enterContext(patch.dict("os.environ", KAOYAN_ENGLISH_MICRO_WRITING="on"))
        root = self.repo / "runtime"

        def submit(key, spec, revision=None):
            offered = practice.start(self.repo, root, key, dict(task=spec, expected_revision=revision))
            practice.operate(self.repo, root, key, dict(kind="submit", action_id=str(uuid4()),
                             attempt_id=offered["attempt_id"], revision=offered["revision"],
                             text="Please reply by Friday.", base_draft=None))
            return writing_workspace.current(root, key)

        for index, level in enumerate((None, "unknown", "none")):
            with self.subTest(sidebar=level):
                key = "SYN-WRITING-" + str(index) * 24
                prior = submit(key, self.task())
                spec = dict(self.task(), task_id="SYN-reunion", context_id="reunion", context_basis="A reunion.",
                            previous_attempt=prior["attempt_id"], prompt="Write to the group about a reunion.")
                spec["surfaces"]["prompt"]["text"] = spec["prompt"]
                if level is None:
                    del spec["surfaces"]["sidebar"]["support"]
                else:
                    spec["surfaces"]["sidebar"]["support"] = level
                summary = practice.summarize(submit(key, spec, prior["revision"])["micro"])
                first = summary["first"]
                self.assertEqual(first["task_relation"], "new_context")
                self.assertEqual(first["answer_support"], level or "unknown")
                self.assertEqual(first["eligibility"], "eligible" if level == "none" else "eligibility_pending")
                self.assertEqual(tasks.metrics([summary])["independent_initial"], int(level == "none"))
