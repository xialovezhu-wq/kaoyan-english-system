"""Exercise published intake boundaries with synthetic packages and a fixture volume."""
from contextlib import redirect_stderr
from copy import deepcopy
from io import StringIO
import os
from pathlib import Path
import socket
import unittest
from unittest.mock import patch

from english_pipeline import backlog, cli, sentence_support, writer
from english_pipeline.archive import archive_committed_batch
from english_pipeline.errors import AuthorizationError, ValidationError
from english_pipeline.nightly import freeze_nightly
from english_pipeline.packages import create_conversation_package
from english_pipeline.util import atomic_write_json, file_sha256, load_json, object_sha256
from tests.english_pipeline import test_backlog_gate as fixtures
from tests.english_pipeline.cold_fixture import install_cold_fixture


SCHEMAS = Path(cli.__file__).resolve().parents[1] / "schema" / "english_pipeline"
DAY = "2025-06-10"
BUCKETS = ("completed", "already_consumed", "needs_user", "failed", "archive_pending")


def isolated_fixture(case, fixture):
    case.addCleanup(fixture.doCleanups)
    fixture.setUp()
    case.addCleanup(fixture.tearDown)
    case.enterContext(patch.dict(os.environ, {"HOME": str(fixture.root)}, clear=True))
    for owner, name in ((socket.socket, "connect"), (socket, "getaddrinfo")):
        case.enterContext(patch.object(owner, name, side_effect=AssertionError("offline fixture")))
    return fixture


