"""A linked capture may repeat words, but must not copy earlier source events."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline import current_unit
from english_pipeline.errors import IdempotencyConflict
from english_pipeline.packages import create_conversation_package
from english_pipeline.util import load_json


class SupplementScopeTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.repo / "intake"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.repo)}, clear=True))
        self.log = self.rollout("original")

    def rollout(self, session, *, ids=True):
        rows = [{"type": "session_meta", "payload": {"id": session}}]
        for turn in ("a", "b", "c"):
            rows.append({"type": "turn_context", "payload": {"turn_id": turn}})
            for role, kind in (("user", "input_text"), ("assistant", "output_text")):
                payload = {"type": "message", "role": role,
                           "content": [{"type": kind, "text": "Same synthetic words."}]}
                if ids:
                    payload["id"] = f"{turn}-{role}"
                rows.append({"type": "response_item", "timestamp": "2025-02-10T02:00:00Z", "payload": payload})
        path = self.repo / (session + ".jsonl")
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def args(self, start, end, *, log=None, parents=(), turns=()):
        log = log or self.log
        return current_unit.parser().parse_args([
            "--repo-root", str(self.repo), "--session-id", log.stem, "--rollout", str(log),
            "--start-line", str(start), "--end-line", str(end), "--unit-id", "S01",
            "--source-kind", "user_provided", "--answer-exposure", "answer_free",
            "--source-text", "Synthetic sentence.",
            *[value for pid in parents for value in ("--supplement-of", pid)],
            *[value for turn in turns for value in ("--turn-id", turn)],
        ])

    def capture(self, start, end, **options):
        return current_unit.run(self.args(start, end, **options))

    def snapshot(self):
        return {path.relative_to(self.repo): path.read_bytes() if path.is_file() else None
                for path in self.repo.rglob("*")}

    def assert_conflict(self, args, parent_id, reason="supplement overlaps"):
        before = self.snapshot()
        with patch.object(current_unit, "collect_attachments") as attachments, \
                patch.object(current_unit, "create_conversation_package") as capture, \
                self.assertRaisesRegex(IdempotencyConflict, reason) as raised:
            current_unit.run(args)
        self.assertIn(parent_id, str(raised.exception))
        attachments.assert_not_called()
        capture.assert_not_called()
        self.assertEqual(before, self.snapshot())

    def test_inclusive_overlap_at_either_edge_and_full_copy_stop_before_writes(self):
        pid = self.capture(6, 7)["package_id"]
        for start, end in ((3, 6), (7, 9), (3, 10), (6, 7), (6, 10)):
            with self.subTest(start=start, end=end):
                self.assert_conflict(self.args(start, end, parents=[pid]), pid)

    def test_equal_words_in_new_events_and_exact_supplement_replay_are_valid(self):
        parent = self.capture(3, 4)
        pid = parent["package_id"]
        child = self.capture(6, 7, parents=[pid])
        root = Path(child["package_path"])
        source = load_json(root / "source.json")["identity"]
        self.assertEqual(source["prior_package_ids"], [pid])
        self.assertEqual(source["prior_package_sha256s"], {pid: parent["package_sha256"]})
        messages = load_json(root / "conversation.json")["messages"]
        self.assertEqual([m["message_id"] for m in messages], ["b-user", "b-assistant"])
        before = self.snapshot()
        replay = self.capture(6, 7, parents=[pid])
        self.assertEqual((replay["status"], replay["package_id"]), ("idempotent_noop", child["package_id"]))
        self.assertEqual(self.snapshot(), before)

    def test_same_coordinates_and_message_ids_in_another_session_are_distinct(self):
        pid = self.capture(3, 4)["package_id"]
        other = self.rollout("different")
        child = self.capture(3, 4, log=other, parents=[pid])
        self.assertEqual(child["status"], "created")
        self.assertNotEqual(child["package_id"], pid)

    def test_retry_cannot_expand_a_sealed_selection_over_its_parent(self):
        parent = self.capture(6, 7)["package_id"]
        child = self.capture(3, 4, parents=[parent])
        self.assert_conflict(self.args(3, 9, parents=[parent]), child["package_id"],
                             "supplement selection differs")

    def test_discontinuous_turn_selection_checks_events_instead_of_the_enclosing_range(self):
        pid = self.capture(6, 7)["package_id"]
        child = self.capture(3, 10, turns=["a", "c"], parents=[pid])
        messages = load_json(Path(child["package_path"]) / "conversation.json")["messages"]
        self.assertEqual([m["metadata"]["rollout_line"] for m in messages], [3, 4, 9, 10])

    def test_later_named_parent_is_checked_even_if_the_first_parent_is_disjoint(self):
        first = self.capture(3, 4)["package_id"]
        second = self.capture(6, 7)["package_id"]
        self.assert_conflict(self.args(7, 10, parents=[first, second]), second)

    def parent_message(self, log, message_id, line):
        _, parent = create_conversation_package(self.state, {
            "capture_mode": "independent_unit", "thread_ref": "codex-thread:" + log.stem,
            "idempotency_key": "imported", "segment_key": "imported",
            "occurred_at": "2025-02-10T02:00:00Z",
            "source": {"source_kind": "user_provided", "answer_exposure": "answer_free", "sentence_id": "S01"},
            "conversation": [{"role": "user", "message_id": message_id, "content": "Same synthetic words.",
                              "metadata": {"turn_id": "b", "rollout_line": line}}],
        })
        return parent["package_id"]

    def test_original_message_id_matches_even_when_its_export_line_moved(self):
        pid = self.parent_message(self.log, "b-user", 40)
        self.assert_conflict(self.args(6, 7, parents=[pid]), pid)

    def test_different_explicit_ids_are_not_matched_by_line_or_text(self):
        pid = self.parent_message(self.log, "other-event", 6)
        self.assertEqual(self.capture(6, 7, parents=[pid])["status"], "created")

    def test_native_line_fallback_matches_only_the_same_original_event(self):
        log = self.rollout("no-ids", ids=False)
        pid = self.parent_message(log, "b:line-6", 6)
        self.assert_conflict(self.args(6, 7, log=log, parents=[pid]), pid)
        self.assertEqual(self.capture(9, 10, log=log, parents=[pid])["status"], "created")
