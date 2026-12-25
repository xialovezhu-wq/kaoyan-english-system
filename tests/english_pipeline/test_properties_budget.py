"""Generated budget boundaries and disclosure checks for the public memory reader."""

import io
import json
import random
from contextlib import redirect_stdout
from itertools import product
from unittest.mock import patch

from english_pipeline import memory_cli, memory_query
from english_pipeline.memory_store import build_memory_projection
from english_pipeline.util import file_sha256
from tests.english_pipeline.test_memory_store import MemoryFixture


def wire(value):
    """Measure compact JSON as UTF-8 independently of the reader's size helper."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


class MemoryBudgetProperties(MemoryFixture):
    def point(self, name, count=1, *, scopes=(), tied=False):
        """Store a reproducible shuffled history, retaining the chronological oracle."""
        rng = random.Random(name)
        words = ('"quote"', "é", "e\u0301", "复习", "🧭", "\\", "\t", "\n")
        public = []
        for i in range(count):
            token = f"{name}-{i:02d}"
            text = "".join(rng.choices(words, k=rng.randrange(24, 69)))
            day = 1 if tied else i + 1
            public.append(dict(episode_id="id-" + token, study_date=f"2026-09-{day:02d}",
                               first_attempt="first-" + token, correction="fix-" + token,
                               later_observation=f"later-{token} {text} end-{token}", hint_dependence="hint"))
        source = self.source.with_name(name + ".md")
        source.write_bytes(b"".join(wire(item) + b"\n" for item in public))
        digest = file_sha256(source)
        episodes = []
        for i, item in enumerate(public):
            ref = dict(path=f"articles/{source.name}", sha256=digest, locator=f"lines/{i + 1}-{i + 1}")
            episode = dict(item, evidence=[ref])
            if scopes:
                episode["source_id"], episode["question_id"] = scopes[i]
            episodes.append(episode)
        rng.shuffle(episodes)
        key, alias = "syntax:canonical-" + name, "syntax:别名-" + name
        self.publish(dict(key=key, aliases=[alias], visibility="protected" if scopes else "answer_free",
                          teaching_hint="hint-" + name, episodes=episodes))
        return key, alias, public[::-1]

    def read(self, budget, **options):
        result = memory_query.query_memory_context(self.repo, self.state, max_bytes=budget, **options)
        self.assertLessEqual(len(wire(result)), budget)
        self.assertEqual(result["formal_write_count"], 0)
        self.assertFalse(result["history_scanned"])
        return result

    def assert_hidden(self, item, raw):
        # Continuation IDs may be public. None of the three marked texts may escape.
        for field in ("first_attempt", "correction", "later_observation"):
            self.assertNotIn(item[field].split(" ", 1)[0].encode(), raw)

    def test_complete_utf8_observations_at_exact_and_partial_limits(self):
        for count in (1, 5, 12):
            key, alias, history = self.point(f"n{count}", count)
            for view in ("teaching", "history", "audit"):
                options = dict(keys=[alias, key], view=view)
                expected = history[:1] if view == "teaching" else history
                full = self.read(16384, **options)
                size = len(wire(full))
                limits = {512, len(wire(full).decode()), size - 1, size}
                if len(expected) > 1:
                    limits.add(2000)
                for limit in sorted(limits):
                    with self.subTest(count=count, view=view, budget=limit):
                        result = self.read(limit, **options)
                        raw = wire(result)
                        if limit >= size:
                            self.assertEqual(result, full)
                            self.assertEqual(result["status"], "degraded")
                        else:
                            self.assertEqual(result["status"], "partial")
                            self.assertTrue(result["coverage"]["budget_limited"])
                        rows = []
                        if result["matched"]:
                            point, = result["matched"]
                            self.assertEqual(point["key"], key)
                            rows = [point["latest_observation"]] if view == "teaching" else point["episodes"]
                            self.assertEqual(rows, expected[:len(rows)])
                        if limit >= size:
                            self.assertEqual(rows, expected)
                        if limit == 2000:
                            self.assertGreater(len(rows), 0)
                            self.assertLess(len(rows), len(expected))
                        omitted = expected[len(rows):]
                        if rows and omitted:
                            self.assertEqual(point["remaining_episode_ids"], [e["episode_id"] for e in omitted[:8]])
                            self.assertEqual(point["remaining_episode_ids_omitted"], max(0, len(omitted) - 8))
                        for item in omitted:
                            self.assert_hidden(item, raw)

    def test_cli_recall_gates_preserve_only_eligible_aliases(self):
        records = [self.point(name) for name in ("left", "right")]
        index = json.loads((self.state / "personal-summary/current.json").read_bytes())
        hashes = {p["key"]: p["sha256"] for p in index["routes"].values()}
        lifecycle = self.state / "memory/lifecycle.json"
        lifecycle.parent.mkdir(exist_ok=True)
        args = ["query-memory-context", "--repo-root", str(self.repo), "--state-dir", str(self.state),
                "--backend", "native", "--key", records[0][1], "--key", records[1][1]]
        for key, _, history in records:
            states = {
                "pending": {"pending_keys": {key: {"reason": "personal_summary"}}},
                "withdrawn": {"invalidated_episode_ids": [history[0]["episode_id"]]},
                "outdated": {"invalidated_summary_keys": [key], "accepted_summary_hashes": {key: "0" * 64}},
                "restored": {"invalidated_summary_keys": [key], "accepted_summary_hashes": {key: hashes[key]}},
            }
            for state, budget in product(states, (512, 6144)):
                with self.subTest(key=key, state=state, budget=budget):
                    lifecycle.write_bytes(wire(states[state]))
                    eligible = [k for k, _, _ in records if state == "restored" or k != key]
                    with redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(memory_cli.main([*args, "--max-bytes", str(budget)]), 0)
                    raw = output.getvalue().encode("utf-8")
                    self.assertLessEqual(len(raw), budget)
                    result = json.loads(raw)
                    self.assertEqual(result["formal_write_count"], 0)
                    if budget == 512:
                        self.assertEqual(result["status"], "partial")
                        self.assertEqual(result["matched"], [])
                        self.assertEqual(result["coverage"]["points_omitted"], len(eligible))
                        self.assertEqual(result["coverage"]["diagnostics_omitted"], 2 - len(eligible))
                    else:
                        self.assertEqual(result["status"], "degraded")
                        self.assertEqual([p["key"] for p in result["matched"]], eligible)
                        self.assertEqual(len(result["pending"]), 2 - len(eligible))
                    if key not in eligible:
                        self.assertNotIn(key.encode(), raw)
                        self.assert_hidden(history[0], raw)

    def test_withdrawal_during_a_multi_point_read_discards_stale_results(self):
        records = [self.point(name) for name in ("early", "late")]
        lifecycle = self.state / "memory/lifecycle.json"
        lifecycle.parent.mkdir(exist_ok=True)
        original = memory_query._read_record
        for (key, _, history), limit in product(records, (512, 6144)):
            def withdraw(*args, **kwargs):
                record = original(*args, **kwargs)
                if record["key"] == key:
                    lifecycle.write_bytes(wire({"invalidated_episode_ids": [history[0]["episode_id"]]}))
                return record

            with self.subTest(withdraw=key, budget=limit):
                lifecycle.write_text("{}")
                with patch.object(memory_query, "_read_record", side_effect=withdraw):
                    result = self.read(limit, keys=[alias for _, alias, _ in records])
                self.assertEqual(result["matched"], [])
                for _, _, entries in records:
                    self.assert_hidden(entries[0], wire(result))
                if limit == 512:
                    self.assertEqual(result["coverage"]["diagnostics_omitted"], 1)
                    self.assertEqual(result["coverage"]["points_omitted"], 0)
                else:
                    self.assertEqual(result["status"], "pending")
                    self.assertEqual(len(result["pending"]), 1)

    def test_tied_observations_never_become_a_single_latest_recall(self):
        for count in (2, 10):
            _, alias, history = self.point(f"tie{count}", count, tied=True)
            for view, budget in product(("teaching", "history"), (512, 6144)):
                with self.subTest(count=count, view=view, budget=budget):
                    result = self.read(budget, keys=[alias], view=view)
                    self.assertEqual(result["coverage"]["observation_order_ambiguous_count"], 1)
                    self.assertNotIn(b"hint-tie", wire(result))
                    if view == "history" and budget == 6144:
                        self.assertEqual(len(result["matched"]), 1)
                        self.assertCountEqual(result["matched"][0]["episodes"], history)
                    else:
                        self.assertEqual(result["matched"], [])
                        self.assertEqual(result["status"], "partial" if budget == 512 else "unavailable")

    def test_unindexed_reader_cannot_verify_a_scope_even_for_safe_text(self):
        key, alias, history = self.point("unscoped")
        scopes = (dict(source_id="ARTICLE-A"), dict(unit_id="S01"),
                  dict(question_id="Q21", unlocked_question_ids=["Q21"]))
        for scope, budget in product(scopes, (512, 6144)):
            with self.subTest(scope=scope, budget=budget):
                result = self.read(budget, keys=[alias], **scope)
                self.assertEqual(result["matched"], [])
                self.assertNotIn(key.encode(), wire(result))
                self.assert_hidden(history[0], wire(result))

    def test_question_grants_cannot_widen_when_the_budget_changes(self):
        scopes = [("ARTICLE-A", "Q21"), ("ARTICLE-B", "Q21"), ("ARTICLE-A", "Q22")]
        key, alias, history = self.point("restricted", len(scopes), scopes=scopes)
        by_scope = dict(zip(scopes, reversed(history)))
        for indexed in (False, True):
            if indexed:
                build_memory_projection(self.repo, self.state)
            for (source, question), grant, limit in product(scopes, ("Q21", "Q22"), (512, 6144)):
                with self.subTest(indexed=indexed, source=source, question=question, grant=grant, budget=limit):
                    result = self.read(limit, keys=[alias], source_id=source, question_id=question,
                                       unlocked_question_ids=[grant], view="history")
                    raw = wire(result)
                    expected = by_scope[source, question] if indexed and question == grant and limit == 6144 else None
                    if expected:
                        point, = result["matched"]
                        episode, = point["episodes"]
                        self.assertEqual(episode["first_attempt"], expected["first_attempt"])
                        self.assertEqual(episode["later_observation"], expected["later_observation"])
                    else:
                        self.assertEqual(result["matched"], [])
                        self.assertNotIn(key.encode(), wire(result))
                    for item in history:
                        if item != expected:
                            self.assert_hidden(item, raw)
                    self.assertNotIn(b"hint-restricted", raw)