class InstructionContracts(unittest.TestCase):
    def setUp(self):
        self.fx = isolated_fixture(self, fixtures.BacklogGateTests())
        install_cold_fixture(self, self.fx.root)
        self.state, self.repo = self.fx.state, self.fx.repo
        self.volume = self.fx._volume_contract()
        self.parser = cli.build_parser()

    def invoke(self, command, *args):
        return cli.run(self.parser.parse_args([
            command, "--repo-root", str(self.repo), "--state-dir", str(self.state), *map(str, args)
        ]))

    def check_envelope(self, name, document):
        """Check actual root fields, discriminator and constrained scalar values."""
        schema = load_json(SCHEMAS / f"{name}.schema.json")
        props = schema["properties"]
        self.assertEqual(document["schema_version"], props["schema_version"]["const"], name)
        self.assertFalse(set(schema["required"]) - document.keys(), name)
        if schema.get("additionalProperties") is False:
            self.assertEqual(set(document) - props.keys(), set(), name)
        for field in props.keys() & document.keys():
            rule = props[field]
            if "enum" in rule:
                self.assertIn(document[field], rule["enum"], (name, field))
            if "const" in rule:
                self.assertIs(type(document[field]), type(rule["const"]), (name, field))
                self.assertEqual(document[field], rule["const"], (name, field))
        return schema

    def check_gate(self, plan, execution, status, **expected):
        gate = execution["global_gate"]
        schema = self.check_envelope("backlog-global-gate-v1", gate)
        self.assertTrue(set(BUCKETS) <= set(schema["required"]))
        self.assertEqual((execution["status"], gate["status"]), (status, status))
        for key in ("plan_id", "plan_canonical_sha256", "legacy_reachability_audit"):
            self.assertEqual(execution[key], plan[key])
            self.assertEqual(gate[key], plan[key])
        self.assertEqual(gate["gate_sha256"], object_sha256({
            key: value for key, value in gate.items() if key != "gate_sha256"
        }))
        actual = []
        for bucket in BUCKETS:
            ids = [row["package_id"] for row in gate[bucket]]
            self.assertCountEqual(ids, expected.get(bucket, []), bucket)
            actual.extend(ids)
        self.assertCountEqual(actual, [row["package_id"] for row in plan["packages"]])
        self.assertEqual(len(actual), len(set(actual)))

    def test_independent_capture_and_local_freeze_bind_only_the_selected_unit(self):
        request = {
            "capture_mode": "independent_unit", "occurred_at": f"{DAY}T09:00:00+08:00",
            "idempotency_key": "unit-one", "segment_key": "unit-one", "thread_ref": "thread:one",
            "source": {"source_id": "RAW-one", "source_hash": "a" * 64, "sentence_id": "S01",
                       "source_kind": "article", "answer_exposure": "answer_free",
                       "source_sentence": "A source sentence."},
            "conversation": [{"role": "user", "content": "Original observation."},
                             {"role": "assistant", "content": "A later hint."}],
        }
        root, first = create_conversation_package(self.state, request)
        again, replay = create_conversation_package(self.state, request)
        for receipt in (first, replay):
            self.check_envelope("package-receipt-v3", receipt)
            self.assertEqual(receipt["formal_write_count"], 0)
            self.assertEqual(receipt["segment_gate_status"], "ready")
        self.assertEqual((first["status"], replay["status"]), ("created", "idempotent_noop"))
        self.assertEqual((again, replay["package_sha256"]), (root, first["package_sha256"]))
        messages = load_json(root / "conversation.json")["messages"]
        self.assertEqual([{k: m[k] for k in ("role", "content")} for m in messages], request["conversation"])
        self.assertFalse((self.state / "segment-frontier").exists())

        self.fx._package("excluded", DAY)
        pid = first["package_id"]
        select = ("--cutoff-date", DAY, "--package-id", pid)
        before = self.fx._state_tree_hash()
        preview = self.invoke("plan-local-intake", *select, "--no-persist")
        self.assertIsNone(preview["plan_path"])
        self.assertEqual(self.fx._state_tree_hash(), before)
        plan = self.invoke("plan-local-intake", *select)
        self.assertEqual(plan["status"], "READY")
        for key in ("plan_id", "plan_canonical_sha256", "local_review_id"):
            self.assertEqual(preview[key], plan[key])
        self.assertEqual(plan["selection"]["mode"], "package_subset")
        self.assertEqual([row["package_id"] for row in plan["packages"]], [pid])
        freeze = self.invoke("freeze-nightly", "--date", DAY, "--package-id", pid,
                             "--local-review-id", plan["local_review_id"])
        manifest = load_json(Path(freeze["manifest"]))
        for name, result in (("freeze-receipt-v1", freeze), ("nightly-manifest-v3", manifest)):
            with self.subTest(schema=name):
                self.check_envelope(name, result)
                self.assertEqual(result["local_review_id"], plan["local_review_id"])
                self.assertEqual(result["package_ids"], [pid])
                self.assertEqual(result["package_sha256s"], [first["package_sha256"]])
        self.assertIs(manifest["authorization"]["authorized"], False)
        self.assertEqual(manifest["sentence_support_history_scope"]["mode"], "package_subset")
        self.assertEqual(set(manifest["required_postformal_closures"]),
                         {"sentence_support", "display_assets", "archive", "locator", "cleanup"})

    def test_empty_plan_keeps_retired_legacy_evidence_out_of_every_gate_bucket(self):
        event = "EVT-20250610-AAAAAAAAAAAAAAAA"
        evidence = self.fx._legacy_event(event, DAY)
        originals = [path.read_bytes() for path in evidence]
        before = self.fx._state_tree_hash()
        audit = self.invoke("audit-legacy-events", "--cutoff-date", DAY)
        self.assertEqual(audit["events"][0]["status"], "needs_user")
        preview = self.invoke("retire-legacy-events", "--event-id", event)
        self.assertEqual(before, self.fx._state_tree_hash())
        self.invoke("retire-legacy-events", "--event-id", event, "--apply",
                    "--authorization", preview["retirement_id"])
        plan = self.invoke("plan-local-intake", "--cutoff-date", DAY)
        schema = self.check_envelope("backlog-plan-v1", plan)
        self.assertEqual(set(schema["properties"]["status"]["enum"]), {"READY", "NOOP"})
        self.assertEqual((plan["status"], plan["packages"], plan["daily_batches"]), ("NOOP", [], []))
        audit = plan["legacy_reachability_audit"]
        self.check_envelope("legacy-reachability-audit-v2", audit)
        self.assertIs(audit["migration_performed"], False)
        self.assertEqual(audit["counts"], {"eligible": 0, "needs_user": 0, "user_removed": 1})
        self.assertIs(audit["events"][0]["actionable"], False)
        with patch.object(backlog, "apply_nightly") as apply, patch.object(backlog, "archive_committed_batch") as archive:
            execution = self.invoke("run-backlog", "--plan", plan["plan_path"], "--apply",
                                    "--authorization", plan["plan_id"])
            apply.assert_not_called()
            archive.assert_not_called()
        self.check_gate(plan, execution, "NOOP")
        self.assertEqual(execution["support_refresh_status"], "NOOP_NO_PACKAGES")
        self.assertEqual(execution["apply_invocations"], [])
        self.assertFalse((self.state / "packages").exists())
        self.assertEqual([path.read_bytes() for path in evidence], originals)

    def test_backlog_preview_rejects_wrong_authority_and_changed_scope_without_writes(self):
        pid = self.fx._package("preview", DAY)["package_id"]
        plan = self.invoke("plan-local-intake", "--cutoff-date", DAY)
        path = Path(plan["plan_path"])
        self.check_envelope("backlog-plan-v1", load_json(path))
        before = self.fx._state_tree_hash()
        preview = self.invoke("run-backlog", "--plan", path, "--authorization", plan["plan_id"])
        self.assertEqual(preview["mode"], "dry_run")
        self.assertEqual(preview["day_results"][0]["would_freeze"], [pid])
        self.assertEqual(preview["day_results"][0]["would_resume"], [])
        for flags in ([], ["--authorization", plan["local_review_id"]]):
            with self.subTest(flags=flags), self.assertRaises(ValidationError):
                self.invoke("run-backlog", "--plan", path, "--apply", *flags)
        self.assertEqual(before, self.fx._state_tree_hash())
        altered = self.fx.root / "altered.json"
        atomic_write_json(altered, {**load_json(path), "cutoff_date": "2025-06-11"})
        with self.assertRaises(ValidationError):
            self.invoke("run-backlog", "--plan", altered, "--apply", "--authorization", plan["plan_id"])
        self.assertEqual(before, self.fx._state_tree_hash())

    def frozen_inputs(self):
        package = self.fx._package("written", DAY)
        path, manifest = freeze_nightly(self.state, self.repo, study_date=DAY)
        actions = self.fx._actions_provider(set())(DAY, path, manifest)
        support = actions.with_name(manifest["batch_id"] + ".support.json")
        return package, path, actions, support

    def test_writer_and_support_require_the_same_frozen_evidence(self):
        package, path, actions, support = self.frozen_inputs()
        manifest, draft, proposal = map(load_json, (path, actions, support))
        action_schema = self.check_envelope("sol-actions-v2", draft)
        proposal_schema = self.check_envelope("sentence-support-proposal-v1", proposal)
        for schema in (action_schema, proposal_schema):
            evidence = schema["$defs"]["evidenceRef"]
            self.assertEqual(set(evidence["required"]), {"package_id", "package_sha256", "pointer", "kind"})
            self.assertIs(evidence["additionalProperties"], False)
        dry_path, dry = writer.apply_nightly(self.state, self.repo, manifest_path=path, actions_path=actions)
        resolved, = dry["action_results"][0]["resolved_evidence"]
        message = load_json(Path(package["package_path"]) / "conversation.json")["messages"][0]
        self.assertEqual(resolved["resolved_node_sha256"], object_sha256(message))
        self.assertEqual((resolved["resolved_type"], resolved["resolved_role"]), ("conversation_message", "user"))
        preflight = dict(manifest_path=path, proposal_path=support, dry_run_receipt_path=dry_path,
                         expected_completed_ids={package["package_id"]})
        for change in ({"kind": "assistant_message"}, {"kind": "independent_correct_use"},
                       {"package_sha256": "0" * 64}, {"pointer": "conversation.json#/messages/2"},
                       {"pointer": "conversation.json#/messages/0/content"},
                       {"pointer": "source.json#/identity", "kind": "source_text"}):
            with self.subTest(change=change):
                invalid = deepcopy(draft)
                invalid["actions"][0]["evidence_refs"][0].update(change)
                with self.assertRaises(ValidationError):
                    writer.validate_sol_actions(invalid, manifest, file_sha256(path), repo_root=self.repo)
                invalid = deepcopy(proposal)
                invalid["records"][0]["evidence_refs"][0].update(change)
                atomic_write_json(support, invalid)
                with self.assertRaises(ValidationError):
                    sentence_support.preflight_sentence_support(self.state, **preflight)
        atomic_write_json(support, proposal)
        _, receipt = sentence_support.preflight_sentence_support(self.state, **preflight)
        self.assertEqual(receipt["status"], "PASS")
        self.assertFalse(sentence_support.current_index_path(self.state).exists())

    def test_exact_authorization_and_bound_preflight_guard_the_only_writer(self):
        package, path, actions, support = self.frozen_inputs()
        manifest, draft = load_json(path), load_json(actions)
        batch = manifest["batch_id"]
        ref = draft["actions"][0]["evidence_refs"][0]
        ref.update(kind="source_text", pointer="source.json#/identity/source_sentence")
        draft["actions"] = [{
            "action_id": "insert", "action_type": "master_bank_insert",
            "reason": "Synthetic source-backed insert", "evidence_refs": [ref],
            "row": {"id": "", "date": DAY, "type": "单词", "item": "Source", "source_article": "RAW-written",
                    "source_sentence": "Source sentence written.", "meaning": "synthetic meaning",
                    "usage": "fixture", "writing_value": "一般", "tags": "reading",
                    "review_note": "fixture", "appear_count": 1, "last_seen": DAY},
        }]
        atomic_write_json(actions, draft)
        args = ("apply-nightly", "--manifest", path, "--actions", actions)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as invalid:
            self.invoke(*args, "--dry-run", "--apply")
        self.assertEqual(invalid.exception.code, 2)
        bank = self.repo / "bank/master_bank.csv"
        original = bank.read_bytes()
        dry = self.invoke(*args, "--authorization", batch)
        self.assertEqual((dry["mode"], dry["status"], dry["formal_write_count"]), ("dry_run", "DRY_RUN_VALID", 0))
        for flags in ([], ["--authorization", package["package_id"]]):
            with self.subTest(flags=flags), self.assertRaises(AuthorizationError):
                self.invoke(*args, "--apply", *flags)
        apply = (*args, "--apply", "--authorization", batch)
        with self.assertRaises(ValidationError):
            self.invoke(*apply)
        preflight_path, preflight = sentence_support.preflight_sentence_support(
            self.state, manifest_path=path, proposal_path=support, dry_run_receipt_path=Path(dry["receipt_path"]),
            expected_completed_ids={package["package_id"]},
        )
        self.check_envelope("sentence-support-preflight-receipt-v1", preflight)
        self.assertEqual(preflight["actions_sha256"], file_sha256(actions))
        self.assertEqual(preflight["dry_run_receipt_sha256"], file_sha256(Path(dry["receipt_path"])))
        copied = self.fx.root / "copy.json"
        copied.write_bytes(preflight_path.read_bytes())
        with self.assertRaises(ValidationError):
            self.invoke(*apply, "--support-preflight", copied)
        authorized = (*apply, "--support-preflight", preflight_path)
        sealed = self.state / preflight["proposal_path"]
        original_proposal = sealed.read_bytes()
        sealed.write_bytes(original_proposal + b" ")
        with self.assertRaises(ValidationError):
            self.invoke(*authorized)
        sealed.write_bytes(original_proposal)
        self.assertEqual(bank.read_bytes(), original)
        self.assertFalse(list(self.state.glob("nightly/*/*/transactions/*/transaction.json")))

        receipt = self.invoke(*authorized)
        writer_path = Path(receipt["receipt_path"])
        self.check_envelope("apply-receipt-v1", load_json(writer_path))
        self.assertEqual((receipt["status"], receipt["formal_write_count"]), ("APPLIED", 1))
        self.assertEqual(receipt["authorization"]["batch_id"], batch)
        self.assertEqual(receipt["support_preflight_receipt_sha256"], file_sha256(preflight_path))
        self.assertEqual(receipt["support_proposal_sha256"], file_sha256(sealed))
        self.assertNotEqual(bank.read_bytes(), original)
        committed = bank.read_bytes()
        self.assertEqual(self.invoke(*authorized)["receipt_id"], receipt["receipt_id"])
        kwargs = dict(manifest_path=path, writer_receipt_path=writer_path, proposal_path=sealed)
        with (patch.object(writer, "apply_nightly", side_effect=AssertionError("unexpected writer")) as apply,
              patch.object(backlog, "apply_nightly", apply), patch.object(cli, "apply_nightly", apply)):
            refreshed = sentence_support.refresh_sentence_support(self.state, self.repo, **kwargs)
            self.assertEqual(sentence_support.refresh_sentence_support(self.state, self.repo, **kwargs), refreshed)
            apply.assert_not_called()
        _, refresh = refreshed
        self.assertEqual(refresh["formal_write_count"], 0)
        self.assertEqual(bank.read_bytes(), committed)
        self.assertEqual(refresh["writer_receipt_sha256"], file_sha256(writer_path))
        self.assertEqual(refresh["history_complete_through"], DAY)
        closure, = refresh["package_closures"]
        assigned = receipt["action_results"][0]["assigned_id"]
        self.assertEqual(closure["resolved_formal_ids"], [assigned])
        record = load_json(self.state / closure["record_path"])
        self.assertEqual(record["formal_refs"], {
            "vocabulary": [assigned], "sentence_patterns": [], "mastery": [], "review": [],
        })
        self.assertNotIn("formal_content", record)
        self.assertNotIn("formal_row_sha256", record)

    def test_historical_manifest_can_be_read_but_cannot_start_a_new_apply(self):
        _, path, actions, _ = self.frozen_inputs()
        legacy = load_json(path)
        for key in ("required_postformal_closures", "postformal_contract_version", "sentence_support_history_scope"):
            del legacy[key]
        legacy["schema_version"] = "english_nightly_manifest_v2"
        self.check_envelope("nightly-manifest-v2", legacy)
        self.assertFalse(sentence_support.sentence_support_required(legacy))
        old_path = self.fx.root / "historical.json"
        atomic_write_json(old_path, legacy)
        atomic_write_json(actions, {**load_json(actions), "batch_manifest_sha256": file_sha256(old_path)})
        args = ("apply-nightly", "--manifest", old_path, "--actions", actions)
        self.assertEqual(self.invoke(*args, "--dry-run")["mode"], "dry_run")
        before = self.fx._state_tree_hash()
        with self.assertRaises(ValidationError):
            self.invoke(*args, "--apply", "--authorization", legacy["batch_id"])
        self.assertEqual(self.fx._state_tree_hash(), before)

    def test_standalone_asset_publication_only_uses_completed_packages(self):
        done, held = self.fx._package("done", DAY), self.fx._package("held", DAY)
        def promote(row):
            return self.invoke("publish-display-assets", "--package-root", row["package_path"])

        initial = self.fx._state_tree_hash()
        with self.assertRaisesRegex(ValidationError, "completed"):
            promote(done)
        self.assertEqual(self.fx._state_tree_hash(), initial)
        path, plan = backlog.build_backlog_plan(self.state, self.repo, cutoff_date=DAY)
        backlog.execute_backlog_plan(
            self.state, self.repo, plan_path=path, apply=True, authorization=plan["plan_id"],
            archive=False, archive_contract=self.volume,
            actions_provider=self.fx._actions_provider({held["package_id"]}),
        )
        before = self.fx._state_tree_hash()
        with self.assertRaisesRegex(ValidationError, "completed"):
            promote(held)
        self.assertEqual(self.fx._state_tree_hash(), before)
        displayed = promote(done)
        self.assertEqual(displayed["package_id"], done["package_id"])
        self.assertEqual(displayed["formal_write_count"], 0)
        self.assertEqual(promote(done), displayed)

    def test_partial_recovery_reuses_writer_and_requires_archive_proof(self):
        broken = self.fx._package("broken", "2025-06-09")
        (Path(broken["package_path"]) / "conversation.json").write_bytes(b"{}")
        done, held = self.fx._package("done", DAY), self.fx._package("held", DAY)
        pid = done["package_id"]
        residual = {"needs_user": [held["package_id"]], "failed": [broken["package_id"]]}
        path, plan = backlog.build_backlog_plan(self.state, self.repo, cutoff_date=DAY)

        def execute(**options):
            return backlog.execute_backlog_plan(
                self.state, self.repo, plan_path=path, apply=True, authorization=plan["plan_id"],
                archive_contract=self.volume, **options,
            )

        with patch.object(backlog, "refresh_sentence_support", side_effect=OSError("interrupted")):
            pending = execute(actions_provider=self.fx._actions_provider({held["package_id"]}))
        self.check_gate(plan, pending, "PARTIAL", archive_pending=[pid], **residual)
        self.assertEqual(pending["global_gate"]["archive_pending"][0]["pending_component"], "support_refresh")
        day = pending["day_results"][-1]
        self.assertEqual(day["support_status"], "FORMAL_COMMITTED_SUPPORT_PENDING")
        writer_path = Path(day["writer_receipt_path"])
        committed = load_json(writer_path)
        self.assertEqual(pending["apply_invocations"], [committed["receipt_id"]])
        self.assertEqual(committed["package_dispositions"], {pid: "completed", held["package_id"]: "needs_user"})
        with self.assertRaises(ValidationError):
            archive_committed_batch(self.state, self.repo, manifest_path=Path(day["manifest_path"]),
                                    writer_receipt_path=writer_path, contract=self.volume)
        self.assertTrue(Path(done["package_path"]).is_dir())
        self.assertFalse((self.state / "archive-pointers").exists())
        with patch.object(backlog, "apply_nightly", side_effect=AssertionError("unexpected second writer")) as apply:
            resumed = execute(archive=False)
            self.check_gate(plan, resumed, "PARTIAL", archive_pending=[pid], **residual)
            self.assertTrue(Path(done["package_path"]).exists())
            self.check_gate(plan, execute(), "PARTIAL", completed=[pid], **residual)
            self.check_gate(plan, execute(), "PARTIAL", already_consumed=[pid], **residual)
            apply.assert_not_called()

        refresh_path = Path(resumed["day_results"][-1]["support_refresh_receipt_path"])
        refresh = load_json(refresh_path)
        self.check_envelope("sentence-support-refresh-receipt-v1", refresh)
        self.assertEqual(refresh["completed_package_ids"], [pid])
        self.assertEqual(refresh["excluded_package_ids"], [held["package_id"]])
        self.assertIsNone(refresh["history_complete_through"])
        self.assertEqual(refresh["history_coverage_status"], "needs_user_excluded")
        self.assertEqual(refresh["writer_receipt_sha256"], file_sha256(writer_path))
        index = sentence_support.current_index_path(self.state)
        self.check_envelope("sentence-support-index-v1", load_json(index))
        self.assertEqual(file_sha256(index), refresh["index_snapshot_sha256"])
        closure, = refresh["package_closures"]
        record_path = self.state / closure["record_path"]
        self.check_envelope("sentence-support-record-v1", load_json(record_path))
        self.assertEqual(file_sha256(record_path), closure["record_sha256"])
        self.assertFalse(Path(done["package_path"]).exists())
        self.assertTrue(Path(held["package_path"]).is_dir())
        for name, folder in (("archive-pointer-v1", "archive-pointers"),
                             ("archive-cleanup-intent-v1", "cleanup-intents"),
                             ("archive-cleanup-receipt-v1", "receipts/archive-cleanup")):
            with self.subTest(schema=name):
                receipt = load_json(self.state / folder / DAY / f"{pid}.json")
                self.check_envelope(name, receipt)
                self.assertEqual(receipt["package_sha256"], done["package_sha256"])
                self.assertEqual(receipt["support_refresh_receipt_sha256"], file_sha256(refresh_path))
                self.assertEqual(receipt["index_snapshot_sha256"], file_sha256(index))
                self.assertEqual(receipt["record_sha256"], file_sha256(record_path))

        pointer = load_json(self.state / "archive-pointers" / DAY / f"{pid}.json")
        locator = Path(pointer["archive_locator_path"])
        archive = load_json(Path(pointer["archive_receipt_path"]))
        row, = archive["package_results"]
        self.assertEqual(row["locator_sha256"], file_sha256(locator))
        self.assertEqual(set(row["retrieval_keys"]), {DAY, pid, "RAW-done", "S01"})
        locator.unlink()
        preview = backlog.execute_backlog_plan(self.state, self.repo, plan_path=path)
        self.check_gate(plan, preview, "PARTIAL", archive_pending=[pid], **residual)
        self.assertEqual(preview["day_results"][-1]["would_resume"], [pid])

    def test_sentence_query_withholds_history_when_source_or_record_changes(self):
        package = self.fx._package("included", DAY)
        self.fx._package("excluded", DAY)
        path, plan = backlog.build_backlog_plan(self.state, self.repo, cutoff_date=DAY,
                                                package_ids=[package["package_id"]])
        result = backlog.execute_backlog_plan(
            self.state, self.repo, plan_path=path, apply=True, authorization=plan["plan_id"],
            actions_provider=self.fx._actions_provider(set()), archive_contract=self.volume,
        )
        self.check_gate(plan, result, "COMPLETE", completed=[package["package_id"]])
        refresh = load_json(Path(result["day_results"][0]["support_refresh_receipt_path"]))
        record_path = self.state / refresh["package_closures"][0]["record_path"]
        record = load_json(record_path)
        self.assertEqual(record["history_coverage_status"], "package_subset")
        self.assertIsNone(record["history_complete_through"])
        scope = dict(source_id="RAW-included", sentence_id="S01", source_hash="a" * 64,
                     sentence_sha256_value=record["source_identity"]["sentence_sha256"])
        ready = sentence_support.query_sentence_support(self.state, **scope)
        self.check_envelope("sentence-support-query-result-v1", ready)
        self.assertEqual((ready["status"], ready["history_coverage_status"]), ("ready", "partial_source_slice"))
        self.assertEqual(ready["records"][0]["record_sha256"], file_sha256(record_path))
        for field in ("source_hash", "sentence_sha256_value"):
            with self.subTest(field=field):
                stale = sentence_support.query_sentence_support(self.state, **{**scope, field: "b" * 64})
                self.assertEqual((stale["status"], stale["records"]), ("hash_mismatch", []))
        record_path.write_bytes(record_path.read_bytes() + b" ")
        before = self.fx._state_tree_hash()
        tampered = sentence_support.query_sentence_support(self.state, **scope)
        self.assertEqual((tampered["status"], tampered["records"]), ("tampered", []))
        self.assertEqual(before, self.fx._state_tree_hash())


