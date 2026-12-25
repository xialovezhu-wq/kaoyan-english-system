"""Check callable routes and authorization boundaries instead of instruction wording."""
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path

if __package__:
    from .reader_fixture import CHECKOUT, install_reader_fixture
else:
    from reader_fixture import CHECKOUT, install_reader_fixture


class IntensiveReadingContractTests(unittest.TestCase):
    def setUp(self):
        self.repo = install_reader_fixture(self)

    def test_repository_discovery_requires_the_bank_marker(self):
        from english_pipeline.constants import MASTER_HEADER, REPO_ROOT
        from english_skill import discover_repo

        self.assertEqual(REPO_ROOT, CHECKOUT)
        self.assertEqual(discover_repo(), self.repo)
        bank = self.repo / "bank/master_bank.csv"
        self.assertEqual(bank.read_text(encoding="utf-8").splitlines(), [",".join(MASTER_HEADER)])
        bank.unlink()
        with self.assertRaisesRegex(ValueError, "configured_english_repository_unavailable"):
            discover_repo()

    def test_exact_hash_lookup_and_separate_unit_export_routes(self):
        from english_pipeline.cli import build_parser

        parser=build_parser()
        query=parser.parse_args(['query-personal-summary','--key','word:advertiser','--key','error_type:lookalike'])
        self.assertEqual(query.key,['word:advertiser','error_type:lookalike'])
        self.assertFalse(query.question_review)
        exported=parser.parse_args(['export-unit-dialogue','--rollout','exact.jsonl','--turn-id','first','--turn-id','last','--output','unit.json'])
        self.assertEqual(exported.turn_id,['first','last'])
        self.assertNotEqual(exported.command,'capture')

    def test_formal_publication_requires_explicit_basis(self):
        from english_pipeline.cli import build_parser

        parser=build_parser()
        with redirect_stderr(StringIO()) as error, self.assertRaises(SystemExit) as rejected:
            parser.parse_args(['publish-personal-summaries','--input-json','points.json'])
        self.assertEqual(rejected.exception.code, 2)
        self.assertIn("--writer-receipt", error.getvalue().splitlines()[-1])
        publication=parser.parse_args(['publish-personal-summaries','--input-json','points.json','--writer-receipt','receipt.json'])
        self.assertEqual(publication.writer_receipt,Path('receipt.json'))
        capture=parser.parse_args(['capture','--source-kind','article','--answer-exposure','answer_free','--review-route','web'])
        self.assertEqual(capture.review_route,'web')
        self.assertFalse(hasattr(capture,'bootstrap_existing_formal'))

if __name__=='__main__':
    unittest.main()
