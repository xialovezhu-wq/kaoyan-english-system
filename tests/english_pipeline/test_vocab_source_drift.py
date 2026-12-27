"""A changed article and an unfinished archive require different recovery steps."""
from pathlib import Path
import unittest
from unittest.mock import patch

from english_pipeline import vocab_handoff as handoff
from english_pipeline.errors import SourceHashMismatch, ValidationError
from tests.english_pipeline import test_vocab_handoff as fixtures
from tests.english_pipeline.test_properties_formal_receipts import snapshot


class HandoffSourceTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.VocabHandoffTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.contract = self.f.fixture._volume_contract()
        package = self.f._web_package("original", "local")
        self.f._apply_plan(archive_contract=self.contract)
        exported = handoff.create_vocab_handoff(
            self.f.repo, self.f.state, source_id=self.f.source_id, archive_contract=self.contract)
        self.path = Path(exported["handoff_path"])
        self.submission = dict(
            handoff_id=exported["handoff_id"],
            observations={"term": dict(item="source", package_id=package["package_id"],
                                       message=0, quote="first translation")},
            choices={"term": dict(priority="B", occurrence=0, meaning="origin",
                                  bank_id=None, review_note="Check the noun.")})

    def rank(self):
        before = snapshot(self.f.repo.parent)
        try:
            return handoff.rank_handoff(self.f.repo, self.f.state, self.path, self.submission,
                                        archive_contract=self.contract)
        finally:
            self.assertEqual(snapshot(self.f.repo.parent), before)

    def test_changed_article_is_distinct_from_pending_archive_closure(self):
        result = self.rank()
        self.assertEqual((result["source_hash"], result["formal_write_count"]), (self.f.source_hash, 0))
        self.assertEqual(result["items"][0]["item"], "source")
        with patch.object(handoff, "_trusted_consumed_pointer", return_value=None):
            with self.assertRaisesRegex(ValidationError, "trusted_archive_closure"):
                self.rank()
            article = self.f.repo / self.f.article_path
            article.write_text(article.read_text().replace("source sentence", "different passage"))
            with self.assertRaises(SourceHashMismatch):
                self.rank()

    def test_invalid_handoff_cannot_request_source_or_archive_details(self):
        self.submission["handoff_id"] = "other"
        with patch.object(handoff, "_source_binding", side_effect=AssertionError("unexpected source read")):
            with self.assertRaisesRegex(ValidationError, "invalid vocabulary handoff"):
                self.rank()
