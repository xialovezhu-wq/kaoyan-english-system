"""Synthetic, package-backed checks for admission to the formal writer."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from english_pipeline import writer
from english_pipeline.constants import MASTER_HEADER, MASTERED_HEADER, SP_FIELDS
from english_pipeline.errors import ValidationError
from english_pipeline.formal import read_csv
from english_pipeline.packages import create_conversation_package, validate_evidence_refs
from english_pipeline.util import file_sha256, object_sha256
from english_pipeline.writer import validate_sol_actions


DAY = "2031-02-03"
STAMP = DAY + "T08:00:00+08:00"
SOURCE = 'The café sign reads "Open".\nOnly on Mondays.'
ANSWER = "I open the café on Mondays."
REASON = "The sign limits the days."
NOTE = "An annotation is not a response."
TAG = "independent_correct_use"


class FormalEvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        root, receipt = create_conversation_package(self.repo / "intake", {
            "idempotency_key": "fixture", "segment_key": "fixture", "thread_ref": "fixture",
            "capture_mode": "independent_unit", "occurred_at": STAMP,
            "source": {"source_id": "sign", "sentence_id": "S01", "source_hash": "a" * 64,
                       "source_kind": "article", "source_sentence": SOURCE,
                       "paragraph_context": "Next week.", "answer_exposure": "answer_free"},
            "conversation": [
                {"role": "user", "content": f"{SOURCE}\n\n> Copied commentary.\n\n{ANSWER} {REASON}",
                 "metadata": {"evidence_tags": [TAG], "nested": {"role": "user", "content": NOTE,
                               "metadata": {"evidence_tags": [TAG]}}}},
                {"role": "assistant", "content": "Read the final line."},
                {"role": "user", "content": "A different answer."},
            ],
        })
        self.identity = {key: receipt[key] for key in ("package_id", "package_sha256")}
        self.manifest = {
            "schema_version": "english_nightly_manifest_v3", "batch_id": "fixture", "study_date": DAY,
            "package_sha256s": [receipt["package_sha256"]], "formal_snapshot": {"learning_events": {}},
            "package_documents": [{**self.identity, "path": str(root),
                                   "manifest_sha256": file_sha256(root / "manifest.json")}],
        }
        self.digest = object_sha256(self.manifest)
        self.source = self.ref("source.json#/identity/source_sentence", "source_text")
        self.user = self.ref("conversation.json#/messages/0", "user_message")
        self.assistant = self.ref("conversation.json#/messages/1", "assistant_message")
        self.tagged = dict(self.user, kind=TAG)

    def ref(self, pointer, kind):
        return {**self.identity, "pointer": pointer, "kind": kind}

    def validate(self, kind, refs, **payload):
        action = dict(action_id="one", action_type=kind, evidence_refs=refs, reason="Fixture.", **payload)
        doc = dict(schema_version="english_sol_actions_v2", action_set_id="draft", batch_id="fixture",
                   batch_manifest_sha256=self.digest, created_at=STAMP, formal_write_count=0,
                   formal_writeback="none", producer=dict(role="sol_nightly_reviewer", model="fixture",
                   prompt_version="test"), actions=[action], unresolved=[])
        validate_sol_actions(doc, self.manifest, self.digest, repo_root=self.repo)

    def insert(self, sentence, *refs, count=1):
        row = dict.fromkeys(MASTER_HEADER, "")
        row.update(item="café", type="单词", writing_value="一般", source_article="sign",
                   source_sentence=sentence, date=DAY, last_seen=DAY, appear_count=count)
        self.validate("master_bank_insert", list(refs), row=row)

    def test_only_complete_indexed_messages_can_supply_evidence(self):
        for ref in (self.user, self.tagged):
            with self.subTest(kind=ref["kind"]):
                resolved, = validate_evidence_refs([ref], self.manifest["package_documents"])
                self.assertIn(ANSWER, resolved["value"]["content"])
                for target in ("0/metadata/nested", "0/content", "00", "٠", "9" * 5000):
                    bad = dict(ref, pointer="conversation.json#/messages/" + target)
                    with self.subTest(target=target[:20]), self.assertRaises(ValidationError):
                        validate_evidence_refs([bad], self.manifest["package_documents"])

    def test_source_insert_needs_a_verbatim_span_in_one_cited_text(self):
        other = self.ref("source.json#/identity/paragraph_context", "source_text")
        self.insert(SOURCE, self.source)
        self.insert('The café sign reads "Open".', self.user)
        self.insert("Only on Mondays.", self.source, other)
        for sentence, refs in ((SOURCE.lower(), [self.source]), (SOURCE + "\nNext week.", [self.source, other]),
                               (NOTE, [self.user]), ("assistant", [self.assistant]), (ANSWER, [self.source])):
            with self.subTest(sentence=sentence), self.assertRaises(ValidationError):
                self.insert(sentence, *refs)

    def test_counters_accept_integers_at_their_own_lower_bounds(self):
        fields = dict.fromkeys(SP_FIELDS, "example")
        fields.update({"结构拆解": ["part"], "来源与示例": [SOURCE], "last_used": DAY})
        for name, minimum, propose in (
            ("insert", 1, lambda n: self.insert(SOURCE, self.source, count=n)),
            ("update", 1, lambda n: self.validate("master_bank_update", [self.source], record_id="bank-1",
                                                 updates={"appear_count": n})),
            ("append", 0, lambda n: self.validate("sentence_pattern_append", [self.source],
                                                 fields=dict(fields, use_count=n))),
            ("merge", 0, lambda n: self.validate("sentence_pattern_merge", [self.source], existing_sp_id="SP-001",
                                                additions={"use_count_increment": n})),
        ):
            propose(minimum)
            propose(2)
            for value in (True, False, minimum - 1, "1", 1.0, None):
                with self.subTest(action=name, value=value), self.assertRaises(ValidationError):
                    propose(value)

    def test_reasoning_must_agree_with_status_and_speaker(self):
        event = dict(event_key="one", kind="answer", origin="daily", task_id=None, source_commit=None,
                     source_id="sign", unit_id="S01", bank_ids=[], sentence_pattern_ids=[], concept_ids=[],
                     observed_at=STAMP, outcome="incorrect", hint_dependence="not_observed",
                     reasoning_status="not_observed", user_response=ANSWER, reasoning="", correction="")

        def check(**changes):
            self.validate("learning_event_append", [self.user, self.assistant], event={**event, **changes})

        check(correction="Read the final line.")
        check(reasoning_status="invalid", reasoning=REASON)
        for changes in (dict(reasoning=NOTE), dict(reasoning=REASON), dict(reasoning="Read the final line."),
                        dict(kind="correction", reasoning_status="invalid", reasoning="Read the final line."),
                        dict(correction=NOTE)):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                check(**changes)

    def test_mastery_requires_the_tagged_learners_own_words(self):
        row = dict.fromkeys(MASTERED_HEADER, "")
        row.update(item="café", mastered_date=DAY, evidence_context="sign", proof_note="Unguided use.")
        refs = [self.tagged, self.ref("conversation.json#/messages/2", "user_message"), self.assistant]

        def propose(sentence):
            self.validate("mastered_insert", refs, mastery_evidence_kind=TAG, row=dict(row, evidence_sentence=sentence))

        propose(ANSWER)
        for sentence in (SOURCE, "Copied commentary.", "A different answer.", "Read the final line.", NOTE):
            with self.subTest(sentence=sentence), self.assertRaises(ValidationError):
                propose(sentence)

    def test_independent_success_cannot_borrow_an_unrelated_tag(self):
        refs = [self.tagged, self.ref("conversation.json#/messages/2", "user_message")]
        event = dict(event_key="result", kind="answer", origin="daily", task_id=None, source_commit=None,
                     source_id="sign", unit_id="S01", bank_ids=[], sentence_pattern_ids=[], concept_ids=[],
                     observed_at=STAMP, outcome="correct", hint_dependence="none", reasoning_status="valid",
                     user_response=ANSWER, reasoning=REASON, correction="")
        self.validate("learning_event_append", refs, event=event)
        with self.assertRaises(ValidationError):
            self.validate("learning_event_append", refs, event=dict(event, user_response="A different answer."))


class FormalCsvTests(unittest.TestCase):
    def test_missing_and_extra_cells_fail_but_explicit_empty_cells_survive(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample.csv"
            path.write_text('id,note,end\n1,"two, parts",\n2,,\n', encoding="utf-8")
            header = ["id", "note", "end"]
            self.assertEqual(read_csv(path, header), [{"id": "1", "note": "two, parts", "end": ""},
                                                      {"id": "2", "note": "", "end": ""}])
            for bad in ("1,note", "1,note,,"):
                path.write_text(f"id,note,end\n{bad}\n", encoding="utf-8")
                with self.subTest(row=bad), self.assertRaises(ValidationError):
                    read_csv(path, header)


class FormalReplayTests(unittest.TestCase):
    def test_prior_case_insensitive_commit_can_only_replay_its_exact_bytes(self):
        from tests.english_pipeline.test_formal_model_review import FormalModelReviewTests
        from tests.english_pipeline.test_properties_formal_receipts import review_policy, snapshot

        case = FormalModelReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        review_policy(case, False)
        request = case.fixture._request("model-review-action", resolved=True)
        sentence = request["source"]["source_sentence"]
        request["source"]["source_sentence"] = sentence.lower()
        # Reproduce the old case-insensitive admission only while creating the original receipt.
        with patch.object(case.fixture, "_request", return_value=request), patch.object(
            writer, "evidence_texts", return_value=[sentence]
        ):
            args = case.batch()
            original = writer.apply_nightly(case.state, case.repo, **args)
        self.assertEqual(original[1]["formal_write_count"], 1)
        changed = case.fixture.root / "changed.json"
        changed.write_bytes(args["actions_path"].read_bytes() + b"\n")
        before = snapshot(case.fixture.root)
        with self.assertRaisesRegex(ValidationError, "source_sentence"):
            writer.apply_nightly(case.state, case.repo, **dict(args, apply=False))
        with self.assertRaises(ValidationError):
            writer.apply_nightly(case.state, case.repo, **dict(args, actions_path=changed))
        self.assertEqual(writer.apply_nightly(case.state, case.repo, **args), original)
        self.assertEqual(snapshot(case.fixture.root), before)
