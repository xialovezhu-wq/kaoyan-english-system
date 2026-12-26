"""An operation that replaces its own epoch can recover only its latest receipt."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from english_pipeline import article_demo as demo, article_workspace as workspace
from english_pipeline.errors import ValidationError


class WorkspaceEpochReplayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "synthetic"
        self.repo = self.root / "repo"
        demo.build_material(self.repo)
        self.ctx = demo.conversation(self.root, 0)
        self.initial = self.send({
            "entity_key": demo.KEY, "operation": "open", "operation_id": "open",
            "active_unit_id": "Q21", "originals": ["S01", "Q21"],
        })

    def send(self, request):
        return workspace.apply(self.repo, self.root, self.ctx, request)

    def request(self, state, op, *, action="patch", **fields):
        return {"entity_key": demo.KEY, "operation": action, "operation_id": op,
                **workspace.scope(state), "expected_revision": state["revision"], **fields}

    def store(self):
        with workspace.database(self.root, demo.KEY) as db:
            return (db.execute("SELECT * FROM revisions ORDER BY revision").fetchall(),
                    db.execute("SELECT * FROM sections ORDER BY revision,unit").fetchall())

    def assert_replays(self, request, saved):
        before = self.store()
        retry = self.send(request)
        self.assertEqual(retry, {
            "entity_key": demo.KEY, **workspace.scope(saved), "revision": saved["revision"],
            "content_hash": saved["content_hash"], "status": "idempotent",
        })
        self.assertEqual(before, self.store())

    def assert_blocked(self, request, error="scope_expired"):
        before = self.store()
        with self.assertRaisesRegex(ValidationError, "^" + error + "$"):
            self.send(request)
        self.assertEqual(before, self.store())

    def test_review_and_protection_return_no_answer_or_grant_and_never_restore_access(self):
        ask = "给我答案和解析"
        self.ctx = demo.conversation(self.root, 0, [
            ("assistant", "where", "Q21 http://127.0.0.1:4321/english/a/" + demo.KEY),
            ("user", "ask", ask),
        ])
        grant = self.request(self.initial, "review", changes=[{
            "unit": "Q21", "role": "question_request", "permission": "review",
            "unlocked_question": demo.KEY + "/Q21", "evidence": {"message_id": "ask", "quote": ask},
        }])
        released = self.send(grant)
        self.assertIn("SYN-PRIVATE-EXPLANATION-1", str(workspace.project(self.repo, self.root, demo.KEY)))
        self.assert_replays(grant, released)
        protect = self.request(released, "reprotect", changes=[{"unit": "Q21", "role": "protect"}])
        protected = self.send(protect)
        self.assertNotEqual(protected["access_epoch"], released["access_epoch"])
        self.assert_replays(protect, protected)
        self.assert_blocked(grant)
        self.assert_blocked({**protect, "changes": [{"unit": "Q21", "role": "focus"}]})
        self.assert_blocked({**protect, "operation_id": "unrelated"})
        page = workspace.project(self.repo, self.root, demo.KEY,
                                 since=released["revision"], epoch=released["access_epoch"])
        self.assertTrue(page["full"])
        self.assertNotIn("SYN-PRIVATE", str(page))
        self.assertEqual(page["sections"][-1]["blocks"], [])

    def test_reset_replay_is_bound_to_the_current_attempt_session_and_exact_request(self):
        reset = self.request(self.initial, "reset", action="reset", active_unit_id="S01",
                             new_source_version=self.initial["source_version"])
        saved = self.send(reset)
        self.assertNotEqual(saved["attempt_id"], self.initial["attempt_id"])
        self.assert_replays(reset, saved)
        self.assert_blocked({**reset, "active_unit_id": "Q21"})
        self.assert_blocked({**reset, "expected_revision": True})
        self.ctx.session = "different-session"
        self.assert_blocked(reset)
        self.assertNotIn("Which detail", str(workspace.project(self.repo, self.root, demo.KEY)))

    def test_later_revision_in_the_same_epoch_also_expires_the_rotating_receipt(self):
        protect = self.request(self.initial, "protect", changes=[{"unit": "S01", "role": "protect"}])
        saved = self.send(protect)
        self.assert_replays(protect, saved)
        later = self.send(self.request(saved, "focus", changes=[{"unit": "S01", "role": "focus"}]))
        self.assertEqual(later["access_epoch"], saved["access_epoch"])
        self.assert_blocked(protect)

    def test_source_drift_prevents_recovery_until_explicit_rebinding(self):
        protect = self.request(self.initial, "protect", changes=[{"unit": "S01", "role": "protect"}])
        saved = self.send(protect)
        demo.build_material(self.repo, ["A new synthetic sentence."])
        self.assert_blocked(protect, "source_changed")
        version = workspace.read_article(self.repo, self.root, demo.KEY)["source_version"]
        reset = self.request(saved, "rebind", action="reset", new_source_version=version)
        rebound = self.send(reset)
        self.assertEqual(rebound["source_version"], version)
        self.assert_replays(reset, rebound)
        self.assert_blocked(protect)
