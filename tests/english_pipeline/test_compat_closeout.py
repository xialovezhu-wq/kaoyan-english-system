"""A historical writer receipt is proof of a past commit, never a new proposal."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

from english_pipeline import backlog, packages, writer
from english_pipeline.constants import MASTER_HEADER
from english_pipeline.errors import AuthorizationError, ValidationError
from english_pipeline.nightly import freeze_nightly
from english_pipeline.util import atomic_write_json, file_sha256, load_json, object_sha256, utc_now
from tests.english_pipeline import test_direct_packages as native
from tests.english_pipeline.test_properties_formal_receipts import snapshot


class HistoricalCloseoutTests(unittest.TestCase):
    def setUp(self):
        fixture = native.DirectConversationPackageTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.fixture = fixture
        self.repo, self.state = fixture.repo, fixture.state
        request = fixture._request("prior-commit", resolved=True)
        sentence = request["source"]["source_sentence"]
        request["conversation"].extend([
            dict(role="user", content=sentence, metadata={"learning_evidence": False}),
            dict(role="user", content="An illustration.", metadata={"example_only": True}),
            dict(role="user", content="Original.", metadata={"annotation": {
                "role": "user", "content": "An annotation."}}),
        ])
        root, capture = packages.create_conversation_package(self.state, request)
        self.day = capture["study_date"]
        self.mf, self.manifest = freeze_nightly(self.state, self.repo, study_date=self.day)
        self.pid = capture["package_id"]
        messages = load_json(root / "conversation.json")["messages"]
        self.legacy, self.refs = [], []
        for index, node in (("00", messages[0]), ("٠", messages[0]), ("4", messages[4]),
                            ("5", messages[5]), ("6/metadata/annotation", messages[6]["metadata"]["annotation"])):
            ref = dict(package_id=self.pid, package_sha256=capture["package_sha256"],
                       pointer="conversation.json#/messages/" + index, kind="user_message")
            self.refs.append(ref)
            binding = dict(ref, resolved_type="conversation_message", resolved_role="user",
                           resolved_node_sha256=object_sha256(node))
            self.legacy.append(dict(binding=binding, value=node))
        row = dict.fromkeys(MASTER_HEADER, "")
        row.update(date=self.day, last_seen=self.day, appear_count=1, type="词组", item="open to dispute",
                   writing_value="一般", source_article=request["source"]["source_id"], source_sentence=sentence)
        action = dict(action_id="one", action_type="master_bank_insert", reason="Fixture.",
                      evidence_refs=self.refs, row=row)
        self.actions = fixture.root / "actions.json"
        atomic_write_json(self.actions, dict(
            schema_version="english_sol_actions_v2", action_set_id="legacy", batch_id=self.manifest["batch_id"],
            batch_manifest_sha256=file_sha256(self.mf), created_at=utc_now(), formal_write_count=0,
            formal_writeback="none", producer=dict(role="sol_nightly_reviewer"), actions=[action], unresolved=[]))
        self.args = dict(manifest_path=self.mf, actions_path=self.actions, authorization=self.manifest["batch_id"])

    def original(self, *, interrupted=False):
        # Reproduce only the old proposal resolver. Use the actual writer,
        # preflight, transaction and journal to seal this synthetic receipt.
        resolve = packages._resolve_evidence_refs

        def legacy_proposal(refs, documents, *, receipt_only):
            if refs == self.refs and not receipt_only:
                return self.legacy
            return resolve(refs, documents, receipt_only=receipt_only)

        with patch.object(packages, "_resolve_evidence_refs", side_effect=legacy_proposal):
            try:
                return self.fixture._apply_with_support_fixture(
                    self.state, self.repo, **self.args, fault_after_receipt=interrupted)
            except writer.SimulatedWriterCrash as exc:
                if not interrupted:
                    raise
                path = Path(str(exc))
                return path, load_json(path)

    def test_only_exact_authorized_commit_replays_and_backlog_keeps_it_closed(self):
        path, receipt = self.original()
        self.assertEqual(receipt["formal_write_count"], 1)
        before = snapshot(self.fixture.root)
        self.assertEqual(packages.validate_canonical_writer_closeout(self.state, path), (receipt, self.manifest))
        self.assertEqual(backlog._validate_target_closeout_after_partial_cleanup(self.state, path, self.pid),
                         (receipt, self.manifest))
        _, plan = backlog.build_backlog_plan(self.state, self.repo, cutoff_date=self.day,
                                             include_legacy_audit=False, persist=False)
        self.assertEqual([(r["package_id"], r["status"]) for r in plan["packages"]], [(self.pid, "archive_pending")])
        self.assertEqual(writer.apply_nightly(self.state, self.repo, **self.args, apply=True), (path, receipt))
        for ref in self.refs:
            with self.subTest(ref=ref["pointer"]), self.assertRaises(ValidationError):
                packages.validate_evidence_refs([ref], self.manifest["package_documents"])
        with self.assertRaises(ValidationError):
            writer.apply_nightly(self.state, self.repo, **self.args, apply=False)
        with self.assertRaises(AuthorizationError):
            writer.apply_nightly(self.state, self.repo, **dict(self.args, authorization="other"), apply=True)
        self.assertEqual(snapshot(self.fixture.root), before)
        self.actions.write_bytes(self.actions.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValidationError, "different bytes"):
            writer.apply_nightly(self.state, self.repo, **self.args, apply=True)

    def test_replay_still_checks_pointer_role_node_package_and_journal_bindings(self):
        path, receipt = self.original()
        for field, change in (("pointer", "conversation.json#/messages/0"), ("resolved_role", "assistant"),
                              ("resolved_node_sha256", "0" * 64), ("package_sha256", "0" * 64)):
            altered = deepcopy(receipt)
            altered["action_results"][0]["resolved_evidence"][0][field] = change
            with self.subTest(field=field), self.assertRaisesRegex(ValidationError, "resolved evidence drift"):
                packages.validate_receipt_resolved_evidence(altered, self.manifest)
        with self.assertRaises(ValidationError):
            packages.validate_receipt_resolved_evidence(dict(receipt, mode="dry_run"), self.manifest)
        different = deepcopy(self.manifest)
        different["package_documents"][0]["manifest_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValidationError, "frozen package binding drift"):
            packages.validate_receipt_resolved_evidence(receipt, different)
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValidationError, "receipt_closed binding mismatch"):
            packages.validate_canonical_writer_closeout(self.state, path)

    def test_committed_interruption_recovers_without_a_second_bank_write(self):
        path, receipt = self.original(interrupted=True)
        before = snapshot(self.repo / "bank")
        self.assertEqual(writer.recover_nightly(self.state, self.repo)["status"], "PASS")
        self.assertEqual(packages.validate_canonical_writer_closeout(self.state, path), (receipt, self.manifest))
        self.assertEqual(snapshot(self.repo / "bank"), before)
