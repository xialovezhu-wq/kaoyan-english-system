"""An earlier-only retry cannot change the cue for a known later observation."""
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest

from english_pipeline.errors import ValidationError
from english_pipeline.memory_query import query_memory_context
from english_pipeline.memory_store import build_memory_projection
from english_pipeline.personal_summary import SCHEMA, publish_personal_summaries, query_personal_summary
from english_pipeline.util import file_sha256


class HintReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.state = self.repo / "intake"
        self.source = self.repo / "articles/turns.json"
        self.source.parent.mkdir()
        turns = [{"role": "user", "content": f"Reading {i}."} for i in range(3)]
        self.source.write_text(json.dumps({"messages": turns}))
        self.episodes = [
            {"episode_id": f"E{i}", "study_date": f"2026-01-0{i+1}", "first_attempt": turn["content"],
             "correction": f"Correction {i}.", "later_observation": "Unobserved.", "hint_dependence": "none",
             "source_id": "ARTICLE", "unit_id": "S01", "evidence": [
                 {"path": "articles/turns.json", "sha256": file_sha256(self.source), "locator": f"/messages/{i}"}]}
            for i, turn in enumerate(turns)
        ]

    def publish(self, key, ids, hint, **fields):
        record = {"key": key, "teaching_hint": hint, **fields}
        if ids is not None:
            record.update(episodes=[self.episodes[i] for i in ids], visibility="answer_free")
        publish_personal_summaries(self.repo, self.state, {"schema_version": SCHEMA, "records": [record]},
                                   bootstrap_existing_formal=True)

    def read(self, key):
        point, = query_personal_summary(self.state, keys=[key])["matched"]
        return point

    def test_replaying_earlier_batches_preserves_the_cue_and_all_evidence(self):
        cases = list(product((False, True), (False, True), ((0,), (0, 1), (1, 0))))
        for n, (new_head, old_head, ids) in enumerate(cases):
            with self.subTest(new_head=new_head, old_head=old_head, ids=ids):
                key = f"syntax:repeat-{n}"
                self.publish(key, [2], "Current cue", **({"latest_episode_id": "E2"} if new_head else {}))
                preferred = {"latest_episode_id": f"E{max(ids)}"} if old_head else {}
                self.publish(key, ids, "Earlier cue", **preferred)
                before = self.read(key)
                self.assertEqual(before["teaching_hint"], "Current cue")
                self.assertCountEqual([e["episode_id"] for e in before["episodes"]], [f"E{i}" for i in (2, *ids)])
                self.publish(key, ids, "Earlier cue", **preferred)
                self.assertEqual(self.read(key), before)
        build_memory_projection(self.repo, self.state)
        for n in range(len(cases)):
            point, = query_memory_context(self.repo, self.state, keys=[f"syntax:repeat-{n}"])["matched"]
            self.assertEqual((point["latest_observation"]["correction"], point["teaching_hint"]),
                             ("Correction 2.", "Current cue"))

    def test_proven_same_day_order_distinguishes_an_older_retry_from_a_current_edit(self):
        key = "syntax:same-day"
        self.episodes[0]["study_date"] = self.episodes[2]["study_date"]
        self.publish(key, [2, 0], "Current", latest_episode_id="E2")
        self.publish(key, [0], "Old cue")
        self.assertEqual(self.read(key)["teaching_hint"], "Current")
        self.publish(key, [0], "Reviewed", latest_episode_id="E2")
        self.assertEqual(self.read(key)["teaching_hint"], "Reviewed")

    def test_current_reimports_and_offline_maintenance_can_still_revise_the_hint(self):
        key = "syntax:revised"
        self.publish(key, [0, 2], "First")
        self.publish(key, [2], "Revised")
        self.assertEqual(self.read(key)["teaching_hint"], "Revised")
        self.publish(key, [0, 2], "Joint")
        self.assertEqual(self.read(key)["teaching_hint"], "Joint")
        self.publish(key, [1, 2], "Backfill with a repeated current observation")
        point = self.read(key)
        self.assertEqual(point["teaching_hint"], "Joint")
        with self.assertRaises(ValidationError):
            self.publish(key, [], "No observations")
        with self.assertRaises(ValidationError):
            self.publish(key, [0], "Correct answer: A.")
        with self.assertRaises(ValidationError):
            self.publish(key, [0], "X" * 13000)
        self.source.rename(self.source.with_suffix(".offline"))
        with self.assertRaises(FileNotFoundError):
            self.publish(key, [0], "Missing source")
        self.publish(key, None, "Maintenance", base_summary_sha256=point["summary_sha256"])
        revised = self.read(key)
        self.assertEqual(revised["teaching_hint"], "Maintenance")
        self.assertEqual(revised["episodes"], point["episodes"])
        with self.assertRaises(ValidationError):
            self.publish(key, None, "Stale edit", base_summary_sha256=point["summary_sha256"])
