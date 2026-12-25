"""An independent-use reference must support the learner's reported answer."""
import itertools
import tempfile
import unittest
from pathlib import Path

from english_pipeline import packages, writer
from english_pipeline.errors import ValidationError
from english_pipeline.util import bytes_sha256, file_sha256, object_sha256, sentence_sha256


DAY = "2031-01-02"
STAMP = DAY + "T09:00:00+08:00"
ANSWER = "I chose amber."
REASON = "The lamp is yellow."
SOURCE = "The example reads: I chose amber. The next example is blue."
TAG = "independent_correct_use"
ITEM = "20310102-001"


class IndependentResponseBindingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name).resolve()
        messages = []
        kinds = []

        def add(content, tagged=False, role="user"):
            messages.append({"role": role, "content": content, "created_at": STAMP,
                             "metadata": {"evidence_tags": [TAG] if tagged else []}})
            kinds.append(TAG if tagged else role + "_message")
            return len(messages) - 1

        self.nodes = {}
        for answer, reason, tag in itertools.product((False, True), repeat=3):
            text = " ".join(part for part, present in ((ANSWER, answer), (REASON, reason)) if present)
            self.nodes[answer, reason, tag] = add(text or "My other example uses violet.", tag)
        self.quoted = add("> " + ANSWER + "\n\nA separate example.", True)
        self.pasted = add(SOURCE + "\nMy other example uses violet.", True)
        self.own_after_quote = add("> An example.\n\n" + ANSWER, True)
        self.assistant = add("Check the color again.", role="assistant")
        root, receipt = packages.create_conversation_package(self.repo / "intake", {
            "capture_mode": "independent_unit", "idempotency_key": "fixture", "segment_key": "fixture",
            "thread_ref": "synthetic", "occurred_at": STAMP, "conversation": messages, "missing_fields": [],
            "source": {"source_id": "LAMP", "sentence_id": "S01", "source_kind": "article",
                       "source_sentence": SOURCE, "source_hash": sentence_sha256(SOURCE),
                       "answer_exposure": "answer_free"}})
        binding = {"package_id": receipt["package_id"], "package_sha256": receipt["package_sha256"]}
        document = {**binding, "path": str(root), "manifest_sha256": file_sha256(root / "manifest.json")}
        self.manifest = {"schema_version": "english_nightly_manifest_v3", "study_date": DAY,
                         "batch_id": "EN-BATCH-20310102-ABCDEF012345", "package_documents": [document],
                         "package_sha256s": [binding["package_sha256"]],
                         "formal_snapshot": {"learning_events": {"sha256": bytes_sha256(b"")}}}
        self.refs = [{**binding, "pointer": f"conversation.json#/messages/{i}", "kind": kind}
                     for i, kind in enumerate(kinds)]
        # All individual references are genuine. Rejections must concern the selected combination.
        packages.validate_evidence_refs(self.refs, [document])

    def validated_action(self, indexes, kind, **fields):
        event = {"event_key": "sample", "kind": kind, "origin": "daily", "task_id": None, "source_commit": None,
                 "source_id": "LAMP", "unit_id": "S01", "bank_ids": [ITEM], "concept_ids": [],
                 "sentence_pattern_ids": [], "observed_at": STAMP, "outcome": "correct", "hint_dependence": "none",
                 "reasoning_status": "valid", "user_response": ANSWER, "reasoning": REASON, "correction": "", **fields}
        action = {"action_type": "learning_event_append", "action_id": "sample", "reason": "Synthetic observation.",
                  "event": event, "evidence_refs": [self.refs[i] for i in indexes]}
        digest = object_sha256(self.manifest)
        proposal = {"schema_version": "english_sol_actions_v2", "action_set_id": "SYNTHETIC",
                    "batch_id": self.manifest["batch_id"], "batch_manifest_sha256": digest, "created_at": STAMP,
                    "producer": {"role": "sol_nightly_reviewer", "model": "fixture", "prompt_version": "fixture"},
                    "formal_write_count": 0, "formal_writeback": "none", "actions": [action], "unresolved": []}
        writer.validate_sol_actions(proposal, self.manifest, digest, repo_root=self.repo)
        return action

    def review_events(self, action):
        result = writer._simulate([action], [], master_rows=[{"id": ITEM, "item": "amber"}], mastered_rows=[],
                                  sp_text="", review_status_records=[], learning_event_records=[],
                                  study_date=DAY, dry_run=True)
        self.assertEqual([row["event"] for row in result[7]], [action["event"]])
        return [row["event_type"] for row in result[3]]

    def test_tag_belongs_to_the_answer_even_when_reason_is_cited_separately(self):
        # Every pair has an answer, a reason and a tag somewhere. Only their attribution varies.
        count = 0
        for pair in itertools.permutations(self.nodes, 2):
            if not all(any(column) for column in zip(*pair)):
                continue
            indexes = [self.nodes[row] for row in pair]
            supported = any(answer and tagged for answer, _, tagged in pair)
            for kind in ("answer", "review"):
                count += 1
                with self.subTest(messages=pair, kind=kind):
                    if supported:
                        action = self.validated_action(indexes, kind)
                        self.assertEqual(self.review_events(action), ["independent_mastery_confirmed"])
                    else:
                        with self.assertRaises(ValidationError):
                            self.validated_action(indexes, kind)
        self.assertEqual(count, 52)

    def test_only_the_cited_independent_reference_can_support_the_answer(self):
        actual = self.nodes[True, True, True]
        unrelated = self.nodes[False, False, True]
        for kind, claimed in itertools.product(("answer", "review"), (True, False)):
            with self.subTest(kind=kind, claimed=claimed):
                self.refs[actual]["kind"] = TAG if claimed else "user_message"
                if claimed:
                    self.assertEqual(self.review_events(self.validated_action([actual], kind)),
                                     ["independent_mastery_confirmed"])
                else:
                    with self.assertRaises(ValidationError):
                        self.validated_action([actual, unrelated], kind)

    def test_quoted_and_pasted_answers_cannot_borrow_an_untagged_response(self):
        actual = self.nodes[True, True, False]
        for tagged, kind, reverse in itertools.product((self.quoted, self.pasted), ("answer", "review"), (False, True)):
            with self.subTest(tagged=tagged, kind=kind, reverse=reverse):
                refs = [tagged, actual] if reverse else [actual, tagged]
                with self.assertRaises(ValidationError):
                    self.validated_action(refs, kind)

    def test_an_authored_answer_after_a_quote_can_cite_a_reason_and_a_correction(self):
        refs = [self.own_after_quote, self.nodes[False, True, False], self.assistant]
        for kind, order in itertools.product(("answer", "review"), itertools.permutations(refs)):
            with self.subTest(kind=kind, order=order):
                action = self.validated_action(order, kind, correction="Check the color again.")
                self.assertEqual(self.review_events(action), ["independent_mastery_confirmed"])

    def test_other_observations_retain_their_review_effect(self):
        refs = [self.nodes[False, False, True], self.nodes[True, True, False]]
        for kind in ("answer", "review"):
            for fields, expected in (({"hint_dependence": "hint"}, []), ({"hint_dependence": "explanation"}, []),
                                     ({"reasoning_status": "not_observed", "reasoning": ""}, []),
                                     ({"outcome": "incorrect"}, ["reactivate_for_review"]),
                                     ({"reasoning_status": "invalid"}, ["reactivate_for_review"])):
                with self.subTest(kind=kind, fields=fields):
                    self.assertEqual(self.review_events(self.validated_action(refs, kind, **fields)), expected)
        self.assertEqual(self.review_events(self.validated_action(refs, "correction")), [])
