"""Syllabus references must follow the current build root and physical JSONL lines."""
from contextlib import ExitStack
from itertools import islice, product
import json
from pathlib import Path
from string import ascii_lowercase
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import build_writing_vocabulary_relationship_graph as graph


def write_inputs():
    def rows(path, records):
        path.write_text(graph.jsonl_text(records), encoding="utf-8")

    source = "SRC-SYLLABUS-VOCABULARY-BOOKLET-001"
    graph.WRITING_MANIFEST.write_text(json.dumps(dict(sources=[
        dict(source_id=f"W{i}", title=f"Writing {i}") for i in range(6)])), encoding="utf-8")
    graph.SYLLABUS_MANIFEST.write_text(json.dumps(dict(source_id=source)), encoding="utf-8")
    rows(graph.WRITING_CANDIDATES, (dict(candidate_id=f"E{i}", source_id="W0") for i in range(1513)))
    rows(graph.TOPIC_CANDIDATES, (dict(topic_candidate_id=f"T{i}", source_id="W1") for i in range(453)))
    rows(graph.APPROVED_PATTERNS, (
        dict(approved_id=f"P{i}", source_id="W0", category="test", status="approved", language_status="reviewed",
             source_candidate_ids=[f"E{i}"] + ([f"E{i + 25}"] if i < 8 else [])) for i in range(25)))
    rows(graph.APPROVED_VOCABULARY, (
        dict(approved_id=f"V{i}", source_id="W1", source_candidate_id=f"T{i}", theme="sample", form="word",
             status="approved", language_status="reviewed") for i in range(46)))
    for path, fields in ((graph.MASTER_BANK, graph.MASTER_FIELDS), (graph.MASTERED_ITEMS, graph.MASTERED_FIELDS)):
        path.write_text(",".join(fields) + "\n", encoding="utf-8")
    graph.SENTENCE_PATTERNS.write_text("", encoding="utf-8")

    words = ["".join(chars) for chars in islice(product(ascii_lowercase, repeat=3), 5742)]
    rows(graph.SYLLABUS_ENTRIES, (
        dict(entry_id=f"S{i}", normalized=words[i % 5742], source_id=source, section="part_1_true_exam",
             pdf_page=5, column="left", verification_status="ocr_consensus_dual_unreviewed") for i in range(5746)))
    records = [dict(canonical_entry_id=f"S{i}", normalized=word, entry_ids=[f"S{j}" for j in range(i, 5746, 5742)],
                    occurrence_count=2 if i < 4 else 1, sections=["part_1_true_exam"],
                    verification_status="ocr_consensus_unreviewed") for i, word in enumerate(words)]
    text = "\n" + graph.jsonl_text(records).replace("\n", "\n \t\n", 1)
    graph.SYLLABUS_UNIQUE.write_text(text, encoding="utf-8")
    return records


class GraphPathTests(unittest.TestCase):
    def test_same_files_under_two_build_roots_and_missing_first_occurrence(self):
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            base = Path(tmp) / "book"
            base.mkdir()
            paths = {key: base / (key.lower() + value.suffix) for key, value in vars(graph).items()
                     if isinstance(value, Path) and value in (*graph.GRAPH_INPUTS, graph.REVIEW_LEDGER)}
            stack.enter_context(patch.multiple(graph, **paths))
            records = write_inputs()
            for root, prefix in ((Path(tmp), "book/"), (base, "")):
                with self.subTest(root=root), patch.object(graph, "ROOT", root):
                    nodes, edges, _, _ = graph.build_graph()
                    refs = {row["node_id"]: row["source_ref"] for row in nodes if row["node_type"] == "syllabus_headword"}
                    origins = {row["from_id"]: row["source_ref"] for row in edges
                               if row["relation_type"] == "DERIVED_FROM_SOURCE" and row["from_id"] in refs}
                    self.assertEqual(len(refs), 5742)
                    for i in range(5742):
                        line = 2 if i == 0 else i + 3
                        loc = f"{prefix}{graph.SYLLABUS_UNIQUE.name}#L{line}"
                        entry = f"{prefix}{graph.SYLLABUS_ENTRIES.name}#S{i}"
                        self.assertEqual(refs[f"S{i}"], sorted([loc, entry]))
                        self.assertEqual(origins[f"S{i}"], [loc])

            # A missing canonical occurrence precedes any path error on the first row.
            outside = Path(tmp) / "outside.jsonl"
            records[0]["canonical_entry_id"] = "absent"
            outside.write_text(graph.jsonl_text(records), encoding="utf-8")
            with patch.multiple(graph, ROOT=base, SYLLABUS_UNIQUE=outside), self.assertRaises(graph.GraphError):
                graph.build_graph()
