"""Writer contract probes. Every source, formal row and transaction is synthetic."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

from english_pipeline import writer
from english_pipeline.constants import MASTER_HEADER, MASTERED_HEADER, SP_FIELDS
from english_pipeline.errors import AuthorizationError, ValidationError
from english_pipeline.formal import read_csv, serialize_csv
from english_pipeline.learning_state import load_learning_events
from english_pipeline.media_sources import media_gaps
from english_pipeline.nightly import freeze_nightly
from english_pipeline.packages import create_conversation_package
from english_pipeline.sentence_support import preflight_sentence_support
from english_pipeline.util import atomic_write_json, file_sha256, load_json
from tests.english_pipeline import test_direct_packages as fixtures
from tests.english_pipeline.test_media_sources import ORIGINAL, SENTENCE, POINTER
from tests.english_pipeline.test_properties_formal_receipts import batch


DAY = "2026-08-27"
STAMP = DAY + "T09:00:00+08:00"
IDENTITY = dict(source_id="news", source_hash="b" * 64, source_kind="article",
                answer_exposure="answer_free", sentence_id="S01", source_sentence="A café opened.")
ORIGINAL_ROW = dict(dict.fromkeys(MASTER_HEADER, ""), id="old", item="café", date=DAY,
                    last_seen=DAY, type="单词", writing_value="一般", source_article="news",
                    source_sentence="A coffee shop closed.", meaning="wrong", appear_count=1)


class WriterContract(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.DirectConversationPackageTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.state, self.repo = self.fx.state, self.fx.repo
        self.bank = self.repo / "bank/master_bank.csv"
        self.bank.write_bytes(serialize_csv([ORIGINAL_ROW, dict(ORIGINAL_ROW, id="other", item="else")], MASTER_HEADER))
        self.n = 0

    def capture(self, source=IDENTITY, *, reply="a coffee shop", tagged=False):
        self.n += 1
        request = self.fx._request("source-" + str(self.n), resolved=True)
        request.update(source=source, conversation=[dict(role="user", content="I guessed bakery."),
                                                   dict(role="assistant", content=reply)])
        if tagged:
            request["conversation"][0]["metadata"] = {"evidence_tags": ["independent_correct_use"]}
        _, receipt = create_conversation_package(self.state, request)
        return {**{k: receipt[k] for k in ("package_id", "package_sha256")},
                "pointer": POINTER, "kind": "source_text"}

    @staticmethod
    def action(kind, *refs, **args):
        return dict(action_type=kind, reason="Synthetic.", evidence_refs=list(refs), **args)

    def update(self, ref, **fields):
        return self.action("master_bank_update", ref, record_id="old", updates=fields)

    def insert(self, ref, sentence, article="news", *extra):
        return self.action("master_bank_insert", ref, *extra,
                           row=dict(ORIGINAL_ROW, id="", item="opened", source_article=article, source_sentence=sentence))

    def draft(self, *actions, **limits):
        manifest_path, manifest = freeze_nightly(self.state, self.repo, study_date=DAY, **limits)
        proposal = dict(schema_version="english_sol_actions_v2", action_set_id="draft",
                        batch_id=manifest["batch_id"], batch_manifest_sha256=file_sha256(manifest_path),
                        created_at=STAMP, producer={"role": "sol_nightly_reviewer"}, formal_write_count=0,
                        formal_writeback="none", unresolved=[],
                        actions=[dict(deepcopy(a), action_id=f"a{i}") for i, a in enumerate(actions)])
        path = self.fx.root / "actions.json"
        atomic_write_json(path, proposal)
        return dict(manifest_path=manifest_path, actions_path=path, authorization=manifest["batch_id"])

    def validate(self, *actions, **limits):
        args = self.draft(*actions, **limits)
        writer.validate_sol_actions(load_json(args["actions_path"]), load_json(args["manifest_path"]),
                                    file_sha256(args["manifest_path"]), repo_root=self.repo)

    def preflight(self, args, *, media=False):
        manifest_path = args["manifest_path"]
        dry_path, _ = writer.apply_nightly(self.state, self.repo, **args)
        proposal = self.fx._write_support_proposal_fixture(self.state, self.repo, manifest_path, dry_path)
        if media:
            document = load_json(proposal)
            for record in document["records"]:
                record.update(record_kind="protected_sidecar", history_episodes=[])
                record["source_identity"]["source_kind"] = "unknown"
            atomic_write_json(proposal, document)
        preflight_sentence_support(self.state, manifest_path=manifest_path, proposal_path=proposal,
                                   dry_run_receipt_path=dry_path,
                                   expected_completed_ids={r["package_id"] for r in load_json(proposal)["records"]})

    def test_exact_source_updates_preserve_spaces_and_unicode(self):
        original = "A  cafe\u0301 opened."
        ref = self.capture(dict(IDENTITY, source_sentence=original))
        for altered in ("A  café opened.", "A cafe\u0301 opened.", " A café opened. ", "A\t\n café opened."):
            with self.subTest(altered=altered):
                args = self.draft(self.update(ref, source_sentence=altered))
                proposal = load_json(args["actions_path"])
                writer.validate_sol_actions(proposal, load_json(args["manifest_path"]), file_sha256(args["manifest_path"]))
                self.assertEqual(proposal["actions"][0]["updates"]["source_sentence"].encode(), original.encode())
        for changed in ("A café.", "A café opened", "A cafe opened.", "A Café opened.", "A café never opened."):
            with self.subTest(changed=changed), self.assertRaises(ValidationError):
                self.validate(self.update(ref, source_sentence=changed))
        args = self.draft(self.update(ref, source_sentence="A café opened."), self.correction(ref, value=original))
        proposal_bytes = args["actions_path"].read_bytes()
        self.preflight(args)
        applied = writer.apply_nightly(self.state, self.repo, **args, apply=True)
        self.assertEqual(read_csv(self.bank, MASTER_HEADER)[0]["source_sentence"].encode(), original.encode())
        self.assertEqual(args["actions_path"].read_bytes(), proposal_bytes)
        self.assertEqual(writer.apply_nightly(self.state, self.repo, **args, apply=True), applied)

    def test_equivalent_distinct_originals_require_an_exact_choice(self):
        first = self.capture()
        other = self.capture(dict(IDENTITY, source_sentence="A  café opened."))
        for refs in ((first, other), (other, first)):
            action = self.action("master_bank_update", *refs, record_id="old",
                                 updates={"source_sentence": "A\tcafé opened."})
            with self.assertRaisesRegex(ValidationError, "multiple originals"):
                self.validate(action)
            self.validate(dict(action, updates={"source_sentence": IDENTITY["source_sentence"]}))

    def test_split_option_rejects_assistant_synthesis_and_wrong_option(self):
        source = dict(IDENTITY, source_kind="option", question_id="Q21", unit_id="Q21-B",
                      options={"A": "A shop closed.", "B": "A café opened."}, prompt="What happened?")
        synthesis = "What happened? [B] A café opened."
        ref = self.capture(source, reply=synthesis)
        option = dict(ref, pointer="source.json#/identity/options/B")
        assistant = dict(ref, pointer="conversation.json#/messages/1", kind="assistant_message")
        self.validate(self.insert(option, source["options"]["B"]))
        self.validate(self.insert(ref, source["source_sentence"]))
        for action in (self.insert(assistant, synthesis, "news", option),
                       self.insert(dict(option, pointer="source.json#/identity/options/A"), source["options"]["A"])):
            with self.subTest(sentence=action["row"]["source_sentence"]), self.assertRaises(ValidationError):
                self.validate(action)

    def test_notebooklm_identity_is_distinct_from_original_media(self):
        for kind in ("NotebookLM", "notebooklm_summary", "nblm"):
            wrong = media_gaps(dict(ORIGINAL, source_kind=kind))
            self.assertIn("source.source_id", wrong)
            self.assertIn("source.raw_path", wrong)
            right = media_gaps(dict(ORIGINAL, source_kind=kind, source_id="RAW-NBLM-20310203-002",
                                    raw_path="raw/notebooklm/clip.txt"))
            self.assertEqual(right, {"source.original_media"})

    def test_cue_time_and_text_are_bound_to_the_same_raw_bytes(self):
        for suffix in ("srt", "vtt"):
            path = self.repo / f"raw/video/clip.{suffix}"
            path.parent.mkdir(parents=True, exist_ok=True)
            data = ("1\n00:00:00,000 --> 00:00:02,000\n" + SENTENCE
                    + "\n\n2\n00:00:03,000 --> 00:00:05,000\nAnother line.\n")
            if suffix == "vtt":
                data = "WEBVTT\n\n" + data.replace(",", ".")
            path.write_text(data)
            source = dict(ORIGINAL, raw_path=str(path.relative_to(self.repo)), source_hash=file_sha256(path))
            for stamp in (0, 1.25, [0, 2]):
                self.validate(self.insert(self.capture(dict(source, timestamp=stamp)), SENTENCE, "ferry.md"))
            for changes in (dict(timestamp=3), dict(timestamp=2), dict(timestamp=[0, 4]),
                            dict(source_hash="c" * 64), dict(source_sentence="Another line.")):
                candidate = dict(source, **changes)
                with self.subTest(suffix=suffix, changes=changes), self.assertRaises(ValidationError):
                    self.validate(self.insert(self.capture(candidate), candidate["source_sentence"], "ferry.md"))

    def test_missing_media_time_blocks_updates_patterns_and_review_but_not_holds(self):
        bad = self.capture(dict(ORIGINAL, timestamp=None), tagged=True)
        event = self.correction(bad)
        event["event"]["source_id"] = ORIGINAL["source_id"]
        fields = dict.fromkeys(SP_FIELDS, "example")
        fields.update({"结构拆解": ["part"], "来源与示例": [SENTENCE], "use_count": 0})
        for action in (self.update(bad, usage="new"), event, self.mastery(bad),
                       self.action("sentence_pattern_append", bad, fields=fields),
                       self.action("sentence_pattern_merge", bad, existing_sp_id="SP-001", additions={"use_count_increment": 1}),
                       self.action("review_exclusion_append", bad, item="boat", bank_id="old", sentence_evidence=[SENTENCE])):
            with self.subTest(kind=action["action_type"]), self.assertRaises(ValidationError):
                self.validate(action)
        self.validate(self.action("skip_duplicate", bad, target="old", item="boat"))

    def test_unauthorized_pattern_cannot_ride_a_bank_batch(self):
        ref = self.capture()
        update = self.update(ref, usage="recent")
        merge = self.action("sentence_pattern_merge", ref, existing_sp_id="SP-001", additions={"use_count_increment": 1})
        args = self.draft(update, merge)
        manifest = load_json(args["manifest_path"])
        manifest["authorization"]["scope"] = ["master_bank"]
        with self.assertRaises(AuthorizationError):
            writer.validate_sol_actions(load_json(args["actions_path"]), manifest, file_sha256(args["manifest_path"]),
                                        repo_root=self.repo)

    def test_no_meaning_change_without_same_target_correction(self):
        ref = self.capture()
        quote = dict(ref, pointer="conversation.json#/messages/1", kind="assistant_message")
        update = self.update(quote, meaning="a coffee shop")
        with self.assertRaises(ValidationError):
            writer.apply_nightly(self.state, self.repo, **self.draft(update))
        self.assertEqual(read_csv(self.bank, MASTER_HEADER)[0]["meaning"], "wrong")

    def test_crash_rollback_distinguishes_absent_and_empty_ledgers(self):
        with batch(False, False) as (case, args):
            events = case.repo / "bank/learning_events.jsonl"
            reviews = case.repo / "bank/review_exclusion_ledger.jsonl"
            self.assertFalse(events.exists() or reviews.exists())
            with self.assertRaises(writer.SimulatedWriterCrash):
                writer.apply_nightly(case.state, case.repo, **args, fault_after_replacements=1)
            report = writer.recover_nightly(case.state, case.repo)
            self.assertEqual(report["recovered"][0]["status"], "RECOVERED_ROLLBACK")
            self.assertFalse(events.exists() or reviews.exists())

    def test_disk_readback_fault_rolls_back_only_changed_files(self):
        with batch(False, False) as (case, args):
            bank = case.repo / "bank/master_bank.csv"
            before = bank.read_bytes()
            def verify(path, header):
                if path == bank.resolve() and bank.read_bytes() != before:
                    raise ValidationError("fixture readback failure")
                return read_csv(path, header)
            with patch.object(writer, "read_csv", side_effect=verify), self.assertRaises(ValidationError):
                writer.apply_nightly(case.state, case.repo, **args)
            self.assertEqual(bank.read_bytes(), before)
            self.assertFalse((bank.parent / "learning_events.jsonl").exists())

    def correction(self, ref, *, value="a coffee shop", target="old", kind="correction"):
        user = dict(ref, pointer="conversation.json#/messages/0", kind="user_message")
        explanation = dict(ref, pointer="conversation.json#/messages/1", kind="assistant_message")
        event = dict(event_key="correct-1", kind=kind, origin="daily", task_id=None, source_commit=None,
                     source_id="news", unit_id="S01", bank_ids=[target], sentence_pattern_ids=[], concept_ids=[],
                     observed_at=STAMP, outcome="incorrect", hint_dependence="not_observed",
                     reasoning_status="not_observed", user_response="I guessed bakery.", reasoning="", correction=value)
        return self.action("learning_event_append", ref, user, explanation, event=event)

    def test_correction_links_old_row_new_event_and_duplicate_replay(self):
        ref = self.capture()
        quote = dict(ref, pointer="conversation.json#/messages/1", kind="assistant_message")
        update = self.update(quote, meaning="a coffee shop")
        for changes in (dict(target="other"), dict(kind="answer"), dict(value="coffee")):
            args = self.draft(update, self.correction(ref, **changes))
            with self.subTest(changes=changes), self.assertRaisesRegex(ValidationError, "matching new correction"):
                writer.apply_nightly(self.state, self.repo, **args)
        other_package = self.capture()
        with self.assertRaisesRegex(ValidationError, "matching new correction"):
            writer.apply_nightly(self.state, self.repo, **self.draft(update, self.correction(other_package)))
        # Both orders work. Only actual changes require another correction event.
        self.assertEqual(writer.apply_nightly(self.state, self.repo,
                                             **self.draft(update, self.correction(ref)))[1]["status"], "DRY_RUN_VALID")
        args = self.draft(self.correction(ref), update, authorization_scope=["learning_events", "master_bank"])
        self.preflight(args)
        result = writer.apply_nightly(self.state, self.repo, **args, apply=True)
        self.assertEqual(writer.apply_nightly(self.state, self.repo, **args, apply=True), result)
        event, = load_learning_events(self.bank.parent / "learning_events.jsonl")
        link, = result[1]["validation"]["correction_events"]
        self.assertEqual(link, {"action_id": "a1", "record_id": "old", "field": "meaning", "event_id": event["event_id"]})
        self.assertEqual(read_csv(self.bank, MASTER_HEADER)[0]["meaning"], "a coffee shop")
        transaction, = (self.state / "nightly").glob("**/transaction.json")
        backup = Path(load_json(transaction)["preimages"]["master_bank"])
        self.assertEqual(read_csv(backup, MASTER_HEADER)[0]["meaning"], "wrong")
        self.assertFalse((self.bank.parent / "review_exclusion_ledger.jsonl").exists())

    def test_sentence_change_requires_matching_source_event_and_preserves_noop(self):
        ref = self.capture()
        update = self.update(ref, source_sentence=IDENTITY["source_sentence"])
        with self.assertRaisesRegex(ValidationError, "matching new correction"):
            writer.apply_nightly(self.state, self.repo, **self.draft(update, self.correction(ref)))
        args = self.draft(update, self.correction(ref, value=IDENTITY["source_sentence"]))
        _, receipt = writer.apply_nightly(self.state, self.repo, **args)
        self.assertEqual(receipt["validation"]["correction_events"][0]["field"], "source_sentence")
        self.bank.write_bytes(serialize_csv([dict(ORIGINAL_ROW, source_sentence=IDENTITY["source_sentence"])], MASTER_HEADER))
        _, noop = writer.apply_nightly(self.state, self.repo, **self.draft(update))
        self.assertEqual(noop["status"], "DRY_RUN_NO_ACTION")

    def test_restricted_review_note_destination_is_stable_and_explicit(self):
        ref = self.capture()
        note = self.update(ref, review_note="EXAM-READING-2020-T1")
        limits = dict(authorization_scope=["master_bank"], authorization_fields={"master_bank": ["review_note"]},
                      authorization_targets={"master_bank": ["old"]})
        full = self.draft(note)
        narrow = self.draft(note, **limits)
        self.assertNotEqual(full["authorization"], narrow["authorization"])
        self.assertEqual(narrow["authorization"], self.draft(note, **limits)["authorization"])
        for changed in (dict(note, record_id="other"), self.update(ref, usage="not in scope")):
            with self.subTest(changed=changed), self.assertRaises(AuthorizationError):
                self.validate(changed, **limits)
        with self.assertRaises(AuthorizationError):
            self.validate(note, **dict(limits, authorization_fields={"master_bank": ["usage"]}))
        self.preflight(self.draft(note, **limits))
        _, receipt = writer.apply_nightly(self.state, self.repo, **narrow, apply=True)
        self.assertEqual(receipt["authorization"]["origin"], {"command": "apply-nightly", "id": narrow["authorization"]})
        self.assertEqual(receipt["authorization"]["fields"], {"master_bank": ["review_note"]})
        self.assertEqual(receipt["authorization"]["targets"], {"master_bank": ["old"]})
        self.assertEqual([r["review_note"] for r in read_csv(self.bank, MASTER_HEADER)], ["EXAM-READING-2020-T1", ""])

    def test_restricted_destination_and_indirect_review_effects(self):
        ref = self.capture()
        merge = self.action("sentence_pattern_merge", ref, existing_sp_id="SP-001", additions={"use_count_increment": 1})
        self.validate(merge, authorization_scope=["sentence_patterns"], authorization_targets={"sentence_patterns": ["SP-001"]})
        for limits in (dict(authorization_scope=[]), dict(authorization_scope=["master_bank"]),
                       dict(authorization_scope=["sentence_patterns"], authorization_targets={"sentence_patterns": ["SP-002"]})):
            with self.subTest(limits=limits), self.assertRaises(AuthorizationError):
                self.validate(merge, **limits)
        review = self.correction(ref, kind="review")
        with self.assertRaises(AuthorizationError):
            self.validate(review, authorization_scope=["learning_events"])
        self.validate(review, authorization_scope=["learning_events", "review_exclusion_ledger"])
        with self.assertRaises(AuthorizationError):
            self.validate(review, authorization_scope=["learning_events", "review_exclusion_ledger"],
                          authorization_targets={"review_exclusion_ledger": ["other"]})

    def test_backlog_origin_reopens_the_authorized_plan_and_checks_membership(self):
        from english_pipeline.backlog import build_backlog_plan
        self.capture()
        plan_path, plan = build_backlog_plan(self.state, self.repo, cutoff_date=DAY, include_legacy_audit=False)
        origin = dict(command="run-backlog", id=plan["plan_id"], plan_path=str(plan_path))
        ref = self.capture()
        args = self.draft(self.update(ref, usage="new"))
        with self.assertRaises(AuthorizationError):
            writer.apply_nightly(self.state, self.repo, **args, apply=True, authorization_origin=origin)
        plan_path, plan = build_backlog_plan(self.state, self.repo, cutoff_date=DAY, include_legacy_audit=False)
        origin.update(id=plan["plan_id"], plan_path=str(plan_path))
        self.preflight(args)
        with self.assertRaises(AuthorizationError):
            writer.apply_nightly(self.state, self.repo, **args, apply=True, authorization_origin=dict(origin, id="another"))
        _, result = writer.apply_nightly(self.state, self.repo, **args, apply=True, authorization_origin=origin)
        self.assertEqual(result["authorization"]["origin"],
                         dict(origin, plan_path=str(plan_path.resolve()), plan_sha256=plan["plan_canonical_sha256"],
                              plan_file_sha256=file_sha256(plan_path)))

    def test_rollback_removes_only_transaction_created_learning_ledger(self):
        ref = self.capture()
        review_file = self.bank.parent / "review_exclusion_ledger.jsonl"
        review_file.write_bytes(b"")
        original_stat = review_file.stat()
        ledger = self.bank.parent / "learning_events.jsonl"
        args = self.draft(self.correction(ref))
        self.preflight(args)
        with self.assertRaises(writer.SimulatedWriterCrash):
            writer.apply_nightly(self.state, self.repo, **args, apply=True, fault_after_commit=True)
        self.assertEqual(len(load_learning_events(ledger)), 1)
        report = writer.recover_nightly(self.state, self.repo)
        self.assertEqual(report["recovered"][0]["status"], "RECOVERED_ROLLBACK")
        self.assertFalse(ledger.exists())
        self.assertEqual(review_file.read_bytes(), b"")
        self.assertEqual(review_file.stat().st_ino, original_stat.st_ino)

    def test_postwrite_source_drift_rolls_back_instead_of_closing(self):
        with batch(False, False) as (case, args):
            bank = case.repo / "bank/master_bank.csv"
            before = bank.read_bytes()
            source = Path(load_json(args["manifest_path"])["package_documents"][0]["path"]) / "source.json"
            real_write = writer.atomic_write_bytes
            def drift(path, data):
                real_write(path, data)
                if path == bank.resolve() and data != before:
                    source.write_bytes(source.read_bytes() + b"\n")
            with patch.object(writer, "atomic_write_bytes", side_effect=drift), self.assertRaises(ValidationError):
                writer.apply_nightly(case.state, case.repo, **args)
            self.assertEqual(bank.read_bytes(), before)
            transaction, = (case.state / "nightly").glob("**/transaction.json")
            self.assertEqual(load_json(transaction)["status"], "rolled_back")
            self.assertFalse(Path(load_json(transaction)["receipt_path"]).exists())

    def test_scope_cannot_be_widened_after_freeze_even_with_rehashed_proposal(self):
        ref = self.capture()
        args = self.draft(self.update(ref, review_note="EXAM-READING-2020-T1"),
                          authorization_scope=["master_bank"], authorization_fields={"master_bank": ["usage"]})
        manifest = load_json(args["manifest_path"])
        del manifest["authorization"]["fields"]
        atomic_write_json(args["manifest_path"], manifest)
        actions = load_json(args["actions_path"])
        actions["batch_manifest_sha256"] = file_sha256(args["manifest_path"])
        atomic_write_json(args["actions_path"], actions)
        with self.assertRaises(AuthorizationError):
            writer.apply_nightly(self.state, self.repo, **args)
        self.assertEqual(read_csv(self.bank, MASTER_HEADER)[0]["review_note"], "")

    def test_absent_and_empty_have_distinct_compare_and_swap_states(self):
        ref = self.capture()
        args = self.draft(self.update(ref, usage="new"))
        ledger = self.bank.parent / "learning_events.jsonl"
        ledger.write_bytes(b"")
        _, receipt = writer.apply_nightly(self.state, self.repo, **args)
        self.assertEqual(receipt["status"], "CAS_CONFLICT")
        self.assertTrue(ledger.is_file())

    def test_original_audio_can_use_a_manual_timestamp_or_a_bound_subtitle(self):
        audio = self.repo / "raw/audio/fixture.wav"
        audio.parent.mkdir(parents=True)
        audio.write_bytes(b"synthetic-audio")
        source = dict(ORIGINAL, source_id="RAW-AUDIO-20310203-001", source_kind="audio",
                      raw_path="raw/audio/fixture.wav", source_hash=file_sha256(audio))
        self.validate(self.insert(self.capture(source), SENTENCE, "ferry.md"))
        track = audio.with_suffix(".vtt")
        track.write_text("WEBVTT\n\n00:00.000 --> 00:02.000\n" + SENTENCE)
        source.update(subtitle_path="raw/audio/fixture.vtt", subtitle_sha256=file_sha256(track))
        self.validate(self.insert(self.capture(source), SENTENCE, "ferry.md"))
        with self.assertRaises(ValidationError):
            self.validate(self.insert(self.capture(dict(source, timestamp=3)), SENTENCE, "ferry.md"))
        with self.assertRaises(ValidationError):
            self.validate(self.insert(self.capture(dict(source, subtitle_sha256="a" * 64)), SENTENCE, "ferry.md"))

    def test_split_question_cannot_borrow_assistant_labels_from_a_second_package(self):
        ref = self.capture(dict(IDENTITY, source_kind="question", question_id="Q21", unit_id="Q21-STEM",
                                prompt="What happened?", options={"A": "A shop closed.", "B": "A café opened."}))
        synthesis = "What happened? [B] A café opened."
        assistant = dict(self.capture(reply=synthesis), pointer="conversation.json#/messages/1", kind="assistant_message")
        option = dict(ref, pointer="source.json#/identity/options/B")
        self.validate(self.insert(option, "A café opened.", "news", assistant))
        self.validate(self.insert(dict(ref, pointer="source.json#/identity/prompt"), "What happened?"))
        with self.assertRaises(ValidationError):
            self.validate(self.insert(assistant, synthesis, "news", option))

    def test_in_process_rollback_restores_existing_empty_learning_ledger(self):
        ref = self.capture()
        ledger = self.bank.parent / "learning_events.jsonl"
        ledger.write_bytes(b"")
        args = self.draft(self.correction(ref))
        self.preflight(args)
        with patch.object(writer, "_verify_csv", side_effect=ValidationError("synthetic readback failure")), self.assertRaises(ValidationError):
            writer.apply_nightly(self.state, self.repo, **args, apply=True)
        self.assertEqual(ledger.read_bytes(), b"")
        self.assertFalse((self.bank.parent / "review_exclusion_ledger.jsonl").exists())

    def test_formal_media_rechecks_timed_text_and_replay_never_reopens_it(self):
        track = self.repo / ORIGINAL["raw_path"]
        track.parent.mkdir(parents=True)
        track.write_text("1\n00:00:00,000 --> 00:00:02,000\n" + SENTENCE)
        source = dict(ORIGINAL, source_hash=file_sha256(track))
        ref = self.capture(source)
        args = self.draft(self.insert(ref, SENTENCE, "ferry.md"))
        self.preflight(args, media=True)
        original = track.read_bytes()
        before = self.bank.read_bytes()
        write = writer.atomic_write_bytes
        def change_track(path, data):
            write(path, data)
            if path == self.bank.resolve() and data != before:
                track.write_bytes(original.replace(b"noon", b"night"))
        with patch.object(writer, "atomic_write_bytes", side_effect=change_track), self.assertRaisesRegex(ValidationError, "media"):
            writer.apply_nightly(self.state, self.repo, **args, apply=True)
        self.assertEqual(self.bank.read_bytes(), before)
        track.write_bytes(original)
        applied = writer.apply_nightly(self.state, self.repo, **args, apply=True)
        self.assertEqual(applied[1]["validation"]["post_write"], {"csv": "PASS", "evidence": "PASS"})
        self.assertEqual(read_csv(self.bank, MASTER_HEADER)[-1]["source_sentence"], SENTENCE)
        track.write_bytes(original.replace(b"noon", b"night"))
        self.assertEqual(writer.apply_nightly(self.state, self.repo, **args, apply=True), applied)
        with self.assertRaises(ValidationError):
            writer.apply_nightly(self.state, self.repo, **args)

    def test_wrong_csv_width_from_serializer_is_detected_after_write(self):
        with batch(False, False) as (case, args):
            bank = case.repo / "bank/master_bank.csv"
            original = bank.read_bytes()
            def malformed(rows, header):
                return serialize_csv(rows, header) + b"short,row\n"
            with patch.object(writer, "serialize_csv", side_effect=malformed), self.assertRaisesRegex(ValidationError, "CSV width"):
                writer.apply_nightly(case.state, case.repo, **args)
            self.assertEqual(bank.read_bytes(), original)

    def mastery(self, ref):
        tagged = dict(ref, pointer="conversation.json#/messages/0", kind="independent_correct_use")
        row = dict(dict.fromkeys(MASTERED_HEADER, ""), item="café", matched_id="old", mastered_date=DAY,
                   evidence_context="Bakery example", evidence_sentence="I guessed bakery.", proof_note="Fixture.")
        return self.action("mastered_insert", tagged, row=row, mastery_evidence_kind="independent_correct_use")

    def test_mastery_and_its_automatic_review_change_must_both_be_permitted(self):
        action = self.mastery(self.capture(tagged=True))
        for scope in (["master_bank"], ["review_exclusion_ledger"], ["mastered_items"]):
            with self.subTest(scope=scope), self.assertRaises(AuthorizationError):
                self.validate(action, authorization_scope=scope)
        scope = ["mastered_items", "review_exclusion_ledger"]
        self.validate(action, authorization_scope=scope, authorization_targets={k: ["old"] for k in scope})
        with self.assertRaises(AuthorizationError):
            self.validate(action, authorization_scope=scope, authorization_targets={"mastered_items": ["other"]})

    def test_authorized_pattern_append_changes_only_the_sentence_pattern_file(self):
        ref = self.capture()
        fields = dict.fromkeys(SP_FIELDS, "sample")
        fields.update({"title": "New pattern", "结构拆解": ["part"], "来源与示例": ["A café opened."],
                       "use_count": 0, "last_used": DAY})
        action = self.action("sentence_pattern_append", ref, fields=fields)
        args = self.draft(action, authorization_scope=["sentence_patterns"],
                          authorization_targets={"sentence_patterns": ["New pattern"]})
        self.preflight(args)
        _, result = writer.apply_nightly(self.state, self.repo, **args, apply=True)
        self.assertEqual({k for k, value in result["formal_prehashes"].items()
                          if value != result["formal_posthashes"][k]}, {"sentence_patterns"})
        self.assertIn("## SP-001｜New pattern", (self.bank.parent / "sentence_patterns.md").read_text())
