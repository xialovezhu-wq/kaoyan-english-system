"""Document frequencies and first-draft retrieval over isolated, synthetic locator catalogs."""
from itertools import combinations, product
from pathlib import Path
import tempfile
import unittest

from english_pipeline.util import canonical_bytes, object_sha256
from english_pipeline.writing_history import CATALOG, _draft_document_counts, first_draft_candidates


class WritingHistoryProperties(unittest.TestCase):
    def test_document_frequency_counts_presence_once_per_row(self):
        vocabulary = ("rank", "rate", "share", "unrelated")
        documents = [list(items) for n in range(3) for items in product(vocabulary, repeat=n)]
        queries = [set(items) for n in range(5) for items in combinations(vocabulary, n)]
        checked = 0
        for left, right in product(documents, repeat=2):
            rows = [{"terms": left}, {"terms": right}]
            for terms in queries:
                expected = {term: int(term in left) + int(term in right) for term in terms}
                self.assertEqual(_draft_document_counts(rows, terms), expected, (left, right, terms))
                checked += 1
        self.assertEqual(checked, 7056)

    def test_legacy_containers_and_invalid_rows_keep_membership_order(self):
        terms = {"rank", "ranking", "trend"}
        rows = [{"terms": "ranking"}, {"terms": {"rank": 0}}, {"terms": ["trend", "trend"]}]
        self.assertEqual(_draft_document_counts(rows, terms), {"rank": 2, "ranking": 1, "trend": 1})
        # A nested list is unhashable, but ordinary membership can still reach the missing field.
        with self.assertRaises(KeyError):
            _draft_document_counts([{"terms": [["rank"]]}, {}], terms)
        with self.assertRaises(TypeError):
            _draft_document_counts([{"terms": None}, {}], terms)

    def test_ranking_aliases_ties_and_generation_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            path = state / CATALOG
            path.parent.mkdir(parents=True)
            key = "writing_skill:data_description"
            # A repeated term in one draft is rarer than the equally long term in five drafts.
            words = [("rare", ["rank"] * 9), ("miss", ["unrelated"])]
            words.extend((f"item-{n}", ["rate"]) for n in reversed(range(5)))
            catalog = {"generation": "v1", "unavailable": 0, "members": [
                {"point_key": key, "episode_id": name, "attempt_id": f"attempt-{name}", "terms": terms}
                for name, terms in words]}
            payload = dict(catalog, sha256=object_sha256(catalog))
            path.write_bytes(canonical_bytes(payload))
            query = "找出排名首稿 rate"
            expected = [(key, "rare"), *[(key, f"item-{n}") for n in range(4)]]
            self.assertEqual(first_draft_candidates(state, "v1", query), expected)
            self.assertEqual(first_draft_candidates(state, "v1", "排名 rate"), [])
            self.assertEqual(first_draft_candidates(state, "v2", query), [])
            payload["members"].reverse()
            path.write_bytes(canonical_bytes(payload))
            self.assertEqual(first_draft_candidates(state, "v1", query), [])
