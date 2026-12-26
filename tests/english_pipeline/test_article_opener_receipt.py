"""Synthetic receipts for the English study-display opener."""
import json
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline import article_present


class ArticleOpenerReceiptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = {
            "entity_key": "SYN-article", "revision": 7, "content_hash": "fixture",
            "source_version": "v1", "attempt_id": "attempt", "access_epoch": "epoch",
        }
        self.receipt = {
            "protocol": article_present.PROTOCOL, "subject": "english",
            "entity_key": "SYN-article", "operation_id": "show-article",
            "canonical_url": "http://127.0.0.1:12345/english/a/SYN-article",
            "requested_revision": 7, "observed_revision": 7,
            "checks": {"saved": "pass", "served": "pass", "rendered": "pass", "placed": "pass"},
            "errors": [],
        }
        ready = {"invocation": {"argv": ["fixture-opener"]}, "link_argv": ["fixture-link"]}
        self.enterContext(patch.object(article_present, "read_http", return_value=self.state.copy()))
        self.enterContext(patch.object(article_present, "manifest", return_value=ready))
        self.enterContext(patch.object(article_present, "register"))
        self.run_opener = self.enterContext(patch.object(article_present.subprocess, "run"))
        self.link = self.enterContext(patch.object(article_present, "chat_link", return_value="fixture-link"))

    def present(self, stdout, returncode=0):
        self.run_opener.return_value = CompletedProcess(["fixture-opener"], returncode, stdout)
        return article_present.present(
            {"port": 12345, "instance_id": "fixture"}, self.root, self.state,
            mode="present", operation_id="show-article", home=self.root,
        )

    def assert_rejected(self, stdout, error="invalid_opener_receipt"):
        self.assertEqual(self.present(stdout), {
            **self.receipt, "errors": [error],
            "checks": {"saved": "pass", "served": "pass", "rendered": "not_checked", "placed": "not_checked"},
        })
        self.link.assert_not_called()

    def test_success_requires_checks_for_the_requested_mode(self):
        for check in article_present.CHECKS:
            for value in ("fail", "not_checked"):
                with self.subTest(field=check, value=value):
                    data = {**self.receipt, "checks": {**self.receipt["checks"], check: value}}
                    self.assert_rejected(json.dumps(data))
        # Saving a background update never attests physical display.
        data = {**self.receipt, "checks": {**self.receipt["checks"], "rendered": "not_checked",
                                           "placed": "not_checked"}}
        self.run_opener.return_value = CompletedProcess(["fixture-opener"], 0, json.dumps(data))
        receipt = article_present.present(
            {"port": 12345, "instance_id": "fixture"}, self.root, self.state,
            mode="update_only", operation_id="show-article", home=self.root,
        )
        self.assertEqual(receipt["errors"], [])
        self.assertEqual(receipt["checks"], data["checks"])

    def test_non_object_json_is_an_invalid_receipt(self):
        for stdout in ("[]", "null", "42", "true", '"text"'):
            with self.subTest(stdout=stdout):
                self.assert_rejected(stdout)

    def test_malformed_json_remains_a_service_error(self):
        self.assert_rejected("{", "service_unavailable")

    def test_incomplete_object_is_an_invalid_receipt(self):
        self.assert_rejected("{}")

    def test_success_requires_matching_observed_revision(self):
        self.assert_rejected(json.dumps({**self.receipt, "observed_revision": 6}))

    def test_boolean_revisions_cannot_match_revision_one(self):
        self.state["revision"] = 1
        article_present.read_http.return_value = dict(self.state)
        self.receipt.update(observed_revision=1, requested_revision=1)
        for name in ("requested_revision", "observed_revision"):
            with self.subTest(name=name):
                self.assert_rejected(json.dumps({**self.receipt, name: True}))

    def test_success_returns_link(self):
        self.assertEqual(self.present(json.dumps(self.receipt)), {**self.receipt, "chat_link": "fixture-link"})
        self.link.assert_called_once()

    def test_display_failure_keeps_opener_errors_and_unchecked_placement(self):
        failure = {
            **self.receipt, "observed_revision": None, "errors": ["render_failed"],
            "checks": {"saved": "pass", "served": "pass", "rendered": "fail", "placed": "not_checked"},
        }
        self.assertEqual(self.present(json.dumps(failure), returncode=1), {**failure, "chat_link": "fixture-link"})
        self.link.assert_called_once()

    def test_unavailable_link_preserves_valid_receipt(self):
        self.link.side_effect = OSError("fixture")
        self.assertEqual(self.present(json.dumps(self.receipt)), {**self.receipt, "chat_link_status": "unavailable"})
