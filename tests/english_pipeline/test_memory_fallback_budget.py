"""Budget and disclosure guarantees before the first memory projection exists."""

import io
import json
from contextlib import redirect_stdout
from unittest.mock import patch

from english_pipeline import memory_cli, memory_query
from english_pipeline.util import canonical_bytes
from tests.english_pipeline.test_memory_store import MemoryFixture


class MemoryFallbackBudgetTests(MemoryFixture):
    def query(self, budget, **kwargs):
        with patch.object(memory_query, "_fit", wraps=memory_query._fit) as fit:
            result = memory_query.query_memory_context(
                self.repo, self.state, max_bytes=budget, **kwargs)
        self.assertEqual(fit.call_count, 1)
        self.assertLessEqual(len(canonical_bytes(result)), budget)
        self.assertEqual(result["formal_write_count"], 0)
        self.assertFalse(result["history_scanned"])
        return result

    def test_large_observation_is_whole_or_omitted_in_each_view(self):
        observation = "完整观察" * 750
        self.record["episodes"][0]["later_observation"] = observation
        self.publish()
        for view in ("teaching", "history", "audit"):
            for budget in (512, 1024, 6144, 16384):
                with self.subTest(view=view, budget=budget):
                    result = self.query(budget, keys=[self.record["key"]], view=view)
                    if budget < len(observation.encode()):
                        self.assertEqual(result["status"], "partial")
                        self.assertTrue(result["coverage"]["budget_limited"])
                        self.assertEqual(result["matched"], [])
                        self.assertNotIn("完整观察", canonical_bytes(result).decode())
                    else:
                        self.assertEqual(result["status"], "degraded")
                        point, = result["matched"]
                        episode = point["latest_observation"] if view == "teaching" else point["episodes"][0]
                        self.assertEqual(episode["later_observation"], observation)

    def test_withdrawal_after_read_precedes_budget_fit(self):
        self.publish()
        lifecycle = self.state / "memory/lifecycle.json"
        lifecycle.parent.mkdir(exist_ok=True)
        read = memory_query._read_record

        def withdraw(*args, **kwargs):
            record = read(*args, **kwargs)
            lifecycle.write_bytes(canonical_bytes({"invalidated_episode_ids": ["E-OLD"]}))
            return record

        for budget in (512, 1024, 16384):
            with self.subTest(budget=budget):
                lifecycle.write_text("{}")
                with patch.object(memory_query, "_read_record", side_effect=withdraw):
                    result = self.query(budget, keys=[self.record["key"]])
                self.assertEqual(result["matched"], [])
                self.assertNotIn(self.record["teaching_hint"], canonical_bytes(result).decode())
                if budget == 512:
                    self.assertEqual(result["coverage"]["diagnostics_omitted"], 1)
                else:
                    self.assertEqual(result["status"], "pending")
                    self.assertEqual(result["pending"], [{"reason": "memory_state_changed_during_query"}])

    def test_denied_alias_never_returns_the_point_or_its_identity(self):
        self.record["visibility"] = "protected"
        self.publish()
        alias = self.record["aliases"][0]
        for budget in (512, 6144):
            with self.subTest(budget=budget):
                result = self.query(budget, keys=[alias])
                self.assertEqual(result["matched"], [])
                self.assertNotIn(self.record["key"], canonical_bytes(result).decode())
                if budget == 6144:
                    self.assertEqual(result["unavailable"], [
                        {"reason": "protected_or_scope_unverified", "requested_keys": [alias]}])

    def test_oversized_summary_stays_unavailable_even_at_max_budget(self):
        self.record["episodes"][0]["later_observation"] = "超长记录" * 1200
        self.raw_publish(self.record)
        for budget in (512, 16384):
            with self.subTest(budget=budget):
                result = self.query(budget, keys=[self.record["key"]])
                self.assertEqual(result["matched"], [])
                self.assertNotIn("超长记录", canonical_bytes(result).decode())
                if budget == 16384:
                    self.assertEqual(result["unavailable"][0]["reason"], "invalid_or_missing_summary")

    def test_corrupt_published_projection_never_reopens_plain_summary(self):
        self.publish()
        current = self.state / "memory/current.json"
        current.parent.mkdir(exist_ok=True)
        current.write_text("{")
        with patch.object(memory_query, "_read_record", side_effect=AssertionError("unsafe fallback")):
            for budget in (512, 6144):
                result = self.query(budget, keys=[self.record["key"]])
                self.assertEqual(result["matched"], [])
                if budget == 6144:
                    self.assertEqual(result["unavailable"], [{"reason": "published_source_audit_unavailable"}])

    def test_cli_budget_boundaries_without_a_projection(self):
        self.publish()
        args = ["query-memory-context", "--repo-root", str(self.repo), "--state-dir", str(self.state),
                "--key", self.record["key"], "--backend", "native"]
        for budget in (511, 512, 1024, 6144, 16384, 16385):
            with self.subTest(budget=budget), redirect_stdout(io.StringIO()) as output:
                code = memory_cli.main([*args, "--max-bytes", str(budget)])
                raw = output.getvalue().encode()
                result = json.loads(raw)
                self.assertEqual(result["formal_write_count"], 0)
                if 512 <= budget <= 16384:
                    self.assertEqual(code, 0)
                    self.assertLessEqual(len(raw), budget)
                    self.assertEqual(result["status"], "partial" if budget <= 1024 else "degraded")
                    self.assertEqual(len(result["matched"]), int(budget > 1024))
                else:
                    self.assertEqual(code, 2)
                    self.assertEqual(result["error_type"], "ValidationError")
        with redirect_stdout(io.StringIO()) as output:
            code = memory_cli.main([*args, "--max-bytes", "512", "--query", "x" * 1001])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output.getvalue())["error_type"], "ValidationError")
        self.assertNotIn(self.record["teaching_hint"], output.getvalue())
        self.assertFalse((self.state / "memory").exists())
