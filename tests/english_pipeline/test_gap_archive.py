"""Synthetic replays at the post-apply boundaries. No production volume or publisher."""
from __future__ import annotations

import json
import plistlib
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from english_pipeline import archive, backlog, display_assets, local_review, publication
from english_pipeline.errors import IdempotencyConflict, ValidationError
from english_pipeline.nightly import freeze_nightly
from english_pipeline.packages import create_conversation_package
from english_pipeline.util import atomic_write_json, file_sha256, load_json, object_sha256
from tests.english_pipeline import test_archive_message_scope as messages
from tests.english_pipeline import test_backlog_gate as gates
from tests.english_pipeline import test_display_target_scope as display
from tests.english_pipeline.cold_fixture import install_cold_fixture


class ManagedDisplayTests(unittest.TestCase):
    setUp = display.DisplayTargetTests.setUp
    package = display.DisplayTargetTests.package
    publish = display.DisplayTargetTests.publish

    def test_managed_paths_and_unrelated_provenance(self):
        article = self.repo / "articles/example.md"
        old_note = self.repo / "wiki/old.md"
        old_note.parent.mkdir()
        old_note.write_text(f"{archive.T9_ARCHIVE_ROOT}/another/EN-PKG-20000101-AAAAAAAAAAAAAAAA/file\n"
                            "/home/research/archive/a.png\nattachments/other.png")
        article.write_text("A normal passage.\n")
        package = self.package("articles/example.md", role="question_image")
        _, plan = display_assets.build_display_asset_plan(self.state, self.repo, package)

        def scan(text):
            article.write_text(text)
            return display_assets._scan_package_references(self.repo, package, plan, [article])["status"]

        for text in ("![[attachments/standalone.png]]", "![x](../attachments/a.png)",
                     "![x](intake/packages/other/a.png)", "![x](/scratch/note.png)",
                     "![[/home/test/Downloads/example.pdf]]", "file:///tmp/x.png",
                     '<img src="~/private/image.png">', "/Volumes/Other/note.md",
                     "![x](%2Fhome%2Fperson%2Fimage.png)", r"![x](C:\temp\a.png)"):
            with self.subTest(text=text):
                self.assertEqual(scan(text), "FAIL")
        for text in ("[original](https://example.org/attachments/preview.png)",
                     "The ratio was 1/2. Read /iː/ in context.", display_assets._render_article_block(plan)):
            with self.subTest(text=text):
                self.assertEqual(scan(text), "PASS")

    def test_managed_block_and_receipt_must_match_the_plan(self):
        article = self.repo / "articles/example.md"
        article.write_text("First paragraph.\n")
        package = self.package("articles/example.md", role="question_image")
        path, original = self.publish(package)
        rendered = article.read_text()
        article.write_text(rendered + "\nA later lesson.\n")
        self.publish(package)
        for change in ({"formal_reference_scan": {"status": "PASS"}}, {"host_markdown": []},
                       {"assets": [], "stable_asset_count": 0, "no_display": True}):
            with self.subTest(change=change):
                atomic_write_json(path, {**original, **change})
                with self.assertRaises(ValidationError):
                    self.publish(package)
        atomic_write_json(path, original)
        article.write_text(rendered.replace("raw_archive_locator", "unmanaged"))
        with self.assertRaises(ValidationError):
            self.publish(package)

    def test_repair_restores_only_missing_managed_members(self):
        article = self.repo / "articles/one.md"
        article.write_text("An existing note.\n")
        package = self.package("articles/one.md", role="source_article_image")
        receipt, original = self.publish(package)
        stable = self.repo / original["assets"][0]["stable_vault_relative_path"]
        before = (receipt.stat().st_ino, receipt.read_bytes())
        complete = article.read_bytes()
        article.write_text("An existing note.\n")
        old_stable = stable.stat().st_ino
        with self.assertRaises(ValidationError):
            display_assets.validate_display_asset_closure(self.state, self.repo, package, receipt)
        self.publish(package)
        self.assertEqual(article.read_bytes(), complete)
        self.assertEqual(stable.stat().st_ino, old_stable)
        stable.rename(stable.with_suffix(".moved"))
        self.publish(package)
        self.assertEqual(stable.read_bytes(), self.image.read_bytes())
        self.assertEqual((receipt.stat().st_ino, receipt.read_bytes()), before)
        stable.write_bytes(b"Conflicting user bytes.")
        with self.assertRaises((ValidationError, IdempotencyConflict)):
            self.publish(package)
        self.assertEqual(stable.read_bytes(), b"Conflicting user bytes.")


