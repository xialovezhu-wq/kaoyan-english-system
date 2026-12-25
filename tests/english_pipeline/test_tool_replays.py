"""Reproduce local tool failures with temporary files and simulated display calls."""
import json
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from english_pipeline import article_present, article_workspace, cold_storage, util
from english_pipeline.errors import ValidationError
from tests.english_pipeline.cold_fixture import install_cold_fixture


class ToolReplayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def test_missing_storage_helper_produces_no_fallback(self):
        with patch.object(cold_storage, "CENTRAL_MODULE", self.root / "absent.py"):
            with self.assertRaisesRegex(ValidationError, "no local fallback"):
                cold_storage.ensure_output(self.root / "output")
        self.assertEqual(list(self.root.iterdir()), [])
        install_cold_fixture(self, self.root)
        target = self.cold_root / "output"
        self.assertEqual(cold_storage.ensure_output(target), target)

    def test_denied_replace_preserves_previous_bytes_and_allows_retry(self):
        target = self.root / "revision"
        target.write_bytes(b"previous")
        with patch.object(util.os, "replace", side_effect=PermissionError) as replace:
            with self.assertRaises(PermissionError):
                util.atomic_write_bytes(target, b"next")
            replace.assert_called_once()
        self.assertEqual(target.read_bytes(), b"previous")
        self.assertEqual(list(self.root.iterdir()), [target])
        util.atomic_write_bytes(target, b"next")
        self.assertEqual(target.read_bytes(), b"next")

    def test_missing_link_launcher_never_runs_or_records_a_link(self):
        ready = {"link_argv": [str(self.root / "absent")]}
        with patch.object(article_present.subprocess, "run") as run:
            with self.assertRaisesRegex(ValidationError, "^invalid_chat_link_launcher$"):
                article_present.chat_link(self.root, "SYN-replay", ready)
            run.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])


class ArticleReplayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        message = {"message_id": "m1", "role": "user", "content": "A bell rang. The room fell silent.",
                   "metadata": {"rollout_line": 1}}
        self.context = SimpleNamespace(session="fixture", turn_id="turn", messages=[message],
                                       current_user=lambda: message)
        self.open = {"operation": "open", "operation_id": "open-1", "active_unit_id": "S01",
                     "original_message": {"message_id": "m1", "quote": message["content"]}}
        self.saved = self.apply(self.open)

    def apply(self, request):
        return article_workspace.apply(self.root, self.root, self.context, request)

    def assert_store(self, revisions, sections):
        with article_workspace.database(self.root, self.saved["entity_key"]) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM revisions").fetchone()[0], revisions)
            self.assertEqual(db.execute("SELECT count(*) FROM sections").fetchone()[0], sections)
            self.assertEqual(article_workspace.head(db)["revision"], revisions)

    def test_stale_and_boolean_revisions_cannot_write_a_patch(self):
        request = {"operation": "patch", "operation_id": "focus-1", "entity_key": self.saved["entity_key"],
                   **article_workspace.scope(self.saved), "changes": [{"unit": "S01", "role": "focus"}]}
        # True compares equal to revision 1, but is not an integer revision.
        for revision in (0, True):
            with self.subTest(revision=revision), self.assertRaisesRegex(ValidationError, "^revision_conflict$"):
                self.apply({**request, "expected_revision": revision})
        self.assert_store(1, 0)
        self.assertEqual(self.apply({**request, "expected_revision": 1})["status"], "saved")
        self.assert_store(2, 1)

    def test_open_replays_only_the_same_request(self):
        resumed = self.apply(self.open)
        self.assertEqual(resumed["status"], "resumed")
        self.assertEqual(resumed["content_hash"], self.saved["content_hash"])
        with self.assertRaisesRegex(ValidationError, "^operation_id_conflict$"):
            self.apply({**self.open, "active_unit_id": "S02"})
        self.assert_store(1, 0)


class DisplayReplayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.service = {"port": 1, "instance_id": "fixture"}
        self.state = {"entity_key": "SYN-replay", "revision": 4, "content_hash": "current",
                      "source_version": "v1", "attempt_id": "attempt", "access_epoch": "epoch"}
        self.read = self.enterContext(patch.object(article_present, "read_http", return_value=self.state.copy()))
        ready = {"invocation": {"argv": ["fixture-opener"]}}
        self.enterContext(patch.object(article_present, "manifest", return_value=ready))
        self.register = self.enterContext(patch.object(article_present, "register"))
        self.run = self.enterContext(patch.object(article_present.subprocess, "run"))

    def present(self):
        return article_present.present(self.service, self.root, self.state, mode="present",
                                       operation_id="show-1", home=self.root)

    def test_changed_scope_revision_or_content_stops_before_launch(self):
        for field, value, error in (("source_version", "v2", "scope_expired"),
                                    ("attempt_id", "new", "scope_expired"),
                                    ("access_epoch", "other", "scope_expired"),
                                    ("revision", 5, "revision_conflict"),
                                    ("content_hash", "changed", "revision_conflict")):
            with self.subTest(field=field):
                self.read.return_value = {**self.state, field: value}
                result = self.present()
                self.assertEqual(result["errors"], [error])
                self.assertIsNone(result["observed_revision"])
                self.register.assert_not_called()
                self.run.assert_not_called()

    def test_timeout_preserves_only_confirmed_checks(self):
        self.run.side_effect = TimeoutExpired("fixture-opener", 1)
        result = self.present()
        self.run.assert_called_once()
        self.assertEqual(result["errors"], ["service_unavailable"])
        self.assertEqual(result["checks"], {"saved": "pass", "served": "pass",
                                            "rendered": "not_checked", "placed": "not_checked"})

    def test_success_requires_matching_operation_and_zero_exit(self):
        receipt = {"protocol": article_present.PROTOCOL, "subject": "english", "entity_key": "SYN-replay",
                   "canonical_url": article_present.origin(self.service) + "/english/a/SYN-replay",
                   "requested_revision": 4, "observed_revision": 4, "errors": [],
                   "checks": {key: "pass" for key in ("saved", "served", "rendered", "placed")}}
        cases = (("other", 0, False), ("show-1", 2, False), ("show-1", 0, True))
        for operation, code, accepted in cases:
            with self.subTest(operation=operation, code=code):
                observed = {**receipt, "operation_id": operation}
                self.run.return_value = CompletedProcess(["fixture-opener"], code, json.dumps(observed))
                result = self.present()
                if accepted:
                    self.assertEqual(result, observed)
                else:
                    self.assertEqual(result["errors"], ["invalid_opener_receipt"])
                    self.assertEqual(result["checks"]["rendered"], "not_checked")
                    self.assertEqual(result["checks"]["placed"], "not_checked")
