"""A fourth digit must not split the writer and readers at the SP-999 boundary."""
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from english_pipeline import formal, formal_model_review, learning_state, writer
from english_pipeline.constants import MASTER_HEADER, MASTERED_HEADER, SCHEMA_DIR, SP_FIELDS
from english_pipeline.errors import ValidationError
from english_pipeline.util import load_json
from scripts import build_writing_vocabulary_relationship_graph as graph
from scripts import select_bbdc_foundation as selector


NUMBERS = (999, 1000, 1001)
IDS = [f"SP-{number}" for number in NUMBERS]


def fields(number):
    row = dict.fromkeys(SP_FIELDS, f"field-{number}")
    row.update({"title": f"Card {number}", "骨架": f"frame-{number}", "场景标签": "写作模板",
                "相关词汇/搭配": f"term-{number}", "结构拆解": ["part"], "来源与示例": [f"source-{number}"],
                "use_count": number, "last_used": "2031-01-01"})
    return row


def card(number):
    return writer._render_sp_card(f"SP-{number}", fields(number))


def append(text, numbers):
    actions = [dict(action_type="sentence_pattern_append", action_id=str(n), fields=fields(n), reason="Fixture")
               for n in numbers]
    result = writer._simulate(actions, [], master_rows=[], mastered_rows=[], sp_text=text, review_status_records=[],
                              learning_event_records=[], study_date="2031-01-01", dry_run=True)
    return result[2], [row["assigned_id"] for row in result[4]]


class PatternIdentifiers(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.repo / "bank/sentence_patterns.md"
        self.path.parent.mkdir()
        for name, header in (("master_bank", MASTER_HEADER), ("mastered_items", MASTERED_HEADER)):
            self.path.with_name(name + ".csv").write_bytes(formal.serialize_csv([], header))
        self.text = "\n".join(card(n) for n in NUMBERS)
        self.path.write_text(self.text, encoding="utf-8")

    def test_append_through_rollover_and_resume_from_the_highest_id(self):
        self.assertEqual(writer._next_sp_id(""), "SP-001")
        self.assertEqual(writer._next_sp_id("## SP-999｜\n"), "SP-1000")
        text, assigned = append(card(998), NUMBERS)
        self.assertEqual(assigned, IDS)
        self.assertEqual(formal.validate_sentence_patterns_text(text)["ids"], ["SP-998", *IDS])
        self.assertEqual(writer._next_sp_id(card(1001) + card(999)), "SP-1002")
        self.assertEqual(writer._next_sp_id(card(9999)), "SP-10000")

    def test_all_readers_keep_the_same_card_boundaries_and_order(self):
        snapshot = formal.formal_snapshot(self.repo)
        self.assertEqual(snapshot["sentence_patterns"]["card_count"], 3)
        candidates = formal_model_review._formal_candidates(self.repo, {"formal_snapshot": snapshot})
        self.assertEqual([row["formal_id"] for row in candidates], IDS)
        current = learning_state._sentence_patterns(self.repo)
        self.assertEqual(list(current), IDS)
        for n, row in zip(NUMBERS, candidates, strict=True):
            self.assertEqual(row["item"], fields(n)["title"])
            self.assertEqual(current[f"SP-{n}"]["text"], card(n).strip())
            self.assertEqual([other for other in NUMBERS if f"frame-{other}" in row["text"]], [n])

    def test_selector_and_graph_do_not_borrow_fields_from_the_next_card(self):
        # A partial earlier card may not acquire the following card's skeleton.
        partial = self.text.replace("**骨架**：`frame-999`\n", "")
        self.path.write_text(partial, encoding="utf-8")
        choices = selector.parse_sp_cards(self.path)
        linked = graph.parse_sentence_patterns(self.path)
        for rows, key in ((choices, "ref"), (linked, "sp_id")):
            self.assertEqual([row[key] for row in rows], IDS)
            self.assertEqual([row["skeleton"] for row in rows], ["", "frame-1000", "frame-1001"])
        self.assertEqual(selector.select_sp(choices, "term-1000", [], 1)[0]["ref"], "SP-1000")
        self.path.write_text(self.text.replace("｜", "|"), encoding="utf-8")
        self.assertEqual([row["sp_id"] for row in graph.parse_sentence_patterns(self.path)], IDS)

    def test_merge_only_changes_the_requested_card_and_preserves_adjacent_bytes(self):
        for n in NUMBERS:
            with self.subTest(number=n):
                updated, changed = writer._merge_sp_card(self.text, f"SP-{n}",
                                                       {"use_count_increment": 3, "来源与示例": ["New source"]})
                self.assertTrue(changed)
                expected = fields(n)
                expected["use_count"] += 3
                expected["来源与示例"].append("New source")
                self.assertEqual(updated, self.text.replace(card(n), writer._render_sp_card(f"SP-{n}", expected)))
                self.assertEqual(formal.validate_sentence_patterns_text(updated)["ids"], IDS)

    def test_duplicate_ids_and_reused_long_titles_are_rejected(self):
        duplicate = card(1000) + card(1000)
        with self.assertRaisesRegex(ValidationError, "duplicate SP ids"):
            formal.validate_sentence_patterns_text(duplicate)
        with self.assertRaisesRegex(ValidationError, "not unique"):
            writer._merge_sp_card(duplicate, "SP-1000", {"use_count_increment": 1})
        with self.assertRaisesRegex(ValidationError, "duplicate title"):
            append(self.text, [1000])

    def test_current_schema_and_package_backed_actions_use_the_same_minimum_width(self):
        from tests.english_pipeline.test_formal_evidence_contract import FormalEvidenceTests
        fixture = FormalEvidenceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        schema = load_json(SCHEMA_DIR / "sol-actions-v2.schema.json")
        reserved = schema["$defs"]["spFields"]["properties"]["title"]["not"]["pattern"]
        branches = schema["properties"]["actions"]["items"]["oneOf"]
        rule, = [row["properties"]["existing_sp_id"]["pattern"] for row in branches if "existing_sp_id" in row["properties"]]

        def merge(identifier):
            fixture.validate("sentence_pattern_merge", [fixture.user], existing_sp_id=identifier,
                             additions={"use_count_increment": 1})

        for identifier in ("SP-001", *IDS, "SP-10000"):
            with self.subTest(identifier=identifier):
                self.assertTrue(re.fullmatch(rule, identifier))
                self.assertTrue(re.search(reserved, "Allocated " + identifier))
                merge(identifier)
                with self.assertRaisesRegex(ValidationError, "must not allocate"):
                    fixture.validate("sentence_pattern_append", [fixture.user],
                                     fields=dict(fields(999), title="Allocated " + identifier))
        for identifier in ("SP-1", "SP-99", "SP-1000X", "prefix-SP-1000"):
            self.assertIsNone(re.fullmatch(rule, identifier))
            with self.assertRaisesRegex(ValidationError, "existing_sp_id"):
                merge(identifier)
