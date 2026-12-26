"""Exercise day-level feedback recovery and group coverage with synthetic data."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import evening_feedback as evening, exam_lexicon
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, file_sha256, load_json, object_sha256


DAY = "2099-03-04"


class EveningCoverageTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state = self.repo / "intake"
        self.day_state = self.state / "evening-feedback" / DAY
        self.pending = {"pending-one": "native_readback", "pending-two": "awaiting_formal_intake"}

    def prepare(self, second="S01", *, mixed=False):
        # Two packages can cover the same sentence. Two protected units share a different article.
        packages = []
        for i, unit in enumerate(("S01", second, "Q31", "Q32")):
            protected = unit.startswith("Q")
            packages.append(dict(package_id=f"fixture-{i}", unit_id=unit, sentence_id=None,
                                 question_id=unit if protected else None, source_hash="fixture",
                                 source_id="EXAM-READING-2099-T2" if protected and not mixed else "EXAM-READING-2099-T1"))
        scope = dict(study_date=DAY, packages=packages, pending=self.pending, receipts=["synthetic-receipt"])
        scope["scope_sha256"] = object_sha256(scope)
        self.enterContext(patch.object(evening, "collect_day", return_value=scope))

        def article(root, *, source_id, repo_root):
            return dict(source_id=source_id, source_hash="fixture", units=[
                dict(unit_id="S01", text="Paper boats float.", kind="article", answer_exposure="answer_free"),
                dict(unit_id="S02", text="Small boats drift.", kind="article", answer_exposure="answer_free"),
            ])

        self.enterContext(patch.object(evening.reading_preparation, "query", side_effect=article))
        db_path = self.repo / exam_lexicon.LEXICON_DB
        db_path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("CREATE TABLE meta(name, value)")
            db.executemany("INSERT INTO meta VALUES (?, ?)", [
                ("schema", json.dumps(exam_lexicon.SCHEMA)), ("manifest", "{}"),
            ])
        public, *other = evening.sources_for_day(self.repo, self.state, scope).values()
        entries = [dict(id=public["id"], mode="reading", title="Boats", cards=[dict(unit="S01", zh="纸船漂浮。")])]
        if not mixed:
            private, = other
            self.assertEqual([len(g["packages"]) for g in (public, private)], [2, 2])
            self.assertEqual(private["units"], {})
            entries.append(dict(id=private["id"], mode="protected", title="PRIVATE-TITLE"))
        return dict(schema_version=evening.SCHEMA, study_date=DAY, scope_sha256=scope["scope_sha256"],
                    reviewed_visibility="answer_free", groups=entries)

    def resume(self, status):
        result = evening.resume_day(self.repo, self.state, DAY)
        self.assertEqual(result["status"], status)
        self.assertEqual(result["pending"], self.pending)
        self.assertEqual(result["formal_write_count"], 0)
        return result

    def test_no_completed_groups_keeps_pending_intake(self):
        self.pending = {"waiting": "awaiting_formal_intake"}
        atomic_write_json(self.state / "packages" / DAY / "waiting/manifest.json", {})
        self.resume("NO_COMPLETED_UNITS")

    def test_missing_or_stale_draft_preserves_pending_reasons(self):
        document = self.prepare()
        author = self.day_state / "author.json"
        self.assertIsNone(self.resume("AUTHORING_REQUIRED")["prior_draft"])
        atomic_write_json(author, dict(document, scope_sha256="older"))
        self.assertEqual(self.resume("AUTHORING_REQUIRED")["prior_draft"], str(author))

    def test_rebuild_and_verified_cache_share_current_pending_reasons(self):
        atomic_write_json(self.day_state / "author.json", self.prepare())
        ready = self.resume("READY")
        self.assertEqual(file_sha256(Path(ready["page"])), ready["page_sha256"])
        current = self.day_state / "current.json"
        cached = load_json(current)
        for pending in (self.pending, None, {"obsolete": "old-reason"}):
            with self.subTest(pending=pending), patch.object(evening, "_publish") as rebuild:
                cached.pop("pending", None)
                if pending is not None:
                    cached["pending"] = pending
                atomic_write_json(current, cached)
                self.assertEqual(self.resume("READY"), ready)
                rebuild.assert_not_called()

    def test_only_the_current_receipt_set_can_be_reused(self):
        ready = evening.publish_day(self.repo, self.state, DAY, self.prepare())
        current = self.day_state / "current.json"
        for field, changed in (("study_date", "2099-03-05"), ("writer_receipts", ["other"]),
                               ("completed_packages", 2), ("groups", True)):
            with self.subTest(field=field):
                atomic_write_json(current, {**ready, field: changed})
                self.assertEqual(self.resume("READY"), ready)
                self.assertEqual(load_json(current)[field], ready[field])

    def test_explicitly_studied_sentences_cannot_disappear_behind_a_duplicate_card(self):
        document = self.prepare("S02")
        cards = document["groups"][0]["cards"]
        for variant in ([cards[0]], [cards[0], cards[0]]):
            document["groups"][0]["cards"] = variant
            with self.assertRaisesRegex(ValidationError, "explicitly studied"):
                evening.publish_day(self.repo, self.state, DAY, document)
            self.assertFalse((self.day_state / "author.json").exists())
        document["groups"][0]["cards"] = [cards[0], dict(unit="S02", zh="小船漂流。")]
        ready = evening.publish_day(self.repo, self.state, DAY, document)
        self.assertEqual(ready["brief"][0]["units"], 2)

    def test_mixed_group_adds_only_a_count_for_protected_questions(self):
        ready = evening.publish_day(self.repo, self.state, DAY, self.prepare(mixed=True))
        page = Path(ready["page"]).read_text()
        self.assertIn("受保护题目 2 道", page)
        self.assertIn("受保护题目 2 道", ready["brief"][0]["title"])
        for marker in ("Q31", "Q32", "fixture-2", "fixture-3", "Small boats drift."):
            self.assertNotIn(marker, page)
            self.assertNotIn(marker, str(ready["brief"]))

    def test_groups_must_be_present_exactly_once_before_a_draft_is_staged(self):
        document = self.prepare()
        public, private = document["groups"]
        for groups in (None, [public], [public, public], [private, private], [public, {}],
                       [public, None], [public, {"id": []}]):
            with self.subTest(groups=groups), self.assertRaisesRegex(ValidationError, "exactly once"):
                evening.publish_day(self.repo, self.state, DAY, dict(document, groups=groups))
        self.assertFalse((self.day_state / "author.json").exists())

    def test_group_card_can_cover_repeated_packages_without_exposing_protected_units(self):
        document = self.prepare()
        ready = evening.publish_day(self.repo, self.state, DAY, document)
        self.assertEqual((ready["completed_packages"], ready["groups"]), (4, 2))
        self.assertEqual(ready["brief"][0]["units"], 1)
        page = Path(ready["page"]).read_text(encoding="utf-8")
        self.assertEqual(page.count("Paper boats float."), 1)
        self.assertIn("受保护题目 2 道", page)
        for marker in ("PRIVATE-TITLE", "Q31", "Q32", "fixture-2", "fixture-3"):
            self.assertNotIn(marker, page)
            self.assertNotIn(marker, str(ready["brief"]))
        document["groups"][1]["cards"] = document["groups"][0]["cards"]
        with self.assertRaisesRegex(ValidationError, "protected unit"):
            evening.publish_day(self.repo, self.state, DAY, document)
        self.assertEqual(self.resume("READY"), ready)
