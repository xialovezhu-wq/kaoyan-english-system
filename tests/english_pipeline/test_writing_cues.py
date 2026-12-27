"""Bounded writing lookups and recall checks against isolated synthetic records."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from english_pipeline import guided_points as points, writing_coach as coach, writing_workflow as workflow
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json
from english_pipeline.writing_author import binding_path
from english_pipeline.writing_personal import VERSION
from scripts import english_writing
from tests.english_pipeline import test_guided_input_contract as guided


SKILL = "writing_skill:reader_action"
SCRIPT = Path(english_writing.__file__)


class ReadingContextTests(TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory()))
        self.state = self.repo / "intake"

    def cli(self, *args):
        out = StringIO()
        with patch.object(sys, "argv", [str(SCRIPT), "memory", "--repo", str(self.repo), "context", *args]), \
                redirect_stdout(out):
            code = english_writing.main()
        self.assertEqual(code, 0, out.getvalue())
        return json.loads(out.getvalue())

    @staticmethod
    def lookup(*args, **kwargs):
        def item(key):
            return dict(key=key, audit={"status":"verified"}, summary_sha256="synthetic",
                        latest_observation=dict(episode_id="old", first_attempt="Prior answer",
                                                linked_keys=["word:unrequested"]))
        rows = [item(k) for k in kwargs["keys"]]
        return {"matched":[*rows, *rows, item("word:unrequested")]}

    def test_post_reading_only_queries_three_selected_points_combined(self):
        selected = [SKILL, "writing_skill:register", "word:reply"]
        with patch.object(coach, "query_memory_context", side_effect=self.lookup) as query, \
                patch("english_pipeline.reading_to_writing.reading_targets") as pool, \
                patch.object(coach, "recent_capture_context") as recents, \
                patch("english_pipeline.writing_habits.read_summary") as habits:
            result = self.cli("--reading-micro", "--key", SKILL, "--key", SKILL.upper(),
                              "--key", selected[1], "--shared", "word:Reply", "--shared", "word:other")
            self.assertEqual([k for call in query.call_args_list for k in call.kwargs["keys"]], selected)
            self.assertEqual([p["key"] for p in result["writing_points"] + result["shared_points"]], selected)
            self.assertEqual(result["shared_points"], [
                dict(key="word:reply", summary_sha256="synthetic", status="valid_reading_reference")])
            query.reset_mock()
            self.assertEqual(self.cli("--reading-micro")["writing_points"], [])
            protected = self.cli("--reading-micro", "--key", SKILL, "--phase", "open_assessment")
            self.assertEqual(protected["status"], "current_prompt_only")
            for reader in (query, pool, recents, habits):
                reader.assert_not_called()
        self.assertEqual(list(self.repo.iterdir()), [])

    def test_real_cli_without_a_selection_never_falls_back_to_a_legacy_route(self):
        # There is deliberately no valid index or habit journal in this fixture.
        path = self.state / "personal-summary/current.json"
        atomic_write_json(path, {"legacy_only":True})
        before = path.read_bytes()
        command = [sys.executable, "-B", str(SCRIPT), "memory", "--repo", str(self.repo), "context", "--reading-micro"]
        result = json.loads(subprocess.check_output(command, text=True))
        self.assertEqual(result["formal_write_count"], 0)
        self.assertEqual((result["writing_points"], result["shared_points"]), ([], []))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual([p for p in self.repo.rglob("*") if p.is_file()], [path])

    def test_bound_response_is_not_reused_after_a_revision_change(self):
        with patch.object(coach, "query_memory_context", side_effect=self.lookup) as query, \
                patch("english_pipeline.memory_query._state_identity", side_effect=[("old",), ("new",)]):
            result = self.cli("--reading-micro", "--key", SKILL, "--shared", "word:reply",
                              "--source", "S", "--unit", "U")
        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["writing_points"] + result["shared_points"], [])
        self.assertNotIn("Prior answer", json.dumps(result))
        for call in query.call_args_list:
            self.assertEqual((call.kwargs["source_id"], call.kwargs["unit_id"]), ("S", "U"))

    def test_unflagged_context_keeps_the_existing_lesson_entry(self):
        with patch.object(coach, "query_memory_context", return_value={"matched":[]}) as query, \
                patch("english_pipeline.reading_to_writing.reading_targets", return_value={"targets":[]}) as pool, \
                patch("english_pipeline.writing_habits.read_summary", return_value={"status":"empty"}) as habits:
            result = self.cli("--key", SKILL)
        self.assertEqual(query.call_args_list[0].kwargs["ids"], ["teaching-preferences"])
        self.assertIn("reading_practice", result)
        habits.assert_called_once()
        pool.assert_called_once()


class ReviewedEvidenceTests(TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory()))
        self.state = self.repo / "intake"
        self.pid = "EN-PKG-20261119-123456789ABC"
        self.path = self.state / "receipts/nightly/2026-11-19/receipt.json"
        binding = dict(message_id="draft", attempt_id="practice", stage="first_draft", point_key=SKILL)
        self.row = dict(event_id="ev", record_sha256="record", evidence_refs=[dict(package_id=self.pid)],
                        event=dict(writing_memory=dict(binding, original_sha256="original")))
        self.action = dict(writing_contract=VERSION, result="applied", assigned_id="ev",
                           learning_event_sha256="record", evidence_refs=[dict(package_id=self.pid)],
                           writing_binding=binding)
        self.receipt = dict(mode="apply", status="APPLIED", package_ids=[self.pid],
                            package_dispositions={self.pid:"completed"}, actions_sha256="a"*64,
                            manifest_sha256="b"*64, batch_id="synthetic", action_results=[self.action])
        atomic_write_json(self.path, self.receipt)
        review = dict(messages=[dict(message_id="draft", original_sha256="original", disposition="observed")])
        atomic_write_json(binding_path(self.state, "synthetic", "a"*64),
                          dict(manifest_sha256="b"*64, actions_sha256="a"*64, packages={self.pid:dict(review=review)}))

    def verify(self, rows, withdrawn=()):
        workflow.verify_reviewed_events(self.state, {self.pid}, rows, set(withdrawn))

    def test_review_receipt_cannot_lose_an_entire_observation(self):
        before = {p:p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}
        for actions in ([self.action], []):
            atomic_write_json(self.path, dict(self.receipt, action_results=actions))
            with patch.object(workflow.subprocess, "run") as reader, redirect_stdout(StringIO()) as output:
                code = workflow.main(["--repo", str(self.repo), "readback", "--package-id", self.pid])
            reader.assert_not_called()
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output.getvalue())["status"], "pending")
        atomic_write_json(self.path, self.receipt)
        self.assertEqual({p:p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}, before)

    def test_mismatched_draft_stage_receipt_or_package_cannot_supply_the_observation(self):
        for field in ("message_id", "attempt_id", "point_key", "stage", "original_sha256", "record_sha256", "package_id"):
            row = deepcopy(self.row)
            if field == "record_sha256":
                row[field] = "changed"
            elif field == "package_id":
                row["evidence_refs"][0][field] = "other"
            else:
                row["event"]["writing_memory"][field] = "changed"
            with self.subTest(field=field), self.assertRaises(ValidationError):
                self.verify([row])

    def test_replay_withdrawal_and_unrelated_receipts_do_not_restore_history(self):
        self.verify([self.row])
        self.action["result"] = "skipped"
        atomic_write_json(self.path, self.receipt)
        self.verify([self.row])
        self.verify([], withdrawn=["ev"])
        workflow.verify_reviewed_events(self.state, {"EN-PKG-20261119-987654321ABC"}, [], set())
        for change in (dict(mode="dry-run"), dict(package_dispositions={self.pid:"pending"})):
            atomic_write_json(self.path, dict(self.receipt, **change))
            self.verify([])


class RecallCueTests(TestCase):
    def setUp(self):
        case = self.case = guided.GuidedInputContract()
        self.addCleanup(case.doCleanups)
        case.setUp()

    def start(self, kind="function"):
        case = self.case
        case.post("point_control", control="pause")
        prompt = "请写一句，说明活动的截止日期。"
        spec = dict(case.spec, point_version="2", practice_id="SYN-zh", revision=case.current()["revision"],
                    target_kind=kind, question=prompt)
        if kind != "reading_judgment":
            target = dict(form="deadline", additional_targets=[dict(form="reply")], theme_items=[dict(span="museum"), dict(span="museums")])
            with patch("english_pipeline.reading_to_writing.bind_variant", return_value=(prompt, target)):
                case.command("start", dict(spec, reading_variant={"prompt_zh":prompt}))
        else:
            case.command("start", spec)
        raw = case.submit("I forgot.")
        packet = case.command("packet")
        decision = dict(case.decision(raw["text"], advance=False), action="scaffold")
        return dict(case.request(), packet_sha256=packet["packet_sha256"], decision=decision)

    def test_recall_one_chinese_chunk_only(self):
        request = self.start()
        saved = self.case.current()
        for cue in ("By when?", "请回忆。再写一个句子。", "日期怎么写？时间呢？", "日期\n时间",
                    "请回忆 Deadline。", "请回忆 Ｒｅｐｌｙ。", "请回忆 museum。", "请回忆 Museums。", "请写 the due date。",
                    "请回忆。\nAnd now translate the following sentence.", "请写 Museums account for twenty percent."):
            request["decision"]["next"]["question"] = cue
            with self.subTest(cue=cue), patch.object(sys, "stdin", StringIO(json.dumps(request))), \
                    patch.object(sys, "argv", [str(SCRIPT), "point", "apply", "--repo", str(self.case.repo),
                                              "--session", self.case.session]), redirect_stdout(StringIO()) as output:
                self.assertEqual(english_writing.main(), 1)
                self.assertIn("Recall", json.loads(output.getvalue())["detail"])
            self.assertEqual(self.case.current(), saved)
        request["decision"]["next"].update(question="截止日期怎么写？", purpose="parent_output")
        answer = self.case.command("apply", request)
        self.assertEqual(answer["point"]["question"]["purpose"], "prerequisite")
        self.assertEqual(self.case.command("apply", request)["id"], answer["id"])
        self.assertEqual(len(self.case.current()["micro"]["reviews"]), 1)

    def test_stale_packet_and_multiple_targets_fail_without_changing_the_saved_attempt(self):
        request = self.start()
        snapshot = self.case.current()
        request["decision"]["next"].update(question="截止日期怎么写？", criteria=["deadline", "deadline"])
        for stale in (False, True):
            if stale:
                request["decision"]["next"]["criteria"] = ["deadline"]
                request["packet_sha256"] = "0"*64
            with self.subTest(stale=stale), redirect_stdout(StringIO()) as output, \
                    patch.object(sys, "stdin", StringIO(json.dumps(request))):
                code = guided.cli.main(["apply", "--session", self.case.session, "--repo", str(self.case.repo)])
            self.assertEqual(code, 1)
            self.assertIn("stale" if stale else "Recall", json.loads(output.getvalue())["detail"])
            self.assertEqual(self.case.current(), snapshot)

    def test_reading_judgment_keeps_the_original_followup_contract(self):
        request = self.start("reading_judgment")
        result = self.case.command("apply", request)
        self.assertEqual(result["point"]["question"]["text"], "By when?")
