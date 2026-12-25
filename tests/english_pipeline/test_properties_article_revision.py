"""Synthetic display records exercise both the poll and the independent full read."""
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from english_pipeline import article_source as source, article_workspace as workspace
from english_pipeline import reading_preparation as reading
from english_pipeline.errors import ValidationError


class TemporaryRevisionTests(unittest.TestCase):
    text = "Dr. Fox left. They saw a café."

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.open_message(self.root)
        self.key = self.state["entity_key"]
        self.path = self.root / "materials" / (self.key + ".json")

    def open_message(self, root, text=None):
        text = text or self.text
        message = dict(role="user", message_id="m", content=text, metadata={"rollout_line": 1})
        self.ctx = SimpleNamespace(messages=[message], session="example", turn_id="t", current_user=lambda: message)
        return workspace.apply(root, root, self.ctx, {
            "operation": "open", "operation_id": "open",
            "original_message": {"message_id": "m", "quote": text},
        })

    def poll(self, root=None, key=None):
        root = root or self.root
        return workspace.project(root, root, key or self.key, meta_only=True)

    def test_reuse_is_limited_to_polling_the_same_file(self):
        other = self.root / "second"
        alternate = self.open_message(other)
        self.assertEqual(alternate["entity_key"], self.key)
        with patch.object(reading, "_sentences", wraps=reading._sentences) as split:
            first = self.poll()
            self.assertEqual(self.poll(), first)
            self.assertEqual(split.call_count, 1)
            self.assertEqual(self.poll(other)["content_hash"], alternate["content_hash"])
            self.assertEqual(self.poll(), first)
            self.assertEqual(split.call_count, 3)
            article = source.read_article(self.root, self.root, self.key)
            self.assertEqual(list(article["sections"]), ["S01", "S02"])
            self.assertEqual(article["sections"]["S02"]["text"], "They saw a café.")
            page = workspace.project(self.root, self.root, self.key)
            self.assertEqual([row["id"] for row in page["sections"]], ["S01", "S02"])
            self.assertEqual(page["sections"][0]["text"], "Dr. Fox left.")
            self.assertNotIn("text", page["sections"][1])
            self.assertEqual(split.call_count, 5)

    def test_equal_size_same_time_edits_and_missing_file_cannot_replay_success(self):
        good = self.path.read_bytes()
        first = self.poll()
        stamp = self.path.stat()
        for before, after in [(b"left", b"lost"), (b"example", b"changed")]:
            with self.subTest(before=before):
                self.assertEqual(good.count(before), 1)
                self.path.write_bytes(good.replace(before, after))
                os.utime(self.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                self.assertEqual(self.path.stat().st_mtime_ns, stamp.st_mtime_ns)
                self.assertEqual(self.path.stat().st_size, stamp.st_size)
                for _ in range(2):
                    with self.assertRaisesRegex(ValidationError, "^source_changed$"):
                        self.poll()
                self.path.write_bytes(good)
                self.assertEqual(self.poll(), first)
        self.path.unlink()
        with self.assertRaisesRegex(ValidationError, "^source_changed$"):
            self.poll()

    def test_fresh_head_still_controls_revision_and_allowed_originals(self):
        before = self.poll()
        self.assertEqual(before["focus_anchors"], ["S01"])
        updated = workspace.apply(self.root, self.root, self.ctx, {
            **workspace.scope(before), "operation": "reset", "operation_id": "reset",
            "entity_key": self.key, "expected_revision": before["revision"],
            "new_source_version": before["source_version"], "active_unit_id": "S02",
        })
        after = self.poll()
        self.assertEqual(after["focus_anchors"], ["S02"])
        self.assertEqual(after["source_version"], before["source_version"])
        self.assertEqual(after["revision"], before["revision"] + 1)
        self.assertNotEqual(after["access_epoch"], before["access_epoch"])
        self.assertEqual(after["content_hash"], updated["content_hash"])
        with workspace.database(self.root, self.key, write=True) as db:
            state = workspace.head(db)
            state["source_version"] = "unexpected"
            db.execute("UPDATE revisions SET manifest=? WHERE revision=?", (json.dumps(state), state["revision"]))
        with self.assertRaisesRegex(ValidationError, "^source_changed$"):
            self.poll()

    def test_wrong_key_and_a_replaced_splitter_cannot_reuse_a_version(self):
        version = self.poll()["source_version"]
        wrong = "TEMP-other"
        (self.path.parent / (wrong + ".json")).write_bytes(self.path.read_bytes())
        with self.assertRaisesRegex(ValidationError, "^temporary_material_changed$"):
            source.read_article(self.root, self.root, wrong, version_only=True)
        with patch.object(reading, "_sentences", lambda text: [text]):
            for _ in range(2):
                with self.assertRaisesRegex(ValidationError, "^source_changed$"):
                    self.poll()
        self.assertEqual(self.poll()["source_version"], version)

    def test_malformed_document_preserves_the_first_full_read_error(self):
        original = json.loads(self.path.read_bytes())
        self.poll()
        for bad in [b"[]", b'{"bad":\r\n}', b'{"x":"\xff"}', b'{}', b'{"origin":null}',
                    json.dumps({**original, "origin": None}).encode(),
                    json.dumps({**original, "original": 3}).encode(),
                    json.dumps({**original, "source_id": "wrong", "origin": None}).encode()]:
            with self.subTest(data=bad):
                self.path.write_bytes(bad)
                with self.assertRaises((ValueError, KeyError, TypeError, ValidationError, AttributeError)) as full:
                    source.read_article(self.root, self.root, self.key)
                for _ in range(2):
                    with self.assertRaises(type(full.exception)) as poll:
                        source.read_article(self.root, self.root, self.key, version_only=True)
                    self.assertEqual(poll.exception.args, full.exception.args)

    def test_record_only_change_and_prepared_source_drift_still_invalidate(self):
        initial = self.poll()
        original = self.path.read_bytes()
        self.path.write_text(json.dumps({**json.loads(original), "note": "new record"}), encoding="utf-8")
        for _ in range(2):
            with self.assertRaisesRegex(ValidationError, "^source_changed$"):
                self.poll()
        self.path.write_bytes(original)
        self.assertEqual(self.poll(), initial)

        from english_pipeline import article_demo
        repo = self.root / "synthetic" / "repo"
        article_demo.build_material(repo, ["The experiment finished."])
        state = workspace.apply(repo, self.root, self.ctx, {
            "operation": "open", "operation_id": "prepared", "entity_key": article_demo.KEY,
        })
        for _ in range(2):
            view = workspace.project(repo, self.root, article_demo.KEY, meta_only=True)
            self.assertEqual(view["source_version"], state["source_version"])
        (repo / "articles" / "synthetic-1.md").write_text("Revised source", encoding="utf-8")
        with self.assertRaisesRegex(ValidationError, "^source_changed$"):
            workspace.project(repo, self.root, article_demo.KEY, meta_only=True)

    def test_alternating_threads_do_not_mix_versions_or_access(self):
        second = self.open_message(self.root, "An alternative arrived. They approved it.")
        barrier = threading.Barrier(2, timeout=10)

        def read(state):
            for _ in range(8):
                barrier.wait()
                current = self.poll(key=state["entity_key"])
                for field in ("entity_key", "source_version", "access_epoch", "content_hash"):
                    self.assertEqual(current[field], state[field])

        with ThreadPoolExecutor(max_workers=2) as pool:
            work = [pool.submit(read, state) for state in (self.state, second)]
            for future in work:
                future.result(timeout=20)
