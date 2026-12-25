"""Generated visibility checks over a temporary article, receipts and teaching projection."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from itertools import product
from pathlib import Path
from unittest.mock import patch

from english_pipeline import concordance, reading_preparation, sentence_review, sentence_support, sentence_visuals, sources
from english_pipeline.util import atomic_write_bytes, canonical_bytes, file_sha256, object_sha256, sentence_sha256


TEXTS = {
    "S01": "Amber noticed the signal.",
    "S02": "Birch sent the signal.",
    "S03": "Cedar saw a signal and another signal.",
}
PACKAGES = {key: f"EN-PKG-20240101-{n:016X}" for n, key in enumerate((*TEXTS, "other"), 1)}
SOURCE = "SYNTHETIC-WINDOWS"
DAY = "2024-01-01"


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_bytes(value))


class SentenceScopeProperties(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name).resolve()
        self.state = self.repo / "intake"
        self.lifecycle = self.state / "memory/lifecycle.json"
        self.teaching = sentence_visuals.current_path(self.state)
        self.index = sentence_support.current_index_path(self.state)
        self.wrapper = self.repo / "articles/synthetic.md"
        self.canonical = self.repo / "raw/articles/exam-reading-corpus/2024/text-1.json"
        self.prepared = self.repo / reading_preparation.DEFAULT_OUTPUT / "articles" / (SOURCE + ".json")
        self.wrapper.parent.mkdir()
        self.wrapper.write_text("# EXAM-READING-2024-T1\n", encoding="utf-8")
        write(self.canonical, {
            "schema": "exam_reading_practice_safe_v1", "visibility": "practice_safe",
            "source_id": SOURCE, "reference_id": "EXAM-READING-2024-T1",
            "article_path": "articles/synthetic.md", "passage_paragraphs": list(TEXTS.values()), "questions": [],
        })
        binding = sources.resolve_article_source(self.repo, "articles/synthetic.md")
        self.source_hash = binding["source_hash"]
        write(self.prepared, reading_preparation._article_record(self.repo, binding))
        write(self.lifecycle, {"global_pending": False, "invalidated_episode_ids": []})
        self.make_support()

    def make_support(self):
        """Bind all three source units to distinct synthetic packages in one writer receipt."""
        writer_id = "EN-RECEIPT-" + "A" * 16
        batch = "EN-BATCH-20240101-" + "B" * 12
        packages = [PACKAGES[unit] for unit in TEXTS]
        self.writer = self.state / "receipts/nightly" / DAY / (writer_id + ".json")
        write(self.writer, {
            "receipt_id": writer_id, "mode": "apply", "status": "APPLIED",
            "package_ids": packages, "package_sha256s": list(map(object_sha256, packages)),
            "package_dispositions": dict.fromkeys(packages, "completed"),
        })
        writer_hash = file_sha256(self.writer)
        generation = self.state / "sentence-support/generations/synthetic"
        self.rows = {}
        self.pointers = {}
        for unit, text in TEXTS.items():
            identity = {
                "source_id": SOURCE, "source_hash": self.source_hash, "sentence_id": unit,
                "source_sentence": text, "sentence_sha256": sentence_sha256(text), "source_kind": "article",
                "answer_exposure": "answer_free", "segment_type": "sentence", "segment_id": unit,
            }
            package = PACKAGES[unit]
            refs = [{"kind": "source_text", "package_id": package, "package_sha256": object_sha256(package),
                     "pointer": "source.json#/identity/source_sentence", "resolved_node_sha256": object_sha256(text)}]
            record = {
                "schema_version": sentence_support.RECORD_SCHEMA_VERSION, "answer_safe": True,
                "support_key": sentence_support._support_key(identity), "source_identity": identity,
                "latest_episode": {"package_id": package, "package_sha256": object_sha256(package),
                                   "study_date": DAY, "writer_receipt_id": writer_id,
                                   "writer_receipt_sha256": writer_hash, "evidence_refs": refs},
            }
            review = None
            if unit == "S03":
                review = sentence_review.bind_review(text, {
                    "spans": [{"id": "s", "start": 0, "end": 5, "text": "Cedar", "role": "主语"},
                              {"id": "v", "start": 6, "end": 9, "text": "saw", "role": "谓语"}],
                    "arcs": [{"head": "s", "dependent": "v", "relation": "主谓"}],
                    "evidence_ref_indexes": [0],
                }, refs)
                record["display_review"] = review
            path, digest, _ = sentence_support._write_content_object(self.state / "sentence-support/records", record)
            entry = {"support_key": record["support_key"], "source_identity": identity,
                     "record_path": path.relative_to(self.state).as_posix(), "record_sha256": digest}
            pointer = {"schema_version": "english_sentence_support_sentence_pointer_v1", "entry": entry,
                       "source_id": SOURCE, "sentence_id": unit,
                       "lookup_sha256": sentence_support._lookup_token(SOURCE, unit)}
            self.pointers[unit] = sentence_support._sentence_pointer_path(generation, SOURCE, unit)
            write(self.pointers[unit], {**pointer, "pointer_payload_sha256": object_sha256(pointer)})
            basis = sentence_visuals._record_basis(self.repo, self.state, entry, record, review, {}, {})
            self.rows[unit] = {**basis, "reviewed_occurrences": [], "visual_status": "missing_review"}
            if review:
                visual, html_hash = sentence_visuals._publish_visual(self.state, basis, review)
                self.rows[unit].update(visual_status="ready", visual=visual, html_sha256=html_hash)
        write(self.index, {
            "schema_version": sentence_support.INDEX_SCHEMA_VERSION, "status": "READY",
            "source_count": 1, "entry_count": len(TEXTS), "generation_id": generation.name,
            "generation_path": generation.relative_to(self.state).as_posix(),
            "generation_tree_sha256": sentence_support._generation_tree_hash(generation),
            "last_refresh": {"study_date": DAY, "batch_id": batch, "writer_receipt_sha256": writer_hash},
        })
        self.receipt = sentence_support.support_receipt_path(self.state, DAY, batch)
        receipt = {"schema_version": sentence_support.RECEIPT_SCHEMA_VERSION, "status": "PASS",
                   "batch_id": batch, "writer_receipt_id": writer_id, "index_snapshot_sha256": file_sha256(self.index)}
        write(self.receipt, {**receipt, "receipt_id": "EN-SUPPORT-" + object_sha256(receipt)[:16].upper()})

    def add_teaching(self):
        """Create an isolated indexed fixture. No teaching index is required for plain source fallback."""
        manifest = {"schema_version": sentence_visuals.MANIFEST, "generation": "c" * 64,
                    "generator": sentence_visuals._schema_basis(), "support_index_sha256": file_sha256(self.index)}
        database = sentence_visuals._generation_path(self.state, manifest)
        database.parent.mkdir(parents=True)
        with closing(sqlite3.connect(database)) as db:
            concordance.create_index(db)
            for unit, row in self.rows.items():
                concordance.put_sentence(db, unit, row, concordance.indexed_words(TEXTS[unit]))
            db.commit()
        manifest["database_identity"] = sentence_visuals._stat(database)
        write(self.teaching, {**manifest, "manifest_sha256": object_sha256(manifest)})

    def single(self, unit="S01", **kwargs):
        return sentence_visuals.query_sentence(self.repo, self.state, SOURCE, unit, **kwargs)

    def matches(self):
        result = concordance.query(self.repo, self.state, "signal", current=(SOURCE, "S02"), limit=4)
        self.assertIsInstance(result.get("occurrences"), list)
        return result

    def assert_scope(self, result, visible):
        self.assertEqual((result["formal_write_count"], result["model_requests"]), (0, 0))
        encoded = json.dumps(result, ensure_ascii=False)
        for unit, text in TEXTS.items():
            if unit not in visible:
                self.assertNotIn(text.split()[0], encoded)
                self.assertNotIn(PACKAGES[unit], encoded)
        if not visible:
            self.assertFalse(set(result) & {"visual", "evidence_bundle", "source_locator", "original_sentence"})
        if "occurrences" in result:
            rows = result["occurrences"]
            self.assertCountEqual([item["sentence_id"] for item in rows], visible)
            for row in rows:
                self.assertEqual(row["original_sentence"], TEXTS[row["sentence_id"]])
            if "S02" in visible:
                self.assertEqual(rows[0]["sentence_id"], "S02")
        elif visible:
            unit, = visible
            self.assertEqual((result["sentence_id"], result["original_sentence"]), (unit, TEXTS[unit]))
            has_visual = unit == "S03" and self.teaching.is_file()
            self.assertEqual(result["status"], "ready" if has_visual else "text_fallback")
            self.assertEqual("visual" in result, has_visual)
            if has_visual:
                self.assertEqual(result["visual"]["original_sentence"], TEXTS[unit])
            if "evidence_bundle" in result:
                self.assertEqual(result["evidence_bundle"]["original_sentence"], TEXTS[unit])
        else:
            self.assertIn(result["status"], ("pending", "missing"))

    def test_all_withdrawal_subsets_with_and_without_a_teaching_index(self):
        cases = 0
        for indexed in (False, True):
            if indexed:
                self.add_teaching()
            for pending, mask in product((False, True), range(16)):
                withdrawn = {unit for bit, unit in enumerate(PACKAGES) if mask & (1 << bit)}
                cases += 1
                with self.subTest(indexed=indexed, pending=pending, mask=mask):
                    write(self.lifecycle, {"global_pending": pending, "invalidated_episode_ids": [
                        PACKAGES[unit] + ":episode" for unit in sorted(withdrawn)
                    ]})
                    allowed = set() if pending else set(TEXTS) - withdrawn
                    for unit in TEXTS:
                        result = self.single(unit, include_evidence=True)
                        self.assert_scope(result, allowed & {unit})
                        self.assertEqual("evidence_bundle" in result, unit in allowed)
                        if unit not in allowed:
                            self.assertEqual(result["status"], "pending")
                            self.assertEqual(result["freshness"], "unresolved" if pending else "stale")
                    kwic = self.matches()
                    self.assert_scope(kwic, allowed if indexed else set())
                    if indexed:
                        self.assertEqual(kwic["status"], "ready" if len(allowed) >= 2 else "insufficient")
                        self.assertEqual(kwic["screened_unavailable"], len(TEXTS) - len(allowed))
                        self.assertEqual(kwic["screened_unresolved"], len(TEXTS) if pending else 0)
                        self.assertEqual(kwic["screened_stale"], 0 if pending else len(TEXTS) - len(allowed))
                    else:
                        self.assertEqual(kwic["status"], "pending")
        self.assertEqual(cases, 64)

    def test_exact_source_and_sentence_versions(self):
        cases = 0
        for indexed in (False, True):
            if indexed:
                self.add_teaching()
            for unit, source, sentence in product(TEXTS, ("none", "current", "old"), ("none", "current", "old")):
                cases += 1
                with self.subTest(indexed=indexed, unit=unit, source=source, sentence=sentence):
                    hashes = {"none": None, "current": self.source_hash, "old": object_sha256("another article")}
                    sentences = {"none": None, "current": sentence_sha256(TEXTS[unit]),
                                 "old": sentence_sha256(TEXTS[unit] + " Later.")}
                    result = self.single(unit, source_hash=hashes[source], sentence_hash=sentences[sentence])
                    self.assert_scope(result, set() if "old" in (source, sentence) else {unit})
        self.assertEqual(cases, 54)

    def test_unavailable_or_unverifiable_inputs(self):
        common = {"article": self.canonical, "wrapper": self.wrapper, "preparation": self.prepared,
                  "writer": self.writer, "index": self.index, "receipt": self.receipt}
        specific = {"pointer": self.pointers["S01"], "record": self.state / self.rows["S01"]["support_record_path"]}
        cases = 0
        for indexed in (False, True):
            if indexed:
                self.add_teaching()
            for (name, path), mode in product((common | specific).items(), ("absent", "corrupt")):
                cases += 1
                with self.subTest(indexed=indexed, name=name, mode=mode):
                    saved = path.rename(path.with_suffix(".original"))
                    try:
                        if mode == "corrupt":
                            path.write_bytes(b"{")
                        expected = {"S02", "S03"} if name in specific else set()
                        for unit in TEXTS:
                            self.assert_scope(self.single(unit, include_evidence=True), expected & {unit})
                        if indexed:
                            self.assert_scope(self.matches(), expected)
                    finally:
                        saved.replace(path)
        self.assertEqual(cases, 32)

    def test_present_but_unverifiable_generation_is_not_a_missing_visual(self):
        self.add_teaching()
        manifest = json.loads(self.teaching.read_bytes())
        for fault in ("corrupt", "obsolete"):
            with self.subTest(fault=fault):
                if fault == "corrupt":
                    self.teaching.write_bytes(b"{")
                else:
                    # Internally consistent metadata, produced by a different renderer.
                    manifest.pop("manifest_sha256")
                    manifest["generator"]["renderer_version"] = "older-renderer"
                    write(self.teaching, {**manifest, "manifest_sha256": object_sha256(manifest)})
                for unit in TEXTS:
                    self.assert_scope(self.single(unit, include_evidence=True), set())
                self.assert_scope(self.matches(), set())

    def test_changes_before_dependency_validation(self):
        # Change exactly one on-disk input after screening. Keep the real validation call.
        unrelated = self.repo / "unrelated.txt"
        unrelated.write_bytes(b"control")
        changes = {
            "withdrawal": (self.lifecycle, canonical_bytes({"invalidated_episode_ids": [
                PACKAGES["S01"] + ":x", PACKAGES["S03"] + ":y",
            ]})),
            "pending": (self.lifecycle, canonical_bytes({"global_pending": True})),
            "article": (self.canonical, b"{}"),
            "wrapper": (self.wrapper, b"# EXAM-READING-2025-T1"),
            "writer": (self.writer, b"{}"),
            "index": (self.index, b"{}"),
            "unrelated": (unrelated, b"changed"),
        }
        validate = sentence_visuals.watched_inputs
        cases = 0
        for indexed in (False, True):
            readers = {"plain": self.single, "evidence": lambda: self.single(include_evidence=True)}
            if indexed:
                self.add_teaching()
                changes["generation"] = (self.teaching, b"{}")
                readers["visual"] = lambda: self.single("S03", include_evidence=True)
                readers["concordance"] = self.matches
            for (name, (path, replacement)), (reader, run) in product(changes.items(), readers.items()):
                cases += 1
                with self.subTest(indexed=indexed, name=name, reader=reader):
                    original = path.read_bytes()
                    clean = run()
                    target = "S03" if reader == "visual" else "S01"
                    self.assert_scope(clean, set(TEXTS) if reader == "concordance" else {target})

                    def change_then_validate(checked):
                        atomic_write_bytes(path, replacement)
                        return validate(checked)

                    try:
                        with patch.object(sentence_visuals, "watched_inputs", side_effect=change_then_validate):
                            observed = run()
                        self.assertEqual(path.read_bytes(), replacement)
                        if name == "unrelated":
                            self.assertEqual(observed, clean)
                        else:
                            self.assert_scope(observed, set())
                            self.assertEqual(observed["status"], "pending")
                    finally:
                        path.write_bytes(original)
        self.assertEqual(cases, 46)
