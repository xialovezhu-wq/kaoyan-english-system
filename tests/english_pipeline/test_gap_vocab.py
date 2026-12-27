"""Synthetic reading-practice and closed-package vocabulary contracts."""
from contextlib import closing, nullcontext, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline import reading_to_writing as practice, sentence_support, writing_common, writing_themes
from english_pipeline.errors import SourceHashMismatch, ValidationError
from english_pipeline.packages import create_conversation_package
from english_pipeline.util import atomic_write_json, load_json, text_sha256
from english_pipeline.vocab_handoff import create_vocab_handoff, rank_handoff
from tests.english_pipeline import test_vocab_handoff as fixtures
from tests.english_pipeline.test_properties_formal_receipts import snapshot


class PracticeTargets(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE meta(name, value);
            INSERT INTO meta VALUES ('source_version', 'synthetic');
            CREATE TABLE forms(surface, lemma);
            CREATE TABLE terms(item, mode, hits, papers, years, gloss);
            INSERT INTO terms VALUES ('we','lemma',3,3,'{}','[]'),('read','lemma',8,2,'{}','[]'),
                ('books','lemma',12,1,'{}','[]'),('read books','lemma',14,1,'{}','[]');
        """)
        self.enterContext(patch.object(writing_common, "table", return_value=nullcontext(self.db)))

    def test_current_prediction_runs_bank_checks_and_preserves_per_span_counts(self):
        from tests.english_pipeline.test_reading_counts import ReadingEvidenceTests

        fixture = ReadingEvidenceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.repo = fixture.repo
        self.db.execute("UPDATE meta SET value='fixture' WHERE name='source_version'")
        with closing(sqlite3.connect(fixture.path)) as db, db:
            db.execute("UPDATE units SET surface_text='books', lemma_text='book', text='Books.' "
                       "WHERE id='2010-I:p-section2-part-a-1-2'")
        task = dict(prompt_zh="请说明我们做了什么。", reference_en="We read books.", targets=[],
                    prediction_id="F27-X", theme_items=[dict(id="F27-A", span="read"), dict(id="F27-B", span="books")])
        terms = {row["id"]:dict(id=row["id"], en=row["span"], zh=("读", "书")[i], page=1, layer="core")
                 for i, row in enumerate(task["theme_items"])}
        atomic_write_json(self.repo / writing_themes.BOOK, {"groups":[], "sha256":"a"*64})
        atomic_write_json(self.repo / writing_themes.writing_forecast.CATALOG, {
            "directions":{"F27-X":{"id":"F27-X", "term_ids":list(terms)}}, "terms":terms,
            "source":{"sha256":"a"*64}, "rotation":["F27-X"], "effective_from":"2026-01-01"})
        checks = []
        _, result = practice.bind_variant(self.repo, task, "sentence", checks=checks)
        self.assertEqual([row["reading_exact"]["hits"] for row in checks], [0, 1])
        self.assertEqual([row["span"] for row in result["theme_items"]], ["read", "books"])
        self.assertNotIn("reading_exact", str(result["theme_items"]))
        single = dict(task, theme_items=task["theme_items"][:1])
        with self.assertRaises(ValidationError):
            practice.bind_variant(self.repo, single, "sentence")
        del single["prediction_id"]
        _, other = practice.bind_variant(self.repo, single, "sentence")
        self.assertEqual(other["theme_items"], result["theme_items"][:1])

    def test_unverified_catalog_cannot_exempt_a_phrase_from_common_table(self):
        task = dict(prompt_zh="请说明我们做了什么。", reference_en="We read books.", targets=[],
                    phrases=["we read"], theme_items=[dict(id="F27-A", span="We read")])
        selected = [dict(task["theme_items"][0], printed_form="we read", source_check="catalog_only")]
        with patch.object(writing_themes, "reference_targets", return_value=(selected, [])):
            with self.assertRaises(ValidationError):
                practice.bind_variant(self.repo, task, "sentence")


class ClosedSupport(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.VocabHandoffTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.contract = self.f.fixture._volume_contract()

    def capture(self, key, hour, text, mid="same-original", thread="t", prefix=False, metadata=None):
        f = self.f
        messages = [dict(role="user", message_id=mid, content=text, metadata=metadata),
                    dict(role="assistant", content="A note.")]
        if prefix:
            messages.insert(0, dict(role="user", message_id="other", content="Another answer."))
        _, receipt = create_conversation_package(f.state, dict(
            idempotency_key=key, segment_key=key, thread_ref=thread, capture_mode="independent_unit",
            occurred_at=f"2026-09-13T{hour:02}:00:00+08:00", conversation=messages,
            source=dict(source_id=f.source_id, source_hash=f.source_hash, source_article=f.article_path,
                        source_kind="article", answer_exposure="answer_free", review_route="local",
                        sentence_id="S01", source_sentence="A source sentence.")))
        return receipt["package_id"]

    def prepare(self, *, second=None, first_text="first translation"):
        f = self.f
        self.old = self.capture("first", 9, first_text)
        if second is not None:
            self.new = self.capture("second", 10, "later translation", **second)
        provider = f.fixture._actions_provider(set())

        def with_candidate(day, path, manifest):
            actions = provider(day, path, manifest)
            support = actions.with_name(manifest["batch_id"] + ".support.json")
            proposal = load_json(support)
            for row in proposal["records"]:
                if row["package_id"] == self.old:
                    row["vocabulary_candidates"] = [dict(item="source", kind="word", evidence_ref_indexes=[0])]
            atomic_write_json(support, proposal)
            return actions

        with patch.object(f.fixture, "_actions_provider", return_value=with_candidate):
            f._apply_plan(archive_contract=self.contract)
        handoff = create_vocab_handoff(f.repo, f.state, source_id=f.source_id, archive_contract=self.contract)
        self.path = Path(handoff["handoff_path"])
        self.query = sentence_support.query_sentence_support(f.state, source_id=f.source_id, sentence_id="S01")
        record = self.query["records"][0]["record"]
        binding = record["vocabulary_candidates"][0]["evidence_refs"][0]
        self.support = dict(support_key=record["support_key"], evidence_ref=binding)
        self.ref = dict(item="source", package_id=self.old, message=0, quote=first_text, support=self.support)
        self.choice = dict(priority="B", occurrence=0, meaning="origin", bank_id=None, review_note="Check the noun.")
        self.submission = dict(handoff_id=handoff["handoff_id"], observations={"term": self.ref},
                               choices={"term": self.choice})

    def check(self):
        return rank_handoff(self.f.repo, self.f.state, self.path, self.submission, archive_contract=self.contract)

    def prepare_example(self, *, second=None, references=True):
        from tests.english_pipeline import test_example_evidence as examples

        self.prepare(second=second, first_text="I meant a reliable source of information.")
        if references:
            # Use the local selector and current handoff. Only its preverified graph is a synthetic fixture.
            bank = examples.ExampleEvidence()
            self.addCleanup(bank.doCleanups)
            bank.setUp()
            bank.root = self.f.repo
            bank.vocabulary[0]["normalized"] = "a reliable source"
            bank.entries[0]["normalized"] = "source"
            bank.inputs()
            self.nodes = bank.nodes
        sentence = "It has become clear that a reliable source helps readers check the facts before sharing them."
        self.choice["example"] = dict(examples.PROPOSAL, example=sentence, pos="noun",
            translation="可靠的来源能帮助读者在分享前核对事实。", structure_breakdown="It has become clear that …",
            naturalness_check=dict(status="passed", example_sha256=text_sha256(sentence),
                                   reason="Source identifies where the information comes from in this clause."))
        return sentence

    def rank_cli(self):
        from scripts import english_vocab_handoff

        submission = self.f.repo / "submission.json"
        atomic_write_json(submission, self.submission)
        before = snapshot(self.f.repo.parent)
        out = StringIO()
        with patch("english_pipeline.vocab_handoff.VolumeContract", return_value=self.contract), redirect_stdout(out):
            self.assertEqual(english_vocab_handoff.main(["--repo-root", str(self.f.repo), "--rank-handoff",
                                                        str(self.path), "--submission", str(submission)]), 0)
        self.assertEqual(snapshot(self.f.repo.parent), before)
        return json.loads(out.getvalue())

    def test_rank_cli_rechecks_each_final_example_against_the_frozen_message(self):
        sentence = self.prepare_example()
        for priority in ("A", "B"):
            self.choice["priority"] = priority
            result = self.rank_cli()
            self.assertEqual(result, self.check())
            self.assertEqual(result["example_checks"]["term"]["status"], "passed")
            occurrence = result["items"][0]["occurrences"][0]
            self.assertEqual(occurrence["source_sentence"], "A source sentence.")
            card = occurrence["generated_example"]
            self.assertEqual(card["example"], sentence)
            self.assertEqual(card["references"]["writing_vocab_ref"], "V1")
            audit = result["internal_provenance"]["term"]
            self.assertEqual(audit["example"]["evidence_ref"], self.support["evidence_ref"])
            self.assertEqual(audit["example"]["example_sha256"], text_sha256(sentence))
            self.assertNotIn("resolved_node_sha256", json.dumps(result["items"]))
            self.assertEqual((result["formal_write_count"], result["background_processing"]), (0, "none"))
        self.nodes["V1"]["automatic_use_allowed"] = False
        held = self.rank_cli()
        self.assertEqual(held["example_checks"]["term"]["status"], "reference_gap")
        self.assertNotIn(sentence, str(held))
        self.assertEqual(held["items"][0]["occurrences"][0]["source_sentence"], "A source sentence.")

    def test_rank_cli_uses_the_native_graph_and_fails_closed_when_its_inputs_change(self):
        from scripts import build_writing_vocabulary_relationship_graph as graph
        from tests.english_pipeline.test_example_evidence import PATTERN
        from tests.english_pipeline.test_properties_graph_paths import write_inputs

        # Build the complete synthetic inventory in this temporary repo, including a real --verify-only pass.
        repo = self.f.repo.resolve()
        paths = {k: repo / v.relative_to(graph.ROOT) for k, v in vars(graph).items()
                 if isinstance(v, Path) and v in graph.GRAPH_INPUTS}
        for path in paths.values():
            path.parent.mkdir(parents=True, exist_ok=True)
        with patch.multiple(graph, **paths):
            write_inputs()
            headword = dict(normalized="source", verification_status="verified_manual_visual")
            for path, index, edit in (
                (graph.APPROVED_PATTERNS, 0, dict(approved_id=PATTERN, source_page=5, template="It has become [ADJ] that [CLAIM].")),
                (graph.APPROVED_VOCABULARY, 1, dict(normalized="a reliable source", source_page=8)),
                (graph.SYLLABUS_ENTRIES, 5, headword), (graph.SYLLABUS_UNIQUE, 5, headword),
            ):
                rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
                rows[index].update(edit)
                path.write_text(graph.jsonl_text(rows))
        builder = repo / "scripts" / Path(graph.__file__).name
        builder.parent.mkdir(parents=True, exist_ok=True)
        builder.write_bytes(Path(graph.__file__).read_bytes())
        sentence = self.prepare_example(references=False)
        self.ref.pop("support")
        self.choice["example"]["syllabus_ref"] = "S5"
        env = dict(PYTHONPATH=str(Path(__file__).resolve().parents[2]), PYTHONDONTWRITEBYTECODE="1")
        with patch.dict(os.environ, env):
            built = subprocess.run([sys.executable, "-B", str(builder)], cwd=repo, capture_output=True,
                                   text=True, check=True, timeout=60)
            self.assertEqual(json.loads(built.stdout)["status"], "PASS")
            result = self.rank_cli()
            self.assertEqual(result["example_checks"]["term"]["status"], "passed")
            self.assertEqual(result["items"][0]["occurrences"][0]["generated_example"]["example"], sentence)
            path = paths["APPROVED_VOCABULARY"]
            path.write_text(path.read_text().replace("a reliable source", "the wrong phrase"))
            held = self.rank_cli()
            self.assertEqual(held["example_checks"]["term"]["status"], "needs_reference_graph")
            self.assertNotIn(sentence, str(held))

    def test_same_sense_keeps_each_examples_independent_capture_and_gap(self):
        self.prepare_example(second={"mid": "another-attempt"})
        other = dict(self.ref, package_id=self.new, quote="later translation")
        other.pop("support")
        self.submission["observations"]["other"] = other
        self.submission["choices"]["other"] = dict(self.choice, example=dict(self.choice["example"], syllabus_ref="missing"))
        result = self.rank_cli()
        first, second = result["items"][0]["occurrences"]
        rows = {row["id"]: row for row in (first, second)}
        self.assertIn("generated_example", rows["term"])
        self.assertNotIn("generated_example", rows["other"])
        self.assertEqual(rows["other"]["evidence_ref"]["package_id"], self.new)
        self.assertEqual(result["example_checks"]["other"]["status"], "reference_gap")
        self.assertEqual(result["example_checks"]["term"]["status"], "passed")

    def test_private_fields_in_generated_text_withhold_only_the_card(self):
        sentence = self.prepare_example()
        result = self.check()
        audit = result["internal_provenance"]["term"]
        original = self.choice["example"]
        for field, secret in (("translation", audit["support_key"]),
                              ("structure_breakdown", audit["example"]["selector_evidence_sha256"]),
                              ("structure_breakdown", audit["example"]["evidence_ref"]["resolved_node_sha256"]),
                              ("translation", audit["example"]["target_sha256"])):
            self.choice["example"] = dict(original, **{field: original[field] + secret})
            with self.subTest(field=field, value=secret):
                held = self.rank_cli()
                self.assertNotIn(secret, str(held["items"]))
                self.assertNotIn(sentence, str(held["items"]))
                self.assertNotIn("example", held["internal_provenance"]["term"])
                self.assertEqual(held["example_checks"]["term"]["status"], "reference_gap")

    def test_cross_message_verification_is_not_reused_for_another_occurrence(self):
        from english_pipeline import candidates
        self.prepare_example(second={"mid": "another-attempt"})
        self.submission["observations"]["other"] = dict(item="source", package_id=self.new,
                                                       message=0, quote="later translation")
        self.submission["choices"]["other"] = deepcopy(self.choice)
        check = candidates.check_handoff_example

        def changed(*args, **kwargs):
            result = check(*args, **kwargs)
            if args[3].package_id == self.new:
                result["provenance"]["evidence_ref"] = self.support["evidence_ref"]
            return result

        with patch.object(candidates, "check_handoff_example", side_effect=changed):
            result = self.rank_cli()
        self.assertEqual(result["example_checks"]["term"]["status"], "passed")
        self.assertEqual(result["example_checks"]["other"]["status"], "reference_gap")
        self.assertNotIn("other", result["internal_provenance"])
        self.assertEqual([row["id"] for row in result["items"][0]["occurrences"] if "generated_example" in row], ["term"])

    def test_missing_foundation_or_unbound_review_never_publishes_a_card(self):
        sentence = self.prepare_example()
        self.ref.pop("support")
        for review in ("passed", dict(status="passed", example_sha256="a" * 64, reason="Different sentence.")):
            self.choice["example"]["naturalness_check"] = review
            result = self.rank_cli()
            self.assertEqual(result["example_checks"]["term"]["status"], "pending_model_review")
            self.assertNotIn(sentence, str(result))
            self.assertNotIn("generated_example", result["items"][0]["occurrences"][0])

    def test_missing_reference_material_keeps_the_article_and_reports_the_gap(self):
        sentence = self.prepare_example(references=False)
        result = self.rank_cli()
        self.assertNotEqual(result["example_checks"]["term"]["status"], "passed")
        self.assertTrue(result["example_checks"]["term"]["errors"])
        self.assertNotIn(sentence, str(result))
        self.assertEqual(result["items"][0]["occurrences"][0]["source_sentence"], "A source sentence.")

    def test_c_background_and_stale_raw_messages_do_not_invoke_the_selector(self):
        self.prepare_example(second={"prefix": True})
        self.ref.pop("support")
        with patch("scripts.select_bbdc_foundation.check_example", side_effect=AssertionError("not eligible")):
            with self.assertRaises(ValidationError):
                self.check()
            self.choice["priority"] = "C"
            with self.assertRaises(ValidationError):
                self.check()
            self.choice.pop("example")
            self.assertNotIn("example_checks", self.check())

    def test_changed_article_is_distinct_from_pending_archive_closure(self):
        self.prepare()
        with patch("english_pipeline.vocab_handoff._trusted_consumed_pointer", return_value=None):
            with self.assertRaisesRegex(ValidationError, "trusted_archive_closure"):
                self.check()
            article = self.f.repo / self.f.article_path
            article.write_text(article.read_text().replace("source sentence", "different passage"))
            before = snapshot(self.f.repo.parent)
            with self.assertRaises(SourceHashMismatch):
                self.check()
            self.assertEqual(snapshot(self.f.repo.parent), before)
