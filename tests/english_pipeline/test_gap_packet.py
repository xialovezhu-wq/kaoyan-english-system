"""Exercise the newly frozen, standalone return checks with synthetic originals."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from english_pipeline.constants import MASTER_HEADER, MASTERED_HEADER, SP_FIELDS
from english_pipeline.errors import ValidationError
from english_pipeline.formal import serialize_csv
from english_pipeline.review_status import append_review_status_record, serialize_review_status_ledger
from english_pipeline.transport_contracts import frozen_vocab_history
from english_pipeline.util import canonical_bytes, object_sha256
from english_pipeline.web_review import bundle, checked_zip, prepare_return, zipped
from scripts import build_english_web_return as packet
from tests.english_pipeline import test_transport_contracts as fixture

ADVICE = "advice.json"
VOCAB = "vocab-export-draft.json"
SUMMARY = "personal-summary-draft.json"


class PacketTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.TransportContractTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.study_path, self.return_path, outgoing = self.fx.proposals()
        self.source, self.members = checked_zip(self.study_path)
        self.docs = {name: json.loads(data) for name, data in outgoing.items()}
        self.assertEqual(self.source["return_validation"], packet.RETURN_VALIDATION)
        self.items = self.docs[ADVICE]["items"]
        for item in self.items:
            self.assertIn(packet.TRANSCRIPT_GAP, item["uncertainties"])
        self.item = self.items[0]
        self.vocab = self.docs[VOCAB]["items"][0]
        self.support = self.item["support_record"]
        self.history = None
        self.valid()

    def payloads(self):
        return {name: canonical_bytes(doc) for name, doc in self.docs.items()}

    def valid(self):
        items = packet.validate_return(self.source, self.payloads(), original_files=self.members,
                                       verified_history=self.history)
        self.assertEqual(items, self.items)

    def denied(self, obj, **change):
        with self.subTest(fields=list(change)), patch.dict(obj, change), self.assertRaises(ValueError):
            self.valid()

    def study(self, prompt=None):
        members = {k: v for k, v in self.members.items() if k != "manifest.json"}
        if prompt:
            members["PART_PROMPT.txt"] = prompt.encode()
        source = {**self.source, "files": packet.inventory(members)}
        path = self.fx.repo / "synthetic-study.zip"
        path.write_bytes(zipped({**members, "manifest.json": canonical_bytes(source)}))
        return path

    def build(self, study, output):
        paths = self.fx.build_paths(self.payloads())
        return packet.build(study, paths[ADVICE], output, conversation=paths.get("web_conversation.json"),
                            personal_summaries=paths[SUMMARY], vocab_draft=paths[VOCAB])

    def denied_at_both_boundaries(self, pattern):
        """Present the local importer with a self-consistent ZIP even if the writer refuses it."""
        output = self.fx.repo / "refused.zip"
        with self.assertRaisesRegex(ValueError, pattern):
            self.build(self.study_path, output)
        self.assertFalse(output.exists())
        manifest, _ = checked_zip(self.return_path)
        files = self.payloads()
        crafted = self.fx.repo / "independent-return.zip"
        crafted.write_bytes(zipped({**files, "manifest.json": canonical_bytes({**manifest, "files": packet.inventory(files)})}))
        with self.assertRaisesRegex(ValidationError, pattern):
            prepare_return(self.fx.repo, self.fx.state, crafted)
        rid = "EN-RETURN-" + packet.hashlib.sha256(crafted.read_bytes()).hexdigest()[:24].upper()
        self.assertFalse((self.fx.state / "web-review/returns" / rid).exists())

    def prepared_readback(self, expected_gap):
        returned = self.build(self.study_path, self.fx.repo / "roundtrip.zip")
        prepared = prepare_return(self.fx.repo, self.fx.state, returned)
        self.assertEqual(prepared["formal_write_count"], 0)
        self.assertEqual(prepared["bundle_id"], self.source["bundle_id"])
        self.assertEqual(prepare_return(self.fx.repo, self.fx.state, returned)["return_id"], prepared["return_id"])
        for name, data in self.payloads().items():
            self.assertEqual((Path(prepared["original_directory"]) / name).read_bytes(), data)
        review = json.loads(Path(prepared["review_template"]).read_bytes())
        self.assertEqual(len(review["items"]), 2)
        for row in review["items"]:
            self.assertEqual(packet.TRANSCRIPT_GAP in row["uncertainties"], expected_gap)
            self.assertEqual(row["local_decision"], "needs_user")

    def test_v3_never_falls_back_to_envelope_validation_without_the_originals(self):
        with self.assertRaisesRegex(ValueError, "original ZIP members"):
            packet.validate_return(self.source, self.payloads())
        pid = self.item["package_id"]
        for name in ("advice.template.json", "contracts/typed-actions.md", f"packages/{pid}/source.json",
                     f"packages/{pid}/conversation.json", f"packages/{pid}/receipt.json"):
            incomplete = {k: v for k, v in self.members.items() if k != name}
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "original ZIP members"):
                packet.validate_return(self.source, self.payloads(), original_files=incomplete)

    def test_real_issuer_rejects_empty_transcript_parts_before_build_or_prepare(self):
        for item in self.items:
            item["uncertainties"].remove(packet.TRANSCRIPT_GAP)
        for content in ([None], [{}], ["   "], [{"text": "  "}], [{"type": "text"}], ["text", None]):
            self.docs["web_conversation.json"] = {"messages": [
                {"role": role, "content": content} for role in ("user", "assistant")]}
            with self.subTest(content=content):
                self.denied_at_both_boundaries("original message roles and content")

    def test_real_issuer_preserves_partial_and_complete_transcripts_through_local_replay(self):
        self.prepared_readback(expected_gap=True)
        messages = [{"role": "user", "content": ["Please review the sentence."]},
                    {"role": "assistant", "content": [{"type": "text", "text": "Here is my review."}]}]
        for flags in ({"complete": False}, {"truncated": True}, {"complete": False, "truncated": True}):
            self.docs["web_conversation.json"] = {"messages": messages, **flags}
            with self.subTest(flags=flags):
                for item in self.items:
                    with patch.dict(item, uncertainties=[]):
                        self.denied_at_both_boundaries(packet.TRANSCRIPT_GAP)
                self.prepared_readback(expected_gap=True)
        for bad in ({"complete": 0}, {"truncated": "false"}):
            self.docs["web_conversation.json"] = {"messages": messages, **bad}
            self.denied_at_both_boundaries("completeness flags")
        for item in self.items:
            item["uncertainties"].remove(packet.TRANSCRIPT_GAP)
        self.docs["web_conversation.json"] = {"messages": messages, "complete": True, "truncated": False}
        self.prepared_readback(expected_gap=False)

    def test_actual_frozen_bank_rows_are_checked_by_local_import(self):
        self.prepared_readback(expected_gap=True)
        for bank_item in (None, "unrelated phrase"):
            fx = fixture.TransportContractTests()
            self.addCleanup(fx.doCleanups)
            fx.setUp()
            study, returned, outgoing = fx.proposals(bank_item=bank_item)
            source, members = checked_zip(study)
            history = frozen_vocab_history(fx.repo, source["snapshot"]["source_commit"])
            with self.subTest(bank_item=bank_item):
                with self.assertRaisesRegex(ValueError, "frozen bank"):
                    packet.validate_return(source, outgoing, original_files=members, verified_history=history)
                with self.assertRaisesRegex(ValidationError, "frozen bank"):
                    prepare_return(fx.repo, fx.state, returned)
                self.assertFalse((fx.state / "web-review/returns").exists())

    def test_each_tier_requires_its_own_completed_fields_and_pending_grounding(self):
        row = self.vocab
        for priority in ("A", "B", "C"):
            row.update(priority=priority, example_status="not_required" if priority == "C" else "pending_local_foundation")
            self.valid()
            for key in ("item", "article_meaning", "priority_reason", "source_sentence", "export_reason"):
                self.denied(row, **{key: "  "})
            for key in ("source_translation", "usage", "review_note"):
                if priority == "C":
                    with patch.dict(row, {key: ""}):
                        self.valid()
                else:
                    self.denied(row, **{key: " "})
            self.denied(row, generated_example="An invented model sentence.")
            self.denied(row, example_status="already_generated")
        row.update(export_decision="needs_context", effective_status="unknown", match_status="needs_context",
                   source_sentence=None, existing_bank_id=None, history_refs=[], export_reason="Source identity is incomplete.")
        self.valid()
        self.denied(row, export_reason="")

    def test_quote_and_source_identity_must_resolve_in_the_same_cited_original(self):
        ref = self.vocab["evidence_refs"][0]
        self.denied(self.vocab, source_sentence="The same sense in an invented example.")
        self.denied(self.vocab, source_sentence=self.vocab["source_sentence"][:-1])
        self.denied(self.vocab, source_id="another article")
        self.denied(self.vocab, package_id=self.items[1]["package_id"])
        self.denied(ref, pointer="source.json#/identity/source_id")
        self.denied(ref, pointer="source.json#/identity/absent")
        self.denied(ref, package_sha256="0" * 64)
        self.denied(ref, pointer="conversation.json#/messages/1", kind="user_message")
        self.denied(ref, pointer="conversation.json#/messages/99", kind="user_message")
        with patch.dict(self.members, {f"packages/{ref['package_id']}/source.json": b'{"changed":true}'}):
            with self.assertRaisesRegex(ValueError, "changed original"):
                self.valid()
        before = self.study()
        self.vocab["source_sentence"] = "An invented example."
        dest = self.fx.repo / "wrong.zip"
        with self.assertRaisesRegex(ValueError, "cited original"):
            self.build(before, dest)
        self.assertFalse(dest.exists())

    def test_ledger_and_bank_bindings_use_frozen_identity_hash_and_effective_event(self):
        row = self.vocab
        bank_id, item = row["existing_bank_id"], row["item"]
        ref = row["history_refs"][0]
        self.denied(ref, locator="row:another")
        self.denied(ref, path="bank/mastered_items.csv")
        self.denied(ref, source_commit="b" * 40)
        self.denied(row, existing_bank_id=None)
        self.denied(row, match_status="not_found")
        self.denied(row, effective_status="mastered", export_decision="exclude", example_status="not_required")
        self.denied(row, effective_status="reactivated")
        path = self.fx.repo / "bank"
        bank = dict.fromkeys(MASTER_HEADER, "")
        bank.update(id=bank_id, item=item)
        (path / "master_bank.csv").write_bytes(serialize_csv([bank], MASTER_HEADER))
        commit = self.source["snapshot"]["source_commit"]
        self.history = frozen_vocab_history(self.fx.repo, commit)
        ref["sha256"] = self.history["sha256"][ref["path"]]
        self.valid()
        self.denied(self.history, source_commit="b" * 40)
        self.denied(self.history, bank={bank_id: "unrelated"})
        self.denied(self.history, bank={})
        self.denied(row, existing_bank_id=None, match_status="not_found")
        self.denied(ref, sha256="0" * 64)
        self.denied(row, effective_status="mastered", export_decision="exclude", example_status="not_required")
        proof = dict.fromkeys(MASTERED_HEADER, "")
        proof.update(matched_id=bank_id, item=item, mastered_date="2026-08-20")
        (path / "mastered_items.csv").write_bytes(serialize_csv([proof], MASTERED_HEADER))
        self.history = frozen_vocab_history(self.fx.repo, commit)
        self.denied(row, effective_status="active")
        row.update(effective_status="mastered", export_decision="exclude", example_status="not_required")
        mastery = {**ref, "path": "bank/mastered_items.csv",
                   "sha256": self.history["sha256"]["bank/mastered_items.csv"]}
        row["history_refs"].append(mastery)
        self.valid()
        self.denied(mastery, locator="row:invented")
        self.denied(row, export_decision="include", example_status="pending_local_foundation")
        event = {"schema_version": "english_review_status_ledger_v1", "sequence": 1, "event_id": "review-001",
                 "event_type": "reactivate_for_review", "item": item, "bank_id": bank_id,
                 "study_date": "2026-08-27", "source_capture_event_ids": ["one"],
                 "sentence_evidence": ["Synthetic evidence."], "reason": "Subsequent review",
                 "previous_sha256": "0" * 64}
        event["record_sha256"] = object_sha256(event)
        (path / "review_exclusion_ledger.jsonl").write_bytes(serialize_review_status_ledger([event]))
        self.history = frozen_vocab_history(self.fx.repo, commit)
        self.denied(row, effective_status="mastered")
        row.update(effective_status="reactivated", export_decision="include", example_status="pending_local_foundation")
        review_path = "bank/review_exclusion_ledger.jsonl"
        row["history_refs"][1] = {**ref, "path": review_path, "locator": "event:review-001",
                                  "sha256": self.history["sha256"][review_path]}
        self.valid()
        self.denied(row["history_refs"][1], locator="event:earlier")
        next_event = append_review_status_record(
            [event], event_type="exclude_from_review", item=item, bank_id=bank_id, study_date="2026-08-28",
            source_capture_event_ids=["two"], sentence_evidence=[{"text": "Synthetic quotation."}], reason="Recorded.")
        (path / "review_exclusion_ledger.jsonl").write_bytes(serialize_review_status_ledger([event, next_event]))
        self.history = frozen_vocab_history(self.fx.repo, commit)
        row.update(effective_status="review_excluded", export_decision="exclude", example_status="not_required")
        row["history_refs"][1].update(sha256=self.history["sha256"][review_path], locator="event:" + next_event["event_id"])
        self.valid()
        self.denied(row, effective_status="mastered")

    def test_null_support_requires_its_own_evidence_gap_for_every_decision(self):
        self.source["packages"][0]["formal_status"] = self.item["formal_status"] = "already_formal"
        self.item["actions"] = []
        for decision in packet.WEB_DECISIONS:
            self.item.update(decision=decision, support_record=self.support)
            self.valid()
            self.denied(self.item, support_record=None)
            gap = [packet.TRANSCRIPT_GAP, "support_record: unresolved source identity"]
            if decision == "needs_context":
                with patch.dict(self.item, support_record=None, uncertainties=gap):
                    self.valid()
            else:
                self.denied(self.item, support_record=None, uncertainties=gap)
        self.denied(self.item, support_record=None, decision="needs_context", uncertainties=[packet.TRANSCRIPT_GAP, "TODO"])
        for label in (" web_conversation_unavailable ", "web_conversation_unavailable: partial",
                      "WEB_CONVERSATION_UNAVAILABLE：partial"):
            self.denied(self.item, support_record=None, decision="needs_context",
                        uncertainties=[packet.TRANSCRIPT_GAP, label])

    def test_gaps_are_local_to_each_original_and_transcript_cannot_be_advice(self):
        self.source["packages"][0]["missing_fields"] = ["attachments.user_work_image"]
        self.item["missing_fields"] = ["attachments.user_work_image"]
        self.denied(self.item, uncertainties=[packet.TRANSCRIPT_GAP])
        self.item["uncertainties"].append("attachments.user_work_image")
        self.valid()
        self.denied(self.item, missing_fields=[])
        self.denied(self.items[1], uncertainties=[])
        self.denied(self.docs, **{"web_conversation.json": deepcopy(self.docs[ADVICE])})
        self.denied(self.docs, **{"web_conversation.json": {"messages": []}})
        self.denied(self.docs, **{"web_conversation.json": {"messages": [
            {"role": "assistant", "content": json.dumps(self.docs[ADVICE])}]}})
        self.docs["web_conversation.json"] = {"messages": [{"role": "user", "content": "Review these examples."},
                                                         {"role": "assistant", "content": "Here is the review."}]}
        for item in self.items:
            item["uncertainties"].remove(packet.TRANSCRIPT_GAP)
        self.valid()
        self.denied(self.item, uncertainties=[])

    def test_closed_advice_and_nested_support_allow_only_native_fields(self):
        for target in (self.docs[ADVICE], self.item, self.support, self.support["source_identity"],
                       self.support["paragraph_context"], self.support["teaching_cues"],
                       self.support["evidence_refs"][0]):
            self.denied(target, unknown_field=False)
        self.denied(self.item, actions=None)
        self.denied(self.support, package_id=self.items[1]["package_id"])
        self.denied(self.support, evidence_refs=self.items[1]["support_record"]["evidence_refs"])
        self.denied(self.support["source_identity"], source_sentence="Different.")
        self.denied(self.support, record_kind="protected_sidecar")
        self.denied(self.support, display_review={"spans": [{"id": "a", "unexpected": 7}]})
        self.denied(self.support, display_review={"extra": True})
        self.denied(self.support, history_episodes=[{"state": "independent", "summary": "Inferred.",
                                                     "observed_date": self.item["study_date"], "evidence_ref_indexes": [0]}])
        self.denied(self.support["paragraph_context"], evidence_ref_indexes=[100])
        self.denied(self.support["paragraph_context"], evidence_ref_indexes=[0], text="Not in the cited message.")
        self.denied(self.support["evidence_refs"][0], kind="independent_correct_use")
        with patch.dict(self.support, display_review={"translation": "An optional translation."}):
            self.valid()

    def test_native_action_variants_and_incomplete_values(self):
        skip = self.item["actions"][0]
        self.denied(skip, reason="TODO: fill in after import")
        self.denied(skip, target="请本地补充")
        self.denied(skip, extra="unsupported")
        self.denied(self.item, actions=[skip, deepcopy(skip)])
        self.denied(skip, item=None)
        with patch.dict(skip, item="A genuine discussion of the TODO notation"):
            self.valid()
        base = {k: skip[k] for k in ("action_id", "reason", "evidence_refs")}
        day = self.item["study_date"]
        master = dict.fromkeys(MASTER_HEADER, "")
        master.update(id=None, type="词组", item=self.vocab["item"], date=day, source_article="source.md",
                      source_sentence=self.vocab["source_sentence"], writing_value="一般", appear_count=1, last_seen=day)
        pattern = dict.fromkeys(SP_FIELDS, "sample")
        pattern.update({"结构拆解": ["part"], "来源与示例": [master["source_sentence"]], "use_count": 0, "last_used": day})
        event = dict(event_key="daily", kind="answer", origin="daily", task_id=None, source_commit=None,
                     source_id=self.item["source_id"], unit_id="S01", bank_ids=[], sentence_pattern_ids=[], concept_ids=[],
                     observed_at=day + "T11:20:00+08:00", outcome="unresolved", hint_dependence="not_observed",
                     reasoning_status="not_observed", user_response="我理解为仍有争议。", reasoning="", correction="")
        review = dict(item="sample", bank_id=None, sentence_evidence=[{"evidence_sentence": "sample"}])
        branches = [("master_bank_insert", dict(row=master)), ("master_bank_update", dict(record_id="bank-1", updates={"appear_count": 2})),
                    ("sentence_pattern_append", dict(fields=pattern)),
                    ("sentence_pattern_merge", dict(existing_sp_id="SP-001", additions={"use_count_increment": 0})),
                    ("learning_event_append", dict(event=event, evidence_refs=self.support["evidence_refs"])),
                    ("review_exclusion_append", review), ("review_reactivation_append", review)]
        for kind, native in branches:
            action = {**base, "action_type": kind, **native}
            self.item["actions"] = [action]
            with self.subTest(kind=kind):
                self.valid()
                self.denied(action, extra="illegal")
                for key in packet.ACTION_FIELDS[kind]:
                    with self.subTest(missing=key), self.assertRaises(ValueError):
                        self.item["actions"] = [{k: v for k, v in action.items() if k != key}]
                        self.valid()
                self.item["actions"] = [action]
                for k in ("row", "fields", "event", "additions", "updates"):
                    if k in native:
                        self.denied(native[k], extra="unsupported")
                if kind == "learning_event_append":
                    self.denied(event, user_response="Assistant-authored.")
                    self.denied(event, reasoning="Inferred from the outcome.")
                    self.denied(event, observed_at=day + "T11:20:00")
                    self.denied(event, concept_ids=["duplicate", "duplicate"])
        self.item["actions"] = [{**base, "action_type": "master_bank_insert", "row": master}]
        for change in ({"appear_count": True}, {"type": "unknown"}, {"review_note": "待填写"}, {"date": "2001-01-01"},
                       {"tags": {}}, {"usage": 3}, {"source_sentence": "Uncited example."}):
            self.denied(master, **change)
        self.item["actions"] = [{**base, "action_type": "mastered_insert", "row": {},
                                "mastery_evidence_kind": "independent_correct_use"}]
        with self.assertRaises(ValueError):
            self.valid()

    def test_mastered_action_needs_exact_tagged_learner_proof_and_all_native_columns(self):
        from english_pipeline.packages import create_conversation_package
        answer = "This claim remains open to dispute."
        _, receipt = create_conversation_package(self.fx.state, {
            "idempotency_key": "tagged", "segment_key": "tagged", "thread_ref": "fixture:tagged",
            "occurred_at": self.item["study_date"] + "T10:01:00+08:00",
            "source": {"source_id": "SYNTHETIC", "source_hash": "c" * 64, "sentence_id": "S03",
                       "source_sentence": self.vocab["source_sentence"], "source_kind": "article",
                       "answer_exposure": "answer_free", "review_route": "web"},
            "conversation": [{"role": "user", "content": answer,
                              "metadata": {"evidence_tags": ["independent_correct_use"]}}]})
        result = bundle(self.fx.repo, self.fx.state, snapshot=self.fx.snapshot, package_ids=[receipt["package_id"]])
        self.source, self.members = checked_zip(Path(result["zip_path"]))
        self.assertEqual(self.source["return_validation"], packet.RETURN_VALIDATION)
        self.docs = {ADVICE: json.loads(self.members["advice.template.json"])}
        for name, _, _ in packet.DRAFTS:
            draft = json.loads(self.members[name + ".template.json"])
            draft["package_coverage"][0].update(status="no_change", reason="No new point.")
            self.docs[name + "-draft.json"] = draft
        self.items = self.docs[ADVICE]["items"]
        item, = self.items
        self.assertIn(packet.TRANSCRIPT_GAP, item["uncertainties"])
        item.update(decision="propose", reason="Check independent use.")
        ref = dict(item["support_record"]["evidence_refs"][0], kind="independent_correct_use")
        row = dict(item=self.vocab["item"], matched_id="", matched_type="", mastered_date=item["study_date"],
                   evidence_sentence=answer, evidence_context="Independent response.", proof_note="Full sentence.")
        item["actions"] = [dict(action_id="new", action_type="mastered_insert", reason="Direct evidence.",
                                evidence_refs=[ref], mastery_evidence_kind="independent_correct_use", row=row)]
        self.valid()
        self.denied(row, evidence_sentence="An assistant's example.")
        self.denied(row, extra=True)
        self.denied(ref, kind="user_message")
        self.denied(item["actions"][0], mastery_evidence_kind="final_correct_answer")

    def test_summary_rejects_misleading_hints_and_duplicate_message_ranges(self):
        summary = self.docs[SUMMARY]["records"][0]
        episode = summary["episodes"][0]
        self.denied(episode, first_attempt_hint_dependence="unsupported")
        self.denied(episode, followup_status="independent")
        self.denied(summary, episodes=[episode, dict(episode, episode_id="another-id")])
        self.denied(summary["history_refs"][0], locator="#/routes/nonexistent")
        self.denied(summary["history_refs"][0], locator="invented")
        with patch.dict(episode, first_attempt_hint_dependence="none", followup_status="not_observed"):
            self.valid()

    def test_build_reopens_actual_archive_and_refuses_valid_but_changed_bytes(self):
        study = self.study()
        stream = io.BytesIO()
        self.build(study, stream)
        manifest, saved = packet.read_archive(stream)
        self.assertEqual(saved[ADVICE], self.payloads()[ADVICE])
        self.assertEqual(manifest["bundle_id"], self.source["bundle_id"])
        real = packet.read_archive
        output = self.fx.repo / "readback.zip"
        def changed(target):
            if target == output:
                updated = {**self.payloads(), ADVICE: b"{}"}
                copy = {**manifest, "files": packet.inventory(updated)}
                output.write_bytes(zipped({**updated, "manifest.json": canonical_bytes(copy)}))
            return real(target)
        with patch.object(packet, "read_archive", changed), self.assertRaisesRegex(ValueError, "completed return ZIP differs"):
            self.build(study, output)

    def test_each_part_gets_its_own_cli_default_and_cannot_exchange_names(self):
        paths = self.fx.build_paths(self.payloads())
        script = self.fx.repo / "build_return.py"
        script.write_bytes(self.members["build_return.py"])
        for part, other in (("001", "002"), ("002", "001")):
            required = f"advice-part-{part}.zip"
            study = self.study(f"protocol=WEB_INSTRUCTIONS.txt return={required}\n")
            with self.assertRaisesRegex(ValueError, required):
                self.build(study, self.fx.repo / f"advice-part-{other}.zip")
            with self.assertRaisesRegex(ValueError, required):
                self.build(study, self.fx.repo / "arbitrary.zip")
            run = subprocess.run([sys.executable, "-I", "-S", "-B", str(script), "--input", str(study),
                                  "--advice", str(paths[ADVICE]), "--personal-summaries", str(paths[SUMMARY]),
                                  "--vocab-draft", str(paths[VOCAB])], cwd=self.fx.repo, capture_output=True, timeout=10)
            self.assertEqual(run.returncode, 0, run.stderr)
            manifest, _ = checked_zip(self.fx.repo / required)
            self.assertEqual(manifest["input_zip_sha256"], packet.hashlib.sha256(study.read_bytes()).hexdigest())
            self.assertEqual(manifest["bundle_id"], self.source["bundle_id"])

    def test_older_enhanced_and_advice_only_inputs_keep_their_own_contracts(self):
        self.assertIsNone(packet.return_validation({"contracts/typed-actions.md": b"old prose"}))
        self.assertEqual(packet.template_uncertainties({}, self.item, None), [])
        # Issue real old-style envelopes from data-only installations, with and without
        # the legacy reference pair. Installing current assets later must not upgrade them.
        for enhanced in (False, True):
            fx = fixture.TransportContractTests()
            self.addCleanup(fx.doCleanups)
            fx.setUp()
            fx.fixture.capture("legacy-delivery")
            if enhanced:
                legacy = fx.repo / "schema/web-transport"
                legacy.mkdir(parents=True)
                (legacy / "PROJECT_INSTRUCTIONS.txt").write_text("Legacy review")
                (legacy / "ENHANCEMENT_DELIVERABLES.md").write_text("Legacy drafts")
            result = bundle(fx.repo, fx.state, snapshot=fx.snapshot)
            study = Path(result["zip_path"])
            source, members = checked_zip(study)
            self.assertNotIn("return_validation", source)
            self.assertEqual(bool(source["required_return_files"]), enhanced)
            advice = json.loads(members["advice.template.json"])
            item, = advice["items"]
            self.assertEqual(item["uncertainties"], [])
            files = {ADVICE: members["advice.template.json"]}
            if enhanced:
                for name, _, _ in packet.DRAFTS:
                    draft = json.loads(members[name + ".template.json"])
                    draft["package_coverage"][0].update(status="no_change", reason="No further change.")
                    if name == "vocab-export":
                        draft["package_coverage"][0]["status"] = "drafted"
                        ref = dict(self.vocab["evidence_refs"][0], package_id=item["package_id"],
                                   package_sha256=item["package_sha256"])
                        draft["items"] = [dict(self.vocab, evidence_refs=[ref], effective_status="mastered",
                                               export_decision="exclude", example_status="not_required")]
                    files[name + "-draft.json"] = canonical_bytes(draft)
            fx.install_transport()
            self.assertEqual(packet.validate_return(source, files), [item])
            paths = fx.build_paths(files)
            output = packet.build(study, paths[ADVICE], fx.repo / "legacy-return.zip",
                                  personal_summaries=paths.get(SUMMARY), vocab_draft=paths.get(VOCAB))
            prepared = prepare_return(fx.repo, fx.state, output)
            self.assertEqual(prepared["bundle_id"], source["bundle_id"])
            self.assertEqual(prepare_return(fx.repo, fx.state, output)["return_id"], prepared["return_id"])
            for name, payload in files.items():
                self.assertEqual((Path(prepared["original_directory"]) / name).read_bytes(), payload)
            for bad in ({"package_sha256": "0" * 64}, {"local_approval": True}):
                with patch.dict(item, bad), self.assertRaises(ValueError):
                    packet.validate_return(source, {**files, ADVICE: canonical_bytes(advice)})
