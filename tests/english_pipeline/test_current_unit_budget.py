"""Invalid save requests must fail without discovering or scanning a transcript."""
from contextlib import redirect_stdout
from io import StringIO
from itertools import combinations
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import current_unit
from english_pipeline.util import load_json


class CurrentUnitBudgetTests(unittest.TestCase):
    fields = {"--unit-id": "S01", "--source-kind": "user_provided", "--answer-exposure": "answer_free"}

    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state = self.repo / "intake"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.repo), "CODEX_THREAD_ID": "budget"}, clear=True))
        self.log = self.repo / "synthetic.jsonl"
        rows = [{"type": "session_meta", "payload": {"id": "budget"}}]
        for turn in ("first", "second"):
            rows.append({"type": "turn_context", "payload": {"turn_id": turn}})
            for role, kind in (("user", "input_text"), ("assistant", "output_text")):
                rows.append({"type": "response_item", "timestamp": "2025-04-10T10:00:00Z",
                             "payload": {"id": turn + "-" + role, "type": "message", "role": role,
                                         "content": [{"type": kind, "text": "Synthetic message."}]}})
        self.log.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def invoke(self, *flags, code=0):
        output = StringIO()
        with redirect_stdout(output):
            status = current_unit.main(["--repo-root", str(self.repo), *flags])
        self.assertEqual(status, code, output.getvalue())
        return json.loads(output.getvalue())

    def supplied(self, missing=()):
        return [item for name, value in self.fields.items() if name not in missing for item in (name, value)]

    def assert_no_history(self, *flags):
        with patch.object(current_unit, "locate_rollout") as locate, \
                patch.object(current_unit, "read_messages") as read, \
                patch.object(current_unit, "_source_for_save") as source, \
                patch.object(current_unit, "create_conversation_package") as create:
            result = self.invoke(*flags, code=2)
            for operation in (locate, read, source, create):
                operation.assert_not_called()
        self.assertEqual(result["status"], "capture_pending")
        self.assertEqual(result["formal_write_count"], 0)
        return result["message"]

    def test_each_omission_names_only_missing_flags_without_looking_up_history(self):
        for size in range(1, len(self.fields) + 1):
            for missing in combinations(self.fields, size):
                for route in ([], ["--rollout", str(self.log)]):
                    with self.subTest(missing=missing, explicit_rollout=bool(route)):
                        message = self.assert_no_history(
                            "save", *route, "--start-line", "3", "--source-id", "SYN-material",
                            "--source-text", "Synthetic source.", *self.supplied(missing),
                        )
                        self.assertEqual(message, "save requires explicit " + ", ".join(missing))
        self.assertFalse(self.state.exists())

    def test_invalid_budget_and_missing_bounds_are_known_before_discovery(self):
        self.assertIn("budget-ms", self.assert_no_history(*self.supplied(), "--start-line", "3", "--budget-ms", "0"))
        self.assertIn("start-line", self.assert_no_history(*self.supplied()))
        self.assertFalse(self.state.exists())

    def test_prepare_still_finds_the_latest_user_without_any_save_fields(self):
        with patch.object(current_unit, "locate_rollout", return_value=self.log) as locate:
            result = self.invoke("prepare")
            locate.assert_called_once_with("budget")
        self.assertEqual((result["status"], result["end_line"]), ("prepared", 6))
        self.assertEqual([row["line"] for row in result["messages"]], [3, 4, 6])
        self.assertEqual(result["capture_write_count"], 0)
        self.assertFalse(self.state.exists())

    def test_turn_selection_and_default_local_save_survive_an_incomplete_retry(self):
        # No action, session flag, start line, end line, review route or prepared article.
        options = ["--rollout", str(self.log), "--turn-id", "first", "--source-text", "Synthetic source."]
        saved = self.invoke(*options, *self.supplied())
        root = Path(saved["package_path"])
        self.assertEqual(saved["status"], "created")
        self.assertEqual(load_json(root / "source.json")["identity"]["review_route"], "local")
        messages = load_json(root / "conversation.json")["messages"]
        self.assertEqual([row["message_id"] for row in messages], ["first-user", "first-assistant"])
        before = {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}
        self.assertEqual(self.assert_no_history(*options, *self.supplied(["--answer-exposure"])),
                         "save requires explicit --answer-exposure")
        replay = self.invoke(*options, *self.supplied())
        self.assertEqual((replay["status"], replay["package_id"]), ("idempotent_noop", saved["package_id"]))
        self.assertEqual(before, {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()})
