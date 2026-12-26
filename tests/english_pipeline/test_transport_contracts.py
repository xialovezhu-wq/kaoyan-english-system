"""Exercise the public transport without skill installations or prose templates."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from english_pipeline.constants import MASTER_HEADER, MASTER_TYPES, STRONG_A_EVIDENCE
from english_pipeline.errors import ValidationError
from english_pipeline.formal import serialize_csv
from english_pipeline.learning_state import formal_versions
from english_pipeline.packages import create_conversation_package
from english_pipeline.transport_contracts import REFERENCE_VERSION
from english_pipeline.util import bytes_sha256, canonical_bytes, file_sha256, object_sha256
from english_pipeline.views import _classify_candidate
from english_pipeline.web_review import (bundle, bundle_parts, checked_zip, inventory,
                                          prepare_return, web_reference_files, zipped)
from scripts.build_english_web_return import build, validate_return
from tests.english_pipeline import test_web_review as fixtures

SOURCE = Path(__file__).resolve().parents[2]
ASSETS = {
    "contracts/sentence-support.schema.json": "schema/english_pipeline/sentence-support-proposal-v1.schema.json",
    "contracts/formal-fields.json": "schema/english_pipeline/web-formal-fields.json",
    "contracts/learning-event.schema.json": "schema/english_pipeline/learning-event-v1.schema.json",
    "build_return.py": "scripts/build_english_web_return.py",
}
GUIDES = {"WEB_INSTRUCTIONS.txt", "contracts/enhancement-deliverables.md", "contracts/typed-actions.md",
          "contracts/point-personal-summary.md", "contracts/abc-priority-rules.md",
          "contracts/bbdc-export-format.md", "contracts/reference-grounded-examples.md"}


class TransportContractTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.WebReviewTests("test_empty_day_does_not_create_fake_zip")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.repo, self.state, self.snapshot = self.fixture.repo, self.fixture.state, self.fixture.snapshot

    def install_transport(self):
        for path in ASSETS.values():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((SOURCE / path).read_bytes())

    def test_standalone_export_keeps_public_members_and_native_schemas(self):
        self.install_transport()
        files = web_reference_files(self.repo, self.state)
        self.assertEqual(set(files), set(ASSETS) | GUIDES)
        self.assertEqual(files, web_reference_files(self.repo, self.state))
        for member, path in ASSETS.items():
            self.assertEqual(files[member], (SOURCE / path).read_bytes())
        refs = {name: json.loads(files[name]) for name in GUIDES}
        self.assertEqual({r["reference_version"] for r in refs.values()}, {REFERENCE_VERSION})
        actions = refs["contracts/typed-actions.md"]

        def resolve(link):
            path, fragment = link.split("#/")
            obj = json.loads(files[path])
            for key in fragment.split("/"):
                obj = obj[key]
            return obj

        fields = json.loads(files["contracts/formal-fields.json"])
        self.assertEqual(resolve(actions["native"]), fields["native_action_fields"])
        self.assertEqual(resolve(actions["mastered_insert"]["row"]), fields["mastered_insert"]["row_columns"])
        self.assertEqual(resolve(actions["support"])["properties"]["record_kind"]["enum"], ["sentence", "protected_sidecar"])
        summary = refs["contracts/point-personal-summary.md"]
        self.assertEqual(summary["hint_dependence"], json.loads(files[actions["learning_event"]])["properties"]["hint_dependence"]["enum"])
        self.assertEqual(summary["followup_hints"]["independent"], ["none"])
        self.assertNotIn("none", summary["followup_hints"]["prompted"])
        permissions = refs["WEB_INSTRUCTIONS.txt"]["permissions"]
        self.assertFalse(permissions["local_approval"])
        self.assertEqual(permissions["formal_write_count"], 0)
        self.assertEqual(permissions["direct_requires"], {"allow_answer_text": True, "current_item_authorized": True})
        priority = refs["contracts/abc-priority-rules.md"]
        self.assertCountEqual(priority["A_evidence"], STRONG_A_EVIDENCE)
        for kind in MASTER_TYPES:
            candidate = {"candidate_type": kind}
            self.assertEqual(priority["default_tier"][kind], _classify_candidate(candidate, set())[0])
            for evidence in priority["A_evidence"]:
                self.assertEqual(_classify_candidate(candidate, {evidence})[0], "A")

    def test_partial_or_incompatible_transport_fails_before_freezing_a_hold(self):
        self.install_transport()
        self.fixture.capture("partial-install")
        for path in ASSETS.values():
            target = self.repo / path
            target.unlink()
            with self.subTest(missing=path), self.assertRaisesRegex(ValidationError, "missing web transport"):
                bundle(self.repo, self.state, snapshot=self.snapshot)
            target.write_bytes((SOURCE / path).read_bytes())
        target = self.repo / ASSETS["contracts/sentence-support.schema.json"]
        schema = json.loads(target.read_bytes())
        schema["properties"]["schema_version"]["const"] = "other-version"
        for data in (canonical_bytes(schema), b"unreadable"):
            target.write_bytes(data)
            with self.subTest(schema=data[:16]), self.assertRaisesRegex(ValidationError, "transport schema"):
                bundle(self.repo, self.state, snapshot=self.snapshot)
        self.assertFalse((self.state / "web-review/holds").exists())
        self.assertFalse((self.state / "web-review/bundles").exists())

    def test_valid_json_cannot_remove_protected_support_or_expand_writer_permissions(self):
        self.install_transport()
        changes = (
            ("sentence-support.schema", lambda d: d["$defs"]["record"]["properties"]["record_kind"]["enum"].remove("protected_sidecar")),
            ("formal-fields", lambda d: d["master_bank_update"]["updates_fields"].append("id")),
            ("formal-fields", lambda d: d["native_action_fields"].update(unrecognized_operation=["target"])),
            ("learning-event.schema", lambda d: d["required"].remove("user_response")),
        )
        for member, change in changes:
            target = self.repo / ASSETS[f"contracts/{member}.json"]
            original = target.read_bytes()
            schema = json.loads(original)
            change(schema)
            target.write_bytes(canonical_bytes(schema))
            with self.subTest(member=member), self.assertRaisesRegex(ValidationError, "transport schemas differ"):
                web_reference_files(self.repo, self.state)
            target.write_bytes(original)

    def test_reference_revisions_change_new_ids_without_rewriting_frozen_parts(self):
        self.install_transport()
        self.fixture.capture("part-1")
        self.fixture.capture("part-2")

        def parts():
            return bundle_parts(self.repo, self.state, snapshot=self.snapshot, max_packages=1)

        first = parts()
        self.assertEqual(first, parts())
        originals = [Path(row["zip_path"]).read_bytes() for row in first["parts"]]
        with patch("english_pipeline.transport_contracts.REFERENCE_VERSION", "fixture-revision"):
            revised = parts()
        self.assertNotEqual(first["collection_id"], revised["collection_id"])
        for before, after, original in zip(first["parts"], revised["parts"], originals):
            self.assertNotEqual(before["bundle_id"], after["bundle_id"])
            self.assertEqual(Path(before["zip_path"]).read_bytes(), original)
            manifest, files = checked_zip(Path(after["zip_path"]))
            self.assertEqual(manifest["contract_version"], "english-web-review-v1")
            self.assertEqual({json.loads(files[name])["reference_version"] for name in GUIDES}, {"fixture-revision"})
        override = self.repo / "web-projects/english/PROJECT_INSTRUCTIONS.txt"
        override.parent.mkdir(parents=True)
        override.write_bytes(b"Project-specific review.\n")
        files = web_reference_files(self.repo, self.state)
        self.assertEqual(files["WEB_INSTRUCTIONS.txt"], override.read_bytes())
        self.assertTrue(set(files) >= GUIDES)

    def test_question_support_keeps_empty_protected_fields_and_bound_original(self):
        self.install_transport()
        root, _ = create_conversation_package(self.state, {
            "idempotency_key": "question", "segment_key": "question", "thread_ref": "fixture:question",
            "occurred_at": "2026-08-27T10:00:00+08:00",
            "source": {"source_id": "SYNTHETIC", "source_hash": "c" * 64, "question_id": "Q22",
                       "source_kind": "question", "answer_exposure": "protected", "review_route": "web"},
            "conversation": [{"role": "user", "content": "Synthetic protected observation."}],
        })
        result = bundle(self.repo, self.state, snapshot=self.snapshot)
        _, files = checked_zip(Path(result["zip_path"]))
        item, = json.loads(files["advice.template.json"])["items"]
        support = item["support_record"]
        self.assertEqual(support["record_kind"], "protected_sidecar")
        self.assertEqual(support["history_episodes"], [])
        self.assertEqual(support["vocabulary_candidates"], [])
        self.assertFalse(any(support["teaching_cues"].values()))
        self.assertFalse(any(support["paragraph_context"].values()))
        self.assertEqual(support["evidence_refs"][0]["package_id"], item["package_id"])
        self.assertEqual(files[f"packages/{item['package_id']}/conversation.json"], (root / "conversation.json").read_bytes())
        references = web_reference_files(self.repo, self.state)
        self.assertEqual({key: files[key] for key in GUIDES}, {key: references[key] for key in GUIDES})
        self.assertEqual(json.loads(files["contracts/point-personal-summary.md"])["answer_bearing"], "protected")

    def delivery(self, *, context=None):
        self.install_transport()
        self.fixture.capture("delivery")
        self.fixture.capture("second")
        references = {**web_reference_files(self.repo, self.state), **context} if context else None
        result = bundle(self.repo, self.state, snapshot=self.snapshot, reference_files=references)
        study = Path(result["zip_path"])
        original, files = checked_zip(study)
        protocol = json.loads(files["WEB_INSTRUCTIONS.txt"])
        self.assertEqual(original["schema_version"], protocol["input"])
        self.assertEqual(original["contract_version"], protocol["contract_version"])
        specs = json.loads(files["contracts/enhancement-deliverables.md"])["drafts"]
        self.assertCountEqual(specs, original["required_return_files"])
        outgoing = {"advice.json": files["advice.template.json"]}
        for member, spec in specs.items():
            draft = json.loads(files[spec["template"]])
            self.assertEqual(draft["schema_version"], spec["schema_version"])
            self.assertEqual(draft[spec["array"]], [])
            for row in draft["package_coverage"]:
                row.update(status="no_change", reason="No additional observation.")
            outgoing[member] = canonical_bytes(draft)
        return study, files, outgoing

    def build_paths(self, outgoing):
        paths = {}
        for name, data in outgoing.items():
            paths[name] = self.repo / name
            paths[name].write_bytes(data)
        return paths

    def test_embedded_builder_runs_as_a_single_isolated_file(self):
        study, files, outgoing = self.delivery()
        # Run the actual outbound script with no checkout or third-party imports.
        folder = self.repo / "isolated"
        folder.mkdir()
        script = folder / json.loads(files["WEB_INSTRUCTIONS.txt"])["builder"]
        script.write_bytes(files["build_return.py"])
        paths = self.build_paths(outgoing)
        args = [sys.executable, "-I", "-S", "-B", str(script), "--input", str(study),
                "--advice", str(paths["advice.json"]), "--personal-summaries", str(paths["personal-summary-draft.json"]),
                "--vocab-draft", str(paths["vocab-export-draft.json"])]
        output = folder / "out.zip"
        env = {"HOME": str(folder), "TMPDIR": str(folder)}
        run = subprocess.run([*args, "--output", str(output)], cwd=folder, env=env, capture_output=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        manifest, saved = checked_zip(output)
        self.assertEqual(manifest["schema_version"], json.loads(files["WEB_INSTRUCTIONS.txt"])["output"])
        self.assertEqual({key: saved[key] for key in outgoing}, outgoing)
        prepared = prepare_return(self.repo, self.state, output)
        self.assertEqual(prepared["formal_write_count"], 0)
        review = json.loads(Path(prepared["review_template"]).read_bytes())
        self.assertTrue(all(row["local_decision"] == "needs_user" for row in review["items"]))
        for name, data in outgoing.items():
            self.assertEqual((Path(prepared["original_directory"]) / name).read_bytes(), data)
        self.assertEqual(object_sha256(formal_versions(self.repo)), self.snapshot["formal_version"])

        summary = paths["personal-summary-draft.json"]
        draft = json.loads(summary.read_bytes())
        del draft["records"]
        summary.write_bytes(canonical_bytes(draft))
        refused = folder / "invalid.zip"
        run = subprocess.run([*args, "--output", str(refused)], cwd=folder, env=env, capture_output=True, timeout=10)
        self.assertNotEqual(run.returncode, 0)
        self.assertFalse(refused.exists())

    def rejected_by_both(self, study, manifest, outgoing, *, state=None):
        state = state or self.state
        paths = self.build_paths(outgoing)
        refused = self.repo / "refused.zip"
        with self.assertRaises(ValueError) as external:
            build(study, paths["advice.json"], refused, personal_summaries=paths.get("personal-summary-draft.json"),
                  vocab_draft=paths.get("vocab-export-draft.json"))
        self.assertFalse(refused.exists())
        # Recompute a valid inventory so the importer must inspect the bad payload.
        handmade = self.repo / "handmade.zip"
        handmade.write_bytes(zipped({**outgoing, "manifest.json": canonical_bytes({**manifest, "files": inventory(outgoing)})}))
        with self.assertRaises(ValidationError) as local:
            prepare_return(self.repo, state, handmade)
        self.assertEqual(str(local.exception), str(external.exception))
        self.assertFalse((state / "web-review/returns").exists())

    def test_malformed_documents_fail_before_writes_on_both_sides(self):
        study, _, outgoing = self.delivery()
        paths = self.build_paths(outgoing)
        output = build(study, paths["advice.json"], self.repo / "advice.zip",
                       personal_summaries=paths["personal-summary-draft.json"], vocab_draft=paths["vocab-export-draft.json"])
        manifest, _ = checked_zip(output)
        for name, data in outgoing.items():
            for invalid in (b"null", b"[]", b"{", b"\xff", b'{"bundle_id":null,' + data[1:],
                            b'{"extra":NaN,' + data[1:], b'{"extra":1e999,' + data[1:]):
                with self.subTest(member=name, invalid=invalid[:18]):
                    self.rejected_by_both(study, manifest, {**outgoing, name: invalid})
            doc = json.loads(data)
            for key in ("schema_version", "source_commit", "bundle_id"):
                with self.subTest(member=name, invalid=key):
                    self.rejected_by_both(study, manifest, {**outgoing, name: canonical_bytes({**doc, key: "other"})})
            coverage_key = "items" if name == "advice.json" else "package_coverage"
            first, second = doc[coverage_key]
            for rows in (None, {}, [first, first], [first], [None, second], [{**first, "package_id": []}, second],
                         [{**first, "reason": None}, second], [{**first, "reason": 5}, second]):
                with self.subTest(member=name, field=coverage_key, invalid=type(rows).__name__):
                    self.rejected_by_both(study, manifest, {**outgoing, name: canonical_bytes({**doc, coverage_key: rows})})
        advice = json.loads(outgoing["advice.json"])
        first, second = advice["items"]
        for change in ({"actions": [None]}, {"actions": {}}, {"decision": []}, {"package_sha256": "0" * 64},
                       {"study_date": "2000-01-01"}, {"formal_status": "already_formal"}):
            with self.subTest(advice=change):
                bad = {**advice, "items": [{**first, **change}, second]}
                self.rejected_by_both(study, manifest, {**outgoing, "advice.json": canonical_bytes(bad)})
        for name, array in (("personal-summary-draft.json", "records"), ("vocab-export-draft.json", "items")):
            with self.subTest(missing=name):
                self.rejected_by_both(study, manifest, {k: v for k, v in outgoing.items() if k != name})
            doc = json.loads(outgoing[name])
            first, second = doc["package_coverage"]
            broken = [{key: value for key, value in doc.items() if key != array}]
            broken += [{**doc, array: value} for value in (None, {}, "[]", 0, [False])]
            broken += [{**doc, "package_ids": ids} for ids in (None, {}, [[], []], [first["package_id"]] * 2)]
            broken += [{**doc, "package_coverage": [{**first, **row}, second]}
                       for row in ({"reason": "  "}, {"reason": False}, {"status": "approved"}, {"status": {}})]
            for index, bad in enumerate(broken):
                with self.subTest(member=name, invalid=index):
                    self.rejected_by_both(study, manifest, {**outgoing, name: canonical_bytes(bad)})

    def test_malformed_required_file_declaration_cannot_downgrade_a_bundle(self):
        study, files, outgoing = self.delivery()
        original = json.loads(files["manifest.json"])
        paths = self.build_paths(outgoing)
        valid = build(study, paths["advice.json"], self.repo / "example.zip",
                      personal_summaries=paths["personal-summary-draft.json"], vocab_draft=paths["vocab-export-draft.json"])
        manifest, _ = checked_zip(valid)
        name = original["required_return_files"][0]
        for index, declaration in enumerate((None, name, {}, [None], [[]], [name, name], ["unknown.json"])):
            with self.subTest(declaration=declaration):
                # Isolated copies keep the original immutable and exercise the local hash binding.
                state = self.repo / f"invalid-state-{index}"
                broken = state / "web-review/bundles" / original["bundle_id"] / "study.zip"
                broken.parent.mkdir(parents=True)
                changed = {**original, "required_return_files": declaration}
                broken.write_bytes(zipped({**files, "manifest.json": canonical_bytes(changed)}))
                self.rejected_by_both(broken, {**manifest, "input_zip_sha256": file_sha256(broken)}, outgoing, state=state)

    def proposals(self, *, bank_item="open to dispute"):
        # The issuer and importer share this real, synthetic formal revision.
        bank_file = self.repo / "bank/master_bank.csv"
        if bank_item is not None:
            bank_row = dict.fromkeys(MASTER_HEADER, "")
            bank_row.update(id="20260820-001", date="2026-08-20", type="词组", item=bank_item,
                            source_article="source.md", source_sentence="The finding remains open to dispute.",
                            meaning="contestable", usage="open to dispute", writing_value="一般",
                            appear_count=1, last_seen="2026-08-20")
            bank_file.write_bytes(serialize_csv([bank_row], MASTER_HEADER))
        self.snapshot["formal_version"] = object_sha256(formal_versions(self.repo))
        path = "context/personal-summary/current.json"
        context = canonical_bytes({"routes": {"synthetic": "phrase:open to dispute"}})
        study, _, outgoing = self.delivery(context={path: context})
        docs = {k: json.loads(v) for k, v in outgoing.items()}
        item = docs["advice.json"]["items"][0]
        ref = item["support_record"]["evidence_refs"][0]
        source = {**ref, "kind": "source_text", "pointer": "source.json#/identity/source_sentence"}
        item.update(decision="propose", reason="Synthetic review", actions=[{
            "action_type": "skip_duplicate", "action_id": "A1", "item": "open to dispute", "target": "bank",
            "reason": "Existing sense.", "evidence_refs": [source]}])
        episode = dict(episode_id="synthetic-observation", study_date=item["study_date"], first_attempt="Still disputed.",
                       correction="No change.", later_observation="Unobserved", next_action="Check the phrase.",
                       hint_dependence="not_observed", evidence_refs=[ref], extension={"version": 2})
        history = dict(origin="input_context", path=path, sha256=bytes_sha256(context), locator="#/routes/synthetic")
        summary = dict(key="phrase:open to dispute", aliases=[], visibility="answer_free", teaching_hint="Check context.",
                       episodes=[episode], history_refs=[history])
        bank = dict(origin="study_library", path="bank/master_bank.csv", sha256=file_sha256(bank_file),
                    source_commit=self.snapshot["source_commit"], locator="row:20260820-001")
        vocab = dict(item="open to dispute", pos="phrase", article_meaning="contestable", priority="A",
                     priority_reason="Main claim", source_id=item["source_id"], source_article="source.md",
                     source_sentence=item["support_record"]["source_identity"]["source_sentence"],
                     source_translation="这个发现仍有争议。", usage="A claim can be open to dispute.",
                     review_note="Check the complement.", existing_bank_id="20260820-001", match_status="same_sense",
                     effective_status="active", export_decision="include", export_reason="Keep the source context.",
                     evidence_refs=[source], history_refs=[bank], generated_example=None,
                     example_status="pending_local_foundation", additional_context={"note": "Extension"})
        for name, field, row in (("personal-summary", "records", summary), ("vocab-export", "items", vocab)):
            doc = docs[name + "-draft.json"]
            doc[field] = [row]
            doc["package_coverage"][0].update(status="drafted", reason="Original package cited.")
        outgoing = {k: canonical_bytes(v) for k, v in docs.items()}
        paths = self.build_paths(outgoing)
        valid = build(study, paths["advice.json"], self.repo / "accepted.zip",
                      personal_summaries=paths["personal-summary-draft.json"], vocab_draft=paths["vocab-export-draft.json"])
        return study, valid, outgoing

    def test_nonempty_extensions_and_receipt_bound_existing_status(self):
        study, valid, outgoing = self.proposals()
        result = prepare_return(self.repo, self.state, valid)
        for name, payload in outgoing.items():
            self.assertEqual((Path(result["original_directory"]) / name).read_bytes(), payload)
        original, members = checked_zip(study)
        original["packages"][0]["formal_status"] = "already_formal"
        advice = json.loads(outgoing["advice.json"])
        advice["items"][0].update(formal_status="already_formal", decision="already_formal", actions=[])
        items = validate_return(original, {**outgoing, "advice.json": canonical_bytes(advice)}, original_files=members)
        self.assertEqual(items[0]["decision"], "already_formal")

    def test_vocabulary_scope_accepts_supported_tiers_and_deferrals(self):
        study, _, outgoing = self.proposals()
        original, members = checked_zip(study)
        name = "vocab-export-draft.json"
        draft = json.loads(outgoing[name])
        item, = draft["items"]
        for priority, status, decision, example in (
                ("A", "active", "include", "pending_local_foundation"),
                ("B", "reactivated", "include", "pending_local_foundation"),
                ("C", "active", "include", "not_required"),
                ("A", "mastered", "exclude", "not_required"),
                ("B", "review_excluded", "exclude", "not_required"),
                ("A", "unknown", "needs_context", "pending_local_foundation")):
            with self.subTest(priority=priority, status=status):
                row = dict(item, priority=priority, effective_status=status, export_decision=decision, example_status=example)
                if decision == "needs_context":
                    row.update(history_refs=[], source_sentence=None, existing_bank_id=None, match_status="needs_context")
                elif status in ("reactivated", "review_excluded", "mastered"):
                    with self.assertRaisesRegex(ValueError, "ledger locator"):
                        validate_return(original, {**outgoing, name: canonical_bytes({**draft, "items": [row]})},
                                        original_files=members)
                    ledger = {**item["history_refs"][0], "path": "bank/review_exclusion_ledger.jsonl",
                              "sha256": "f" * 64, "locator": "event:synthetic-" + status}
                    row["history_refs"] = [*row["history_refs"], ledger]
                data = canonical_bytes({**draft, "items": [row]})
                self.assertEqual(len(validate_return(original, {**outgoing, name: data}, original_files=members)), 2)

    def test_proposals_cannot_supply_local_authority_or_unbound_references(self):
        study, valid, outgoing = self.proposals()
        manifest, _ = checked_zip(valid)
        a, s, v = "advice.json", "personal-summary-draft.json", "vocab-export-draft.json"
        item, record = ("items", 0), ("records", 0)
        episode, action = (*record, "episodes", 0), (*item, "actions", 0)
        changes = (
            (a, (), {"reviewed_formal_version": "e" * 64}), (a, item, {"local_decision": "accepted"}),
            (a, item, {"decision": "already_formal"}), (a, action, {"action_type": "unknown"}),
            (a, action, {"action_type": "master_bank_insert", "row": {"id": "invented"}}),
            (a, action, {"approval_id": "self-assigned"}), (a, action, {"evidence_refs": []}),
            (s, record, {"history_refs": None}), (s, record, {"history_refs": [{}]}),
            (s, record, {"episodes": [{}]}), (s, record, {"visibility": "public"}),
            (s, episode, {"followup_evidence_index": 0}), (s, episode, {"study_date": "2021-01-01"}),
            (s, (*record, "history_refs", 0), {"path": "context/missing.json"}),
            (s, (*record, "history_refs", 0), {"sha256": "0" * 64}),
            (s, (*episode, "evidence_refs", 0), {"package_id": "other"}),
            (v, item, {"reviewer_model": "not-a-reviewer"}), (v, item, {"priority": "D"}),
            (v, item, {"match_status": "guess"}), (v, item, {"effective_status": "mastered"}),
            (v, item, {"export_decision": "publish"}), (v, item, {"export_reason": " "}),
            (v, item, {"example_status": "complete"}), (v, item, {"generated_example": "Synthetic."}),
            (v, item, {"history_refs": []}), (v, item, {"evidence_refs": None}), (v, item, {"source_sentence": None}),
            (v, (*item, "history_refs", 0), {"source_commit": "f" * 40}),
            (v, (*item, "history_refs", 0), {"locator": ""}), (v, (*item, "history_refs", 0), {"sha256": "bad"}),
            (v, (*item, "evidence_refs", 0), {"package_sha256": "0" * 64}),
            (v, (*item, "evidence_refs", 0), {"pointer": "conversation.json#/messages/0"}),
        )
        for name, path, change in changes:
            with self.subTest(name=name, path=path, change=change):
                doc = cursor = json.loads(outgoing[name])
                for step in path:
                    cursor = cursor[step]
                cursor.update(change)
                self.rejected_by_both(study, manifest, {**outgoing, name: canonical_bytes(doc)})

    def test_snapshot_identity_is_required_for_enhanced_packages(self):
        study, valid, outgoing = self.proposals()
        original, files = checked_zip(study)
        manifest, _ = checked_zip(valid)
        for index, mismatch in enumerate((None, "b" * 40, [])):
            with self.subTest(snapshot_id=mismatch):
                state = self.repo / f"invalid-snapshot-{index}"
                altered = state / "web-review/bundles" / original["bundle_id"] / "study.zip"
                altered.parent.mkdir(parents=True)
                snapshot = {**original["snapshot"], "snapshot_id": mismatch}
                if mismatch is None:
                    del snapshot["snapshot_id"]
                changed = canonical_bytes({**original, "snapshot": snapshot})
                altered.write_bytes(zipped({**files, "manifest.json": changed}))
                self.rejected_by_both(altered, {**manifest, "input_zip_sha256": file_sha256(altered)}, outgoing, state=state)

    def test_installing_new_contracts_does_not_reinterpret_an_advice_only_bundle(self):
        self.fixture.capture("legacy")
        result = bundle(self.repo, self.state, snapshot=self.snapshot)
        study = Path(result["zip_path"])
        original, files = checked_zip(study)
        self.assertEqual(original["required_return_files"], [])
        frozen = study.read_bytes()
        self.install_transport()
        advice = self.repo / "advice.json"
        advice.write_bytes(files["advice.template.json"])
        returned = build(study, advice, self.repo / "return.zip")
        self.assertEqual(prepare_return(self.repo, self.state, returned)["bundle_id"], result["bundle_id"])
        self.assertEqual(study.read_bytes(), frozen)
