"""The short-writing switch must not erase drafts or change review eligibility."""
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from english_pipeline import review_status, writing_practice as practice, writing_workspace as workspace
from english_pipeline.constants import MASTER_HEADER
from english_pipeline.formal import read_csv
from english_pipeline.reading_writing_tasks import SURFACES
from english_pipeline.util import file_sha256, load_json, object_sha256
from tests.english_pipeline import test_example_evidence as examples


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/english_writing.py"


class DisabledWritingHistoryTests(TestCase):
    def setUp(self):
        # The selector fixture supplies a synthetic graph and isolated formal files.
        self.fixture = examples.ExampleEvidence()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.repo = self.fixture.root
        self.runtime = self.repo / ".writing-reader"
        self.session = str(uuid4())
        self.key = "WRITING-" + object_sha256(self.session)[:24]
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.repo / "codex"),
                                     CODEX_THREAD_ID=self.session, KAOYAN_ENGLISH_MICRO_WRITING="on"))
        self.bank = self.repo / "bank/master_bank.csv"
        self.ledger = self.repo / "bank/review_exclusion_ledger.jsonl"
        with self.bank.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=MASTER_HEADER)
            writer.writeheader()
            for index, item in enumerate(("culture", "return", "held", "available"), 1):
                writer.writerow(dict(id=f"W{index}", date="2030-01-01", item=item, type="单词"))
        records = []
        for event, item, index, day in (("exclude_from_review", "culture", 1, 1),
                                        ("exclude_from_review", "return", 2, 1),
                                        ("reactivate_for_review", "return", 2, 2),
                                        ("independent_mastery_confirmed", "held", 3, 2)):
            records.append(review_status.append_review_status_record(
                records, event_type=event, item=item, bank_id=f"W{index}", study_date=f"2030-01-{day:02d}",
                source_capture_event_ids=[], sentence_evidence=[], reason="Synthetic review history"))
        self.ledger.write_bytes(review_status.serialize_review_status_ledger(records))

    def command(self, action, request=None, *, session=None):
        # Use the same entry as the visible writing CLI, in a fresh interpreter.
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "micro", action,
                                 "--repo", str(self.repo), "--runtime", str(self.runtime),
                                 "--session", session or self.session, "--update-only"],
                                input=json.dumps(request), text=True, capture_output=True,
                                cwd=self.repo, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return json.loads(result.stdout)

    def snapshot(self):
        return {p.relative_to(self.repo): (file_sha256(p), p.stat().st_mtime_ns)
                for p in self.repo.rglob("*") if p.is_file()}

    def queue(self):
        rows = read_csv(self.bank, MASTER_HEADER)
        ledger = review_status.load_review_status_ledger(self.ledger)
        return [r["item"] for r in review_status.eligible_review_bank_rows(rows, ledger)]

    @staticmethod
    def task(name):
        prompt = f"Ask the {name} group to reply."
        return dict(task_id=name, task_version="1", rubric_version="1", context_id=name,
                    task_type="genre", task_genre="letter", target_skill_id="writing_skill:reader_action",
                    target_description="Request a reply.", mode="training", prompt=prompt,
                    context_basis="A visit.", task_relation="new_context", observed_scope_complete=True,
                    opportunity="applicable", opportunity_reason="A reply is needed.",
                    surfaces={k:dict(text=prompt if k == "prompt" else "", cue="none", support="none")
                              for k in SURFACES})

    def post(self, kind, **fields):
        state = workspace.current(self.runtime, self.key)
        return practice.operate(self.repo, self.runtime, self.key, dict(
            kind=kind, attempt_id=state["attempt_id"], revision=state["revision"], action_id=str(uuid4()), **fields))

    def test_disabled_reader_preserves_existing_revisions_and_review_queue(self):
        first = self.command("start", {"task":self.task("first")})
        self.assertEqual(first["status"], "offered")
        self.post("submit", text="Please reply.", base_draft=None)
        original = workspace.current(self.runtime, self.key)
        draft, = original["micro"]["drafts"]
        hidden = "Please reply by email on Monday."
        self.command("feedback", dict(action_id=str(uuid4()), revision=original["revision"],
            attempt_id=first["attempt_id"], target_skill_id="writing_skill:reader_action",
            direction="Specify a date.", example=hidden,
            anchor=dict(draft_id=draft["id"], draft_sha256=draft["sha256"], quote=draft["text"])))
        self.post("submit", text="Please reply by Thursday.", base_draft=draft["id"])
        self.post("save_draft", text="An unsent edit.")
        current = self.command("read")
        metrics = self.command("report")
        self.assertEqual(metrics["current"]["offered"], 1)
        self.assertEqual(metrics["formal_transfer"]["confirmed_first_submissions"], 0)
        self.assertEqual(self.queue(), ["return", "available"])
        self.assertEqual(self.fixture.cli(None)["eligibility"]["bbdc_status"], "mastered_excluded")
        before = self.snapshot()
        with patch.dict(os.environ, KAOYAN_ENGLISH_MICRO_WRITING="off"):
            request = dict(task=self.task("other"), expected_revision=current["revision"])
            self.assertEqual(self.command("start", request), {"status":"disabled"})
            self.assertEqual(self.command("start", request, session=str(uuid4())), {"status":"disabled"})
            shown = self.command("read")
            self.assertEqual(shown, current)
            self.assertEqual([r["text"] for r in shown["micro"]["drafts"]],
                             ["Please reply.", "Please reply by Thursday."])
            self.assertEqual(shown["micro"]["unsubmitted"], "An unsent edit.")
            self.assertNotIn(hidden, json.dumps(shown))
            self.assertTrue(shown["micro"]["feedback"]["has_example"])
            self.assertEqual(self.command("report"), metrics)
            latest = practice.attempts(self.runtime, self.key)
            self.assertEqual(list(latest), [first["attempt_id"]])
            self.assertEqual(latest[first["attempt_id"]]["revision"], current["revision"])
            directory = workspace.folder(self.runtime, self.key)
            prior = load_json(directory / "revisions" / f'{original["revision"]}.json')
            self.assertEqual(prior, original)
            old = practice.projection(self.repo, self.runtime, prior, workspace.metadata(prior))
            self.assertEqual([r["text"] for r in old["micro"]["drafts"]], ["Please reply."])
            self.assertIsNone(old["micro"]["feedback"])
            self.assertEqual(self.queue(), ["return", "available"])
            self.assertEqual(self.fixture.cli(None)["eligibility"]["bbdc_status"], "mastered_excluded")
            self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.command("read"), current)
        self.assertEqual(self.snapshot(), before)
