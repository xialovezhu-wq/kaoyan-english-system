"""Freshness during occurrence assembly, proof selection and final file verification."""
import json
import os
import unittest
from contextlib import contextmanager
from itertools import product
from pathlib import Path
from unittest.mock import patch

from english_pipeline import concordance, sentence_support, sentence_visuals as visuals
from english_pipeline.util import atomic_write_json, file_sha256
from tests.english_pipeline import test_concordance_lifecycle as fixtures


class FreshnessProperties(unittest.TestCase):
    def setUp(self):
        # Reuse the original three-row SQLite fixture, without inheriting its tests.
        self.f = fixtures.ConcordanceLifecycleTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.state = self.f.state.resolve()
        self.lifecycle = self.f.lifecycle.resolve()

    def assert_withheld(self, result):
        self.assertEqual(result["status"], "pending")
        self.assertFalse(result.get("occurrences"))
        self.assertFalse({"original_sentence", "visual", "source_locator", "evidence_bundle",
                          "reading_cue", "translation"} & result.keys())
        payload = json.dumps(result)
        for marker in ("A signal in sample", "synthetic-review-detail", "synthetic-visual-detail"):
            self.assertNotIn(marker, payload)
        self.assertEqual((result["formal_write_count"], result["model_requests"]), (0, 0))

    def test_withdrawal_between_occurrences_despite_restored_file_metadata(self):
        # A pinned current sentence also appears in the regular postings. Change
        # bytes after an earlier match, including just before the repeated match.
        occurrence = concordance.occurrence
        stat = visuals._stat
        cases = 0
        for current, position, withdrawn in product((2, 3), (2, 3, 4), range(4)):
            cases += 1
            with self.subTest(current=current, position=position, withdrawn=withdrawn):
                self.f.withdraw(0)
                pinned = (f"source-{current}", f"S{current}")

                def run():
                    return concordance.query(self.f.repo, self.state, "signal", current=pinned, limit=4)

                clean = run()
                ids = {r["sentence_id"]: r["occurrence_id"] for r in clean["occurrences"]}
                self.assertEqual(set(ids), {"S1", "S2", "S3"})
                self.assertEqual(len(set(ids.values())), 3)
                before = self.lifecycle.stat()
                old_bytes = self.lifecycle.read_bytes()
                snapshot = stat(self.lifecycle)
                observed = []

                def interleave(row, start, terms):
                    observed.append(row["sentence_id"])
                    if len(observed) == position:
                        self.f.withdraw(withdrawn)
                        os.utime(self.lifecycle, ns=(before.st_atime_ns, before.st_mtime_ns))
                    return occurrence(row, start, terms)

                def coarse_time(path):
                    values = stat(path)
                    if path == self.lifecycle:
                        # Only the change-time clock is simulated. The inode, size
                        # and restored modification time are real filesystem data.
                        values[-1] = snapshot[-1]
                    return values

                with patch.object(concordance, "occurrence", interleave), patch.object(visuals, "_stat", coarse_time):
                    result = run()
                self.assertGreaterEqual(len(observed), position)
                self.assertEqual(observed[0], pinned[1])
                after = self.lifecycle.stat()
                self.assertEqual((before.st_ino, before.st_size, before.st_mtime_ns),
                                 (after.st_ino, after.st_size, after.st_mtime_ns))
                self.assertEqual(old_bytes != self.lifecycle.read_bytes(), bool(withdrawn))
                if withdrawn:
                    self.assert_withheld(result)
                    self.assertEqual(result["occurrences"], [])
                else:
                    self.assertEqual(result, clean)
                expected = {key: value for key, value in ids.items() if key != f"S{withdrawn}"}
                reread = run()
                self.assertCountEqual([(r["sentence_id"], r["occurrence_id"]) for r in reread["occurrences"]],
                                      expected.items())
        self.assertEqual(cases, 24)

    def test_noncurrent_proofs_withhold_source_and_reviewed_material(self):
        # The candidate identity stays fixed. Generate an outdated record version
        # or a transient source read failure, then exercise real review file checks.
        cases = 0
        for fault, display in product(("none", "candidate-stale", "candidate-unresolved",
                                       "review-stale", "review-unresolved"),
                                      ("plain", "reviewed", "visual", "missing-asset")):
            cases += 1
            with self.subTest(fault=fault, display=display):
                with self.projection(fault, display) as proofs:
                    result = self.f.query_sentence()
                if fault != "none":
                    expected_layer, expected_state = fault.split("-")
                    self.assertEqual(proofs[-1][0], expected_layer)
                    self.assertEqual(proofs[-1][1]["freshness"], expected_state)
                    self.assert_withheld(result)
                    self.assertEqual(result["freshness"], expected_state)
                    self.assertEqual(result["reason"], proofs[-1][1]["reason"])
                    continue
                self.assertEqual([p["freshness"] for _, p in proofs], ["current", "current"])
                self.assertEqual(result["original_sentence"], "A signal in sample 1.")
                self.assertEqual(result["status"], "ready" if display == "visual" else "text_fallback")
                self.assertEqual(result.get("reading_cue"),
                                 "synthetic-review-detail" if display == "reviewed" else None)
                self.assertEqual(result.get("visual"),
                                 {"reading_cue": "synthetic-visual-detail"} if display == "visual" else None)
        self.assertEqual(cases, 20)

    @contextmanager
    def projection(self, fault, display):
        entry = self.f.entry.return_value
        record_hash = entry[0]["record_sha256"]
        review = visuals._legacy_review_path(self.state, record_hash)
        review.parent.mkdir(parents=True, exist_ok=True)
        review.write_text('{"revision":1}', encoding="utf-8")
        dependency = {"path": review.relative_to(self.state).as_posix(), "sha256": file_sha256(review)}
        if fault == "review-stale":
            review.write_text('{"revision":2}', encoding="utf-8")
        elif fault == "review-unresolved":
            review.replace(review.with_suffix(".away"))

        def open_index(state, manifest):
            db = self.f.open_index(state, manifest)
            row = json.loads(db.execute("SELECT data FROM sentences WHERE sentence_id='S1'").fetchone()[0])
            row["review_dependency"] = dependency
            if fault == "candidate-stale":
                row["support_record_sha256"] = "c" * 64
            if display == "reviewed":
                row.update(visual_status="reviewed_text", reading_text={"reading_cue": "synthetic-review-detail"})
            elif display in ("visual", "missing-asset"):
                asset = self.state / "synthetic.html"
                asset.write_bytes(b"<p>synthetic-visual-detail</p>")
                digest = file_sha256(asset)
                target = visuals._asset_path(self.state, digest)
                target.parent.mkdir(parents=True, exist_ok=True)
                asset.replace(target)
                if display == "missing-asset":
                    target.replace(asset)
                row.update(visual_status="ready", html_sha256=digest, visual={"reading_cue": "synthetic-visual-detail"})
            db.execute("UPDATE sentences SET data=? WHERE sentence_id='S1'", (json.dumps(row),))
            return db

        proofs = []

        def observe(label, verify):
            def wrapped(*args, **kwargs):
                proof = verify(*args, **kwargs)
                proofs.append((label, proof.copy()))
                return proof
            return wrapped

        entries = [entry, OSError("fixture unavailable") if fault == "candidate-unresolved" else entry]
        with patch.object(visuals, "_read_entry", side_effect=entries), \
                patch.object(visuals, "open_generation", side_effect=open_index), \
                patch.object(visuals, "candidate_freshness", observe("candidate", visuals.candidate_freshness)), \
                patch.object(visuals, "review_freshness", observe("review", visuals.review_freshness)):
            yield proofs

    def test_swaps_at_the_end_of_each_digest(self):
        # The existing regression covers the instant of open. Exercise the
        # remaining boundaries, keeping both the original file and hasher real.
        pointer = visuals.current_path(self.state)
        index = sentence_support.current_index_path(self.state)
        unrelated = self.state / "unrelated.json"
        cases = 0
        for digest_path, owner in ((self.lifecycle, visuals), (index, sentence_support)):
            for target, phase, read in product((digest_path, pointer, unrelated),
                                               ("read", "before-close", "after-close", "after-hash"),
                                               (self.f.query, self.f.query_sentence)):
                cases += 1
                with self.subTest(digest=digest_path.name, target=target.name, phase=phase, reader=read.__name__):
                    self.f.withdraw(0)
                    atomic_write_json(index, {"version": 1})
                    manifest = {"generation": "a" * 64, "support_index_sha256": file_sha256(index)}
                    atomic_write_json(pointer, manifest)
                    atomic_write_json(unrelated, {"version": 1})
                    swaps = []

                    def swap():
                        previous = target.stat().st_ino
                        if target == self.lifecycle:
                            data = {"invalidated_episode_ids": [fixtures.package(1) + ":episode"]}
                        elif target == pointer:
                            data = {**manifest, "generation": "c" * 64}
                        else:
                            data = {"version": 2}
                        atomic_write_json(target, data)
                        self.assertNotEqual(previous, target.stat().st_ino)
                        swaps.append(target)

                    with patch.object(visuals, "load_current", return_value=manifest):
                        clean = read()
                        self.assertTrue(clean.get("occurrences") or clean.get("original_sentence"))
                        with interrupt_final_digest(owner, digest_path, phase, swap):
                            result = read()
                    self.assertEqual(swaps, [target])
                    if target == unrelated:
                        self.assertEqual(result, clean)
                    else:
                        self.assert_withheld(result)
        self.assertEqual(cases, 48)


@contextmanager
def interrupt_final_digest(owner, watched, phase, swap):
    """Schedule one independent file update without replacing any calculated digest."""
    original_open = Path.open
    digest = owner.file_sha256
    visits = 0

    @contextmanager
    def around_read(handle):
        with handle:
            original_read = handle.read

            def read(size):
                chunk = original_read(size)
                if chunk and phase == "read":
                    swap()
                return chunk

            with patch.object(handle, "read", read):
                yield handle
            if phase == "before-close":
                swap()
        if phase == "after-close":
            swap()

    def observe_open(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        return around_read(handle) if path == watched else handle

    def observe_digest(path):
        nonlocal visits
        if path != watched:
            return digest(path)
        visits += 1
        if visits != 2:
            return digest(path)
        with patch.object(Path, "open", observe_open):
            result = digest(path)
        if phase == "after-hash":
            swap()
        return result

    with patch.object(owner, "file_sha256", observe_digest):
        yield