class WebReturnAndVocabularyContracts(unittest.TestCase):
    def test_review_authorization_and_archive_control_formal_vocabulary_export(self):
        from english_pipeline.learning_state import formal_versions
        from english_pipeline.sources import resolve_article_source
        from english_pipeline.vocab_handoff import create_vocab_handoff
        from english_pipeline.web_review import approve_return, run_day
        from tests.english_pipeline.test_web_review import WebReviewTests

        fx = isolated_fixture(self, WebReviewTests())
        repo, state, volume = fx.repo, fx.state, fx.volume()
        article = "articles/demo.md"
        (repo / article).parent.mkdir()
        (repo / article).write_text("# EXAM-READING-2001-T1\n", encoding="utf-8")
        sentence = "The finding remains open to dispute."
        atomic_write_json(repo / "raw/articles/exam-reading-corpus/2001/text-1.json", {
            "schema": "exam_reading_practice_safe_v1", "visibility": "practice_safe",
            "reference_id": "EXAM-READING-2001-T1", "source_id": "RAW-DEMO",
            "article_path": article, "passage_paragraphs": [sentence], "questions": [],
        })
        source = resolve_article_source(repo, article)
        captured = create_conversation_package(state, {
            "capture_mode": "independent_unit", "occurred_at": f"{DAY}T10:00:00+08:00",
            "idempotency_key": "one", "segment_key": "one", "thread_ref": "demo",
            "source": {"source_id": source["source_id"], "source_hash": source["source_hash"],
                       "source_article": article, "sentence_id": "S01", "source_sentence": sentence,
                       "source_kind": "article", "answer_exposure": "answer_free", "review_route": "web"},
            "conversation": [{"role": "user", "content": "My initial reading."},
                             {"role": "assistant", "content": "Some context."}],
        })
        original = formal_versions(repo)
        prepared, review = fx.returned(captured, DAY)
        approved = approve_return(repo, state, review)
        self.assertEqual(prepared["return_zip_sha256"], approved["return_zip_sha256"])
        self.assertEqual(approved["daily_dates"], [DAY])
        args = (repo, state, approved["review_id"], DAY)
        dry = run_day(*args)
        self.assertEqual(dry["status"], "DRY_RUN_VALID")
        with self.assertRaises(ValidationError):
            run_day(*args, apply=True, authorization=dry["batch_id"], archive_contract=volume)
        self.assertEqual(formal_versions(repo), original)

        def export():
            return create_vocab_handoff(repo, state, source_id=source["source_id"], archive_contract=volume)

        authorized = dict(apply=True, authorization=approved["review_id"], archive_contract=volume)
        with patch("english_pipeline.archive.archive_committed_batch", side_effect=OSError("interrupted")):
            pending = run_day(*args, **authorized)
        self.assertEqual(pending["status"], "FORMAL_COMMITTED_ARCHIVE_PENDING")
        self.assertEqual(pending["support_status"], "PASS")
        with self.assertRaises(ValidationError):
            export()
        self.assertFalse((state / "vocab-handoffs").exists())
        committed = formal_versions(repo)
        with patch.object(writer, "apply_nightly", side_effect=AssertionError("unexpected second writer")):
            closed = run_day(*args, **authorized)
        self.assertEqual(closed["status"], "COMPLETE")
        self.assertEqual(closed["writer_receipt"], pending["writer_receipt"])
        handoff = load_json(Path(export()["handoff_path"]))
        completion = handoff["article_completion_receipt"]
        self.assertEqual(completion["schema_version"], "english_article_completion_receipt_v2")
        self.assertCountEqual(list(zip(completion["package_ids"], completion["package_sha256s"], strict=True)),
                              [(p["package_id"], p["package_sha256"]) for p in approved["packages"]])
        self.assertEqual(handoff["formal_context"]["formal_version"], object_sha256(committed))
        self.assertEqual(handoff["formal_write_count"], 0)
        self.assertEqual(formal_versions(repo), committed)
