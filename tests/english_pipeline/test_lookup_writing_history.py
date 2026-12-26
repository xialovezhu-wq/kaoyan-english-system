"""Readback of a synthetic, formally reviewed writing unit."""
import unittest
from unittest.mock import patch

from english_pipeline import writing_habits as habits, writing_history as history, writing_themes as themes
from english_pipeline.util import atomic_write_json, object_sha256
from tests.english_pipeline import test_writing_session_memory
from tests.english_pipeline.test_properties_formal_receipts import snapshot


class SubmissionTests(unittest.TestCase):
    def setUp(self):
        example = test_writing_session_memory.WritingSessionTests()
        self.addCleanup(example.doCleanups)
        example.setUp()
        self.example = example
        self.repo, self.state = example.repo, example.state
        atomic_write_json(self.repo/themes.BOOK, {"groups":[],"row_counts":{}})
        atomic_write_json(self.repo/themes.FORECASTS, {"predictions":[]})
        atomic_write_json(self.repo/themes.COURSE/"考前逐日计划.json", {})

    def test_summary_drops_unsealed_broken_and_cross_session_history_without_writes(self):
        from types import SimpleNamespace
        from english_pipeline.web_review import package_root

        ex = self.example
        ex.say("user", "begin", "Start")
        ex.say("user", "choice", "Use postal mail.")
        ex.begin()
        cap = ex.checkpoint()["packages"][0]
        root = package_root(self.state, self.repo, cap["package_id"])
        old = habits.from_package(self.repo, self.state, root, dict(
            kind="phrase", slot="reply", usage="request a reply", expression="postal mail",
            confirmation=dict(message_id="choice", quote="Use postal mail.")))
        def choose(session, day, phrase):
            message = dict(message_id=f"choice-{day}", created_at=f"2026-11-{day}T12:00:00Z",
                           content=f"Use {phrase}.", role="user", metadata={})
            transcript = SimpleNamespace(host=old["host"], session=session, messages=[message])
            return habits.from_transcript(transcript, dict(
                kind="phrase", slot="reply", usage="request a reply", expression=phrase,
                confirmation=dict(message_id=message["message_id"], quote=message["content"])))

        def previous():
            before = snapshot(self.repo)
            result = habits.read_summary(self.repo, self.state, "email", evidence=True)
            self.assertEqual(before, snapshot(self.repo))
            return result["items"][0]["previous_choices"]

        habits.publish(self.repo, self.state, [old, choose("other", 21, "email")])
        self.assertEqual(previous(), [])
        habits.publish(self.repo, self.state, [choose(old["session_id"], 22, "email")])
        self.assertEqual(previous(), [old])
        habits.publish(self.repo, self.state, [choose(old["session_id"], 23, "email")])
        self.assertEqual(previous(), [old])
        path = root / "conversation.json"
        path.write_bytes(path.read_bytes() + b" ")
        self.assertEqual(previous(), [])

    def test_first_read_and_lockless_legacy_projection_do_not_create_state(self):
        state = self.repo / "standalone"
        self.assertEqual(habits.read_summary(self.repo, state, "email", evidence=True)["status"], "empty")
        self.assertFalse(state.exists())
        atomic_write_json(state / habits.CURRENT, dict(version="writing-habits-current/1", items=[],
                                                     source_stamp=None, items_sha256=object_sha256([])))
        before = snapshot(state)
        self.assertEqual(habits.read_summary(self.repo, state, "email", evidence=True)["status"], "ready")
        self.assertEqual(snapshot(state), before)

    def test_scoped_history_keeps_handout_and_superseded_selection_separate(self):
        from english_pipeline import writing_sessions as sessions, writing_feedback as feedback
        from english_pipeline.personal_summary import key_hash
        from english_pipeline.web_review import package_root
        ex = self.example
        ex.say("user", "begin", "Start")
        ex.say("user", "draft", "Reply by post.")
        ex.say("user", "choose1", "Use the earlier wording.")
        ex.say("user", "withdraw", "Withdraw that wording.")
        ex.say("assistant", "advice", "Choose a faster channel.", "final_answer")
        ex.say("user", "revision", "Reply by email.")
        ex.say("user", "choose2", "Use this revised wording.")
        source = {"source_id":"lecture", "pdf_page":9, "sha256":"e"*64}
        lesson = {"lesson_id":"SYN-LETTER","assets":{"a":{"source_quote":"Please send your reply.",
                   "source_channel":"publisher_native_text", "source":source}}}
        attachment = self.repo/"lesson.json"
        atomic_write_json(attachment, lesson)
        sessions.register_unit(self.repo, self.state, ex.source(), first="begin", task="SYN-LETTER",
            prompt="Request a reply.", origin={"kind":"course","source":source,"lesson_sha256":object_sha256(lesson)},
            attachments=[attachment])
        cap = ex.checkpoint(stage="first_draft",message_id="draft")["packages"][0]
        pid = cap["package_id"]
        root = package_root(self.state,self.repo,pid)
        def pick(ident, mid, phrase, quote):
            return habits.from_package(self.repo,self.state,root,dict(kind="phrase",slot="reply",usage="request a reply",
                expression=phrase,confirmation=dict(message_id=ident,quote=quote),
                reference=dict(message_id=mid,quote=phrase)))
        old = pick("choose1","draft","Reply by post.","Use the earlier wording.")
        new = pick("choose2","revision","Reply by email.","Use this revised wording.")
        habits.publish(self.repo,self.state,[old,new],"sealed")
        public = habits.read_summary(self.repo, self.state, "reply")
        self.assertNotIn("Reply by post.", str(public))
        self.assertNotIn("previous_choices", str(public))
        self.assertNotIn("confirmation", str(public))
        self.assertNotIn("reference", str(public))
        private = habits.read_summary(self.repo, self.state, "reply", evidence=True)
        self.assertEqual(private["items"][0]["previous_choices"], [old])
        self.assertEqual(habits.read_summary(self.repo, self.state, "other", evidence=True)["items"], [])
        def cite(ident, phrase):
            return {"package_id":pid,"message_id":ident,"quote":phrase}
        key = "writing_skill:reader_action"
        pair = feedback.comparison(self.repo,self.state,root,dict(point_key=key,original=cite("draft","Reply by post."),
            feedback=cite("advice","Choose a faster channel."),revision=cite("revision","Reply by email."),
            result="addressed",reason="Different channel."))
        writer = {"mode":"apply", "package_dispositions":{pid:"completed"}}
        atomic_write_json(self.state/"receipts/nightly/2026-11-20/fixture.json", writer)
        atomic_write_json(self.state/"personal-summary/current.json", {"routes":{key_hash(key):{"sha256":"p"}}})
        self.enterContext(patch("english_pipeline.writing_author.reviewed", return_value={
            pid:{"package_sha256":cap["sha256"], "review":{"feedback_reviews":[pair]}}}))
        self.enterContext(patch("english_pipeline.writing_author.verified_writer"))
        self.enterContext(patch("english_pipeline.writing_feedback.reviewed_first_source", return_value=None))
        self.enterContext(patch("english_pipeline.learning_state.load_learning_events",return_value=[]))
        result = history.version_readback(self.repo,self.state,pid)
        item, = result["comparisons"]
        self.assertEqual([c["event_id"] for c in item["current_choices"]], [new["event_id"]])
        self.assertEqual([c["event_id"] for c in item["previous_choices"]], [old["event_id"]])
        self.assertEqual(item["previous_choices"][0]["confirmation"]["message_id"], "choose1")
        self.assertEqual(item["feedback"]["message_id"], "advice")
        self.assertEqual([item["previous"]["quote"],item["revision"]["quote"]], ["Reply by post.","Reply by email."])
        quote, = result["handout_quotes"]
        self.assertEqual((quote["source"],quote["quote"],quote["package_id"]),
                         (source,"Please send your reply.",pid))
        withdrawn = habits.from_package(self.repo, self.state, root, dict(
            kind="phrase", slot="reply", action="withdraw",
            confirmation=dict(message_id="withdraw", quote="Withdraw that wording.")))
        habits.publish(self.repo, self.state, [withdrawn], "sealed")
        private = habits.read_summary(self.repo, self.state, "email", evidence=True)
        self.assertEqual(private["items"][0]["previous_choices"], [])
        self.assertNotIn("Reply by post.", str(private))
        after = history.version_readback(self.repo, self.state, pid)["comparisons"][0]
        self.assertEqual(after["previous_choices"], [])
        self.assertEqual([c["event_id"] for c in after["current_choices"]], [new["event_id"]])
        life = {"invalidated_episode_ids":[], "pending_keys":{key:True}}
        with patch("english_pipeline.memory_store.read_lifecycle",return_value=life):
            withheld = history.version_readback(self.repo,self.state,pid)
        self.assertEqual(withheld["comparisons"][0]["status"], "withheld")
        self.assertEqual(withheld["handout_quotes"], [])
        self.assertNotIn("Reply by post.", str(withheld))
