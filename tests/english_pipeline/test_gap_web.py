"""Synthetic web handoff, review and native closeout regressions."""
from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from english_pipeline import archive, web_review as web
from english_pipeline.constants import MASTER_HEADER, SP_FIELDS
from english_pipeline.errors import SourceHashMismatch, ValidationError
from english_pipeline.formal import serialize_csv
from english_pipeline.learning_state import formal_versions, load_learning_events
from english_pipeline.packages import create_conversation_package
from english_pipeline.sources import resolve_article_source
from english_pipeline.util import canonical_bytes, file_sha256, load_json, object_sha256
from tests.english_pipeline import test_web_review as fixtures

DAY = "2026-08-27"
EARLY = "2026-08-26"


class WebGaps(unittest.TestCase):
    def setUp(self):
        f = self.fixture = fixtures.WebReviewTests("test_empty_day_does_not_create_fake_zip")
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.addCleanup(f.tearDown)
        self.repo, self.state, self.snapshot = f.repo, f.state, f.snapshot
        self.volume = f.volume()

    def parts(self, **kwargs):
        return web.bundle_parts(self.repo, self.state, snapshot=self.snapshot, **kwargs)

    def make_return(self, part, change=None):
        study = Path(part["zip_path"])
        original, files = web.checked_zip(study)
        advice = json.loads(files["advice.template.json"])
        for item in advice["items"]:
            item.update(decision="skip", reason="Original observation preserved.")
        if change:
            change(advice["items"])
        returned = {"advice.json": canonical_bytes(advice)}
        returned["manifest.json"] = canonical_bytes(dict(
            schema_version=web.RETURN_SCHEMA, contract_version=web.CONTRACT, subject="english",
            bundle_id=original["bundle_id"], source_commit=original["snapshot"]["source_commit"],
            input_zip_sha256=file_sha256(study), files=web.inventory(returned)))
        target = self.fixture.root / (part["bundle_id"] + ".zip")
        target.write_bytes(web.zipped(returned))
        return target

    def approve(self, part, change=None):
        prepared = web.prepare_return(self.repo, self.state, self.make_return(part))
        path = self.fixture.root / (part["bundle_id"] + ".json")
        review = load_json(Path(prepared["review_template"]))
        for item in review["items"]:
            item["local_decision"] = "accepted"
        if change:
            change(review["items"])
        path.write_bytes(canonical_bytes(review))
        return web.approve_return(self.repo, self.state, path)

    def apply(self, rid, day=DAY):
        return web.run_day(self.repo, self.state, rid, day, apply=True, authorization=rid,
                           archive_contract=self.volume)

    def correction_fixture(self):
        sentence = "The original article describes a window."
        article = self.repo / "articles/source.md"
        article.parent.mkdir()
        article.write_text("SOURCE-1\n" + sentence + "\n")
        transcript = self.fixture.root / "machine.txt"
        transcript.write_text("Machine reading.\n" + article.read_text())
        note = self.fixture.root / "uncertain.txt"
        note.write_text("The final word is unclear.")
        stamp = DAY + "T10:00:00+08:00"
        capture = create_conversation_package(self.state, dict(
            idempotency_key="link-article", segment_key="link-article", thread_ref="fixture:link-article",
            occurred_at=stamp, source=dict(source_kind="user_provided", answer_exposure="answer_free",
                                          sentence_id="FIRST-ANSWER", source_sentence="My first answer.", review_route="web"),
            conversation=[dict(role="user", content="My first answer.", created_at=stamp, attachment_refs=["ATT-001"]),
                          dict(role="assistant", content="Check the scan.", created_at=stamp, attachment_refs=["ATT-002"])],
            attachments=[
                dict(role="other_attachment", path=str(article), message_sequence=1, mime_type="text/x-original"),
                dict(role="other_attachment", path=str(transcript), message_sequence=2, mime_type="text/x-machine",
                     derivation=dict(kind="machine_transcript", source_sha256=file_sha256(article),
                                     page=3, purpose="Check a word against the original.")),
                dict(role="other_attachment", path=str(note), derivation=dict(kind="uncertainty_note"))]))
        _, path = self.fixture.returned(captured=capture)
        review = load_json(path)
        resolution = dict(source_id="SOURCE-1", attachment_pointer="manifest.json#/attachments/0",
                          reason="Original attachment contains the complete article.")
        review["items"][0]["source_resolution"] = resolution
        path.write_bytes(canonical_bytes(review))
        native = dict(source_id="SOURCE-1", source_hash="c" * 64, source_article="articles/source.md",
                      record_sha256="d" * 64, paragraphs=[dict(paragraph_id="P01", text=sentence)], questions=[])
        lookup = patch("english_pipeline.reading_preparation.query", return_value=native)
        lookup.start()
        self.addCleanup(lookup.stop)
        return capture[0], path

    def test_source_correction_preserves_attachment_provenance_through_archive_and_replay(self):
        root, path = self.correction_fixture()
        before = web.package_files(root)
        original = json.loads(before["manifest.json"])
        approved = web.approve_return(self.repo, self.state, path)
        correction, = approved["corrections"]
        corrected_root = self.state / "packages" / DAY / correction["package_id"]
        corrected_bytes = web.package_files(corrected_root)
        corrected = json.loads(corrected_bytes["manifest.json"])
        self.assertEqual(correction["package_sha256"], corrected["package_canonical_sha256"])
        self.assertEqual(corrected["source_identity"]["source_unit_correction"]["original_package_sha256"],
                         original["package_canonical_sha256"])
        self.assertEqual(corrected["missing_fields"], original["missing_fields"])
        for old, new in zip(original["attachments"], corrected["attachments"], strict=True):
            self.assertEqual({k: v for k, v in new.items() if k != "path"},
                             {k: v for k, v in old.items() if k != "path"})
            self.assertEqual(corrected_bytes[new["path"]], before[old["path"]])
        self.assertEqual(web.package_files(root), before)
        receipt = self.apply(approved["review_id"])
        self.assertEqual(receipt["status"], "COMPLETE", receipt)
        archived = load_json(Path(receipt["archive_receipt"]))
        closure = {row["package_id"]: row["package_sha256"] for row in archived["package_results"]}
        for manifest, expected in ((original, before), (corrected, corrected_bytes)):
            self.assertEqual(closure[manifest["package_id"]], manifest["package_canonical_sha256"])
            saved = self.volume.archive_root / self.volume.subject_relative_root / DAY / manifest["package_id"]
            self.assertEqual(web.package_files(saved), expected)
        self.assertEqual(web.approve_return(self.repo, self.state, path), approved)
        self.assertEqual(self.apply(approved["review_id"])["status"], "ALREADY_COMPLETE")

    def test_source_correction_rechecks_attachment_bytes_at_capture(self):
        root, path = self.correction_fixture()
        before = web.package_files(root)
        changed = self.fixture.root / "changed.txt"
        changed.write_text("Different transcription after source validation.")

        def drift(state, request):
            if request["source"].get("source_kind") == "user_provided":
                request["attachments"][1]["path"] = str(changed)
            return create_conversation_package(state, request)

        with patch.object(web, "create_conversation_package", side_effect=drift), self.assertRaises(ValidationError):
            web.approve_return(self.repo, self.state, path)
        self.assertEqual(web.package_files(root), before)
        self.assertEqual(len(list((self.state / "packages" / DAY).glob("*/receipt.json"))), 1)

    def test_transcript_cannot_substitute_for_original_article_binding(self):
        root, path = self.correction_fixture()
        before = web.package_files(root)
        review = load_json(path)
        review["items"][0]["source_resolution"]["attachment_pointer"] = "manifest.json#/attachments/1"
        path.write_bytes(canonical_bytes(review))
        with self.assertRaises(ValidationError):
            web.approve_return(self.repo, self.state, path)
        self.assertEqual(web.package_files(root), before)
        self.assertFalse(list((self.state / "web-review/reviews").glob("*/approval.json")))

    def test_group_and_filter_aliases_without_relabelling_capture_bytes(self):
        names = ("ALPHA", "EXAM-READING-2098-T1")
        article = "articles/alpha.md"
        (self.repo / "articles").mkdir()
        (self.repo / article).write_text("# " + names[1])
        corpus = self.repo / "raw/articles/exam-reading-corpus/2098/text-1.json"
        corpus.parent.mkdir(parents=True)
        corpus.write_bytes(canonical_bytes(dict(
            schema="exam_reading_practice_safe_v1", visibility="practice_safe",
            source_id=names[0], reference_id=names[1], article_path=article,
            passage_paragraphs=["A small wooden chair."], questions=[])))
        version = resolve_article_source(self.repo, article)["source_hash"]

        def capture(key, name, digest, day):
            return create_conversation_package(self.state, dict(
                idempotency_key=key, segment_key=key, thread_ref="fixture:" + key,
                occurred_at=day + "T10:00:00+08:00", source=dict(
                    source_id=name, source_hash=digest, source_article=article, source_kind="article",
                    answer_exposure="answer_free", sentence_id="S01", source_sentence="A small wooden chair."),
                conversation=[dict(role="user", content="Synthetic observation.")]))[1]["package_id"]

        newer = capture("newer", names[0], version, DAY)
        older = capture("older", names[1], "sha256:" + version, EARLY)
        self.fixture.capture("other", source="standalone")
        results = [self.parts(source_id=name) for name in names]
        self.assertEqual(results[0], results[1])
        part, = results[0]["parts"]
        self.assertEqual((part["source_id"], part["package_ids"]), (names[0], [older, newer]))
        original, _ = web.checked_zip(Path(part["zip_path"]))
        self.assertEqual([row["source_id"] for row in original["packages"]], list(reversed(names)))
        self.assertEqual(self.parts()["part_count"], 2)
        capture("stale", names[1], "e" * 64, DAY)
        for selector in (None, *names):
            with self.subTest(selector=selector), self.assertRaises(SourceHashMismatch):
                self.parts(source_id=selector)
        self.assertEqual(self.parts(source_id="standalone")["package_count"], 1)

    def test_reopen_whole_collection_after_last_write(self):
        self.fixture.capture("readback")
        save = web.immutable
        for n, member in enumerate(("part-001.zip", "part-001-prompt.txt", "manifest.json"), 1):
            def corrupt_after_manifest(path, data):
                save(path, data)
                if path.name == "manifest.json" and path.parent.name.startswith("EN-PARTS-"):
                    other = path.parent / member
                    if member.endswith("zip"):
                        # A ZIP reader accepts this trailer. The copy still differs from its bound bytes.
                        other.write_bytes(other.read_bytes() + b"extra bytes")
                    elif member.endswith("json"):
                        other.write_bytes(canonical_bytes({**load_json(other), "collection_id": "different"}))
                    else:
                        other.write_bytes(other.read_bytes() + b" ")
            with self.subTest(member=member), patch.object(web, "immutable", side_effect=corrupt_after_manifest):
                with self.assertRaises(ValidationError):
                    self.parts(max_packages=n)
        result = self.parts(max_packages=4)
        self.assertEqual(result, self.parts(max_packages=4))

    def test_secondary_registration_failure_preserves_both_causes_and_zip(self):
        self.fixture.capture("registry")
        stream = io.StringIO()
        with patch.object(web, "local_snapshot", return_value=self.snapshot), \
             patch.object(web, "checked_zip", side_effect=ValidationError("synthetic readback error")), \
             patch.object(self.fixture.cold_api, "register_tree", side_effect=OSError("synthetic registry offline")), \
             redirect_stdout(stream):
            rc = web.main(["--repo-root", str(self.repo), "bundle"])
        failure = json.loads(stream.getvalue())
        self.assertEqual((rc, failure["status"]), (2, "FAILED"))
        self.assertIn("synthetic readback error", failure["error"])
        self.assertTrue(any("synthetic registry offline" in note for note in failure["notes"]))
        study, = (self.state / "web-review/bundles").glob("*/study.zip")
        self.assertEqual(web.checked_zip(study)[0]["formal_write_count"], 0)
        self.assertFalse((self.state / "web-review/holds").exists())

    def test_invalid_snapshot_rejected_before_any_export_or_hold(self):
        self.fixture.capture("version")
        for target in (web.bundle, web.bundle_parts):
            for fields in ({"publication_target": "remote"}, {"snapshot_id": "b" * 40},
                           {"formal_version": "0" * 64}, {"source_commit": "", "snapshot_id": ""}):
                with self.subTest(target=target.__name__, fields=fields), self.assertRaises(ValidationError):
                    target(self.repo, self.state, snapshot={**self.snapshot, **fields})
            for field in self.snapshot:
                with self.subTest(missing=field), self.assertRaises(ValidationError):
                    target(self.repo, self.state, snapshot={k: v for k, v in self.snapshot.items() if k != field})
        self.assertFalse((self.state / "web-review").exists())

    def install_bank(self, suffix):
        row = dict.fromkeys(MASTER_HEADER, "")
        row.update(id="20260820-" + suffix, item="open to dispute", date=EARLY, type="词组")
        (self.repo / "bank/master_bank.csv").write_bytes(serialize_csv([row], MASTER_HEADER))
        from english_pipeline.writer import _render_sp_card
        fields = dict.fromkeys(SP_FIELDS, "Synthetic")
        fields.update(结构拆解=["Subject"], 来源与示例=["Example."], use_count=1, last_used=EARLY)
        (self.repo / "bank/sentence_patterns.md").write_text(_render_sp_card("SP-" + suffix, fields))
        self.snapshot["formal_version"] = object_sha256(formal_versions(self.repo))

    @staticmethod
    def action(item, index, **fields):
        ref = item["support_record"]["evidence_refs"][0]
        return dict(action_id="A" + str(index), evidence_refs=[ref], reason="Synthetic evidence.", **fields)

    def test_targets_must_exist_in_frozen_version_even_when_live_bank_changes(self):
        self.install_bank("001")
        self.fixture.capture("targets")
        part, = self.parts()["parts"]
        self.install_bank("002")
        for bank, pattern in (("001", "001"), ("002", "001"), ("001", "002")):
            def propose(items):
                item, = items
                item.update(decision="propose", actions=[
                    self.action(item, 1, action_type="master_bank_update", record_id="20260820-" + bank,
                                updates={"usage": "check the complement"}),
                    self.action(item, 2, action_type="sentence_pattern_merge", existing_sp_id="SP-" + pattern,
                                additions={"常用变体": ["A synthetic variant."]})])
            path = self.make_return(part, propose)
            if bank == pattern:
                result = web.prepare_return(self.repo, self.state, path)
                self.assertTrue(result["formal_changed_since_web"])
            else:
                with self.subTest(bank=bank, pattern=pattern), self.assertRaises(ValidationError):
                    web.prepare_return(self.repo, self.state, path)
        self.assertEqual(len(list((self.state / "web-review/returns").glob("*/prepared.json"))), 1)

    def test_frozen_target_index_is_local_and_required_when_declared(self):
        self.install_bank("001")
        self.fixture.capture("frozen")
        with patch.object(web, "local_snapshot", return_value=self.snapshot):
            part, = web.bundle_parts(self.repo, self.state)["parts"]
        original, members = web.checked_zip(Path(part["zip_path"]))
        self.assertNotIn(b"20260820-001", b"".join(members.values()))
        path = self.make_return(part)
        index = self.state / "web-review/frozen-targets" / original["frozen_targets_sha256"] / "targets.json"
        data = index.read_bytes()
        self.assertIn("20260820-001", json.loads(data)["bank"])
        for damaged in (None, canonical_bytes({**json.loads(data), "bank": {}})):
            if damaged is None:
                index.unlink()
            else:
                index.write_bytes(damaged)
            with self.assertRaises(ValidationError):
                web.prepare_return(self.repo, self.state, path)
        self.assertFalse((self.state / "web-review/returns").exists())
        index.write_bytes(data)
        self.assertEqual(web.prepare_return(self.repo, self.state, path)["status"], "PREPARED")

    def test_historical_advice_can_replay_but_new_targets_need_exact_old_version(self):
        self.install_bank("001")
        self.fixture.capture("legacy")
        part, = self.parts()["parts"]
        original, files = web.checked_zip(Path(part["zip_path"]))
        del original["frozen_targets_sha256"]
        del original["snapshot"]["snapshot_id"]
        legacy_state = self.repo / "legacy"
        study = legacy_state / "web-review/bundles" / original["bundle_id"] / "study.zip"
        study.parent.mkdir(parents=True)
        study.write_bytes(web.zipped({**files, "manifest.json": canonical_bytes(original)}))
        old = {**part, "zip_path": str(study)}

        def propose(items):
            item, = items
            item.update(decision="propose", actions=[self.action(item, 1, action_type="master_bank_update",
                        record_id="20260820-001", updates={"usage": "usage"})])

        path = self.make_return(old, propose)
        prior = web.prepare_return(self.repo, legacy_state, path)
        self.assertEqual(prior["status"], "PREPARED")
        self.install_bank("002")
        repeated = web.prepare_return(self.repo, legacy_state, path)
        self.assertTrue(repeated["formal_changed_since_web"])
        self.assertEqual(repeated["return_id"], prior["return_id"])

        def different(items):
            propose(items)
            items[0]["actions"][0]["record_id"] = "20260820-002"

        with self.assertRaises(ValidationError):
            web.prepare_return(self.repo, legacy_state, self.make_return(old, different))
        self.assertTrue(web.prepare_return(self.repo, legacy_state, self.make_return(old))["formal_changed_since_web"])

    def test_event_namespaces_cannot_borrow_ids_from_the_live_version(self):
        self.install_bank("001")
        self.fixture.capture("event")
        part, = self.parts()["parts"]
        self.install_bank("002")
        for target in ({"bank_ids": ["20260820-002"]}, {"sentence_pattern_ids": ["SP-002"]},
                       {"concept_ids": ["bank:20260820-002"]}, {"concept_ids": ["sp:SP-002"]}):
            def propose(items):
                item, = items
                item.update(decision="propose", actions=[
                    self.action(item, 1, action_type="learning_event_append", event=target)])
            with self.subTest(target=target), self.assertRaises(ValidationError):
                web.prepare_return(self.repo, self.state, self.make_return(part, propose))

    def historical_prepared(self):
        self.install_bank("001")
        self.fixture.capture("old-approval")
        part, = self.parts()["parts"]
        original, members = web.checked_zip(Path(part["zip_path"]))
        original.pop("frozen_targets_sha256")
        original["bundle_id"] = "EN-BUNDLE-" + "8" * 24
        old = self.state / "web-review/bundles" / original["bundle_id"]
        old.mkdir()
        template = json.loads(members["advice.template.json"])
        template["bundle_id"] = original["bundle_id"]
        members["advice.template.json"] = canonical_bytes(template)
        original["files"] = web.inventory({k: v for k, v in members.items() if k != "manifest.json"})
        members["manifest.json"] = canonical_bytes(original)
        (old / "manifest.json").write_bytes(members["manifest.json"])
        (old / "study.zip").write_bytes(web.zipped(members))

        def edit(items):
            item, = items
            item.update(decision="propose", actions=[self.action(item, 1, action_type="master_bank_update",
                        record_id="20260820-001", updates={"usage": "check the context"})])

        path = self.make_return({"zip_path": str(old / "study.zip"), "bundle_id": original["bundle_id"]}, edit)
        receipt = web.prepare_return(self.repo, self.state, path)
        root = Path(receipt["review_template"]).parent
        review = load_json(Path(receipt["review_template"]))
        review["items"][0]["local_decision"] = "accepted"
        local = self.repo / "old-review.json"
        local.write_bytes(canonical_bytes(review))
        return path, root, local

    def test_pre_upgrade_receipt_reopens_only_its_exact_bytes_and_cannot_grant_approval(self):
        path, root, local = self.historical_prepared()
        (root / "legacy-targets.json").unlink()  # Pre-upgrade receipts had no target verification.
        self.install_bank("002")

        def contents():
            return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

        before = contents()
        with patch("english_pipeline.web_prescreen.prescreen_return") as prescreen:
            reopened = web.prepare_return(self.repo, self.state, path)
            prescreen.assert_not_called()
        self.assertEqual(reopened["status"], "PREPARED")
        self.assertTrue(reopened["read_only"])
        self.assertTrue(reopened["formal_changed_since_web"])
        self.assertIn("frozen_action_targets", reopened["unverified_components"])
        self.assertEqual(contents(), before)
        review = load_json(local)
        review["reviewed_formal_version"] = self.snapshot["formal_version"]
        local.write_bytes(canonical_bytes(review))
        with self.assertRaises(ValidationError):
            web.approve_return(self.repo, self.state, local)
        self.assertFalse(list((self.state / "web-review/reviews").glob("*/approval.json")))
        self.assertEqual(contents(), before)
        (root / "original/advice.json").write_bytes(b"changed")
        with self.assertRaises(ValidationError):
            web.prepare_return(self.repo, self.state, path)

    def test_legacy_approval_readback_cannot_start_a_new_writer_without_target_proof(self):
        path, root, local = self.historical_prepared()
        approved = web.approve_return(self.repo, self.state, local)
        rid = approved["review_id"]
        web.prepare_day(self.repo, self.state, rid, DAY)
        (root / "legacy-targets.json").unlink()
        (self.repo / "bank/concept_aliases.json").write_bytes(b"{}")
        reopened = web.approve_return(self.repo, self.state, local)
        self.assertEqual(reopened["review_id"], rid)
        self.assertTrue(reopened["read_only"])
        with self.assertRaises(ValidationError):
            self.apply(rid)
        self.assertFalse((self.repo / "bank/learning_events.jsonl").exists())
        self.assertEqual(web.prepare_return(self.repo, self.state, path)["formal_write_count"], 0)

    def test_explicit_legacy_continuation_rechecks_unchanged_bank_without_upgrading_receipts(self):
        from english_pipeline.writer import apply_nightly
        path, root, local = self.historical_prepared()
        (root / "legacy-targets.json").unlink()
        original = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
        replay = web.prepare_return(self.repo, self.state, path)
        self.assertTrue(replay["read_only"])
        approved = web.approve_return(self.repo, self.state, local)
        rid = approved["review_id"]
        prepared = web.prepare_day(self.repo, self.state, rid, DAY)
        _, dry = apply_nightly(self.state, self.repo, manifest_path=Path(prepared["manifest_path"]),
                               actions_path=Path(prepared["actions_path"]))
        self.assertEqual(dry["status"], "DRY_RUN_VALID")
        result = self.apply(rid)
        self.assertEqual(result["status"], "COMPLETE", result)
        self.assertIn("20260820-001", result["formal_ids"])
        self.assertEqual({p: p.read_bytes() for p in root.rglob("*") if p.is_file()}, original)
        self.assertEqual(web.approve_return(self.repo, self.state, local)["review_id"], rid)
        self.assertEqual(self.apply(rid)["status"], "ALREADY_COMPLETE")

    def test_legacy_recheck_cannot_relabel_the_external_manifest_after_formal_drift(self):
        _, root, local = self.historical_prepared()
        (root / "legacy-targets.json").unlink()
        (self.repo / "bank/concept_aliases.json").write_bytes(b"{}")
        changed = object_sha256(formal_versions(self.repo))
        bid = load_json(root / "prepared.json")["bundle_id"]
        path = self.state / "web-review/bundles" / bid / "manifest.json"
        external = load_json(path)
        external["snapshot"]["formal_version"] = changed
        path.write_bytes(canonical_bytes(external))
        review = load_json(local)
        review["reviewed_formal_version"] = changed
        local.write_bytes(canonical_bytes(review))
        with self.assertRaises(ValidationError):
            web.approve_return(self.repo, self.state, local)
        self.assertFalse((root / "legacy-targets.json").exists())

    def test_direct_writer_refuses_new_unverified_legacy_dry_run_and_apply_after_drift(self):
        from english_pipeline.writer import apply_nightly
        _, root, local = self.historical_prepared()
        rid = web.approve_return(self.repo, self.state, local)["review_id"]
        prepared = web.prepare_day(self.repo, self.state, rid, DAY)
        dry = web.run_day(self.repo, self.state, rid, DAY)
        self.assertEqual(dry["status"], "DRY_RUN_VALID")
        (root / "legacy-targets.json").unlink()
        # This file belongs to formal_version, outside the writer's mutable CSV set.
        (self.repo / "bank/concept_aliases.json").write_bytes(b"{}")
        before = formal_versions(self.repo)
        old = set((self.state / "receipts/nightly").glob("*/*.json"))
        for apply in (False, True):
            with self.subTest(apply=apply), self.assertRaises(ValidationError):
                apply_nightly(self.state, self.repo, manifest_path=Path(prepared["manifest_path"]),
                              actions_path=Path(prepared["actions_path"]), apply=apply,
                              authorization=prepared["batch_id"], support_preflight_path=Path(dry["support_preflight"]))
        self.assertEqual(formal_versions(self.repo), before)
        self.assertEqual(set((self.state / "receipts/nightly").glob("*/*.json")), old)

    def test_committed_legacy_receipt_resumes_archive_without_reapplying_or_upgrading(self):
        from english_pipeline.writer import apply_nightly
        _, root, local = self.historical_prepared()
        rid = web.approve_return(self.repo, self.state, local)["review_id"]
        prepared = web.prepare_day(self.repo, self.state, rid, DAY)
        with patch.object(archive, "archive_committed_batch", side_effect=ValidationError("fixture offline")):
            pending = self.apply(rid)
        self.assertEqual(pending["status"], "FORMAL_COMMITTED_ARCHIVE_PENDING")
        writer_path = Path(pending["writer_receipt"])
        receipt_bytes = writer_path.read_bytes()
        before = formal_versions(self.repo)
        (root / "legacy-targets.json").unlink()
        actual, replay = apply_nightly(self.state, self.repo, manifest_path=Path(prepared["manifest_path"]),
                                       actions_path=Path(prepared["actions_path"]), apply=True,
                                       authorization=prepared["batch_id"])
        self.assertEqual(actual.resolve(), writer_path.resolve())
        self.assertEqual(replay, json.loads(receipt_bytes))
        with patch("english_pipeline.writer.apply_nightly", side_effect=AssertionError("no repeat")):
            result = self.apply(rid)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(Path(result["writer_receipt"]).resolve(), writer_path.resolve())
        self.assertEqual(writer_path.read_bytes(), receipt_bytes)
        self.assertEqual(formal_versions(self.repo), before)
        self.assertFalse((root / "legacy-targets.json").exists())

    def test_conflicting_target_fields_fail_but_complementary_merges_survive(self):
        self.install_bank("001")
        self.fixture.capture("a")
        self.fixture.capture("b")
        part, = self.parts()["parts"]
        for clash in ("bank", "pattern", None):
            def change(items):
                for index, item in enumerate(items):
                    update = {"usage": "one"}
                    if index:
                        update = {"usage": "two"} if clash == "bank" else {"tags": "additional"}
                    last = DAY if clash == "pattern" and index else EARLY
                    item["actions"] = [
                        self.action(item, index, action_type="master_bank_update", record_id="20260820-001",
                                    updates=update),
                        self.action(item, index + 2, action_type="sentence_pattern_merge", existing_sp_id="SP-001",
                                    additions={"常用变体": [f"variant {index}"], "last_used": last})]
            rid = self.approve(part, change)["review_id"]
            if clash:
                with self.subTest(clash=clash), self.assertRaises(ValidationError):
                    web.prepare_day(self.repo, self.state, rid, DAY)
            else:
                prepared = web.prepare_day(self.repo, self.state, rid, DAY)
                actions = load_json(Path(prepared["actions_path"]))["actions"]
                self.assertEqual([a["additions"]["常用变体"] for a in actions if "additions" in a],
                                 [["variant 0"], ["variant 1"]])

    def test_local_edits_use_the_reviewed_bank_before_creating_any_supplement(self):
        self.install_bank("001")
        original, _ = self.fixture.capture("local-id")
        part, = self.parts()["parts"]

        def propose(items):
            item, = items
            item.update(decision="propose", actions=[
                self.action(item, 1, action_type="master_bank_update", record_id="20260820-001",
                            updates={"usage": "check the complement"}),
                self.action(item, 2, action_type="sentence_pattern_merge", existing_sp_id="SP-001",
                            additions={"常用变体": ["a different complement"]})])

        prepared = web.prepare_return(self.repo, self.state, self.make_return(part, propose))
        review = load_json(Path(prepared["review_template"]))
        item, = review["items"]
        item["local_decision"] = "modified"
        path = self.repo / "changed-review.json"
        for index, field, missing in ((0, "record_id", "20260820-002"), (1, "existing_sp_id", "SP-002")):
            with self.subTest(field=field), patch.dict(item["actions"][index], {field: missing}):
                path.write_bytes(canonical_bytes(review))
                with self.assertRaisesRegex(ValidationError, "LOCAL_REVIEW_TARGET_MISSING"):
                    web.approve_return(self.repo, self.state, path)
                ids = {p.name for p in (self.state / "packages" / DAY).glob("EN-PKG-*")}
                self.assertEqual(ids, {original.name})
                self.assertFalse(list((self.state / "web-review/reviews").glob("*/approval.json")))
        # A reviewed replacement can be valid locally even when absent from the older web snapshot.
        self.install_bank("002")
        review["reviewed_formal_version"] = self.snapshot["formal_version"]
        item["actions"][0]["record_id"] = "20260820-002"
        item["actions"][1]["existing_sp_id"] = "SP-002"
        path.write_bytes(canonical_bytes(review))
        approved = web.approve_return(self.repo, self.state, path)
        result = self.apply(approved["review_id"])
        self.assertEqual(result["status"], "COMPLETE", result)
        self.assertTrue({"20260820-002", "SP-002"} <= set(result["formal_ids"]))
        self.assertEqual(web.approve_return(self.repo, self.state, path), approved)

    def word_insert(self, item, date):
        row = dict.fromkeys(MASTER_HEADER, "")
        row.update(date=date, type="词组", item="open to dispute", source_article="fixture article",
                   source_sentence="The finding remains open to dispute.", meaning="仍有争议",
                   usage="be open to dispute", writing_value="适合", appear_count=1, last_seen=date)
        action = self.action(item, 1, action_type="master_bank_insert", row=row)
        action["evidence_refs"] = [dict(package_id=item["package_id"], package_sha256=item["package_sha256"],
                                        pointer="source.json#/identity/source_sentence", kind="source_text")]
        return action

    def test_possible_same_batch_ids_are_left_to_the_native_writer(self):
        self.fixture.capture("same-batch")
        part, = self.parts()["parts"]

        def edits(items, *, include_pattern=True, bank_id="20260827-001"):
            item, = items
            fields = dict.fromkeys(SP_FIELDS, "Synthetic")
            fields.update(结构拆解=["Subject"], 来源与示例=["Example."], use_count=1, last_used=DAY)
            actions = [self.word_insert(item, DAY),
                       self.action(item, 2, action_type="master_bank_update", record_id=bank_id,
                                   updates={"usage": "follow the complement"})]
            if include_pattern:
                actions.append(self.action(item, 3, action_type="sentence_pattern_append", fields=fields))
            actions.append(self.action(item, 4, action_type="sentence_pattern_merge", existing_sp_id="SP-001",
                                       additions={"常用变体": ["A different variant."]}))
            item.update(local_decision="modified", actions=actions)

        # A vocabulary insertion cannot create a sentence-pattern ID.
        with self.assertRaisesRegex(ValidationError, "LOCAL_REVIEW_TARGET_MISSING"):
            self.approve(part, lambda items: edits(items, include_pattern=False))
        # The writer alone decides what an earlier same-kind insertion actually allocated.
        bad = self.approve(part, lambda items: edits(items, bank_id="20260827-987"))
        with self.assertRaisesRegex(ValidationError, "record_id not unique"):
            web.run_day(self.repo, self.state, bad["review_id"], DAY)
        self.assertEqual(object_sha256(formal_versions(self.repo)), self.snapshot["formal_version"])
        accepted = self.approve(part, edits)
        result = self.apply(accepted["review_id"])
        self.assertEqual(result["status"], "COMPLETE", result)
        self.assertTrue({"20260827-001", "SP-001"} <= set(result["formal_ids"]))

    def test_next_study_date_rechecks_actual_previous_allocations_before_freeze(self):
        self.fixture.capture("earlier", date=EARLY)
        self.fixture.capture("later")
        part, = self.parts()["parts"]

        def edits(items):
            earlier, later = items
            earlier.update(local_decision="modified", actions=[self.word_insert(earlier, EARLY)])
            later.update(local_decision="modified", actions=[
                self.action(later, 2, action_type="master_bank_update", record_id="20260826-987",
                            updates={"usage": "compare both sentences"})])
            items.reverse()  # Preparation must follow the original dates regardless of file order.

        approved = self.approve(part, edits)
        rid = approved["review_id"]
        first = self.apply(rid, EARLY)
        self.assertIn("20260826-001", first["formal_ids"])
        before = formal_versions(self.repo)
        with self.assertRaisesRegex(ValidationError, "LOCAL_REVIEW_TARGET_MISSING"):
            web.prepare_day(self.repo, self.state, rid, DAY)
        self.assertFalse(list((self.state / "nightly" / DAY).glob("*.manifest.json")))
        self.assertEqual(formal_versions(self.repo), before)
        self.assertEqual(self.apply(rid, EARLY)["status"], "ALREADY_COMPLETE")

    def test_sibling_waits_for_native_terminal_then_can_apply(self):
        self.fixture.capture("a")
        self.fixture.capture("b")
        first, second = self.parts(max_packages=1)["parts"]
        first_id = self.approve(first)["review_id"]
        with patch.object(archive, "archive_committed_batch", side_effect=ValidationError("fixture offline")):
            pending = self.apply(first_id)
        self.assertEqual(pending["status"], "FORMAL_COMMITTED_ARCHIVE_PENDING")
        second_id = self.approve(second)["review_id"]
        with self.assertRaisesRegex(ValidationError, first_id):
            self.apply(second_id)
        # A pre-upgrade checkout has native transaction records but no running-owner locator yet.
        (self.state / "web-review/last-apply.json").unlink()
        with self.assertRaisesRegex(ValidationError, first_id):
            self.apply(second_id)
        self.assertEqual(len(load_learning_events(self.repo / "bank/learning_events.jsonl")), 1)
        self.assertEqual(self.apply(first_id)["status"], "COMPLETE")
        self.assertEqual(self.apply(second_id)["status"], "COMPLETE")
        self.assertEqual(len(load_learning_events(self.repo / "bank/learning_events.jsonl")), 2)

    def test_dry_runs_do_not_claim_the_writer_and_stale_prepared_parts_cannot_apply(self):
        self.fixture.capture("a")
        self.fixture.capture("b")
        first, second = self.parts(max_packages=1)["parts"]
        first_id = self.approve(first)["review_id"]
        second_id = self.approve(second)["review_id"]
        first_dry = web.run_day(self.repo, self.state, first_id, DAY)
        self.assertEqual(first_dry["status"], "DRY_RUN_VALID")
        self.assertEqual(first_dry["formal_ids"], [])
        self.assertEqual(self.apply(second_id)["status"], "COMPLETE")
        with self.assertRaisesRegex(ValidationError, "LOCAL_REVIEW_STALE"):
            self.apply(first_id)
        self.assertEqual(len(load_learning_events(self.repo / "bank/learning_events.jsonl")), 1)

    def test_dates_requiring_no_new_writer_still_have_decisions_and_pending_proof(self):
        _, first = self.fixture.capture("previous", date=EARLY)
        prior, = self.parts()["parts"]
        previous = self.approve(prior)["review_id"]
        with patch("english_pipeline.backlog._ensure_support_refresh", side_effect=ValidationError("support gap")):
            result = self.apply(previous, EARLY)
        self.assertEqual(result["status"], "FORMAL_COMMITTED_SUPPORT_PENDING")
        self.assertEqual({entry["pending_component"] for entry in result["outstanding"]}, {"support_refresh"})
        self.snapshot["formal_version"] = object_sha256(formal_versions(self.repo))
        _, second = self.fixture.capture("independent")
        part, = self.parts(package_ids=[first["package_id"], second["package_id"]])["parts"]

        def change(items):
            for item in items:
                item["local_decision"] = "needs_user"

        approved = self.approve(part, change)
        self.assertEqual(approved["daily_dates"], [])
        self.assertEqual(approved["decisions_by_date"][EARLY]["already_formal"], [first["package_id"]])
        self.assertEqual(approved["decisions_by_date"][DAY]["needs_user"], [second["package_id"]])
        self.assertEqual({r["package_id"]: r["pending_component"] for r in approved["outstanding"]},
                         {first["package_id"]: "support_refresh", second["package_id"]: "needs_user"})
        self.assertEqual(self.apply(previous, EARLY)["status"], "COMPLETE")
        refreshed = self.approve(part, change)
        self.assertEqual([o["package_id"] for o in refreshed["outstanding"]], [second["package_id"]])

    def test_partial_cleanup_only_marks_missing_packages_then_recovers(self):
        self.fixture.capture("a")
        self.fixture.capture("b")
        self.fixture.capture("c")
        part, = self.parts()["parts"]

        def change(items):
            items[-1]["local_decision"] = "needs_user"

        rid = self.approve(part, change)["review_id"]
        cleanup = archive._cleanup_local_package
        cleaned = []

        def partial(*args, **kwargs):
            if cleaned:
                raise ValidationError("synthetic interruption during cleanup")
            result = cleanup(*args, **kwargs)
            cleaned.append(kwargs["package_result"]["package_id"])
            return result

        with patch.object(archive, "_cleanup_local_package", side_effect=partial):
            result = self.apply(rid)
        self.assertEqual(result["status"], "FORMAL_COMMITTED_ARCHIVE_PENDING")
        pending = {entry["package_id"]: entry["pending_component"] for entry in result["outstanding"]}
        unresolved = part["package_ids"][-1]
        self.assertEqual(pending.pop(unresolved), "needs_user")
        self.assertEqual(pending, {pid: "cleanup" for pid in result["package_ids"] if pid not in cleaned})
        with patch("english_pipeline.writer.apply_nightly", side_effect=AssertionError("no repeat")):
            resumed = self.apply(rid)
        self.assertEqual(resumed["status"], "COMPLETE")
        self.assertEqual([row["package_id"] for row in resumed["outstanding"]], [unresolved])
        self.assertEqual(resumed["writer_receipt"], result["writer_receipt"])

    def test_daily_report_uses_real_receipts_on_mixed_dates_and_recovery(self):
        old = self.fixture.capture("prior", date=EARLY)
        prior, = self.parts()["parts"]
        prior_done = self.apply(self.approve(prior)["review_id"], EARLY)
        self.assertEqual(prior_done["status"], "COMPLETE")
        self.snapshot["formal_version"] = object_sha256(formal_versions(self.repo))
        decisions = {old[1]["package_id"]: "already_formal"}
        for date, decision in ((EARLY, "modified"), (EARLY, "needs_user"), (DAY, "rejected"), (DAY, "accepted")):
            _, receipt = self.fixture.capture(decision, date=date)
            decisions[receipt["package_id"]] = decision

        def change(items):
            for item in items:
                item["local_decision"] = decisions[item["package_id"]]
                if item["local_decision"] == "accepted":
                    row = dict.fromkeys(MASTER_HEADER, "")
                    row.update(date=DAY, type="词组", item="open to dispute", source_article="fixture article",
                               source_sentence="The finding remains open to dispute.", meaning="仍有争议",
                               usage="be open to dispute", writing_value="适合", tags="fixture",
                               review_note="真实语境", appear_count=1, last_seen=DAY)
                    item["actions"] = [self.action(item, 0, action_type="master_bank_insert", row=row)]
                    item["actions"][0]["evidence_refs"] = [dict(
                        package_id=item["package_id"], package_sha256=item["package_sha256"],
                        pointer="source.json#/identity/source_sentence", kind="source_text")]

        with patch.object(archive, "VolumeContract", return_value=self.volume):
            part, = self.parts(package_ids=list(decisions))["parts"]
            approved = self.approve(part, change)
        rid = approved["review_id"]
        self.assertEqual(approved["daily_dates"], [EARLY, DAY])
        for day in (EARLY, DAY):
            report = self.apply(rid, day)
            self.assertEqual(report["status"], "COMPLETE")
            expected = {d: sorted(pid for pid, decision in decisions.items()
                                  if decision == d and day.replace("-", "") in pid) for d in decisions.values()}
            self.assertEqual(report["decisions"], expected)
            self.assertEqual(report["decisions"], approved["decisions_by_date"][day])
            self.assertEqual([o["package_id"] for o in report["outstanding"]], expected["needs_user"])
            self.assertEqual(report["display_status"], "PASS")
            self.assertEqual(set(report["display_closures"]), set(report["package_ids"]))
            for key in ("writer_receipt", "support_receipt", "archive_receipt", "local_quality_receipt"):
                self.assertTrue(Path(report[key]).is_file())
            author = load_json(Path(report["writer_receipt"]))
            self.assertEqual(author["authorization"]["origin"], {"command": "run-day", "id": rid})
            self.assertEqual(load_json(Path(report["local_quality_receipt"]))["writer_receipt_id"], author["receipt_id"])
            assigned = {row["assigned_id"] for row in author["action_results"] if "assigned_id" in row}
            self.assertEqual(set(report["formal_ids"]), assigned)
            if day == DAY:
                self.assertIn("20260827-001", assigned)
            else:
                prior = report["prior_formal"][old[1]["package_id"]]
                self.assertEqual(prior["writer_receipt"], prior_done["writer_receipt"])
                self.assertEqual(prior["display_closure"], prior_done["display_closures"][old[1]["package_id"]])
                self.assertEqual(prior["support_receipt"], prior_done["support_receipt"])
                self.assertEqual(prior["local_quality_receipt"], prior_done["local_quality_receipt"])
            # Simulate power loss between native terminal and the web wrapper's receipt.
            (self.state / "web-review/reviews" / rid / day / "complete.json").unlink()
            with patch("english_pipeline.writer.apply_nightly", side_effect=AssertionError("no repeat")):
                recovered = self.apply(rid, day)
                again = self.apply(rid, day)
            for result in (recovered, again):
                for key in ("writer_receipt", "support_receipt", "display_closures", "archive_receipt",
                            "formal_ids", "formal_ids_by_package", "decisions", "outstanding", "local_quality_receipt"):
                    self.assertEqual(report[key], result[key], key)


