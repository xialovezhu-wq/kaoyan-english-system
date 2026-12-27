"""Synthetic capture, scoped backflow and named continuation recovery."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline import current_unit, events, packages
from english_pipeline.candidates import render_luna_candidate, validate_luna_candidate_file
from english_pipeline.cli import main as pipeline_main
from english_pipeline.errors import IdempotencyConflict, ValidationError
from english_pipeline.learning_state import (
    learning_events_path, load_learning_events, scope_learning_event_documents,
)
from english_pipeline.nightly import freeze_nightly
from english_pipeline.packages import (
    SegmentCapturePending, create_conversation_package, recover_segment_gate,
    validate_conversation_package, validate_receipt_resolved_evidence,
)
from english_pipeline.sentence_support import current_index_sha256, preflight_sentence_support
from english_pipeline.util import (
    atomic_write_json, file_sha256, load_json, object_sha256, text_sha256,
)
from english_pipeline.writer import apply_nightly, validate_sol_actions
from tests.english_pipeline import test_direct_packages as direct


class CapsuleTests(unittest.TestCase):
    def setUp(self):
        self.fixture = direct.DirectConversationPackageTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.root, self.repo, self.state = self.fixture.root, self.fixture.repo, self.fixture.state
        self.day = "2026-08-27"

    def request(self, key, *, thread="legacy", previous=None):
        return self.fixture._request(key, resolved=True, thread_ref=thread, previous_token=previous)

    def sealed(self, key, *, previous=None):
        with self.assertRaises(SegmentCapturePending) as failed:
            create_conversation_package(self.state, self.request(key, previous=previous), fault_after_package=True)
        return self.state / "packages" / self.day / failed.exception.package_id

    def test_missing_named_boundary_is_pending_but_new_units_and_first_segments_still_work(self):
        stderr = StringIO()
        with redirect_stderr(stderr), redirect_stdout(StringIO()):
            status = pipeline_main(["recover-segment-gate", "--repo-root", str(self.repo),
                                    "--state-dir", str(self.state), "--thread-ref", "legacy"])
        self.assertEqual(status, 2)
        pending = json.loads(stderr.getvalue())
        self.assertEqual((pending["status"], pending["formal_write_count"], pending["background_processing"]),
                         ("segment_capture_pending", 0, "none"))
        self.assertFalse((self.state / "segment-frontier/current.json").exists())
        _, independent = create_conversation_package(
            self.state, dict(self.request("fresh"), capture_mode="independent_unit"))
        self.assertEqual(independent["segment_gate_status"], "ready")
        with self.assertRaises(SegmentCapturePending):
            recover_segment_gate(self.state, thread_ref="legacy")
        _, first = create_conversation_package(self.state, self.request("first"))
        recovered = recover_segment_gate(self.state, thread_ref="legacy")
        self.assertEqual((recovered["frontier_event_count"], recovered["continuation_token"]),
                         (1, first["continuation_token"]))

    def test_damaged_candidate_stops_only_its_own_thread_and_retains_evidence(self):
        _, first = create_conversation_package(self.state, self.request("first"))
        _, other = create_conversation_package(self.state, self.request("unrelated", thread="other"))
        root = self.sealed("second", previous=first["continuation_token"])
        receipt = root / "receipt.json"
        original = receipt.read_bytes()
        frontier = Path(first["frontier_path"])
        before = frontier.read_bytes()
        for damage in (b"{", None, json.dumps({**json.loads(original), "thread_ref_sha256": "a" * 64}).encode()):
            if damage is None:
                receipt.unlink()
            else:
                receipt.write_bytes(damage)
            with self.subTest(damage=damage is None), self.assertRaises(SegmentCapturePending) as failed:
                recover_segment_gate(self.state, thread_ref="legacy")
            self.assertEqual(failed.exception.package_id, root.name)
            self.assertEqual(frontier.read_bytes(), before)
            self.assertEqual(receipt.read_bytes() if receipt.exists() else None, damage)
            self.assertEqual(recover_segment_gate(self.state, thread_ref="other")["current_token_sha256"],
                             other["token_sha256"])
            receipt.write_bytes(original)
        self.assertEqual(recover_segment_gate(self.state, thread_ref="legacy")["appended_segment_keys"], ["second"])
        self.assertEqual(recover_segment_gate(self.state, thread_ref="legacy")["appended_segment_keys"], [])
        self.assertEqual(len(frontier.read_bytes().splitlines()), 2)

    def test_recovery_reads_each_known_package_once_without_opening_other_threads_sources(self):
        root, _ = create_conversation_package(self.state, self.request("start"))
        other, _ = create_conversation_package(self.state, self.request("other", thread="unrelated"))
        unit, _ = create_conversation_package(self.state, dict(self.request("current"), capture_mode="independent_unit"))
        reads = []
        def tracked(path):
            reads.append(path.resolve())
            return load_json(path)
        with patch.object(packages, "load_json", side_effect=tracked):
            recovered = recover_segment_gate(self.state, thread_ref="legacy")
        self.assertEqual(recovered["frontier_event_count"], 1)
        self.assertEqual(reads.count(root / "manifest.json"), 1)
        for unrelated in (other, unit):
            self.assertNotIn(unrelated / "manifest.json", reads)
            self.assertNotIn(unrelated / "conversation.json", reads)
            self.assertNotIn(unrelated / "source.json", reads)

    def test_conflicting_candidates_and_unavailable_projected_package_do_not_advance_history(self):
        _, first = create_conversation_package(self.state, self.request("start"))
        frontier = Path(first["frontier_path"])
        current = Path(first["current_projection_path"])
        previous = current.read_bytes()
        projection = json.loads(previous)
        projection["threads"][first["thread_ref_sha256"]]["package_id"] = "EN-PKG-20260827-" + "B" * 16
        atomic_write_json(current, projection)
        with self.assertRaises(SegmentCapturePending):
            recover_segment_gate(self.state, thread_ref="legacy")
        self.assertEqual(load_json(current), projection)
        current.write_bytes(previous)
        left = self.sealed("left", previous=first["continuation_token"])
        right = self.sealed("right", previous=first["continuation_token"])
        with self.assertRaises(SegmentCapturePending):
            recover_segment_gate(self.state, thread_ref="legacy")
        self.assertEqual(len(frontier.read_bytes().splitlines()), 1)
        self.assertEqual(current.read_bytes(), previous)
        self.assertTrue(left.is_dir() and right.is_dir())

    def test_unreadable_frontier_or_shared_projection_is_never_discarded(self):
        _, first = create_conversation_package(self.state, self.request("start"))
        for field, content in (("frontier_path", b"\xff\n"), ("current_projection_path", b"{")):
            path = Path(first[field])
            original = path.read_bytes()
            path.write_bytes(content)
            with self.subTest(field=field), self.assertRaises(SegmentCapturePending):
                recover_segment_gate(self.state, thread_ref="legacy")
            self.assertEqual(path.read_bytes(), content)
            path.write_bytes(original)
        self.assertEqual(recover_segment_gate(self.state, thread_ref="legacy")["frontier_event_count"], 1)

    def test_deadline_stops_history_verification_and_final_projection_without_replay(self):
        _, first = create_conversation_package(self.state, self.request("start"))
        _, last = create_conversation_package(self.state, self.request("next", previous=first["continuation_token"]))
        frontier = Path(first["frontier_path"])
        before = frontier.read_bytes()
        loads = []
        clock = [1.0]
        def slow_load(path):
            data = load_json(path)
            if path.name == "manifest.json":
                loads.append(path)
                clock[0] = 2.0
            return data
        with patch.object(packages.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(packages, "load_json", side_effect=slow_load), self.assertRaises(SegmentCapturePending):
            recover_segment_gate(self.state, thread_ref="legacy", deadline=2.0)
        self.assertEqual(len(loads), 1)
        clock[0] = 1.0
        original = packages._require_projection_matches
        def slow_verify(*args, **kwargs):
            original(*args, **kwargs)
            clock[0] = 2.0
        with patch.object(packages.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(packages, "_require_projection_matches", side_effect=slow_verify), \
                self.assertRaises(SegmentCapturePending):
            recover_segment_gate(self.state, thread_ref="legacy", deadline=2.0)
        self.assertEqual(frontier.read_bytes(), before)
        self.assertEqual(recover_segment_gate(self.state, thread_ref="legacy")["current_token_sha256"],
                         last["token_sha256"])

    def test_expired_after_append_recovers_same_key_once(self):
        root = self.sealed("interrupted")
        clock = [1.0]
        original = packages._append_frontier_event
        def interrupted(*args):
            path = original(*args)
            clock[0] = 3.0
            return path
        with patch.object(packages.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(packages, "_append_frontier_event", side_effect=interrupted), \
                self.assertRaises(SegmentCapturePending):
            recover_segment_gate(self.state, thread_ref="legacy", deadline=2.0)
        recovered = recover_segment_gate(self.state, thread_ref="legacy")
        self.assertEqual(recovered["appended_segment_keys"], [])
        self.assertEqual(recovered["frontier_event_count"], 1)
        self.assertEqual(recovered["continuation_token"]["package_id"], root.name)

    def test_dated_return_requires_matching_downloaded_bytes_and_preserves_both_dates(self):
        root, original = create_conversation_package(self.state, self.request("parent"))
        before = {p: p.read_bytes() for p in root.iterdir() if p.is_file()}
        request = self.request("advice", thread="processing")
        result = self.root / "download.bin"
        result.write_bytes(b"Original result bytes")
        request.update(study_date=self.day, occurred_at="2026-08-31T02:00:00Z")
        request["source"].update(
            source_kind="explanation", answer_exposure="protected",
            web_result=dict(origin="project-A", task_id="synthetic-task", source_commit="a" * 40),
            supplement_of=[{key: original[key] for key in ("package_id", "package_sha256")}],
            downloaded_result_sha256=file_sha256(result),
        )
        for change in ({}, {"attachments": [dict(path=str(result), role="question_image")]},
                       {"source": {**request["source"], "web_result": {"origin": "project-A"}}},
                       {"capture_mode": "independent_unit",
                        "conversation": [dict(role="user", content="Fixture", created_at=original["captured_at"])]}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                create_conversation_package(self.state, {**request, **change})
        request["attachments"] = [dict(path=str(result), role="other_attachment")]
        for content in (b"", b"A different result"):
            result.write_bytes(content)
            with self.subTest(content=content), self.assertRaises(ValidationError):
                create_conversation_package(self.state, request)
        result.write_bytes(b"Original result bytes")
        with self.assertRaises(ValidationError):
            create_conversation_package(self.state, dict(request, thread_ref="legacy"))
        saved_root, saved = create_conversation_package(self.state, request)
        self.assertEqual((saved["study_date"], saved["captured_at"]), (self.day, request["occurred_at"]))
        attachment, = validate_conversation_package(saved_root)["attachments"]
        self.assertEqual((saved_root / attachment["path"]).read_bytes(), result.read_bytes())
        self.assertEqual(create_conversation_package(self.state, request)[1]["status"], "idempotent_noop")
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_dated_return_checks_source_pins_without_rewriting_sparse_historical_sources(self):
        artifact = self.root / "download.bin"
        artifact.write_bytes(b"Original project A result")
        version = "a" * 64
        article = "articles/a.md"
        cases = (
            (version, article, "b" * 64, article, False),
            (version, article, version, "articles/other.md", False),
            ("sha256:" + version, article, "sha256:" + "b" * 64, article, False),
            (version, article, version, article, True),
            ("sha256:" + version, article, version, article, True),
            (version, article, "sha256:" + version, article, True),
            (None, None, version, article, True),
            (version, article, None, None, True),
        )
        for index, (old_hash, old_article, new_hash, new_article, accepted) in enumerate(cases):
            with self.subTest(case=index):
                parent = self.request(f"parent-{index}", thread=f"study-{index}")
                returned = self.request(f"advice-{index}", thread=f"processing-{index}")
                for request, digest, location in ((parent, old_hash, old_article),
                                                  (returned, new_hash, new_article)):
                    for field, value in (("source_hash", digest), ("source_article", location)):
                        if value is None:
                            request["source"].pop(field, None)
                        else:
                            request["source"][field] = value
                root, receipt = create_conversation_package(self.state, parent)
                originals = {p: p.read_bytes() for p in root.iterdir() if p.is_file()}
                before = set(self.state.glob("packages/*/*"))
                returned.update(study_date=self.day, occurred_at="2026-08-28T10:00:00+08:00",
                                attachments=[dict(path=str(artifact), role="other_attachment")])
                returned["source"].update(
                    source_kind="explanation", answer_exposure="protected",
                    web_result=dict(origin="project-A", task_id="test-return", source_commit="a" * 40),
                    supplement_of=[{key: receipt[key] for key in ("package_id", "package_sha256")}],
                    downloaded_result_sha256=file_sha256(artifact))
                if accepted:
                    child, _ = create_conversation_package(self.state, returned)
                    self.assertEqual(load_json(child / "source.json")["identity"], returned["source"])
                    self.assertTrue(create_conversation_package(self.state, returned)[1]["replayed"])
                else:
                    with self.assertRaises(ValidationError):
                        create_conversation_package(self.state, returned)
                    self.assertEqual(set(self.state.glob("packages/*/*")), before)
                self.assertEqual({p: p.read_bytes() for p in originals}, originals)

    def legacy(self):
        return dict(event_type="sentence_captured", idempotency_key="old", occurred_at=self.day + "T10:00:00+08:00",
                    article=dict(article_id="SYN-source", source_id="SYN-source",
                                 source_article="articles/synthetic.md", source_hash="a" * 64),
                    source=dict(sentence_id="S01", source_sentence="Synthetic source.", source_kind="article"),
                    learning=dict(first_translation=None, user_evidence_verbatim="Synthetic",
                                  user_evidence=[], evidence_states=[], evidence_origin="synthetic_fixture"), candidates=[])

    def test_legacy_events_are_replay_only_and_completion_uses_existing_evidence(self):
        request = self.legacy()
        with self.assertRaises(ValidationError):
            events.append_event(self.state, request)
        self.assertFalse(list(self.state.glob("events/*/*.json")))
        event = events._build_event(request)
        path = self.state / "events" / self.day / (event["event_id"] + ".json")
        atomic_write_json(path, event)
        before = path.read_bytes()
        with self.assertRaises(ValidationError):
            events.append_event(self.state, dict(request, idempotency_key="correction",
                event_type="sentence_correction", supersedes_event_id=event["event_id"], correction_reason="clarification"))
        with self.assertRaises(IdempotencyConflict):
            events.append_event(self.state, {**request, "learning": {**request["learning"], "first_translation": "changed"}})
        recovered = events.append_event(self.state, request)
        self.assertTrue(recovered["replayed"])
        receipt = Path(recovered["receipt_path"])
        saved_receipt = receipt.read_bytes()
        self.assertFalse(load_json(receipt)["stages"]["package_visible"])
        self.assertEqual(events.append_event(self.state, request)["capture_id"], event["event_id"])
        self.assertEqual(receipt.read_bytes(), saved_receipt)
        self.assertEqual(path.read_bytes(), before)
        complete = dict(event_type="article_completed", article=request["article"], idempotency_key="completed",
                        completion=dict(study_date=self.day, effective_capture_event_ids=[event["event_id"]],
                                        capture_event_sha256={event["event_id"]: object_sha256(event)}))
        with self.assertRaises(ValidationError):
            events.append_event(self.state, dict(complete, learning=request["learning"]))
        self.assertEqual(events.append_event(self.state, complete)["status"], "created")
        self.assertTrue(events.append_event(self.state, complete)["replayed"])
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(list(self.state.glob("packages/*/*")))

    def test_mixed_legacy_candidate_event_and_receipts_survive_modern_unit(self):
        event = events._build_event(self.legacy())
        event_path = self.state / "events" / self.day / (event["event_id"] + ".json")
        atomic_write_json(event_path, event)
        identity = dict(model="fixture", reasoning_effort="test")
        item = dict(item_id="candidate-1", sequence=1, item="Synthetic", candidate_type="单词",
                    candidate_status="familiarity_candidate", tier="B", source_event_id=event["event_id"],
                    source_article=event["article"]["source_article"], article_source_hash=event["article"]["source_hash"],
                    evidence_states=[], evidence_origin="synthetic_fixture", user_evidence=[],
                    bank_status="new_candidate", mastered_status="not_mastered",
                    grounding=dict(status="not_requested", user_evidence_ref=None, writing_pattern={},
                                   writing_vocabulary={}, syllabus_occurrence={}, sentence_pattern={},
                                   old_word_sources=[], naturalness_check=None),
                    card=dict(meaning="fixture meaning", source_translation="test", usage="fixture", review_note=""),
                    **{key: event["source"][key] for key in ("source_kind", "source_sentence", "sentence_hash")})
        candidate = dict(schema_version="english_luna_candidate_v1", candidate_id="legacy", study_date=self.day,
                         source_id="SYN-source", article_id="SYN-source", article_source_hash="a" * 64,
                         created_at=event["occurred_at"], producer=dict(role="luna_candidate_consumer",
                             model="fixture", prompt_version="test"), runtime_identity=dict(
                             requested=identity, observed=identity, status="requested_unverified",
                             provenance=dict(source="request_only", reference=None, observed_at=event["occurred_at"])),
                         capture_event_ids=[event["event_id"]], capture_event_sha256={event["event_id"]: object_sha256(event)},
                         formal_write_count=0, formal_writeback="none", validation=dict(status="PASS", blockers=[]),
                         items=[item])
        candidate_path = self.state / "candidates" / self.day / "old.json"
        atomic_write_json(candidate_path, candidate)
        original, _ = create_conversation_package(self.state, self.request("old-receipt", thread="old-receipt"))
        receipt_path = original / "receipt.json"
        old = load_json(receipt_path)
        old["schema_version"] = packages.LEGACY_PACKAGE_RECEIPT_SCHEMA_VERSION
        for field in ("segment_key", "request_sha256", "thread_ref_sha256", "captured_at",
                      "previous_token_sha256", "continuation_token", "token_sha256", "segment_gate_status"):
            old.pop(field)
        atomic_write_json(receipt_path, old)
        before = {p: p.read_bytes() for p in (event_path, candidate_path, receipt_path)}
        _, modern = create_conversation_package(self.state, dict(self.request("current"), capture_mode="independent_unit"))
        self.assertEqual(packages.read_package_receipt(original)["captured_at"], self.day + "T09:00:00+08:00")
        old_candidate = validate_luna_candidate_file(candidate_path, state_dir=self.state)
        self.assertEqual((old_candidate["capture_event_count"], old_candidate["item_count"]), (1, 1))
        self.assertIn("fixture meaning", render_luna_candidate(load_json(candidate_path)))
        self.assertEqual(events.load_events(self.state), [event])
        self.assertEqual({r["package_id"] for r in packages.package_records(self.state, self.day)},
                         {old["package_id"], modern["package_id"]})
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertEqual(list(candidate_path.parent.iterdir()), [candidate_path])

    def test_cli_freezes_only_the_named_event_within_the_authorized_package(self):
        request = self.request("cli")
        _, receipt = create_conversation_package(self.state, request)
        _, other = create_conversation_package(self.state, self.request("other", thread="other"))
        scope = dict(package_id=receipt["package_id"], event_key="cli-observation",
                     user_message_pointer="conversation.json#/messages/0",
                     user_response_sha256=text_sha256(request["conversation"][0]["content"]))
        path = self.root / "scope.json"
        atomic_write_json(path, scope)
        args = ["freeze-nightly", "--state-dir", str(self.state), "--repo-root", str(self.repo),
                "--date", self.day, "--learning-event-scope-json", str(path)]
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            status = pipeline_main(args)
        self.assertEqual(status, 0, errors.getvalue())
        frozen = load_json(Path(json.loads(output.getvalue())["manifest"]))
        document, = frozen["package_documents"]
        self.assertEqual(document["learning_event_scope"], scope)
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            self.assertEqual(pipeline_main([*args, "--package-id", other["package_id"]]), 2)
        self.assertFalse(learning_events_path(self.repo).exists())

    def test_one_event_scope_excludes_other_answers_from_proposal_ledger_and_receipt(self):
        request = self.request("two-attempts")
        request["conversation"] = [
            dict(role="user", content="My first answer."),
            dict(role="assistant", content="Please review the wording."),
            dict(role="user", content="My second answer."),
        ]
        root, package = create_conversation_package(self.state, request)
        pid = package["package_id"]
        original = (root / "conversation.json").read_bytes()
        scope = dict(package_id=pid, event_key="only-first", user_message_pointer="conversation.json#/messages/0",
                     user_response_sha256=text_sha256("My first answer."))
        documents = packages.package_records(self.state, self.day)
        for change in ({"package_id": "not-in-batch"}, {"user_message_pointer": "conversation.json#/messages/1"},
                       {"user_message_pointer": "conversation.json#/messages/23"}, {"user_response_sha256": "short"}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                scope_learning_event_documents(documents, {**scope, **change})
        manifest_path, manifest = freeze_nightly(self.state, self.repo, study_date=self.day,
                                                package_ids={pid}, learning_event_scope=scope)
        self.assertEqual(manifest["package_documents"][0]["learning_event_scope"], scope)
        self.assertNotEqual(manifest["batch_id"], freeze_nightly(self.state, self.repo, study_date=self.day)[1]["batch_id"])
        ref = dict(package_id=pid, package_sha256=package["package_sha256"],
                   pointer=scope["user_message_pointer"], kind="user_message")
        other_ref = dict(ref, pointer="conversation.json#/messages/2")
        event = dict(event_key=scope["event_key"], kind="answer", origin="daily", task_id=None, source_commit=None,
                     source_id=request["source"]["source_id"], unit_id=request["source"]["sentence_id"], bank_ids=[],
                     sentence_pattern_ids=[], concept_ids=[], observed_at=request["occurred_at"], outcome="unresolved",
                     hint_dependence="not_observed", reasoning_status="not_observed", user_response="My first answer.",
                     reasoning="", correction="")
        action = dict(action_id="A1", action_type="learning_event_append", reason="Preserve only this response",
                      evidence_refs=[ref], event=event)
        producer = dict(role="sol_nightly_reviewer", model="fixture", prompt_version="test")
        common = dict(batch_id=manifest["batch_id"], batch_manifest_sha256=file_sha256(manifest_path),
                      created_at=manifest["frozen_at"], action_set_id="only-first", producer=producer,
                      formal_write_count=0)
        proposal = dict(schema_version="english_sol_actions_v2", **common, formal_writeback="none",
                        actions=[action], unresolved=[])
        second = dict(action, action_id="A2", evidence_refs=[other_ref],
                      event=dict(event, event_key="second", user_response="My second answer."))
        for choices in ([action, second], [second], [dict(action, evidence_refs=[ref, other_ref])],
                        [dict(action, event=dict(event, event_key="other-key"))],
                        [dict(action, event=dict(event, user_response="first answer."))]):
            with self.subTest(choices=choices), self.assertRaises(ValidationError):
                validate_sol_actions(json.loads(json.dumps(dict(proposal, actions=choices))), manifest,
                                     file_sha256(manifest_path), repo_root=self.repo)
        self.assertFalse(learning_events_path(self.repo).exists())
        actions_path = self.root / "only-first.actions.json"
        atomic_write_json(actions_path, proposal)
        args = dict(manifest_path=manifest_path, actions_path=actions_path)
        dry_path, dry = apply_nightly(self.state, self.repo, **args, apply=False)
        self.assertEqual(dry["package_dispositions"], {pid: "incomplete"})
        support = dict(schema_version="english_sentence_support_proposal_v1", **common, proposal_id="one-event",
                       expected_index_sha256=current_index_sha256(self.state), background_processing="none", records=[])
        support_path = manifest_path.with_suffix(".support.json")
        atomic_write_json(support_path, support)
        preflight, _ = preflight_sentence_support(self.state, manifest_path=manifest_path,
            proposal_path=support_path, dry_run_receipt_path=dry_path, expected_completed_ids=set())
        apply_args = dict(args, apply=True, authorization=manifest["batch_id"], support_preflight_path=preflight)
        receipt_path, receipt = apply_nightly(self.state, self.repo, **apply_args)
        self.assertEqual(receipt["package_dispositions"], {pid: "incomplete"})
        self.assertEqual(receipt["authorization"]["learning_event_scope"], scope)
        packages.validate_canonical_writer_closeout(self.state, receipt_path)
        result, = receipt["action_results"]
        self.assertEqual(result["evidence_refs"], [ref])
        wrong = dict(result, evidence_refs=[other_ref], resolved_evidence=[
            row["binding"] for row in packages.validate_evidence_refs([other_ref], documents)])
        for changed in ([wrong], [result, result], [dict(result, assigned_id="unrelated")]):
            with self.assertRaises(ValidationError):
                validate_receipt_resolved_evidence(dict(receipt, action_results=changed), manifest)
        for change in ({"authorization": {}}, {"package_dispositions": {pid: "completed"}}):
            with self.assertRaises(ValidationError):
                validate_receipt_resolved_evidence({**receipt, **change}, manifest)
        self.assertEqual(apply_nightly(self.state, self.repo, **apply_args)[0], receipt_path)
        row, = load_learning_events(learning_events_path(self.repo))
        self.assertEqual(row["event"], event)
        self.assertEqual((root / "conversation.json").read_bytes(), original)
        self.assertEqual(packages.package_records(self.state, self.day), documents)


class UnitCaptureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.native = self.root / "learner"
        self.repo = self.root / "fixture"
        self.state = self.repo / "intake"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root)}, clear=True))
        self.enterContext(patch.object(current_unit, "REPO_ROOT", self.native))
        self.rollout = self.root / "outside.jsonl"
        self.rows = [dict(type="session_meta", payload=dict(id="test-session")),
                     dict(type="turn_context", payload=dict(turn_id="turn-1")),
                     self.message("u1", "First response.")]
        self.write_log()
        self.argv = ["save", "--repo-root", str(self.repo), "--state-dir", str(self.state),
                     "--session-id", "test-session", "--rollout", str(self.rollout), "--start-line", "3",
                     "--unit-id", "turn-1", "--source-kind", "user_provided",
                     "--source-text", "Synthetic private text.", "--answer-exposure", "answer_free"]

    @staticmethod
    def message(mid, content):
        return dict(type="response_item", timestamp="2026-01-01T02:00:00Z",
                    payload=dict(type="message", role="user", id=mid, content=[dict(type="input_text", text=content)]))

    def write_log(self):
        self.rollout.write_text("".join(json.dumps(row) + "\n" for row in self.rows))

    def invoke(self, *flags, code=0):
        out = StringIO()
        with redirect_stdout(out):
            status = current_unit.main([*self.argv, *flags])
        self.assertEqual(status, code, out.getvalue())
        return json.loads(out.getvalue())

    def test_rehearsal_rejects_mixed_roots_mismatched_identity_and_native_transcripts(self):
        for repo, state in ((self.native, self.state), (self.repo, self.native / "intake"),
                            (self.repo, self.native / "intake" / "child"), (self.native, self.native / "intake")):
            for extra in ([], ["--source-id", "SYN-X"]):
                with self.subTest(repo=repo, state=state, extra=extra), \
                        patch.object(current_unit, "create_conversation_package") as save:
                    result = self.invoke("--repo-root", str(repo), "--state-dir", str(state), *extra, code=2)
                    self.assertEqual(result["status"], "capture_pending")
                    save.assert_not_called()
        self.invoke("--session-id", "other-session", code=2)
        native_log = self.root / ".codex/sessions/log.jsonl"
        native_log.parent.mkdir(parents=True)
        native_log.write_bytes(self.rollout.read_bytes())
        self.invoke("--rollout", str(native_log), code=2)
        self.rows[0]["payload"]["synthetic"] = True
        self.write_log()
        native_log.write_bytes(self.rollout.read_bytes())
        self.invoke("--repo-root", str(self.native), "--state-dir", str(self.native / "intake"),
                    "--rollout", str(native_log), code=2)
        self.assertFalse(self.native.exists())
        self.assertEqual(self.invoke("--source-id", "SYN-X")["status"], "created")

    def test_turn_label_cannot_become_a_sentence_id_without_a_source(self):
        saved = self.invoke()
        self.assertIn("source.segment_identity", saved["missing_fields"])
        source = load_json(Path(saved["package_path"]) / "source.json")["identity"]
        self.assertEqual(source["unit_id"], "turn-1")
        self.assertNotIn("sentence_id", source)
        self.assertEqual(self.invoke()["status"], "idempotent_noop")
        args = current_unit.parser().parse_args(self.argv + ["--source-kind", "article",
                   "--unit-id", "S05", "--source-id", "SYN-bound"])
        sent = dict(source_id="SYN-bound", source_hash="a" * 64, reference_id="ref",
                    source_article="articles/synthetic.md", unit=dict(unit_id="S05", sentence_id="S05",
                    kind="article", text="Synthetic private text."))
        self.assertEqual(current_unit.source_for(args, (sent, {"call_id": "fixture"}))["sentence_id"], "S05")

    def test_missing_source_and_changed_original_preserve_boundaries_without_echoing_private_text(self):
        absent = self.root / "absent.txt"
        failed = self.invoke("--source-text-file", str(absent), code=2)
        self.assertIn(absent.name, failed["message"])
        retry = failed["save_args"]
        self.assertEqual((retry["rollout"], retry["session_id"], retry["start_line"], retry["end_line"]),
                         (str(self.rollout), "test-session", 3, 3))
        self.assertEqual(retry["source_text_file"], str(absent))
        self.assertNotIn("Synthetic private text.", json.dumps(failed))
        self.rows[-1] = self.message("u1", "Altered original.")
        self.write_log()
        changed = self.invoke("--end-line", "3", "--selection-sha256", retry["selection_sha256"], code=2)
        self.assertIn("differ", changed["message"])
        self.assertFalse(list(self.state.glob("packages/*/*")))

    def test_pending_web_transfer_reuses_seal_without_new_messages_or_accidental_scope_growth(self):
        missing = self.root / "missing.png"
        options = ["--review-route", "web", "--attachment", "question_image:" + str(missing)]
        with patch.object(current_unit, "segment_zip", side_effect=OSError("synthetic ZIP destination unavailable")):
            failed = self.invoke(*options, code=2)
        self.assertTrue(failed["package_sealed"])
        self.assertEqual(failed["formal_write_count"], 0)
        self.assertEqual(failed["save_args"]["attachment"], ["question_image:" + str(missing)])
        self.assertIn("attachments.question_image.missing.png.original_unavailable", failed["missing_fields"])
        self.assertIn("ZIP destination unavailable", failed["message"])
        self.rows.append(self.message("u2", "An unrelated next unit."))
        self.write_log()
        retry = failed["save_args"]
        with patch.object(current_unit, "segment_zip", return_value={"zip_path": "fixture.zip"}) as zipped:
            saved = self.invoke(*options, "--end-line", str(retry["end_line"]),
                                "--selection-sha256", retry["selection_sha256"])
            zipped.assert_called_once_with(self.repo, self.state, failed["package_id"])
        self.assertEqual((saved["package_id"], saved["package_sha256"], saved["status"], saved["message_count"]),
                         (failed["package_id"], failed["package_sha256"], "idempotent_noop", 1))
        self.assertEqual(len(list(self.state.glob("packages/*/*"))), 1)

    def test_interrupted_preseal_recovers_reserved_identity_and_rejects_text_file_drift(self):
        source = self.root / "source.txt"
        source.write_text("Original source.")
        with patch.object(packages, "_seal_package", side_effect=OSError("synthetic preseal failure")):
            failed = self.invoke("--source-text-file", str(source), code=2)
        retry = failed["save_args"]
        self.assertNotIn("package_sealed", failed)
        self.assertEqual(retry["source_text_sha256"], file_sha256(source))
        self.assertFalse(list(self.state.glob("packages/*/*")))
        flags = ["--source-text-file", str(source), "--source-text-sha256", retry["source_text_sha256"],
                 "--end-line", str(retry["end_line"]), "--selection-sha256", retry["selection_sha256"]]
        source.write_text("Different source.")
        changed = self.invoke(*flags, code=2)
        self.assertIn("source text differs", changed["message"])
        source.write_text("Original source.")
        saved = self.invoke(*flags)
        self.assertEqual((saved["package_id"], saved["request_sha256"]),
                         (failed["package_id"], failed["request_sha256"]))

    def test_after_seal_interruption_returns_original_package_id_and_turn_selection(self):
        def interrupted(*args, **kwargs):
            return create_conversation_package(*args, **kwargs, fault_after_package=True)
        with patch.object(current_unit, "create_conversation_package", side_effect=interrupted):
            failed = self.invoke("--turn-id", "turn-1", code=2)
        self.assertEqual(failed["save_args"]["turn_id"], ["turn-1"])
        self.assertEqual(failed["save_args"]["end_line"], 3)
        saved = self.invoke("--turn-id", "turn-1", "--end-line", "3")
        self.assertEqual((saved["status"], saved["package_id"]), ("idempotent_noop", failed["package_id"]))

    def test_derived_attachment_preserves_source_page_purpose_and_gaps_without_changing_original(self):
        original = self.root / "scan.png"
        original.write_bytes(b"synthetic drawing")
        derived = self.root / "transcript.txt"
        derived.write_text("machine reading")
        metadata = dict(path=str(derived), kind="machine_transcript", page=4, purpose="compare ambiguous word",
                        source_sha256=file_sha256(original))
        absent = dict(path=str(self.root / "notes.txt"), kind="uncertainty_note")
        options = ["--attachment", "user_work_image:" + str(original), "--derived-attachment", json.dumps(metadata),
                   "--derived-attachment", json.dumps(absent)]
        saved = self.invoke(*options)
        manifest = validate_conversation_package(Path(saved["package_path"]))
        source, = [row for row in manifest["attachments"] if row["role"] == "user_work_image"]
        draft, = [row for row in manifest["attachments"] if "derivation" in row]
        self.assertEqual(draft["role"], "other_attachment")
        self.assertEqual(draft["derivation"], {k: v for k, v in metadata.items() if k != "path"})
        self.assertEqual(source["sha256"], file_sha256(original))
        self.assertEqual(draft["sha256"], file_sha256(derived))
        self.assertIn("attachments.uncertainty_note.notes.txt.derived_unavailable", saved["missing_fields"])
        self.assertEqual(self.invoke(*options)["status"], "idempotent_noop")
        for changes in ({"source_sha256": "0" * 64}, {"page": False}, {"page": 0}, {"purpose": " "}):
            with self.subTest(changes=changes):
                failed = self.invoke("--attachment", "user_work_image:" + str(original), "--derived-attachment",
                                     json.dumps(dict(metadata, **changes)), code=2)
                self.assertIn("derived attachment", failed["message"])
        self.assertEqual(validate_conversation_package(Path(saved["package_path"])), manifest)

    def test_derived_only_notes_record_unknown_metadata_and_cannot_impersonate_an_original(self):
        note = self.root / "note.txt"
        note.write_text("Uncertain text")
        metadata = dict(kind="uncertainty_note", path=str(note))
        saved = self.invoke("--derived-attachment", json.dumps(metadata))
        self.assertTrue({f"attachments.ATT-001.derivation.{field}" for field in ("source_sha256", "page", "purpose")}
                        <= set(saved["missing_fields"]))
        request = dict(thread_ref="other", idempotency_key="note", segment_key="note",
                       occurred_at="2026-01-01T02:00:00Z", conversation=[dict(role="user", content="Fixture")],
                       attachments=[dict(path=str(note), role="user_work_image", derivation=dict(kind="uncertainty_note"))])
        with self.assertRaises(ValidationError):
            create_conversation_package(self.state, request)
        self.invoke("--attachment", "user_work_image:" + str(note), "--derived-attachment", json.dumps(metadata), code=2)
