"""Source-bound, non-publishing Reading A comparisons on an invented 68-text index."""
from contextlib import closing, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import sqlite3
import sys
import unittest
from unittest.mock import patch

from english_pipeline import writing_common as common, writing_templates as templates
from english_pipeline.errors import ValidationError
from tests.english_pipeline import test_reading_counts
from tests.english_pipeline.test_properties_formal_receipts import snapshot


def uid(year, article):
    return f"{year}-I:p-section2-part-a-{article}-1"


class CandidateEvidenceTests(unittest.TestCase):
    def setUp(self):
        fixture = test_reading_counts.ReadingEvidenceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.repo, self.path = fixture.repo, fixture.path
        self.db = self.enterContext(closing(sqlite3.connect(self.path, isolation_level=None)))
        self.db.execute("UPDATE units SET surface_text='sample', lemma_text='sample', text='Sample.'")
        for year, article, surface in (
            (2010, 1, "change course | change course | change courses | bank"),
            (2010, 2, "change course | bank | bank"), (2010, 3, "bank"),
            (2010, 4, "clean air | air quality | good weather"), (2011, 1, "clean air | clean air"),
        ):
            self.db.execute("UPDATE units SET surface_text=?, lemma_text=?, text=? WHERE id=?",
                            (surface, surface.replace("courses", "course"), surface.replace(" | ", ". ").capitalize()+".",
                             uid(year, article)))
        bank = self.repo / "intake" / templates.BANK
        bank.parent.mkdir(parents=True)
        bank.write_text("unrelated and intentionally unreadable bank")
        self.enterContext(patch.object(templates, "prepare", side_effect=AssertionError("unexpected preparation")))
        self.enterContext(patch.object(templates, "preview", side_effect=AssertionError("unexpected bank read")))

    def read(self, requests, *, repo=None):
        before = snapshot(self.repo)
        try:
            return common.main(repo or self.repo, ["reading","--candidates",json.dumps(requests)])
        finally:
            self.assertEqual(snapshot(self.repo), before)

    def review(self, forms):
        rows = [dict(form=form, sense="change direction", position="main verb") for form in forms]
        initial = self.read(rows)
        self.assertEqual(initial["status"], "counts_only")
        self.assertFalse(initial["ranked"])
        for row, evidence in zip(rows, initial["items"], strict=True):
            self.assertIsNone(evidence["same_use"])
            row.update(corpus_version=initial["corpus_version"], review_sha256=evidence["review_sha256"],
                       contexts={k:[[True, True] for _ in group] for k, group in evidence["contexts"].items()})
        return rows

    def test_native_command_shows_whole_core_components_and_an_original_without_publication(self):
        from scripts import english_writing as cli
        request = [{"form":"we need clean air for", "core":"clean air"}]
        before = snapshot(self.repo)
        stdout = StringIO()
        with patch.object(cli, "REPO", self.repo), redirect_stdout(stdout), \
                patch.object(sys, "argv", ["english_writing.py","common","reading","--candidates",json.dumps(request)]):
            self.assertEqual(cli.main(), 0)
        result = json.loads(stdout.getvalue())
        self.assertEqual(snapshot(self.repo), before)
        self.assertEqual((result["formal_write_count"],result["status"]), (0, "counts_only"))
        row, = result["items"]
        self.assertEqual((row["exact"]["hits"],row["with_word_forms"]["hits"]), (0,0))
        self.assertIsNone(row["same_use"])
        self.assertEqual(row["basis"], "同功能未核实")
        self.assertEqual((row["core"]["exact"]["hits"], row["core"]["exact"]["texts"]), (3,2))
        source = row["core"]["source"]
        self.assertEqual((source["year"],source["text_number"],source["paragraph_number"]), (2010,4,1))
        self.assertEqual(source["matched_form"], "Clean air")
        self.assertEqual(row["components"]["clean"]["exact"]["hits"], 3)
        self.assertEqual(row["components"]["air"]["with_word_forms"]["hits"], 4)
        self.assertIn("for", row["components"])
        self.assertNotIn("真题常见", str(result))

    def test_reviewed_order_uses_only_same_function_exact_then_merged_then_passages(self):
        rows = self.review(["clean air","bank","change course"])
        rows[0]["contexts"][uid(2010,4)][0] = [False, True]
        rows[1]["contexts"][uid(2010,2)][1] = [True, False]
        rows[1]["contexts"][uid(2010,3)][0] = [False, True]
        rows[2]["contexts"][uid(2010,2)][0] = [True, False]
        result = self.read(rows)
        self.assertTrue(result["ranked"])
        self.assertEqual([r["form"] for r in result["items"]], ["change course","bank","clean air"])
        self.assertEqual([tuple(r["same_use"][k] for k in ("exact_hits","hits","texts")) for r in result["items"]],
                         [(2,3,1),(2,2,2),(2,2,1)])
        self.assertEqual([r["basis"] for r in result["items"]], ["真题有原例"]*3)
        matches = result["items"][0]["contexts"][uid(2010,1)]
        self.assertEqual([m["occurrence"] for m in matches], [0,1,2])
        self.assertEqual([m["exact"] for m in matches], [True,True,False])
        self.assertEqual(matches[-1]["matched_form"], "change courses")

    def test_common_needs_three_same_uses_in_two_passages(self):
        rows = self.review(["change courses","bank","change course"])
        for group in rows[1]["contexts"].values():
            for pair in group:
                pair[1] = False
        rows[2]["contexts"][uid(2010,1)][2] = [False, True]
        ranked = self.read(rows)["items"]
        self.assertEqual([r["form"] for r in ranked], ["change course","change courses","bank"])
        first = ranked[0]
        self.assertEqual((first["exact"]["hits"],first["with_word_forms"]["hits"],first["same_use"]["hits"]),
                         (3,4,3))
        self.assertEqual((first["same_use"]["texts"], first["basis"]), (2,"真题常见"))
        self.assertEqual(first["same_use"]["basis"], "coach_supplied")
        self.assertEqual((ranked[-1]["same_use"]["hits"], ranked[-1]["basis"]), (0,"未见同功能用例"))

    def test_template_and_common_reports_share_ranking_without_changing_legacy_inputs(self):
        rows = self.review(["bank", "change courses", "change course"])
        rows[0]["contexts"][uid(2010,2)][1] = [True, False]
        rows[0]["contexts"][uid(2010,3)][0] = [False, True]
        original = deepcopy(rows)
        before = snapshot(self.repo)
        direct = self.read(rows)["items"]
        bound = templates.compare_candidates(self.repo, rows, corpus_version="fixture")
        legacy = [{k:v for k,v in row.items() if k not in {"corpus_version","review_sha256"}} for row in rows]
        previous = templates.compare_candidates(self.repo, legacy)
        version_only = templates.compare_candidates(self.repo, [{**r,"corpus_version":"fixture"} for r in legacy])
        self.assertEqual(version_only, previous)
        self.assertEqual(rows, original)
        self.assertEqual(snapshot(self.repo), before)
        for current, item, old in zip(direct, bound, previous, strict=True):
            self.assertEqual(item["review_binding"], "source_bound")
            self.assertEqual(old["review_binding"], "legacy_unpinned")
            self.assertEqual({**old,"review_binding":"source_bound"}, item)
            self.assertEqual((item["form"], item["basis"]), (current["form"], current["basis"]))
            for key in ("hits", "texts"):
                self.assertEqual(item[key], current["with_word_forms"][key])
                self.assertEqual(item["exact"][key], current["exact"][key])
            self.assertEqual(item["same_use"], {k:v for k,v in current["same_use"].items() if k != "basis"})
        # The template entry's compact examples remain distinct from the complete review.
        bank = next(r for r in bound if r["form"] == "bank")
        self.assertEqual(len(bank["exact"]["examples"]), 2)
        self.assertEqual(len(next(r for r in direct if r["form"] == "bank")["exact"]["examples"]), 3)
        with self.assertRaises(ValidationError):
            self.read(legacy)

    def test_missing_pins_cannot_borrow_the_bank_version_or_downgrade_a_mixed_batch(self):
        rows = self.review(["change course", "bank"])
        for field in ("corpus_version", "review_sha256"):
            missing = deepcopy(rows)
            del missing[0][field]
            with self.subTest(field=field), self.assertRaises(ValidationError):
                templates.compare_candidates(self.repo, missing, corpus_version="fixture")
        for edit in ({"corpus_version":None}, {"corpus_version":""}, {"corpus_version":"other"},
                     {"review_sha256":None}, {"review_sha256":"different"}, {"sense":"another use"}):
            with self.subTest(edit=edit), self.assertRaises(ValidationError):
                templates.compare_candidates(self.repo, [{**rows[0], **edit}], corpus_version="fixture")
        del rows[0]["corpus_version"]
        with self.assertRaises(ValidationError):
            templates.compare_candidates(self.repo, rows[:1], corpus_version="fixture")
        del rows[0]["review_sha256"]
        with self.assertRaises(ValidationError):
            templates.compare_candidates(self.repo, [{**rows[0], "core":"course"}])

    def test_template_review_detects_raw_drift_and_missing_originals_even_with_unchanged_counts(self):
        rows = self.review(["change course"])
        self.db.execute("UPDATE units SET text=replace(text, 'Bank.', 'Bank!') WHERE id=?", (uid(2010,3),))
        with self.assertRaisesRegex(ValidationError, "changed"):
            templates.compare_candidates(self.repo, rows)
        self.db.execute("UPDATE units SET text=NULL WHERE id=?", (uid(2010,1),))
        with self.assertRaises(ValidationError):
            templates.compare_candidates(self.repo, rows)
        with self.assertRaises(ValidationError):
            templates.compare_candidates(self.repo,
                [{k:v for k,v in rows[0].items() if k not in {"corpus_version","review_sha256"}}])

    def test_incomplete_reviews_mismatched_scopes_and_changed_originals_do_not_rank(self):
        rows = self.review(["change course","bank"])
        for edit in ({"position":"noun"}, {"sense":"another sense"}, {"sense":"unknown"},
                     {"contexts":{}}, {"review_sha256":"bad"}, {"corpus_version":"other"}):
            with self.subTest(edit=edit), self.assertRaises(ValidationError):
                self.read([rows[0], {**rows[1], **edit}])
        for edits in ([[True,True]], [[True,True],[True,False],[1,True]], [[True,True]]*4):
            row = deepcopy(rows[0])
            row["contexts"][uid(2010,1)] = edits
            with self.subTest(edits=edits), self.assertRaises(ValidationError):
                self.read([row])
        # Same manifest and token counts, different paragraph punctuation.
        self.db.execute("UPDATE units SET text=replace(text, 'Bank.', 'Bank!') WHERE id=?", (uid(2010,3),))
        with self.assertRaises(ValidationError):
            self.read(rows)

    def test_missing_ambiguous_and_misaligned_originals_are_unknown_not_zero(self):
        rows = self.review(["change course"])
        self._original = self.path.read_bytes()
        for statement in (
            "UPDATE units SET text=null WHERE id='2010-I:p-section2-part-a-1-1'",
            "UPDATE units SET surface_text=null WHERE id='2010-I:p-section2-part-a-1-1'",
            "UPDATE units SET lemma_text=null WHERE id='2010-I:p-section2-part-a-1-1'",
            "UPDATE units SET id='2010-I:p-section2-part-a-1-3' WHERE id='2010-I:p-section2-part-a-1-2'",
            "UPDATE units SET kind='option' WHERE id='2010-I:p-section2-part-a-4-1'",
            "UPDATE units SET text=replace(text, 'Change course', 'Change, course') WHERE paper_id=2010",
            "UPDATE units SET lemma_text='bad' WHERE paper_id=2010",
            "INSERT INTO units SELECT * FROM units WHERE id='2010-I:p-section2-part-a-1-1'",
            "INSERT INTO papers VALUES(99, 2010, 'I')",
            "ALTER TABLE units RENAME COLUMN text TO lost_original",
            "UPDATE meta SET value='{}' WHERE name='manifest'",
        ):
            self.db.execute("SAVEPOINT fixture")
            try:
                self.db.execute(statement)
                self.db.execute("RELEASE fixture")
                result = self.read(rows)
                self.assertEqual((result["status"],result["ranked"]), ("unverified",False), statement)
                self.assertIsNone(result["items"][0]["exact"])
                self.assertIsNone(result["items"][0]["same_use"])
                self.assertNotIn("真题常见", str(result))
            finally:
                self.db.close()
                self.path.write_bytes(self._original)
                self.db = self.enterContext(closing(sqlite3.connect(self.path, isolation_level=None)))
        missing = self.repo / "missing"
        self.assertEqual(self.read([dict(form="missing")], repo=missing)["reading_frequency"], "未核实")
        self.assertFalse(missing.exists())

    def test_same_word_counts_do_not_authorize_an_old_review_after_a_unit_change(self):
        original = uid(2010, 3)
        self.db.execute("UPDATE units SET text='The bank held 5kg.', surface_text='the bank held', "
                        "lemma_text='the bank hold' WHERE id=?", (original,))
        review = self.review(["bank"])
        self.db.execute("UPDATE units SET text='The bank held 5lb.' WHERE id=?", (original,))
        with self.assertRaisesRegex(ValidationError, "changed"):
            self.read(review)
        fresh = self.read([dict(form="bank")])["items"][0]
        self.assertEqual(fresh["exact"]["hits"], 4)
        self.assertEqual(fresh["basis"], "同功能未核实")

    def test_invalid_requests_cannot_invoke_a_writer_or_join_disjoint_forms(self):
        for rows in ([], [{"form":"clean, air"}], [{"form":"clean air","core":"air quality"}],
                     [{"form":"clean air","contexts":{}}], [{"form":"5kg"}],
                     [{"form":"US"},{"form":"US"}], [{"form":"clean air","position":"verb"}]):
            with self.subTest(rows=rows), self.assertRaises((ValueError,ValidationError)):
                self.read(rows)
        with patch.object(common, "build", side_effect=AssertionError("must not publish")):
            with self.assertRaises(ValidationError):
                common.main(self.repo, ["prepare","--candidates","[]"])
