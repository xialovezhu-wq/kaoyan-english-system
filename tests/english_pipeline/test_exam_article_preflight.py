"""Exercise the article write guard with synthetic pages and a temporary corpus."""
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import build_exam_reading_corpus as corpus


class ArticlePreflightTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.args = SimpleNamespace(date="2026-01-02", start_year=2010, end_year=2012,
                                    refresh_ocr=False, overwrite_generated=False)
        self.enterContext(patch.object(corpus, "ROOT", self.root))
        paper = self.root / "synthetic.pdf"
        paper.write_bytes(b"synthetic")
        for name in ("truth_pdf", "analysis_pdf"):
            self.enterContext(patch.object(corpus, name, return_value=paper))
        self.enterContext(patch.object(corpus, "build_manifest", return_value=[]))
        self.extract = self.enterContext(patch.object(corpus, "extract_page", side_effect=self.page))

    @staticmethod
    def page(path, year, page, **kwargs):
        for number in corpus.TEXTS:
            passage, questions = corpus.truth_page_pair(year, number)
            if page == passage:
                paragraph = "The garden provides shelter for birds and insects. " * 16
                return paragraph + "\n\n" + paragraph, "synthetic"
            if page == questions:
                return "\n".join(
                    f"{q}. What did the observer see?\n[A] Birds\n[B] Plants\n[C] Bees\n[D] Trees"
                    for q in corpus.EXPECTED_QUESTIONS[number]
                ), "synthetic"
        raise AssertionError("unexpected page")

    def article(self, year, number):
        return corpus.ROOT / corpus.article_path(year, number, date.fromisoformat(self.args.date))

    def test_all_selected_targets_are_checked_before_extracting_or_writing(self):
        for year, number in ((2010, 1), (2012, 1), (2012, 4)):
            root = self.root / f"{year}-{number}"
            with self.subTest(year=year, number=number), patch.object(corpus, "ROOT", root):
                article = self.article(year, number)
                article.parent.mkdir(parents=True)
                article.write_text("keep", encoding="utf-8")
                with self.assertRaises(FileExistsError) as conflict:
                    corpus.build(self.args)
                self.assertIn(str(article), str(conflict.exception))
                self.assertFalse((root / "raw").exists())
                self.assertEqual(article.read_text(encoding="utf-8"), "keep")
                self.extract.assert_not_called()

    def test_preserved_and_unselected_articles_are_not_conflicts(self):
        self.args.end_year = 2010
        preserved, unrelated = self.article(2010, 4), self.article(2012, 1)
        preserved.parent.mkdir()
        for path in (preserved, unrelated):
            path.write_bytes(b"keep")
        del self.args.overwrite_generated  # New files never require an overwrite decision.
        result = corpus.build(self.args)
        self.assertEqual(result["new_articles"], 3)
        generated = self.article(2010, 2)
        original = generated.read_bytes()
        generated.write_bytes(b"replace")
        self.args.overwrite_generated = True
        corpus.build(self.args)
        self.assertEqual(generated.read_bytes(), original)
        self.assertEqual([path.read_bytes() for path in (preserved, unrelated)], [b"keep", b"keep"])

    def test_conflict_appearing_during_extraction_still_prevents_article_overwrite(self):
        target = self.article(2010, 1)

        def late_arrival(*args, **kwargs):
            if not target.exists():
                target.parent.mkdir(exist_ok=True)
                target.write_bytes(b"late")
            return self.page(*args, **kwargs)

        self.extract.side_effect = late_arrival
        with self.assertRaises(FileExistsError):
            corpus.build(self.args)
        self.assertEqual(target.read_bytes(), b"late")

    def test_partial_rebuild_cannot_drop_years_from_either_index(self):
        self.args.start_year, self.args.end_year = 2012, 2013
        corpus.build(self.args)
        self.extract.reset_mock()
        self.args.end_year = 2012
        with self.assertRaisesRegex(FileExistsError, "existing article"):
            corpus.build(self.args)
        self.extract.assert_not_called()
        self.args.overwrite_generated = True
        for name in ("raw/articles/exam-reading-corpus/index.md", "wiki/reading/历年真题阅读总索引.md"):
            data = (self.root / name).read_bytes()
            for selected, excluded in ((2012, 2013), (2013, 2012)):
                root = self.root / f"only-{selected}-{Path(name).stem}"
                with self.subTest(index=name, year=selected), patch.object(corpus, "ROOT", root):
                    index = root / name
                    index.parent.mkdir(parents=True)
                    index.write_bytes(data)
                    self.args.start_year = self.args.end_year = selected
                    self.extract.reset_mock()
                    with self.assertRaisesRegex(ValueError, f"indexed year {excluded}"):
                        corpus.build(self.args)
                    self.extract.assert_not_called()
                    self.assertEqual(index.read_bytes(), data)
                    self.assertEqual([p for p in root.rglob("*") if p.is_file()], [index])

    def test_empty_index_equal_range_and_expansion_keep_working(self):
        self.args.start_year = self.args.end_year = 2012
        orphan = corpus.raw_json_path(2014, 1)
        orphan.parent.mkdir(parents=True)
        orphan.write_text("unindexed material", encoding="utf-8")
        self.assertEqual(corpus.build(self.args)["records"], 4)
        self.assertEqual(orphan.read_text(encoding="utf-8"), "unindexed material")
        self.args.overwrite_generated = True
        self.assertEqual(corpus.build(self.args)["records"], 4)
        self.args.end_year = 2013
        self.assertEqual(corpus.build(self.args)["records"], 8)
