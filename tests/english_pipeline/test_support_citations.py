"""Optional sentence citations use the native ranker and frozen synthetic packages."""
from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from english_pipeline import sentence_support
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, load_json
from english_pipeline.vocab_handoff import create_vocab_handoff
from tests.english_pipeline import test_ranked_examples as examples
from tests.english_pipeline.test_properties_formal_receipts import snapshot


class ClosedSupport(unittest.TestCase):
    # The direct path and citation path share package capture and CLI fixtures.
    # Only this fixture supplies an indexed sentence-support candidate.
    setUp = examples.RankedExamples.setUp
    capture = examples.RankedExamples.capture
    check = examples.RankedExamples.check
    prepare_example = examples.RankedExamples.prepare_example
    rank_cli = examples.RankedExamples.rank_cli

    def prepare(self, *, second=None, first_text="first translation"):
        f = self.f
        self.old = self.capture("first", 9, first_text)
        if second is not None:
            self.new = self.capture("second", 10, "later translation", **second)
        provider = f.fixture._actions_provider(set())

        def with_candidate(day, path, manifest):
            actions = provider(day, path, manifest)
            support = actions.with_name(manifest["batch_id"] + ".support.json")
            proposal = load_json(support)
            for row in proposal["records"]:
                if row["package_id"] == self.old:
                    row["vocabulary_candidates"] = [dict(item="source", kind="word", evidence_ref_indexes=[0])]
            atomic_write_json(support, proposal)
            return actions

        with patch.object(f.fixture, "_actions_provider", return_value=with_candidate):
            f._apply_plan(archive_contract=self.contract)
        handoff = create_vocab_handoff(f.repo, f.state, source_id=f.source_id, archive_contract=self.contract)
        self.path = Path(handoff["handoff_path"])
        self.query = sentence_support.query_sentence_support(f.state, source_id=f.source_id, sentence_id="S01")
        record = self.query["records"][0]["record"]
        binding = record["vocabulary_candidates"][0]["evidence_refs"][0]
        self.support = dict(support_key=record["support_key"], evidence_ref=binding)
        self.ref = dict(item="source", package_id=self.old, message=0, quote=first_text, support=self.support)
        self.choice = dict(priority="B", occurrence=0, meaning="origin", bank_id=None, review_note="Check the noun.")
        self.submission = dict(handoff_id=handoff["handoff_id"], observations={"term": self.ref},
                               choices={"term": self.choice})

    def test_exact_candidate_replays_with_private_provenance_only(self):
        self.prepare()
        before = snapshot(self.f.repo.parent)
        result = self.check()
        self.assertEqual(self.check(), result)
        self.assertEqual(snapshot(self.f.repo.parent), before)
        audit = result["internal_provenance"]["term"]
        self.assertEqual(audit["support_key"], self.support["support_key"])
        self.assertEqual(audit["evidence_ref"], self.support["evidence_ref"])
        self.assertEqual(audit["role"], "verified")
        visible = result["items"][0]["occurrences"][0]
        self.assertEqual(visible["evidence_ref"]["package_id"], self.old)
        self.assertEqual(set(visible["evidence_ref"]), {"package_id", "package_sha256", "pointer", "kind"})
        self.assertNotIn("support_key", json.dumps(result["items"]))
        self.assertNotIn(audit["evidence_ref"]["resolved_node_sha256"], json.dumps(result["items"]))
        self.ref.pop("support")
        direct = self.check()
        self.assertNotIn("internal_provenance", direct)
        self.assertEqual(direct["items"], result["items"])

    def test_support_is_optional_for_a_frozen_example_but_its_index_is_pinned_when_cited(self):
        from english_pipeline import candidates

        sentence = self.prepare_example()
        support = self.ref.pop("support")
        with patch.object(sentence_support, "current_index_sha256", side_effect=AssertionError("uncited support index")):
            direct = self.check()
        self.assertIn(sentence, str(direct["items"]))
        self.assertEqual(set(direct["internal_provenance"]["term"]), {"example"})
        self.ref["support"] = support
        cited = self.check()
        self.assertEqual(direct["items"], cited["items"])
        self.assertEqual(cited["internal_provenance"]["term"]["support_key"], support["support_key"])
        check = candidates.check_handoff_example
        actual = sentence_support.current_index_sha256
        changed = False

        def drift(*args, **kwargs):
            nonlocal changed
            result = check(*args, **kwargs)
            changed = True
            return result

        def digest(state):
            return "changed" if changed else actual(state)

        with patch.object(candidates, "check_handoff_example", side_effect=drift), \
             patch.object(sentence_support, "current_index_sha256", side_effect=digest):
            with self.assertRaisesRegex(ValidationError, "sentence support changed"):
                self.check()

    def test_reopens_original_even_if_current_projection_claims_changed_node(self):
        self.prepare()
        for edit in (dict(package_id="wrong"), dict(package_sha256="a" * 64), dict(pointer="conversation.json#/messages/7"),
                     dict(resolved_node_sha256="b" * 64), dict(kind="assistant_message"), dict(resolved_role="assistant")):
            with self.subTest(edit=edit):
                changed = deepcopy(self.query)
                altered = changed["records"][0]["record"]["vocabulary_candidates"][0]["evidence_refs"][0]
                altered.update(edit)
                self.ref["support"] = dict(self.support, evidence_ref=altered)
                with patch.object(sentence_support, "query_sentence_support", return_value=changed), self.assertRaises(ValidationError):
                    self.check()
        for edit in (dict(support=None), dict(support=dict(self.support, support_key="wrong")), dict(item="sentence")):
            self.submission["observations"]["term"] = dict(self.ref, support=self.support) | edit
            with self.subTest(edit=edit), self.assertRaises(ValidationError):
                self.check()

    def test_nonready_record_and_private_values_cannot_be_published_as_notes(self):
        self.prepare()
        for edit in (dict(status="unavailable"), dict(records=[])):
            with self.subTest(edit=edit), patch.object(sentence_support, "query_sentence_support",
                    return_value=dict(self.query, **edit)), self.assertRaises(ValidationError):
                self.check()
        for value in (self.support["support_key"], self.support["evidence_ref"]["resolved_node_sha256"],
                      self.query["records"][0]["record_sha256"]):
            self.choice.update(review_note="Imported from " + value)
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.check()

    def test_old_support_only_routes_to_revalidated_latest_same_origin(self):
        self.prepare(second={"prefix": True})
        with self.assertRaises(ValidationError):
            self.check()
        self.ref.update(package_id=self.new, message=1)
        with self.assertRaises(ValidationError):
            self.check()
        self.ref.update(quote="later translation")
        result = self.check()
        current = result["items"][0]["occurrences"][0]["evidence_ref"]
        self.assertEqual((current["package_id"], current["pointer"]), (self.new, "conversation.json#/messages/1"))
        audit = result["internal_provenance"]["term"]
        self.assertEqual((audit["role"], audit["evidence_ref"]["package_id"]), ("routing", self.old))
        self.ref.update(message=0, quote="Another answer.")
        with self.assertRaises(ValidationError):
            self.check()

    def test_same_sentence_different_event_is_neither_replacement_nor_valid_route(self):
        self.prepare(second={"mid": "different"})
        result = self.check()
        self.assertEqual(result["internal_provenance"]["term"]["role"], "verified")
        self.ref.update(package_id=self.new, quote="later translation")
        with self.assertRaises(ValidationError):
            self.check()

    def test_newer_non_evidence_cannot_authorize_a_claim_or_restore_the_old_projection(self):
        self.prepare(second={"prefix": True, "metadata": {"learning_evidence": False}})
        with self.assertRaises(ValidationError):
            self.check()
        self.ref.update(package_id=self.new, message=1, quote="later translation")
        with self.assertRaises(ValidationError):
            self.check()

    def test_unrelated_thread_and_withdrawn_source_are_not_current_evidence(self):
        self.prepare(second={"thread": "other"})
        self.assertEqual(self.check()["internal_provenance"]["term"]["role"], "verified")
        self.ref.update(package_id=self.new, quote="later translation")
        with self.assertRaises(ValidationError):
            self.check()
        self.ref.update(package_id=self.old, quote="first translation")
        atomic_write_json(self.f.state / "memory/lifecycle.json",
                          dict(invalidated_episode_ids=[self.old + ":S01"]))
        with self.assertRaises(ValidationError):
            self.check()

    def test_mix_of_direct_and_cited_occurrences_never_borrows_a_support_record(self):
        self.prepare_example(second={"mid":"another-attempt"})
        other = dict(self.ref, package_id=self.new, quote="later translation")
        other.pop("support")
        self.submission["observations"]["other"] = other
        self.submission["choices"]["other"] = dict(self.choice, example=dict(self.choice["example"], syllabus_ref="missing"))
        result = self.rank_cli()
        first, second = result["items"][0]["occurrences"]
        rows = {row["id"]:row for row in (first, second)}
        self.assertEqual(rows["other"]["evidence_ref"]["package_id"], self.new)
        self.assertNotIn("generated_example", rows["other"])
        self.assertEqual(set(result["internal_provenance"]), {"term"})
        proof = result["internal_provenance"]["term"]
        self.assertEqual(proof["evidence_ref"], proof["example"]["evidence_ref"])
        self.assertEqual(proof["support_key"], self.support["support_key"])
        self.assertEqual(result["example_checks"]["term"]["status"], "passed")

    def test_support_marker_in_a_card_withholds_only_the_generated_example(self):
        sentence = self.prepare_example()
        self.choice["example"]["translation"] += self.support["support_key"]
        result = self.rank_cli()
        self.assertNotIn(sentence, str(result["items"]))
        self.assertNotIn(self.support["support_key"], str(result["items"]))
        self.assertEqual(result["example_checks"]["term"]["status"], "reference_gap")
        proof = result["internal_provenance"]["term"]
        self.assertEqual(proof["support_key"], self.support["support_key"])
        self.assertNotIn("example", proof)
        self.assertEqual(result["items"][0]["occurrences"][0]["source_sentence"], "A source sentence.")