class TranscriptClosureTests(unittest.TestCase):
    """The native supplement must reflect original evidence even if a local edit drops its marker."""

    def setUp(self):
        from tests.english_pipeline import test_transport_contracts as transport
        self.fx = transport.TransportContractTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.repo, self.state = self.fx.repo, self.fx.state
        self.messages = [{"role": "user", "content": "Please review my notes."},
                         {"role": "assistant", "content": [{"type": "text", "text": "I checked the two examples."}]}]

    def returned(self, transcript, marked, *, legacy=False, expect_invalid=False):
        from scripts.build_english_web_return import TRANSCRIPT_GAP, build
        if legacy:
            self.fx.fixture.capture("old")
            study = Path(web.bundle(self.repo, self.state, snapshot=self.fx.snapshot)["zip_path"])
            _, members = web.checked_zip(study)
            outgoing = {"advice.json": members["advice.template.json"]}
        else:
            study, _, outgoing = self.fx.delivery()
        source, _ = web.checked_zip(study)
        advice = json.loads(outgoing["advice.json"])
        for i, item in enumerate(advice["items"]):
            item.update(decision="skip", reason="Synthetic package reviewed.",
                        uncertainties=[TRANSCRIPT_GAP] if i in marked else [])
        outgoing["advice.json"] = canonical_bytes(advice)
        if transcript is not None:
            outgoing["web_conversation.json"] = json.dumps(transcript, indent=1).encode() + b"\n"
        output = self.repo / "transcript.zip"
        if expect_invalid:
            manifest = dict(schema_version=web.RETURN_SCHEMA, contract_version=web.CONTRACT, subject="english",
                            bundle_id=source["bundle_id"], source_commit=source["snapshot"]["source_commit"],
                            input_zip_sha256=file_sha256(study), files=web.inventory(outgoing))
            output.write_bytes(web.zipped({**outgoing, "manifest.json": canonical_bytes(manifest)}))
            with self.assertRaises(ValidationError):
                web.prepare_return(self.repo, self.state, output)
            self.assertFalse((self.state / "web-review/returns").exists())
            return
        paths = self.fx.build_paths(outgoing)
        build(study, paths["advice.json"], output, conversation=paths.get("web_conversation.json"),
              personal_summaries=paths.get("personal-summary-draft.json"), vocab_draft=paths.get("vocab-export-draft.json"))
        prepared = web.prepare_return(self.repo, self.state, output)
        if transcript is not None:
            self.assertEqual((Path(prepared["original_directory"]) / "web_conversation.json").read_bytes(),
                             outgoing["web_conversation.json"])
        review = load_json(Path(prepared["review_template"]))
        review["supplement_group_size"] = 1
        for item in review["items"]:
            item.update(local_decision="accepted", uncertainties=[])
        path = self.repo / "local-review.json"
        path.write_bytes(canonical_bytes(review))
        return path, prepared

    def assert_gaps(self, transcript, marked, *, legacy=False):
        path, prepared = self.returned(transcript, marked, legacy=legacy)
        approved = web.approve_return(self.repo, self.state, path)
        marked_ids = {row["package_id"] for i, row in enumerate(load_json(path)["items"]) if i in marked}
        self.assertEqual(len(approved["supplements"]), len(load_json(path)["items"]))
        volume = self.fx.fixture.volume()
        rid = approved["review_id"]
        completed = web.run_day(self.repo, self.state, rid, DAY, apply=True, authorization=rid, archive_contract=volume)
        self.assertEqual(completed["status"], "COMPLETE", completed)
        for row in approved["supplements"]:
            root = volume.archive_root / volume.subject_relative_root / DAY / row["package_id"]
            package = web.validate_conversation_package(root)
            self.assertEqual("web_full_conversation_not_supplied" in package["missing_fields"],
                             bool(marked_ids.intersection(row["original_package_ids"])))
            self.assertEqual(package["attachments"][0]["sha256"], prepared["return_zip_sha256"])
        self.assertEqual(web.approve_return(self.repo, self.state, path), approved)

    def test_marked_partial_transcript_preserves_gap_and_exact_bytes(self):
        self.assert_gaps({"messages": self.messages, "truncated": True}, {0, 1})

    def test_per_item_transcript_gap_is_scoped_to_its_own_supplement(self):
        self.assert_gaps({"messages": self.messages}, {1})

    def test_missing_transcript_keeps_gap_in_archived_native_supplements(self):
        self.assert_gaps(None, {0, 1})

    def test_full_transcript_with_real_text_and_content_blocks_needs_no_gap(self):
        self.assert_gaps({"messages": self.messages, "complete": True, "truncated": False}, set())

    def test_legacy_transcript_does_not_require_new_message_schema(self):
        self.assert_gaps({"turns": ["Original opaque legacy text."]}, set(), legacy=True)

    def test_empty_shell_and_partial_without_every_marker_stop_before_preparation(self):
        self.returned({"messages": [self.messages[0], {"role": "assistant", "content": [{}]}]}, {0, 1},
                      expect_invalid=True)
        self.returned({"messages": self.messages, "complete": False}, {0}, expect_invalid=True)
        self.returned(None, {1}, expect_invalid=True)
