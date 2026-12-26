"""Validate local choices against synthetic, fully closed vocabulary packages."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from english_pipeline.constants import MASTER_HEADER, MASTERED_HEADER
from english_pipeline.errors import SourceHashMismatch, ValidationError
from english_pipeline.formal import serialize_csv
from english_pipeline.review_status import append_review_status_record, serialize_review_status_ledger
from english_pipeline.util import load_json, object_sha256
from english_pipeline.vocab_handoff import LEGACY_SCHEMA, create_vocab_handoff, rank_handoff
from scripts import english_vocab_handoff
from tests.english_pipeline import test_vocab_handoff as fixtures
from tests.english_pipeline.test_properties_formal_receipts import snapshot


class VocabularyChoices(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.VocabHandoffTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.contract = self.f.fixture._volume_contract()
        self.bank = self.f.repo / "bank"
        self.choice = dict(priority="B", occurrence=0, meaning="origin", bank_id="id1", review_note="A noun.")
        self.omit = dict(priority="exclude", occurrence=None, meaning="", bank_id=None, review_note="")

    def prepare(self, *, pair=False, sentence="A source sentence."):
        f = self.f
        alias = f._corpus_article() if pair else f.source_id
        first = f._web_package("one", "local", source_id=alias, sentence=sentence,
                               user_text=f"{sentence}\n\n> copied note\n\nfirst translation")
        packages = {"one": first}
        if pair:
            packages["two"] = f._web_package("two", "local")
        f._apply_plan(archive_contract=self.contract)
        (self.bank / "master_bank.csv").write_bytes(serialize_csv([
            dict(id="id1", item="source", meaning="origin"), dict(id="id2", item="sentence", meaning="clause"),
        ], MASTER_HEADER))
        self.handoff = create_vocab_handoff(f.repo, f.state, source_id=alias, archive_contract=self.contract)
        self.path = Path(self.handoff["handoff_path"])
        self.submission = dict(
            handoff_id=self.handoff["handoff_id"],
            observations={k: dict(item="source", package_id=p["package_id"], message=0, quote="first translation")
                          for k, p in packages.items()},
            choices={k: self.choice.copy() for k in packages},
        )

    def check(self, submission=None):
        return rank_handoff(self.f.repo, self.f.state, self.path,
                            self.submission if submission is None else submission, archive_contract=self.contract)

    def test_cli_groups_the_same_sense_without_losing_either_package_or_writing(self):
        self.prepare(pair=True)
        submit = self.f.repo / "choices.json"
        submit.write_text(json.dumps(self.submission))
        before = snapshot(self.f.repo.parent)
        output = StringIO()
        with patch("english_pipeline.vocab_handoff.VolumeContract", return_value=self.contract), redirect_stdout(output):
            self.assertEqual(english_vocab_handoff.main([
                "--repo-root", str(self.f.repo), "--rank-handoff", str(self.path), "--submission", str(submit)
            ]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result, self.check())
        item, = result["items"]
        self.assertEqual((item["bank_id"], item["priority"], result["formal_write_count"]), ("id1", "B", 0))
        self.assertEqual(result["formal_version"], self.handoff["formal_version"])
        refs = [row["evidence_ref"] for row in item["occurrences"]]
        self.assertCountEqual([r["package_id"] for r in refs], [r["package_id"] for r in self.submission["observations"].values()])
        self.assertTrue(all(r["pointer"] == "conversation.json#/messages/0" for r in refs))
        for occurrence in item["occurrences"]:
            self.assertEqual(occurrence["source_sentence"][occurrence["start"]:occurrence["end"]], "source")
        self.assertEqual(snapshot(self.f.repo.parent), before)

    def test_invalid_citations_or_decisions_cannot_pass_as_observations(self):
        self.prepare()
        before = snapshot(self.f.repo.parent)
        for group, edit in (
            ("observations", dict(message=True)), ("observations", dict(message=1, quote="teaching")),
            ("observations", dict(quote="A source sentence.")), ("observations", dict(quote="copied note")),
            ("observations", dict(quote="not stated")), ("observations", dict(package_id="elsewhere")),
            ("observations", dict(item="our")), ("choices", dict(occurrence=True)),
            ("choices", dict(occurrence=1)), ("choices", dict(bank_id=None)), ("choices", dict(bank_id="id2")),
            ("choices", dict(priority="unknown")), ("choices", dict(review_note="Correct answer is B")),
            ("choices", self.omit), ("choices", dict(self.omit, priority="duplicate")),
        ):
            bad = deepcopy(self.submission)
            bad[group]["one"].update(edit)
            with self.subTest(edit=edit), self.assertRaises(ValidationError):
                self.check(bad)
        for change in (dict(handoff_id="other"), dict(choices={}), dict(observations={}), dict(added=True)):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                self.check({**self.submission, **change})
        self.assertEqual(snapshot(self.f.repo.parent), before)

    def test_different_package_is_not_a_duplicate_and_distinct_declared_senses_stay_separate(self):
        self.prepare(pair=True)
        self.submission["choices"]["two"] = dict(self.omit, priority="duplicate")
        with self.assertRaises(ValidationError):
            self.check()
        self.submission["choices"]["two"] = dict(self.choice, meaning="supplier", bank_id=None)
        self.assertEqual([item["meaning"] for item in self.check()["items"]], ["origin", "supplier"])
        self.submission["observations"]["again"] = dict(self.submission["observations"]["one"])
        self.submission["choices"]["again"] = dict(self.omit, priority="duplicate")
        self.assertEqual(self.check()["omitted"], {"again": "duplicate"})

    def test_current_exclusion_and_reactivation_require_a_fresh_formal_version(self):
        (self.bank / "mastered_items.csv").write_bytes(serialize_csv([
            dict(item="Source", matched_id="id1", mastered_date="2026-09-12")], MASTERED_HEADER))
        self.prepare()
        with self.assertRaises(ValidationError):
            self.check()
        self.submission["choices"]["one"] = self.omit
        self.assertEqual(self.check()["omitted"], {"one": "exclude"})
        event = append_review_status_record([], event_type="reactivate_for_review", item="source", bank_id="id1",
            study_date="2026-09-14", source_capture_event_ids=[], sentence_evidence=[], reason="Synthetic.")
        (self.bank / "review_exclusion_ledger.jsonl").write_bytes(serialize_review_status_ledger([event]))
        with self.assertRaisesRegex(ValidationError, "handoff changed"):
            self.check()
        fresh = create_vocab_handoff(self.f.repo, self.f.state, source_id=self.f.source_id, archive_contract=self.contract)
        self.assertNotEqual(fresh["handoff_id"], self.submission["handoff_id"])
        self.path = Path(fresh["handoff_path"])
        self.submission.update(handoff_id=fresh["handoff_id"], choices={"one": self.choice})
        self.assertEqual(self.check()["items"][0]["bank_id"], "id1")

    def test_stale_sentence_cannot_be_substituted_for_the_canonical_article(self):
        self.prepare(sentence="Another source sentence.")
        with self.assertRaisesRegex(ValidationError, "learner and article"):
            self.check()

    def test_new_unclosed_package_invalidates_the_old_scope(self):
        self.prepare()
        pending = self.f._web_package("new", "local")
        before = snapshot(self.f.repo.parent)
        with self.assertRaisesRegex(ValidationError, pending["package_id"]):
            self.check()
        self.assertEqual(snapshot(self.f.repo.parent), before)

    def test_numeric_lookalikes_cannot_substitute_for_receipt_or_snapshot_counts(self):
        self.prepare()
        path = Path(self.handoff["article_snapshot_path"])
        original = load_json(path)
        for field, value in (("package_count", True), ("package_count", 1.0),
                             ("formal_write_count", False), ("formal_write_count", 0.0)):
            path.write_text(json.dumps({**original, field: value}))
            before = snapshot(self.f.repo.parent)
            with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                self.check()
            self.assertEqual(snapshot(self.f.repo.parent), before)
        path.write_text(json.dumps(original))
        original = load_json(self.path)
        for key, value in (("required_package_count", True), ("required_web_package_count", False),
                           ("formal_write_count", 0.0), ("article_completion_receipt",
                            dict(original["article_completion_receipt"], formal_write_count=False))):
            changed = {**original, key: value}
            changed.pop("handoff_id")
            changed["handoff_id"] = "EN-VOCAB-HANDOFF-" + object_sha256(changed)[:24].upper()
            self.path.write_text(json.dumps(changed))
            with self.subTest(field=key), self.assertRaises(ValidationError):
                self.check({**self.submission, "handoff_id": changed["handoff_id"]})

    def test_legacy_receipt_uses_only_its_own_identity_and_never_repairs_changed_files(self):
        self.prepare()
        original = load_json(self.path)
        legacy = deepcopy(original)
        legacy.pop("handoff_id")
        legacy["schema_version"] = LEGACY_SCHEMA
        legacy["task_entry"] = {"skill": "retired"}
        legacy["formal_context"]["matching_policy"] = {"old": "retired"}
        legacy["handoff_id"] = "EN-VOCAB-HANDOFF-" + object_sha256(legacy)[:24].upper()
        self.path = self.f.repo / "prior.json"
        self.path.write_text(json.dumps(legacy))
        with self.assertRaises(ValidationError):
            self.check()
        self.submission["handoff_id"] = legacy["handoff_id"]
        before = snapshot(self.f.repo.parent)
        self.assertEqual(self.check()["handoff_id"], legacy["handoff_id"])
        self.assertEqual(snapshot(self.f.repo.parent), before)
        for file, key in (("article_snapshot_path", "source_id"), ("completion_receipt_path", "receipt_id")):
            path = Path(self.handoff[file])
            content = path.read_bytes()
            path.write_text(json.dumps({**load_json(path), key: "wrong"}))
            before = snapshot(self.f.repo.parent)
            with self.subTest(file=file), self.assertRaises(ValidationError):
                self.check()
            self.assertEqual(snapshot(self.f.repo.parent), before)
            path.write_bytes(content)
        article = self.f.repo / self.f.article_path
        article.write_text(article.read_text().replace("source sentence", "different passage"))
        with self.assertRaises(SourceHashMismatch):
            self.check()