class ReopenTests(unittest.TestCase):
    setUp = messages.ArchiveMessageScope.setUp
    seal = messages.ArchiveMessageScope.seal

    def test_live_mount_id_must_match_even_with_an_identical_sentinel(self):
        uid = "11111111-1111-1111-1111-111111111111"
        sentinel = self.volume / "identity.json"
        atomic_write_json(sentinel, {"volume_name": "fixture", "volume_uuid": uid})
        contract = replace(self.contract, volume_uuid=uid, sentinel_sha256=file_sha256(sentinel))
        info = {"MountPoint": str(self.volume.resolve()), "VolumeName": "fixture", "VolumeUUID": uid}
        with patch("subprocess.run") as disk:
            disk.return_value.stdout = plistlib.dumps(info)
            self.assertEqual(archive.verify_volume_contract(contract)["volume_uuid"], uid)
            for change in ({"VolumeUUID": "22222222-2222-2222-2222-222222222222"},
                           {"MountPoint": "/"}, {"VolumeName": "foreign"}, {"VolumeUUID": None}):
                with self.subTest(change=change):
                    disk.return_value.stdout = plistlib.dumps({k: v for k, v in {**info, **change}.items() if v})
                    with self.assertRaises(ValidationError):
                        archive.verify_volume_contract(contract)

    def test_exact_retrieval_keys_open_one_package_without_unprotecting_questions(self):
        first = self.seal("first", [{"role": "user", "content": "A private observation."}],
                          source={"question_id": "Q19"})
        note = self.repo / "wiki/raw_archives" / f"{first.name}.md"
        contents = archive._parse_locator(note.read_text())
        note.write_text(archive._render_locator(
            package_id=first.name, formal_ids=["SP-010"], archive_relative_path=contents["raw_archive_relpath"],
            manifest_sha256=contents["raw_archive_manifest_sha256"], package_sha256=contents["raw_archive_package_sha256"],
            verified_at=contents["archive_verified_at"], retrieval_keys=archive._retrieval_keys_for_package(first, ["SP-010"])))

        def reopen(key):
            return archive.reopen_archived_package(self.repo, retrieval_key=key, message_sequences=[1],
                                                   contract=self.contract)

        for key in ("Q19", "SP-010", "SYN-ARTICLE", first.name):
            result = reopen(key)
            self.assertEqual(result["package_id"], first.name)
            self.assertNotIn("A private observation.", json.dumps(result))
            self.assertTrue(result["selected_messages"][0]["protected"])
        self.seal("second", [{"role": "user", "content": "Other."}], source={"question_id": "Q20"})
        for key in ("Q1", "SYN-ARTICLE", "2026-08-27", "SP-01*", ""):
            with self.subTest(key=key), patch.object(archive, "validate_conversation_package") as read_package:
                with self.assertRaises(ValidationError):
                    reopen(key)
                read_package.assert_not_called()
        self.assertEqual(reopen("Q19")["package_id"], first.name)


DAY = "2026-08-25"


