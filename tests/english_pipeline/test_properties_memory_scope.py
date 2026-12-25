"""Generated, synthetic examples for the public English memory reader."""
import itertools
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from english_pipeline import memory_query, memory_store
from english_pipeline.personal_summary import SCHEMA, publish_personal_summaries
from english_pipeline.util import canonical_bytes, file_sha256


VIEWS = ("teaching", "history", "audit")
PUBLICATION = "EN-MEMORY-" + "B" * 24


class MemoryScopeProperties(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name).resolve()
        self.state = self.repo / "intake"
        self.memory = self.state / "memory"
        (self.repo / "articles").mkdir()
        self.ref = self.source("shared.md", b"Synthetic source.\n", "lines/1-1")

    def source(self, name, content, locator):
        path = self.repo / "articles" / name
        path.write_bytes(content)
        return {"path": f"articles/{name}", "sha256": file_sha256(path), "locator": locator}

    def episode(self, identity, day, **fields):
        return {"episode_id": identity, "study_date": f"2025-01-{day:02d}",
                "first_attempt": f"Marker[{identity}]", "correction": "Check the context.",
                "later_observation": "No follow-up.", "evidence": [self.ref], **fields}

    def record(self, name, episodes, **fields):
        return {"key": f"word:{name}", "aliases": [f"word:alias-{name}"], "visibility": "answer_free",
                "teaching_hint": f"Hint[{name}]", "episodes": episodes, **fields}

    def publish(self, records):
        publish_personal_summaries(self.repo, self.state, {"schema_version": SCHEMA, "records": records},
                                   bootstrap_existing_formal=True)

    def query(self, keys, **kwargs):
        result = memory_query.query_memory_context(self.repo, self.state, keys=keys, **kwargs)
        self.assertLessEqual(len(canonical_bytes(result)), kwargs.get("max_bytes", 6144))
        self.assertEqual(result["formal_write_count"], 0)
        return result

    def test_question_scope_and_unlock_matrix(self):
        # The oracle is the intended audience of each synthetic observation.
        # A file-level label on a range does not identify one question.
        def context(name, article, question):
            document = {"source_id": article, "question_id": question, "unit_id": question + "-STEM"}
            return self.source(name + ".json", canonical_bytes(document), "/source_id")

        same = context("same", "A", "Q21")
        sibling = context("sibling", "A", "Q22")
        elsewhere = context("elsewhere", "B", "Q21")
        cases = [
            ("primary", "A", "Q21", "Q21-STEM", self.ref, ("A", "Q21", "Q21-STEM")),
            ("sibling", "A", "Q22", "Q22-STEM", self.ref, ("A", "Q22", "Q22-STEM")),
            ("elsewhere", "B", "Q21", "Q21-STEM", self.ref, ("B", "Q21", "Q21-STEM")),
            ("option", "A", "Q21", "Q21-A", self.ref, ("A", "Q21", "Q21-A")),
            # Both contexts concern Q21, but the observation cannot be split into stem or option.
            ("stem-and-option", "A", "Q21", "Q21-A", same, ("A", "Q21", None)),
            ("range", "A", "Q21", "Q21-Q22-FULL-REVIEW", self.ref, None),
            ("mixed-case", "A", "Q21", "review-q21-Q22", self.ref, None),
            ("two-questions", "A", "Q21", "Q21-STEM", sibling, None),
            ("two-articles", "A", "Q21", "Q21-STEM", elsewhere, None),
        ]
        records = []
        for visibility in ("answer_free", "protected"):
            episodes = [self.episode(identity, day, source_id=article, question_id=question,
                                     unit_id=unit, evidence=[ref])
                        for day, (identity, article, question, unit, ref, _) in enumerate(cases, 1)]
            records.append(self.record(visibility, episodes, visibility=visibility))
        self.publish(records)
        memory_store.build_memory_projection(self.repo, self.state)
        complete, = self.query([records[0]["key"]], view="history", max_bytes=16384)["matched"]
        self.assertCountEqual([e["episode_id"] for e in complete["episodes"]], [row[0] for row in cases])
        scopes = [(a, q, None) for a, q in itertools.product(("A", "B", None), ("Q21", "Q22"))]
        scopes.extend([("A", "Q21", "Q21-STEM"), ("A", "Q21", "Q21-A"), ("A", "Q22", "Q21-STEM")])
        count = 0
        for record in records:
            protected = record["visibility"] == "protected"
            grants = ([], ["Q21"], ["Q22"], ["Q21", "Q22"]) if protected else ([],)
            for scope, grant, view in itertools.product(scopes, grants, VIEWS):
                count += 1
                article, question, unit = scope
                with self.subTest(protected=protected, scope=scope, unlock=grant, view=view):
                    result = self.query([record["key"]], source_id=article, question_id=question, unit_id=unit,
                                        unlocked_question_ids=grant, view=view)
                    expected = [identity for identity, *_, audience in reversed(cases)
                                if audience and audience[:2] == (article, question)
                                and (not unit or unit == audience[2]) and (not protected or question in grant)]
                    if view == "teaching":
                        expected = expected[:1]
                    self.assertEqual(len(result["matched"]), int(bool(expected)))
                    if expected:
                        point, = result["matched"]
                        self.assertEqual(point["key"], record["key"])
                        self.assertEqual(point["visibility"], record["visibility"])
                        delivered = [point["latest_observation"]] if view == "teaching" else point["episodes"]
                        self.assertEqual([e["episode_id"] for e in delivered], expected)
                    payload = canonical_bytes(result)
                    self.assertNotIn(record["teaching_hint"].encode(), payload)
                    for e in record["episodes"]:
                        self.assertEqual(e["first_attempt"].encode() in payload, e["episode_id"] in expected)
        self.assertEqual(count, 135)

    def test_dependencies_follow_delivered_observations_across_budgets(self):
        newest_first = ("recent", "middle", "early")
        episodes = [self.episode(eid, day, first_attempt=f"Marker[{eid}] " + "context " * 65)
                    for day, eid in enumerate(reversed(newest_first), 1)]
        support = [ids for size in (1, 2, 3) for ids in itertools.combinations(newest_first, size)]
        contrasts = [{"target": f"term-{i}", "other": "alternative", "status": "confirmed",
                      "target_meaning": "one", "other_meaning": "two", "distinction": "different uses",
                      "evidence_note": f"Contrast[{i}]", "source_episode_ids": list(ids)}
                     for i, ids in enumerate((support[0], support[2], support[3], support[-1]))]
        record = self.record("dependencies", episodes, contrasts=contrasts)
        self.publish([record])
        memory_store.build_memory_projection(self.repo, self.state)
        claims = {f"claim-{i}": {"claim_id": f"claim-{i}", "status": "confirmed", "point_key": record["key"],
                                  "content": f"Claim[{i}]", "evidence_episode_ids": list(ids)}
                  for i, ids in enumerate(support)}
        (self.memory / "claims.json").write_bytes(canonical_bytes({"claims": claims}))
        budgets = (512, 2048, 3072, 4096, 5120, 6144, 8192, 16384)
        sizes = {view: set() for view in VIEWS}
        for view, budget in itertools.product(VIEWS, budgets):
            with self.subTest(view=view, budget=budget):
                result = self.query([record["key"]], view=view, max_bytes=budget)
                point = result["matched"][0] if result["matched"] else {}
                rows = [point["latest_observation"]] if "latest_observation" in point else point.get("episodes", [])
                ids = tuple(row["episode_id"] for row in rows)
                sizes[view].add(len(ids))
                self.assertEqual(ids, newest_first[:len(ids)])
                if budget == max(budgets):
                    self.assertEqual(len(ids), 1 if view == "teaching" else 3)
                wanted = [c for c in claims.values() if set(c["evidence_episode_ids"]) <= set(ids)]
                paired = [c for c in contrasts if set(c["source_episode_ids"]) <= set(ids)]
                expected_claims = [{k: v for k, v in c.items() if k != "point_key"} for c in wanted]
                self.assertEqual(point.get("claims", []), expected_claims)
                self.assertEqual(point.get("contrasts", []), paired)
                if point:
                    omitted = len(claims) + len(contrasts) - len(wanted) - len(paired)
                    self.assertEqual(point.get("dependent_items_omitted", 0), omitted)
                payload = canonical_bytes(result)
                for item in claims.values():
                    self.assertEqual(item["content"].encode() in payload, item in wanted)
                for item in contrasts:
                    self.assertEqual(item["evidence_note"].encode() in payload, item in paired)
        self.assertEqual(sizes, {"teaching": {0, 1}, "history": {0, 1, 2, 3}, "audit": {0, 1, 2, 3}})

    def test_exact_fallback_rechecks_withdrawals_during_the_read(self):
        target = self.record("target", [self.episode("withdrawn", 1)])
        other = self.record("other", [self.episode("unaffected", 1)])
        self.publish([target, other])
        self.memory.mkdir(exist_ok=True)
        lifecycle = self.memory / "lifecycle.json"
        actual_read = memory_query._read_record
        changes = [{"invalidated_episode_ids": ["withdrawn"]}, {"pending_keys": {target["key"]: ["review"]}},
                   {"invalidated_summary_keys": [target["key"]]}]

        for identity, view, change in itertools.product([target["key"], *target["aliases"]], VIEWS, changes):
            with self.subTest(identity=identity, view=view, change=change):
                lifecycle.write_bytes(b"{}")
                before = self.query([identity], view=view)
                self.assertIn(b"Marker[withdrawn]", canonical_bytes(before))

                def withdraw(*args, **kwargs):
                    record = actual_read(*args, **kwargs)
                    lifecycle.write_bytes(canonical_bytes(change))
                    return record

                with patch.object(memory_query, "_read_record", withdraw):
                    raced = self.query([identity], view=view)
                self.assertEqual(raced["matched"], [])
                self.assertEqual(raced["status"], "pending")
                self.assertNotIn(b"Marker[withdrawn]", canonical_bytes(raced))
                self.assertNotIn(b"Hint[target]", canonical_bytes(raced))
                self.assertEqual(self.query([identity], view=view)["matched"], [])
                self.assertIn(b"Marker[unaffected]", canonical_bytes(self.query([other["key"]], view=view)))

    def test_published_history_applies_current_source_and_visibility_per_point(self):
        stable_ref = self.source("stable.md", b"Independent evidence.\n", "lines/1-1")
        records = [self.record(name, [self.episode(name, 1, source_id="A", question_id="Q21",
                                                   unit_id="Q21-STEM", evidence=[ref])])
                   for name, ref in (("stable", stable_ref), ("protected", stable_ref), ("changed", self.ref))]
        self.publish(records)
        with patch.object(memory_store, "utc_now", return_value="2025-01-02T10:00:00Z"):
            snapshot = memory_store.build_memory_projection(self.repo, self.state)
        receipts = self.memory / "publications"
        receipts.mkdir(exist_ok=True)
        (receipts / f"{PUBLICATION}.json").write_bytes(canonical_bytes({
            "publication_id": PUBLICATION, "status": "ready", "pending_component": None,
            "ready_at": "2025-01-03T10:00:00Z", "memory_generation": snapshot["generation"],
            "summary_index_sha256": snapshot["summary_index_sha256"]}))
        replay = {"known_publication": PUBLICATION, "as_of": "2025-01-04", "max_bytes": 16384}
        keys = [r["key"] for r in records]
        self.assertEqual([p["key"] for p in self.query(keys, view="history", **replay)["matched"]], keys)
        self.publish([{**records[1], "visibility": "protected"}])
        (self.repo / self.ref["path"]).write_bytes(b"Different content, still one line.\n")
        memory_store.build_memory_projection(self.repo, self.state)
        requests = [subset for size in range(1, 4) for subset in itertools.combinations(records, size)]
        scoped = {"source_id": "A", "question_id": "Q21", "unlocked_question_ids": ["Q21"]}
        for subset, view, aliases, scope in itertools.product(requests, ("history", "audit"), (False, True), ({}, scoped)):
            requested = [r["aliases"][0] if aliases else r["key"] for r in subset]
            with self.subTest(keys=requested, view=view, scope=scope):
                result = self.query(requested, view=view, **scope, **replay)
                self.assertEqual(result["generation"], snapshot["generation"])
                expected = [keys[0]] if records[0] in subset else []
                self.assertEqual([p["key"] for p in result["matched"]], expected)
                content = canonical_bytes(result)
                self.assertEqual(b"Marker[stable]" in content, bool(expected))
                self.assertNotIn(b"Marker[changed]", content)
                self.assertNotIn(b"Marker[protected]", content)

        # A broken current manifest cannot silently reopen a pre-publication fallback.
        (self.memory / "current.json").write_bytes(b"{")
        for view, options in [(v, {}) for v in VIEWS] + [(v, replay) for v in ("history", "audit")]:
            with self.subTest(broken_current_manifest=True, view=view, pinned=bool(options)):
                result = self.query(keys, view=view, **options)
                self.assertFalse(result["matched"])
                self.assertNotIn(b"Marker[", canonical_bytes(result))

    def test_latest_is_independent_of_import_order_and_ties_stay_ambiguous(self):
        records = []
        for tied, order in itertools.product((False, True), itertools.permutations("abc")):
            label = ("tie-" if tied else "clear-") + "".join(order)
            days = {"a": 1, "b": 3 if tied else 2, "c": 3}
            episodes = [self.episode(eid, days[eid]) for eid in order]
            records.append((tied, self.record(label, episodes)))
        self.publish([r for _, r in records])
        for projected in (False, True):
            if projected:
                memory_store.build_memory_projection(self.repo, self.state)
            for tied, record in records:
                with self.subTest(projected=projected, key=record["key"]):
                    teaching = self.query([record["key"]])
                    history, = self.query([record["key"]], view="history")["matched"]
                    if tied:
                        self.assertFalse(teaching["matched"])
                        self.assertNotIn(b"Marker[", canonical_bytes(teaching))
                        self.assertNotIn("teaching_hint", history)
                        self.assertEqual(set(history["observation_order"]["episode_ids"]), {"b", "c"})
                    else:
                        current, = teaching["matched"]
                        self.assertEqual(current["latest_observation"]["episode_id"], "c")
                        self.assertNotIn("observation_order", history)
                    self.assertEqual([e["episode_id"] for e in history["episodes"]],
                                     ["b", "c", "a"] if tied else ["c", "b", "a"])
