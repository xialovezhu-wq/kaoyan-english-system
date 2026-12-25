"""Late batches must preserve chronology, evidence and the scope of the current cue."""
from itertools import permutations, product
import json
from pathlib import Path
import tempfile
import unittest

from english_pipeline.errors import ValidationError
from english_pipeline.personal_summary import SCHEMA, publish_personal_summaries, query_personal_summary
from english_pipeline.util import file_sha256


class BackfillProperties(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.state = self.repo / "intake"
        source = self.repo / "articles/turns.json"
        source.parent.mkdir()
        self.messages = [{"role": "user", "content": f"Original wording {i}."} for i in range(4)]
        source.write_text(json.dumps({"messages": self.messages}))
        self.digest = file_sha256(source)

    def episode(self, n, stamp=None):
        stamp = stamp or f"2026-09-0{n + 1}"
        return {
            "episode_id": ("Z", "C", "A", "B")[n], "study_date": stamp[:10],
            **({"observed_at": stamp} if len(stamp) > 10 else {}),
            "source_id": "ARTICLE-X", "unit_id": "S01", "first_attempt": self.messages[n]["content"],
            "correction": f"Correction {n}.", "later_observation": "Unobserved.", "hint_dependence": "none",
            "evidence": [{"path": "articles/turns.json", "sha256": self.digest, "locator": f"/messages/{n}"}],
        }

    def publish(self, key, episodes, head, *, explicit=True, visibility="answer_free"):
        record = {"key": key, "visibility": visibility, "episodes": episodes,
                  "teaching_hint": "Check " + head["correction"]}
        if explicit:
            record["latest_episode_id"] = head["episode_id"]
        publish_personal_summaries(self.repo, self.state, {"schema_version": SCHEMA, "records": [record]},
                                   bootstrap_existing_formal=True)

    def point(self, key):
        point, = query_personal_summary(self.state, keys=[key])["matched"]
        return point

    def check_arrivals(self, key, batches, *, explicit):
        seen = {}
        for batch in batches:
            episodes = {n: self.episode(n) for n in batch}
            self.publish(key, list(episodes.values()), episodes[max(batch)], explicit=explicit)
            seen.update(episodes)
            point = self.point(key)
            latest = seen[max(seen)]
            self.assertEqual(point["teaching_hint"], "Check " + latest["correction"])
            if explicit:
                self.assertEqual(point.get("latest_episode_id"), latest["episode_id"])
            self.assertCountEqual(point["episodes"], [
                {k: v for k, v in ep.items() if k != "evidence"} for ep in seen.values()
            ])

    def test_implicit_backfill_keeps_the_newest_correction_in_every_arrival_order(self):
        orders = [order for size in range(2, 5) for order in permutations(range(size))]
        self.assertEqual(len(orders), 32)
        for i, order in enumerate(orders):
            with self.subTest(order=order):
                self.check_arrivals(f"syntax:implicit-{i}", [(n,) for n in order], explicit=False)

    def test_each_batch_can_name_its_own_latest_without_replacing_a_newer_cue(self):
        count = 0
        for size in range(2, 5):
            for reverse, cuts in product((False, True), product((False, True), repeat=size - 1)):
                if not any(cuts):
                    continue
                order = sorted(range(size), reverse=reverse)
                starts = [0, *(i for i, cut in enumerate(cuts, 1) if cut), size]
                batches = [order[a:b] for a, b in zip(starts, starts[1:])]
                if reverse:
                    batches.append(batches[-1])  # Replay the older batch with its local head.
                with self.subTest(batches=batches):
                    self.check_arrivals(f"syntax:batch-{count}", batches, explicit=True)
                count += 1
        self.assertEqual(count, 22)

    def test_adjacent_precision_intervals_are_ordered_but_overlaps_withhold_the_cue(self):
        # The middle timestamp is inside the first interval, the last is the next boundary.
        intervals = [
            ("", "T23:59:59.999999", "next-day"),
            ("T09", "T09:59:59.999999", "T10"),
            ("T09:15", "T09:15:59", "T09:16"),
            ("T01:15:30Z", "T09:15:30.999+08:00", "T09:15:31+08:00"),
            ("T09:15:30.1", "T09:15:30.199999", "T09:15:30.2"),
            ("T09:15:30.123", "T09:15:30.123999", "T09:15:30.124"),
            ("T09:15:30.123456", "T09:15:30.123456", "T09:15:30.123457"),
        ]
        for i, (first, inside, adjacent) in enumerate(intervals):
            for tied, second in ((True, inside), (False, adjacent)):
                with self.subTest(first=first, second=second):
                    key = f"syntax:precision-{i}-{int(tied)}"
                    old = self.episode(0, "2026-09-01" + first)
                    old["observation_status"] = "historical_evidence_backfill_not_new_learning"
                    recent = self.episode(1, "2026-09-02" if second == "next-day" else "2026-09-01" + second)
                    self.publish(key, [recent], recent)
                    self.publish(key, [old], old)
                    point = self.point(key)
                    self.assertCountEqual([e.get("observed_at", e["study_date"]) for e in point["episodes"]],
                                          [e.get("observed_at", e["study_date"]) for e in (old, recent)])
                    if tied:
                        self.assertNotIn("teaching_hint", point)
                        self.assertCountEqual(point["observation_order"]["episode_ids"], ["Z", "C"])
                    else:
                        self.assertEqual((point.get("latest_episode_id"), point.get("teaching_hint")),
                                         ("C", "Check Correction 1."))

    def test_prior_turn_proof_survives_backfill_but_not_an_expanded_tie(self):
        from english_pipeline.memory_query import query_memory_context
        from english_pipeline.memory_store import build_memory_projection

        key = "syntax:turn-order"

        def teaching():
            build_memory_projection(self.repo, self.state)
            return query_memory_context(self.repo, self.state, keys=[key])

        old = self.episode(0)
        first, latest, extra = [self.episode(n, "2026-09-03") for n in (1, 2, 3)]
        self.publish(key, [latest, first], latest)
        self.publish(key, [old], old)
        current = teaching()["matched"]
        self.assertEqual(len(current), 1)
        point, = current
        self.assertEqual((point["latest_observation"]["episode_id"], point["teaching_hint"]),
                         ("A", "Check Correction 2."))
        self.publish(key, [extra], extra, explicit=False)
        ambiguous = teaching()
        self.assertFalse(ambiguous["matched"])
        self.assertCountEqual(ambiguous["unavailable"][0]["episode_ids"], ["A", "B", "C"])
        self.publish(key, [extra], extra)
        recovered, = teaching()["matched"]
        self.assertEqual((recovered["latest_observation"]["episode_id"], recovered["teaching_hint"]),
                         ("B", "Check Correction 3."))
        self.assertCountEqual([e["episode_id"] for e in self.point(key)["episodes"]], ["Z", "C", "A", "B"])

    def test_bad_head_cannot_mask_a_new_correction_and_retry_keeps_protection(self):
        from english_pipeline.memory_query import query_memory_context
        from english_pipeline.memory_store import build_memory_projection

        for protected in (0, 1):
            with self.subTest(protected=protected):
                key = f"syntax:scope-{protected}"
                old, recent, new = [{**self.episode(n), "question_id": "Q21"} for n in range(3)]
                for n, ep in ((1, recent), (0, old)):
                    self.publish(key, [ep], ep, visibility="protected" if n == protected else "answer_free")
                index = self.state / "personal-summary/current.json"
                before = index.read_bytes()
                with self.assertRaises(ValidationError):
                    self.publish(key, [old, new], old)
                self.assertEqual(index.read_bytes(), before)
                self.publish(key, [old, new], new)
                build_memory_projection(self.repo, self.state)
                scope = {"keys": [key], "source_id": "ARTICLE-X", "question_id": "Q21"}
                blocked = query_memory_context(self.repo, self.state, **scope)
                self.assertFalse(blocked["matched"])
                self.assertEqual(blocked["unavailable"][0]["reason"], "protected")
                result = query_memory_context(self.repo, self.state, **scope, unlocked_question_ids=["Q21"])
                point, = result["matched"]
                self.assertEqual(point["latest_observation"]["correction"], new["correction"])
                self.assertEqual(point["episodes_total"], 3)
