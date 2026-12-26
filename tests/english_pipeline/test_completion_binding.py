"""A completion receipt must prove the selected ordered set, even on retries."""
from pathlib import Path
import json
import unittest
from unittest.mock import patch

from english_pipeline import vocab_handoff
from english_pipeline.backlog import execute_backlog_plan
from english_pipeline.errors import IdempotencyConflict, ValidationError
from english_pipeline.packages import complete_article_packages
from tests.english_pipeline import test_vocab_handoff as fixtures


class CompletionBinding(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.VocabHandoffTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.addCleanup(f.tearDown)
        self.contract = f.fixture._volume_contract()

    def complete(self, day=None):
        f = self.f
        return complete_article_packages(f.state, source_id=f.source_id, idempotency_key="receipt",
                                         study_date=day, repo_root=f.repo, archive_contract=self.contract)

    def handoff(self):
        f = self.f
        return vocab_handoff.create_vocab_handoff(f.repo, f.state, source_id=f.source_id,
                                                  archive_contract=self.contract)

    def archived_pair(self):
        f = self.f
        ids = [f._web_package(key, "local")["package_id"] for key in ("one", "two")]
        path, plan = f._plan()
        execute_backlog_plan(f.state, f.repo, plan_path=path,
                             actions_provider=f.fixture._actions_provider(set()), archive_contract=self.contract,
                             apply=True, authorization=plan["plan_id"])
        return ids

    def test_raw_replay_validates_all_identity_and_effect_fields_before_reusing_or_rebuilding(self):
        f = self.f
        f._web_package("single", "local")
        original = self.complete()
        path = f.state / "receipts/completion" / original["study_date"] / (original["receipt_id"] + ".json")
        for edit in (
            dict(package_ids=original["package_ids"] + ["ghost"]),
            dict(source_id="unrelated"), dict(study_date="2000-01-01"),
            dict(receipt_id="wrong"), dict(completion_id="wrong"), dict(status="failed"),
            dict(formal_write_count=1), dict(formal_write_count=False), dict(background_processing="started"),
        ):
            with self.subTest(edit=edit):
                path.write_text(json.dumps({**original, **edit}))
                before = path.read_bytes()
                with self.assertRaises((ValidationError, IdempotencyConflict)):
                    self.complete()
                self.assertEqual(path.read_bytes(), before)
        path.write_text(json.dumps(original))
        self.assertEqual(self.complete(), {**original, "status": "idempotent_noop"})

    def test_extra_id_extra_digest_and_wrong_source_do_not_become_verified(self):
        self.archived_pair()
        receipt = self.complete()
        for change in (dict(package_ids=receipt["package_ids"] + ["ghost"]),
                       dict(package_sha256s=receipt["package_sha256s"] + ["0" * 64]),
                       dict(formal_write_count=False), dict(background_processing="started"),
                       dict(source_id="wrong")):
            with self.subTest(change=change), patch.object(
                    vocab_handoff, "complete_article_packages", return_value={**receipt, **change}
            ), self.assertRaises(ValidationError):
                self.handoff()

    def test_retrieval_key_drift_cannot_hide_one_of_two_packages(self):
        package, _ = self.archived_pair()
        f = self.f
        loc = f.repo / "wiki/raw_archives" / (package + ".md")
        text = loc.read_text()
        needle = "  - " + json.dumps(f.source_id) + "\n"
        self.assertIn(needle, text)
        loc.write_text(text.replace(needle, ""))
        for fn in (self.complete, self.handoff):
            with self.subTest(fn=fn.__name__), self.assertRaises(ValidationError):
                fn()
        self.assertFalse((f.state / "receipts/completion").exists())
        loc.write_text(text)
        self.assertEqual(len(self.complete()["package_ids"]), 2)

    def test_missing_pointer_cannot_hide_a_completed_package(self):
        package, other = self.archived_pair()
        state = self.f.state
        pointer, = (state / "archive-pointers").glob(f"*/{package}.json")
        missing = pointer.with_suffix(".missing")
        pointer.rename(missing)
        for fn in (self.complete, self.handoff):
            with self.subTest(fn=fn.__name__), self.assertRaises(ValidationError):
                fn()
        self.assertFalse((state / "receipts/completion").exists())
        pointer.with_suffix(".missing").rename(pointer)
        self.assertEqual(set(self.complete()["package_ids"]), {package, other})

    def test_snapshot_replay_does_not_accept_zero_or_size_with_changed_json_type(self):
        self.f._web_package("numeric", "local")
        receipt = self.complete()
        path = Path(receipt["export_json"])
        expected = json.loads(path.read_bytes())
        for field, wrong in (("formal_write_count", False), ("package_count", 1.0)):
            path.write_text(json.dumps({**expected, field: wrong}))
            with self.subTest(field=field):
                with self.assertRaises((IdempotencyConflict, ValidationError)):
                    self.complete()
                self.assertIs(type(json.loads(path.read_bytes())[field]), type(wrong))
        path.write_text(json.dumps(expected))
        self.assertEqual(self.complete()["status"], "idempotent_noop")

    def test_calendar_cutoff_must_be_canonical_before_snapshot_creation(self):
        self.f._web_package("since", "local")
        for day in ("2026-09-31", "2026-9-30", "2026-09-29T00:00:00", "2026-09-29/", ""):
            with self.subTest(day=day), self.assertRaises(ValidationError):
                self.complete(day)
        self.assertFalse((self.f.state / "receipts/completion").exists())
        self.assertEqual(self.complete("2026-09-30")["study_date"], "2026-09-30")


class CompletionShape(unittest.TestCase):
    def test_created_and_replayed_legacy_aliases_require_an_explicit_catalog_binding(self):
        from english_pipeline.article_completion import completion_matches
        rows = [{"package_id": "p1", "package_sha256": "1" * 64, "closure_status": "already_consumed"}]
        proof = dict(schema_version="english_article_completion_receipt_v2", package_ids=["p1"],
                     package_sha256s=["1" * 64], formal_write_count=0, background_processing="none")
        binding = dict(source_id="new", reference_id="old")
        for state in ("created", "idempotent_noop"):
            for canonical in ("new", "old"):
                receipt = {**proof, "status": state, "source_id": canonical}
                with self.subTest(state=state, canonical=canonical):
                    self.assertIs(completion_matches(receipt, rows, binding), True)
                    self.assertIs(completion_matches(receipt, rows, {"source_id": "other"}), False)
                    self.assertIs(completion_matches(receipt, [{**rows[0], "closure_status": "pending"}],
                                                      binding), False)
                    for bad in (False, 0.0, None, [], {}):
                        self.assertIs(completion_matches({**receipt, "formal_write_count": bad}, rows, binding), False)
                        self.assertIs(completion_matches(receipt, bad, binding), False)
                        self.assertIs(completion_matches(receipt, rows, bad), False)
