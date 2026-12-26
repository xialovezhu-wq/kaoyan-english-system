"""Synthetic headword groups. No OCR, booklet files or review actions."""
from copy import deepcopy
from itertools import product
import unittest

from english_pipeline.syllabus_index import SOURCE_ID, SyllabusIndexError, build_unique
from scripts import build_writing_vocabulary_relationship_graph as graph
from scripts import select_bbdc_foundation as selector


VERIFIED = "verified_manual_visual"
STATUS = {"V": VERIFIED, "C": "ocr_consensus_dual_unreviewed", "P": "triple_ocr_no_majority_pending_review"}


def occurrence(identifier, word, grade, section):
    return dict(entry_id=identifier, normalized=word, section=section, source_id=SOURCE_ID,
                verification_status=STATUS[grade], pdf_page=7, column="left")


def group(grades):
    entries = [occurrence(f"row-{i}", "orbit", grade, section)
               for i, (grade, section) in enumerate(zip(grades, ("one", "two", "one", "three")))]
    entries.insert(1, occurrence("foreign", "cross", "V", "one"))
    unique = build_unique(entries)
    for line, item in enumerate(unique, 3):
        item["_line_no"] = line
    return entries, unique


class SyllabusIndexProperties(unittest.TestCase):
    def test_rollup_and_first_verified_occurrence_are_different_decisions(self):
        checked = 0
        for length in range(1, 5):
            for grades in product("VCP", repeat=length):
                with self.subTest(grades=grades):
                    entries, unique = group(grades)
                    before = deepcopy((entries, unique))
                    ids = [f"row-{i}" for i in range(length)]
                    preferred = ids[grades.index("V")] if "V" in grades else ids[0]
                    expected = {"V": VERIFIED, "C": "ocr_consensus_unreviewed", "P": "pending_review_only"}
                    status = expected[grades[0]] if len(set(grades)) == 1 else "mixed_with_pending_review"
                    self.assertEqual(unique[1], dict(normalized="orbit", entry_ids=ids, occurrence_count=length,
                                                    canonical_entry_id=preferred, verification_status=status,
                                                    sections=["one", "two", "three"][:1 + (length >= 2) + (length == 4)],
                                                    _line_no=4))
                    # Unique rows can arrive in a different order. Preserve physical source lines.
                    node, ref = next(iter(graph.syllabus_nodes({"source_id": SOURCE_ID}, entries, unique[::-1])))
                    self.assertEqual((node["node_id"], node["status"]), (preferred, status))
                    self.assertEqual(node["automatic_use_allowed"], grades.count("V") == length)
                    self.assertTrue(ref.endswith("#L4"))
                    by_word, _, verified = selector.syllabus_indexes(unique, entries)
                    selected, gaps, _ = selector.select_syllabus("orbit", [], [], by_word, verified, 1)
                    self.assertEqual([r["ref"] for r in selected], [preferred] if "V" in grades else [])
                    self.assertEqual([r["item"] for r in gaps], [] if "V" in grades else ["orbit"])
                    self.assertEqual((entries, unique), before)
                    checked += 1
        self.assertEqual(checked, 120)

    def test_derived_changes_cannot_reassign_evidence_or_upgrade_an_ocr_candidate(self):
        entries, unique = group("CC")
        changes = [
            ("verification_status", VERIFIED), ("canonical_entry_id", "foreign"),
            ("entry_ids", ["foreign", "row-1"]), ("occurrence_count", 3),
            ("sections", ["other"]), ("normalized", "unrelated"),
            ("normalized", "cross"), ("entry_ids", ["row-1", "row-0"]),
            ("entry_ids", ["row-0", "row-0"]), ("occurrence_count", 2.0),
            ("canonical_entry_id", "row-1"), ("sections", ["two", "one"]),
        ]
        for field, value in changes:
            with self.subTest(field=field, value=value):
                altered = [unique[0], {**unique[1], field: value}]
                self.assert_rejected(entries, altered)
        self.assert_rejected(entries, [{**unique[0], "occurrence_count": True}, unique[1]])
        self.assert_rejected(entries, unique[:-1])
        self.assert_rejected(entries + [entries[0]], unique)
        for field, value in (("source_id", "another-booklet"), ("verification_status", "verified_other")):
            self.assert_rejected([{**entries[0], field: value}, *entries[1:]], unique)

    def assert_rejected(self, entries, unique):
        with self.assertRaises(SyllabusIndexError):
            selector.syllabus_indexes(unique, entries)
        with self.assertRaises(graph.GraphError):
            list(graph.syllabus_nodes({"source_id": SOURCE_ID}, entries, unique))

    def test_selection_checks_the_proof_again_at_each_lookup(self):
        entries, unique = group("CV")
        lookup, _, proof = selector.syllabus_indexes(unique, entries)
        for changed in (proof["cross"], {**proof["orbit"], "source_id": "other"},
                        {**proof["orbit"], "entry_id": "row-0"}, {**proof["orbit"], "verification_status": STATUS["C"]}):
            for target, writing, old in (("orbit", [], []), ("", [{"item": "orbit"}], []),
                                         ("", [], [{"item_norm": "orbit"}])):
                with self.subTest(changed=changed, target=target, writing=writing, old=old):
                    with self.assertRaises(SyllabusIndexError):
                        selector.select_syllabus(target, writing, old, lookup, {"orbit": changed}, 1)
        for changed in ({"occurrence_count": 1}, {"verification_status": "pending_review_only"}):
            stale = {**lookup, "orbit": {**lookup["orbit"], **changed}}
            with self.assertRaises(SyllabusIndexError):
                selector.select_syllabus("orbit", [], [], stale, proof, 1)
