"""Synthetic rows for the booklet's manual audit and section transitions."""
from copy import deepcopy
import importlib.util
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
