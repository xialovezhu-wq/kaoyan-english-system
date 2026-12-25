"""Synthetic receipt replays and native teaching readback across state changes."""

import json
import os
import socket
import tempfile
import unittest
from contextlib import contextmanager
from itertools import product
from pathlib import Path
from unittest.mock import patch

from english_pipeline import memory_lifecycle, memory_query, publication, sentence_support, writer
from english_pipeline.errors import ValidationError
from english_pipeline.learning_state import formal_versions
from english_pipeline.memory_store import build_memory_projection
from english_pipeline.personal_summary import SCHEMA, key_hash, publish_personal_summaries
from english_pipeline.util import atomic_write_json, file_sha256, load_json
from tests.english_pipeline import test_formal_model_review as model_fixtures


def snapshot(root):
    files, pending = {}, [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                elif entry.is_file():
                    info = entry.stat()
                    files[entry.path] = (info.st_ino, info.st_mtime_ns, file_sha256(Path(entry.path)))
    return files


def review_policy(case, enabled):
    atomic_write_json(case.state / "memory/formal-model-review.json",
                      {"schema_version": model_fixtures.POLICY_SCHEMA, "enabled": enabled})


@contextmanager
def batch(enabled, duplicate):
    # Reuse the synthetic package, cold storage and offline model transport.
    case = model_fixtures.FormalModelReviewTests()
    try:
        case.setUp()
        review_policy(case, enabled)
        yield case, case.batch(duplicate=duplicate)
    finally:
        case.doCleanups()


class FormalReceiptProperties(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"HOME": tmp, "TMPDIR": tmp}, clear=True))
        self.enterContext(patch.object(tempfile, "tempdir", tmp))
        for owner, name in ((socket.socket, "connect"), (socket, "getaddrinfo")):
            self.enterContext(patch.object(owner, name, side_effect=AssertionError("offline fixture")))

    def test_committed_replay_checks_identity_before_a_new_preflight(self):
        for enabled, duplicate, replay_enabled in product((False, True), repeat=3):
            with (self.subTest(enabled=enabled, duplicate=duplicate, replay_enabled=replay_enabled),
                  batch(enabled, duplicate) as (case, args)):
                original = writer.apply_nightly(case.state, case.repo, **args)
                path, receipt = original
                self.assertEqual(receipt["formal_write_count"], 0 if duplicate else 1)
                self.assertEqual(bool(case.calls), enabled)
                original_calls = list(case.calls)
                actions = args["actions_path"]
                edited = load_json(actions)
                edited["actions"][0]["reason"] = "Another reason for the same action."
                other = dict(load_json(actions), action_set_id="ANOTHER-SET")
                samples = {
                    "original": actions,
                    "copy": actions.with_name("copy.json"),
                    "whitespace": actions.with_name("whitespace.json"),
                    "edited": actions.with_name("edited.json"),
                    "other_id": actions.with_name("other.json"),
                }
                samples["copy"].write_bytes(actions.read_bytes())
                samples["whitespace"].write_bytes(actions.read_bytes() + b"\n")
                atomic_write_json(samples["edited"], edited)
                atomic_write_json(samples["other_id"], other)

                old_index = sentence_support.current_index_sha256(case.state)
                for refreshed in (False, True):
                    if refreshed:
                        case.fixture._refresh_support_fixture(case.state, case.repo, args["manifest_path"], path)
                        self.assertNotEqual(sentence_support.current_index_sha256(case.state), old_index)
                    review_policy(case, replay_enabled)
                    for variant, candidate in samples.items():
                        with self.subTest(refreshed=refreshed, variant=variant):
                            before = snapshot(case.fixture.root)
                            call = dict(args, actions_path=candidate)
                            with patch.object(sentence_support, "validate_sentence_support_preflight",
                                              wraps=sentence_support.validate_sentence_support_preflight) as preflight:
                                if variant in {"original", "copy"}:
                                    self.assertEqual(writer.apply_nightly(case.state, case.repo, **call), original)
                                else:
                                    with self.assertRaises(ValidationError):
                                        writer.apply_nightly(case.state, case.repo, **call)
                            # A different action set needs its own preflight. The stored one cannot admit it.
                            self.assertEqual(preflight.call_count, int(variant == "other_id"))
                            self.assertEqual(case.calls, original_calls)
                            self.assertEqual(snapshot(case.fixture.root), before)

    def test_a_commit_between_preflight_and_lock_wins_once(self):
        # Schedule a second caller at the lock boundary without sleeps or competing threads.
        real_lock = writer.exclusive_lock
        for enabled, duplicate in product((False, True), repeat=2):
            with self.subTest(enabled=enabled, duplicate=duplicate), batch(enabled, duplicate) as (case, args):
                winner = {}

                def commit_before_lock(path):
                    self.assertEqual(preflight.call_count, 1)
                    with patch.object(writer, "exclusive_lock", real_lock):
                        winner["receipt"] = writer.apply_nightly(case.state, case.repo, **args)
                    winner["files"] = snapshot(case.fixture.root)
                    winner["calls"] = list(case.calls)
                    return real_lock(path)

                with (patch.object(sentence_support, "validate_sentence_support_preflight",
                                   wraps=sentence_support.validate_sentence_support_preflight) as preflight,
                      patch.object(writer, "exclusive_lock", commit_before_lock)):
                    replay = writer.apply_nightly(case.state, case.repo, **args)
                self.assertEqual(replay, winner["receipt"])
                self.assertEqual(replay[1]["formal_write_count"], 0 if duplicate else 1)
                self.assertEqual(snapshot(case.fixture.root), winner["files"])
                self.assertEqual(case.calls, winner["calls"])

    def make_points(self, case):
        source = case.repo / "articles/fixture.md"
        source.parent.mkdir(exist_ok=True)
        source.write_text("Synthetic observation.\n", encoding="utf-8")
        expected, records, invalid, accepted = {}, [], [], []
        for protected, condition in product((False, True), ("current", "invalid", "accepted")):
            key = f"word:fixture-{int(protected)}-{condition}"
            episode = {"episode_id": f"event-{len(records)}", "study_date": "2026-08-27",
                       "source_id": "SYNTHETIC", "unit_id": "S01", "first_attempt": "marker-" + key,
                       "correction": "Check the context.", "later_observation": "No retest.",
                       "hint_dependence": "explanation", "evidence": [{"path": "articles/fixture.md",
                           "sha256": file_sha256(source), "locator": "lines/1-1"}]}
            records.append({"key": key, "aliases": [], "visibility": "protected" if protected else "answer_free",
                            "teaching_hint": "Look at the subject.", "episodes": [episode]})
            if condition != "current":
                invalid.append(key)
            if condition == "accepted":
                accepted.append(key)
            expected[key] = "withheld" if protected else ("invalidated" if condition == "invalid" else "answer_free")
        publish_personal_summaries(case.repo, case.state, {"schema_version": SCHEMA, "records": records},
                                   bootstrap_existing_formal=True)
        build_memory_projection(case.repo, case.state)
        routes = load_json(case.state / "personal-summary/current.json")["routes"]
        atomic_write_json(case.state / "memory/lifecycle.json", {
            "invalidated_summary_keys": invalid,
            "accepted_summary_hashes": {k: routes[key_hash(k)]["sha256"] for k in accepted},
        })
        return expected

    def test_protection_survives_invalidation_and_acceptance(self):
        with batch(False, False) as (case, args):
            _, receipt = writer.apply_nightly(case.state, case.repo, **args)
            expected = self.make_points(case)
            keys = list(expected)
            for selection in (["word:fixture-1-invalid"], keys, [*reversed(keys), keys[0]]):
                with self.subTest(selection=selection):
                    memory = {"status": "ready", "affected_keys": selection}
                    with patch.object(memory_lifecycle, "mark_formal_memory_pending", return_value=memory):
                        result = publication.complete_formal_closeout(case.repo, case.state, receipt)
                    local = result.get("local_quality", {})
                    self.assertEqual(local.get("status"), "VERIFIED_CURRENT")
                    self.assertNotIn("marker-", json.dumps(local))
                    points = local["native_teaching_readback"]["points"]
                    self.assertEqual({k: v["teaching_visibility"] for k, v in points.items()},
                                     {k: expected[k] for k in selection})
                    for key in points:
                        output = memory_query.query_memory_context(case.repo, case.state, keys=[key], view="teaching")
                        if expected[key] == "answer_free":
                            match, = output["matched"]
                            self.assertEqual(match["latest_observation"]["first_attempt"], "marker-" + key)
                        else:
                            self.assertFalse(output["matched"])
                            self.assertNotIn("marker-" + key, json.dumps(output))

    def test_failed_readback_withholds_verification_until_a_valid_retry(self):
        with batch(False, False) as (case, args):
            path, receipt = writer.apply_nightly(case.state, case.repo, **args)
            expected = self.make_points(case)
            memory = {"status": "ready", "affected_keys": list(expected)}
            original = memory_query.query_memory_context
            versions = formal_versions(case.repo)
            fixed = {p: file_sha256(p) for p in (path, Path(receipt["journal_path"]))}

            def close():
                with patch.object(memory_lifecycle, "mark_formal_memory_pending", return_value=memory):
                    return publication.complete_formal_closeout(case.repo, case.state, receipt).get("local_quality", {})

            self.assertEqual(close().get("status"), "VERIFIED_CURRENT")
            for fault in ("generation", "missing_observation", "protected_match", "read_error"):
                with self.subTest(fault=fault):
                    def faulty_query(*a, **kw):
                        output = original(*a, **kw)
                        key, = kw["keys"]
                        if fault == "generation":
                            output["generation"] = "another-generation"
                        elif fault == "missing_observation" and expected[key] == "answer_free":
                            output["matched"][0].pop("latest_observation")
                        elif fault == "protected_match" and expected[key] == "withheld":
                            output["matched"] = [{"key": key, "text": "unexpected-protected-text"}]
                        elif fault == "read_error":
                            raise OSError("synthetic read failure")
                        return output

                    with patch.object(memory_query, "query_memory_context", faulty_query):
                        pending = close()
                    self.assertEqual(pending["status"], "FORMAL_COMMITTED_CONTEXT_PENDING")
                    self.assertEqual(pending["pending_component"], "native_readback")
                    self.assertNotIn("native_teaching_readback", pending)
                    self.assertNotIn("unexpected-protected-text", json.dumps(pending))
                    self.assertEqual(close()["status"], "VERIFIED_CURRENT")
                    self.assertEqual(formal_versions(case.repo), versions)
                    self.assertEqual({p: file_sha256(p) for p in fixed}, fixed)
                    self.assertEqual(case.calls, [])

    def test_new_summary_requires_a_fresh_projection_before_local_verification(self):
        with batch(False, False) as (case, args):
            path, receipt = writer.apply_nightly(case.state, case.repo, **args)
            expected = self.make_points(case)
            memory = {"status": "ready", "affected_keys": list(expected)}
            before = snapshot(case.repo / "bank")
            receipt_hash = file_sha256(path)
            index = case.state / "personal-summary/current.json"
            key = "word:fixture-1-invalid"
            old = load_json(index)["routes"][key_hash(key)]["sha256"]
            revision = {"key": key, "base_summary_sha256": old, "teaching_hint": "Revised private cue."}
            publish_personal_summaries(case.repo, case.state, {"schema_version": SCHEMA, "records": [revision]},
                                       bootstrap_existing_formal=True)
            new = load_json(index)["routes"][key_hash(key)]["sha256"]
            self.assertNotEqual(old, new)
            with patch.object(memory_lifecycle, "mark_formal_memory_pending", return_value=memory):
                stale = publication.complete_formal_closeout(case.repo, case.state, receipt).get("local_quality", {})
                self.assertEqual(stale.get("status"), "FORMAL_COMMITTED_CONTEXT_PENDING")
                self.assertEqual(stale["pending_component"], "native_readback")
                self.assertNotIn("native_teaching_readback", stale)
                build_memory_projection(case.repo, case.state)
                restored = publication.complete_formal_closeout(case.repo, case.state, receipt)["local_quality"]
            self.assertEqual(restored["status"], "VERIFIED_CURRENT")
            point = restored["native_teaching_readback"]["points"][key]
            self.assertEqual((point["summary_sha256"], point["teaching_visibility"]), (new, "withheld"))
            self.assertNotIn(revision["teaching_hint"], json.dumps(restored))
            self.assertEqual(snapshot(case.repo / "bank"), before)
            self.assertEqual(file_sha256(path), receipt_hash)
