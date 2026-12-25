"""Synthetic evidence must keep its speaker, frozen source and comparison scope."""

import itertools
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest.mock import patch

from english_pipeline import formal_model_review as model
from english_pipeline.constants import MASTER_HEADER, MASTERED_HEADER
from english_pipeline.errors import ValidationError
from english_pipeline.formal import formal_hashes, serialize_csv
from english_pipeline.formal_review_evidence import message_ref, select_evidence
from english_pipeline.nightly import freeze_nightly
from english_pipeline.packages import create_conversation_package, validate_evidence_refs
from english_pipeline.summary_source_review import REVIEW_SCHEMA, SummarySourceReview
from english_pipeline.util import file_sha256, load_json, object_sha256
from english_pipeline.writer import validate_sol_actions
from tests.english_pipeline.cold_fixture import install_cold_fixture


DAY = "2026-09-07"
SOURCE = "Café staff charge visitors only on Sundays."
EXAMPLE = "Café staff never charge visitors."
ATTEMPT = "I took charge to mean a fee."
CORRECTION = "Charge means collect a fee here. It does not mean accuse. Only Sunday visitors pay."
SOURCE_POINTER = "source.json#/identity/source_sentence"
TARGET = "20260906-004"


class ReviewEvidenceProperties(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        install_cold_fixture(self, root)
        self.repo = root / "repo"
        self.state = self.repo / "intake"
        self.bank = self.repo / "bank"
        self.bank.mkdir(parents=True)
        (self.bank / "mastered_items.csv").write_bytes(serialize_csv([], MASTERED_HEADER))
        (self.bank / "sentence_patterns.md").write_text("# Sentence Patterns\n")
        self.capture(DAY)

    def capture(self, day):
        filler = "Weather report. " * 95
        explanation = "\n\n".join((filler, CORRECTION, SOURCE + " Another example: " + EXAMPLE, filler))
        return create_conversation_package(self.state, {
            "idempotency_key": day, "segment_key": day, "thread_ref": "fixture:" + day,
            "occurred_at": day + "T09:00:00+08:00",
            "source": {"source_id": "fixture-cafe", "source_hash": "a" * 64, "source_kind": "user_provided",
                       "answer_exposure": "answer_free", "sentence_id": "S01", "source_sentence": SOURCE,
                       "paragraph_context": SOURCE},
            "conversation": [{"role": "user", "content": ATTEMPT + "\n\n" + SOURCE},
                             {"role": "assistant", "content": explanation},
                             {"role": "user", "content": SOURCE},
                             {"role": "user", "content": "> " + EXAMPLE}],
        })

    def freeze(self, rows=(), day=DAY):
        (self.bank / "master_bank.csv").write_bytes(serialize_csv(rows, MASTER_HEADER))
        path, self.manifest = freeze_nightly(self.state, self.repo, study_date=day)
        self.manifest_sha = file_sha256(path)
        self.package, = self.manifest["package_documents"]
        return self.package

    def ref(self, pointer=SOURCE_POINTER, kind="source_text", *, package=None):
        package = package or self.package
        return {"package_id": package["package_id"], "package_sha256": package["package_sha256"],
                "pointer": pointer, "kind": kind}

    def proposal(self, refs, **fields):
        return {"schema_version": "english_sol_actions_v2", "action_set_id": "SYNTHETIC-REVIEW",
                "batch_id": self.manifest["batch_id"], "batch_manifest_sha256": self.manifest_sha,
                "created_at": DAY + "T10:00:00+08:00", "producer": {"role": "sol_nightly_reviewer"},
                "formal_write_count": 0, "formal_writeback": "none", "unresolved": [],
                "actions": [{"action_id": "A-" + object_sha256(fields)[:12], "reason": "Compare cited sources.",
                             "evidence_refs": refs, **fields}]}

    def test_only_a_cited_original_can_replace_the_source_sentence(self):
        self.freeze([self.row(4)])
        roles = [self.ref(), self.ref("conversation.json#/messages/0", "user_message"),
                 self.ref("conversation.json#/messages/1", "assistant_message"),
                 self.ref("source.json#/identity/paragraph_context")]
        normalized = unicodedata.normalize("NFD", SOURCE).replace(" ", "\t\n ")
        variants = [(SOURCE, True), (normalized, True), (SOURCE.lower(), False),
                    ("charge visitors", False), (EXAMPLE, False), ("   ", False)]
        before = formal_hashes(self.repo)
        orders = [order for size in range(1, 4) for order in itertools.permutations(range(3), size)]
        # Even identical text in a different source field cannot stand in for the cited sentence.
        orders.extend([(3,), (3, 2), (3, 0)])
        for order, (sentence, matches) in itertools.product(orders, variants):
            with self.subTest(order=order, sentence=sentence):
                refs = [roles[i] for i in order]
                doc = self.proposal(refs, action_type="master_bank_update", record_id=TARGET,
                                    updates={"source_sentence": sentence})
                if matches and 0 in order:
                    try:
                        validate_sol_actions(doc, self.manifest, self.manifest_sha)
                    except ValidationError as exc:
                        self.fail(f"Rejected the cited original or its normalized equivalent: {exc}")
                    resolved = doc["actions"][0]["_resolved_evidence"][order.index(0)]
                    self.assertEqual(resolved["value"], SOURCE)
                    self.assertEqual(resolved["binding"]["pointer"], SOURCE_POINTER)
                else:
                    with self.assertRaises(ValidationError):
                        validate_sol_actions(doc, self.manifest, self.manifest_sha)
        self.assertEqual(formal_hashes(self.repo), before)

    def test_citations_cannot_swap_dates_roles_or_complete_message_locators(self):
        second_day = "2026-09-08"
        self.capture(second_day)
        packages = [self.freeze(day=day) for day in (DAY, second_day)]
        self.assertNotEqual(packages[0]["package_sha256"], packages[1]["package_sha256"])
        roles = ("user", "assistant")
        for batch, identity, digest, index, kind in itertools.product(range(2), repeat=5):
            with self.subTest(batch=batch, identity=identity, digest=digest, index=index, kind=kind):
                ref = self.ref(f"conversation.json#/messages/{index}", roles[kind] + "_message",
                               package=packages[identity])
                ref["package_sha256"] = packages[digest]["package_sha256"]
                if batch == identity == digest and kind == index:
                    result, = validate_evidence_refs([ref], [packages[batch]])
                    original = load_json(Path(packages[batch]["path"]) / "conversation.json")["messages"][index]
                    self.assertEqual(result["value"], original)
                    self.assertEqual(result["binding"]["resolved_role"], roles[index])
                    self.assertEqual(result["binding"]["resolved_node_sha256"], object_sha256(original))
                else:
                    with self.assertRaises(ValidationError):
                        validate_evidence_refs([ref], [packages[batch]])
        for package, index, suffix in itertools.product(packages, (0, 1), ("/content", "/missing")):
            with self.subTest(package=package["package_id"], index=index, suffix=suffix):
                ref = self.ref(f"conversation.json#/messages/{index}{suffix}", roles[index] + "_message",
                               package=package)
                with self.assertRaises(ValidationError):
                    validate_evidence_refs([ref], [package])

    def test_only_learner_authored_spans_can_establish_an_observation(self):
        root = Path(self.freeze()["path"])
        path = root / "conversation.json"
        original = {"path": str(path.relative_to(self.repo)), "sha256": file_sha256(path)}
        kinds = ("learner_dialogue", "learner_record", "assistant_explanation", "formal_advice", "source_text")
        for kind, suffix, indices in itertools.product(kinds, ("", "/content"),
                                                        ((0,), (1,), (2,), (3,), (1, 0), (0, 1), (1, 2, 3))):
            with self.subTest(kind=kind, suffix=suffix, indices=indices):
                locators = [f"/messages/{i}{suffix}" for i in indices]
                episode = {"study_date": DAY, "first_attempt": ATTEMPT,
                           "evidence": [{**original, "locators": locators}]}
                document = {"episodes": [episode]}
                review = SummarySourceReview(self.repo, {
                    "schema_version": REVIEW_SCHEMA, "purpose": "explicit_summary_maintenance",
                    "summary_input_sha256": object_sha256(document),
                    "sources": [{**original, "kind": kind, "study_dates": [DAY], "locators": locators}],
                }, document)
                if kind in ("learner_dialogue", "learner_record") and 0 in indices:
                    review.validate_episode(episode, assertion=ATTEMPT)
                    with self.assertRaises(ValidationError):
                        review.validate_episode(episode, assertion=SOURCE)
                else:
                    with self.assertRaises(ValidationError):
                        review.validate_episode(episode)
        self.assertEqual(file_sha256(path), original["sha256"])

    @staticmethod
    def row(number):
        return {"id": f"20260906-{number:03}", "item": "charge", "date": "2026-09-06", "type": "单词",
                "source_article": "fixture-cafe", "source_sentence": SOURCE if number == 4 else f"Charge cell {number}.",
                "usage": "charge visitors", "meaning": "collect a fee", "writing_value": "一般",
                "tags": "fixture", "review_note": "", "appear_count": 1, "last_seen": "2026-09-06"}

    def compare(self, rows, choice, *, cite_assistant=False, **action):
        self.freeze(rows)
        ref = self.ref("conversation.json#/messages/1", "assistant_message") if cite_assistant else self.ref()
        doc = self.proposal([ref], **action)
        digest = object_sha256(doc)
        before = formal_hashes(self.repo)
        validate_sol_actions(doc, self.manifest, self.manifest_sha)
        requests = []

        def transport(endpoint, payload, trace):
            requests.append((endpoint, payload))
            if endpoint == "embeddings":
                # Ties force ranking to depend on evidence identity, not a lucky vector score.
                vector = [1.0] + [0.0] * (payload["dimensions"] - 1)
                return {"model": payload["model"], "data": [
                    {"index": i, "embedding": vector} for i in range(len(payload["input"]))]}
            return {"model": payload["model"], "answers": [
                {"type": "choice", "name": q["name"], "choice": choice} for q in reversed(payload["questions"])]}

        with patch.object(model, "bridge_root", return_value=self.repo / "offline"), \
                patch.object(model, "_request", side_effect=transport):
            result = model.prepare_formal_model_review(
                self.state, self.repo, self.manifest, doc, self.manifest_sha, digest)
        path = Path(result["receipt_path"])
        self.assertEqual(file_sha256(path), result["receipt_sha256"])
        receipt = load_json(path)
        self.assertIs(receipt["advisory_only"], True)
        self.assertEqual(receipt["formal_write_count"], 0)
        self.assertEqual(formal_hashes(self.repo), before)
        self.assertFalse((self.bank / "learning_events.jsonl").exists())
        self.assertFalse((self.bank / "review_exclusion_ledger.jsonl").exists())
        return receipt, requests

    def test_comparison_receives_short_negation_and_the_learners_original_turn(self):
        _, requests = self.compare([self.row(4)], "different_scope", cite_assistant=True,
                                   action_type="skip_duplicate", item="charge", target=TARGET)
        self.assertEqual([name for name, _ in requests], ["embeddings", "decisions"])
        data = requests[-1][1]["input"][0]["content"][0]["data"]
        excerpts = data["source_units"][0]["excerpts"]
        self.assertIn(CORRECTION, [e["text"] for e in excerpts if e["role"] == "assistant"])
        self.assertTrue(any(e["role"] == "user" and ATTEMPT in e["text"] for e in excerpts))
        self.assertFalse(any("Weather report." in e["text"] for e in excerpts))

    def test_fourth_target_survives_both_ranks_and_missing_targets_are_not_substituted(self):
        for prefix, reverse, case in itertools.product(("", "bank:", " MASTER_BANK:"), (False, True),
                                                       ("same", "other_article", "missing")):
            with self.subTest(prefix=prefix, reverse=reverse, case=case):
                rows = [self.row(i) for i in range(1, 5)]
                # Three exact labels outrank this near match without the explicit ID.
                rows[-1]["item"] = "service charge"
                if case == "other_article":
                    rows[-1]["source_article"] = "unrelated"
                if reverse:
                    rows.reverse()
                target = prefix + (TARGET if case != "missing" else "20260906-099")
                receipt, requests = self.compare(rows, "duplicate", action_type="skip_duplicate",
                                                 item="charge", target=target)
                if case == "missing":
                    self.assertEqual(requests, [])
                    self.assertEqual(receipt["reviewed_unit_count"], 0)
                    self.assertEqual(receipt["decisions"][0]["relation"], "unresolved")
                    self.assertEqual(receipt["candidate_coverage"]["unit-1"]["compared_ids"], [])
                    continue
                self.assertEqual([name for name, _ in requests], ["embeddings", "decisions"])
                data = requests[-1][1]["input"][0]["content"][0]["data"]
                delivered = {row["id"] for row in data["formal_candidates"]}
                pinned = "bank:" + TARGET
                self.assertIn(pinned, delivered)
                coverage = receipt["candidate_coverage"]["unit-1"]
                self.assertEqual(len(coverage["pool_candidate_ids"]), 3)
                self.assertIn(pinned, coverage["pool_candidate_ids"])
                self.assertEqual(coverage["shortlist_ids"][0], pinned)
                self.assertEqual(len(delivered), 2)
                self.assertEqual(set(coverage["compared_ids"]), delivered)
                self.assertEqual(len(receipt["decisions"]), 2)
                self.assertEqual({r["candidate_id"] for r in receipt["decisions"]}, delivered)
                for decision in receipt["decisions"]:
                    if decision["candidate_id"] == pinned and case == "same":
                        self.assertEqual(decision["relation"], "duplicate")
                    else:
                        self.assertEqual(decision["relation"], "unresolved")
                        self.assertEqual(decision.get("model_relation"), "duplicate")

    def test_model_new_requires_complete_history_comparison(self):
        for size in range(5):
            with self.subTest(required=size):
                row = {**self.row(4), "id": "", "date": DAY, "last_seen": DAY}
                history = [{**self.row(i + 1), "item": item, "source_sentence": SOURCE}
                           for i, item in enumerate(("café", "staff", "visitors", "Sundays")[:size])]
                receipt, requests = self.compare(history, "new", action_type="master_bank_insert", row=row)
                data = requests[-1][1]["input"][0]["content"][0]["data"]
                delivered = {candidate["id"] for candidate in data["formal_candidates"]}
                self.assertEqual(len(delivered), min(size, 2))
                self.assertEqual(len(receipt["decisions"]), max(1, len(delivered)))
                self.assertEqual({r["candidate_id"] for r in receipt["decisions"]}, delivered or {None})
                for decision in receipt["decisions"]:
                    self.assertEqual(decision["relation"], "new" if size <= 2 else "unresolved")
                    if size > 2:
                        self.assertEqual(decision["model_relation"], "new")
                coverage = receipt["candidate_coverage"]["unit-1"]
                self.assertEqual(coverage["required_history_not_compared_count"], max(0, size - 2))


class ExcerptProperties(unittest.TestCase):
    def test_short_correction_and_unread_utf8_ranges_survive_long_distractors(self):
        package = {"package_id": "synthetic", "package_sha256": "b" * 64}
        corrections = ("Charge means accuse. It does not mean bill. Only formal allegations count.",
                       "Charge 表示指控。不是费用。只有正式指控才适用。")
        filler = "Café news. 天气晴朗。 " * 100
        for correction, position, margin in itertools.product(corrections, range(3), (-1, 0, 1)):
            with self.subTest(correction=correction, position=position, margin=margin):
                parts = [filler, filler]
                parts.insert(position, correction)
                text = "\n\n".join(parts)
                refs = [message_ref(package, i, {"role": role, "sequence": i + 1, "content": content})
                        for i, (role, content) in enumerate((("user", ATTEMPT), ("assistant", text)))]
                budget = len(ATTEMPT.encode()) + len(correction.encode()) + margin
                excerpts, audit, problems = select_evidence(refs, ("charge",), budget, required_quotes=(correction,))
                self.assertEqual([s["length_bytes"] for s in audit], [len(ATTEMPT.encode()), len(text.encode())])
                if margin < 0:
                    self.assertEqual(excerpts, [])
                    self.assertIn("required_evidence_exceeds_byte_budget", problems)
                    for source in audit:
                        self.assertEqual(source["read_utf8_ranges"], [])
                        self.assertEqual([r["utf8_range"] for r in source["unread"]], [[0, source["length_bytes"]]])
                    continue
                self.assertEqual(problems, [])
                self.assertEqual([(e["role"], e["text"]) for e in excerpts], [("user", ATTEMPT), ("assistant", correction)])
                raw = text.encode()
                left = raw.index(correction.encode())
                right = left + len(correction.encode())
                self.assertEqual(excerpts[1]["utf8_range"], [left, right])
                self.assertEqual(audit[1]["read_utf8_ranges"], [[left, right]])
                self.assertEqual([r["utf8_range"] for r in audit[1]["unread"]],
                                 [[a, b] for a, b in ((0, left), (right, len(raw))) if a < b])
