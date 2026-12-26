"""Offline selector checks. Only the preverified graph is substituted in CLI tests."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import events
from english_pipeline.util import atomic_write_json
from scripts import select_bbdc_foundation as selector


PATTERN = "WRITING-APPROVED-PATTERN-012"
EXAMPLE = "It has become increasingly clear that culture helps neighbors understand one another."
PROPOSAL = dict(example=EXAMPLE, writing_pattern_ref=PATTERN, writing_vocab_ref="V1", syllabus_ref="S1")


def capture(root, signal, *, item="culture", origin="live_user"):
    """A synthetic event in the native wire format. No actual learning data."""
    state = root / "intake"
    event = events._build_event(dict(
        idempotency_key="test-" + signal, occurred_at="2031-01-01T09:00:00+08:00",
        event_type="sentence_captured",
        article=dict(article_id="SOURCE", source_id="SOURCE", source_hash="a" * 64, source_article="fixture"),
        source=dict(sentence_id="S01", source_kind="article", source_sentence=f"We learned about local {item}."),
        learning=dict(first_translation=None, user_evidence_verbatim="This word was hard.",
                      evidence_origin=origin, user_evidence=[signal], evidence_states=["unknown_observed"],
                      first_breakpoint=item),
        candidates=[dict(item=item, candidate_type="单词", meaning="shared practices", decision="bbdc_candidate")]))
    receipt = events._capture_receipt(state, event, "created")
    atomic_write_json(Path(receipt["event_path"]), event)
    atomic_write_json(events._capture_receipt_path(state, event), receipt)
    return event


class ExampleEvidence(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.write("bank/master_bank.csv", ",".join(selector.MASTER_HEADER) + "\n")
        self.write("bank/mastered_items.csv", ",".join(selector.MASTERED_HEADER) + "\n")
        self.write("bank/sentence_patterns.md", "## SP-001｜Clause\n**骨架**：It is [ADJ] that [CLAIM]\n**场景标签**：写作模板\n")
        self.write("review/daily_review_log.md", "Original review\n")
        self.write("wiki/old_words/memory_curve_active_items.csv", "generated_date\n2031-01-01\n")
        self.nodes = {}
        self.graph = dict(status="loaded", manifest_hash_gate="PASS")
        self.enterContext(patch.object(selector, "load_graph_runtime", return_value=(self.graph, self.nodes, {})))
        self.patterns = [dict(approved_id=PATTERN, status="corrected", template="It has become [ADJ] that [CLAIM].",
                              source_id="BOOK", source_page=5)]
        self.vocabulary = [dict(approved_id=ref, normalized=text, status="approved", source_id="BOOK", source_page=8)
                           for ref, text in (("V1", "culture"), ("V2", "culture helps neighbors"), ("V3", "culture helps"))]
        self.entries = [dict(entry_id=f"S{number}", normalized=word, verification_status="verified_manual_visual",
                             pdf_page=number, source_id="SYLLABUS", column="left")
                        for number, word in enumerate(("culture", "helps", "neighbors"), 1)]
        for ref, kind, status in ([(PATTERN, "approved_writing_pattern", "corrected"),
                                    ("SP-001", "sentence_pattern_card", "formal_card")]
                                  + [(row["approved_id"], "approved_writing_vocabulary", row["status"])
                                     for row in self.vocabulary]
                                  + [(row["entry_id"], "syllabus_headword", row["verification_status"])
                                     for row in self.entries]):
            self.nodes[ref] = dict(node_id=ref, node_type=kind, status=status, automatic_use_allowed=True,
                                   source_ref=["synthetic#" + ref])
        self.inputs()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text, encoding="utf-8")
        return path

    def inputs(self):
        for name, rows in (
            ("writing_reference/reviewed/approved_patterns", self.patterns),
            ("writing_reference/reviewed/approved_vocabulary", self.vocabulary),
            ("reference_sources/syllabus_vocabulary/syllabus_vocabulary_entries", self.entries),
            ("reference_sources/syllabus_vocabulary/syllabus_vocabulary_unique",
             [dict(normalized=row["normalized"], entry_ids=[row["entry_id"]]) for row in self.entries]),
        ):
            self.write("raw/" + name + ".jsonl", "".join(json.dumps(row) + "\n" for row in rows))

    def cli(self, proposal=PROPOSAL, *, error=False, file=False, **options):
        fields = dict(root=str(self.root), item="culture", meaning="shared practices", pos="noun",
                      source_article="fixture", source_sentence="We learned about local culture.",
                      user_wording="the culture in my town", today="2031-01-01")
        argv = ["select_bbdc_foundation.py"]
        for key, value in dict(fields, **options).items():
            argv.extend(["--" + key.replace("_", "-"), str(value)])
        if proposal is not None:
            argv.append("--check-example")
            if file:
                argv.append(str(self.write("proposal.json", json.dumps(proposal))))
        output = io.StringIO()
        with patch.object(sys, "argv", argv), patch.object(sys, "stdin", io.StringIO(json.dumps(proposal))), redirect_stdout(output):
            if error:
                with self.assertRaises(SystemExit) as exc:
                    selector.main()
                self.assertEqual(exc.exception.code, 1)
            else:
                selector.main()
        result = json.loads(output.getvalue())
        if error:
            self.assertTrue(result["errors"])
            self.assertNotIn("example", result)
            self.assertNotIn("evidence", result)
        return result

    def test_ref_binding_inclusive_length_and_pending_semantics_are_read_only(self):
        def snapshot():
            return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

        before = snapshot()
        for count in (12, 28):
            text = EXAMPLE.rstrip(".") + " today" * (count - 12) + "."
            result = self.cli(dict(PROPOSAL, example=text, sp_ref="SP-001"))
            self.assertEqual(result["status"], "pending_model_review")
            self.assertEqual(result["naturalness"], "pending_model_review")
            self.assertEqual(result["word_count"], count)
            self.assertEqual(result["evidence"]["sp_ref"]["ref"], "SP-001")
            self.assertEqual(result["evidence"]["writing_pattern_ref"]["status"], "corrected")
            self.assertEqual(result["double_hits"][0]["verified_syllabus_tokens"], ["culture"])
            self.assertEqual((result["formal_write_count"], result["formal_writeback"]), (0, "none"))
            self.assertTrue(result["formal_sources_unchanged"])
        self.assertEqual(snapshot(), before)
        self.assertEqual(self.cli(file=True)["word_count"], 12)

    def test_no_forged_cross_type_hidden_or_nonreturned_ids(self):
        for change in (dict(writing_pattern_ref="SP-001"), dict(writing_pattern_ref="made-up"),
                       dict(writing_vocab_ref="S1"), dict(syllabus_ref="V1"), dict(sp_ref="SP-999"),
                       dict(syllabus_ref=["S1"]), dict(writing_vocab_ref=""), dict(status="approved"),
                       dict(naturalness="passed"), dict(formal_write_count=1)):
            with self.subTest(change=change):
                self.cli(dict(PROPOSAL, **change), error=True)
        for key in PROPOSAL:
            self.cli({k: v for k, v in PROPOSAL.items() if k != key}, error=True)
        for proposal, limit in ((dict(PROPOSAL, writing_vocab_ref="V2"), dict(max_writing_vocab=1)),
                                (dict(PROPOSAL, syllabus_ref="S2"), dict(max_syllabus=1)),
                                (dict(PROPOSAL, sp_ref="SP-001"), dict(max_sp=0))):
            self.cli(proposal)
            self.cli(proposal, error=True, **limit)

    def test_context_learner_exclusion_and_graph_have_distinct_stops(self):
        for key in ("source_sentence", "meaning", "item", "source_article", "pos"):
            self.cli(error=True, **{key: ""})
        missing = self.cli(user_wording="", user_evidence="candidate", error=True)
        self.assertEqual(missing["status"], "needs_user_evidence")
        for signal in ("unknown", "mistranslated", "missed"):
            event = capture(self.root, signal)
            evidence, = self.cli(user_wording="", user_evidence=signal,
                                 user_evidence_ref=event["event_id"])["user_evidence"]
            self.assertEqual((evidence["evidence_kind"], evidence["wording"]), (signal, ""))
            self.assertEqual(evidence["event_id"], event["event_id"])
        self.graph["status"] = "stale_or_invalid"
        self.assertEqual(self.cli(error=True)["status"], "needs_reference_graph")
        self.graph["status"] = "loaded"
        self.write("bank/mastered_items.csv", ",".join(selector.MASTERED_HEADER) + "\nculture,,,,,,\n")
        self.assertEqual(self.cli(error=True)["status"], "mastered_excluded")

    def test_selected_ref_review_and_locator_checks(self):
        for ref, change in ((PATTERN, dict(status="unreviewed")), ("V1", dict(status="rejected")),
                            ("S1", dict(status="lexical_candidate")), ("V1", dict(automatic_use_allowed="true")),
                            ("S1", dict(source_ref=[])), ("V1", dict(node_type="writing_topic_candidate"))):
            with self.subTest(ref=ref, change=change), patch.dict(self.nodes[ref], change):
                self.cli(error=True)
        for row, change in ((self.patterns[0], dict(status="pending")), (self.vocabulary[0], dict(status="rejected")),
                            (self.patterns[0], dict(source_id=None)), (self.vocabulary[0], dict(source_page=None)),
                            (self.entries[0], dict(verification_status="ocr_pending")), (self.entries[0], dict(pdf_page=0))):
            with self.subTest(change=change), patch.dict(row, change):
                self.inputs()
                self.cli(error=True)

    def test_exact_tokens_source_copy_and_word_count(self):
        for sentence in (EXAMPLE.replace("increasingly ", ""), EXAMPLE + " today" * 17):
            result = self.cli(dict(PROPOSAL, example=sentence), error=True)
            self.assertIn("word_count_out_of_range", result["errors"])
        for source in (EXAMPLE, EXAMPLE.upper().replace(" ", "   ").replace(".", "!")):
            self.assertIn("copied_source_sentence", self.cli(source_sentence=source, error=True)["errors"])
        changed = dict(PROPOSAL, example=EXAMPLE.replace("culture", "subculture"))
        self.assertIn("no_exact_target_match", self.cli(changed, error=True)["errors"])
        self.assertIn("no_exact_writing_vocab_match", self.cli(
            dict(PROPOSAL, writing_vocab_ref="V2", example=EXAMPLE.replace("neighbors", "students")), error=True)["errors"])

    def test_double_hits_include_target_and_repeated_matches_only_after_limits_and_graph(self):
        def check(expected, **limits):
            foundation = self.cli(None, **limits)["foundation"]
            hits = [(row["writing_vocab_ref"], row["verified_syllabus_tokens"]) for row in foundation["double_hits"]]
            self.assertEqual(hits, expected)
            return [row["ref"] for row in foundation["syllabus_vocab_candidates"]]

        all_hits = [("V1", ["culture"]), ("V2", ["culture", "helps", "neighbors"]), ("V3", ["culture", "helps"])]
        self.assertEqual(check(all_hits), ["S1", "S2", "S3"])
        self.assertEqual(check([], max_syllabus=0), [])
        self.assertEqual(check([("V1", ["culture"])], max_writing_vocab=1), ["S1"])
        self.assertEqual(check([(ref, ["culture"]) for ref, _ in all_hits], max_syllabus=1), ["S1"])
        self.nodes["S1"]["automatic_use_allowed"] = False
        self.assertEqual(check([("V2", ["helps", "neighbors"]), ("V3", ["helps"])]), ["S2", "S3"])
        self.nodes["V2"]["automatic_use_allowed"] = False
        self.assertEqual(check([("V3", ["helps"])]), ["S2"])
        self.assertEqual(check([], max_syllabus=1), [])

    def test_real_entry_stops_when_no_graph_is_published(self):
        args = [sys.executable, "-B", str(Path(selector.__file__).resolve()), "--root", str(self.root),
                "--item", "culture", "--meaning", "shared practices", "--pos", "noun",
                "--source-article", "fixture", "--source-sentence", "We learned about local culture.",
                "--user-wording", "my town's culture", "--check-example", "-"]
        run = subprocess.run(args, cwd=self.root, input=json.dumps(PROPOSAL), capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 1, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(result["status"], "needs_reference_graph")
        self.assertEqual(result["formal_write_count"], 0)
        self.assertNotIn("evidence", result)
        self.assertFalse((self.root / "raw/reference_relations").exists())

    def test_review_drift_cannot_be_called_zero_change(self):
        def drift(root):
            self.write("review/weekly_review.md", "External change during selection")
            return self.graph, self.nodes, {}
        with patch.object(selector, "load_graph_runtime", side_effect=drift):
            result = self.cli(error=True)
            self.assertIs(result["formal_sources_unchanged"], False)
