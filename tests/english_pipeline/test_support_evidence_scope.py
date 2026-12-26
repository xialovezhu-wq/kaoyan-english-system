"""Synthetic admission and replay tests for sentence-support evidence."""
import unittest
from unittest.mock import patch

from english_pipeline import sentence_support as support
from english_pipeline.errors import ValidationError
from english_pipeline.nightly import freeze_nightly
from english_pipeline.packages import (
    create_conversation_package, validate_conversation_package,
    validate_evidence_refs, validate_receipt_resolved_evidence,
)
from english_pipeline.util import atomic_write_json, file_sha256, load_json, utc_now
from english_pipeline.writer import apply_nightly
from tests.english_pipeline import test_direct_packages as native


TAG = "independent_correct_use"
VALID = (TAG, [TAG], ["review", TAG])
LEGACY = ("not_" + TAG, TAG + "_draft", {TAG: False}, [TAG, False])


class SupportEvidenceScopeTests(unittest.TestCase):
    def prepare(self, *, protected=False):
        fixture = native.DirectConversationPackageTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.state = fixture.state
        request = fixture._request("support-evidence", resolved=True)
        if protected:
            request["source"]["answer_exposure"] = "protected"
        request["conversation"] = [dict(role="user", content="A learner response.",
                                        metadata={"evidence_tags": tags}) for tags in (*VALID, *LEGACY)]
        self.root, cap = create_conversation_package(self.state, request)
        self.mf, self.manifest = freeze_nightly(self.state, fixture.repo, study_date="2026-08-27")
        self.pid = cap["package_id"]
        ref = dict(package_id=self.pid, package_sha256=cap["package_sha256"],
                   pointer="conversation.json#/messages/0", kind="user_message")
        actions = dict(schema_version="english_sol_actions_v2", action_set_id="support-check",
                       batch_id=self.manifest["batch_id"], batch_manifest_sha256=file_sha256(self.mf),
                       created_at=utc_now(), producer=dict(role="sol_nightly_reviewer", model="fixture"),
                       formal_write_count=0, formal_writeback="none", unresolved=[],
                       actions=[dict(action_id="skip", action_type="skip_duplicate", reason="Synthetic.",
                                     target="bank", item="fixture", evidence_refs=[ref])])
        self.actions = fixture.root / "actions.json"
        atomic_write_json(self.actions, actions)
        self.dry, _ = apply_nightly(self.state, fixture.repo, manifest_path=self.mf, actions_path=self.actions)
        self.path = fixture._write_support_proposal_fixture(self.state, fixture.repo, self.mf, self.dry)
        self.proposal = load_json(self.path)
        self.record, = self.proposal["records"]
        if protected:
            self.record.update(record_kind="protected_sidecar", history_episodes=[])

    def submit(self):
        atomic_write_json(self.path, self.proposal)
        return support.preflight_sentence_support(self.state, manifest_path=self.mf, proposal_path=self.path,
                                                  dry_run_receipt_path=self.dry, expected_completed_ids={self.pid})

    def independent_record(self, indexes):
        self.prepare()
        ref, = self.record["evidence_refs"]
        refs = [dict(ref, kind=TAG, pointer=f"conversation.json#/messages/{index}") for index in indexes]
        self.record["evidence_refs"] = refs
        self.record["history_episodes"][0].update(state="independent", evidence_ref_indexes=list(range(len(refs))))
        self.record["teaching_cues"]["correct_observations"] = [
            dict(text="Independent use.", evidence_state="transfer_verified", evidence_ref_indexes=[0])]

    def test_new_independent_claims_require_exact_tags_even_when_the_writer_only_cited_plain_text(self):
        for index, tags in enumerate(LEGACY, len(VALID)):
            with self.subTest(tags=tags):
                self.independent_record([index])
                with self.assertRaisesRegex(ValidationError, "exact tag"):
                    self.submit()
                self.assertFalse((self.state / "sentence-support").exists())
        self.independent_record(range(len(VALID)))
        path, receipt = self.submit()
        self.assertEqual(receipt["status"], "PASS")
        self.assertEqual(support.validate_sentence_support_preflight(
            self.state, manifest_path=self.mf, actions_path=self.actions, receipt_path=path)[0], receipt)

    def test_a_sealed_legacy_preflight_remains_readable_without_reauthorizing_the_proposal(self):
        self.independent_record([len(VALID)])
        # Simulate only the former admission rule while producing the old, hash-bound receipt.
        with patch("english_pipeline.writer._require_exact_independent_tags"):
            path, receipt = self.submit()
        original = path.read_bytes()
        reopened, proposal = support.validate_sentence_support_preflight(
            self.state, manifest_path=self.mf, actions_path=self.actions, receipt_path=path)
        self.assertEqual(reopened, receipt)
        self.assertEqual(load_json(proposal), self.proposal)
        with self.assertRaisesRegex(ValidationError, "exact tag"):
            self.submit()
        self.assertEqual(path.read_bytes(), original)

    def test_protected_context_must_be_empty_including_its_evidence_indexes(self):
        self.prepare(protected=True)
        context = self.record["paragraph_context"]
        context["evidence_ref_indexes"] = [0]
        with self.assertRaisesRegex(ValidationError, "protected sidecar"):
            self.submit()
        context["evidence_ref_indexes"] = []
        _, receipt = self.submit()
        self.assertEqual((receipt["status"], receipt["record_count"]), ("PASS", 1))

    def test_legacy_receipt_evidence_can_still_be_read_without_upgrading_a_plain_message(self):
        self.prepare()
        original = {p.name: p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        plain, = self.record["evidence_refs"]
        for index, tags in enumerate(LEGACY, len(VALID)):
            with self.subTest(tags=tags):
                plain["pointer"] = f"conversation.json#/messages/{index}"
                tagged = dict(plain, kind=TAG)
                resolved, = validate_evidence_refs([tagged], self.manifest["package_documents"])
                receipt = dict(action_results=[dict(result="skipped", evidence_refs=[tagged],
                                                     resolved_evidence=[resolved["binding"]])])
                validate_receipt_resolved_evidence(receipt, self.manifest)
        _, preflight = self.submit()
        self.assertEqual(preflight["status"], "PASS")
        self.assertEqual(validate_conversation_package(self.root)["package_id"], self.pid)
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir() if p.is_file()}, original)
