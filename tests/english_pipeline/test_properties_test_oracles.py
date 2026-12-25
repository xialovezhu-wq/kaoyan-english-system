"""Synthetic checks for evidence identity across capture, summaries and web review."""
import copy
import json
import tempfile
import unittest
from itertools import product
from pathlib import Path

from english_pipeline.constants import MASTER_HEADER, MASTERED_HEADER
from english_pipeline.errors import IdempotencyConflict, ValidationError
from english_pipeline.learning_state import formal_versions
from english_pipeline.memory_query import query_memory_context
from english_pipeline.memory_store import build_memory_projection
from english_pipeline.packages import create_conversation_package, validate_evidence_refs
from english_pipeline.personal_summary import SCHEMA, publish_personal_summaries
from english_pipeline.summary_source_review import REVIEW_SCHEMA
from english_pipeline.util import canonical_bytes, file_sha256, load_json, object_sha256
from english_pipeline.web_review import (
    approve_return, bundle_parts, checked_zip, inventory, prepare_day, prepare_return, run_day, zipped,
)
from scripts.build_english_web_return import build
from tests.english_pipeline.cold_fixture import install_cold_fixture


class EvidenceOracleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.state = self.repo / "intake"

    def request(self, name, stamp, source="SAMPLE", unit="S01"):
        return dict(capture_mode="independent_unit", idempotency_key=name, segment_key=name,
                    thread_ref="generated-" + name, occurred_at=stamp,
                    source=dict(source_id=source, source_hash="c" * 64, sentence_id=unit,
                                source_sentence="They checked the list.", source_kind="article",
                                answer_exposure="answer_free", review_route="web"),
                    conversation=[dict(role="user", content="I checked the list."),
                                  dict(role="assistant", content="Review the verb.")])

    def freeze(self, request):
        root, receipt = create_conversation_package(self.state, request)
        binding = {key: receipt[key] for key in ("package_id", "package_sha256")}
        return root, binding, [{**binding, "path": str(root)}]

    def assert_invalid_evidence(self, refs, docs):
        # A malformed reference must not be classified as a retryable capture.
        with self.assertRaises(ValidationError) as caught:
            validate_evidence_refs(refs, docs)
        self.assertIs(type(caught.exception), ValidationError)

    def test_structured_source_preserves_scalar_types_and_rejects_nonfacts(self):
        request = self.request("facts", "2024-02-28T16:00:00Z")
        facts = [False, 0, 1.5, "zero"]
        values = facts + ["", None, [], {}]
        request["source"]["terms/a~b"] = values
        root, binding, docs = self.freeze(request)
        original = (root / "source.json").read_bytes()
        for index, expected in enumerate(values):
            pointer = f"source.json#/identity/terms~1a~0b/{index}"
            ref = dict(binding, kind="source_text", pointer=pointer)
            with self.subTest(index=index):
                if index < len(facts):
                    result, = validate_evidence_refs([ref], docs)
                    self.assertIs(type(result["value"]), type(expected))
                    self.assertEqual(result["value"], expected)
                    self.assertEqual(result["binding"], dict(
                        ref, resolved_type="source_value", resolved_role="source_text",
                        resolved_node_sha256=object_sha256(expected)))
                else:
                    self.assert_invalid_evidence([ref], docs)
        # Equal-looking Python values still describe distinct captured JSON.
        for index, replacement in ((0, 0), (1, False)):
            changed = copy.deepcopy(request)
            changed["source"]["terms/a~b"][index] = replacement
            with self.subTest(index=index, replace=True), self.assertRaises(IdempotencyConflict):
                create_conversation_package(self.state, changed)
        self.assertEqual((root / "source.json").read_bytes(), original)

    def test_mixed_role_evidence_keeps_kinds_and_tags_local_to_each_node(self):
        request = self.request("roles", "2024-02-29T10:00:00+08:00")
        cases = [("assistant", False), ("user", True), ("assistant", True), ("user", False)]
        request["conversation"] = [
            dict(role=role, content="Identical wording.", message_id=f"m{i}",
                 metadata={"evidence_tags": ["independent_correct_use"] if tagged else []})
            for i, (role, tagged) in enumerate(cases)
        ]
        _, binding, docs = self.freeze(request)
        lead = dict(binding, pointer="conversation.json#/messages/1", kind="user_message")
        allowed = {"user_message": {1, 3}, "assistant_message": {0, 2}, "independent_correct_use": {1}}
        for i, kind in product(range(len(cases) + 1), allowed):
            ref = dict(binding, pointer=f"conversation.json#/messages/{i}", kind=kind)
            with self.subTest(index=i, kind=kind):
                if i not in allowed[kind]:
                    self.assert_invalid_evidence([lead, ref], docs)
                    continue
                first, selected = validate_evidence_refs([lead, ref], docs)
                self.assertEqual(first["value"]["message_id"], "m1")
                self.assertEqual(selected["value"]["message_id"], f"m{i}")
                self.assertEqual(selected["binding"]["resolved_role"], cases[i][0])
                self.assertEqual(selected["binding"]["kind"], kind)

    def test_identical_attachment_bytes_do_not_make_the_roles_interchangeable(self):
        roles = ("question_image", "solution_image", "explanation_image", "user_work_image",
                 "source_article_image", "other_attachment")
        image = self.root / "sample.svg"
        image.write_text('<svg xmlns="http://www.w3.org/2000/svg"><text>Sample</text></svg>')
        request = self.request("attachments", "2024-02-28T23:00:00+08:00")
        request["attachments"] = [dict(path=str(image), role=role) for role in roles]
        _, binding, docs = self.freeze(request)
        for i, kind in product(range(len(roles)), roles):
            ref = dict(binding, kind=kind, pointer=f"manifest.json#/attachments/{i}")
            with self.subTest(index=i, kind=kind):
                if roles[i] != kind:
                    self.assert_invalid_evidence([ref], docs)
                else:
                    row, = validate_evidence_refs([ref], docs)
                    self.assertEqual(row["binding"]["resolved_role"], kind)
                    self.assertEqual(row["value"]["attachment_id"], f"ATT-{i + 1:03d}")

    def test_grouped_message_roles_survive_publication_and_audit(self):
        source = self.repo / "sample/conversation.json"
        source.parent.mkdir(parents=True)
        messages = [dict(role=role, content=f"Original turn {i}.")
                    for i, role in enumerate(("assistant", "assistant", "user", "user", "assistant"))]
        source.write_bytes(canonical_bytes({"messages": messages}))
        origin = dict(path="sample/conversation.json", sha256=file_sha256(source))
        expected = {}
        records = []
        for i, (reply, learner, suffix) in enumerate(product((0, 4), (2, 3), ("", "/content"))):
            key = f"word:case{i}"
            locators = [f"/messages/{n}{suffix}" for n in sorted((reply, learner))]
            expected[key] = (locators, messages[learner]["content"], messages[reply]["content"])
            records.append(dict(key=key, visibility="answer_free", teaching_hint="Check the original.",
                                episodes=[dict(episode_id=f"e{i}", study_date="2024-02-29",
                                               first_attempt=messages[learner]["content"],
                                               correction=messages[reply]["content"], later_observation="Unknown.",
                                               evidence=[dict(origin, locators=locators)])]))
        document = dict(schema_version=SCHEMA, records=records)
        reviewed = [f"/messages/{i}{suffix}" for i in range(len(messages)) for suffix in ("", "/content")]
        manifest = dict(schema_version=REVIEW_SCHEMA, purpose="explicit_summary_maintenance",
                        summary_input_sha256=object_sha256(document),
                        sources=[dict(origin, kind="learner_dialogue", study_dates=["2024-02-29"], locators=reviewed)])
        for pair in (["/messages/0", "/messages/4/content"], ["/messages/2", "/messages/99"]):
            invalid = copy.deepcopy(document)
            invalid["records"][-1]["episodes"][0]["evidence"][0]["locators"] = pair
            with self.subTest(pair=pair), self.assertRaises(ValidationError):
                publish_personal_summaries(self.repo, self.state, invalid,
                                           source_review=dict(manifest, summary_input_sha256=object_sha256(invalid)))
            self.assertFalse((self.state / "personal-summary/current.json").exists())
        publish_personal_summaries(self.repo, self.state, document, source_review=manifest)
        build_memory_projection(self.repo, self.state)
        for key, (locators, attempt, correction) in expected.items():
            with self.subTest(key=key):
                result = query_memory_context(self.repo, self.state, keys=[key], view="audit")
                point, = result["matched"]
                ref, = point["sources"]
                self.assertEqual(ref["locators"], locators)
                self.assertEqual(ref["locator_status"], "verified")
                self.assertEqual(ref["sha256"], origin["sha256"])
                episode, = point["episodes"]
                self.assertEqual((episode["first_attempt"], episode["correction"]), (attempt, correction))
        self.assertEqual(len(expected), 8)

    def test_structured_locator_groups_distinguish_missing_from_unresolved(self):
        source = self.repo / "articles/nested.json"
        source.parent.mkdir(parents=True)
        source.write_bytes(canonical_bytes({"sets/a": [{"row~1": ["left", "right"]}]}))
        origin = dict(path="articles/nested.json", sha256=file_sha256(source), snapshot_pointer="/sets~1a/0")
        first = ("/row~01/0", "/row~01/2", "unindexed-section")
        second = ("/row~01/1", "/missing", "legacy-label")
        expected = (("verified", "conflict", "coverage_limited"),
                    ("conflict", "conflict", "conflict"),
                    ("coverage_limited", "conflict", "coverage_limited"))
        records = []
        for a, b in product(range(3), repeat=2):
            records.append(dict(key=f"word:cell{a}{b}", visibility="answer_free", teaching_hint="Check the item.",
                                episodes=[dict(episode_id=f"row{a}{b}", study_date="2024-02-29",
                                               first_attempt="A sample.", correction="Revision.",
                                               later_observation="Unknown.",
                                               evidence=[dict(origin, locators=[first[a], second[b]])])]))
        publish_personal_summaries(self.repo, self.state, dict(schema_version=SCHEMA, records=records),
                                   bootstrap_existing_formal=True)
        result = build_memory_projection(self.repo, self.state)
        self.assertEqual(result["counts"]["safe_point_count"], 4)
        for a, b in product(range(3), repeat=2):
            with self.subTest(first=a, second=b):
                row = query_memory_context(self.repo, self.state, keys=[f"word:cell{a}{b}"], view="audit")
                if expected[a][b] == "conflict":
                    self.assertEqual(row["matched"], [])
                    self.assertIn("locator_invalid", row["conflicts"][0]["issues"])
                else:
                    point, = row["matched"]
                    self.assertEqual(point["audit"]["status"], expected[a][b])
                    self.assertEqual(point["sources"][0]["locator_status"], "verified" if a == b == 0 else "unresolved")

    def make_shards(self):
        install_cold_fixture(self, self.root)
        bank = self.repo / "bank"
        bank.mkdir(parents=True)
        for filename, header in (("master_bank.csv", MASTER_HEADER), ("mastered_items.csv", MASTERED_HEADER)):
            (bank / filename).write_text(",".join(header) + "\n")
        (bank / "sentence_patterns.md").write_text("# Patterns\n")
        before = formal_versions(self.repo)
        stamps = (
            ("2024-02-28T16:00:00Z", "2024-02-29"),
            ("2024-02-28T15:59:59Z", "2024-02-28"),
            ("2024-02-28T00:00:00+08:00", "2024-02-28"),
        )
        originals = {}
        for article in ("north", "south"):
            for i, (stamp, day) in enumerate(stamps):
                unit = f"S{i + 1:02}"
                _, receipt = create_conversation_package(self.state, self.request(article + unit, stamp, article, unit))
                originals[receipt["package_id"]] = (article, day, receipt["package_sha256"])
        parts = {}
        for version in ("a" * 40, "b" * 40):
            snapshot = dict(source_commit=version, snapshot_id=version, publication_target="local",
                            formal_version=object_sha256(before))
            batch = bundle_parts(self.repo, self.state, snapshot=snapshot, package_ids=list(reversed(originals)),
                                 max_packages=3)
            self.assertEqual(batch["part_count"], 2)
            for part in batch["parts"]:
                study = Path(part["zip_path"])
                manifest, files = checked_zip(study)
                prompt = files["PART_PROMPT.txt"].decode()
                self.assertIn(version, prompt)
                self.assertIn(batch["collection_id"], prompt)
                self.assertEqual(manifest["snapshot"], snapshot)
                article = part["source_id"]
                expected = {pid: values for pid, values in originals.items() if values[0] == article}
                self.assertEqual({p["package_id"]: (p["source_id"], p["study_date"], p["package_sha256"])
                                  for p in manifest["packages"]}, expected)
                advice = json.loads(files["advice.template.json"])
                advice["items"].reverse()
                for item in advice["items"]:
                    item.update(decision="skip", reason="No new entry.")
                path = self.root / "advice.json"
                path.write_bytes(canonical_bytes(advice))
                out = build(study, path, self.root / f"{part['bundle_id']}.zip")
                parts[version, article] = checked_zip(out)
        self.assertEqual(len(parts), 4)
        return before, originals, parts

    def test_well_formed_returns_cannot_borrow_sibling_or_snapshot_bindings(self):
        before, _, parts = self.make_shards()
        # Use real sibling and version identities. Swapping dates also preserves the set of days.
        for (version, article), (manifest, files) in parts.items():
            other_version, = {v for v, _ in parts} - {version}
            other_article, = {a for _, a in parts} - {article}
            for change in ("sibling_zip", "older_or_newer_zip", "snapshot", "dates"):
                wrong = manifest.copy()
                advice = json.loads(files["advice.json"])
                if change == "dates":
                    rows = advice["items"]
                    first = rows[0]
                    other = next(row for row in rows if row["study_date"] != first["study_date"])
                    first["study_date"], other["study_date"] = other["study_date"], first["study_date"]
                elif change == "snapshot":
                    wrong["source_commit"] = advice["source_commit"] = other_version
                else:
                    sibling = (version, other_article) if change == "sibling_zip" else (other_version, article)
                    wrong["input_zip_sha256"] = parts[sibling][0]["input_zip_sha256"]
                content = {"advice.json": canonical_bytes(advice)}
                wrong["files"] = inventory(content)
                content["manifest.json"] = canonical_bytes(wrong)
                bad = self.root / "invalid.zip"
                bad.write_bytes(zipped(content))
                with self.subTest(version=version, article=article, change=change):
                    checked_zip(bad)
                    with self.assertRaises(ValidationError):
                        prepare_return(self.repo, self.state, bad)
        self.assertFalse(any((self.state / "web-review/returns").glob("*")))
        self.assertEqual(formal_versions(self.repo), before)

    def test_shards_keep_original_local_dates_and_versions_with_reordered_advice(self):
        before, originals, parts = self.make_shards()
        for (version, article), (manifest, _) in parts.items():
            with self.subTest(version=version, article=article):
                result = prepare_return(self.repo, self.state, self.root / f"{manifest['bundle_id']}.zip")
                review = load_json(Path(result["review_template"]))
                for item in review["items"]:
                    item["local_decision"] = "accepted"
                path = self.root / "decision.json"
                path.write_bytes(canonical_bytes(review))
                approved = approve_return(self.repo, self.state, path)
                self.assertEqual(approved["daily_dates"], ["2024-02-28", "2024-02-29"])
                expected = {pid: day for pid, (src, day, _) in originals.items() if src == article}
                self.assertCountEqual([(pid, r["study_date"]) for r in approved["supplements"]
                                       for pid in r["original_package_ids"]], expected.items())
                review_id = approved["review_id"]
                day = "2024-02-28"
                prepared = prepare_day(self.repo, self.state, review_id, day)
                actions = load_json(Path(prepared["actions_path"]))["actions"]
                first_day = [pid for pid, date in expected.items() if date == day]
                bound = [(ref["package_id"], ref["kind"], action["event"]["source_commit"])
                         for action in actions for ref in action["evidence_refs"] if ref["package_id"] in originals]
                self.assertCountEqual(bound, [(pid, "user_message", version) for pid in first_day])
                dry = run_day(self.repo, self.state, review_id, day)
                self.assertEqual((dry["status"], dry["study_date"]), ("DRY_RUN_VALID", day))
                self.assertCountEqual([pid for pid in dry["package_ids"] if pid in originals], first_day)
        self.assertEqual(formal_versions(self.repo), before)
