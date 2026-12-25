"""Deterministic interleavings of real capture and recovery on a shared projection."""
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import product
from pathlib import Path
from unittest.mock import patch

from english_pipeline import packages


def request(thread):
    return {"thread_ref": thread, "segment_key": "first", "idempotency_key": "first",
            "occurred_at": "2025-01-01T09:00:00+08:00",
            "source": {"source_id": "SYN-source", "source_hash": "a" * 64, "source_kind": "article",
                       "answer_exposure": "answer_free", "sentence_id": "S01", "source_sentence": "A short sentence."},
            "conversation": [{"role": "user", "content": "A synthetic response."}]}


def read_threads(state):
    return json.loads((state / "segment-frontier/current.json").read_text())["threads"]


class FrontierProperties(unittest.TestCase):
    def prepare(self, state, thread, operation):
        if operation == "recover":
            with self.assertRaises(packages.SegmentCapturePending):
                packages.create_conversation_package(state, request(thread), fault_after_frontier_append=True)
        elif operation == "empty":
            # An old view may still list a thread that has no log in this state.
            prior = state.parent / "prior"
            _, receipt = packages.create_conversation_package(prior, request(thread))
            key = receipt["thread_ref_sha256"]
            path = state / "segment-frontier/current.json"
            view = json.loads(path.read_text())
            view["threads"][key] = read_threads(prior)[key]
            path.write_text(json.dumps(view))

    def run_operation(self, state, thread, operation):
        deadline = time.monotonic() + 10
        if operation == "capture":
            _, receipt = packages.create_conversation_package(state, request(thread), deadline=deadline)
            self.assertEqual(receipt["segment_gate_status"], "ready")
        else:
            receipt = packages.recover_segment_gate(state, thread_ref=thread, deadline=deadline)
            self.assertEqual(receipt["status"], "PASS")
            self.assertEqual(receipt["frontier_event_count"], int(operation != "empty"))
        self.assertEqual(receipt["formal_write_count"], 0)
        self.assertEqual(receipt["background_processing"], "none")
        return receipt

    def overlap(self, state, left, right):
        paused, resume = threading.Event(), threading.Event()
        lock, write = packages._coordinated_lock, packages.atomic_write_json
        held = set()

        @contextmanager
        def observe_lock(path, *, deadline=None):
            # Let the first writer proceed if the second is about to wait for it.
            if paused.is_set() and path in held:
                resume.set()
            with lock(path, deadline=deadline):
                first = not paused.is_set()
                if first:
                    held.add(path)
                try:
                    yield
                finally:
                    if first:
                        held.remove(path)

        def pause_before_replace(path, view):
            if path == state / "segment-frontier/current.json" and not paused.is_set():
                paused.set()
                self.assertTrue(resume.wait(10))
            write(path, view)

        with (patch.object(packages, "_coordinated_lock", observe_lock),
              patch.object(packages, "atomic_write_json", pause_before_replace),
              ThreadPoolExecutor(max_workers=2) as pool):
            first = pool.submit(self.run_operation, state, "A", left)
            try:
                self.assertTrue(paused.wait(10))
                second = pool.submit(self.run_operation, state, "B", right).result(timeout=10)
            finally:
                resume.set()
            return first.result(timeout=10), second

    def test_different_threads_keep_each_others_progress(self):
        for left, right in product(("capture", "recover", "empty"), repeat=2):
            with self.subTest(left=left, right=right), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp).resolve() / "intake"
                seed = self.run_operation(state, "untouched", "capture")
                self.prepare(state, "A", left)
                self.prepare(state, "B", right)
                a, b = self.overlap(state, left, right)
                expected = {r["thread_ref_sha256"]: r["continuation_token"]
                            for r in (seed, a, b) if r["continuation_token"] is not None}
                actual = {key: row["continuation_token"] for key, row in read_threads(state).items()}
                self.assertEqual(actual, expected)

    def test_failed_replace_preserves_other_threads_and_can_be_recovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp).resolve() / "intake"
            self.run_operation(state, "untouched", "capture")
            before = read_threads(state)
            error = OSError("synthetic projection failure")
            with patch.object(packages, "atomic_write_json", side_effect=error):
                with self.assertRaises(OSError) as caught:
                    self.run_operation(state, "A", "capture")
            self.assertIs(caught.exception, error)
            self.assertEqual(read_threads(state), before)
            b = self.run_operation(state, "B", "capture")
            a = self.run_operation(state, "A", "recover")
            self.assertEqual(a["appended_segment_keys"], [])
            after = read_threads(state)
            self.assertEqual({key: after[key] for key in before}, before)
            for receipt in (a, b):
                self.assertEqual(after[receipt["thread_ref_sha256"]]["continuation_token"],
                                 receipt["continuation_token"])
