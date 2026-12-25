"""Boundary checks for audits that discard their in-memory projection."""

import sqlite3
from unittest.mock import patch

from english_pipeline import memory_store as store
from english_pipeline.personal_summary import SCHEMA, publish_personal_summaries
from tests.english_pipeline.test_memory_store import MemoryFixture


class MemoryPreviewTests(MemoryFixture):
    def seed(self, count):
        records = [
            {**self.record, "key": f"word:sample{i}", "aliases": [f"word:alias{i}"],
             "visibility": "protected" if i == 0 else "answer_free",
             "episodes": [{**self.record["episodes"][0], "episode_id": f"example-{i}"}]}
            for i in range(count)
        ]
        publish_personal_summaries(self.repo, self.state, {"schema_version": SCHEMA, "records": records},
                                   bootstrap_existing_formal=True)

    def preview(self, **kwargs):
        deletes = []
        connect = sqlite3.connect

        def record_delete(sql):
            if sql.startswith("DELETE FROM "):
                deletes.append(sql.split()[2])

        def observe(*args, **options):
            db = connect(*args, **options)
            db.set_trace_callback(record_delete)
            return db

        with patch.object(sqlite3, "connect", observe):
            result = store.build_memory_projection(self.repo, self.state, publish=False, **kwargs)
        return result, deletes

    def test_large_full_preview_skips_only_point_cleanup_and_checks_sources(self):
        self.seed(128)
        full, deletes = self.preview()
        self.assertEqual(deletes, ["sources"])
        self.assertEqual(full["counts"]["safe_point_count"], 127)
        self.assertEqual(full["counts"]["episode_count"], 128)
        self.assertEqual(full["counts"]["issues"], {})
        targeted, retained = self.preview(keys=[])
        self.assertEqual(retained.count("points"), 128)
        self.assertEqual(full, targeted)
        self.source.write_text("Changed original.\nAnother line.\n", encoding="utf-8")
        changed, _ = self.preview()
        self.assertEqual(changed["counts"]["issues"]["mutable_revision_drift"], 128)
        self.assertNotEqual(changed["generation"], full["generation"])
        self.assertFalse((self.state / "memory").exists())

    def test_small_audit_counts_points_not_aliases(self):
        self.seed(127)
        result, deletes = self.preview()
        self.assertEqual(result["counts"]["point_count"], 127)
        self.assertEqual(deletes.count("points"), 127)

    def test_disabled_source_audit_and_publication_keep_point_replacement(self):
        self.seed(128)
        _, deletes = self.preview(audit_sources=False)
        self.assertEqual(deletes.count("points"), 128)
        # Observe the publishing path up to the completed in-memory build.
        with patch.object(store, "_remove_point", wraps=store._remove_point) as remove, \
             patch.object(store, "_counts", side_effect=RuntimeError("stop before publication")):
            with self.assertRaisesRegex(RuntimeError, "stop before publication"):
                store.build_memory_projection(self.repo, self.state, publish=True)
        self.assertEqual(remove.call_count, 128)

    def test_stale_recipe_can_leave_a_loaded_database_even_with_no_target_keys(self):
        self.seed(128)
        old = sqlite3.connect(":memory:")
        self.addCleanup(old.close)
        store._schema(old)
        old.execute("INSERT INTO metadata VALUES('recipe', 'old')")
        old.execute("INSERT INTO points VALUES(?,?,?,?,?,?,?,?,?)",
                    ("word:sample0", "old", "answer_free", 1, None, "{}", "[]", "[]", "[]"))
        old.commit()
        with patch.object(store, "open_memory_projection", return_value=(old, {"generation": "old"})):
            result, deletes = self.preview(keys=[])
        self.assertEqual(deletes.count("points"), 128)
        self.assertEqual(result["counts"]["safe_point_count"], 127)
        self.assertEqual(result["counts"]["point_count"], 128)
