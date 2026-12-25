"""Synthetic writing evidence through the reader, Capture and local review boundaries."""
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from english_pipeline import guided_point_cli, guided_points as points, writing_contract, writing_personal
from english_pipeline import writing_practice as practice, writing_practice_evidence as evidence
from english_pipeline import writing_sessions as sessions, writing_workspace as workspace
from english_pipeline.errors import ValidationError
from english_pipeline.learning_state import validate_learning_event
from english_pipeline.packages import package_records, validate_evidence_refs
from english_pipeline.util import atomic_write_json, file_sha256, load_json, object_sha256, text_sha256
from english_pipeline.web_review import package_root
from english_pipeline.writing_sources import Transcript
from tests.english_pipeline.cold_fixture import install_cold_fixture


SKILL = "writing_skill:reader_action"
FIRST = "Please send your reply."
REVISED = "Please send your reply by Friday."


class WritingEvidenceProperties(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        install_cold_fixture(self, root)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.runtime = self.repo / ".writing-reader"
        self.state = self.repo / "intake"
        self.enterContext(patch("english_pipeline.article_workspace.RUNTIME", self.runtime))
        self.enterContext(patch.dict("os.environ", KAOYAN_ENGLISH_GUIDED_POINTS="on", KAOYAN_ENGLISH_MICRO_WRITING="on"))
        self.session = str(UUID(int=1))
        self.key = guided_point_cli.workspace_key(self.session)
        self.ids = count(100)
        for owner in (practice, points):
            self.enterContext(patch.object(owner, "uuid4", lambda: UUID(int=next(self.ids))))
        clock = count()
        start = datetime(2026, 1, 6, 2, tzinfo=timezone.utc)
        self.enterContext(patch.object(practice, "now", lambda: (start + timedelta(seconds=next(clock))).isoformat()))

    def current(self):
        return workspace.current(self.runtime, self.key)

    def post(self, kind, *, coach=False, native=None, **data):
        current = self.current()
        request = dict(kind=kind, action_id=str(UUID(int=next(self.ids))),
                       attempt_id=current["attempt_id"], revision=current["revision"], **data)
        result = practice.operate(self.repo, self.runtime, self.key, request, coach=coach, native=native)
        return result["id"]

    def capture(self, states, extras=(), *, omit_opening=False):
        tr = Transcript("codex", self.session, [], "synthetic", [], native=self.session)
        evidence.visible_rows(self.repo, tr)
        for i, state in enumerate(states):
            rows = [r for r in tr.messages if r["metadata"]["display_attempt_id"] == state["attempt_id"]]
            material = evidence.material(self.repo, tr, state)
            attachments = material["attachments"] + list(extras)
            if i % 2:
                attachments.reverse()
            first = next(r for r in rows if r["role"] == "user") if omit_opening else rows[0]
            sessions.register_unit(self.repo, self.state, tr, first=first["message_id"], stop=rows[-1]["message_id"],
                                   task=material["task_id"], prompt=material["prompt"],
                                   origin=material["origin"], attachments=attachments)
        result = sessions.checkpoint(self.repo, self.state, tr, closing=True)
        self.assertEqual((result["status"], result["formal_write_count"]), ("saved", 0))
        self.assertEqual(len(result["packages"]), len(states))
        return [package_root(self.state, self.repo, rec["package_id"]) for rec in result["packages"]]

    def lesson(self):
        clip = self.repo / "synthetic.mp4"
        clip.write_bytes(b"synthetic lesson identity only")
        point = dict(lesson_point_id="SYN-deadline", point_version="1", rubric_version="1",
                     goal="Specify when the reader should reply.", target_kind="function", target_skill_id=SKILL,
                     question="Ask a guest to reply by a deadline.",
                     criteria={"deadline": dict(description="Includes a deadline.", required=True, evidence="meaning")},
                     qualified_variants=["Lead with the time.", "End with the time."],
                     counterexamples=["No deadline."])
        lesson = writing_contract.lesson(self.repo, dict(
            lesson_id="SYN-invitation", course="Synthetic letters", section="Invitations", goal=point["goal"],
            source_id="SYN-clip", task_profile="kaoyan_i_practical", points=[point],
            video_material={"path": str(clip), "sha256": file_sha256(clip)}))
        sha = object_sha256(lesson)
        atomic_write_json(workspace.lesson_file(self.repo, sha), lesson)
        return dict(point, lesson_id=lesson["lesson_id"], source=dict(kind="registered_lesson", lesson_sha256=sha))

    def answer(self, text, met, feedback_id=None):
        q = points.current_question(self.current()["micro"]["guided"])
        self.post("question_seen", question_id=q["id"], question_sha256=text_sha256(q["text"]), feedback_id=feedback_id)
        self.post("submit", question_id=q["id"], text=text, medium="typed")
        state = self.current()
        raw = state["micro"]["guided"]["incoming"]
        packet = points.unclassified(state, raw)
        decision = dict(kind="answer", action="advance" if met else "repair", feedback="Review the time.",
                        criteria={"deadline": dict(status="met" if met else "not_met", quote=text, reason="Time checked.")},
                        reason="Check the requested deadline.", strategy="check_time",
                        next=None if met else dict(criteria=["deadline"], question="When should the guest reply?",
                                                   expected="A time limit."))
        payload = dict(coach=True, native={"_turn": raw}, packet_sha256=packet["packet_sha256"], decision=decision)
        receipt = self.post("point_turn", **payload)
        # A replay with a new action ID still identifies the same original response.
        saved = self.current()
        self.assertEqual(self.post("point_turn", **payload), receipt)
        with self.assertRaises(ValidationError):
            self.post("point_turn", **{**payload, "decision": dict(decision, feedback="A different review.")})
        self.assertEqual(self.current(), saved)
        return receipt

    def test_controls_and_answers_follow_the_same_display_attempt_across_redos(self):
        spec = self.lesson()
        states, older = [], []
        for practice_id in ("SYN-first", "SYN-redo"):
            request = dict(spec, practice_id=practice_id, revision=states[-1]["revision"] if states else None)
            opened = points.begin(self.repo, self.runtime, self.key, request, self.session)
            self.assertNotEqual(opened["attempt_id"], practice_id)
            self.post("point_control", control="acknowledge")
            older.append(evidence.material(self.repo, None, self.current())["attachments"][-1])
            first = self.answer(FIRST, False)
            self.post("point_control", control="watched")
            self.answer(REVISED, True, first)
            self.post("point_control", control="acknowledge")
            states.append(self.current())

        self.assertNotEqual(states[0]["attempt_id"], states[1]["attempt_id"])
        self.assertEqual(practice.report(self.runtime, self.key)["current"]["offered"], 0)
        for state, root in zip(states, self.capture(states, older), strict=True):
            with self.subTest(practice=state["micro"]["guided"]["practice_id"]):
                users = [r for r in load_json(root / "conversation.json")["messages"] if r["role"] == "user"]
                proofs = [evidence.from_capture(root, message) for message in users]
                self.assertEqual(len(proofs), 5)
                self.assertTrue(all(p is not None and "lesson_point" in p for p in proofs))
                points_seen = [p["lesson_point"] for p in proofs]
                self.assertEqual({p["practice_ref"] for p in points_seen}, {object_sha256(state["attempt_id"])})
                self.assertEqual(len({p["observation_id"] for p in proofs}), 5)
                question_ids = [q["id"] for q in state["micro"]["guided"]["questions"]]
                self.assertEqual([p["question_id"] for p in points_seen],
                                 [question_ids[0]] * 2 + [question_ids[1]] * 3)
                self.assertEqual([p["response_sha256"] for p in points_seen],
                                 [text_sha256(user["content"]) for user in users])
                self.assertEqual([p["action"] for p in points_seen],
                                 ["acknowledge", "repair", "watched", "advance", "acknowledge"])
                self.assertEqual([p["criteria"] for p in points_seen],
                                 [{}, {"deadline": "not_met"}, {"deadline": "not_met"},
                                  {"deadline": "met"}, {"deadline": "met"}])
                self.assertEqual([p["remaining"] for p in points_seen], [[], ["deadline"], ["deadline"], [], []])
                self.assertEqual([p["target_result"] for p in proofs],
                                 ["not_applicable", "not_met", "not_applicable", "met", "not_applicable"])
                self.assertEqual([p["production_origin"] for p in proofs],
                                 ["unknown", "human_initial", "unknown", "human_revision", "unknown"])
                for p in proofs:
                    self.assertEqual((p["eligibility"], p["open_task_transfer_observed"]), ("ineligible", False))
                for message in users:
                    with self.assertRaises(ValidationError):
                        evidence.from_capture(root, dict(message, content=message["content"] + "!"))
                other, = [s["attempt_id"] for s in states if s["attempt_id"] != state["attempt_id"]]
                for wrong_id in (other, state["micro"]["guided"]["practice_id"]):
                    wrong = dict(users[1]["metadata"], display_attempt_id=wrong_id)
                    with self.assertRaises(ValidationError):
                        evidence.from_capture(root, dict(users[1], metadata=wrong))

    def test_protected_review_cannot_turn_a_control_into_work_or_relabel_a_revision(self):
        points.begin(self.repo, self.runtime, self.key, dict(self.lesson(), practice_id="SYN-review"), self.session)
        control = self.post("point_control", control="time_elapsed")
        feedback = self.answer(FIRST, False)
        self.answer(REVISED, True, feedback)
        root, = self.capture([self.current()])
        documents = package_records(self.state, "2026-01-06")
        users = [r for r in load_json(root / "conversation.json")["messages"] if r["role"] == "user"]
        self.assertEqual([u["content"] for u in users[1:]], [FIRST, REVISED])
        self.assertEqual(users[0]["message_id"], "WRUI-" + control)

        def review(user, stage, outcome, help_level, refs=()):
            action = writing_personal.make_action(self.repo, self.state, dict(
                package_id=root.name, message_id=user["message_id"], point_key=SKILL, stage=stage,
                outcome=outcome, hint_dependence=help_level, finding="Synthetic observation.",
                next_check="Check the deadline.", feedback=list(refs)))
            resolved = validate_evidence_refs(action["evidence_refs"], documents)
            return validate_learning_event(action["event"], resolved, study_date="2026-01-06", package_documents=documents)

        refs = [{"package_id": root.name, "message_id": "WRUI-" + feedback}]
        self.assertEqual(review(users[0], "acknowledgment", "unresolved", "not_observed"), "protected")
        self.assertEqual(review(users[1], "first_draft", "incorrect", "none"), "protected")
        self.assertEqual(review(users[2], "revision", "correct", "hint", refs), "protected")
        for i, stage, outcome, level, feedback_refs in [
            (0, "first_draft", "unresolved", "not_observed", []),
            (1, "first_draft", "correct", "none", []),
            (2, "first_draft", "correct", "hint", refs),
            (2, "revision", "correct", "none", []),
            (2, "revision", "correct", "hint", []),
        ]:
            with self.subTest(row=i, stage=stage, level=level), self.assertRaises(ValidationError):
                review(users[i], stage, outcome, level, feedback_refs)
        self.assertFalse((self.repo / "bank/learning_events.jsonl").exists())

    def start_note(self, label, previous=None):
        context = "original" if label == "same_context" else label
        target = "original" if label == "same_prompt" else label
        prompt = f"Write to the {target} group about a proposed visit."
        task = dict(task_id="SYN-" + label, task_version="1", rubric_version="1", task_type="genre",
                    task_genre="letter", target_skill_id=SKILL, target_description="Ask for a reply with a deadline.",
                    mode="open" if previous else "training", previous_attempt=previous, prompt=prompt,
                    context_id=context, context_basis="Visit for " + context, task_relation="new_context",
                    observed_scope_complete=True, opportunity="applicable", opportunity_reason="A reply is needed.",
                    success_criteria={"deadline": "A reply deadline is clear."},
                    surfaces={k: dict(text=prompt if k == "prompt" else "", cue="none", support="none")
                              for k in ("prompt", "sidebar", "adjacent")})
        revision = self.current()["revision"] if previous else None
        return practice.start(self.repo, self.runtime, self.key, dict(task=task, expected_revision=revision))["attempt_id"]

    def assessed_note(self, text, status, parent=None):
        uid = self.post("submit", text=text, base_draft=parent)
        anchor = dict(draft_id=uid, draft_sha256=text_sha256(text), quote=text)
        review = dict(reviewer="synthetic", rubric_version="1", target_skill_id=SKILL, language_findings=[],
                      criteria={"deadline": dict(status=status, reason="Time checked.", anchor=anchor)})
        self.post("assess", coach=True, draft_id=uid, review=review)
        return uid

    def test_only_a_fresh_unassisted_first_draft_can_observe_transfer(self):
        original = self.start_note("original")
        self.post("submit", text=FIRST, base_draft=None)
        # Same written result under different histories must have different attribution.
        cases = [
            ("fresh", "new_context", "none", "human_initial", "eligible", True),
            ("repaired", "new_context", "none", "human_initial", "eligible", False),
            ("prompted", "new_context", "hint", "human_initial", "ineligible", False),
            ("copied", "new_context", "example", "ai_or_mixed", "ineligible", False),
            ("same_prompt", "same_task", "none", "human_initial", "ineligible", False),
            ("same_context", "new_task_same_context", "none", "human_initial", "ineligible", False),
            ("no_prior", "unknown", "none", "human_initial", "eligibility_pending", False),
        ]
        snapshots = []
        for label, *_ in cases:
            self.start_note(label, "unavailable" if label == "no_prior" else original)
            if label == "prompted":
                self.post("help", text="Unsubmitted outline.")
            if label == "copied":
                self.post("exposure", coach=True, surface="sidebar", support="example", text=REVISED.upper())
            miss = label == "repaired"
            initial = self.assessed_note(FIRST if miss else REVISED, "not_met" if miss else "met")
            self.assessed_note(REVISED if miss else FIRST, "met" if miss else "not_met", initial)
            snapshots.append(self.current())

        for (label, relation, support, origin, eligible, transfer), root in zip(cases, self.capture(snapshots), strict=True):
            with self.subTest(label=label):
                users = [r for r in load_json(root / "conversation.json")["messages"] if r["role"] == "user"]
                first, revision = [evidence.from_capture(root, m) for m in users]
                self.assertEqual((first["task_relation"], first["answer_support"], first["production_origin"]),
                                 (relation, support, origin))
                self.assertEqual((first["eligibility"], first["open_task_transfer_observed"]), (eligible, transfer))
                self.assertEqual(first["target_result"], "not_met" if label == "repaired" else "met")
                self.assertEqual(revision["target_result"], "met" if label == "repaired" else "not_met")
                self.assertEqual(revision["parent_draft_id"], first["draft_id"])
                self.assertNotEqual(first["observation_id"], revision["observation_id"])
                self.assertEqual((revision["production_origin"], revision["eligibility"],
                                  revision["open_task_transfer_observed"]), ("human_revision", "ineligible", False))
        summary = practice.report(self.runtime, self.key)["current"]
        self.assertEqual(summary["offered"], 8)
        self.assertEqual((summary["eligible"], summary["met"], summary["not_met"], summary["eligibility_pending"]),
                         (2, 1, 1, 1))

    def test_excerpt_cannot_prove_an_unassisted_first_attempt(self):
        initial = self.start_note("original")
        self.post("submit", text=FIRST, base_draft=None)
        self.start_note("fresh", initial)
        self.assessed_note(REVISED, "met")
        current = self.current()
        self.assertTrue(practice.summarize(current["micro"])["first"]["open_task_transfer_observed"])
        root, = self.capture([current], omit_opening=True)
        first = load_json(root / "conversation.json")["messages"][0]
        self.assertEqual(first["content"], REVISED)
        proof = evidence.from_capture(root, first)
        self.assertEqual((proof["task_cue"], proof["answer_support"], proof["eligibility"]),
                         ("unknown", "unknown", "eligibility_pending"))
        self.assertEqual((proof["target_result"], proof["open_task_transfer_observed"]), ("met", False))
