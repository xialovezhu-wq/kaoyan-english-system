"""Synthetic consistency checks before advancing the current summary."""
from pathlib import Path
import unittest

from english_pipeline.errors import ValidationError
from english_pipeline.memory_lifecycle import mark_formal_memory_pending, memory_closeout_status, read_lifecycle
from english_pipeline.memory_query import query_memory_context
from english_pipeline.packages import create_conversation_package
from english_pipeline.personal_summary import SCHEMA, publish_personal_summaries
from english_pipeline.util import atomic_write_json, file_sha256
from tests.english_pipeline import test_memory_lifecycle as lifecycle
from tests.english_pipeline import test_properties_claims as fixtures


class SummaryBatchConsistencyTests(unittest.TestCase):
    def prepare(self):
        case = fixtures.ClaimProperties()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.case = case
        self.key = "word:request"
        self.record = fixtures.point(self.key, [
            case.episode("original", 0), case.episode("root", 1),
            case.episode("middle", 2, source_episode_id="root"),
            case.episode("leaf", 3, source_episode_id="middle"),
            case.episode("fresh", 4), case.episode("witness", 5),
        ])
        old = fixtures.claim("old", self.key, ["original"], case.text[0])
        existing = fixtures.claim("existing", self.key, ["leaf"], case.text[3])
        case.publish(dict(schema_version=SCHEMA, records=[self.record], memory_claims=[old, existing]))
        self.before = case.snapshot()

    def document(self, *, replacement, withdraw, reverse):
        changes = [fixtures.correction(correction_id="replace", action="supersede", target_claim_ids=["old"],
                                      replacement_claim_id=replacement["claim_id"]),
                   fixtures.correction(correction_id="withdraw", **withdraw)]
        if reverse:
            changes.reverse()
        revised = dict(self.record, teaching_hint="Review the new observation.")
        return dict(schema_version=SCHEMA, records=[revised], memory_corrections=changes,
                    memory_claims=[] if replacement["claim_id"] == "existing" else [replacement])

    def test_replacement_cannot_lose_its_evidence_to_a_sibling_correction(self):
        self.prepare()
        new = fixtures.claim("new", self.key, ["leaf"], self.case.text[3])
        for target in ("root", "middle", "leaf"):
            for reverse in (False, True):
                doc = self.document(replacement=new, withdraw=dict(target_episode_ids=[target]), reverse=reverse)
                with self.subTest(target=target, reverse=reverse):
                    with self.assertRaisesRegex(ValidationError, "replacement"):
                        self.case.preflight(doc)
                    with self.assertRaisesRegex(ValidationError, "replacement"):
                        self.case.publish(doc)
                    self.assertEqual(self.case.snapshot(), self.before)

    def test_a_replacement_claim_cannot_also_be_retracted_in_the_batch(self):
        self.prepare()
        for reverse in (False, True):
            doc = self.document(replacement=dict(claim_id="existing"),
                                withdraw=dict(target_claim_ids=["existing"]), reverse=reverse)
            with self.subTest(reverse=reverse):
                with self.assertRaisesRegex(ValidationError, "replacement"):
                    self.case.preflight(doc)
                with self.assertRaisesRegex(ValidationError, "replacement"):
                    self.case.publish(doc)
                self.assertEqual(self.case.snapshot(), self.before)

    def test_separate_replacement_survives_in_both_orders(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                self.prepare()
                fresh = fixtures.claim("new", self.key, ["fresh"], self.case.text[4])
                doc = self.document(replacement=fresh, withdraw=dict(target_episode_ids=["root"]), reverse=reverse)
                plan = self.case.preflight(doc)
                self.assertEqual(plan["invalidated_episode_ids"], ["leaf", "middle", "root"])
                self.assertEqual(plan["invalidated_claim_ids"], ["existing", "old"])
                self.assertEqual(plan["new_claim_ids"], ["new"])
                self.assertEqual(self.case.snapshot(), self.before)
                self.case.publish(doc)
                final = read_lifecycle(self.case.state)
                for field in ("invalidated_claim_ids", "invalidated_episode_ids"):
                    self.assertEqual(final[field], plan[field])
                result = query_memory_context(self.case.repo, self.case.state, keys=[self.key], view="history")
                self.assertEqual([c["claim_id"] for c in result["matched"][0]["claims"]], ["new"])


class EmptySummaryCoverageTests(unittest.TestCase):
    def setUp(self):
        self.case = lifecycle.MemoryLifecycleTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.repo, self.state = self.case.repo, self.case.state
        self.pointer = self.state / "personal-summary/current.json"
        self.raw, self.verified = self.case.writer(partial=True)
        packages = []
        for key in ("first", "second"):
            root, receipt = create_conversation_package(self.state, dict(
                segment_key=key, thread_ref=key, idempotency_key=key, occurred_at="2026-11-06T08:00:00+08:00",
                source=dict(source_id="fixture", source_hash="a" * 64, sentence_id="S01",
                            source_kind="article", answer_exposure="answer_free", source_sentence="An example."),
                conversation=[dict(role="user", content="My first observation.")]))
            packages.append((root, receipt))
        self.chat = packages[0][0] / "conversation.json"
        self.ids = [r["package_id"] for _, r in packages]
        binding = dict(package_ids=self.ids, package_sha256s=[r["package_sha256"] for _, r in packages],
                       package_dispositions=dict.fromkeys(self.ids, "completed"))
        self.raw.update(status="APPLIED", **binding)
        path = Path(self.verified["writer_receipt_path"])
        atomic_write_json(path, self.raw)
        self.verified.update(writer_receipt_sha256=file_sha256(path), **binding)

    def empty(self, *ids):
        return dict(schema_version=SCHEMA, records=[], coverage=[
            dict(package_id=pid, disposition="no_relevant_points", keys=[], reason="Only previously recorded work.")
            for pid in ids])

    def publish(self, doc):
        return publish_personal_summaries(self.repo, self.state, doc, formal_receipt=self.verified)

    def test_empty_input_must_account_for_each_outstanding_completed_package(self):
        for tracked in (False, True):
            if tracked:
                mark_formal_memory_pending(self.repo, self.state, self.raw)
            before = self.pointer.stat().st_ino, self.pointer.read_bytes(), read_lifecycle(self.state)
            for pid in self.ids:
                with self.subTest(tracked=tracked, pid=pid):
                    with self.assertRaisesRegex(ValidationError, "empty summary"):
                        self.publish(self.empty(pid))
                    self.assertEqual((self.pointer.stat().st_ino, self.pointer.read_bytes(), read_lifecycle(self.state)),
                                     before)

    def test_full_reasoned_empty_coverage_preserves_history_and_replays(self):
        mark_formal_memory_pending(self.repo, self.state, self.raw)
        before = self.pointer.read_bytes()
        doc = self.empty(*reversed(self.ids))
        self.assertEqual(self.publish(doc)["status"], "published")
        self.assertEqual(self.pointer.read_bytes(), before)
        self.assertEqual(memory_closeout_status(self.state, self.raw["receipt_id"])["status"], "ready")
        self.assertTrue(self.publish(doc)["idempotent_replay"])

    def test_nonempty_increment_and_remaining_reason_share_the_same_receipt(self):
        mark_formal_memory_pending(self.repo, self.state, self.raw)
        ep = self.case.episode("fresh", 0, "2026-11-06")
        ep.update(first_attempt="My first observation.", evidence=[dict(
            path=self.chat.relative_to(self.repo).as_posix(), sha256=file_sha256(self.chat), locator="/messages/0")])
        record = dict(self.case.record, episodes=[ep])
        doc = dict(schema_version=SCHEMA, records=[record], coverage=[
            dict(package_id=self.ids[0], disposition="covered", keys=[record["key"]])])
        self.assertEqual(self.publish(doc)["status"], "published")
        progress = memory_closeout_status(self.state, self.raw["receipt_id"])
        self.assertEqual((progress["status"], progress["covered_packages"]), ("pending", [self.ids[0]]))
        before = self.pointer.read_bytes()
        self.assertEqual(self.publish(self.empty(self.ids[1]))["status"], "published")
        self.assertEqual(self.pointer.read_bytes(), before)
        self.assertEqual(memory_closeout_status(self.state, self.raw["receipt_id"])["status"], "ready")
