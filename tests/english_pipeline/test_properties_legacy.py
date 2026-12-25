"""Compatibility and publication properties for synthetic personal summaries."""
import io
import itertools
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from english_pipeline import personal_summary as summaries
from english_pipeline.errors import ValidationError
from english_pipeline.util import canonical_bytes, file_sha256, object_sha256


# The expected classification is specified by the examples, independently of the reader.
EXAMPLES = (
    ("The correct answer is B.", True),
    ("Ｑ２１：Ｄ", True),
    ("正确答案是Ｃ。", True),
    ("Correct answer format.", False),
    ("Q21: Context clues", False),
)
FIELDS = ("teaching_hint", "first_attempt", "correction", "locators")


class LegacySummaryProperties(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name).resolve()
        self.state = self.repo / "intake"
        self.root = self.state / "personal-summary"
        article = self.repo / "articles/source.json"
        article.parent.mkdir()
        article.write_bytes(canonical_bytes({"origin": "Synthetic source", **{text: "Excerpt" for text, _ in EXAMPLES}}))
        self.ref = {"path": "articles/source.json", "sha256": file_sha256(article), "locator": "/origin"}

    def record(self, name, *, protected=False, count=1):
        episodes = [{"episode_id": f"{name}-{i}", "study_date": f"2025-01-0{i}",
                     "source_id": "ARTICLE-A", "question_id": f"Q2{i}", "unit_id": f"Q2{i}-STEM",
                     "first_attempt": f"Attempt[{name}-{i}]", "correction": "Check the noun.",
                     "later_observation": "No follow-up.", "evidence": [dict(self.ref)]}
                    for i in range(1, count + 1)]
        return {"key": f"word:{name}", "aliases": [f"word:alias-{name}"],
                "visibility": "protected" if protected else "answer_free",
                "teaching_hint": f"Hint[{name}]", "episodes": episodes}

    def publish(self, *records):
        return summaries.publish_personal_summaries(
            self.repo, self.state, {"schema_version": summaries.SCHEMA, "records": list(records)},
            bootstrap_existing_formal=True)

    def read(self, keys, review, view="full"):
        # Omit the view for callers using the original full-response signature.
        options = {} if view == "full" else {"view": view}
        response = summaries.query_personal_summary(self.state, keys=keys, question_review=review, **options)
        self.assertEqual(response["formal_write_count"], 0)
        self.assertLessEqual(len(canonical_bytes(response)), 8192)
        return response

    def protected_fixture(self):
        records = [self.record("single", protected=True), self.record("multiple", protected=True, count=2)]
        self.publish(self.record("ordinary"), *records)
        return records

    def check_switch(self, records, *, active, projected, views):
        for record, alias, review, view in itertools.product(records, (False, True), (False, True), views):
            name = record["aliases"][0] if alias else record["key"]
            with self.subTest(active=active, projected=projected, name=name, review=review, view=view):
                result = self.read(["word:ordinary", name], review, view)
                permitted = review and not active
                keys = ["word:ordinary"] + ([record["key"]] if permitted else [])
                self.assertEqual([item["key"] for item in result["matched"]], keys)
                payload = canonical_bytes(result)
                self.assertIn(b"Attempt[ordinary-1]", payload)
                self.assertEqual(record["teaching_hint"].encode() in payload, permitted)
                for episode in record["episodes"]:
                    expected = permitted and (view == "full" or episode == record["episodes"][-1])
                    self.assertEqual(episode["first_attempt"].encode() in payload, expected)

    def test_default_boolean_with_and_without_activation_marker(self):
        records = self.protected_fixture()
        self.check_switch(records, active=False, projected=False, views=["full"])
        # An existing activation marker still matters when no projection is available.
        memory = self.state / "memory"
        memory.mkdir(exist_ok=True)
        (memory / "enabled.json").write_bytes(canonical_bytes({"enabled": True}))
        self.check_switch(records, active=True, projected=False, views=["full"])

    def test_real_activation_and_scoped_read_do_not_grant_legacy_access(self):
        from english_pipeline import memory_cli, memory_query, memory_store

        records = self.protected_fixture()
        memory_store.build_memory_projection(self.repo, self.state)
        self.check_switch(records, active=False, projected=True, views=["full", "teaching"])
        with redirect_stdout(io.StringIO()) as output:
            code = memory_cli.main(["build-memory-index", "--repo-root", str(self.repo),
                                    "--state-dir", str(self.state), "--enable"])
        self.assertEqual(code, 0, output.getvalue())
        self.assertIs(json.loads(output.getvalue())["activation"]["enabled"], True)
        self.check_switch(records, active=True, projected=True, views=["full", "teaching"])

        for record, alias, question in itertools.product(records, (False, True), ("Q21", "Q22")):
            name = record["aliases"][0] if alias else record["key"]
            with self.subTest(scoped_read=name, question=question):
                options = {"keys": [name], "source_id": "ARTICLE-A", "question_id": question, "view": "history"}
                allowed = memory_query.query_memory_context(self.repo, self.state, **options,
                                                            unlocked_question_ids=[question])
                wanted = [e["episode_id"] for e in record["episodes"] if e["question_id"] == question]
                delivered = [e["episode_id"] for p in allowed["matched"] for e in p["episodes"]]
                self.assertEqual(delivered, wanted)
                self.assertFalse(self.read([name], True)["matched"])
                self.assertFalse(self.read([name], True, "teaching")["matched"])
                self.assertFalse(memory_query.query_memory_context(self.repo, self.state, **options)["matched"])

    @staticmethod
    def place(record, field, text):
        episode = record["episodes"][0]
        if field == "teaching_hint":
            record[field] = text
        elif field == "locators":
            # Both JSON pointers exist in the hashed source document.
            episode["evidence"][0]["locators"] = ["/origin", "/" + text]
        else:
            episode[field] = text

    def test_publisher_checks_content_before_exposing_keys_and_aliases(self):
        self.publish(self.record("stable"))
        current = self.root / "current.json"
        cases = itertools.product(FIELDS, EXAMPLES, (False, True))
        for i, (field, (text, signal), protected) in enumerate(cases):
            with self.subTest(field=field, text=text, protected=protected):
                record = self.record(f"item-{i}", protected=protected)
                self.place(record, field, text)
                keys = ["word:stable", record["key"], *record["aliases"]]
                if signal and not protected:
                    before = current.read_bytes()
                    with self.assertRaises(ValidationError):
                        self.publish(record)
                    self.assertEqual(current.read_bytes(), before)
                    self.assertEqual([p["key"] for p in self.read(keys, True)["matched"]], ["word:stable"])
                    continue

                self.assertEqual(self.publish(record)["updated_keys"], [record["key"]])
                result = self.read(keys, False)
                expected = ["word:stable"] + ([] if protected else [record["key"]])
                self.assertEqual([p["key"] for p in result["matched"]], expected)
                # A positive read verifies that a protected publication really exists.
                by_alias, = self.read(record["aliases"], True)["matched"]
                self.assertEqual(by_alias["key"], record["key"])
                self.assertEqual(by_alias["teaching_hint"], record["teaching_hint"])

    def test_publication_distinguishes_source_roles_without_a_literal_verdict(self):
        # Identical neutral file bytes, different artifact roles or question binding.
        roles = (("word", "answer-key.md", True, True),
                 ("word", "answer-keyboard.md", True, False),
                 ("word", "exam-reading-analysis.md", True, True),
                 ("word", "exam-reading-guide.md", True, False),
                 ("option_type", "notes.md", True, True),
                 ("option_type", "notes.md", False, False))
        for i, ((kind, filename, bound, restricted), protected) in enumerate(itertools.product(roles, (False, True))):
            with self.subTest(kind=kind, filename=filename, bound=bound, protected=protected):
                source = self.repo / "articles" / filename
                source.write_bytes(b"Synthetic context.\n")
                record = self.record(f"role-{i}", protected=protected)
                record["key"] = f"{kind}:role-{i}"
                episode = record["episodes"][0]
                episode["evidence"] = [{"path": f"articles/{filename}", "sha256": file_sha256(source),
                                        "locator": "lines/1-1"}]
                if not bound:
                    episode.pop("question_id")
                    episode["unit_id"] = "S01"
                if restricted and not protected:
                    with self.assertRaises(ValidationError):
                        self.publish(record)
                    self.assertFalse(self.read(record["aliases"], True)["matched"])
                else:
                    self.publish(record)
                    self.assertEqual(bool(self.read(record["aliases"], False)["matched"]), not protected)
                    self.assertEqual(self.read(record["aliases"], True)["matched"][0]["key"], record["key"])

    def test_legacy_reader_rechecks_preexisting_mislabelled_objects(self):
        # Simulate old-format objects written before the publisher rejected these labels.
        records = [self.record("ordinary")]
        for field in FIELDS:
            record = self.record(field)
            self.place(record, field, EXAMPLES[0][0])
            records.append(record)
        objects = self.root / "objects"
        objects.mkdir(parents=True)
        routes = {}
        for record in records:
            stored = {**record, "schema_version": summaries.SCHEMA}
            digest = object_sha256(stored)
            (objects / f"{digest}.json").write_bytes(canonical_bytes(stored))
            for name in [record["key"], *record["aliases"]]:
                routes[summaries.key_hash(name)] = {"key": record["key"], "sha256": digest}
        (self.root / "current.json").write_bytes(canonical_bytes({"schema_version": summaries.INDEX, "routes": routes}))

        for alias, review in itertools.product((False, True), repeat=2):
            with self.subTest(aliases=alias, review=review):
                names = [r["aliases"][0] if alias else r["key"] for r in records]
                response = self.read(names, review)
                self.assertEqual([p["key"] for p in response["matched"]], ["word:ordinary"])
                self.assertIn(b"Attempt[ordinary-1]", canonical_bytes(response))
                self.assertNotIn(EXAMPLES[0][0].encode(), canonical_bytes(response))
