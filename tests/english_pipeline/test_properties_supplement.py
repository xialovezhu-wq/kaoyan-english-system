"""Supplement and source-identity properties over synthetic, local evidence."""

import os
import socket
import tempfile
import unittest
from itertools import combinations, product
from pathlib import Path
from unittest.mock import patch

from english_pipeline import web_review_gate
from english_pipeline.errors import ValidationError
from english_pipeline.memory_store import build_memory_projection, source_dependents
from english_pipeline.packages import create_conversation_package, package_records
from english_pipeline.personal_summary import SCHEMA, publish_personal_summaries
from english_pipeline.sentence_support import _CUE_FIELDS, _validate_proposal
from english_pipeline.util import atomic_write_json, file_sha256, load_json, sentence_sha256


def file_hashes(root):
    return {p: file_sha256(p) for p in root.rglob("*") if p.is_file()}


class SupplementProperties(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.repo / "intake"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.repo), "TMPDIR": str(self.repo)}, clear=True))
        self.enterContext(patch.object(tempfile, "tempdir", str(self.repo)))
        for owner, name in ((socket.socket, "connect"), (socket, "getaddrinfo")):
            self.enterContext(patch.object(owner, name, side_effect=AssertionError("offline fixture")))

    def sentence(self, sid, text):
        identity = dict(source_id="ARTICLE-A", source_hash="a" * 64, sentence_id=sid,
                        source_sentence=text, source_kind="article", answer_exposure="answer_free")
        _, package = create_conversation_package(self.state, {
            "idempotency_key": sid, "segment_key": sid, "thread_ref": "fixture-" + sid,
            "occurred_at": "2026-08-27T10:00:00+08:00", "source": identity,
            "conversation": [{"role": "user", "content": text}],
        })
        ref = {field: package[field] for field in ("package_id", "package_sha256")}
        return {**ref, "record_kind": "sentence", "source_identity": {
            **identity, "segment_type": "sentence", "segment_id": sid, "paragraph_id": None,
            "question_id": None, "knowledge_point_id": None, "sentence_sha256": sentence_sha256(text)},
            "evidence_refs": [dict(ref, kind="user_message", pointer="conversation.json#/messages/0")],
            "paragraph_context": dict(text=None, locator=None, evidence_ref_indexes=[]),
            "history_episodes": [], "teaching_cues": {k: [] for k in _CUE_FIELDS}, "vocabulary_candidates": []}

    def test_supplement_retains_each_unit_and_only_a_correction_replaces_one(self):
        records = [self.sentence("S01", "The claim remains uncertain."),
                   self.sentence("S02", "The evidence needs further review.")]
        ids = [r["package_id"] for r in records]
        manifest = dict(batch_id="fixture-batch", study_date="2026-08-27", web_review_id="fixture-review",
                        package_ids=ids, package_documents=package_records(self.state, "2026-08-27"))
        path = self.state / "nightly/2026-08-27/fixture.manifest.json"
        atomic_write_json(path, manifest)
        proposal = dict(schema_version="english_sentence_support_proposal_v1", proposal_id="fixture",
                        batch_id=manifest["batch_id"], batch_manifest_sha256=file_sha256(path),
                        action_set_id="set", expected_index_sha256=None, created_at="2026-08-27T02:00:00Z",
                        producer=dict(role="sol_nightly_reviewer", model="fixture", prompt_version="test"),
                        formal_write_count=0, background_processing="none")
        receipt = dict(action_set_id="set", package_dispositions=dict.fromkeys(ids, "completed"))
        stages = {"preflight": dict(expected_action_set_id="set", expected_completed_ids=set(ids)),
                  "receipt": dict(writer_receipt=receipt)}
        before = file_hashes(self.state / "packages")
        variants = ("forward", "reverse", "duplicate", "crossed", "wrong_kind")
        for original, relation, order, stage in product((0, 1), ("supplement", "correction", "legacy"), variants, stages):
            with self.subTest(original=original, relation=relation, order=order, stage=stage):
                other = 1 - original
                link = dict(original_package_id=ids[original], package_id=ids[other],
                            package_sha256=records[other]["package_sha256"])
                if relation != "legacy":
                    link["additional_unit"] = relation == "supplement"
                rows = [dict(r) for r in records]
                if relation != "supplement":
                    rows[original]["record_kind"] = "protected_sidecar"
                if order == "reverse":
                    rows.reverse()
                elif order == "duplicate":
                    rows.append(rows[original])
                elif order == "crossed":
                    rows[original]["evidence_refs"] = rows[other]["evidence_refs"]
                elif order == "wrong_kind":
                    rows[original]["record_kind"] = "protected_sidecar" if relation == "supplement" else "sentence"
                proposal_path = self.repo / "support.json"
                atomic_write_json(proposal_path, dict(proposal, records=rows))
                with patch.object(web_review_gate, "approval", return_value={"corrections": [link]}):
                    if order in {"duplicate", "crossed", "wrong_kind"}:
                        with self.assertRaises(ValidationError):
                            _validate_proposal(proposal_path, path, manifest, **stages[stage])
                        continue
                    _, checked = _validate_proposal(proposal_path, path, manifest, **stages[stage])
                expected = [(ids[i], sid, "sentence", "answer_free") for i, sid in enumerate(("S01", "S02"))]
                if relation != "supplement":
                    expected[original] = (*expected[original][:2], "protected_sidecar", "protected")
                self.assertEqual([(row["package_id"], row["source_identity"]["sentence_id"], row["record_kind"],
                                   row["source_identity"]["answer_exposure"]) for row in checked], expected)
        self.assertEqual(file_hashes(self.state / "packages"), before)

    def test_sibling_identity_changes_follow_only_their_conversation_edges(self):
        docs, references, edges, records = {}, {}, {}, []
        for package in "PQ":
            root = self.repo / "articles" / package
            docs[package] = {"source": root / "source.json", "conversation": root / "conversation.json"}
            atomic_write_json(docs[package]["source"], {"identity": {"source_id": package, "sentence_id": "S01"}})
            chat = docs[package]["conversation"]
            atomic_write_json(chat, {"messages": [{"role": "user", "content": package + str(i)} for i in range(2)]})
            for i in range(2):
                references[package, i] = dict(path=chat.relative_to(self.repo).as_posix(),
                                              sha256=file_sha256(chat), locator=f"/messages/{i}")
        for size in (1, 2, 3):
            for subset in combinations(references, size):
                key = f"word:point-{len(edges)}"
                edges[key] = {package for package, _ in subset}
                first, index = subset[0]
                episode = dict(episode_id=key, study_date="2026-08-27", first_attempt=first + str(index),
                               correction="Check the context.", later_observation="No retest.",
                               hint_dependence="not_observed", evidence=[references[r] for r in subset])
                records.append(dict(key=key, visibility="answer_free", teaching_hint="Review both sources.",
                                    episodes=[episode]))
        publish_personal_summaries(self.repo, self.state, {"schema_version": SCHEMA, "records": records},
                                   bootstrap_existing_formal=True)
        built = build_memory_projection(self.repo, self.state)
        self.assertEqual(built["counts"]["safe_point_count"], 14)
        projection = file_hashes(self.state / "memory")
        original = {p: p.read_bytes() for pair in docs.values() for p in pair.values()}
        for changed, members in product(("P", "Q", "PQ"), (("source",), ("conversation",), ("source", "conversation"))):
            with self.subTest(changed=changed, members=members):
                paths = [docs[package][m] for package in changed for m in members]
                try:
                    for p in paths:
                        updated = load_json(p)
                        if p.name == "source.json":
                            updated["identity"]["sentence_id"] = "S02"
                        else:
                            updated["messages"][0]["content"] = "Revised observation."
                        atomic_write_json(p, updated)
                    self.assertEqual({p for p, data in original.items() if p.read_bytes() != data}, set(paths))
                    expected = sorted(key for key, packages in edges.items() if packages.intersection(changed))
                    self.assertEqual(source_dependents(self.repo, self.state, paths), expected)
                finally:
                    for p in paths:
                        p.write_bytes(original[p])
        self.assertEqual(file_hashes(self.state / "memory"), projection)
