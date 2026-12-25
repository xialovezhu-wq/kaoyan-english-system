"""Regressions for bounded SQL reads after history selection."""
import json
import sqlite3
from datetime import date, timedelta
from unittest.mock import patch

from english_pipeline import memory_query as query
from english_pipeline.memory_store import build_memory_projection, open_memory_projection
from english_pipeline.util import canonical_bytes, file_sha256, object_sha256
from tests.english_pipeline.test_memory_store import MemoryFixture


class HistoryBatchTests(MemoryFixture):
    def build(self, count=128, *, unique=False):
        example = self.record["episodes"][0]
        ref = example["evidence"][0]
        evidence = [ref, {**ref, "locator": "lines/1-1"}]
        self.record["episodes"] = [
            {**example, "episode_id": f"E-{i:03d}", "study_date": str(date(2025, 1, 1) + timedelta(days=i)),
             "unit_id": f"S{i:03d}", "evidence": evidence} for i in range(count)]
        if unique:
            self.source.write_text("Synthetic line.\n" * (2 * count))
            digest = file_sha256(self.source)
            for i, ep in enumerate(self.record["episodes"]):
                ep["evidence"] = [{**ref, "sha256": digest, "locator": f"lines/{j}-{j}"}
                                  for j in (2 * i + 1, 2 * i + 2)]
        self.digest = self.raw_publish(self.record)
        return build_memory_projection(self.repo, self.state)

    def read(self, **kwargs):
        args = {"keys": [self.record["key"]], "view": "history", **kwargs}
        return query.query_memory_context(self.repo, self.state, **args)

    def test_multiple_batches_preserve_complete_envelope_order_and_all_source_checks(self):
        self.build(257)
        for budget in (512, 3200, 16384):
            with self.subTest(budget=budget):
                with patch.object(query, "_HISTORY_BATCH_MIN", 1000):
                    reference = self.read(max_bytes=budget)
                statements = []

                def observe(*args, **kwargs):
                    db, manifest = open_memory_projection(*args, **kwargs)
                    db.set_trace_callback(statements.append)
                    return db, manifest

                with patch.object(query, "open_memory_projection", observe), \
                        patch.object(query, "_public_ref", wraps=query._public_ref) as refs:
                    result = self.read(max_bytes=budget)
                self.assertEqual(canonical_bytes(result), canonical_bytes(reference))
                self.assertLessEqual(len(canonical_bytes(result)), budget)
                self.assertEqual(refs.call_count, 2 * 257)
                self.assertEqual(sum("FROM dependencies WHERE point_key=" in sql for sql in statements), 3)
                self.assertEqual(sum("FROM sources WHERE source_key IN" in sql for sql in statements), 3)
                self.assertEqual(sum("episode_json FROM episodes" in sql for sql in statements), 3)
                self.assertTrue(all(" IN (" in sql for sql in statements if "episode_json FROM episodes" in sql))
        point, = result["matched"]
        first = point["episodes"][0]
        self.assertEqual(first["episode_id"], "E-256")
        self.assertEqual(len(first["source_keys"]), 2)
        self.assertEqual(first["source_keys"], sorted(first["source_keys"]))
        self.assertEqual(point["episodes_returned"] + point["episodes_omitted"], 257)
        missing = point["remaining_episode_ids"][0]
        self.assertEqual(self.read(keys=[], ids=[missing])["matched"][0]["episodes"][0]["episode_id"], missing)

    def test_shared_audit_text_is_materialized_once_per_source(self):
        self.build()
        db, _ = open_memory_projection(self.state)
        self.addCleanup(db.close)
        self.assertEqual(query._history_batch(db, self.record["key"], []), {})
        self.assertEqual(query._history_batch(db, self.record["key"], self.record["episodes"] * 2), {})
        rows = query._history_batch(db, self.record["key"], self.record["episodes"])
        self.assertEqual(len(rows), 128)
        first = rows["E-000"][0]
        self.assertEqual(len(first), 2)
        for identity, (audits, _) in rows.items():
            self.assertEqual(audits, query._episode_audits(db, self.record["key"], identity))
            self.assertIs(audits[0], first[0])
            self.assertIs(audits[1], first[1])

    def test_source_count_and_variable_limits_preserve_rowwise_results(self):
        self.build(65, unique=True)
        with patch.object(query, "_HISTORY_BATCH_MIN", 1000):
            reference = self.read()
            first_64 = self.read(as_of="2025-03-05")
        with patch.object(query, "_episode_audits", wraps=query._episode_audits) as audits:
            self.assertEqual(self.read(as_of="2025-03-05"), first_64)
            self.assertEqual(audits.call_count, 0)  # 128 unique sources fit.
            self.assertEqual(self.read(), reference)
            self.assertEqual(audits.call_count, 65)  # 130 use the original path.

        def limited(*args, **kwargs):
            db, manifest = open_memory_projection(*args, **kwargs)
            db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 65)
            return db, manifest

        with patch.object(query, "open_memory_projection", limited), \
                patch.object(query, "_episode_audits", wraps=query._episode_audits) as audits:
            self.assertEqual(self.read(as_of="2025-03-05"), first_64)
            self.assertEqual(audits.call_count, 64)

    def test_selection_precedes_batching_and_retraction_never_reaches_either_query(self):
        self.build()
        life = self.state / "memory/lifecycle.json"
        invalid = {"invalidated_episode_ids": ["E-127", "E-001"]}
        life.write_bytes(canonical_bytes(invalid))
        with patch.object(query, "_history_batch", side_effect=AssertionError("ineligible batch")):
            self.assertEqual(self.read()["status"], "pending")
        life.write_bytes(canonical_bytes({**invalid, "accepted_summary_hashes": {self.record["key"]: self.digest}}))
        with patch.object(query, "_history_batch", wraps=query._history_batch) as batch:
            result = self.read(as_of="2025-03-06", max_bytes=16384)
        selected = [ep["episode_id"] for ep in batch.call_args.args[2]]
        self.assertEqual(selected, [f"E-{i:03d}" for i in range(64, -1, -1) if i != 1])
        self.assertEqual(result["matched"][0]["episodes_in_scope"], 64)
        with patch.object(query, "_history_batch", side_effect=AssertionError("short or excluded path")):
            self.read(as_of="2025-03-05")
            self.read(unit_id="S004")
            self.read(keys=[], ids=["E-012"])
            self.read(view="audit")
            self.read(view="teaching")
            self.read(view="teaching", as_of="2025-05-08")
            self.assertEqual(self.read(source_id="OTHER")["status"], "no_evidence")

    def test_pinned_replay_keeps_per_episode_live_veto_before_the_first_body(self):
        manifest = self.build()
        publication = "EN-MEMORY-" + "A" * 24
        receipts = self.state / "memory/publications"
        receipts.mkdir()
        (receipts / f"{publication}.json").write_bytes(canonical_bytes({
            "publication_id": publication, "status": "ready", "pending_component": None,
            "ready_at": "2099-01-01", "memory_generation": manifest["generation"],
            "summary_index_sha256": manifest["summary_index_sha256"]}))
        with patch.object(query, "_history_batch", side_effect=AssertionError("pinned batch")), \
                patch.object(query, "_episode_audits", side_effect=[["historical"], ["changed"]]) as audits, \
                patch.object(query, "_public_ref", side_effect=AssertionError("vetoed source")):
            result = self.read(known_publication=publication, as_of="2099-01-02")
        self.assertEqual(result["unavailable"][0]["reason"], "historical_evidence_no_longer_verified")
        self.assertFalse(result["matched"])
        self.assertEqual(audits.call_count, 2)
        self.assertIsNot(audits.call_args_list[0].args[0], audits.call_args_list[1].args[0])

    def test_limited_sqlite_parameters_use_the_original_lookups(self):
        self.build(64)
        expected = self.read()

        def limited(*args, **kwargs):
            db, manifest = open_memory_projection(*args, **kwargs)
            db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)
            return db, manifest

        with patch.object(query, "open_memory_projection", limited), \
                patch.object(query, "_episode_audits", wraps=query._episode_audits) as audits:
            self.assertEqual(canonical_bytes(self.read()), canonical_bytes(expected))
        self.assertEqual(audits.call_count, 64)

    def test_changed_lifecycle_during_a_batch_discards_all_matches(self):
        self.build(64)
        fetch = query._history_batch

        def retract(*args):
            rows = fetch(*args)
            (self.state / "memory/lifecycle.json").write_bytes(
                canonical_bytes({"invalidated_episode_ids": ["E-000"]}))
            return rows

        with patch.object(query, "_history_batch", retract):
            result = self.read()
        self.assertEqual(result["status"], "pending")
        self.assertFalse(result["matched"])
        self.assertEqual(result["pending"], [{"reason": "memory_state_changed_during_query"}])

    def test_bad_later_text_does_not_hide_earlier_json_error_or_late_answer_conflict(self):
        self.build(64, unique=True)
        bad_key = object_sha256(self.record["episodes"][0]["evidence"][0])

        class Overlay:
            def __init__(self, db, expression, bad_source):
                self.db, self.expression, self.bad_source = db, expression, bad_source

            def __getattr__(self, name):
                return getattr(self.db, name)

            def execute(self, sql, params):
                sql = sql.replace("episode_json FROM episodes", self.expression + " AS episode_json FROM episodes")
                if self.bad_source and "FROM sources" in sql:
                    prefix = "s." if "FROM sources s JOIN" in sql else ""
                    sql = sql.replace(prefix + "audit_json FROM sources",
                                      f"CASE WHEN {prefix}source_key=? THEN CAST(x'80' AS TEXT) "
                                      f"ELSE {prefix}audit_json END AS audit_json FROM sources")
                    params = (bad_key, *params)
                return self.db.execute(sql, params)

        def read_with(expression, *, bad_source=False):
            def altered(*args, **kwargs):
                db, manifest = open_memory_projection(*args, **kwargs)
                return Overlay(db, expression, bad_source), manifest
            with patch.object(query, "open_memory_projection", altered):
                return self.read(max_bytes=3200)

        invalid = "WHEN 'E-000' THEN CAST(x'80' AS TEXT) ELSE episode_json END"
        with self.assertRaises(json.JSONDecodeError):
            read_with("CASE episode_id WHEN 'E-063' THEN '{' " + invalid)
        with self.assertRaisesRegex(sqlite3.OperationalError, "UTF-8"):
            read_with("CASE episode_id " + invalid)
        with self.assertRaises(json.JSONDecodeError):
            read_with("CASE episode_id WHEN 'E-063' THEN '{' ELSE episode_json END", bad_source=True)
        with self.assertRaisesRegex(sqlite3.OperationalError, "UTF-8"):
            read_with("episode_json", bad_source=True)
        result = read_with("CASE episode_id WHEN 'E-000' THEN json_set(episode_json, '$.first_attempt', "
                           "'Correct answer is B.') ELSE episode_json END")
        self.assertFalse(result["matched"])
        self.assertEqual(result["unavailable"][0]["reason"], "answer_visibility_conflict")

    def test_sql_authorization_denial_is_not_retried_or_silenced(self):
        self.build(64)
        denied = []

        def authorize(action, table, column, database, trigger):
            if action == sqlite3.SQLITE_READ and table == "sources" and column == "audit_json":
                denied.append(column)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def restricted(*args, **kwargs):
            db, manifest = open_memory_projection(*args, **kwargs)
            db.set_authorizer(authorize)
            return db, manifest

        with patch.object(query, "open_memory_projection", restricted), self.assertRaises(sqlite3.DatabaseError) as error:
            self.read()
        self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_AUTH)
        self.assertEqual(denied, ["audit_json"])
