"""Repair a missing original on its existing writing version in a temporary local package store."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from english_pipeline import writing_sessions as sessions
from english_pipeline.errors import ValidationError
from english_pipeline.learning_state import validate_learning_event
from english_pipeline.packages import validate_conversation_package, validate_evidence_refs
from english_pipeline.util import bytes_sha256
from english_pipeline.web_review import package_root
from english_pipeline.writing_personal import make_action
from english_pipeline.writing_sources import external_export


class WritingPackageDayTests(unittest.TestCase):
    session = "00000000-0000-0000-0000-000000000003"

    def export(self, repo, created, number, *, updated=None, missing=False, supplied=False):
        message = dict(id="draft", author={"role": "user"}, create_time=created.timestamp(),
                       content={"content_type": "text", "parts": [f"I wrote version {number}."]})
        if updated is not None:
            message["update_time"] = updated.timestamp()
        if missing or supplied:
            message["metadata"] = {"attachments": [{"id": "item42", "name": "paper.txt", "size": 7}]}
        doc = {"id": self.session, "current_node": "node", "mapping": {"node": {"message": message}}}
        path = repo / f"fixture-{number}-{supplied}.zip"
        with ZipFile(path, "w") as archive:
            archive.writestr("conversations.json", json.dumps([doc]))
            if supplied:
                archive.writestr("files/item42.txt", b"example")
        return external_export(path, self.session)

    def exercise(self, created, edits, *, later_host_time=None, filter_day=False):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder).resolve()
            state = repo / "intake"
            original = self.export(repo, created, 1, missing=not edits)
            sessions.register_unit(repo, state, original, task="SYN-DAY", prompt="Draft a note.",
                                   origin={"kind": "isolated_exam_fixture"}, first="draft")
            latest = sessions.checkpoint(repo, state, original, closing=True)
            for number, updated in enumerate(edits, 2):
                edited = self.export(repo, created, number, updated=updated, missing=True)
                latest = sessions.checkpoint(repo, state, edited, closing=True)
            self.assertEqual(latest["status"], "capture_pending")
            parent = latest["packages"][-1]
            parent_root = package_root(state, repo, parent["package_id"])
            before = validate_conversation_package(parent_root)
            # Fixture instants are already expressed in the study calendar, before UTC export.
            edit_time = edits[-1] if edits else None
            day = (edit_time or created).date().isoformat()
            self.assertEqual(parent["study_date"], day)
            incoming = self.export(repo, created, 1 + len(edits), updated=later_host_time or edit_time, supplied=True)
            args = dict(closing=True, repair=True, only_day=day if filter_day else None)
            fixed = sessions.checkpoint(repo, state, incoming, **args)
            again = sessions.checkpoint(repo, state, incoming, **args)
            self.assertEqual(fixed["status"], "saved")
            self.assertEqual(again["packages"], fixed["packages"])
            book = sessions.read_book(sessions.directory(state, incoming), incoming)
            versions = sessions.version_history(book)["draft"]
            self.assertEqual(len(versions), 1 + len(edits))
            self.assertEqual(len(book["captures"]), 2 + len(edits))
            repaired = versions[-1]
            self.assertEqual(repaired["assets"], [bytes_sha256(b"example")])
            root = package_root(state, repo, repaired["package_id"])
            manifest = validate_conversation_package(root)
            self.assertEqual(manifest["study_date"], day)
            self.assertEqual(manifest["created_at"], before["created_at"])
            self.assertIn(root.name, [p["package_id"] for p in fixed["packages"]])
            self.assertEqual(manifest["source_identity"]["prior_package_sha256s"],
                             {parent["package_id"]: parent["sha256"]})
            self.assertEqual(validate_conversation_package(parent_root), before)
            decision = dict(package_id=root.name, message_id="draft", point_key="writing_skill:reader_action",
                            stage="revision" if edits else "first_draft", outcome="correct", hint_dependence="not_observed",
                            finding="Synthetic wording.", next_check="Check this wording.")
            if edits and edit_time is None:
                with self.assertRaises(ValidationError):
                    make_action(repo, state, decision)
                return
            action = make_action(repo, state, decision)
            docs = [dict(package_id=root.name, package_sha256=repaired["sha256"], path=str(root))]
            refs = validate_evidence_refs(action["evidence_refs"], docs)
            self.assertEqual(validate_learning_event(action["event"], refs, study_date=day,
                                                     package_documents=docs, repo_root=repo), "protected")

    def test_calendar_boundaries_and_filtered_readback(self):
        for date in ("2024-02-28", "2024-02-29", "2025-12-31"):
            created = datetime.fromisoformat(date + "T23:59:59+08:00")
            for seconds in (1, 2, 86402):
                with self.subTest(created=date, seconds=seconds):
                    self.exercise(created, [created + timedelta(seconds=seconds)], filter_day=True)

    def test_third_version_uses_its_sealed_time_when_the_export_metadata_changes(self):
        created = datetime(2026, 1, 10, 12, tzinfo=timezone(timedelta(hours=8)))
        self.exercise(created, [created + timedelta(days=1), created + timedelta(days=2)],
                      later_host_time=created + timedelta(days=3))

    def test_initial_same_day_and_untimed_versions(self):
        created = datetime.fromisoformat("2026-01-10T12:00:00+08:00")
        for edits in ([], [created + timedelta(hours=1)], [None]):
            with self.subTest(edits=edits):
                self.exercise(created, edits)
