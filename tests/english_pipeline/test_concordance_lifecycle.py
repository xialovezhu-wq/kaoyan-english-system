"""The concordance may share withdrawal checks only within one guarded read."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from english_pipeline import concordance, sentence_visuals as visuals
from english_pipeline.util import atomic_write_json, sentence_sha256


def package(number):
    return f"EN-PKG-20240101-{number:016X}"


class ConcordanceLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.state = self.repo / "intake"
        self.lifecycle = self.state / "memory/lifecycle.json"
        self.lifecycle.parent.mkdir(parents=True)
        self.withdraw(0)
        # Keep the real query, SQLite index, lifecycle reader and final guards.
        # Isolate the unrelated teaching-generation and receipt fixtures.
        self.enterContext(patch.object(visuals, "load_current",
                                       return_value={"support_index_sha256": None, "generation": "a" * 64}))
        self.enterContext(patch.object(visuals, "open_generation", side_effect=self.open_index))
        identity = {"source_sentence": "A signal in sample 1.", "source_hash": "d" * 64,
                    "sentence_sha256": sentence_sha256("A signal in sample 1.")}
        self.entry = self.enterContext(patch.object(
            visuals, "_read_entry", return_value=({"record_sha256": "b" * 64}, {"source_identity": identity})))
        self.enterContext(patch.object(visuals, "_support_binding", return_value=({"package_id": package(1)}, [])))
        self.enterContext(patch.object(visuals, "_source", return_value=({}, [], [])))

    @staticmethod
    def open_index(state, manifest):
        db = sqlite3.connect(":memory:")
        concordance.create_index(db)
        for i in range(1, 4):
            text = f"A signal in sample {i}."
            row = {"source_id": f"source-{i}", "sentence_id": f"S{i}",
                   "original_sentence": text, "sentence_sha256": sentence_sha256(text),
                   "scope_bindings": [], "source_locator": {}, "source_evidence_refs": [],
                   "reviewed_occurrences": [], "support_record_sha256": "b" * 64,
                   "package_ids": [package(i)], "dependencies": [], "visual_status": "missing_review"}
            concordance.put_sentence(db, str(i), row, concordance.indexed_words(text))
        return db

    def withdraw(self, number):
        self.lifecycle.write_text(json.dumps({"invalidated_episode_ids": [package(number) + ":episode"]}),
                                  encoding="utf-8")

    def query(self, phrase="signal"):
        return concordance.query(self.repo, self.state, phrase, limit=4)

    def query_sentence(self):
        return visuals.query_sentence(self.repo, self.state, "source-1", "S1")

    def test_replacement_while_final_lifecycle_descriptor_is_open(self):
        original_open = Path.open
        pointer = visuals.current_path(self.state)
        for query in (self.query, self.query_sentence):
            for target in (self.lifecycle, pointer):
                with self.subTest(reader=query.__name__, target=target.name):
                    self.withdraw(0)
                    atomic_write_json(pointer, {"generation": "original"})
                    opens = 0

                    def replace_after_open(path, *args, **kwargs):
                        nonlocal opens
                        handle = original_open(path, *args, **kwargs)
                        if path == self.lifecycle.resolve() and args[:1] == ("rb",):
                            opens += 1
                            if opens == 2:
                                data = ({"invalidated_episode_ids": [package(1) + ":episode"]}
                                        if target == self.lifecycle else {"generation": "new"})
                                atomic_write_json(target, data)
                        return handle

                    # Hide the lifecycle inode from the generic guard so the digest
                    # itself must detect an open handle to a superseded file.
                    with patch.object(Path, "open", replace_after_open), \
                            patch("english_pipeline.memory_query._state_identity", return_value=()):
                        result = query()
                    self.assertEqual(opens, 2)
                    self.assertEqual(result["status"], "pending")
                    self.assertFalse(result.get("occurrences"))
                    self.assertNotIn("original_sentence", result)

    def test_sentence_error_responses_do_not_include_original_text(self):
        self.assertEqual(self.query_sentence()["original_sentence"], "A signal in sample 1.")
        for name, failures in (("read_guard", [visuals.read_guard(self.state), OSError("guard failed")]),
                               ("open_generation", [OSError("unavailable generation")])):
            with self.subTest(name=name), patch.object(visuals, name, side_effect=failures):
                result = self.query_sentence()
                self.assertEqual(result["status"], "pending")
                self.assertNotIn("original_sentence", result)
                self.assertNotIn("source_locator", result)
                self.assertNotIn("evidence_bundle", result)

    def test_pointer_and_support_changes_during_final_support_digest(self):
        pointer = visuals.current_path(self.state)
        index = visuals.sentence_support.current_index_path(self.state)
        original_open = Path.open
        for query in (self.query, self.query_sentence):
            for change in ("move_pointer", "move_index", "replace_index"):
                with self.subTest(reader=query.__name__, change=change):
                    atomic_write_json(pointer, {"generation": "original"})
                    atomic_write_json(index, {"version": 1})
                    digest = visuals.sentence_support.current_index_sha256(self.state)
                    manifest = {"support_index_sha256": digest, "generation": "a" * 64}
                    opens = 0

                    def change_after_open(path, *args, **kwargs):
                        nonlocal opens
                        handle = original_open(path, *args, **kwargs)
                        if path == index and args[:1] == ("rb",):
                            opens += 1
                            if opens == 2:
                                if change == "replace_index":
                                    # The original descriptor and its replacement have identical bytes.
                                    atomic_write_json(index, {"version": 1})
                                else:
                                    target = pointer if change == "move_pointer" else index
                                    target.rename(target.with_suffix(f".{query.__name__}.old"))
                        return handle

                    with patch.object(visuals, "load_current", return_value=manifest), \
                            patch.object(Path, "open", change_after_open):
                        result = query()
                    self.assertEqual(opens, 2)
                    self.assertEqual(result["status"], "pending")
                    self.assertFalse(result.get("occurrences"))
                    self.assertNotIn("original_sentence", result)

    def test_sentence_without_a_visual_still_checks_the_first_lifecycle_snapshot(self):
        def no_generation(state):
            before = self.lifecycle.stat()
            self.withdraw(1)
            os.utime(self.lifecycle, ns=(before.st_atime_ns, before.st_mtime_ns))
            return None

        with patch.object(visuals, "load_current", return_value=None):
            self.assertEqual(self.query_sentence()["status"], "text_fallback")
        with patch.object(visuals, "load_current", side_effect=no_generation):
            result = self.query_sentence()
        self.assertEqual(result["reason"], "inputs_changed_during_read")
        self.assertNotIn("original_sentence", result)

    def test_one_snapshot_per_request_and_no_work_for_a_miss(self):
        with patch.object(visuals, "read_lifecycle", wraps=visuals.read_lifecycle) as read, \
                patch.object(visuals, "withdrawn_packages", wraps=visuals.withdrawn_packages) as withdrawn:
            self.assertEqual(self.query("absent")["occurrences"], [])
            read.assert_not_called()
            withdrawn.assert_not_called()
            self.withdraw(1)
            first = self.query()
            self.assertEqual([r["sentence_id"] for r in first["occurrences"]], ["S2", "S3"])
            self.assertEqual(first["screened_stale"], 1)
            self.assertEqual(self.entry.call_count, 2)
            read.assert_called_once_with(self.state.resolve())
            withdrawn.assert_called_once()
            self.withdraw(2)
            second = self.query()
            self.assertEqual([r["sentence_id"] for r in second["occurrences"]], ["S1", "S3"])
            self.assertEqual((read.call_count, withdrawn.call_count), (2, 2))

    def test_withdrawal_during_read_even_if_file_identity_is_restored(self):
        original = concordance.occurrence

        def withdraw_first(row, start, terms):
            if row["sentence_id"] == "S2":
                before = self.lifecycle.stat()
                self.withdraw(1)
                os.utime(self.lifecycle, ns=(before.st_atime_ns, before.st_mtime_ns))
                after = self.lifecycle.stat()
                self.assertEqual((before.st_ino, before.st_size, before.st_mtime_ns),
                                 (after.st_ino, after.st_size, after.st_mtime_ns))
            return original(row, start, terms)

        # Simulate a filesystem whose change-time granularity also hides the edit.
        with patch.object(visuals, "_stat", return_value=visuals._stat(self.lifecycle)), \
                patch.object(concordance, "occurrence", side_effect=withdraw_first):
            result = self.query()
        self.assertEqual(result["occurrences"], [])
        self.assertEqual((result["status"], result["reason"]), ("pending", "source_changed_during_read"))

    def test_a_failed_read_does_not_supply_a_snapshot_for_later_candidates(self):
        self.withdraw(2)
        with patch.object(visuals, "read_lifecycle",
                          side_effect=[OSError("unavailable"), visuals.read_lifecycle(self.state)]) as read:
            result = self.query()
        self.assertEqual(read.call_count, 2)
        self.assertEqual([r["sentence_id"] for r in result["occurrences"]], ["S3"])
        self.assertEqual((result["screened_unresolved"], result["screened_stale"]), (1, 1))

    def test_pending_and_malformed_input_still_withhold_evidence(self):
        for body in ('{"global_pending": true}', "{"):
            with self.subTest(body=body):
                self.lifecycle.write_text(body, encoding="utf-8")
                result = self.query()
                self.assertEqual(result["status"], "insufficient")
                self.assertEqual(result["freshness"], "unresolved")
                self.assertEqual(result["screened_unresolved"], 3)
                self.assertEqual(result["occurrences"], [])
        self.entry.assert_not_called()
