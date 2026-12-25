"""Synthetic rows for the booklet's manual audit and section transitions."""
from copy import deepcopy
import importlib.util
from itertools import product
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch


source = Path(__file__).resolve().parents[2] / "scripts/build_syllabus_vocabulary_reference.py"
spec = importlib.util.spec_from_file_location("_syllabus_anchors", source)
book = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {spec.name: book, "PIL": SimpleNamespace(Image=None)}):
    spec.loader.exec_module(book)


def row(page, column, y, word):
    return dict(pdf_page=page, column=column, y_ratio=y, raw=word, normalized=word,
                verification_status="ocr_consensus_dual_unreviewed", warnings=[])


def sample():
    rows = [row(5, "left", .25, "a/an"), row(5, "right", .26, "abuse")]
    for _, _, page, column, word, aliases, y in book.MANUAL_AUDIT_CASES + book.MANUAL_CORRECTION_CASES:
        rows.append(row(page, column, y, aliases[0] if aliases else word))
    for _, _, page, column, word, y, *_ in book.MANUAL_REJECT_CASES:
        rows.append(row(page, column, y, word))
    return rows


class ManualAnchorTests(unittest.TestCase):
    def test_historical_corrections_preserve_raw_rows_and_ignore_more_distant_aliases(self):
        for extras in ((), (.79,), (.79, .86)):
            rows = sample()
            target = next(r for r in rows if r["pdf_page"] == 88 and r["raw"] == "i")
            # A printed location is a hint, not a requirement for pixel-perfect equality.
            target["y_ratio"] = .096217
            rows[:0] = [row(88, "right", y, "i") for y in extras]
            raw = [r["raw"] for r in rows]
            tickets = book.apply_manual_audit(rows)
            self.assertEqual([r["raw"] for r in rows], raw)
            self.assertEqual((target["normalized"], target["manual_audit_id"]), ("zip", "AUDIT-P2-10"))
            self.assertEqual(sum(r["verification_status"] == "verified_manual_visual" for r in rows), 35)
            self.assertEqual(sum(t["sample_member"] and not t["correction_applied"] for t in tickets), 26)
            self.assertEqual(sum(t["correction_applied"] for t in tickets), 9)
            self.assertTrue(all("manual_review" not in r for r in rows[:len(extras)]))

    def test_absent_cross_section_and_equidistant_matches_do_not_promote_any_row(self):
        for choices in ([], [.78], [.78, .80], [.91, .80, .78], [.094, .098], [.098, .094, .83],
                        [.0958, .0962], [.096, .096]):
            with self.subTest(choices=choices):
                rows = [r for r in sample() if not (r["pdf_page"] == 88 and r["raw"] == "i")]
                rows += [row(88, "right", y, "i") for y in choices]
                rows += [row(88, "left", .096, "i"), row(89, "right", .096, "i")]
                before = deepcopy(rows)
                with self.assertRaises(RuntimeError):
                    book.apply_manual_audit(rows)
                self.assertEqual(rows, before)

    def test_section_order_is_checked_in_both_directions_on_each_mixed_page(self):
        for page, word, y in ((71, "z", .6), (71, "ankle", .03), (88, "zine", .8), (88, "capuchin", .02)):
            with self.subTest(page=page, word=word):
                rows = sample()
                target = next(r for r in rows if r["pdf_page"] == page and r["raw"] == word)
                target["y_ratio"] = y
                with self.assertRaises(RuntimeError):
                    book.apply_manual_audit(rows)
                self.assertNotIn("manual_audit_id", target)


def split_sample(rows):
    rows.sort(key=lambda item: (item["pdf_page"], item["column"], item["y_ratio"]))
    book.apply_manual_audit(rows)
    rejected = []
    rows, _ = book.apply_manual_rejects(rows, rejected)
    rows = book.filter_unresolved_single_characters(rows, rejected)
    rows = book.filter_layout_noise(rows, rejected)
    return rows, book.detect_boundaries(rows)


class SectionAnchorTests(unittest.TestCase):
    def test_same_words_on_earlier_pages_preserve_ordinary_rows_and_previous_ending(self):
        transitions = ((71, "abdomen", "ankle", "zoo", "part_1_true_exam"),
                       (88, "abdicate", "capuchin", "zip", "part_2_zero_frequency"))
        for (page, left, right, tail, previous), depth, copy_left, copy_right in product(
                transitions, (1, 2), (False, True), (False, True)):
            with self.subTest(page=page, depth=depth, left=copy_left, right=copy_right):
                ordinary = []
                for p in range(page - depth, page):
                    for lane, word, repeat in (("left", left, copy_left), ("right", right, copy_right)):
                        ordinary.append(row(p, lane, .18, "winter"))
                        if repeat:
                            ordinary.append(row(p, lane, .55, word))
                kept, boundaries = split_sample(sample() + ordinary)
                self.assertEqual([b.pdf_page for b in boundaries], [71, 88])
                ending = next(r for r in kept if r["pdf_page"] == page and r["normalized"] == tail)
                for item in [*ordinary, ending]:
                    self.assertIn(item, kept)
                    self.assertEqual(book.assign_section(item, boundaries), (previous, None))

    def test_verified_row_wins_over_an_earlier_copy_on_the_same_page(self):
        for page, word, tail in ((71, "ankle", "zoo"), (88, "capuchin", "zip")):
            with self.subTest(page=page):
                ordinary_tail = row(page, "right", .05, "year")
                kept, bounds = split_sample(sample() + [row(page, "right", .02, word), ordinary_tail])
                mark = next(b for b in bounds if b.pdf_page == page)
                self.assertEqual(mark.evidence["columns"]["right"]["previous"], tail)
                self.assertLess(ordinary_tail["y_ratio"], mark.split_by_column["right"])
                self.assertIn(ordinary_tail, kept)

    def test_other_page_cannot_replace_a_missing_or_uncertain_start(self):
        rows = [r for r in sample() if r["normalized"] != "abdomen"]
        rows.extend([row(70, "left", .55, "abdomen"), row(70, "right", .55, "ankle")])
        with self.assertRaises(RuntimeError):
            book.detect_boundaries(rows)
        rows.append(row(71, "left", .36, "abdomenn"))
        first, _ = book.detect_boundaries(rows)
        self.assertEqual((first.pdf_page, first.status), (71, "boundary_pending_review"))

    def test_title_and_footer_filters_and_uncertain_split_still_work(self):
        extra = [row(5, "left", .05, "title"), row(5, "left", .81, "able"),
                 row(5, "left", .92, "footer"), row(71, "right", .24, "heading")]
        kept, _ = split_sample(sample() + extra)
        self.assertEqual([r["raw"] for r in extra if r in kept], ["able"])
        left = row(71, "left", .36, "abdomen")
        for prior, expected in ((.30, "exact_anchor"), (.34, "anchor_gap_pending_review")):
            _, status, _ = book.column_split([row(71, "left", prior, "zone"), left], "abdomen")
            self.assertEqual(status, expected)
        _, status, _ = book.column_split([row(71, "left", .36, "abdomenn")], "abdomen")
        self.assertEqual(status, "anchor_gap_pending_review")
