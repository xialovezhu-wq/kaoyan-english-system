import unittest
from pathlib import Path
from unittest.mock import patch

from english_pipeline.constants import MASTER_HEADER
from english_pipeline.errors import FormalModelReviewPending
from english_pipeline.formal import formal_hashes, serialize_csv
from english_pipeline.formal_model_review import (
    DIMENSIONS, POLICY_SCHEMA, _candidate_pool, _coverage, _guard_duplicate, _guard_relation, _shortlists,
)
from english_pipeline.formal_review_evidence import message_ref, select_evidence
from english_pipeline.memory_store import search_tokens
from english_pipeline.nightly import freeze_nightly
from english_pipeline.packages import create_conversation_package
from english_pipeline.sentence_support import preflight_sentence_support
from english_pipeline.util import atomic_write_json, file_sha256, load_json, utc_now
from english_pipeline.writer import SimulatedWriterCrash, apply_nightly, recover_nightly


class FormalComparisonBoundaryTests(unittest.TestCase):
    def unit(self, item, source, *, target=None, kind="skip_duplicate", bounded=True):
        return {"id": "unit-1", "kind": kind, "item": item, "formal_target": target,
                "excerpts": [{"text": source}], "original_sentences": {source} if bounded else set(),
                "verified_article_refs": {"fixture-article"} if bounded else set()}

    def corpus(self, *items):
        rows = [{"id": f"bank:{i:03}", "formal_id": f"{i:03}", "kind": "formal_bank",
                 "item": item, "text": text} for i, (item, text) in enumerate(items, 1)]
        return rows, [(row, set(search_tokens(row["text"]))) for row in rows]

    def test_explicit_id_survives_both_ranks_and_context_breaks_the_lexical_tie(self):
        phrases = ("charge a fee", "charge a battery", "charge at an enemy", "charge someone with an offence")
        rows, corpus = self.corpus(*[(p, p) for p in phrases])
        utterance = "They charged him with an offence."
        unit = self.unit("charge", utterance, target=" BANK:004 ")
        plan = _candidate_pool([unit], corpus)
        uid = unit["id"]
        lexical = plan[uid]["lexical_candidate_ids"]
        _shortlists([unit], plan, [uid, *lexical], [[1, 0]] * (1 + len(lexical)), {})
        report = _coverage(plan[uid], {}, {row["id"]: row for row in rows})
        self.assertEqual(report["formal_id"], "004")
        self.assertTrue(report["explicit_target_in_pool"])
        self.assertTrue(report["explicit_target_shortlisted"])
        self.assertEqual(report["shortlist_ids"][0], "bank:004")
        self.assertIn("no_verified_vector_cache", report["limits"])

        no_target = _candidate_pool([{**unit, "formal_target": None}], corpus)[uid]
        self.assertEqual(no_target["lexical_candidate_ids"][0], "bank:004")
        missing = _candidate_pool([{**unit, "formal_target": "bank:999"}], corpus)[uid]
        self.assertEqual(missing["target_status"], "missing")
        self.assertEqual(missing["shortlist_ids"], [])

    def test_cache_can_supply_a_nonlexical_candidate_and_new_respects_comparison_scope(self):
        rows, corpus = self.corpus(("forbid", "block access conditional on authorization"))
        source = "The policy prohibits entry without a permit."
        unit = self.unit("prohibit", source, kind="master_bank_insert", bounded=False)
        uid = unit["id"]
        decision = {"source_unit": uid, "candidate_id": None, "relation": "new"}
        plan = _candidate_pool([unit], corpus)
        self.assertEqual(plan[uid]["lexical_candidate_ids"], [])
        held = _guard_relation(decision, unit, None, plan[uid])
        self.assertEqual((held["relation"], held["reason"]), ("unresolved", "required_history_not_compared"))

        cache = {"bank:001": [1.0, 0.0]}
        _shortlists([unit], plan, [uid], [[1.0, 0.0]], cache)
        report = _coverage(plan[uid], cache, {row["id"]: row for row in rows})
        self.assertEqual(report["semantic_candidate_ids"], ["bank:001"])
        self.assertEqual(report["shortlist_ids"], ["bank:001"])
        self.assertEqual(report["compared_formal_count"], 0)

        bounded = self.unit("prohibit", source, kind="master_bank_insert")
        bounded_plan = _candidate_pool([bounded], corpus)[uid]
        self.assertEqual(bounded_plan["history_scope"], "exact_item_and_bound_source")
        self.assertEqual(_guard_relation(decision, bounded, None, bounded_plan)["relation"], "new")

    def test_short_correction_keeps_full_negation_condition_and_explicit_unread_bytes(self):
        source = "They charged him with an offence."
        correction = ("更正。 " + source + " Charge means accuse, not request payment. "
                      "Only when a court issues the charge does this qualification apply.")
        long_text = "General discussion. " * 102 + "\n\n" + correction + "\n\n" + "Additional notes. " * 55
        package = {"package_id": "fixture", "package_sha256": "a" * 64}
        original = {"role": "user", "sequence": 1, "created_at": "2026-11-16T10:00:00+08:00",
                    "content": "My first answer was request payment."}
        assistant = {"role": "assistant", "sequence": 2, "content": long_text}
        refs = [message_ref(package, 0, original), message_ref(package, 1, assistant)]
        excerpts, audit, problems = select_evidence(refs, ("charge", source.casefold()), 2200)
        self.assertFalse(problems)
        self.assertEqual(excerpts[0]["text"], original["content"])
        self.assertEqual([ex["sequence"] for ex in excerpts], [1, 2])
        self.assertIn(correction, excerpts[1]["text"])
        self.assertNotIn("General discussion.", excerpts[1]["text"])
        self.assertEqual(excerpts[1]["source_sha256"], refs[1]["binding"]["resolved_node_sha256"])
        left, right = excerpts[1]["utf8_range"]
        self.assertEqual(long_text.encode()[left:right].decode(), excerpts[1]["text"])
        self.assertEqual([part["utf8_range"] for part in audit[1]["unread"]],
                         [[0, left], [right, len(long_text.encode())]])

        excerpts, audit, problems = select_evidence(refs, ("charge",), 80)
        self.assertEqual(excerpts, [])
        self.assertIn("required_evidence_exceeds_byte_budget", problems)
        self.assertEqual(audit[1]["read_utf8_ranges"], [])


