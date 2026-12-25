from __future__ import annotations

import copy
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from english_pipeline.constants import MASTER_HEADER, MASTERED_HEADER
from english_pipeline.packages import create_conversation_package
from english_pipeline.learning_state import formal_versions, load_learning_events
from english_pipeline.util import object_sha256, file_sha256, canonical_bytes
from english_pipeline.web_review import (bundle, segment_zip, checked_zip, zipped, inventory,
    prepare_return, approve_return, prepare_day, run_day, bundle_parts)
from english_pipeline.errors import ValidationError
from english_pipeline.nightly import freeze_nightly
from english_pipeline.backlog import build_backlog_plan
from english_pipeline.archive import VolumeContract
from english_pipeline.writer import apply_nightly


class WebReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        from tests.english_pipeline.cold_fixture import install_cold_fixture
        install_cold_fixture(self, self.root)
        self.repo = self.root / "repo"
        self.state = self.repo / "intake"
        (self.repo / "bank").mkdir(parents=True)
        for name, header in (("master_bank.csv", MASTER_HEADER), ("mastered_items.csv", MASTERED_HEADER)):
            (self.repo / "bank" / name).write_text(",".join(header) + "\n")
        (self.repo / "bank/sentence_patterns.md").write_text("# Sentence patterns\n")
        self.snapshot = {"source_commit": "a" * 40, "snapshot_id": "a" * 40, "publication_target": "local",
                         "formal_version": object_sha256(formal_versions(self.repo))}

    def tearDown(self):
        self.temp.cleanup()

    def capture(self, key, date="2026-08-27", source="SOURCE-1", web=True):
        identity = {"source_id": source, "source_hash": "c"*64, "sentence_id": "S01",
                    "source_sentence": "The finding remains open to dispute.",
                    "source_kind": "article", "answer_exposure": "answer_free"}
        if web:
            identity["review_route"] = "web"
        return create_conversation_package(self.state, {
            "idempotency_key": key, "segment_key": key, "thread_ref": "fixture:"+key,
            "occurred_at": date+"T10:00:00+08:00", "source": identity,
            "conversation": [{"role":"user","content":"我理解为仍有争议。"},
                             {"role":"assistant","content":"这里的 open to dispute 表示仍有争议。"}],
            "missing_fields": []})

    def returned(self, captured=None, date="2026-08-27", package_ids=None):
        captured = captured or self.capture("one")
        result = bundle(self.repo, self.state, date=date, package_ids=package_ids, snapshot=self.snapshot)
        original, files = checked_zip(Path(result["zip_path"]))
        advice = json.loads(files["advice.template.json"])
        for item in advice["items"]:
            item.update(decision="skip", reason="本次保留真实理解记录，无需新增词条。")
        returned_files = {"advice.json": canonical_bytes(advice)}
        returned_manifest = {"schema_version":"english_web_return_v1","contract_version":"english-web-review-v1",
                             "subject":"english", "bundle_id": result["bundle_id"], "source_commit":"a"*40,
                             "input_zip_sha256": result["zip_sha256"], "files":inventory(returned_files)}
        returned_files["manifest.json"] = canonical_bytes(returned_manifest)
        path = self.root / "advice.zip"
        path.write_bytes(zipped(returned_files))
        prepared = prepare_return(self.repo, self.state, path)
        review = json.loads(Path(prepared["review_template"]).read_text())
        for item in review["items"]:
            item["local_decision"] = "accepted"
        review_path = self.root / "review.json"
        review_path.write_bytes(canonical_bytes(review))
        return prepared, review_path

    def volume(self):
        root = self.root / "T9-Data"
        sentinel = root / "00_迁移管理/状态/volume-sentinel.json"
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text(json.dumps({"volume_name":"T9-Data","volume_uuid":"TEST-UUID",
                                       "expected_mount_point":str(root),"stop_if_mount_suffix_exists":str(self.root/"T9-Data 1")}))
        return VolumeContract(archive_root=root, subject_relative_root=Path("02_英语/资料库/原始会话资料"),
                              sentinel_relative_path=Path("00_迁移管理/状态/volume-sentinel.json"),
                              sentinel_sha256=file_sha256(sentinel), volume_name="T9-Data", volume_uuid="TEST-UUID",
                              rejected_mount_path=self.root/"T9-Data 1")

    def test_today_bundle_covers_threads_and_articles_exactly_and_is_idempotent(self):
        one = self.capture("one")
        two = self.capture("two", source="SOURCE-2")
        self.capture("yesterday", date="2026-08-26")
        result = bundle(self.repo, self.state, date="2026-08-27", snapshot=self.snapshot)
        again = bundle(self.repo, self.state, date="2026-08-27", snapshot=self.snapshot)
        self.assertEqual(result, again)
        self.assertEqual(result["package_count"], 2)
        self.assertEqual(result["article_count"], 2)
        manifest, files = checked_zip(Path(result["zip_path"]))
        self.assertEqual({r["package_id"] for r in manifest["packages"]}, {one[1]["package_id"], two[1]["package_id"]})
        for root, receipt in (one,two):
            self.assertEqual(files[f"packages/{receipt['package_id']}/conversation.json"], (root/"conversation.json").read_bytes())
        self.assertEqual(object_sha256(formal_versions(self.repo)), self.snapshot["formal_version"])

    def test_web_packages_wait_while_legacy_local_flow_still_freezes(self):
        web = self.capture("web")
        local = self.capture("local", web=False)
        _, manifest = freeze_nightly(self.state,self.repo,study_date="2026-08-27")
        self.assertEqual(manifest["package_ids"],[local[1]["package_id"]])
        with self.assertRaisesRegex(ValidationError,"WAITING_WEB_REVIEW"):
            freeze_nightly(self.state,self.repo,study_date="2026-08-27",package_ids={web[1]["package_id"]})
        _,plan=build_backlog_plan(self.state,self.repo,cutoff_date="2026-08-27",persist=False)
        self.assertEqual([r["package_id"] for r in plan["waiting_web_review"]],[web[1]["package_id"]])

    def test_empty_day_does_not_create_fake_zip(self):
        result=bundle(self.repo,self.state,date="2026-08-27",snapshot=self.snapshot)
        self.assertEqual(result["status"],"NOOP")
        self.assertIsNone(result["zip_path"])

    def test_parts_cover_backlog_once_with_independent_prompts_and_return_bindings(self):
        expected=[]
        for i in range(5):
            expected.append(self.capture("split-"+str(i),date="2026-08-26" if i<2 else "2026-08-27",source="SOURCE-1" if i<4 else "SOURCE-2")[1]["package_id"])
        result=bundle_parts(self.repo,self.state,snapshot=self.snapshot,max_packages=2)
        self.assertEqual(result["part_count"],3)
        actual=[]
        prompts=[]
        from scripts.build_english_web_return import build
        for part in result["parts"]:
            manifest,files=checked_zip(Path(part["zip_path"]))
            actual+=part["package_ids"]
            self.assertEqual(files["PART_PROMPT.txt"],Path(part["prompt_path"]).read_bytes())
            prompt=files["PART_PROMPT.txt"].decode("utf-8")
            prompts.append(prompt)
            self.assertIn(f"第 {part['part']}/{result['part_count']} 部分",prompt)
            self.assertIn(f"advice-part-{part['part']:03d}.zip",prompt)
            self.assertEqual(manifest["snapshot"],self.snapshot)
            self.assertEqual(len({r["source_id"] for r in manifest["packages"]}),1)
            advice=json.loads(files["advice.template.json"])
            path=self.root/f"advice-{part['part']}.json";path.write_bytes(canonical_bytes(advice))
            output=build(Path(part["zip_path"]),path,self.root/f"return-{part['part']}.zip")
            self.assertEqual(prepare_return(self.repo,self.state,output)["bundle_id"],part["bundle_id"])
        self.assertCountEqual(actual,expected)
        self.assertEqual(len(actual),len(set(actual)))
        self.assertEqual(len(set(prompts)),result["part_count"])
        self.assertEqual(result,bundle_parts(self.repo,self.state,snapshot=self.snapshot,max_packages=2))

    def test_parts_honor_text_budget_and_do_not_truncate_oversized_capture(self):
        root,receipt=self.capture("large")
        original=(root/"conversation.json").read_bytes()
        result=bundle_parts(self.repo,self.state,snapshot=self.snapshot,max_text_bytes=1)
        self.assertEqual(result["status"],"READY_WITH_OVERSIZED_CAPTURE")
        self.assertTrue(result["parts"][0]["oversized_single_capture"])
        _,files=checked_zip(Path(result["parts"][0]["zip_path"]))
        self.assertEqual(files[f"packages/{receipt['package_id']}/conversation.json"],original)

    def test_parts_empty_scope_is_noop(self):
        result=bundle_parts(self.repo,self.state,snapshot=self.snapshot)
        self.assertEqual(result["status"],"NOOP")
        self.assertEqual(result["parts"],[])

    def test_enhancement_return_requires_bound_drafts_and_preserves_their_bytes(self):
        from scripts.build_english_web_return import build
        self.capture("enhancement")
        contract = self.repo / "web-projects/english/ENHANCEMENT_DELIVERABLES.md"
        contract.parent.mkdir(parents=True)
        contract.write_text("fixture enhancement contract")
        result = bundle(self.repo, self.state, snapshot=self.snapshot)
        original, files = checked_zip(Path(result["zip_path"]))
        advice_path = self.root / "advice.json"
        advice_path.write_bytes(files["advice.template.json"])
        output = self.root / "enhancement-return.zip"
        with self.assertRaisesRegex(ValueError, "required enhancement draft missing"):
            build(Path(result["zip_path"]), advice_path, output)
        paths = []
        for name in ("personal-summary", "vocab-export"):
            draft = json.loads(files[name + ".template.json"])
            for row in draft["package_coverage"]:
                row.update(status="no_change", reason="Fixture has no additional semantic proposal.")
            path = self.root / (name + ".json")
            path.write_bytes(canonical_bytes(draft))
            paths.append(path)
        build(Path(result["zip_path"]), advice_path, output,
              personal_summaries=paths[0], vocab_draft=paths[1])
        prepared = prepare_return(self.repo, self.state, output)
        for name, path in zip(original["required_return_files"], paths):
            self.assertEqual((Path(prepared["original_directory"]) / name).read_bytes(), path.read_bytes())
        self.assertEqual(object_sha256(formal_versions(self.repo)), self.snapshot["formal_version"])
        wrong = json.loads(paths[0].read_text())
        wrong["package_ids"] = ["another-part"]
        paths[0].write_bytes(canonical_bytes(wrong))
        with self.assertRaisesRegex(ValueError, "identity or package coverage differs"):
            build(Path(result["zip_path"]), advice_path, self.root / "wrong.zip",
                  personal_summaries=paths[0], vocab_draft=paths[1])

    def test_changed_project_instructions_create_new_collection_without_overwrite(self):
        self.capture("prompt-change")
        prompt = self.repo / "web-projects/english/PROJECT_INSTRUCTIONS.txt"
        prompt.parent.mkdir(parents=True)
        prompt.write_text("First project instructions")
        first = bundle_parts(self.repo, self.state, snapshot=self.snapshot)
        old_zip = Path(first["parts"][0]["zip_path"]).read_bytes()
        prompt.write_text("Revised project instructions")
        second = bundle_parts(self.repo, self.state, snapshot=self.snapshot)
        self.assertNotEqual(first["collection_id"], second["collection_id"])
        self.assertEqual(Path(first["parts"][0]["zip_path"]).read_bytes(), old_zip)

    def test_writer_accepts_exact_multiline_quoted_source_evidence(self):
        sentence = 'The author calls it "a proposal".\nIt remains open to dispute.'
        captured = create_conversation_package(self.state, {
            "idempotency_key": "quoted-source", "segment_key": "quoted-source", "thread_ref": "fixture:quoted",
            "occurred_at": "2026-08-27T10:00:00+08:00",
            "source": {"source_id": "SOURCE-1", "source_hash": "c"*64, "sentence_id": "S01",
                       "source_sentence": sentence, "source_kind": "article", "answer_exposure": "answer_free", "review_route": "web"},
            "conversation": [{"role": "user", "content": sentence}], "missing_fields": [],
        })
        _, path = self.returned(captured=captured)
        review = json.loads(path.read_text())
        item = review["items"][0]
        item["actions"] = [{
            "action_id": "quoted-source", "action_type": "master_bank_insert", "reason": "Exact original text.",
            "evidence_refs": [{"package_id": item["package_id"], "package_sha256": item["package_sha256"],
                               "pointer": "source.json#/identity/source_sentence", "kind": "source_text"}],
            "row": {"id": "", "date": "2026-08-27", "type": "词组", "item": "open to dispute",
                    "source_article": "source.md", "source_sentence": sentence, "meaning": "有争议的",
                    "usage": "be open to dispute", "writing_value": "一般", "tags": "reading", "review_note": "Exact source.",
                    "appear_count": 1, "last_seen": "2026-08-27"},
        }]
        path.write_bytes(canonical_bytes(review))
        approved = approve_return(self.repo, self.state, path)
        result = run_day(self.repo, self.state, approved["review_id"], "2026-08-27")
        self.assertEqual(result["status"], "DRY_RUN_VALID")
        self.assertEqual(object_sha256(formal_versions(self.repo)), self.snapshot["formal_version"])

    def test_precommit_revision_retains_old_supplements_and_blocks_old_review(self):
        _, path = self.returned()
        old = approve_return(self.repo, self.state, path)
        review = json.loads(path.read_text())
        review["supersedes_review_id"] = old["review_id"]
        review["items"][0]["reason"] = "Corrected local review before any formal commit."
        path.write_bytes(canonical_bytes(review))
        current = approve_return(self.repo, self.state, path)
        self.assertTrue({p["package_id"] for p in old["supplements"]}.issubset(
            {p["package_id"] for p in current["packages"]}))
        from english_pipeline.sentence_support import _validate_proposal
        prepared = prepare_day(self.repo, self.state, current["review_id"], "2026-08-27")
        manifest_path = Path(prepared['manifest_path'])
        manifest = json.loads(manifest_path.read_text())
        action_doc = json.loads(Path(prepared['actions_path']).read_text())
        old_pid = old['supplements'][0]['package_id']
        dispositions = {pid:'completed' for pid in manifest['package_ids']}
        dispositions[old_pid] = 'incomplete'
        prior_writer = {'action_set_id':action_doc['action_set_id'],'package_dispositions':dispositions}
        _, rows = _validate_proposal(Path(prepared['support_path']), manifest_path, manifest, prior_writer)
        self.assertNotIn(old_pid, {row['package_id'] for row in rows})
        original_pid = review['items'][0]['package_id']
        dispositions[original_pid] = 'incomplete'
        with self.assertRaisesRegex(ValidationError, 'writer-completed package subset'):
            _validate_proposal(Path(prepared['support_path']), manifest_path, manifest, prior_writer)
        self.assertEqual(run_day(self.repo, self.state, current["review_id"], "2026-08-27")["status"], "DRY_RUN_VALID")
        completed = run_day(self.repo, self.state, current["review_id"], "2026-08-27", apply=True,
                            authorization=current["review_id"], archive_contract=self.volume())
        self.assertEqual(completed["status"], "COMPLETE")
        from english_pipeline.packages import processed_package_sha256s
        with patch("english_pipeline.archive.verify_volume_contract", return_value={"subject_root": (self.volume().archive_root / self.volume().subject_relative_root).resolve()}):
            self.assertTrue(processed_package_sha256s(self.state))
        with self.assertRaisesRegex(ValidationError, "review superseded"):
            prepare_day(self.repo, self.state, old["review_id"], "2026-08-27")

    def test_local_source_resolution_preserves_original_and_binds_correct_unit(self):
        from english_pipeline.web_review import resolved_review_source
        sentence = 'The finding remains open to dispute.'
        (self.repo/'articles').mkdir()
        (self.repo/'articles/source.md').write_text('# Fixture article\n\n'+sentence+'\n')
        captured = create_conversation_package(self.state, {
            "idempotency_key": "wrong-unit", "segment_key": "wrong-unit", "thread_ref": "fixture:wrong-unit",
            "occurred_at": "2026-08-27T10:00:00+08:00",
            "source": {"source_id": "SOURCE-1", "source_hash": "c"*64, "sentence_id": "S01",
                       "source_article": "articles/source.md", "source_sentence": "An earlier sentence.",
                       "source_kind": "article", "answer_exposure": "answer_free", "review_route": "web"},
            "conversation": [{"role": "user", "content": sentence, "created_at": "2026-08-27T10:00:00+08:00"}],
            "missing_fields": [],
        })
        original_bytes = (captured[0]/'source.json').read_bytes()
        native_source = {"source_hash": "c"*64, "source_article": "articles/source.md", "record_sha256": "d"*64,
                         "units": [{"unit_id": "S02", "sentence_id": "S02", "paragraph_id": "P01", "kind": "article", "text": sentence}],
                         "paragraphs": [{"paragraph_id": "P01", "text": sentence}]}
        resolution = {"unit_id": "S02", "evidence_pointer": "conversation.json#/messages/0", "reason": "Exact original quote matches S02."}
        with patch('english_pipeline.reading_preparation.query', return_value=native_source):
            corrected = resolved_review_source(self.repo, captured[0], resolution)
            self.assertEqual(corrected['sentence_id'], 'S02')
            _, path = self.returned(captured=captured)
            review = json.loads(path.read_text());review['items'][0]['source_resolution']=resolution
            path.write_bytes(canonical_bytes(review))
            approved = approve_return(self.repo, self.state, path)
        self.assertEqual((captured[0]/'source.json').read_bytes(), original_bytes)
        self.assertEqual(len(approved['corrections']), 1)
        self.assertEqual(run_day(self.repo,self.state,approved['review_id'],'2026-08-27')['status'], 'DRY_RUN_VALID')
        result = run_day(self.repo,self.state,approved['review_id'],'2026-08-27',apply=True,
                         authorization=approved['review_id'],archive_contract=self.volume())
        self.assertEqual(result['status'], 'COMPLETE', result)
        events = load_learning_events(self.repo/'bank/learning_events.jsonl')
        self.assertEqual(events[0]['event']['unit_id'], 'S02')
        native_source['units'][0]['text'] = 'An invented sentence.'
        archived_original = self.volume().archive_root/self.volume().subject_relative_root/'2026-08-27'/captured[1]['package_id']
        with patch('english_pipeline.reading_preparation.query', return_value=native_source):
            with self.assertRaisesRegex(ValidationError, 'verbatim user quote'):
                resolved_review_source(self.repo, archived_original, resolution)

    def test_default_bundle_includes_overnight_backlog_and_previously_exported_packages(self):
        older=self.capture("overnight",date="2026-08-26")
        newer=self.capture("next-day",date="2026-08-27",source="SOURCE-2")
        first=bundle(self.repo,self.state,snapshot=self.snapshot)
        second=bundle(self.repo,self.state,snapshot=self.snapshot)
        manifest,_=checked_zip(Path(first["zip_path"]))
        self.assertEqual(manifest["selection"],"all_pending")
        self.assertIsNone(manifest["study_date_filter"])
        self.assertEqual({p["package_id"] for p in manifest["packages"]},
                         {older[1]["package_id"],newer[1]["package_id"]})
        self.assertEqual({p["study_date"] for p in manifest["packages"]},{"2026-08-26","2026-08-27"})
        self.assertEqual(first["zip_sha256"],second["zip_sha256"])

    def test_unbound_user_capture_gets_private_locator_and_verified_article_binding(self):
        from english_pipeline.web_review import resolved_review_source, empty_support
        article = self.root / "article.md"
        sentence = "A scientific claim requires examination."
        article.write_text("SOURCE-1\n" + sentence + "\n")
        (self.repo / "articles").mkdir()
        (self.repo / "articles/source.md").write_bytes(article.read_bytes())
        captured = create_conversation_package(self.state, {
            "idempotency_key": "unbound-first-answer", "segment_key": "unbound-first-answer",
            "thread_ref": "fixture:unbound-first-answer", "occurred_at": "2026-08-27T10:00:00+08:00",
            "source": {"source_kind": "user_provided", "answer_exposure": "answer_free",
                       "sentence_id": "INITIAL-Q1-Q2", "source_sentence": "Q1 A; Q2 B", "review_route": "web"},
            "conversation": [{"role": "user", "content": "Q1 A; Q2 B", "created_at": "2026-08-27T10:00:00+08:00"}],
            "attachments": [{"path": str(article), "role": "other_attachment"}],
            "missing_fields": [],
        })
        source_bytes = (captured[0] / "source.json").read_bytes()
        locator = empty_support(captured[0])
        self.assertEqual(locator["record_kind"], "protected_sidecar")
        self.assertEqual(locator["source_identity"]["source_id"], captured[1]["package_id"])
        native = {"source_id": "SOURCE-1", "source_hash": "c" * 64,
                  "source_article": "articles/source.md", "record_sha256": "d" * 64,
                  "paragraphs": [{"paragraph_id": "P01", "text": sentence}], "questions": []}
        resolution = {"source_id": "SOURCE-1", "attachment_pointer": "manifest.json#/attachments/0",
                      "reason": "The immutable attached article matches the canonical source completely."}
        with patch("english_pipeline.reading_preparation.query", return_value=native):
            bound = resolved_review_source(self.repo, captured[0], resolution)
            self.assertEqual(bound["sentence_id"], "INITIAL-Q1-Q2")
            self.assertEqual(bound["answer_exposure"], "protected")
            _, path = self.returned(captured=captured)
            review = json.loads(path.read_text())
            review["items"][0]["source_resolution"] = resolution
            path.write_bytes(canonical_bytes(review))
            approved = approve_return(self.repo, self.state, path)
        self.assertEqual((captured[0] / "source.json").read_bytes(), source_bytes)
        self.assertEqual(run_day(self.repo, self.state, approved["review_id"], "2026-08-27")["status"], "DRY_RUN_VALID")
        completed = run_day(self.repo, self.state, approved["review_id"], "2026-08-27", apply=True,
                            authorization=approved["review_id"], archive_contract=self.volume())
        self.assertEqual(completed["status"], "COMPLETE", completed)
        events = load_learning_events(self.repo / "bank/learning_events.jsonl")
        self.assertEqual(events[0]["event"]["source_id"], "SOURCE-1")
        self.assertEqual(events[0]["event"]["unit_id"], "INITIAL-Q1-Q2")
        native["paragraphs"][0]["text"] = "Unrelated canonical article."
        archived = self.volume().archive_root / self.volume().subject_relative_root / "2026-08-27" / captured[1]["package_id"]
        with patch("english_pipeline.reading_preparation.query", return_value=native):
            with self.assertRaisesRegex(ValidationError, "does not prove"):
                resolved_review_source(self.repo, archived, resolution)

    def test_local_review_metadata_preserves_multiline_semantics(self):
        _, path = self.returned()
        review = json.loads(path.read_text())
        review["items"][0]["reason"] = "保留原义。\n追加新的语境义。"
        path.write_bytes(canonical_bytes(review))
        approved = approve_return(self.repo, self.state, path)
        package = self.state / "packages/2026-08-27" / approved["supplements"][0]["package_id"]
        messages = json.loads((package / "conversation.json").read_text())["messages"]
        self.assertEqual(messages[1]["metadata"]["review_document"], review)
        self.assertTrue(messages[1]["metadata"]["not_learner_attempt"])

    def test_grouped_unit_preservation_keeps_original_bytes_and_passes_native_binding(self):
        original = self.capture("grouped-preservation")
        original_bytes = (original[0] / "conversation.json").read_bytes()
        _, path = self.returned(captured=original)
        review = json.loads(path.read_text())
        review["preserve_grouped_source_evidence"] = True
        row = review["items"][0]
        user = json.loads(original_bytes)["messages"][0]
        row["actions"] = [{
            "action_id": "grouped-event", "action_type": "learning_event_append", "reason": "Exact original language evidence.",
            "evidence_refs": [{"package_id": row["package_id"], "package_sha256": row["package_sha256"],
                               "pointer": "conversation.json#/messages/0", "kind": "user_message"}],
            "event": {"event_key": "grouped-original-result", "kind": "answer", "origin": "daily", "task_id": None,
                      "source_commit": None, "source_id": "SOURCE-1", "unit_id": "S02", "bank_ids": [],
                      "sentence_pattern_ids": [], "concept_ids": [], "observed_at": "2026-08-27T10:00:00+08:00",
                      "outcome": "unresolved", "hint_dependence": "none", "reasoning_status": "not_observed",
                      "user_response": "仍有争议。", "reasoning": "", "correction": ""},
        }]
        path.write_bytes(canonical_bytes(review))
        source = {"source_id": "SOURCE-1", "source_hash": "c" * 64, "source_article": None,
                  "units": [{"unit_id": "S02", "kind": "article", "text": "仍有争议。"}], "questions": []}
        with patch("english_pipeline.reading_preparation.query", return_value=source):
            approved = approve_return(self.repo, self.state, path)
            prepared = prepare_day(self.repo, self.state, approved["review_id"], "2026-08-27")
            from english_pipeline.packages import validate_evidence_refs
            from english_pipeline.learning_state import validate_learning_event
            manifest = json.loads(Path(prepared["manifest_path"]).read_text())
            actions = json.loads(Path(prepared["actions_path"]).read_text())["actions"]
            action = next(a for a in actions if a["action_id"] == "grouped-event")
            resolved = validate_evidence_refs(action["evidence_refs"], manifest["package_documents"])
            validate_learning_event(action["event"], resolved, study_date="2026-08-27", package_documents=manifest["package_documents"])
            with self.assertRaisesRegex(ValidationError, "source/unit"):
                validate_learning_event(action["event"], [r for r in resolved if r["binding"]["kind"] != "other_attachment"],
                                        study_date="2026-08-27", package_documents=manifest["package_documents"])
            with self.assertRaisesRegex(ValidationError, "verbatim user response"):
                validate_learning_event(action["event"], [r for r in resolved if r["binding"].get("resolved_role") != "user"],
                                        study_date="2026-08-27", package_documents=manifest["package_documents"])
        self.assertEqual((original[0] / "conversation.json").read_bytes(), original_bytes)
        supplemental = self.state / "packages/2026-08-27" / approved["supplements"][0]["package_id"]
        copied = json.loads((supplemental / "conversation.json").read_text())["messages"][2]
        self.assertEqual(copied["content"], user["content"])
        self.assertTrue(copied["metadata"]["not_new_learner_observation"])
        self.assertNotIn("evidence_tags", copied["metadata"])

    def test_whole_article_approval_prepares_exact_protected_adjudication(self):
        reference_id = "EXAM-READING-2015-T1"
        captured = create_conversation_package(self.state, {
            "idempotency_key": "whole-article-review", "segment_key": "whole-article-review",
            "thread_ref": "fixture:whole-article-review", "occurred_at": "2026-08-27T10:00:00+08:00",
            "source": {"source_id": "SOURCE-1", "source_hash": "c" * 64,
                       "unit_id": reference_id, "reference_id": reference_id,
                       "source_sentence": "The first claim remains uncertain.\n\nThe second claim requires examination.",
                       "source_kind": "explanation", "answer_exposure": "protected", "review_route": "web"},
            "conversation": [{"role": "user", "content": "我先逐句阅读了全文。"},
                             {"role": "assistant", "content": "保留本次真实学习记录。"}], "missing_fields": [],
        })
        original = {p.relative_to(captured[0]): p.read_bytes() for p in captured[0].rglob("*") if p.is_file()}
        _, path = self.returned(captured=captured)
        approved = approve_return(self.repo, self.state, path)
        prepared = prepare_day(self.repo, self.state, approved["review_id"], "2026-08-27")
        manifest = json.loads(Path(prepared["manifest_path"]).read_text())
        action = json.loads(Path(prepared["actions_path"]).read_text())["actions"][0]
        self.assertEqual(action["event"]["kind"], "adjudication")
        self.assertEqual(action["event"]["unit_id"], reference_id)
        from english_pipeline.packages import validate_evidence_refs
        from english_pipeline.learning_state import validate_learning_event
        resolved = validate_evidence_refs(action["evidence_refs"], manifest["package_documents"])
        self.assertEqual(validate_learning_event(action["event"], resolved, study_date="2026-08-27",
                                               package_documents=manifest["package_documents"]), "protected")
        unrelated = copy.deepcopy(action["event"])
        unrelated["unit_id"] = "EXAM-READING-2015-T2"
        with self.assertRaisesRegex(ValidationError, "source/unit"):
            validate_learning_event(unrelated, resolved, study_date="2026-08-27",
                                    package_documents=manifest["package_documents"])
        learner_event = copy.deepcopy(action["event"])
        learner_event.update(kind="review", origin="daily", task_id=None, source_commit=None,
                             outcome="unresolved", observed_at="2026-08-27T10:00:00+08:00",
                             user_response="我先逐句阅读了全文。")
        with self.assertRaisesRegex(ValidationError, "source/unit"):
            validate_learning_event(learner_event, resolved, study_date="2026-08-27",
                                    package_documents=manifest["package_documents"])
        for support in json.loads(Path(prepared["support_path"]).read_text())["records"]:
            self.assertEqual(support["record_kind"], "protected_sidecar")
            self.assertEqual(support["source_identity"]["segment_type"], "article")
            self.assertEqual(support["source_identity"]["segment_id"], reference_id)
            self.assertIsNone(support["source_identity"]["sentence_id"])
            self.assertEqual(support["history_episodes"], [])
            self.assertFalse(any(support["teaching_cues"].values()))
            self.assertEqual(support["vocabulary_candidates"], [])
        self.assertEqual(run_day(self.repo, self.state, approved["review_id"], "2026-08-27")["status"], "DRY_RUN_VALID")
        self.assertEqual({p.relative_to(captured[0]): p.read_bytes() for p in captured[0].rglob("*") if p.is_file()}, original)
        self.assertEqual(object_sha256(formal_versions(self.repo)), self.snapshot["formal_version"])

    def test_grouped_binding_keeps_referenced_source_message_sent_before_translation(self):
        sentence = "The second claim requires examination."
        captured = create_conversation_package(self.state, {
            "idempotency_key": "separate-source-translation", "segment_key": "separate-source-translation",
            "thread_ref": "fixture:separate-source-translation", "occurred_at": "2026-08-27T10:00:00+08:00",
            "source": {"source_id": "SOURCE-1", "source_hash": "c" * 64, "sentence_id": "S01",
                       "source_sentence": "The finding remains open to dispute.", "source_kind": "article",
                       "answer_exposure": "answer_free", "review_route": "web"},
            "conversation": [{"role": "user", "content": sentence},
                             {"role": "user", "content": "第二项主张需要检查。"},
                             {"role": "user", "content": "未引用的另一条消息。"}], "missing_fields": [],
        })
        original_bytes = (captured[0] / "conversation.json").read_bytes()
        _, path = self.returned(captured=captured)
        review = json.loads(path.read_text());review["preserve_grouped_source_evidence"] = True
        row = review["items"][0]
        row["actions"] = [{
            "action_id": "separate-language-event", "action_type": "learning_event_append", "reason": "One original translation.",
            "evidence_refs": [{"package_id": row["package_id"], "package_sha256": row["package_sha256"],
                               "pointer": f"conversation.json#/messages/{index}", "kind": "user_message"} for index in (0, 1)],
            "event": {"event_key": "separate-language-result", "kind": "review", "origin": "daily", "task_id": None,
                      "source_commit": None, "source_id": "SOURCE-1", "unit_id": "S02", "bank_ids": [],
                      "sentence_pattern_ids": [], "concept_ids": [], "observed_at": "2026-08-27T10:00:00+08:00",
                      "outcome": "unresolved", "hint_dependence": "none", "reasoning_status": "not_observed",
                      "user_response": "第二项主张需要检查。", "reasoning": "", "correction": ""},
        }]
        path.write_bytes(canonical_bytes(review))
        source = {"source_id": "SOURCE-1", "source_hash": "c" * 64, "source_article": None,
                  "units": [{"unit_id": "S02", "kind": "article", "text": sentence}], "questions": []}
        with patch("english_pipeline.reading_preparation.query", return_value=source):
            approved = approve_return(self.repo, self.state, path)
            prepared = prepare_day(self.repo, self.state, approved["review_id"], "2026-08-27")
            from english_pipeline.packages import validate_evidence_refs
            from english_pipeline.learning_state import validate_learning_event
            manifest = json.loads(Path(prepared["manifest_path"]).read_text())
            action = next(a for a in json.loads(Path(prepared["actions_path"]).read_text())["actions"]
                          if a["action_id"] == "separate-language-event")
            resolved = validate_evidence_refs(action["evidence_refs"], manifest["package_documents"])
            validate_learning_event(action["event"], resolved, study_date="2026-08-27", package_documents=manifest["package_documents"])
        supplemental_id = approved["supplements"][0]["package_id"]
        self.assertEqual([ref["pointer"] for ref in action["evidence_refs"]
                          if ref["package_id"] == supplemental_id and ref["kind"] == "user_message"],
                         ["conversation.json#/messages/2", "conversation.json#/messages/3"])
        self.assertEqual((captured[0] / "conversation.json").read_bytes(), original_bytes)

    def test_reviewed_independent_proof_is_scoped_to_action_and_preserves_capture(self):
        captured = self.capture("reviewed-independent-proof")
        original_bytes = (captured[0] / "conversation.json").read_bytes()
        _, path = self.returned(captured=captured)
        review = json.loads(path.read_text())
        review["preserve_grouped_source_evidence"] = True
        row = review["items"][0]
        proof = {"action_id": "independent-event", "action_type": "learning_event_append",
                 "reason": "Local review verified the original response and reasoning.",
                 "evidence_refs": [{"package_id": row["package_id"], "package_sha256": row["package_sha256"],
                                    "pointer": "conversation.json#/messages/0", "kind": "user_message"}],
                 "event": {"event_key": "independent-result", "kind": "answer", "origin": "daily",
                           "task_id": None, "source_commit": None, "source_id": "SOURCE-1", "unit_id": "S02",
                           "bank_ids": [], "sentence_pattern_ids": [], "concept_ids": [],
                           "observed_at": "2026-08-27T10:00:00+08:00", "outcome": "correct",
                           "hint_dependence": "none", "reasoning_status": "valid",
                           "user_response": "仍有争议。", "reasoning": "仍有争议。", "correction": ""}}
        guided = json.loads(json.dumps(proof))
        guided["action_id"] = "guided-event"
        guided["event"].update(event_key="guided-result", hint_dependence="explanation")
        row["actions"] = [proof, guided]
        path.write_bytes(canonical_bytes(review))
        source = {"source_id": "SOURCE-1", "source_hash": "c" * 64, "source_article": None,
                  "units": [{"unit_id": "S02", "kind": "article", "text": "仍有争议。"}], "questions": []}
        with patch("english_pipeline.reading_preparation.query", return_value=source):
            approved = approve_return(self.repo, self.state, path)
            prepared = prepare_day(self.repo, self.state, approved["review_id"], "2026-08-27")
            from english_pipeline.packages import validate_evidence_refs
            from english_pipeline.learning_state import validate_learning_event
            manifest = json.loads(Path(prepared["manifest_path"]).read_text())
            actions = json.loads(Path(prepared["actions_path"]).read_text())["actions"]
            for aid in ("independent-event", "guided-event"):
                action = next(a for a in actions if a["action_id"] == aid)
                resolved = validate_evidence_refs(action["evidence_refs"], manifest["package_documents"])
                validate_learning_event(action["event"], resolved, study_date="2026-08-27",
                                        package_documents=manifest["package_documents"])
                kinds = [ref["kind"] for ref in action["evidence_refs"]]
                self.assertEqual("independent_correct_use" in kinds, aid == "independent-event")
        self.assertEqual((captured[0] / "conversation.json").read_bytes(), original_bytes)
        supplemental = self.state / "packages/2026-08-27" / approved["supplements"][0]["package_id"]
        copied = json.loads((supplemental / "conversation.json").read_text())["messages"][2]
        self.assertEqual(copied["metadata"]["independent_correct_use_action_ids"], ["independent-event"])
        self.assertEqual(copied["metadata"]["independent_correct_use_review_id"], approved["review_id"])
        self.assertTrue(copied["metadata"]["not_new_learner_observation"])

    def test_second_sentence_binding_does_not_supersede_valid_first_sentence(self):
        first, second = "The first claim remains uncertain.", "The second claim requires examination."
        (self.repo / "articles").mkdir()
        (self.repo / "articles/source.md").write_text(first + "\n" + second)
        captured = create_conversation_package(self.state, {
            "idempotency_key": "two-sentences", "segment_key": "two-sentences", "thread_ref": "fixture:two-sentences",
            "occurred_at": "2026-08-27T10:00:00+08:00",
            "source": {"source_id": "SOURCE-1", "source_hash": "c" * 64, "source_article": "articles/source.md",
                       "source_kind": "article", "answer_exposure": "answer_free", "review_route": "web",
                       "sentence_id": "S01", "source_sentence": first},
            "conversation": [{"role": "user", "content": first, "created_at": "2026-08-27T10:00:00+08:00"},
                             {"role": "user", "content": second, "created_at": "2026-08-27T10:01:00+08:00"}],
            "missing_fields": [],
        })
        native = {"source_hash": "c" * 64, "source_article": "articles/source.md", "record_sha256": "d" * 64,
                  "units": [{"unit_id": "S02", "sentence_id": "S02", "paragraph_id": "P01", "kind": "article", "text": second}],
                  "paragraphs": [{"paragraph_id": "P01", "text": first + " " + second}]}
        _, path = self.returned(captured=captured)
        review = json.loads(path.read_text())
        review["items"][0]["source_resolution"] = {"unit_id": "S02", "evidence_pointer": "conversation.json#/messages/1",
                                                  "reason": "Both sentences occur in distinct real user messages.", "additional_unit": True}
        path.write_bytes(canonical_bytes(review))
        with patch("english_pipeline.reading_preparation.query", return_value=native):
            approved = approve_return(self.repo, self.state, path)
        self.assertTrue(approved["corrections"][0]["additional_unit"])
        prepared = prepare_day(self.repo, self.state, approved["review_id"], "2026-08-27")
        supports = json.loads(Path(prepared["support_path"]).read_text())["records"]
        original_support = next(r for r in supports if r["package_id"] == captured[1]["package_id"])
        self.assertEqual(original_support["record_kind"], "sentence")
        self.assertEqual(run_day(self.repo, self.state, approved["review_id"], "2026-08-27")["status"], "DRY_RUN_VALID")
        result = run_day(self.repo, self.state, approved["review_id"], "2026-08-27", apply=True,
                         authorization=approved["review_id"], archive_contract=self.volume())
        self.assertEqual(result["status"], "COMPLETE", result)

    def test_default_bundle_excludes_only_trusted_completed_packages(self):
        _,review_path=self.returned()
        approved=approve_return(self.repo,self.state,review_path);rid=approved["review_id"]
        complete=run_day(self.repo,self.state,rid,"2026-08-27",apply=True,authorization=rid,archive_contract=self.volume())
        self.assertEqual(complete["status"],"COMPLETE",complete)
        remaining=self.capture("still-pending",date="2026-08-28",source="SOURCE-2")
        snapshot={**self.snapshot,"formal_version":object_sha256(formal_versions(self.repo))}
        result=bundle(self.repo,self.state,snapshot=snapshot)
        manifest,_=checked_zip(Path(result["zip_path"]))
        self.assertEqual([p["package_id"] for p in manifest["packages"]],[remaining[1]["package_id"]])

    def test_formal_commit_without_archive_completion_is_still_in_default_bundle(self):
        _,review_path=self.returned()
        approved=approve_return(self.repo,self.state,review_path);rid=approved["review_id"]
        with patch("english_pipeline.archive.archive_committed_batch",side_effect=ValidationError("fixture archive pending")):
            result=run_day(self.repo,self.state,rid,"2026-08-27",apply=True,authorization=rid)
        self.assertEqual(result["status"],"FORMAL_COMMITTED_ARCHIVE_PENDING")
        snapshot={**self.snapshot,"formal_version":object_sha256(formal_versions(self.repo))}
        result=bundle(self.repo,self.state,snapshot=snapshot)
        manifest,_=checked_zip(Path(result["zip_path"]))
        self.assertEqual({p["package_id"] for p in manifest["packages"]},{p["package_id"] for p in approved["packages"]})
        self.assertTrue(all(p["formal_status"]=="already_formal" for p in manifest["packages"]))

    def test_segment_zip_preserves_native_bytes(self):
        root,receipt=self.capture("segment")
        result=segment_zip(self.repo,self.state,receipt["package_id"])
        with zipfile.ZipFile(result["zip_path"]) as z:
            self.assertEqual(z.read("manifest.json"),(root/"manifest.json").read_bytes())
            self.assertEqual(z.read("conversation.json"),(root/"conversation.json").read_bytes())

    def test_return_approval_dry_run_and_real_native_archive_closeout_are_idempotent(self):
        prepared,review_path=self.returned()
        approved=approve_return(self.repo,self.state,review_path)
        self.assertEqual(approved,approve_return(self.repo,self.state,review_path))
        rid=approved["review_id"]
        dry=run_day(self.repo,self.state,rid,"2026-08-27")
        self.assertEqual(dry["status"],"DRY_RUN_VALID",dry)
        self.assertFalse((self.repo/"bank/learning_events.jsonl").exists())
        result=run_day(self.repo,self.state,rid,"2026-08-27",apply=True,authorization=rid,archive_contract=self.volume())
        self.assertEqual(result["status"],"COMPLETE",result)
        records=load_learning_events(self.repo/"bank/learning_events.jsonl")
        self.assertEqual(len(records),1)
        self.assertEqual(records[0]["event"]["kind"],"adjudication")
        self.assertNotEqual(records[0]["event"]["observed_at"][:10],"2026-08-27")
        again=run_day(self.repo,self.state,rid,"2026-08-27",apply=True,authorization=rid,archive_contract=self.volume())
        self.assertEqual(again["status"],"ALREADY_COMPLETE")
        self.assertEqual(len(load_learning_events(self.repo/"bank/learning_events.jsonl")),1)

    def test_changed_local_bank_requires_current_local_review(self):
        _,review_path=self.returned()
        (self.repo/"bank/sentence_patterns.md").write_text("# changed\n")
        with self.assertRaisesRegex(ValidationError,"LOCAL_REVIEW_STALE"):
            approve_return(self.repo,self.state,review_path)

    def test_rejecting_advice_cannot_accidentally_execute_its_copied_actions(self):
        _,review_path=self.returned()
        review=json.loads(review_path.read_text())
        review["items"][0].update(local_decision="rejected",actions=[{"action_id":"must-not-run"}])
        review_path.write_bytes(canonical_bytes(review))
        with self.assertRaisesRegex(ValidationError,"rejected web advice"):
            approve_return(self.repo,self.state,review_path)

    def test_wrong_subject_or_tampered_return_fails_before_capture(self):
        _,review_path=self.returned()
        original=self.root/"advice.zip"
        manifest,files=checked_zip(original)
        wrong_subject=self.root/"wrong-subject.zip"
        wrong_files=dict(files)
        wrong_manifest={**manifest,"subject":"math"}
        wrong_files["manifest.json"]=canonical_bytes(wrong_manifest)
        wrong_subject.write_bytes(zipped(wrong_files))
        with self.assertRaisesRegex(ValidationError,"not an English"):
            prepare_return(self.repo,self.state,wrong_subject)
        returns_root=self.state/"web-review/returns"
        before_returns=sorted(p.relative_to(returns_root).as_posix() for p in returns_root.rglob("*") if p.is_dir())
        before_formal=object_sha256(formal_versions(self.repo))
        tampered=self.root/"tampered-input-hash.zip"
        tampered_files=dict(files)
        tampered_manifest={**manifest,"input_zip_sha256":"0"*64}
        tampered_files["manifest.json"]=canonical_bytes(tampered_manifest)
        tampered.write_bytes(zipped(tampered_files))
        with self.assertRaisesRegex(ValidationError,"does not bind the original study ZIP bytes"):
            prepare_return(self.repo,self.state,tampered)
        after_returns=sorted(p.relative_to(returns_root).as_posix() for p in returns_root.rglob("*") if p.is_dir())
        self.assertEqual(after_returns,before_returns)
        self.assertEqual(object_sha256(formal_versions(self.repo)),before_formal)

    def test_complete_web_fields_reach_native_bank_with_original_date(self):
        _, review_path = self.returned()
        review = json.loads(review_path.read_text())
        item = review["items"][0]
        row = dict.fromkeys(MASTER_HEADER, "")
        row.update(date="2026-08-27",type="词组",item="open to dispute",source_article="fixture article",
                   source_sentence="The finding remains open to dispute.",meaning="仍有争议",usage="be open to dispute",
                   writing_value="适合",tags="fixture",review_note="真实语境",appear_count=1,last_seen="2026-08-27")
        item["actions"] = [{"action_id":"INSERT-1","action_type":"master_bank_insert","reason":"核对后采用网页完整字段",
                            "row":row,"evidence_refs":[{"package_id":item["package_id"],"package_sha256":item["package_sha256"],
                            "pointer":"source.json#/identity/source_sentence","kind":"source_text"}]}]
        review_path.write_bytes(canonical_bytes(review))
        approved = approve_return(self.repo,self.state,review_path)
        rid=approved["review_id"]
        result=run_day(self.repo,self.state,rid,"2026-08-27",apply=True,authorization=rid,archive_contract=self.volume())
        self.assertEqual(result["status"],"COMPLETE",result)
        import csv
        with (self.repo/"bank/master_bank.csv").open() as f: rows=list(csv.DictReader(f))
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["meaning"],"仍有争议")
        self.assertEqual(rows[0]["date"],"2026-08-27")
        self.assertTrue(rows[0]["id"])

    def test_postcommit_failure_resumes_without_a_second_apply(self):
        _,review_path=self.returned()
        approved=approve_return(self.repo,self.state,review_path);rid=approved["review_id"]
        volume=self.volume()
        with patch("english_pipeline.archive.archive_committed_batch",side_effect=ValidationError("fixture disk unavailable")):
            first=run_day(self.repo,self.state,rid,"2026-08-27",apply=True,authorization=rid,archive_contract=volume)
        self.assertEqual(first["status"],"FORMAL_COMMITTED_ARCHIVE_PENDING")
        with patch("english_pipeline.writer.apply_nightly",side_effect=AssertionError("must not reapply")):
            second=run_day(self.repo,self.state,rid,"2026-08-27",apply=True,authorization=rid,archive_contract=volume)
        self.assertEqual(second["status"],"COMPLETE",second)
        self.assertEqual(len(load_learning_events(self.repo/"bank/learning_events.jsonl")),1)

    def test_cleanup_finished_before_wrapper_receipt_recovers_from_native_proof(self):
        _,review_path=self.returned()
        approved=approve_return(self.repo,self.state,review_path);rid=approved["review_id"]
        volume=self.volume()
        result=run_day(self.repo,self.state,rid,"2026-08-27",apply=True,authorization=rid,archive_contract=volume)
        self.assertEqual(result["status"],"COMPLETE",result)
        (self.state/"web-review/reviews"/rid/"2026-08-27/complete.json").unlink()
        with patch("english_pipeline.writer.apply_nightly",side_effect=AssertionError("must not reapply")):
            second=run_day(self.repo,self.state,rid,"2026-08-27",apply=True,authorization=rid,archive_contract=volume)
        self.assertEqual(second["status"],"COMPLETE",second)

    def test_explicit_multiday_set_keeps_original_dates_and_runs_in_order(self):
        older=self.capture("older",date="2026-08-26")
        newer=self.capture("newer",date="2026-08-27",source="SOURCE-2")
        _,review_path=self.returned(captured=newer,package_ids=[older[1]["package_id"],newer[1]["package_id"]])
        approved=approve_return(self.repo,self.state,review_path);rid=approved["review_id"]
        original_ids={older[1]["package_id"],newer[1]["package_id"]}
        original_package_dates={
            row["package_id"]:row["study_date"]
            for row in approved["packages"]
            if row["package_id"] in original_ids
        }
        self.assertEqual(sorted(original_package_dates.values()),approved["daily_dates"])
        with self.assertRaisesRegex(ValidationError,"dates in order"):
            prepare_day(self.repo,self.state,rid,"2026-08-27")
        volume=self.volume()
        for date in approved["daily_dates"]:
            result=run_day(self.repo,self.state,rid,date,apply=True,authorization=rid,archive_contract=volume)
            self.assertEqual(result["status"],"COMPLETE",result)
            self.assertEqual(result["study_date"],date)
            expected={row["package_id"] for row in approved["packages"] if row["study_date"]==date}
            self.assertEqual(set(result["package_ids"]),expected)
        events=load_learning_events(self.repo/"bank/learning_events.jsonl")
        self.assertEqual(len(events),2)
        event_original_ids=[
            {ref["package_id"] for ref in row["evidence_refs"] if ref["package_id"] in original_ids}
            for row in events
        ]
        self.assertEqual(event_original_ids,[{older[1]["package_id"]},{newer[1]["package_id"]}])
        self.assertEqual([original_package_dates[next(iter(ids))] for ids in event_original_ids],approved["daily_dates"])

    def test_portable_web_return_builder_produces_accepted_artifact(self):
        from scripts.build_english_web_return import build
        prepared,_=self.returned()
        original=self.state/"web-review/bundles"/prepared["bundle_id"]/"study.zip"
        advice=self.state/"web-review/returns"/prepared["return_id"]/"original/advice.json"
        output=build(original,advice,self.root/"portable.zip")
        result=prepare_return(self.repo,self.state,output)
        self.assertEqual(result["status"],"PREPARED")
        self.assertEqual(result["bundle_id"],prepared["bundle_id"])


if __name__ == "__main__":
    unittest.main()
