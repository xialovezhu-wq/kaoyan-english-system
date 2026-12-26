"""Offline verification of synthetic reading sources and a disposable lexicon."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from english_pipeline import exam_lexicon as lex, reading_preparation as reading, sentence_visuals
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, sentence_sha256


class RegisteredReadingTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.db = self.repo / lex.LEXICON_DB
        self.db.parent.mkdir(parents=True)
        self.conn = self.enterContext(closing(sqlite3.connect(self.db, isolation_level=None)))
        self.conn.executescript("""
            CREATE TABLE meta(name, value);
            CREATE TABLE papers(id, series, year);
            CREATE TABLE units(id, paper_id, scope, kind, text);
            INSERT INTO papers VALUES('2025-I', 'I', 2025), ('2025-II', 'II', 2025);
        """)
        self.conn.execute("INSERT INTO meta VALUES ('schema', ?)", (json.dumps(lex.SCHEMA),))

    def passage(self, year, n, sentence):
        uid = f"{year}-I:p-section2-part-a-{n}-1"
        self.conn.execute("INSERT INTO units VALUES(?,?,'main','passage',?)", (uid, f"{year}-I", sentence))
        return uid

    def test_2025_binds_the_local_paper_to_english_i_part_a_and_the_same_text(self):
        article = self.repo / "articles/2025-english-i-text-2.md"
        article.parent.mkdir()
        alias = "EXAM-READING-2025-T2"
        article.write_text("# " + alias)
        paper = self.repo / "paper.pdf"
        paper.write_bytes(b"synthetic paper")
        atomic_write_json(self.repo / "raw/reference_sources/exam_pdf_manifest.json",
                          dict(sources=[dict(year=2025, role="exam_paper_authority", external_path=str(paper),
                                             sha256=reading.file_sha256(paper))]))
        corpus = self.repo / "raw/articles/exam-reading-corpus/2025/text-2.json"
        sentence = "Bright stars shone above the garden."
        atomic_write_json(corpus, dict(schema="exam_reading_practice_safe_v1", visibility="practice_safe",
                                       year=2025, text_no=2, reference_id=alias, source_id="SYN-2025",
                                       truth_pdf=str(paper), article_path=article.relative_to(self.repo).as_posix(),
                                       passage_paragraphs=[sentence], questions=[]))
        record = reading._article_record(self.repo, reading.resolve_article_source(
            self.repo, article.relative_to(self.repo).as_posix()))
        output = self.repo / reading.DEFAULT_OUTPUT
        atomic_write_json(output / "articles/SYN-2025.json", record)

        def check():
            return reading.query(output, source_id="SYN-2025", repo_root=self.repo, unit_id="S01")

        self.passage(2025, 1, sentence)
        with self.assertRaises(ValidationError):
            check()
        self.passage(2025, 2, "Another passage entirely.")
        with self.assertRaises(ValidationError):
            check()
        self.conn.execute("UPDATE units SET text=? WHERE id LIKE '%-2-1'", (sentence,))
        self.assertEqual(check()["unit"]["text"], sentence)
        self.conn.execute("UPDATE papers SET series='II' WHERE id='2025-I'")
        with self.assertRaises(ValidationError):
            check()
        self.conn.execute("UPDATE papers SET series='I' WHERE id='2025-I'")
        paper.write_bytes(b"changed")
        with self.assertRaises(ValidationError):
            check()

    def test_registered_paper_mirror_is_an_explicit_source_not_a_pdf_fallback(self):
        sentence = "Wind energy rose by 15 percent."
        self.passage(2025, 2, sentence)
        path = self.repo / "local-source.html"
        path.write_text("<html>" + sentence + "</html>")
        self.conn.execute("ALTER TABLE papers ADD COLUMN source TEXT")
        mirror = dict(paper_id="2025-I", series="I", year=2025, path=str(path),
                      role="original_question_page_mirror", sha256=reading.file_sha256(path))
        raw = self.repo / "raw/articles/exam-reading-corpus/2025/text-2.json"
        original = dict(source_id="LOCAL", reference_id="EXAM-READING-2025-T2", year=2025,
                        visibility="practice_safe", text_no=2, module_id="mod-section2-part-a-2",
                        paper_id=mirror["paper_id"], mirror_sha256=mirror["sha256"],
                        truth_extraction={"passage":"registered_paper_mirror"},
                        truth_pdf="related-booklet.pdf", passage_paragraphs=[sentence])
        record = dict(source_id="LOCAL",reference_id=original["reference_id"],
                      canonical_path=raw.relative_to(self.repo).as_posix(),
                      paragraphs=[{"text":sentence}], units=[{"kind":"article","text":sentence}])

        def check(src=mirror, page=original):
            self.conn.execute("UPDATE papers SET source=? WHERE id='2025-I'", (json.dumps(src),))
            atomic_write_json(raw, page)
            reading._check_2025_reading(self.repo, record)

        check()
        for edits in ({"module_id":"mod-section2-part-a-1"}, {"paper_id":"2025-II"},
                      {"truth_extraction":{}}, {"mirror_sha256":"d"*64}):
            with self.subTest(edits=edits), self.assertRaises(ValidationError):
                check(page=dict(original,**edits))
        for altered in (None, dict(mirror,year=2024), dict(mirror,series="II"),
                        dict(mirror,role="answer_analysis"), dict(mirror,sha256="c"*64)):
            with self.subTest(row=altered), self.assertRaises(ValidationError):
                check(src=altered)
        path.write_text("a replaced mirror")
        with self.assertRaises(ValidationError):
            check()
        path.write_text("<html>" + sentence + "</html>")
        # An existing PDF registration must never be bypassed by a mirror.
        paper = self.repo / original["truth_pdf"]
        paper.write_bytes(b"synthetic related document")
        atomic_write_json(self.repo/"raw/reference_sources/exam_pdf_manifest.json",
                          dict(sources=[dict(year=2025, role="exam_paper_authority",
                                             external_path=str(paper), sha256=reading.file_sha256(paper))]))
        check()
        paper.write_bytes(b"changed related document")
        with self.assertRaises(ValidationError):
            check()

    def test_2025_text_keeps_amounts_percentages_and_dates_in_order(self):
        sentence = "On 2025-12-09, costs rose by 15.5% to $1,234,567."
        uid = self.passage(2025, 2, sentence)
        source = dict(reference_id="EXAM-READING-2025-T2", canonical_path="articles/synthetic.md",
                      paragraphs=[dict(text=sentence)], units=[dict(kind="article", text=sentence)])

        def check(text):
            self.conn.execute("UPDATE units SET text=? WHERE id=?", (text, uid))
            reading._check_2025_reading(self.repo, source)

        for text in (sentence, sentence.replace("1,234,567", "1234567"), sentence.replace("1,234,567", "1 234 567"),
                     sentence.replace("1,234,567", "1 234 567"), sentence.replace("15.5%", "15.5 %")):
            check(text)
        for before, after in (("15.5", "99.5"), ("15.5", "155"), ("%", ""), ("$1,234,567", "$123,456"),
                              ("2025-12-09", "2025-09-12"), ("2025", "2024"), ("15.5", "-15.5"),
                              ("1,234,567", "1,23,4567")):
            with self.subTest(after=after), self.assertRaises(ValidationError):
                check(sentence.replace(before, after))

    def test_2025_numeric_suffixes_keep_units_clock_markers_and_magnitudes(self):
        sentence = "Costs fell by 15% while weight rose from 5kg to 15kg."
        uid = self.passage(2025, 2, sentence)

        def check(original, indexed):
            self.conn.execute("UPDATE units SET text=? WHERE id=?", (indexed, uid))
            reading._check_2025_reading(self.repo, dict(
                reference_id="EXAM-READING-2025-T2", canonical_path="articles/synthetic.md",
                paragraphs=[dict(text=original)], units=[dict(kind="article", text=original)]))

        check(sentence, sentence)
        check(sentence, sentence.replace("kg", " kg"))
        check(sentence.replace("kg", " kg"), sentence)
        for before, after in (("5kg", "5lb"), ("5kg", "5g"), ("5kg", "5"), ("15kg", "15 g")):
            with self.subTest(after=after), self.assertRaises(ValidationError):
                check(sentence, sentence.replace(before, after, 1))

        for original, spaced, changed in (
            ("9:30am", "9:30 AM", "9:30pm"),
            ("9:30 p.m.", "9:30PM", "9:30 a.m."),
            ("2h30min", "2 h 30 min", "2h30s"),
            ("1,024MB", "1024 MB", "1,024GB"),
            ("5MW", "5 MW", "5mW"),
            ("12Mbps", "12 Mbps", "12MBps"),
            ("2.5million", "2.5 million", "2.5billion"),
            ("5M", "5 M", "5m"),
            ("25µg", "25 μg", "25g"),
        ):
            with self.subTest(original=original):
                check("Reported " + original, "Reported " + spaced)
                with self.assertRaises(ValidationError):
                    check("Reported " + original, "Reported " + changed)

    def _legacy_handoff(self, year):
        """Pre-index handoffs pin a practice-safe Markdown file without a PDF field."""
        page = self.repo / "practice.md"
        page.write_text("visibility: practice_safe\n## Article\n### P1\nTwo stars rose.\n"
                        "### P2\nOne faded.\n## Questions\n### 26.\nWhat faded?\n"
                        "[A] A star\n[B] A tree\n[C] A lamp\n[D] A boat\n")
        record = reading._article_record(self.repo, dict(
            binding_kind="handoff", source_id="LEGACY", reference_id=f"EXAM-READING-{year}-T2",
            source_hash=reading.file_sha256(page), source_article="articles/old.md", canonical_path=page.name))
        output = self.repo / reading.DEFAULT_OUTPUT
        atomic_write_json(output / "articles/LEGACY.json", record)
        return output, record

    def test_legacy_handoff_preserves_pins_and_all_read_views_without_a_pdf(self):
        output, record = self._legacy_handoff(2025)
        # The index combines both paragraphs and has no question or answer rows.
        self.passage(2025, 2, "Two stars rose. One faded.")
        pin = dict(repo_root=self.repo, source_id="LEGACY", source_hash=record["source_hash"],
                   record_sha256=record["record_sha256"])
        before = self.db.read_bytes()
        self.assertEqual(reading.query(output, **pin), record)
        self.assertEqual(reading.query(output, paragraph_id="P02", **pin)["paragraph"]["text"], "One faded.")
        self.assertEqual(reading.query(output, unit_id="Q26-STEM", **pin)["unit"]["text"], "What faded?")
        self.assertEqual(self.db.read_bytes(), before)
        with self.assertRaises(ValidationError):
            reading.query(output, source_id="LEGACY")
        (self.repo / "practice.md").write_text("replaced")
        with self.assertRaises(ValidationError):
            reading.query(output, **pin)

    def test_missing_lexicon_only_blocks_the_selected_year_and_never_creates_a_database(self):
        self.conn.close()
        self.db.unlink()
        for year in (2024, 2025, 2026):
            with self.subTest(year=year):
                output, record = self._legacy_handoff(year)
                if year == 2025:
                    with self.assertRaises(ValidationError):
                        reading.query(output, repo_root=self.repo, source_id="LEGACY")
                else:
                    self.assertEqual(reading.query(output, repo_root=self.repo, source_id="LEGACY"), record)
                self.assertFalse(self.db.exists())

    def test_selected_paper_and_paragraph_identities_are_unambiguous_in_every_view(self):
        output, _ = self._legacy_handoff(2025)
        for change in (
            "INSERT INTO papers VALUES ('duplicate', 'I', 2025)",
            "INSERT INTO units SELECT * FROM units",
            "UPDATE units SET id='2025-I:p-section2-part-a-2-01'",
            "UPDATE units SET scope='directions'",
            "UPDATE units SET kind='option'",
            "UPDATE units SET paper_id='2025-II'",
            "UPDATE units SET text='Two stars rose. Five faded.'",
        ):
            # The reader opens its own immutable connection and sees only committed rows.
            self.conn.execute("DELETE FROM papers WHERE id='duplicate'")
            self.conn.execute("DELETE FROM units")
            self.passage(2025, 2, "Two stars rose. One faded.")
            self.conn.execute(change)
            for view in ({}, {"unit_id": "S01"}, {"paragraph_id": "P01"}, {"unit_id": "Q26-A"}):
                with self.subTest(change=change, view=view), self.assertRaises(ValidationError):
                    reading.query(output, repo_root=self.repo, source_id="LEGACY", **view)

    def test_sentence_visuals_recheck_the_registered_passage_and_keep_older_sources_readable(self):
        sentence = "The stars appeared at 9:30pm."
        self.passage(2025, 2, sentence)
        paper = self.repo / "paper.pdf"
        paper.write_bytes(b"synthetic 2025 paper")
        atomic_write_json(self.repo / "raw/reference_sources/exam_pdf_manifest.json",
                          dict(sources=[dict(year=2025, role="exam_paper_authority", external_path=str(paper),
                                             sha256=reading.file_sha256(paper))]))
        (self.repo / "articles").mkdir()
        for year in (2024, 2025):
            alias = f"EXAM-READING-{year}-T2"
            article_path = f"articles/{year}-english-i-text-2.md"
            (self.repo / article_path).write_text("# " + alias)
            companion = f"synthetic-{year}.md"
            (self.repo / companion).write_text("Synthetic companion.")
            atomic_write_json(self.repo / f"raw/articles/exam-reading-corpus/{year}/text-2.json", dict(
                schema="exam_reading_practice_safe_v1", visibility="practice_safe", year=year, text_no=2,
                reference_id=alias, source_id=f"SYN-{year}", article_path=article_path,
                passage_paragraphs=[sentence], questions=[], protected_analysis_path=companion,
                **({"truth_pdf": str(paper)} if year == 2025 else {})))
        output = self.repo / reading.DEFAULT_OUTPUT
        reading.build(self.repo, output)

        def source(year):
            sid = f"SYN-{year}"
            binding = reading.resolve_article_source(self.repo, f"articles/{year}-english-i-text-2.md")
            identity = dict(source_id=sid, source_kind="article", source_hash=binding["source_hash"],
                            sentence_id="S01", source_sentence=sentence, sentence_sha256=sentence_sha256(sentence),
                            answer_exposure="answer_free")
            support = dict(answer_safe=True, source_identity=identity, latest_episode={})
            return sentence_visuals._source(self.repo, self.repo / "intake", support, {})

        for indexed in (True, False):
            if not indexed:
                (output / "index.json").unlink()
            for year in (2024, 2025):
                with self.subTest(indexed=indexed, year=year):
                    locator, deps, refs = source(year)
                    self.assertEqual(locator["reference_id"], f"EXAM-READING-{year}-T2")
                    self.assertEqual((locator["sentence_id"], locator["paragraph_id"]), ("S01", "P01"))
                    self.assertEqual([row["kind"] for row in deps], ["canonical_source", "article_binding"])
                    self.assertEqual([row["kind"] for row in refs], ["practice_sentence"])
        self.conn.execute("UPDATE units SET text='The stars appeared at 9:30am.'")
        with self.assertRaises(ValidationError):
            source(2025)
        self.assertEqual(source(2024)[0]["reference_id"], "EXAM-READING-2024-T2")