class RateLimited(Exception):
    code = "STUDY_API_HTTP_429"
    request_id = "fixture-local-error"


class FormalModelReviewTests(unittest.TestCase):
    def setUp(self):
        from tests.english_pipeline.test_direct_packages import DirectConversationPackageTests
        fixture = DirectConversationPackageTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        self.fixture = fixture
        self.repo = fixture.repo
        self.state = fixture.state
        atomic_write_json(self.state / "memory/formal-model-review.json",
                          {"schema_version": POLICY_SCHEMA, "enabled": True})
        self.calls = []
        self.fail_decisions = False
        self.model_fixture = patch("english_pipeline.formal_model_review._request", side_effect=self.transport)
        self.model_fixture.start()
        self.addCleanup(self.model_fixture.stop)

    def transport(self, endpoint, payload, trace):
        self.calls.append(endpoint)
        if endpoint == "decisions" and self.fail_decisions:
            raise RateLimited()
        if endpoint == "embeddings":
            self.assertTrue(any("open to dispute" in row for row in payload["input"]))
            return {"model": payload["model"], "_request_id": "fixture-vector", "usage": {"total_tokens": 1},
                    "data": [{"index": i, "embedding": [1.0] + [0.0]*(DIMENSIONS-1)}
                             for i in range(len(payload["input"]))]}
        return {"model": payload["model"], "_request_id": "fixture-decision", "usage": {"input_tokens": 1},
                "answers": [{"type": "choice", "name": row["name"], "choice": "different_scope"}
                            for row in payload["questions"]]}

    def batch(self, *, duplicate=False, empty=False, target="bank:20260826-001"):
        package = None
        row = {"id": "", "date": "2026-08-27", "type": "词组", "item": "open to dispute",
               "source_article": "SYNTHETIC", "source_sentence": "The finding remains open to dispute.",
               "meaning": "仍有争议", "usage": "be open to dispute", "writing_value": "一般", "tags": "source",
               "review_note": "fixture", "appear_count": 1, "last_seen": "2026-08-27"}
        if duplicate:
            (self.repo / "bank/master_bank.csv").write_bytes(serialize_csv(
                [{**row, "id": "20260826-001", "date": "2026-08-26"}], MASTER_HEADER))
        if not empty:
            _, package = create_conversation_package(self.state, self.fixture._request("model-review-action", resolved=True))
        manifest_path, manifest = freeze_nightly(self.state, self.repo, study_date="2026-08-27")
        action = {"action_id": "FA-1", "reason": "isolated synthetic test", "evidence_refs": []}
        if package:
            action["evidence_refs"].append({"package_id": package["package_id"], "kind": "source_text",
                "package_sha256": package["package_sha256"], "pointer": "source.json#/identity/source_sentence"})
        if duplicate:
            action.update(action_type="skip_duplicate", item="open to dispute", target=target)
        else:
            action.update(action_type="master_bank_insert", row=row)
        doc = {"schema_version": "english_sol_actions_v2", "action_set_id": "FORMAL-MODEL-FIXTURE",
            "batch_id": manifest["batch_id"], "batch_manifest_sha256": file_sha256(manifest_path),
            "created_at": utc_now(), "producer": {"role": "sol_nightly_reviewer", "model": "fixture"},
            "formal_write_count": 0, "formal_writeback": "none", "actions": [action] if package else [], "unresolved": []}
        action_path = self.fixture.root / "formal-model-actions.json"
        atomic_write_json(action_path, doc)
        dry_path, dry = apply_nightly(self.state, self.repo, manifest_path=manifest_path, actions_path=action_path)
        self.assertTrue(dry["status"].startswith("DRY_RUN_"))
        self.assertEqual(self.calls, [])
        proposal = self.fixture._write_support_proposal_fixture(self.state, self.repo, manifest_path, dry_path)
        preflight_sentence_support(self.state, manifest_path=manifest_path, proposal_path=proposal,
            dry_run_receipt_path=dry_path, expected_completed_ids=set(manifest["package_ids"]))
        return {"manifest_path": manifest_path, "actions_path": action_path, "authorization": manifest["batch_id"], "apply": True}

    def test_decisions_retry_reuses_real_input_embedding_stage_before_single_apply(self):
        args = self.batch()
        before = formal_hashes(self.repo)
        self.fail_decisions = True
        with self.assertRaises(FormalModelReviewPending):
            apply_nightly(self.state, self.repo, **args)
        self.assertEqual(self.calls, ["embeddings", "decisions"])
        self.assertEqual(formal_hashes(self.repo), before)
        self.assertEqual(list((self.state / "nightly").glob("**/transaction.json")), [])
        self.fail_decisions = False
        path, receipt = apply_nightly(self.state, self.repo, **args)
        self.assertEqual(self.calls, ["embeddings", "decisions", "decisions"])
        self.assertEqual(receipt["formal_write_count"], 1)
        binding = receipt["formal_model_review"]
        receipt_path = Path(binding["receipt_path"])
        self.assertEqual(file_sha256(receipt_path), binding["receipt_sha256"])
        model = load_json(receipt_path)
        self.assertEqual(model["package_ids"], receipt["package_ids"])
        self.assertEqual(model["scope"]["actions_sha256"], receipt["actions_sha256"])
        self.assertEqual([r["execution_mode"] for r in model["requests"]], ["cache", "live"])
        decision = load_json(receipt_path.parent / model["requests"][1]["ledger"])
        self.assertEqual([a["status"] for a in decision["attempts"]], ["blocked", "complete"])
        transaction, = (self.state / "nightly").glob("**/transaction.json")
        self.assertEqual(load_json(transaction)["formal_model_review"], binding)
        self.assertEqual(apply_nightly(self.state, self.repo, **args)[0], path)
        self.assertEqual(self.calls, ["embeddings", "decisions", "decisions"])

    def test_duplicate_only_is_reviewed_and_recovery_never_calls_models_again(self):
        args = self.batch(duplicate=True)
        before = formal_hashes(self.repo)
        with self.assertRaises(SimulatedWriterCrash) as failure:
            apply_nightly(self.state, self.repo, fault_after_receipt=True, **args)
        receipt = load_json(Path(str(failure.exception)))
        self.assertEqual(receipt["formal_write_count"], 0)
        self.assertEqual(receipt["formal_model_review"]["reviewed_unit_count"], 1)
        model = load_json(Path(receipt["formal_model_review"]["receipt_path"]))
        self.assertTrue(model["candidate_coverage"]["unit-1"]["explicit_target_compared"])
        self.assertTrue(model["source_coverage"]["unit-1"]["delivered_to_decisions"])
        self.assertEqual(self.calls, ["embeddings", "decisions"])
        recovered = recover_nightly(self.state, self.repo)
        self.assertEqual(recovered["status"], "PASS")
        self.assertEqual(self.calls, ["embeddings", "decisions"])
        self.assertEqual(formal_hashes(self.repo), before)

    def test_missing_target_stays_pending_without_comparing_a_substitute(self):
        _, receipt = apply_nightly(self.state, self.repo, **self.batch(duplicate=True, target="bank:missing"))
        model = load_json(Path(receipt["formal_model_review"]["receipt_path"]))
        self.assertEqual(model["unreviewed"][0]["reason"], "unresolved_target")
        self.assertEqual(model["candidate_coverage"]["unit-1"]["compared_ids"], [])
        self.assertEqual(model["decisions"][0]["relation"], "unresolved")
        self.assertEqual(self.calls, [])

    def test_empty_batch_does_not_call_either_provider(self):
        args = self.batch(empty=True)
        _, receipt = apply_nightly(self.state, self.repo, **args)
        self.assertEqual(receipt["formal_write_count"], 0)
        self.assertNotIn("formal_model_review", receipt)
        self.assertEqual(self.calls, [])

    def test_unsupported_duplicate_relation_keeps_the_model_verdict_but_requires_review(self):
        unit = {"item": "open to dispute", "formal_target": "known", "verified_article_refs": {"article-A"},
                "excerpts": [{"text": "The finding remains open to dispute."}]}
        model = {"relation": "duplicate", "source_unit": "unit-1", "candidate_id": "bank:known"}
        row = {"id": "bank:known", "formal_id": "known", "kind": "formal_bank",
               "article": "article-A", "item": "open to dispute", "_source_sentence": "The finding remains open to dispute."}
        self.assertEqual(_guard_duplicate(model, unit, row), model)
        nearby = {**row, "item": "dispute", "formal_id": "neighbor"}
        guarded = _guard_duplicate(model, unit, nearby)
        self.assertEqual((guarded["model_relation"], guarded["relation"]), ("duplicate", "unresolved"))
        self.assertEqual(_guard_duplicate(model, unit, {**row, "article": "article-B"})["relation"], "unresolved")
