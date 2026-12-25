"""One template build should share vocabulary order, never a projected row or a later build."""
from copy import deepcopy
import sqlite3
import unittest
from unittest.mock import patch

from english_pipeline import writing_templates as templates, writing_theme_vocab as vocabulary
from english_pipeline.errors import ValidationError


class TemplateOrderTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE phrase_cache(item);
            CREATE TABLE papers(id, year, series);
            CREATE TABLE units(id, paper_id, kind, scope, surface_text, lemma_text);
        """)
        for year in range(2010, 2027):
            paper = f"{year}-I"
            self.db.execute("INSERT INTO papers VALUES(?,?,'I')", (paper, year))
            for i in range(1, 5):
                self.db.execute("INSERT INTO units VALUES(?,?,'passage','main','clean air','clean air')",
                                (f"{paper}:p-section2-part-a-{i}-1", paper))

        self.entries = {}
        self.reviewed = {"entries": self.entries, "frequencies": {"clean air": [68, 68, 68, 68]}}

        def add(ident, group, kind, order):
            self.entries[ident] = dict(id=ident, group=group, kind=kind, order=order, en="clean air",
                                       source_en="clean air", zh="test", status="attested_original",
                                       usage="example", printed_forms=["clean air"], page=1)

        add("t", "theme", "theme", 0)
        self.guide = {pid: dict(themes=["t"], slots=[], use="test") for pid in ("A", "B")}
        for pid in self.guide:
            for label, order in (("last", 3), ("z", 1), ("a", 1)):
                add(pid + label, pid, "forecast-block", order)
            for kind in ("reading-link", "scene", "practice-term"):
                add(pid + kind, pid, kind, 2)
        self.aspects = []
        for i in range(6):
            group = f"g{i}"
            self.aspects.append(dict(id=group, en="clean air", frame_en="example", items=[]))
            add("F:" + group, group, "frame", 0)
            add(f"X:{group}:r{i}", group, "aspect", 1)

    def compose(self, *, arguments=True):
        argument = {"aspects": deepcopy(self.aspects), "source": {"printed_pages": [1]},
                    "predictions": {pid: [] for pid in self.guide}}
        predictions = [dict(id=pid, title=pid, image_number=1) for pid in self.guide]
        return templates.compose(
            {"groups": [dict(id="theme", topic="test", items=[{"id": "t"}])]},
            {"predictions": predictions}, self.guide, [dict(groups=["theme"], predictions=list(self.guide))],
            [], {}, self.db, argument if arguments else None, self.reviewed,
        )

    def test_stable_ties_across_kinds_and_fresh_order_on_next_build(self):
        original = deepcopy(self.reviewed)
        with patch.object(vocabulary, "sorted", wraps=sorted, create=True) as order:
            bank = self.compose()
            self.assertEqual(order.call_count, 1)
            self.assertEqual(self.reviewed, original)
            self.assertEqual([a["items"][0]["id"] for a in bank["argument"]["aspects"]],
                             [f"r{i}" for i in range(6)])
            for pid, row in bank["predictions"].items():
                self.assertEqual([block["id"] for block in row["blocks"]], [pid + s for s in ("z", "a", "last")])
                self.assertEqual(row["reading_terms"][0]["id"], pid + "reading-link")
                self.assertEqual(row["reading_scenes"][0]["id"], pid + "scene")
                self.assertEqual(row["practice_terms"][0]["id"], pid + "practice-term")
            self.entries["Alast"]["order"] = 0
            second = self.compose(arguments=False)
            self.assertEqual(order.call_count, 2)
            self.assertEqual(second["predictions"]["A"]["blocks"][0]["id"], "Alast")
            self.assertEqual(bank["predictions"]["A"]["blocks"][0]["id"], "Az")
        direct = vocabulary.prediction_rows(self.reviewed, "A", "forecast-block")
        self.assertEqual(direct[0]["id"], "Alast")
        self.entries["Alast"]["order"] = 5
        self.assertEqual(vocabulary.prediction_rows(self.reviewed, "A", "forecast-block")[0]["id"], "Az")

    def test_direct_and_dynamic_sources_keep_their_own_reads(self):
        class AlternatingEntries(dict):
            calls = 0

            def values(self):
                self.calls += 1
                rows = list(super().values())
                return rows if self.calls % 2 else rows[::-1]

        entries = AlternatingEntries(self.entries)
        self.reviewed["entries"] = entries
        self.compose(arguments=False)
        self.assertEqual(entries.calls, 8)
        self.assertEqual(vocabulary.prediction_rows(self.reviewed, "A", "forecast-block")[0]["id"], "Az")
        self.assertEqual(vocabulary.prediction_rows(self.reviewed, "A", "forecast-block")[0]["id"], "Aa")

    def test_dynamic_entry_errors_are_not_hidden_by_an_earlier_read(self):
        class ChangingRow(dict):
            reads = 0

            def __getitem__(self, key):
                if key == "order":
                    self.reads += 1
                    if self.reads == 2:
                        raise LookupError("order changed")
                return super().__getitem__(key)

        self.entries["t"] = ChangingRow(self.entries["t"])
        with self.assertRaises(LookupError):
            self.compose(arguments=False)

    def test_sorting_stays_after_the_first_applicable_validation(self):
        del self.entries["Bscene"]["order"]
        self.guide["A"]["themes"] = ["unknown"]
        with self.assertRaises(ValidationError):
            self.compose(arguments=False)
        with self.assertRaises(KeyError) as error:
            self.compose()
        self.assertEqual(error.exception.args, ("order",))
        self.guide["A"]["themes"] = ["t"]
        with self.assertRaises(KeyError) as error:
            self.compose(arguments=False)
        self.assertEqual(error.exception.args, ("order",))
        self.entries["Bscene"]["order"] = 1
        self.assertEqual(len(self.compose()["predictions"]), 2)