class PostApplyTests(unittest.TestCase):
    def setUp(self):
        self.fx = gates.BacklogGateTests()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        install_cold_fixture(self, self.fx.root)
        self.repo, self.state = self.fx.repo, self.fx.state
        self.contract = self.fx._volume_contract()
        self.package = self.fx._package("fixture", DAY)
        self.pid = self.package["package_id"]

    def plan(self, **options):
        return backlog.build_backlog_plan(self.state, self.repo, cutoff_date=DAY,
                                          include_legacy_audit=False, **options)

    def apply(self, path, plan, **options):
        return backlog.execute_backlog_plan(self.state, self.repo, plan_path=path, apply=True,
            authorization=plan["plan_id"], archive_contract=self.contract, **options)

    def commit(self):
        self.path, self.initial = self.plan()
        result = self.apply(self.path, self.initial, actions_provider=self.fx._actions_provider(set()), archive=False)
        day, = result["day_results"]
        self.assertFalse(day["errors"])
        self.writer = Path(day["writer_receipt_path"])
        self.manifest = Path(day["manifest_path"])
        self.batch = load_json(self.writer)["batch_id"]
        self.intent = self.state / "archive-intents" / DAY / f"{self.batch}.json"
        self.archive_path = self.state / "receipts/archive" / DAY / f"{self.batch}.json"
        self.locator = self.repo / "wiki/raw_archives" / f"{self.pid}.md"
        self.display_path = self.state / "receipts/display-assets" / DAY / f"{self.pid}.json"

    def close(self, **options):
        return archive.archive_committed_batch(self.state, self.repo, manifest_path=self.manifest,
            writer_receipt_path=self.writer, contract=options.pop("contract", self.contract), **options)

    def test_archive_intent_seals_destination_and_locator_before_any_copy(self):
        self.commit()
        with self.assertRaises(archive.SimulatedArchiveFailure):
            self.close(fault_at="after_stage_verify")
        intent = load_json(self.intent)
        second = self.fx.root / "replacement"
        sentinel = second / self.contract.sentinel_relative_path
        atomic_write_json(sentinel, dict(volume_name=self.contract.volume_name, volume_uuid=self.contract.volume_uuid))
        other = replace(self.contract, archive_root=second, sentinel_sha256=file_sha256(sentinel))
        with self.assertRaises((IdempotencyConflict, ValidationError)):
            self.close(contract=other)
        self.assertFalse((second / other.subject_relative_root).exists())
        self.assertTrue(Path(self.package["package_path"]).is_dir())
        result = self.close()
        row, = result["package_results"]
        cleanup, = result["cleanup_results"]
        documents = [intent["package_bindings"][self.pid], row,
                     load_json(self.state / "cleanup-intents" / DAY / f"{self.pid}.json"),
                     load_json(Path(cleanup["pointer_path"])), load_json(Path(cleanup["cleanup_receipt_path"]))]
        for document in documents:
            for key in ("archive_root", "archive_relative_path", "package_sha256", "locator_sha256",
                        "writer_receipt_path", "writer_receipt_sha256"):
                self.assertEqual(document[key], row[key])
        self.assertEqual(row["locator_sha256"], file_sha256(self.locator))
        self.assertEqual(row["writer_receipt_sha256"], file_sha256(self.writer))
        self.assertEqual(self.close()["cleanup_results"][0]["status"], "idempotent_noop")

    def test_archive_resume_rechecks_all_members_before_cleanup(self):
        self.commit()
        self.close(cleanup_local=False)
        pristine = load_json(self.archive_path)
        for attr, changed in (("archive_relative_path", "other/fixture"), ("locator_sha256", "0" * 64),
                              ("writer_receipt_sha256", "0" * 64), ("tree_sha256", "0" * 64),
                              ("retrieval_keys", [self.pid, DAY]), ("formal_ids", ["made-up"])):
            with self.subTest(attr=attr):
                doc = load_json(self.archive_path)
                doc["package_results"][0][attr] = changed
                doc["receipt_id"] = "EN-ARCHIVE-" + object_sha256(
                    {k: v for k, v in doc.items() if k != "receipt_id"})[:16].upper()
                atomic_write_json(self.archive_path, doc)
                with self.assertRaises((OSError, IdempotencyConflict, ValidationError)):
                    self.close()
                self.assertTrue(Path(self.package["package_path"]).is_dir())
                atomic_write_json(self.archive_path, pristine)

    def test_drift_has_precise_stage_and_no_reapply_even_after_cleanup(self):
        self.commit()
        self.close()
        writer_sha = file_sha256(self.writer)
        for file, expected in ((self.display_path, "display_assets"), (self.locator, "locator"),
                               (self.intent, "archive"), (self.archive_path, "archive")):
            with self.subTest(file=file):
                old = file.read_bytes()
                try:
                    file.write_bytes(b"{}\n")
                    gate = backlog.evaluate_backlog_gate(self.state, self.initial)
                    pending, = gate["archive_pending"]
                    self.assertEqual(pending["pending_component"], expected)
                    _, rescan = self.plan(persist=False)
                    debt, = rescan["packages"]
                    self.assertEqual((debt["status"], debt["pending_component"]), ("archive_pending", expected))
                    replay = self.apply(self.path, self.initial)
                    self.assertEqual(replay["apply_invocations"], [])
                    self.assertEqual(file_sha256(self.writer), writer_sha)
                    self.assertEqual(file.read_bytes(), b"{}\n")
                finally:
                    file.write_bytes(old)
        self.assertEqual(self.plan(persist=False)[1]["status"], "NOOP")

    def test_cleanup_resume_skips_completed_stages(self):
        self.commit()
        with self.assertRaises(archive.SimulatedArchiveFailure):
            self.close(fault_at="after_local_delete")
        stable = [self.writer, self.intent, self.archive_path, self.locator, self.display_path]
        before = [(p.stat().st_ino, file_sha256(p)) for p in stable]
        with (patch.object(backlog, "apply_nightly") as writer,
              patch.object(backlog, "refresh_sentence_support") as refresh,
              patch("english_pipeline.sentence_visuals.refresh_after_support") as visuals,
              patch.object(archive, "publish_display_assets") as publish,
              patch.object(archive, "_stage_and_finalize_package") as copy,
              patch.object(archive, "write_and_verify_locator") as locator):
            replay = self.apply(self.path, self.initial)
            self.assertEqual(replay["status"], "COMPLETE")
            for invocation in (writer, refresh, visuals, publish, copy, locator):
                invocation.assert_not_called()
        self.assertEqual([(p.stat().st_ino, file_sha256(p)) for p in stable], before)

    def test_lost_locator_or_display_receipt_reopens_without_copy_or_writer(self):
        self.commit()
        self.close()
        for target, component in ((self.locator, "locator"), (self.display_path, "display_assets")):
            with self.subTest(target=target):
                old = target.read_bytes()
                target.rename(target.with_suffix(".missing"))
                selected = self.plan()
                self.assertEqual(selected[1]["packages"][0]["pending_component"], component)
                with (patch.object(backlog, "apply_nightly") as writer,
                      patch.object(backlog, "_ensure_support_refresh") as support,
                      patch.object(display_assets, "utc_now", return_value="2031-01-01T00:00:00Z"),
                      patch.object(publication, "verify_native_readback") as readback,
                      patch.object(archive, "_stage_and_finalize_package") as copy,
                      patch.object(archive, "_cleanup_local_package") as cleanup):
                    result = self.apply(*selected)
                    self.assertEqual(result["status"], "COMPLETE", result["day_results"])
                    for invocation in (writer, support, copy, cleanup, readback):
                        invocation.assert_not_called()
                self.assertEqual(target.read_bytes(), old)

    def test_missing_archived_bytes_remain_post_apply_debt(self):
        self.commit()
        row, = self.close()["package_results"]
        original = Path(row["archive_root"]) / row["archive_relative_path"] / "conversation.json"
        original.rename(original.with_suffix(".offline"))
        path, plan = self.plan()
        debt, = plan["packages"]
        self.assertEqual((debt["status"], debt["pending_component"]), ("archive_pending", "archive"))
        with patch.object(backlog, "apply_nightly") as writer:
            self.assertEqual(self.apply(path, plan)["status"], "PARTIAL")
            writer.assert_not_called()
        self.assertFalse(Path(self.package["package_path"]).exists())

    def test_historical_sealed_archive_replays_without_rewriting_receipts(self):
        self.commit()
        cleanup, = self.close()["cleanup_results"]
        intent, receipt = load_json(self.intent), load_json(self.archive_path)
        for key in ("archive_root", "writer_receipt_path", "package_bindings", "display_receipts"):
            intent.pop(key)
        atomic_write_json(self.intent, intent)
        receipt["archive_intent_sha256"] = file_sha256(self.intent)
        for key in ("writer_receipt_path", "writer_receipt_sha256"):
            receipt["package_results"][0].pop(key)
        receipt["receipt_id"] = "EN-ARCHIVE-" + object_sha256(
            {k: v for k, v in receipt.items() if k != "receipt_id"})[:16].upper()
        atomic_write_json(self.archive_path, receipt)
        paths = [self.intent, self.archive_path]
        for kind, path in (("intent", self.state / "cleanup-intents" / DAY / f"{self.pid}.json"),
                           ("pointer", Path(cleanup["pointer_path"])),
                           ("receipt", Path(cleanup["cleanup_receipt_path"]))):
            row = load_json(path)
            row.pop("writer_receipt_path")
            row.pop("writer_receipt_sha256")
            if kind == "intent":
                row["archive_receipt_sha256"] = file_sha256(self.archive_path)
            else:
                row.pop("archive_receipt_sha256")
                row.pop("locator_sha256")
            if kind == "receipt":
                row.pop("archive_relative_path")
            atomic_write_json(path, row)
            paths.append(path)
        before = [(p.stat().st_ino, p.read_bytes()) for p in paths]
        self.assertEqual(self.close()["status"], "COMPLETE")
        self.assertEqual(self.plan(persist=False)[1]["status"], "NOOP")
        self.assertEqual(before, [(p.stat().st_ino, p.read_bytes()) for p in paths])

    def test_native_recovery_does_not_reenter_verified_archive_or_support(self):
        self.commit()
        with patch.object(publication, "verify_native_readback", side_effect=OSError("interrupted")):
            result = self.close()
        self.assertEqual(result["local_quality"]["pending_component"], "native_readback")
        plan = self.plan()
        self.assertEqual(plan[1]["packages"][0]["pending_component"], "native_readback")
        with (patch.object(backlog, "_ensure_support_refresh") as support,
              patch.object(backlog, "archive_committed_batch") as copy,
              patch.object(backlog, "apply_nightly") as writer):
            result = self.apply(*plan)
        self.assertEqual(result["status"], "COMPLETE", result["day_results"])
        for invocation in (writer, support, copy):
            invocation.assert_not_called()

    def test_only_a_new_plan_with_a_changed_bound_supplement_reopens_needs_user(self):
        old_path, old = self.plan()
        self.apply(old_path, old, archive=False, actions_provider=self.fx._actions_provider({self.pid}))

        def supplement(name, digest, text):
            return create_conversation_package(self.state, {
                "idempotency_key": name, "segment_key": name, "thread_ref": name,
                "occurred_at": DAY + "T10:00:00+08:00",
                "source": dict(source_id="RAW-fixture", source_hash="a" * 64, source_kind="article",
                               answer_exposure="answer_free", sentence_id="S01", source_sentence="Source sentence fixture.",
                               prior_package_ids=[self.pid], prior_package_sha256s={self.pid: digest}),
                "conversation": [dict(role="user", content=text)]})[1]

        def state(*ids):
            _, plan = self.plan(package_ids=list(ids), persist=False)
            return next(row["status"] for row in plan["packages"] if row["package_id"] == self.pid)

        self.assertEqual(state(self.pid), "needs_user")
        wrong = supplement("wrong", "e" * 64, "Added context.")
        self.assertEqual(state(self.pid, wrong["package_id"]), "needs_user")
        repeated = supplement("copied", self.package["package_sha256"], "user fixture")
        self.assertEqual(state(self.pid, repeated["package_id"]), "needs_user")
        fresh = supplement("new", self.package["package_sha256"], "I choose the later version.")
        self.assertEqual(state(self.pid), "needs_user")
        self.assertFalse(self.apply(old_path, old, archive=False)["day_results"][0]["would_freeze"])
        ids = sorted([self.pid, fresh["package_id"]])
        new_path, new = self.plan(package_ids=ids)
        self.assertEqual(next(row for row in new["packages"] if row["package_id"] == self.pid)["status"], "pending")
        self.assertEqual(backlog.execute_backlog_plan(self.state, self.repo, plan_path=new_path)
                         ["day_results"][0]["would_freeze"], ids)
        # No action for the reconsidered original may silently ignore the new evidence.
        rejected = self.apply(new_path, new, archive=False, actions_provider=self.fx._actions_provider(set()))
        self.assertFalse(rejected["apply_invocations"])
        self.assertTrue(rejected["day_results"][0]["errors"])

        def bound_actions(*args):
            path = self.fx._actions_provider(set())(*args)
            actions = load_json(path)
            first, second = actions["actions"]
            first["evidence_refs"].extend(second["evidence_refs"])
            atomic_write_json(path, {**actions, "actions": [first]})
            return path

        accepted = self.apply(new_path, new, archive=False, actions_provider=bound_actions)
        self.assertFalse(accepted["day_results"][0]["errors"])
        self.assertEqual(len(accepted["apply_invocations"]), 1)
        self.assertEqual({r["package_id"] for r in accepted["global_gate"]["archive_pending"]}, set(ids))
        self.assertFalse(self.apply(new_path, new, archive=False)["apply_invocations"])

    def test_unresolved_batch_needs_evidence_but_one_scoped_event_retains_the_rest(self):
        for disposition in ("failed", "incomplete"):
            with self.subTest(disposition=disposition), patch.object(
                    backlog, "_trusted_closeouts_for_package", return_value=[{"disposition": disposition}]):
                self.assertEqual(self.plan(persist=False)[1]["packages"][0]["status"], "needs_user")
        receipt = {"authorization": {"learning_event_scope": {"package_id": self.pid}},
                   "action_results": [{"result": "applied", "action_type": "learning_event_append",
                                       "resolved_evidence": [{"package_id": self.pid}]}],
                   "package_dispositions": {self.pid: "incomplete"}}
        self.assertEqual(archive._terminal_outcomes_from_writer(receipt, [self.pid]),
                         ({self.pid: "incomplete"}, {self.pid: ["incomplete"]}))
        with patch.object(backlog, "_trusted_closeouts_for_package",
                          return_value=[{"disposition": "incomplete", "event_only": True}]):
            self.assertEqual(self.plan(persist=False)[1]["packages"][0]["status"], "pending")

    def test_one_cross_package_action_keeps_both_source_refs_and_both_support_records(self):
        second = self.fx._package("other", DAY)
        ids = [self.pid, second["package_id"]]
        _, plan = self.plan(local_authoring=True)
        mp, manifest = freeze_nightly(self.state, self.repo, study_date=DAY, package_ids=set(ids),
                                      local_review_id=plan["local_review_id"])

        def author():
            return local_review.author_local_day(self.state, mp, "synthetic", repo=self.repo)

        directory = Path(author()["decisions_dir"])
        path = self.fx._actions_provider(set())(DAY, mp, manifest)
        actions = load_json(path)["actions"]
        support = load_json(path.with_name(f"{manifest['batch_id']}.support.json"))["records"]
        shared = {**actions[0], "evidence_refs": [action["evidence_refs"][0] for action in actions]}
        for index, record in enumerate(support):
            item = dict(package_id=record["package_id"], package_sha256=record["package_sha256"],
                        batch_manifest_sha256=file_sha256(mp), actions=[shared] if index == 0 else [],
                        unresolved=[], support_record=record)
            atomic_write_json(directory / f"{record['package_id']}.json", item)
        result = author()
        self.assertEqual(load_json(Path(result["actions_path"]))["actions"], [shared])
        self.assertEqual(load_json(Path(result["support_path"]))["records"], support)
        duplicate = directory / f"{support[-1]['package_id']}.json"
        atomic_write_json(duplicate, {**load_json(duplicate), "actions": [{**shared, "action_id": "other-id"}]})
        self.assertEqual(load_json(Path(author()["actions_path"]))["actions"], [shared])
        atomic_write_json(duplicate, {**load_json(duplicate), "actions": [{**shared, "item": "different"}]})
        with self.assertRaises(ValidationError):
            author()
        primary = directory / f"{support[0]['package_id']}.json"
        atomic_write_json(primary, {**load_json(primary), "actions": [actions[0]]})
        atomic_write_json(duplicate, {**load_json(duplicate), "actions": []})
        with self.assertRaises(ValidationError):
            author()


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.repo / "intake"
        self.rid = "EN-RECEIPT-" + "F" * 16
        self.receipt = dict(receipt_id=self.rid, mode="apply", status="APPLIED",
                            local_quality_policy=publication.LOCAL_QUALITY_POLICY)
        self.writer = self.state / "receipts/nightly" / DAY / f"{self.rid}.json"
        atomic_write_json(self.writer, self.receipt)
        self.local = self.state / "receipts/local-quality" / f"{self.rid}.json"
        self.publish = Mock(return_value={"status": "PUBLISHED", "publication_target": "local"})

    def close(self, **options):
        return publication.complete_formal_closeout(self.repo, self.state, self.receipt,
                                                     runner=self.publish, **options)

    def test_failed_native_readback_blocks_replica_and_resumes_just_that_stage(self):
        with patch.object(publication, "verify_native_readback", side_effect=OSError("offline")):
            pending = self.close()
        self.assertEqual(pending["local_quality"]["pending_component"], "native_readback")
        self.publish.assert_not_called()
        with (patch.object(publication, "invalidate_after_formal", side_effect=AssertionError("context replayed")),
              patch("english_pipeline.memory_lifecycle.mark_formal_memory_pending",
                    side_effect=AssertionError("memory replayed"))):
            ready = self.close(retry_publication=True)
        self.assertEqual(ready["local_quality"], load_json(self.local))
        self.assertEqual(ready["status"], "PUBLISHED")
        self.publish.assert_called_once()

    def test_failed_quality_write_reuses_verified_bytes_only_while_generation_matches(self):
        def interrupt(path, value):
            if path == self.local:
                raise OSError("synthetic receipt interruption")
            atomic_write_json(path, value)

        with patch.object(publication, "atomic_write_json", side_effect=interrupt):
            pending = self.close()
        self.assertEqual(pending["local_quality"]["pending_component"], "quality_receipt")
        self.publish.assert_not_called()
        self.assertEqual(publication.local_quality_pending(self.state, self.writer), "quality_receipt")
        with (patch.object(publication, "verify_native_readback", side_effect=AssertionError("native replayed")),
              patch("english_pipeline.reading_followups.readback", side_effect=AssertionError("followup replayed"))):
            ready = self.close()
        self.assertEqual(ready["local_quality"], load_json(self.local))
        self.assertEqual(ready["status"], "PUBLISHED")
        self.assertIsNone(publication.local_quality_pending(self.state, self.writer))
        self.publish.assert_called_once()
        self.publish.reset_mock()
        self.local.rename(self.local.with_suffix(".saved"))
        atomic_write_json(self.state / "personal-summary/current.json", {"routes": {}})
        with patch.object(publication, "verify_native_readback", side_effect=OSError("new generation unavailable")):
            changed = self.close(retry_publication=True)
        self.assertEqual(changed["local_quality"]["pending_component"], "native_readback")
        self.publish.assert_not_called()

    def test_unverified_receipt_bytes_never_reach_the_publisher(self):
        def drift(path, value):
            atomic_write_json(path, {} if path == self.local else value)

        with patch.object(publication, "atomic_write_json", side_effect=drift):
            pending = self.close()
        self.assertEqual(pending["local_quality"]["pending_component"], "quality_receipt")
        self.assertEqual(pending["snapshot_status"], "BLOCKED_LOCAL_QUALITY")
        self.publish.assert_not_called()

    def test_replica_retry_and_reading_followup_skip_verified_native_work(self):
        with patch("english_pipeline.reading_followups.readback", side_effect=ValidationError("not ready")):
            pending = self.close()
        self.assertEqual(pending["local_quality"]["pending_component"], "reading_followups")
        self.publish.assert_not_called()
        self.publish.side_effect = [OSError("fixture replica unavailable"), {"status": "PUBLISHED"}]
        with patch.object(publication, "verify_native_readback", side_effect=AssertionError("replayed")):
            first = self.close()
            self.assertEqual(first["status"], "local_applied_snapshot_pending")
            original = self.local.stat().st_ino, self.local.read_bytes()
            self.assertEqual(self.close(retry_publication=True)["status"], "PUBLISHED")
            self.assertEqual(original, (self.local.stat().st_ino, self.local.read_bytes()))

    def test_independent_raw_materials_expose_source_gaps_and_bound_origins(self):
        web = self.repo / "raw/web/example.md"
        subtitle = self.repo / "raw/video/lecture.srt"
        for path in (web, subtitle):
            path.parent.mkdir(parents=True)
            path.write_text("Synthetic example.\n")

        def describe():
            result = publication.build_source_descriptors(self.repo)
            return ({p["relative_path"]: p for p in result["files"]},
                    {gap["relative_path"] for gap in result["gaps"] if gap["code"] == "source_provenance_missing"})

        files, gaps = describe()
        self.assertEqual(gaps, {"raw/web/example.md", "raw/video/lecture.srt"})
        self.assertEqual(files["raw/video/lecture.srt"]["role"], "raw_subtitle")
        self.assertEqual(files["raw/web/example.md"]["role"], "raw_web_source")
        web.write_text("---\nsource_url: https://example.org/lesson\n---\nSynthetic.\n")
        metadata = self.repo / "wiki/video/lecture.md"
        metadata.parent.mkdir(parents=True)
        metadata.write_text("---\nsource_id: RAW-VIDEO-20260825-001\nraw_path: raw/video/lecture.srt\n"
                            f"source_hash: {file_sha256(subtitle)}\n---\n")
        files, gaps = describe()
        self.assertFalse(gaps)
        self.assertEqual(files["raw/video/lecture.srt"]["provenance"]["relative_path"], "wiki/video/lecture.md")
        self.assertEqual(files["raw/web/example.md"]["provenance"]["relative_path"], "raw/web/example.md")
        subtitle.write_text("Changed material.\n")
        self.assertEqual(describe()[1], {"raw/video/lecture.srt"})
