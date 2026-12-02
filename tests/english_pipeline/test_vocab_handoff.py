import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from english_pipeline.backlog import build_backlog_plan, execute_backlog_plan
from english_pipeline.constants import MASTERED_HEADER, MASTER_HEADER
from english_pipeline.errors import SourceHashMismatch, ValidationError
from english_pipeline.learning_state import formal_versions
from english_pipeline.packages import complete_article_packages, create_conversation_package
from english_pipeline.sources import resolve_article_source
from english_pipeline.review_status import append_review_status_record, serialize_review_status_ledger
from english_pipeline.vocab_handoff import create_vocab_handoff


class VocabHandoffTests(unittest.TestCase):
    def setUp(self) -> None:
        from tests.english_pipeline.test_backlog_gate import BacklogGateTests
        self.fixture = BacklogGateTests()
        self.fixture.setUp()
        self.repo, self.state = self.fixture.repo, self.fixture.state
        from tests.english_pipeline.cold_fixture import install_cold_fixture
        install_cold_fixture(self, self.repo.parent)
        articles = self.repo / "articles"
        articles.mkdir(parents=True)
        (articles / "2026-04-24-article.md").write_text(
            "# Article\ndate: 2026-04-24\nsource: test\n\nA source sentence.\n\n"
            "## Questions\n\n31. A question\n[A] one\n[B] two\n[C] three\n[D] four\n",
            encoding="utf-8",
        )
        self.article_path = "articles/2026-04-24-article.md"
        self.source_id = "RAW-ARTICLE-20260424-001"
        self.source_hash = resolve_article_source(
            self.repo, "articles/2026-04-24-article.md"
        )["source_hash"]

    def tearDown(self) -> None:
        self.fixture.tearDown()

    def _web_package(self, key: str = "web-segment", route: str = "web", *,
                     source_id: str | None = None, source_hash: str | None = None) -> dict:
        _, receipt = create_conversation_package(
            self.state,
            {
                "idempotency_key": key,
                "segment_key": key,
                "thread_ref": f"thread:{key}",
                "occurred_at": "2026-09-13T09:00:00+08:00",
                "source": {
                    "source_id": source_id or self.source_id,
                    "source_hash": self.source_hash if source_hash is None else source_hash,
                    "source_article": self.article_path,
                    "source_kind": "article",
                    "answer_exposure": "answer_free",
                    "review_route": route,
                    "sentence_id": "S01",
                    "source_sentence": "A source sentence.",
                },
                "conversation": [
                    {"role": "user", "content": "first translation"},
                    {"role": "assistant", "content": "teaching"},
                ],
            },
        )
        return receipt

    def _plan(self):
        return build_backlog_plan(
            self.state, self.repo, cutoff_date="2026-09-13", include_legacy_audit=False
        )

    def _corpus_article(self):
        self.article_path = "articles/sample-reading.md"
        self.source_id = "RAW-ARTICLE-SAMPLE"
        alias = "EXAM-READING-2020-T3"
        (self.repo / self.article_path).write_text(f"# Sample\n{alias}\n", encoding="utf-8")
        corpus = self.repo / "raw/articles/exam-reading-corpus/2020/text-3.json"
        corpus.parent.mkdir(parents=True)
        corpus.write_text(json.dumps({
            "schema": "exam_reading_practice_safe_v1", "visibility": "practice_safe",
            "reference_id": alias, "source_id": self.source_id, "article_path": self.article_path,
            "passage_paragraphs": ["A source sentence."], "questions": [],
        }), encoding="utf-8")
        self.source_hash = resolve_article_source(self.repo, self.article_path)["source_hash"]
        return alias

    def test_old_and_canonical_ids_gate_and_export_the_same_packages(self):
        alias = self._corpus_article()
        contract = self.fixture._volume_contract()
        def close_pending():
            plan_path, plan = self._plan()
            execute_backlog_plan(self.state, self.repo, plan_path=plan_path,
                                 actions_provider=self.fixture._actions_provider(set()), archive_contract=contract,
                                 apply=True, authorization=plan["plan_id"])
        old = self._web_package("older", "local", source_id=alias)
        close_pending()
        new = self._web_package("newer", "local")
        expected = {old["package_id"], new["package_id"]}
        for name in (self.source_id, alias):
            with self.assertRaisesRegex(ValidationError, new["package_id"]):
                create_vocab_handoff(self.repo, self.state, source_id=name, archive_contract=contract)
            raw = complete_article_packages(self.state, source_id=name, repo_root=self.repo,
                                            idempotency_key="output-only", archive_contract=contract)
            self.assertEqual(set(raw["package_ids"]), expected)
            self.assertEqual(raw["source_id"], self.source_id)
        close_pending()
        first = create_vocab_handoff(self.repo, self.state, source_id=alias, archive_contract=contract)
        replay = create_vocab_handoff(self.repo, self.state, source_id=self.source_id, archive_contract=contract)
        self.assertEqual(first["handoff_id"], replay["handoff_id"])
        self.assertEqual(first["completion_receipt_path"], replay["completion_receipt_path"])
        self.assertEqual(replay["status"], "idempotent_noop")
        self.assertEqual(set(json.loads(Path(replay["completion_receipt_path"]).read_text())["package_ids"]), expected)

    def test_alias_version_conflict_never_creates_a_completion_or_handoff(self):
        alias = self._corpus_article()
        self._web_package("different-version", "local", source_id=alias, source_hash="a"*64)
        with self.assertRaises(SourceHashMismatch):
            create_vocab_handoff(self.repo, self.state, source_id=self.source_id)
        with self.assertRaises(SourceHashMismatch):
            complete_article_packages(self.state, source_id=alias, repo_root=self.repo, idempotency_key="sample")
        self.assertFalse((self.state / "receipts/completion").exists())

    def test_output_only_replay_keeps_a_preexisting_alias_receipt(self):
        alias = self._corpus_article()
        self._web_package("legacy-output", "local", source_id=alias)
        args = {"repo_root": self.repo, "idempotency_key": "original-request"}
        # Earlier releases selected the exact input ID and stored it in the receipt.
        with patch("english_pipeline.sources.package_article_binding",
                   return_value={"source_id": alias, "reference_id": None, "source_hash": None}):
            old = complete_article_packages(self.state, source_id=alias, **args)
        for name in (self.source_id, alias):
            replay = complete_article_packages(self.state, source_id=name, **args)
            self.assertEqual(replay["receipt_id"], old["receipt_id"])
            self.assertEqual(replay["status"], "idempotent_noop")

    def test_shared_corpus_alias_requires_source_review_even_from_unique_canonical_id(self):
        alias = self._corpus_article()
        from english_pipeline.sources import build_source_catalog
        entries = build_source_catalog(self.repo)["entries"]
        binding = next(v for v in entries if v["reference_id"] == alias)
        another = {**binding, "source_id": "RAW-ARTICLE-OTHER", "source_hash": "a"*64}
        with patch("english_pipeline.sources.build_source_catalog", return_value={"entries": [*entries, another]}):
            with self.assertRaisesRegex(ValidationError, "overlap"):
                create_vocab_handoff(self.repo, self.state, source_id=self.source_id)
            with self.assertRaisesRegex(ValidationError, "ambiguous"):
                create_vocab_handoff(self.repo, self.state, source_id=alias)

    def test_output_only_snapshot_still_accepts_unregistered_standalone_sources(self):
        (self.repo / "articles/ordinary-note.md").write_text("An unrelated note.")
        receipt = self._web_package("standalone", "local", source_id="CUSTOM-PASSAGE")
        result = complete_article_packages(self.state, source_id="CUSTOM-PASSAGE", repo_root=self.repo,
                                           idempotency_key="standalone")
        self.assertEqual(result["package_ids"], [receipt["package_id"]])

    def test_pending_web_package_is_rejected_without_outputs(self) -> None:
        self._web_package()
        with self.assertRaisesRegex(ValidationError, "VOCAB_HANDOFF_PENDING"):
            create_vocab_handoff(self.repo, self.state, source_id=self.source_id)
        self.assertEqual(list((self.state / "vocab-handoffs").rglob("*.json")), [])
        self.assertEqual(list((self.state / "receipts/completion").rglob("*.json")), [])

    def test_formal_or_support_only_is_still_rejected(self) -> None:
        self._web_package("formal-only")
        with patch("english_pipeline.web_review_gate.managed_package", return_value=False):
            plan_path, plan = self._plan()
            execute_backlog_plan(
                self.state, self.repo, plan_path=plan_path,
                actions_provider=self.fixture._actions_provider(set()),
                apply=True, authorization=plan["plan_id"], archive=False,
            )
        with self.assertRaisesRegex(ValidationError, "archive_pending"):
            create_vocab_handoff(self.repo, self.state, source_id=self.source_id)

    def test_postcommit_support_pending_is_rejected(self) -> None:
        self._web_package("support-pending")
        contract = self.fixture._volume_contract()
        with (patch("english_pipeline.web_review_gate.managed_package", return_value=False),
              patch("english_pipeline.backlog.refresh_sentence_support",
                    side_effect=OSError("support unavailable"))):
            plan_path, plan = self._plan()
            execute_backlog_plan(
                self.state, self.repo, plan_path=plan_path,
                actions_provider=self.fixture._actions_provider(set()),
                archive_contract=contract, apply=True, authorization=plan["plan_id"],
            )
        with self.assertRaisesRegex(ValidationError, "support_refresh"):
            create_vocab_handoff(self.repo, self.state, source_id=self.source_id,
                                 archive_contract=contract)

    def test_trusted_archive_closure_creates_current_formal_handoff(self) -> None:
        self._web_package("closed-local", route="local")
        contract = self.fixture._volume_contract()
        with patch("english_pipeline.web_review_gate.managed_package", return_value=False):
            plan_path, plan = self._plan()
            execute_backlog_plan(
                self.state, self.repo, plan_path=plan_path,
                actions_provider=self.fixture._actions_provider(set()),
                archive_contract=contract, apply=True, authorization=plan["plan_id"],
            )
        with (self.repo / "bank/master_bank.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=MASTER_HEADER, lineterminator="\n")
            writer.writeheader()
            writer.writerow({"id": "20260913-001", "date": "2026-09-13", "type": "词组",
                             "item": "reuse me", "meaning": "same sense"})
        with (self.repo / "bank/mastered_items.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=MASTERED_HEADER, lineterminator="\n")
            writer.writeheader()
            writer.writerow({"item": "exclude me", "matched_id": "20260913-002",
                             "matched_type": "单词", "mastered_date": "2026-09-13"})
            writer.writerow({"item": "reactivate me", "matched_id": "20260913-003",
                             "matched_type": "单词", "mastered_date": "2026-09-12"})
        reviews = []
        reviews.append(append_review_status_record(
            reviews, event_type="exclude_from_review", item="review only",
            bank_id="20260913-004", study_date="2026-09-13",
            source_capture_event_ids=[], sentence_evidence=[], reason="current review exclusion",
        ))
        reviews.append(append_review_status_record(
            reviews, event_type="reactivate_for_review", item="reactivate me",
            bank_id="20260913-003", study_date="2026-09-13",
            source_capture_event_ids=[], sentence_evidence=[], reason="later real recurrence",
        ))
        (self.repo / "bank/review_exclusion_ledger.jsonl").write_bytes(
            serialize_review_status_ledger(reviews)
        )
        before = formal_versions(self.repo)
        result = create_vocab_handoff(
            self.repo, self.state, source_id=self.source_id, archive_contract=contract
        )
        self.assertEqual(result["status"], "created")
        handoff = json.loads(Path(result["handoff_path"]).read_text())
        self.assertEqual(handoff["required_web_package_count"], 0)
        self.assertEqual(handoff["required_package_count"], 1)
        self.assertEqual(result["next_action"], "continue_vocab_export_in_current_session")
        self.assertEqual(handoff["packages"][0]["closure_status"], "already_consumed")
        self.assertIn("exclude me", handoff["formal_context"]["current_mastered_items"])
        self.assertNotIn("reactivate me", handoff["formal_context"]["current_mastered_items"])
        self.assertIn("review only", handoff["formal_context"]["current_output_exclusions"])
        self.assertNotIn("reactivate me", handoff["formal_context"]["current_output_exclusions"])
        self.assertEqual(handoff["formal_context"]["master_bank_rows"][0]["id"], "20260913-001")
        self.assertIn("reuse existing bank IDs", handoff["formal_context"]["matching_policy"]["same_sense_existing_bank"])
        self.assertEqual(formal_versions(self.repo), before)
        self.assertTrue(Path(result["completion_receipt_path"]).is_file())
        self.assertTrue(Path(result["article_snapshot_path"]).is_file())
        replay = create_vocab_handoff(
            self.repo, self.state, source_id=self.source_id, archive_contract=contract
        )
        self.assertEqual(replay["status"], "idempotent_noop")
        self.assertEqual(replay["handoff_id"], result["handoff_id"])


if __name__ == "__main__":
    unittest.main()
