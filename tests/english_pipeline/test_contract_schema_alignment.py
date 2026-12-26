"""Compare conditional schema fields with receipts from isolated local entrypoints."""
import os
from pathlib import Path
import re
import socket
import unittest
from unittest.mock import patch

from english_pipeline import cli
from english_pipeline.local_review import local_authorization
from english_pipeline.nightly import freeze_nightly
from english_pipeline.packages import create_conversation_package
from english_pipeline.publication import LOCAL_QUALITY_POLICY
from english_pipeline.reading_followups import CONTRACT
from english_pipeline.util import load_json
from tests.english_pipeline import test_direct_packages as fixtures


SCHEMAS = Path(__file__).resolve().parents[2] / "schema" / "english_pipeline"
DAY = "2026-08-27"


class ContractSchemaAlignment(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.DirectConversationPackageTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.fx.root)}, clear=True))
        for owner, name in ((socket.socket, "connect"), (socket, "getaddrinfo")):
            self.enterContext(patch.object(owner, name, side_effect=AssertionError("offline fixture")))
        self.freeze_schema = load_json(SCHEMAS / "freeze-receipt-v1.schema.json")
        self.manifest_schema = load_json(SCHEMAS / "nightly-manifest-v3.schema.json")

    def freeze(self):
        receipt = cli.run(cli.build_parser().parse_args([
            "freeze-nightly", "--date", DAY, "--repo-root", str(self.fx.repo),
            "--state-dir", str(self.fx.state),
        ]))
        return receipt, load_json(Path(receipt["manifest"]))

    def test_local_freeze_binds_a_single_review_and_the_next_command(self):
        create_conversation_package(self.fx.state, self.fx._request("local-reading", resolved=True))
        receipt, manifest = self.freeze()
        review_id = receipt["local_review_id"]
        self.assertEqual(manifest["local_review_id"], review_id)
        self.assertEqual(local_authorization(self.fx.state, review_id)["local_review_id"], review_id)
        for schema in (self.freeze_schema, self.manifest_schema):
            rule = schema["properties"]["local_review_id"]
            self.assertEqual(rule["type"], "string")
            pattern = re.compile(rule["pattern"])
            for candidate in (review_id, review_id[:-1], review_id + "A", review_id + "\n",
                              "X" + review_id, review_id[:-1] + "G", review_id[:-1] + "a",
                              review_id.replace("LOCAL-", "")):
                with self.subTest(schema=schema["title"], candidate=candidate):
                    accepts = bool(pattern.search(candidate)) and len(candidate) <= rule["maxLength"]
                    self.assertEqual(accepts, candidate == review_id)
            self.assertEqual(schema["dependentSchemas"]["local_review_id"]["properties"]["status"],
                             {"const": receipt["status"]})
        self.assertEqual(self.freeze_schema["properties"]["next_action"], {"const": receipt["next_action"]})
        self.assertEqual(receipt["next_action"], "author-local-day")
        self.assertEqual(self.freeze_schema["dependentRequired"]["local_review_id"], ["next_action"])
        self.assertEqual(self.freeze_schema["dependentRequired"]["next_action"], ["local_review_id"])
        self.assertCountEqual(self.manifest_schema["not"]["required"], ["local_review_id", "web_review_id"])

    def test_reference_reading_can_require_followup_without_local_review(self):
        request = self.fx._request("reference-reading", resolved=True)
        request["source"]["reference_id"] = "EXAM-READING-2018-T4"
        create_conversation_package(self.fx.state, request)
        _, manifest = freeze_nightly(self.fx.state, self.fx.repo, study_date=DAY)
        self.assertNotIn("local_review_id", manifest)
        self.assertEqual(manifest["reading_followup_contract"], CONTRACT)
        self.assertEqual(self.manifest_schema["properties"]["reading_followup_contract"],
                         {"const": manifest["reading_followup_contract"]})
        followup = self.manifest_schema["dependentSchemas"]["reading_followup_contract"]
        self.assertEqual(followup, {"properties": {"status": {"const": manifest["status"]}}})

    def test_empty_freeze_omits_optional_metadata(self):
        receipt, manifest = self.freeze()
        for schema, document, extra in ((self.freeze_schema, receipt, "next_action"),
                                        (self.manifest_schema, manifest, "reading_followup_contract")):
            self.assertEqual(document["status"], "NOOP")
            self.assertTrue({"local_review_id", extra}.isdisjoint(document))
            self.assertTrue({"local_review_id", extra}.isdisjoint(schema["required"]))
            self.assertIs(schema["additionalProperties"], False)

    def test_readback_policy_is_optional_and_only_emitted_on_apply(self):
        case = self.fx._completed_receipt_fixture(self.fx.root / "writer", "schema-apply")
        applied = load_json(case["writer_receipt_path"])
        preflight = load_json(Path(applied["support_preflight_receipt_path"]))
        dry = load_json(Path(preflight["dry_run_receipt_path"]))
        self.assertEqual((dry["mode"], applied["mode"]), ("dry_run", "apply"))
        self.assertNotIn("local_quality_policy", dry)
        self.assertEqual(applied["local_quality_policy"], LOCAL_QUALITY_POLICY)
        schema = load_json(SCHEMAS / "apply-receipt-v1.schema.json")
        self.assertIs(schema["additionalProperties"], False)
        self.assertNotIn("local_quality_policy", schema["required"])
        self.assertEqual(schema["properties"]["local_quality_policy"], {"const": applied["local_quality_policy"]})
        policy = schema["dependentSchemas"]["local_quality_policy"]
        self.assertEqual(policy["properties"]["mode"], {"const": applied["mode"]})
