"""Synthetic checks for package discovery, partition ordering and receipt-only routing."""
from contextlib import redirect_stdout
import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from english_pipeline import web_review as web
from english_pipeline.errors import ValidationError
from english_pipeline.packages import create_conversation_package
from english_pipeline.util import bytes_sha256, canonical_bytes, object_sha256
from english_pipeline.web_review import bundle, bundle_parts, checked_zip, package_files
from tests.english_pipeline import test_web_review as fixtures

DAY = "2026-08-27"


class BundleSelectionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.WebReviewTests("test_empty_day_does_not_create_fake_zip")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.repo, self.state, self.snapshot = self.fixture.repo, self.fixture.state, self.fixture.snapshot

    def captured_ids(self, *, mixed_offsets=False):
        ids = []
        for ordinal in (3, 1, 2, 0):
            key = f"selection-{ordinal}"
            timestamp = f"{DAY}T10:0{ordinal}:00+08:00"
            if mixed_offsets:
                timestamp = {1: f"{DAY}T02:01:00Z", 2: f"{DAY}T10:02:00"}.get(ordinal, timestamp)
            _, receipt = create_conversation_package(self.state, {
                "idempotency_key": key, "segment_key": key, "thread_ref": "fixture:" + key,
                "occurred_at": timestamp,
                "source": {"source_id": "SYNTHETIC", "source_hash": "c" * 64, "sentence_id": "S01",
                           "source_sentence": "One synthetic sentence.", "source_kind": "article",
                           "answer_exposure": "answer_free", "review_route": "web"},
                "conversation": [{"role": "user", "content": key}],
            })
            ids.append((ordinal, receipt["package_id"]))
        ordered = [pid for _, pid in sorted(ids)]
        self.assertNotEqual(ordered, sorted(ordered))
        return ordered

    def test_receipt_without_manifest_stops_the_affected_scope_before_export(self):
        root, _ = self.fixture.capture("damaged", date=DAY)
        self.fixture.capture("complete", date=DAY)
        self.fixture.capture("separate", date="2026-08-26")
        (root / "manifest.json").unlink()
        self.assertTrue((root / "receipt.json").is_file())
        for target in (bundle, bundle_parts):
            for date in (DAY, None):
                with self.subTest(target=target.__name__, date=date), self.assertRaisesRegex(ValidationError, "manifest.json"):
                    target(self.repo, self.state, date=date, snapshot=self.snapshot)
        self.assertFalse((self.state / "web-review").exists())
        result = bundle(self.repo, self.state, date="2026-08-26", snapshot=self.snapshot)
        self.assertEqual(result["package_count"], 1)

    def assert_order(self, result, ids):
        manifest, files = checked_zip(Path(result["zip_path"]))
        self.assertEqual([row["package_id"] for row in manifest["packages"]], ids)
        self.assertEqual([row["package_id"] for row in json.loads(files["advice.template.json"])["items"]], ids)
        for name in ("personal-summary", "vocab-export"):
            if name + ".template.json" in files:
                template = json.loads(files[name + ".template.json"])
                self.assertEqual(template["package_ids"], ids)
                self.assertEqual([row["package_id"] for row in template["package_coverage"]], ids)

    def test_day_uses_capture_order_and_exact_list_keeps_first_occurrence(self):
        ids = self.captured_ids()
        daily = bundle(self.repo, self.state, date=DAY, snapshot=self.snapshot)
        self.assert_order(daily, ids)
        requested = [ids[2], ids[1], ids[2], ids[0]]
        exact = bundle(self.repo, self.state, package_ids=requested, snapshot=self.snapshot)
        self.assert_order(exact, [ids[2], ids[1], ids[0]])

    def test_zip_and_templates_keep_the_partition_order_on_retry(self):
        ids = self.captured_ids(mixed_offsets=True)
        contract = self.repo / "web-projects/english/ENHANCEMENT_DELIVERABLES.md"
        contract.parent.mkdir(parents=True)
        contract.write_text("Synthetic enhanced delivery")
        result = bundle_parts(self.repo, self.state, date=DAY, snapshot=self.snapshot)
        part, = result["parts"]
        self.assertEqual(part["package_ids"], ids)
        self.assert_order(part, ids)
        with patch("english_pipeline.web_review.day", side_effect=lambda value=None: value or "2026-09-03"):
            self.assertEqual(bundle_parts(self.repo, self.state, date=DAY, snapshot=self.snapshot), result)

    def test_legacy_partial_collection_resumes_its_original_order_prompt_and_identity(self):
        ids = self.captured_ids()
        rows = []
        for pid in ids:
            content = package_files(self.state / "packages" / DAY / pid)
            manifest = json.loads(content["manifest.json"])
            size = sum(map(len, content.values()))  # The synthetic package has only JSON members.
            rows.append({"package_id": pid, "package_sha256": manifest["package_canonical_sha256"],
                         "source_id": "SYNTHETIC", "study_date": DAY, "created_at": manifest["created_at"],
                         "text_bytes": size, "bytes": size, "attachments": 0})
        old_spec = {"rows": rows, "snapshot": self.snapshot, "packing_date": DAY, "reference_files": [],
                    "budgets": {"max_packages": 12, "max_text_bytes": 65536, "max_attachments": 8, "max_bytes": 33554432}}
        old_id = "EN-PARTS-" + object_sha256(old_spec)[:24].upper()
        prompt = f"Earlier instructions for {old_id}\n"
        with patch("english_pipeline.web_review.day", side_effect=lambda value=None: value or "2026-08-29"):
            prior = bundle(self.repo, self.state, package_ids=sorted(ids), snapshot=self.snapshot, part_prompt=prompt)
        frozen = Path(prior["zip_path"]).read_bytes()
        # A crash after copying a ZIP, before persisting the prompt or collection manifest.
        destination = self.fixture.cold_root / "collections" / old_id
        destination.mkdir(parents=True)
        link = self.state / "web-review/collections" / old_id
        link.parent.mkdir(parents=True)
        link.symlink_to(destination, target_is_directory=True)
        (destination / "part-001.zip").write_bytes(frozen)
        result = bundle_parts(self.repo, self.state, date=DAY, snapshot=self.snapshot)
        part, = result["parts"]
        self.assertEqual(result["collection_id"], old_id)
        self.assertEqual(part["bundle_id"], prior["bundle_id"])
        self.assertEqual(Path(part["zip_path"]).read_bytes(), frozen)
        self.assertEqual(Path(part["prompt_path"]).read_text(), prompt)
        self.assertEqual(bundle_parts(self.repo, self.state, date=DAY, snapshot=self.snapshot), result)

    def test_reopen_all_parts_after_the_last_collection_write(self):
        self.captured_ids()
        save = web.immutable
        for limit, member in enumerate(("part-001.zip", "part-002.zip", "part-001-prompt.txt", "manifest.json"), 10):
            def change_after_manifest(path, data):
                save(path, data)
                if path.name == "manifest.json" and path.parent.name.startswith("EN-PARTS-"):
                    target = path.parent / member
                    # ZIP readers tolerate trailing bytes. The handed-off copy must still be exact.
                    target.write_bytes(target.read_bytes() + b" ")

            with self.subTest(member=member), patch.object(web, "immutable", side_effect=change_after_manifest):
                with self.assertRaisesRegex(ValidationError, "readback differs"):
                    bundle_parts(self.repo, self.state, date=DAY, snapshot=self.snapshot,
                                 max_packages=2, max_attachments=limit)

    def test_valid_zip_inventory_cannot_replace_the_expected_selection_or_prompt(self):
        self.captured_ids()
        for limit, changed in enumerate(("order", "hash", "date", "snapshot", "bundle", "prompt"), 20):
            def changed_part(*args, **kwargs):
                receipt = bundle(*args, **kwargs)
                manifest, files = checked_zip(Path(receipt["zip_path"]))
                del files["manifest.json"]
                if changed == "order":
                    manifest["packages"].reverse()
                elif changed == "hash":
                    manifest["packages"][0]["package_sha256"] = "b" * 64
                elif changed == "date":
                    manifest["packages"][0]["study_date"] = "2099-01-01"
                elif changed == "snapshot":
                    manifest["snapshot"]["source_commit"] = "b" * 40
                elif changed == "bundle":
                    manifest["bundle_id"] = "EN-BUNDLE-" + "A" * 24
                else:
                    files["PART_PROMPT.txt"] += b" "
                files["manifest.json"] = canonical_bytes({**manifest, "files": web.inventory(files)})
                payload = web.zipped(files)
                candidate = self.fixture.root / (changed + ".zip")
                candidate.write_bytes(payload)
                return {**receipt, "zip_path": str(candidate), "zip_sha256": bytes_sha256(payload)}

            with self.subTest(changed=changed), patch.object(web, "bundle", side_effect=changed_part):
                with self.assertRaisesRegex(ValidationError, "part identity, coverage or paired prompt"):
                    bundle_parts(self.repo, self.state, date=DAY, snapshot=self.snapshot, max_attachments=limit)

    def test_secondary_registration_failure_preserves_both_causes_and_zip(self):
        self.fixture.capture("registry")
        stream = io.StringIO()
        with patch.object(web, "local_snapshot", return_value=self.snapshot), \
             patch.object(web, "checked_zip", side_effect=ValidationError("synthetic readback error")), \
             patch.object(self.fixture.cold_api, "register_tree", side_effect=OSError("synthetic registry offline")), \
             redirect_stdout(stream):
            rc = web.main(["--repo-root", str(self.repo), "bundle"])
        failure = json.loads(stream.getvalue())
        self.assertEqual((rc, failure["status"], failure["command"]), (2, "FAILED", "bundle"))
        self.assertIn("synthetic readback error", failure["error"])
        self.assertTrue(any("synthetic registry offline" in note for note in failure.get("notes", [])))
        study, = (self.state / "web-review/bundles").glob("*/study.zip")
        self.assertEqual(web.checked_zip(study)[0]["formal_write_count"], 0)
        self.assertFalse((self.state / "web-review/holds").exists())

    def test_single_failure_keeps_the_existing_cli_format(self):
        stream = io.StringIO()
        with patch.object(web, "bundle_parts", side_effect=ValidationError("single synthetic problem")), \
             redirect_stdout(stream):
            rc = web.main(["--repo-root", str(self.repo), "bundle"])
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(stream.getvalue()),
                         {"status": "FAILED", "command": "bundle", "error": "single synthetic problem"})

    def test_project_url_is_local_receipt_data_and_can_change_on_retry(self):
        self.fixture.capture("routing", date=DAY)
        previous = None
        for url in ("https://example.invalid/review", "https://example.invalid/revised", None):
            with patch.dict(os.environ, {"ENGLISH_WEB_PROJECT_URL": url} if url else {}, clear=True):
                result = bundle_parts(self.repo, self.state, date=DAY, snapshot=self.snapshot)
            self.assertEqual(result.pop("web_project_url"), url)
            self.assertNotIn("web_project_url", json.loads(Path(result["manifest_path"]).read_bytes()))
            if previous:
                self.assertEqual(previous, result)
            previous = result
