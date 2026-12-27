"""Exercise the read-only booklet planner with temporary feedback and article records."""
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import article_workspace as workspace, evening_feedback as evening
from english_pipeline.util import atomic_write_json, file_sha256, object_sha256
from scripts import english_recall_paper as paper


DAY = "2099-03-04"
PUBLIC, PROTECTED, OTHER = ("EN-PKG-20990304-" + letter * 16 for letter in "ABC")


class RecallPlanTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state = self.root / "intake"
        self.directory = self.state / "evening-feedback" / DAY
        self.current = self.directory / "current.json"
        self.page = self.root / "review/personalized" / DAY / "index.html"
        self.page.parent.mkdir(parents=True)
        self.page.write_text("synthetic review")
        self.runtime = self.root / "articles"
        for module, name, value in ((paper, "ROOT", self.root), (paper, "STATE", self.state),
                                    (workspace, "RUNTIME", self.runtime)):
            self.enterContext(patch.object(module, name, value))
        self.enterContext(patch.object(paper, "call", side_effect=AssertionError("no native calls")))
        self.enterContext(patch.object(paper.subprocess, "run", side_effect=AssertionError("no commands")))
        self.binding = dict(source_id="SYN", source_hash="a"*64, record_sha256="b"*64)
        self.article = dict(binding=self.binding, source_version=object_sha256(self.binding), sections={"Q31": {}})
        self.enterContext(patch.object(workspace, "read_article", return_value=self.article))
        self.public = dict(source_id="SYN", source_hash="a"*64, unit_id="S01", source_kind="article",
                           answer_exposure="answer_free")
        self.question = dict(self.public, question_id="Q31", unit_id="Q31-A", source_kind="option",
                             answer_exposure="protected")
        self.sources = {PUBLIC: self.public}
        self.invalidated = []
        self.enterContext(patch.object(evening, "read_lifecycle",
                                       return_value={"invalidated_episode_ids": self.invalidated}))
        self.enterContext(patch.object(evening, "_writer_batch", side_effect=self.writer_batch))
        self.enterContext(patch.object(evening, "reference_basis", return_value="synthetic"))
        atomic_write_json(self.state / "receipts/nightly" / DAY / "batch.json",
                          dict(mode="apply", status="APPLIED", receipt_id="synthetic-receipt"))
        self.publish()

    def writer_batch(self, repo, state, day, path, receipt):
        self.assertEqual((repo, state, day), (self.root, self.state, DAY))
        return (dict(receipt, package_ids=list(self.sources), package_sha256s=["e"*64]*len(self.sources),
                     package_dispositions={pid: "completed" for pid in self.sources}),
                {"source_snapshot": self.sources}, None)

    def publish(self):
        scope = evening.collect_day(self.root, self.state, DAY)
        scope["card_readback"] = {"status": "read"}
        self.receipt = evening._delivery_receipt(
            self.root, DAY, {}, scope, [], self.page, file_sha256(self.page))
        atomic_write_json(self.current, self.receipt)

    def plan(self, *jobs):
        return paper.plan(DAY, self.directory, list(jobs))

    def test_publisher_entry_and_legacy_receipt_use_the_same_verified_fields(self):
        argv = evening.with_paper_entry(self.receipt)["paper_recall"]["plan_argv"]
        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()) as output:
            paper.main()
        result = json.loads(output.getvalue())
        self.assertEqual(result["status"], "AUTHOR_PAPER")
        self.assertEqual([p["package_id"] for p in result["packages"]], [PUBLIC])
        self.assertEqual(result["writer_receipts"], ["synthetic-receipt"])
        self.receipt.pop("card_readback")
        atomic_write_json(self.current, self.receipt)
        self.assertEqual(self.plan(), result)

    def test_malformed_receipt_is_pending_and_does_not_select_work(self):
        for raw in (None, [], "not a receipt", 1):
            with self.subTest(raw=raw):
                self.current.write_text(json.dumps(raw), encoding="utf-8")
                self.assertEqual(self.plan()["status"], "AWAITING_EVENING_FEEDBACK")

    def test_rejects_stale_or_foreign_receipts_before_reading_an_untrusted_page(self):
        foreign = self.root / "other.html"
        foreign.write_bytes(self.page.read_bytes())
        for key, value in (("study_date", "2099-03-05"), ("status", "PENDING"), ("scope_sha256", "stale"),
                           ("writer_receipts", ["other"]), ("page", str(foreign)), ("page", None)):
            with self.subTest(key=key, value=value), patch.object(paper, "file_sha256") as digest:
                atomic_write_json(self.current, {**self.receipt, key: value})
                self.assertEqual(self.plan()["status"], "AWAITING_EVENING_FEEDBACK")
                digest.assert_not_called()
        atomic_write_json(self.current, self.receipt)
        self.page.write_text("different bytes")
        self.assertEqual(self.plan()["status"], "AWAITING_EVENING_FEEDBACK")
        self.page.unlink()
        self.assertEqual(self.plan()["status"], "AWAITING_EVENING_FEEDBACK")
        self.page.symlink_to(foreign)
        self.assertEqual(self.plan()["status"], "AWAITING_EVENING_FEEDBACK")
        self.current.write_text("{")
        self.assertEqual(self.plan()["status"], "AWAITING_EVENING_FEEDBACK")
        self.current.unlink()
        self.assertEqual(self.plan()["status"], "AWAITING_EVENING_FEEDBACK")

    def test_new_withdrawal_invalidates_old_scope_and_never_counts_as_completed(self):
        self.sources.update({PROTECTED: self.question, OTHER: self.public})
        self.publish()
        self.invalidated.append(OTHER + ":episode")
        self.assertEqual(self.plan()["status"], "AWAITING_EVENING_FEEDBACK")
        self.publish()
        result = self.plan()
        self.assertEqual([p["package_id"] for p in result["packages"]], [PUBLIC])
        self.assertEqual(result["withheld"], {OTHER: "withdrawn", PROTECTED: "question_scope_unavailable"})
        completed = {"phase": "completed", "packages": [PUBLIC]}
        self.assertEqual(self.plan(completed)["status"], "NO_PRINTABLE_UNITS")
        self.assertFalse(self.runtime.exists())

    def save_section(self, *, permission="review", shown=True, unit="Q31", body_hash=None,
                     grant_hash=None, actor="source", source_version=None):
        # Build only a synthetic SQLite fixture. The planner opens it through the native read-only reader.
        path = workspace.path_for(self.runtime, "SYN")
        path.parent.mkdir(parents=True, exist_ok=True)
        grant = dict(permission=permission, source_binding=self.binding, unit=unit)
        block = dict(role="answer", actor=actor, text="B\nPRIVATE-SYNTHETIC-DETAIL",
                     grant=grant_hash or object_sha256(grant))
        section = dict(grant=grant, blocks=[block])
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(workspace.SCHEMA)
            revision = db.execute("SELECT count(*) FROM revisions").fetchone()[0]+1
            state = dict(entity_key="SYN", source_version=source_version or self.article["source_version"],
                         originals=["Q31"] if shown else [], sections={"Q31": revision},
                         section_hashes={"Q31": body_hash or object_sha256(section)})
            db.execute("INSERT INTO sections VALUES (?,?,?)", ("Q31", revision, json.dumps(section)))
            db.execute("INSERT INTO revisions VALUES (?,?,?,?,?,?,?,?,?)",
                       (revision, "attempt", "epoch", str(revision), "digest", json.dumps(state), "session", "turn", 0))
        return path

    def test_only_current_published_answers_qualify_and_no_answer_is_returned(self):
        self.sources = {PROTECTED: self.question}
        self.publish()
        for permission in ("answer", "review"):
            path = self.save_section(permission=permission)
            before = {p: file_sha256(p) for p in self.root.rglob("*") if p.is_file()}
            result = self.plan()
            self.assertEqual(result["status"], "AUTHOR_PAPER")
            self.assertNotIn("PRIVATE-SYNTHETIC-DETAIL", json.dumps(result))
            self.assertEqual(before, {p: file_sha256(p) for p in self.root.rglob("*") if p.is_file()})
        for changed in (dict(permission="verdict"), dict(shown=False), dict(unit="Q32"),
                        dict(grant_hash="other"), dict(body_hash="other"), dict(actor="user"),
                        dict(source_version="old")):
            with self.subTest(changed=changed):
                self.save_section(**changed)
                self.assertEqual(self.plan()["status"], "NO_PRINTABLE_UNITS")
        self.save_section()
        self.article["sections"].clear()
        self.assertEqual(self.plan()["status"], "NO_PRINTABLE_UNITS")
        path.write_bytes(b"not a database")
        self.assertEqual(self.plan()["status"], "NO_PRINTABLE_UNITS")

    def test_contradictory_source_metadata_cannot_borrow_a_question_grant(self):
        self.save_section()
        for package in (dict(self.question, source_hash="c"*64), dict(self.question, unit_id="Q32-STEM"),
                        dict(self.question, question_id=None), dict(self.public, unit_id="Q31"),
                        dict(self.public, answer_exposure="unknown"), dict(self.public, source_kind="explanation")):
            with self.subTest(package=package):
                self.sources = {PROTECTED: package}
                self.publish()
                self.assertEqual(self.plan()["status"], "NO_PRINTABLE_UNITS")

    def test_existing_job_and_fully_covered_day_keep_their_previous_results(self):
        self.assertEqual(self.plan({"phase": "completed", "packages": [PUBLIC]})["status"], "PRINTED")
        active = {"phase": "prepared", "packages": [PUBLIC]}
        with patch.object(paper, "collect_day", side_effect=AssertionError("must resume original job")):
            self.assertEqual(self.plan(active), {"status": "RESUME_PRINT", "job": active})
