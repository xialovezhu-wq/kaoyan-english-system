"""Physical CSV source locations must survive embedded newlines and empty records."""
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import build_writing_vocabulary_relationship_graph as graph


class GraphCsvTests(unittest.TestCase):
    def test_record_starts_and_fields(self):
        with TemporaryDirectory() as tmp, patch.object(graph, "ROOT", Path(tmp)):
            path = Path(tmp) / "rows.csv"
            for end, embedded, blanks in product(("\n", "\r", "\r\n"), ("", "\n", "\r", "\r\n"), range(3)):
                with self.subTest(end=end, embedded=embedded, blanks=blanks):
                    value = 'one,"two"' + embedded + "tail"
                    first = 'A,"' + value.replace('"', '""') + '"'
                    text = end.join(["id,text", first, *([""] * blanks), "B", 'C,""'])
                    path.write_bytes(text.encode("utf-8-sig"))
                    second = 3 + bool(embedded) + blanks
                    self.assertEqual(graph.read_csv_rows(path, ["id", "text"]), [
                        {"id": "A", "text": value, "_line_no": "2"},
                        {"id": "B", "text": "", "_line_no": str(second)},
                        {"id": "C", "text": "", "_line_no": str(second + 1)},
                    ])
            path.write_bytes(b'id,text\nA,"one\ntwo"\n\nB,tail,extra\n')
            with self.assertRaisesRegex(graph.GraphError, r"rows\.csv:5\b"):
                graph.read_csv_rows(path, ["id", "text"])
