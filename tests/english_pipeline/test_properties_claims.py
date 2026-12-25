"""Generated claim, evidence and chronology checks on isolated learning records."""
from itertools import combinations, permutations, product
from pathlib import Path
import tempfile
import unittest

from english_pipeline import personal_summary as summaries
from english_pipeline.errors import ValidationError
from english_pipeline.memory_lifecycle import preflight_summary_memory, read_lifecycle
from english_pipeline.memory_query import query_memory_context
from english_pipeline.summary_source_review import REVIEW_SCHEMA, SummarySourceReview
from english_pipeline.util import atomic_write_json, file_sha256, object_sha256


def point(key, episodes):
    return {"key": key, "aliases": [], "visibility": "answer_free",
            "teaching_hint": "Check the speaker.", "episodes": episodes}


def claim(name, key, evidence, text, status="confirmed", basis="observed"):
    return {"claim_id": name, "point_key": key, "evidence_episode_ids": evidence,
            "content": text, "basis": basis, "status": status}


def correction(**targets):
    return {"correction_id": "change", "action": "retract", "reason": "Correct the attribution.",
            "evidence_episode_ids": ["witness"], **targets}


class ClaimProperties(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.repo = Path(scratch.name).resolve()
        self.state = self.repo / "intake"
        atomic_write_json(self.state / "memory/enabled.json", {"enabled": True})
        self.dialogue = self.repo / "sample/conversation.json"
        self.source = self.dialogue.with_name("source.json")
        self.write_dialogue([("user", f"I read example {i} as a request.") for i in range(7)])

    def write_dialogue(self, rows):
        self.text = [text for _, text in rows]
        atomic_write_json(self.dialogue, {"messages": [
            {"role": role, "content": text} for role, text in rows
        ]})
        self.digest = file_sha256(self.dialogue)

    def episode(self, name, index, **fields):
        return {"episode_id": name, "study_date": "2026-01-02",
                "first_attempt": self.text[index], "correction": "Check the meaning.",
                "later_observation": "No retest.",
                "evidence": [{"path": "sample/conversation.json", "sha256": self.digest,
                              "locator": f"/messages/{index}"}], **fields}

    def review(self, doc, kind="learner_dialogue", extra=()):
        locators = [f"/messages/{i}{suffix}" for i in range(len(self.text)) for suffix in ("", "/content")]
        return {"schema_version": REVIEW_SCHEMA, "purpose": "explicit_summary_maintenance",
                "summary_input_sha256": object_sha256(doc),
                "sources": [{"kind": kind, "path": "sample/conversation.json",
                             "sha256": self.digest, "locators": locators}, *extra]}

    def publish(self, doc):
        receipt = summaries.publish_personal_summaries(
            self.repo, self.state, doc, source_review=self.review(doc))
        self.assertEqual(receipt["formal_write_count"], 0)
        self.assertEqual(receipt["status"], "published")
        return receipt

    def preflight(self, doc, **options):
        review = SummarySourceReview(self.repo, self.review(doc, **options), doc)
        return preflight_summary_memory(self.repo, self.state, doc,
                                        {p["key"]: p for p in doc["records"]}, review=review)

    def snapshot(self):
        paths = ("personal-summary/current.json", "memory/current.json",
                 "memory/claims.json", "memory/lifecycle.json")
        return {p: (self.state / p).read_bytes() for p in paths}

    def test_confirmed_claim_cannot_be_displaced_through_its_ancestry(self):
        key = "word:request"
        rows = [self.episode("root", 0), self.episode("middle", 1, source_episode_id="root"),
                self.episode("leaf", 2, source_episode_id="middle"), self.episode("fresh", 3),
                self.episode("pending", 4), self.episode("witness", 5)]
        record = point(key, rows)
        old = claim("known", key, ["leaf"], self.text[2])
        pending = claim("suggestion", key, ["pending"], self.text[4], status="candidate")
        self.publish({"schema_version": summaries.SCHEMA, "records": [record], "memory_claims": [old, pending]})
        before = self.snapshot()
        targets = [
            ({"target_claim_ids": ["known"]}, True), ({"target_claim_ids": ["suggestion"]}, False),
            *[({"target_episode_ids": [name]}, True) for name in ("root", "middle", "leaf")],
            ({"target_episode_ids": ["pending"]}, False),
        ]
        grades = [("candidate", basis) for basis in ("observed", "inference", "user_explicit")]
        grades += [("confirmed", "observed"), ("confirmed", "user_explicit")]
        accepted = rejected = 0
        for (target, affects_known), (status, basis) in product(targets, grades):
            new = claim("new", key, ["fresh"], self.text[3], status, basis)
            change = correction(action="supersede", replacement_claim_id="new", **target)
            doc = {"schema_version": summaries.SCHEMA, "records": [record],
                   "memory_claims": [new], "memory_corrections": [change]}
            with self.subTest(target=target, status=status, basis=basis):
                if affects_known and status == "candidate":
                    with self.assertRaises(ValidationError):
                        self.publish(doc)
                    self.assertEqual(self.snapshot(), before)
                    rejected += 1
                else:
                    plan = self.preflight(doc)
                    expected = {"known"} if affects_known else {"suggestion"}
                    self.assertEqual(set(plan["invalidated_claim_ids"]), expected)
                    self.assertEqual(plan["new_claim_ids"], ["new"])
                    accepted += 1
        self.assertEqual((accepted, rejected), (18, 12))
        for name in ("root", "middle", "leaf"):
            replacement = claim("dependent", key, ["leaf"], self.text[2])
            change = correction(action="supersede", target_episode_ids=[name],
                                replacement_claim_id="dependent")
            with self.subTest(withdrawn=name), self.assertRaises(ValidationError):
                self.preflight({"schema_version": summaries.SCHEMA, "records": [record],
                                "memory_claims": [replacement], "memory_corrections": [change]})
        self.assertEqual(self.snapshot(), before)

    def test_withdrawal_closure_for_every_four_node_ordered_forest(self):
        # Independent oracle: label each node with the ancestors on its path to a root.
        # The production path instead propagates withdrawals to dependents.
        indices = range(4)
        roots = [part for n in range(1, 5) for part in combinations(indices, n)]
        witness = point("word:witness", [self.episode("witness", 4)])
        checked = 0
        for number, parents in enumerate(product(*(range(-1, i) for i in indices))):
            self.state = self.repo / f"forest-{number}"
            atomic_write_json(self.state / "memory/enabled.json", {"enabled": True})
            paths, records, claims = [], [], []
            for i, parent in enumerate(parents):
                paths.append({i} if parent == -1 else paths[parent] | {i})
                row = self.episode(f"e{i}", i)
                if parent != -1:
                    row["source_episode_id"] = f"e{parent}"
                records.append(point(f"word:node{i}", [row]))
                claims.append(claim(f"c{i}", f"word:node{i}", [f"e{i}"], self.text[i]))
            self.publish({"schema_version": summaries.SCHEMA, "records": [*reversed(records), witness],
                          "memory_claims": claims})
            for targets in roots:
                with self.subTest(parents=parents, targets=targets):
                    ids = [f"e{i}" for i in reversed(targets)]
                    doc = {"schema_version": summaries.SCHEMA, "records": [witness],
                           "memory_corrections": [correction(target_episode_ids=ids)]}
                    plan = self.preflight(doc)
                    affected = {i for i in indices if paths[i].intersection(targets)}
                    self.assertEqual(set(plan["invalidated_episode_ids"]), {f"e{i}" for i in affected})
                    self.assertEqual(set(plan["invalidated_claim_ids"]), {f"c{i}" for i in affected})
                    self.assertEqual(set(plan["invalidated_keys"]), {f"word:node{i}" for i in affected})
                    checked += 1
        self.assertEqual(checked, 360)

    def test_publication_replay_cannot_restore_a_withdrawn_chain(self):
        names = ["root", "child", "leaf", "sibling", "separate", "witness"]
        records, claims = [], []
        for i, (name, parent) in enumerate(zip(names, [None, "root", "child", "root", None, None], strict=True)):
            row = self.episode(name, i)
            if parent:
                row["source_episode_id"] = parent
            records.append(point("word:" + name, [row]))
            claims.append(claim("c-" + name, "word:" + name, [name], self.text[i]))
        initial = {"schema_version": summaries.SCHEMA, "records": records, "memory_claims": claims}
        self.publish(initial)

        def visible():
            response = query_memory_context(self.repo, self.state, keys=[p["key"] for p in records],
                                            view="history", max_bytes=16384)
            return {p["key"]: ([e["episode_id"] for e in p["episodes"]],
                               [c["claim_id"] for c in p["claims"]]) for p in response["matched"]}

        before = visible()
        self.assertEqual(before, {"word:" + name: ([name], ["c-" + name]) for name in names})
        removal = {"schema_version": summaries.SCHEMA, "records": [records[-1]],
                   "memory_corrections": [correction(target_episode_ids=["child"])]}
        self.publish(removal)
        surviving = {k: v for k, v in before.items() if k not in {"word:child", "word:leaf"}}
        self.assertEqual(visible(), surviving)
        self.assertEqual(set(read_lifecycle(self.state)["invalidated_episode_ids"]), {"child", "leaf"})
        after = self.snapshot()
        for doc in (removal, initial):
            receipt = self.publish(doc)
            self.assertEqual(self.snapshot(), after)
            self.assertIs(receipt.get("idempotent_replay"), True)
            self.assertEqual(visible(), surviving)
        self.assertEqual(file_sha256(self.dialogue), self.digest)
        self.assertFalse((self.repo / "bank").exists())

    def test_claim_authority_is_specific_to_the_reviewed_point(self):
        one = point("word:first", [self.episode("first", 0)])
        other = point("word:other", [self.episode("other", 1)])
        records = {p["key"]: p for p in (one, other)}
        allowed = denied = 0
        for mode, eid, basis, status in product(
                ("review", "absent", "bootstrap", "mixed"), ("first", "other"),
                ("user_explicit", "observed", "inference"), ("candidate", "confirmed")):
            proposed = claim("proposal", one["key"], [eid], self.text[0], status, basis)
            doc = {"schema_version": summaries.SCHEMA, "records": [one, other], "memory_claims": [proposed]}
            review = SummarySourceReview(self.repo, self.review(doc), doc) if mode in ("review", "mixed") else None
            with self.subTest(mode=mode, evidence=eid, basis=basis, status=status):
                if mode == "review" and eid == "first" and (basis != "inference" or status == "candidate"):
                    plan = preflight_summary_memory(self.repo, self.state, doc, records, review=review)
                    self.assertEqual(plan["new_claim_ids"], ["proposal"])
                    self.assertEqual(plan["claims"]["proposal"]["status"], status)
                    allowed += 1
                else:
                    with self.assertRaises(ValidationError):
                        preflight_summary_memory(self.repo, self.state, doc, records, review=review,
                                                 bootstrap=mode in ("bootstrap", "mixed"))
                    denied += 1
        self.assertEqual((allowed, denied), (5, 43))

    def test_an_external_source_can_support_but_never_supply_the_assertion(self):
        assertion = "an unrestricted route"
        self.write_dialogue([("user", "I meant an unrestricted route."), ("user", "I meant the sign.")])
        atomic_write_json(self.source, {
            "schema_version": "english_conversation_source_v1",
            "identity": {"source_sentence": "A guide describes an unrestricted route."},
        })
        locator = "/identity/source_sentence"
        ref = {"path": "sample/source.json", "locator": locator, "sha256": file_sha256(self.source)}
        checked = 0
        for kind, learner, (status, basis) in product(
                ("source_text", "learner_record"), (None, 0, 1),
                (("confirmed", "observed"), ("confirmed", "user_explicit"), ("candidate", "user_explicit"))):
            source = {"path": ref["path"], "sha256": ref["sha256"], "locators": [locator], "kind": kind}
            ep = self.episode("answer", learner or 0)
            if learner is None:
                ep.update(first_attempt=assertion, evidence=[])
            ep["evidence"].append(ref)
            proposed = claim("proposal", "word:route", ["answer"], assertion, status, basis)
            doc = {"schema_version": summaries.SCHEMA, "records": [point("word:route", [ep])],
                   "memory_claims": [proposed]}
            with self.subTest(kind=kind, learner=learner, status=status, basis=basis):
                if learner == 0:
                    plan = self.preflight(doc, extra=[source])
                    self.assertEqual(plan["new_claim_ids"], ["proposal"])
                else:
                    with self.assertRaises(ValidationError):
                        self.preflight(doc, extra=[source])
                checked += 1
        self.assertEqual(checked, 18)

    def test_reference_and_authored_assertions_are_distinct(self):
        assertion = "a public walkway"
        source = "The map marks a public walkway."
        authored = "My interpretation is a public walkway."
        other = "I was referring to the map."
        self.write_dialogue([("user", source), ("user", "> An excerpt mentions a public walkway."),
                             ("user", other), ("user", authored), ("assistant", authored)])
        atomic_write_json(self.source, {"schema_version": "english_conversation_source_v1",
                                        "identity": {"source_sentence": source}})
        checked = 0
        for kind, suffix, external, learner, order in product(
                ("learner_dialogue", "learner_record"), ("", "/content"), (0, 1),
                (2, 3, 4), (False, True)):
            refs = [self.episode("e", i)["evidence"][0] for i in (external, learner)]
            for ref in refs:
                ref["locator"] += suffix
            ep = self.episode("e", learner, evidence=refs[::-1] if order else refs)
            row = point("word:walkway", [ep])
            proposed = claim("c", row["key"], ["e"], assertion, basis="user_explicit")
            doc = {"schema_version": summaries.SCHEMA, "records": [row], "memory_claims": [proposed]}
            with self.subTest(kind=kind, suffix=suffix, external=external, learner=learner, order=order):
                if learner == 3:
                    plan = self.preflight(doc, kind=kind)
                    self.assertEqual(plan["new_claim_ids"], ["c"])
                    self.assertEqual(plan["verified_episode_ids"], ["e"])
                else:
                    with self.assertRaises(ValidationError):
                        self.preflight(doc, kind=kind)
                checked += 1
        self.assertEqual(checked, 48)

    def test_possible_latest_observations_match_concrete_time_assignments(self):
        # Endpoints are inclusive tenths of a second after local midnight. An
        # unknown observation may fall on either side of every dated entry.
        clocks = [
            (None, (-900000, 900000)), ("2026-01-01", (-864000, -1)),
            ("2026-01-02", (0, 863999)), ("2026-01-02T09:00", (324000, 324599)),
            ("2026-01-02T09:00:00+08:00", (324000, 324009)),
            ("2026-01-02T01:00:00Z", (324000, 324009)),
            ("2026-01-02T09:00:00.1", (324001,)), ("2026-01-02T09:01", (324600, 325199)),
        ]
        checked = 0
        for choices in product(clocks, repeat=3):
            expected = set()
            for times in product(*(clock[1] for clock in choices)):
                expected.update(i for i, stamp in enumerate(times) if stamp == max(times))
            for order in permutations(range(3)):
                rows = [{"episode_id": str(i), "occurred_at": choices[i][0]} for i in order]
                with self.subTest(timestamps=[c[0] for c in choices], order=order):
                    group, history = summaries.select_observations(rows)
                    self.assertEqual({int(ep["episode_id"]) for ep in group}, expected)
                    self.assertCountEqual(history, rows)
                    checked += 1
        self.assertEqual(checked, 3072)

    def test_readers_require_original_turn_proof_to_break_a_tie(self):
        early = self.episode("early", 0, study_date="2026-01-01")
        day = self.episode("day", 1)
        exact = self.episode("instant", 2, observed_at="2026-01-02T09:00:00+08:00")
        records, expected = [], {}
        for i, order in enumerate(permutations([early, day, exact])):
            for preference in (None, "day", "instant"):
                key = f"word:case-{i}-{preference or 'none'}"
                row = point(key, list(order))
                if preference:
                    row["latest_episode_id"] = preference
                records.append(row)
                expected[key] = preference == "instant"
        self.publish({"schema_version": summaries.SCHEMA, "records": records})
        self.assertEqual(len(expected), 18)
        for key, has_proof in expected.items():
            with self.subTest(key=key):
                plain = summaries.query_personal_summary(self.state, keys=[key], view="teaching")
                indexed = query_memory_context(self.repo, self.state, keys=[key])
                history = query_memory_context(self.repo, self.state, keys=[key], view="history")["matched"][0]
                self.assertCountEqual([e["episode_id"] for e in history["episodes"]], ["day", "early", "instant"])
                for result in (plain, indexed):
                    if has_proof:
                        latest = result["matched"][0]["latest_observation"]
                        self.assertEqual(latest["first_attempt"], self.text[2])
                    else:
                        self.assertEqual(result["matched"], [])
                        self.assertEqual(set(result["unavailable"][0]["episode_ids"]), {"day", "instant"})
                        self.assertNotIn("teaching_hint", history)
