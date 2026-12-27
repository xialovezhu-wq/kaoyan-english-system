"""Run the native handoff with frozen, synthetic learner messages and local evidence."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from english_pipeline.errors import ValidationError
from english_pipeline.packages import create_conversation_package
from english_pipeline.util import atomic_write_json, text_sha256
from english_pipeline.vocab_handoff import create_vocab_handoff, rank_handoff
from tests.english_pipeline import test_vocab_handoff as fixtures
from tests.english_pipeline.test_properties_formal_receipts import snapshot


class RankedExamples(unittest.TestCase):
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
        f._apply_plan(archive_contract=self.contract)
        handoff = create_vocab_handoff(f.repo, f.state, source_id=f.source_id, archive_contract=self.contract)
        self.path = Path(handoff["handoff_path"])
        self.ref = dict(item="source", package_id=self.old, message=0, quote=first_text)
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
            self.assertEqual(audit["example"]["evidence_ref"]["package_id"], self.old)
            self.assertEqual(audit["example"]["evidence_ref"]["pointer"], "conversation.json#/messages/0")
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
        self.choice["example"]["syllabus_ref"] = "S5"
        env = dict(PYTHONPATH=str(Path(__file__).resolve().parents[2]), PYTHONDONTWRITEBYTECODE="1")
        with patch.dict(os.environ, env):
            built = subprocess.run([sys.executable, "-B", str(builder)], cwd=repo, capture_output=True,
                                   text=True, check=True, timeout=60)
            self.assertEqual(json.loads(built.stdout)["status"], "PASS")
            result = self.rank_cli()
            self.assertEqual(result["example_checks"]["term"]["status"], "passed")
            self.assertEqual(result["items"][0]["occurrences"][0]["generated_example"]["example"], sentence)
            from scripts import select_bbdc_foundation as selector
            path = paths["APPROVED_VOCABULARY"]
            verify = selector.load_graph_runtime

            def drift_after_verification(root):
                graph = verify(root)
                self.assertEqual(graph[0]["status"], "loaded")
                # Both phrases occur in the proposed example. Only the first was verified.
                path.write_text(path.read_text().replace("a reliable source", "reliable source"))
                return graph

            with patch.object(selector, "load_graph_runtime", side_effect=drift_after_verification):
                changed = self.check()
            self.assertEqual(changed["example_checks"]["term"]["status"], "reference_gap")
            self.assertNotIn(sentence, str(changed))
            self.assertEqual(changed["items"][0]["occurrences"][0]["source_sentence"], "A source sentence.")
            held = self.rank_cli()
            self.assertEqual(held["example_checks"]["term"]["status"], "needs_reference_graph")
            self.assertNotIn(sentence, str(held))

    def test_same_sense_keeps_each_examples_independent_capture_and_gap(self):
        self.prepare_example(second={"mid": "another-attempt"})
        other = dict(self.ref, package_id=self.new, quote="later translation")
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
        for field, secret in (("structure_breakdown", audit["example"]["selector_evidence_sha256"]),
                              ("structure_breakdown", audit["example"]["evidence_ref"]["resolved_node_sha256"]),
                              ("translation", audit["example"]["target_sha256"])):
            self.choice["example"] = dict(original, **{field: original[field] + secret})
            with self.subTest(field=field, value=secret):
                held = self.rank_cli()
                self.assertNotIn(secret, str(held["items"]))
                self.assertNotIn(sentence, str(held["items"]))
                self.assertNotIn("term", held.get("internal_provenance", {}))
                self.assertEqual(held["example_checks"]["term"]["status"], "reference_gap")

    def test_cross_message_verification_is_not_reused_for_another_occurrence(self):
        from english_pipeline import candidates
        self.prepare_example(second={"mid": "another-attempt"})
        self.submission["observations"]["other"] = dict(item="source", package_id=self.new,
                                                       message=0, quote="later translation")
        self.submission["choices"]["other"] = deepcopy(self.choice)
        check = candidates.check_handoff_example
        original = self.rank_cli()["internal_provenance"]["term"]["example"]["evidence_ref"]

        def changed(*args, **kwargs):
            result = check(*args, **kwargs)
            if args[3].package_id == self.new:
                result["provenance"]["evidence_ref"] = original
            return result

        with patch.object(candidates, "check_handoff_example", side_effect=changed):
            result = self.rank_cli()
        self.assertEqual(result["example_checks"]["term"]["status"], "passed")
        self.assertEqual(result["example_checks"]["other"]["status"], "reference_gap")
        self.assertNotIn("other", result["internal_provenance"])
        self.assertEqual([row["id"] for row in result["items"][0]["occurrences"] if "generated_example" in row], ["term"])

    def test_missing_foundation_or_unbound_review_never_publishes_a_card(self):
        sentence = self.prepare_example()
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
        with patch("scripts.select_bbdc_foundation.check_example", side_effect=AssertionError("not eligible")):
            with self.assertRaises(ValidationError):
                self.check()
            self.choice["priority"] = "C"
            with self.assertRaises(ValidationError):
                self.check()
            self.choice.pop("example")
            self.assertNotIn("example_checks", self.check())
