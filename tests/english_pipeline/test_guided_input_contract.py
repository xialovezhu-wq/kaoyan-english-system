"""Synthetic, isolated checks of the course coach input and learner display."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from english_pipeline import guided_point_cli as cli, guided_points as points
from english_pipeline import writing_practice as practice, writing_workspace as workspace
from english_pipeline.errors import ValidationError
from english_pipeline.util import file_sha256, object_sha256, text_sha256
from english_pipeline.writing_sources import Transcript


class GuidedInputContract(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo, self.home = base / "repo", base / "home"
        self.runtime = self.repo / ".writing-reader"
        self.skill = self.home / ".codex/skills/kaoyan-english-intensive-reading"
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), CODEX_HOME=str(self.home / ".codex"),
                                     KAOYAN_ENGLISH_GUIDED_POINTS="on", KAOYAN_ENGLISH_MICRO_WRITING="on"))
        os.environ.pop("KAOYAN_ENGLISH_ACTIVE_SKILL", None)
        self.enterContext(patch("english_pipeline.article_workspace.RUNTIME", self.runtime))
        self.enterContext(patch.object(cli, "RUNTIME", base / "installed-reader"))
        self.session = str(uuid4())
        self.key = cli.workspace_key(self.session)
        source = dict(message_id="synthetic-source", role="user", content="Set a deadline.")
        self.transcript = Transcript("codex", self.session, [source], "synthetic", [], native=self.session)
        self.enterContext(patch("english_pipeline.writing_sources.read_source", return_value=self.transcript))
        self.spec = dict(lesson_id="SYN-lesson", lesson_point_id="SYN-deadline", point_version="1", rubric_version="1",
                    practice_id="SYN-practice", goal=source["content"], target_kind="function",
                    target_skill_id="writing_skill:reader_action", question="Ask for a reply by a deadline.",
                    source=dict(kind="reported_video", link=self.session, message_id=source["message_id"],
                                sha256=text_sha256(source["content"]), excerpt=source["content"]),
                    criteria={"deadline": dict(description="Names a deadline.", required=True, evidence="meaning")},
                    prerequisites=["SYN-time"], qualified_variants=["Time first.", "Time last."],
                    counterexamples=["Hidden counterexample."])
        points.begin(self.repo, self.runtime, self.key, self.spec, self.session)

    def current(self):
        return workspace.current(self.runtime, self.key)

    def request(self):
        state = self.current()
        return dict(attempt_id=state["attempt_id"], revision=state["revision"], action_id=str(uuid4()))

    def command(self, op, payload=None, *flags):
        out = StringIO()
        with patch("sys.stdin", StringIO(json.dumps(payload))), redirect_stdout(out):
            code = cli.main([op, "--repo", str(self.repo), "--session", self.session, *flags])
        self.assertEqual(code, 0, out.getvalue())
        return json.loads(out.getvalue())

    def post(self, kind, *, raw=None, **values):
        return practice.operate(self.repo, self.runtime, self.key, dict(self.request(), kind=kind, **values),
                                coach=kind in {"point_turn", "point_decision"},
                                native={"_turn": raw} if raw else None)

    def submit(self, text, feedback_id=None):
        question = points.current_question(self.current()["micro"]["guided"])
        self.post("question_seen", question_id=question["id"], question_sha256=text_sha256(question["text"]),
                  feedback_id=feedback_id)
        self.post("submit", question_id=question["id"], text=text, medium="typed")
        return self.current()["micro"]["guided"]["incoming"]

    @staticmethod
    def decision(text, *, advance=True):
        return dict(kind="answer", action="advance" if advance else "repair", feedback="Check the time.",
                    criteria={"deadline": dict(status="met" if advance else "not_met", reason="Time checked.", quote=text)},
                    reason="Review the deadline.", strategy="check_time",
                    next=None if advance else dict(criteria=["deadline"], question="By when?", expected="A time."))

    def apply(self, raw, decision):
        packet = points.unclassified(self.current(), raw)
        return self.post("point_turn", raw=raw, decision=decision, packet_sha256=packet["packet_sha256"])

    def test_no_skill_packet_turn_binding_and_learner_projection(self):
        raw = self.submit("Reply by Friday.")
        packet = self.command("packet")
        turn = self.command("turn", self.request())
        self.assertEqual(packet, turn)
        self.assertEqual(packet["answer"], raw["text"])
        self.assertEqual(packet["instructions_sha256"], text_sha256(packet["instructions"]))
        contract = packet["decision_contract"]
        self.assertEqual(contract["ratings"], list(points.RATINGS))
        self.assertEqual(contract["classroom_statuses"], list(points.STATUSES))
        self.assertEqual(set(contract["actions"]), {*points.FOLLOW, "advance"})
        self.assertIn("clarify_intent", contract["controls"])
        self.assertIn("quote", contract["criterion"]["required"])
        self.assertIn("response_id", contract["criterion"]["optional"])
        self.assertNotIn("path", packet["writing_habits"])
        self.assertEqual(packet["writing_habits"]["status"], "empty")
        binding = self.command("binding")
        self.assertTrue(binding["loaded"])
        self.assertTrue(all(Path(r["path"]).is_file() and file_sha256(Path(r["path"])) == r["sha256"]
                            for r in binding["loaded"]))
        self.assertNotIn(".md", json.dumps(binding))
        self.assertFalse(list(self.repo.rglob("*.md")))
        projection = json.dumps(workspace.projection(self.repo, self.runtime, self.key))
        for hidden in ("Hidden counterexample.", "decision_contract", "instructions_sha256", "qualified_variants"):
            self.assertNotIn(hidden, projection)
        self.assertIn("Ask for a reply by a deadline.", projection)

    def test_installed_reference_and_explicit_override_remain_optional(self):
        for skill in (self.skill, self.home / "custom"):
            if skill != self.skill:
                os.environ["KAOYAN_ENGLISH_ACTIVE_SKILL"] = str(skill)
            ref = skill / "references/guided-course-points.md"
            ref.parent.mkdir(parents=True)
            ref.write_bytes(("Synthetic " + skill.name + "\r\n").encode())
            contract = cli.coach_contract(self.repo)
            self.assertEqual(contract["instructions"].encode(), ref.read_bytes())
            self.assertEqual(contract["instructions_sha256"], file_sha256(ref))
            loaded = self.command("binding")["loaded"]
            self.assertIn(dict(path=str(ref.resolve()), sha256=file_sha256(ref)), loaded)
        os.environ["KAOYAN_ENGLISH_ACTIVE_SKILL"] = str(self.home / "absent")
        self.assertNotIn("Synthetic", cli.coach_contract(self.repo)["instructions"])

    def test_legacy_submitted_packet_retains_history_and_only_delivered_examples(self):
        first = self.submit("Reply soon.")
        reply = dict(self.decision(first["text"], advance=False), example="Please reply by Saturday.")
        reply["next"]["purpose"] = "prerequisite"
        event = self.apply(first, reply)
        state = self.current()
        question = points.current_question(state["micro"]["guided"])
        upcoming = dict(first, id="preview", text=reply["example"], sha256=text_sha256(reply["example"]),
                        question_id=question["id"])
        before_delivery = points.unclassified(state, upcoming)
        self.assertEqual(before_delivery["help_exposure"], [])
        self.assertEqual(before_delivery["production_origin"], "human_revision")
        second = self.submit("Friday.", event["id"])
        state = self.current()
        incoming = points.unclassified(state, second)
        self.assertEqual(incoming["help_exposure"], [dict(support="example", text=reply["example"])])
        self.assertEqual(incoming["previous_answers"][0]["response_id"], first["id"])
        self.assertEqual(incoming["previous_answers"][0]["medium"], "typed")
        self.assertEqual(incoming["previous_answers"][0]["verification"], "as_submitted")
        micro = state["micro"]
        guided = micro["guided"]
        guided.pop("incoming")
        draft = dict(second, conditions=dict(production_origin=incoming["production_origin"]))
        micro["drafts"].append(draft)
        points.recorded_submission(micro, draft, second)
        packet = points.packet(state)
        self.assertEqual(packet["packet_sha256"], object_sha256({k: v for k, v in packet.items() if k != "packet_sha256"}))
        self.assertEqual(packet["question_status"], "answered")
        for key in ("binding", "prior", "previous_answers", "help_exposure", "question_purpose",
                    "classroom_status", "task_scope", "production_origin"):
            self.assertEqual(packet[key], incoming[key], key)
        self.assertEqual(packet["task_scope"]["prerequisites"], ["SYN-time"])
        self.assertEqual(packet["question_purpose"], "prerequisite")
        decision = self.decision(second["text"])
        decision.pop("kind")  # Existing point_decision callers submit an already-classified answer.
        decision["criteria"]["deadline"].update(also_demonstrates_full_output=True)
        for item in (dict(decision, extra=True), dict(decision, kind="control"), dict(decision, control="skip")):
            with self.subTest(item=item), self.assertRaises(ValidationError):
                points.decide(micro, state, dict(decision=item, packet_sha256=packet["packet_sha256"]),
                              dict(id="invalid", at=second["at"]))
        self.assertEqual(points.decide(micro, state, dict(decision=decision, packet_sha256=packet["packet_sha256"]),
                                       dict(id="review", at=second["at"]))["status"], "ready_for_next")

    def test_mixed_or_extra_fields_cannot_commit_an_answer_or_control(self):
        raw = self.submit("Reply soon.")
        valid = self.decision(raw["text"], advance=False)
        control = dict(kind="control", control="explain", feedback="A deadline gives a time limit.")
        cases = [dict(valid, control="skip"), dict(valid, unknown=True), dict(control, response_result="met"),
                 dict(control, criteria={}), dict(control, next=None), dict(control, extra="unexpected"),
                 dict(valid, next=dict(valid["next"], second_question="Another?")), dict(valid, kind="control")]
        for key, value in (("extra", True), ("also_demonstrates_full_output", "false")):
            item = deepcopy(valid)
            item["criteria"]["deadline"][key] = value
            cases.append(item)
        initial = self.current()
        for decision in cases:
            with self.subTest(decision=decision), self.assertRaises(ValidationError):
                self.apply(raw, decision)
            self.assertEqual(self.current(), initial)
        self.apply(raw, dict(control, example="Reply by noon."))
        micro = self.current()["micro"]
        self.assertEqual(micro["drafts"], [])
        self.assertEqual(micro["reviews"], [])
        self.assertEqual(micro["guided"]["control_events"][-1]["kind"], "explain")

    def test_native_latest_binds_delivery_and_replay_without_a_reference(self):
        state = self.current()
        question = points.current_question(state["micro"]["guided"])
        stamp = state["micro"]["opened_at"]
        self.transcript.messages.extend([
            dict(message_id="sent", role="assistant", content=question["text"], created_at=stamp),
            dict(message_id="answer", role="user", content="Please reply by Friday.", created_at=stamp),
        ])
        packet = self.command("turn", None, "--latest")
        self.assertEqual(packet["question_status"], "sent")
        self.assertEqual(packet["binding"]["response_id"], "answer")
        req = dict(packet["apply_request"], decision=self.decision(packet["answer"]), packet_sha256=packet["packet_sha256"])
        receipt = self.command("apply", req)
        self.assertEqual(receipt["point"]["status"], "ready_for_next")
        self.assertEqual(self.command("apply", req)["id"], receipt["id"])
        self.assertTrue(self.command("turn", None, "--latest")["already_reviewed"])
        self.assertEqual(len(self.current()["micro"]["reviews"]), 1)

    def test_retained_earlier_response_unicode_offset_and_real_optional_fields(self):
        self.post("point_control", control="pause")
        spec = deepcopy(self.spec)
        spec["criteria"]["reply"] = dict(description="Asks for a reply.", required=True, evidence="meaning")
        spec.update(point_version="2", practice_id="SYN-retry", revision=self.current()["revision"])
        points.begin(self.repo, self.runtime, self.key, spec, self.session)
        first = self.submit("📅 Friday Friday")
        initial = self.decision("Friday", advance=False)
        initial["criteria"]["deadline"]["status"] = "met"
        initial["criteria"]["reply"] = dict(status="not_met", reason="No request.", quote=first["text"])
        initial["next"] = dict(criteria=["reply"], question="Request a response.", expected="A request.")
        with self.assertRaises(ValidationError):
            self.apply(first, initial)
        initial["criteria"]["deadline"]["offset"] = 9
        self.apply(first, initial)
        second = self.submit("Please reply.")
        final = dict(self.decision("Friday"), response_result="met")
        final["criteria"]["reply"] = dict(status="met", reason="Direct request.", quote=second["text"])
        final["criteria"]["deadline"].update(offset=9, response_id="unrelated")
        with self.assertRaises(ValidationError):
            self.apply(second, final)
        final["criteria"]["deadline"]["response_id"] = first["id"]
        self.apply(second, final)
        verdict = self.current()["micro"]["guided"]["decisions"][-1]
        self.assertEqual(verdict["criteria"]["deadline"]["response_id"], first["id"])
        self.assertEqual(verdict["criteria"]["deadline"]["anchor"]["offset"], 9)
        self.assertEqual(verdict["status"], "ready_for_next")

    def test_repeated_gap_needs_a_changed_strategy(self):
        first = self.submit("Soon.")
        self.apply(first, self.decision(first["text"], advance=False))
        second = self.submit("Whenever.")
        follow = dict(self.decision(second["text"], advance=False), same_gap_as=first["id"])
        follow["next"]["question"] = "Give a specific day."
        with self.assertRaises(ValidationError):
            self.apply(second, follow)
        follow["strategy"] = "name_a_day"
        self.apply(second, follow)
        self.assertEqual(points.state_view(self.current())["question"]["status"], "planned")
