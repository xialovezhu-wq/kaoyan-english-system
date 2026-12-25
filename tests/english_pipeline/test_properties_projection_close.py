"""Projection exports must release the real SQLite handle on every tested exit."""

import json
import sqlite3
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

from english_pipeline import memory_store as store
from english_pipeline.errors import ValidationError
from tests.english_pipeline.test_memory_store import MemoryFixture


class CountedConnection(sqlite3.Connection):
    closes = 0

    def close(self):
        self.closes += 1
        super().close()


class ProjectionCloseProperties(MemoryFixture):
    actions = ((store.export_safe_mirror, "atomic_write_json"),
               (store.publish_managed_pages, "atomic_write_text"))

    def setUp(self):
        super().setUp()
        self.publish()
        self.generation = store.build_memory_projection(self.repo, self.state)["generation"]

    @contextmanager
    def one_connection(self):
        connect = sqlite3.connect
        opened = []
        with ExitStack() as cleanup:
            def track(*args, **kwargs):
                db = connect(*args, **kwargs, factory=CountedConnection)
                cleanup.callback(sqlite3.Connection.close, db)
                opened.append(db)
                return db

            with patch.object(sqlite3, "connect", track):
                yield
            self.assertEqual(len(opened), 1)
            db, = opened
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")
            self.assertEqual(db.closes, 1)
            cleanup.pop_all()  # Only a failed check needs the test's fallback close.

    def test_first_failure_escapes_and_releases_the_connection(self):
        for action, write in self.actions:
            for step in ("_projection_snapshot", "_assert_snapshot", "read_lifecycle", write):
                with self.subTest(action=action.__name__, step=step), self.one_connection():
                    fault = PermissionError(step)
                    with patch.object(store, step, side_effect=[fault]):
                        with self.assertRaises(PermissionError) as caught:
                            action(self.repo, self.state)
                    self.assertIs(caught.exception, fault)

    def test_lifecycle_change_during_read_stops_before_publication(self):
        path = self.state / "memory/lifecycle.json"
        read = store.read_lifecycle

        def withdraw_after_read(state):
            previous = read(state)
            path.write_text(json.dumps({"global_pending": True}), encoding="utf-8")
            return previous

        for action, _ in self.actions:
            with self.subTest(action=action.__name__), self.one_connection():
                path.write_text(json.dumps({"global_pending": False}), encoding="utf-8")
                with patch.object(store, "read_lifecycle", withdraw_after_read):
                    with self.assertRaises(ValidationError):
                        action(self.repo, self.state)
                self.assertFalse((self.state / "memory/backend-mirror.json").exists())
                self.assertFalse(list((self.repo / "wiki/memory").glob("*.md")))

    def test_success_closes_once_and_respects_point_visibility(self):
        episode = self.record["episodes"][0]
        cases = (
            (None, True),
            ({"pending_keys": {"word:unrelated": {}}}, True),
            ({"pending_keys": {self.record["key"]: {}}}, False),
            ({"invalidated_episode_ids": [episode["episode_id"]]}, False),
            ({"global_pending": True}, False),
        )
        for action, _ in self.actions:
            for lifecycle, visible in cases:
                with self.subTest(action=action.__name__, lifecycle=lifecycle), self.one_connection():
                    result = action(self.repo, self.state, lifecycle_override=lifecycle)
                    self.assertEqual(result["generation"], self.generation)
                    self.assertEqual(result["formal_write_count"], 0)
                    if action is store.export_safe_mirror:
                        self.assertEqual(result["status"], "exported")
                        self.assertEqual(result["entry_count"], int(visible))
                        self.assertEqual(result["excluded_count"], int(not visible))
                        directory = Path(result["path"])
                        self.assertTrue((directory / "manifest.json").is_file())
                    else:
                        self.assertEqual(result["status"], "published")
                        self.assertEqual(result["page_count"], 1)
                        index = Path(result["index_path"])
                        self.assertTrue(index.is_file())
                        directory = index.parent
                    content = "\n".join(p.read_text(encoding="utf-8") for p in directory.glob("*.md"))
                    for field in (self.record["teaching_hint"], episode["first_attempt"],
                                  episode["correction"], episode["later_observation"]):
                        self.assertEqual(field in content, visible)
