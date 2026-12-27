"""Selector, closed-package and legacy card checks with synthetic fixtures only."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from english_pipeline.util import atomic_write_json, load_json, object_sha256, text_sha256
from tests.english_pipeline import test_example_evidence as examples


class SelectionTests(unittest.TestCase):
    setUp = examples.ExampleEvidence.setUp
    write = examples.ExampleEvidence.write
    inputs = examples.ExampleEvidence.inputs
    cli = examples.ExampleEvidence.cli

    def test_target_metadata_and_evidence_are_required_before_review(self):
        for field in ("meaning","pos","item","source_article","source_sentence"):
            with self.subTest(field=field):
                packet = self.cli(None, **{field:""})
                self.assertFalse(packet["eligibility"]["foundation_ready_for_generation_review"])
                self.assertEqual(packet["eligibility"]["bbdc_status"], "needs_context")
        for label in ("candidate", "unknown", "mistranslated", "missed"):
            with self.subTest(label=label):
                packet = self.cli(None, user_wording=" ", user_evidence=label)
                self.assertFalse(packet["eligibility"]["foundation_ready_for_generation_review"])
                self.assertEqual(packet["eligibility"]["bbdc_status"], "needs_user_evidence")
                self.assertEqual(packet["foundation"]["current_user_foundation"], [])
        packet = self.cli(None)
        self.assertTrue(packet["eligibility"]["foundation_ready_for_generation_review"])

    def test_selector_rechecks_all_four_reference_inputs_after_graph_verification(self):
        selector = examples.selector
        for relative in ("writing_reference/reviewed/approved_patterns.jsonl",
                         "writing_reference/reviewed/approved_vocabulary.jsonl",
                         "reference_sources/syllabus_vocabulary/syllabus_vocabulary_unique.jsonl",
                         "reference_sources/syllabus_vocabulary/syllabus_vocabulary_entries.jsonl"):
            path = self.root / "raw" / relative
            original = path.read_bytes()

            def change_reference(root):
                path.write_bytes(original + b"\n")
                return self.graph, self.nodes, {}

            with self.subTest(path=relative), patch.object(selector, "load_graph_runtime", side_effect=change_reference):
                packet = self.cli(None)
                self.assertFalse(packet["formal_sources_unchanged"])
                self.assertFalse(packet["eligibility"]["foundation_ready_for_generation_review"])
                self.assertIn("formal_sources_changed_or_writeback_requested", packet["validation"]["reference_gap"])
            path.write_bytes(original)
        self.assertTrue(self.cli(None)["eligibility"]["foundation_ready_for_generation_review"])

    def test_mastery_is_checked_even_without_unrelated_files(self):
        selector = examples.selector
        self.write("bank/mastered_items.csv", ",".join(selector.MASTERED_HEADER) + "\nculture,,,,,,\n")
        for name in ("raw/writing_reference/reviewed/approved_patterns.jsonl", "bank/master_bank.csv"):
            (self.root / name).unlink()
        with patch.object(selector, "load_graph_runtime", side_effect=AssertionError("excluded target")):
            packet = self.cli(None)
            self.assertEqual(packet["eligibility"]["bbdc_status"], "mastered_excluded")
            self.assertFalse(packet["eligibility"]["foundation_ready_for_generation_review"])
            self.assertNotIn("evidence", self.cli(error=True))

    def test_historical_error_needs_a_real_matching_event_and_preserves_no_fictitious_quote(self):
        event = examples.capture(self.root, "mistranslated")
        request = dict(user_wording="", user_evidence="mistranslated", user_evidence_ref=event["event_id"])
        result = self.cli(**request)
        evidence, = result["user_evidence"]
        self.assertEqual(evidence["source"], "capture_event")
        self.assertEqual(evidence["wording"], "")
        self.assertEqual(evidence["event_sha256"], object_sha256(event))
        self.assertNotIn("This word was hard.", str(result))
        for change in (dict(user_evidence="unknown"), dict(user_evidence_ref="invented"),
                       dict(user_evidence_ref=examples.capture(self.root,"mistranslated",item="policy")["event_id"]),
                       dict(user_evidence_ref=examples.capture(self.root,"mistranslated",origin="synthetic_fixture")["event_id"])):
            self.assertEqual(self.cli(error=True, **{**request, **change})["status"], "needs_user_evidence")
        path = self.root / "intake/events/2031-01-01" / (event["event_id"] + ".json")
        event["learning"]["first_translation"] = "Edited after capture"
        atomic_write_json(path, event)
        self.assertEqual(self.cli(error=True, **request)["status"], "needs_user_evidence")

    def test_old_word_ids_must_be_in_the_selected_graph_and_the_actual_sentence(self):
        selector = examples.selector
        old = dict(id="WORD-7", date="2030-12-31", type="单词", item="neighbors", meaning="邻居")
        self.write("bank/master_bank.csv", ",".join(selector.MASTER_HEADER) + "\n"
                   + ",".join(old.get(k,"") for k in selector.MASTER_HEADER) + "\n")
        self.nodes["LEARNER-WORD-7"] = dict(node_id="LEARNER-WORD-7", node_type="learner_bank_item",
                                            status="active_reference", automatic_use_allowed=True, source_ref=["bank#7"])
        proposal = dict(examples.PROPOSAL, old_word_refs=["WORD-7"], sp_ref="SP-001")
        result = self.cli(proposal)
        self.assertTrue(result["old_word_sources"][0]["is_due_today"])
        self.assertEqual(result["old_word_sources"][0]["id"], "WORD-7")
        for bad in (["invented"], ["WORD-7", "WORD-7"], "WORD-7", [None]):
            self.cli(dict(proposal, old_word_refs=bad), error=True)
        self.cli(dict(proposal, example=examples.EXAMPLE.replace("neighbors","students")), error=True)
        self.cli(proposal, max_old_words=0, error=True)
        self.nodes["LEARNER-WORD-7"]["automatic_use_allowed"] = False
        self.cli(proposal, error=True)
        self.assertEqual(self.cli()["old_word_sources"], [])

    def test_missing_or_rejected_reference_gives_a_gap_not_an_approved_example(self):
        self.nodes["V1"]["status"] = "rejected"
        self.assertEqual(self.cli(error=True)["status"], "reference_gap")
        self.assertTrue(self.cli(error=True)["degradation_path"])
        self.nodes["V1"]["status"] = "approved"
        self.nodes["S1"]["source_ref"] = []
        packet = self.cli(None, max_syllabus=1)
        self.assertFalse(packet["eligibility"]["foundation_ready_for_generation_review"])
        self.assertEqual(packet["eligibility"]["bbdc_status"], "reference_gap")
        self.assertNotIn("example", self.cli(error=True, max_syllabus=1))

    def candidate(self):
        event = examples.capture(self.root, "mistranslated")
        ev = event["event_id"]
        source = event["source"]
        runtime = dict(model="synthetic", reasoning_effort="standard")
        grounding = dict(status="passed", user_evidence_ref=ev, naturalness_check="passed",
                         writing_pattern=dict(ref=examples.PATTERN, status="corrected", target_pos="noun"),
                         writing_vocabulary=dict(ref="V1", status="approved"),
                         syllabus_occurrence=dict(ref="S1", status="verified_manual_visual"),
                         sentence_pattern=dict(ref="SP-001", status="formal_card"), old_word_sources=[])
        item = dict(item_id="one", sequence=1, item="culture", candidate_type="单词",
                    candidate_status="familiarity_candidate", tier="A", source_event_id=ev,
                    source_article="fixture", source_kind="article", source_sentence=source["source_sentence"],
                    article_source_hash="a"*64, sentence_hash=source["sentence_hash"],
                    evidence_states=["unknown_observed"], evidence_origin="live_user",
                    user_evidence=["mistranslated"], bank_status="new_candidate", mastered_status="clear",
                    grounding=grounding, card=dict(meaning="shared practices", usage="local culture", review_note="recall",
                                                 source_translation="合成原句", old_word_example=examples.EXAMPLE,
                                                 example_translation="合成例句", structure_breakdown="It ... that ..."))
        return dict(schema_version="english_luna_candidate_v1", candidate_id="sample", source_id="SOURCE",
                    article_id="SOURCE", article_source_hash="a"*64, study_date="2031-01-01", created_at=event["occurred_at"],
                    producer=dict(role="luna_candidate_consumer", model="synthetic", prompt_version="1"),
                    runtime_identity=dict(requested=runtime, observed=runtime, status="confirmed",
                                          provenance=dict(source="runtime_attestation",
                                                          reference="fixture", observed_at=event["occurred_at"])),
                    capture_event_ids=[ev], capture_event_sha256={ev:object_sha256(event)}, formal_write_count=0,
                    formal_writeback="none", validation=dict(status="PASS", blockers=[]), items=[item])

    def test_final_cards_recheck_the_exact_target_and_keep_the_original_when_evidence_is_missing(self):
        from english_pipeline import candidates
        doc = self.candidate()
        item, = doc["items"]
        original = json.dumps(doc)
        with patch.object(candidates, "REPO_ROOT", self.root / "detached"):
            self.assertNotIn(examples.EXAMPLE, candidates.render_luna_candidate(doc))
        ready = candidates.render_luna_candidate(doc, repo_root=self.root)
        self.assertIn(examples.EXAMPLE, ready)
        for row, change in ((item["grounding"]["writing_pattern"], dict(ref="SP-001")),
                            (item["grounding"]["writing_pattern"], dict(target_pos="")),
                            (item["grounding"]["writing_vocabulary"], dict(ref="V9")),
                            (item["grounding"], dict(naturalness_check="pending_model_review")),
                            (item["grounding"], dict(user_evidence_ref="missing")),
                            (doc["capture_event_sha256"], {item["source_event_id"]:"0"*64}),
                            (item, dict(tier="C")), (item,dict(item="neighbors"))):
            with self.subTest(change=change), patch.dict(row, change):
                rendered = candidates.render_luna_candidate(doc, repo_root=self.root)
                self.assertNotIn(examples.EXAMPLE, rendered)
                self.assertNotIn("合成例句", rendered)
                self.assertIn(item["source_sentence"], rendered)
                self.assertIn("例句", rendered)
        self.assertEqual(json.dumps(doc), original)

    def v2_candidate(self):
        doc = self.candidate()
        item, = doc["items"]
        event = load_json(self.root / "intake/events/2031-01-01" / (item["source_event_id"] + ".json"))
        record = dict(sentence_record_id="r", source_event_id=item["source_event_id"], sequence=1,
                      source_sentence=item.pop("source_sentence"), sentence_hash=item.pop("sentence_hash"),
                      user_first_translation=None, user_evidence_verbatim=event["learning"]["user_evidence_verbatim"],
                      corrected_meaning="meaning", explanation="explanation")
        for key in ("article_source_hash", "source_article", "source_kind"):
            item.pop(key)
        item["card"].pop("source_translation")
        item.update(source_signal_ids=event["source_signal_ids"], sentence_record_id="r", bank_match_ids=[], tier="B")
        doc.update(schema_version="english_luna_candidate_v2", sentence_records=[record], evidence_manifest={},
                   observed_signals=event["observed_signals"], signal_outcomes=event["capture_coverage"]["signals"],
                   capture_coverage=event["capture_coverage"], review_exclusion_proposals=[], reactivation_proposals=[],
                   needs_user_decision=[])
        return doc

    def test_v2_projects_only_rechecked_examples_and_each_item_fails_independently(self):
        from english_pipeline import candidates
        doc = self.v2_candidate()
        item, = doc["items"]
        self.assertIn(examples.EXAMPLE, candidates.render_luna_candidate(doc, repo_root=self.root))
        bad = json.loads(json.dumps(item))
        bad.update(item_id="two", sequence=2)
        bad["grounding"]["writing_vocabulary"] = dict(status="approved", ref="unknown")
        doc["items"].append(bad)
        checks = candidates.validate_luna_candidate(doc, repo_root=self.root)["example_checks"]
        self.assertEqual((checks["one"]["status"], checks["two"]["status"]), ("passed", "reference_gap"))
        text = candidates.render_luna_candidate(doc, repo_root=self.root)
        self.assertEqual(text.count(examples.EXAMPLE), 1)
        self.assertIn("missing_or_unselected_writing_vocab_ref", text)
        doc["items"] = [item]
        item["card"].pop("old_word_example")
        with patch.object(examples.selector, "check_example", side_effect=AssertionError("unrequested example")):
            self.assertNotIn("example_checks", candidates.validate_luna_candidate(doc, repo_root=self.root))

    def test_legacy_cards_reject_selector_receipts_for_another_target_example_or_capture(self):
        from english_pipeline import candidates
        check = examples.selector.check_example
        for make_candidate in (self.candidate, self.v2_candidate):
            doc = make_candidate()
            for path, value in ((("target", "meaning"), "another sense"),
                                (("example_sha256",), "0" * 64),
                                (("evidence", "writing_vocab_ref", "ref"), "V2"),
                                (("user_evidence", 0, "event_id"), "another capture"),
                                (("user_evidence", 0, "event_sha256"), "0" * 64),
                                (("formal_write_count",), False)):
                def changed(*args):
                    result = check(*args)
                    row = result
                    for key in path[:-1]:
                        row = row[key]
                    row[path[-1]] = value
                    return result

                with self.subTest(schema=doc["schema_version"], field=path), \
                     patch.object(examples.selector, "check_example", side_effect=changed):
                    result = candidates.validate_luna_candidate(doc, repo_root=self.root)
                    self.assertEqual(result["example_checks"]["one"]["status"], "reference_gap")
                    rendered = candidates.render_luna_candidate(doc, repo_root=self.root)
                    self.assertNotIn(examples.EXAMPLE, rendered)
                    self.assertIn("We learned about local culture.", rendered)
            self.assertIn(examples.EXAMPLE, candidates.render_luna_candidate(doc, repo_root=self.root))
            doc["items"][0]["grounding"]["user_evidence_ref"] = "learning.user_evidence_verbatim"
            self.assertIn(examples.EXAMPLE, candidates.render_luna_candidate(doc, repo_root=self.root))

    def test_historical_reference_is_distinct_from_the_card_and_cannot_override_a_failed_check(self):
        from english_pipeline import candidates
        doc = self.v2_candidate()
        item, = doc["items"]
        previous = examples.capture(self.root, "unknown")
        self.assertNotEqual(previous["event_id"], item["source_event_id"])
        item["user_evidence"] = ["unknown"]
        item["grounding"]["user_evidence_ref"] = previous["event_id"]
        self.assertIn(examples.EXAMPLE, candidates.render_luna_candidate(doc, repo_root=self.root))
        bad = dict(status="passed", errors=["failed"], degradation_path=[])
        with patch.object(examples.selector, "check_example", return_value=bad):
            checked = candidates.validate_luna_candidate(doc, repo_root=self.root)
            self.assertEqual(checked["example_checks"]["one"]["status"], "reference_gap")
            self.assertNotIn(examples.EXAMPLE, candidates.render_luna_candidate(doc, repo_root=self.root))

    def test_legacy_generated_fields_reject_answers_before_validation_and_rendering(self):
        from english_pipeline import candidates
        answer = "The correct answer is A."
        example = "We study culture in our history classes and the correct answer is B."
        for doc in (self.candidate(), self.v2_candidate()):
            item, = doc["items"]
            fields = dict(old_word_example=example, example_translation=answer, structure_breakdown="正确答案为Ｃ。",
                          review_old_words=["Q31: D"], adopted_pattern="Option B is correct.")
            for name, value in fields.items():
                with self.subTest(schema=doc["schema_version"], field=name), patch.dict(item["card"], {name:value}):
                    checked = candidates.validate_luna_candidate(doc, repo_root=self.root)
                    self.assertEqual(checked["status"], "BLOCKED")
                    self.assertIn("invalid_or_protected_example", checked["example_checks"]["one"]["errors"])
                    rendered = candidates.render_luna_candidate(doc, repo_root=self.root)
                    self.assertNotIn(value if isinstance(value, str) else value[0], rendered)
                    self.assertNotIn(examples.EXAMPLE, rendered)
                    self.assertIn("We learned about local culture.", rendered)
            self.assertIn(examples.EXAMPLE, candidates.render_luna_candidate(doc, repo_root=self.root))
        doc = self.candidate()
        card = doc["items"][0]["card"]
        card.pop("old_word_example")
        card["example_translation"] = answer
        self.assertEqual(candidates.validate_luna_candidate(doc, repo_root=self.root)["status"], "BLOCKED")
        self.assertNotIn(answer, candidates.render_luna_candidate(doc, repo_root=self.root))
        denied = self.cli(dict(examples.PROPOSAL, example=example), error=True)
        self.assertIn("invalid_or_protected_example", denied["errors"])
        self.assertNotIn(example, str(denied))

    def test_legacy_card_withholds_protected_selector_reference_and_its_own_generated_fields(self):
        from english_pipeline import candidates
        run = examples.selector.check_example
        answer = "The correct answer is A."
        for doc in (self.candidate(), self.v2_candidate()):
            def changed(*args):
                result = run(*args)
                result["evidence"]["writing_vocab_ref"]["ref"] = answer
                return result
            with patch.object(examples.selector, "check_example", side_effect=changed):
                checked = candidates.validate_luna_candidate(doc, repo_root=self.root)
                rendered = candidates.render_luna_candidate(doc, repo_root=self.root)
                self.assertEqual(checked["status"], "BLOCKED")
                self.assertNotIn(answer, str(checked) + rendered)
                self.assertNotIn(examples.EXAMPLE, rendered)

    def test_newer_reactivation_supersedes_direct_and_bank_id_match(self):
        from english_pipeline.review_status import append_review_status_record
        selector = examples.selector
        self.write("bank/mastered_items.csv", ",".join(selector.MASTERED_HEADER) + "\nculture,W1,,2030-01-01,,,\n")
        self.write("bank/master_bank.csv", ",".join(selector.MASTER_HEADER) + "\nW1,2030-01-01,单词,culture,,,,,,,,,\n")
        self.assertEqual(self.cli(None)["eligibility"]["bbdc_status"], "mastered_excluded")
        ledger = []
        for kind, day, expected in (("reactivate_for_review","2029-12-31","mastered_excluded"),
                                    ("reactivate_for_review","2030-01-02","ready"),
                                    ("exclude_from_review","2030-01-03","mastered_excluded")):
            ledger.append(append_review_status_record(ledger, event_type=kind, item="culture", bank_id="W1",
                                                      study_date=day, source_capture_event_ids=[], sentence_evidence=[],
                                                      reason="synthetic decision"))
            self.write("bank/review_exclusion_ledger.jsonl", "".join(json.dumps(row) + "\n" for row in ledger))
            self.assertEqual(self.cli(None)["eligibility"]["bbdc_status"], expected)

    def test_selector_verification_when_its_smoke_target_is_mastered_or_active(self):
        selector = examples.selector
        for identifier in selector.PATTERN_RUNTIME:
            if identifier != examples.PATTERN:
                self.patterns.append(dict(self.patterns[0], approved_id=identifier))
                self.nodes[identifier] = dict(self.nodes[examples.PATTERN], node_id=identifier)
        self.entries.append(dict(entry_id="S4", normalized="discern", verification_status="unreviewed"))
        self.inputs()
        for excluded in ("", "culture,,,,,,\n", "culture,,,,,,\ndiscern,,,,,,\n"):
            self.write("bank/mastered_items.csv", ",".join(selector.MASTERED_HEADER) + "\n" + excluded)
            result = selector.verify(self.root)
            self.assertEqual(result["failures"], [])
            self.assertTrue(result["formal_sources_unchanged"])

    def test_v1_history_can_locate_an_error_without_adding_made_up_wording(self):
        from english_pipeline import events
        event = examples.capture(self.root, "unknown")
        event["schema_version"] = events.LEGACY_EVENT_SCHEMA_VERSION
        for field in ("observed_signals", "source_signal_ids", "capture_coverage"):
            event.pop(field)
        event["candidates"][0].pop("source_signal_ids")
        event["learning"]["user_evidence_verbatim"] = None
        state = self.root / "intake"
        for breakpoint, accepted in (("culture",True), ("",False), ("policy",False)):
            event["learning"]["first_breakpoint"] = breakpoint
            receipt = events._capture_receipt(state, event, "created")
            atomic_write_json(Path(receipt["event_path"]), event)
            atomic_write_json(events._capture_receipt_path(state,event), receipt)
            result = self.cli(user_wording="", user_evidence="unknown", user_evidence_ref=event["event_id"],
                              error=not accepted)
            if accepted:
                evidence, = result["user_evidence"]
                self.assertEqual(evidence["wording"], "")
                self.assertIsNone(evidence["signal_id"])
            else:
                self.assertEqual(result["status"], "needs_user_evidence")


class HandoffExampleTests(unittest.TestCase):
    """A current conversation package, without any historical EVT file."""
    def setUp(self):
        from english_pipeline.packages import create_conversation_package
        from english_pipeline.util import file_sha256
        from english_pipeline.vocab_choices import Observation
        from tests.english_pipeline.cold_fixture import install_cold_fixture

        reference = examples.ExampleEvidence()
        self.addCleanup(reference.doCleanups)
        reference.setUp()
        self.repo = reference.root
        self.state = self.repo / "intake"
        install_cold_fixture(self, self.repo)
        self.article = "articles/fixture.md"
        sentence = "We learned about local culture."
        self.path, receipt = create_conversation_package(self.state, dict(
            idempotency_key="package-example", segment_key="package-example", thread_ref="synthetic",
            occurred_at="2031-01-01T09:00:00+08:00", capture_mode="independent_unit",
            source=dict(source_id="SYN-ARTICLE", source_hash="a"*64, source_article=self.article,
                        sentence_id="S01", source_kind="article", source_sentence=sentence,
                        answer_exposure="answer_free", review_route="local"),
            conversation=[dict(role="user", content=sentence + "\n\n> borrowed\n\nMy actual words"),
                          dict(role="assistant", content="Teacher feedback.")]))
        self.doc = dict(package_id=receipt["package_id"], package_sha256=receipt["package_sha256"], path=str(self.path),
                        **{name + "_sha256": file_sha256(self.path / (name + ".json"))
                           for name in ("manifest","source","conversation")})
        self.obs = Observation("culture", sentence, self.doc["package_id"], self.doc["package_sha256"],
                               "S01", 0, "My actual words")
        self.proposal = dict(examples.PROPOSAL, pos="noun", translation="合成例句", structure_breakdown="It ... that ...",
                             naturalness_check=dict(status="passed", example_sha256=text_sha256(examples.EXAMPLE),
                                                    reason="Culture describes shared practices here."))
        self.choice = dict(priority="A", occurrence=0, bank_id=None, meaning="shared practices",
                           review_note="Check the context.", example=self.proposal)

    def check(self, **change):
        from english_pipeline.candidates import check_handoff_example
        return check_handoff_example(self.repo, self.state, change.get("doc", self.doc), change.get("obs", self.obs),
                                     change.get("choice", self.choice), source_article=self.article)

    def test_active_package_grounds_one_card_without_evt_or_formal_mutation(self):
        before = {p:p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}
        with patch.object(examples.selector, "capture_event_for_example", side_effect=AssertionError("legacy fallback")):
            result = self.check()
            self.assertEqual(result, self.check())
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["card"]["example"], examples.EXAMPLE)
        self.assertEqual(result["card"]["references"]["writing_vocab_ref"], "V1")
        actual = result["provenance"]["evidence_ref"]
        self.assertEqual((actual["package_id"], actual["pointer"], actual["resolved_role"]),
                         (self.obs.package_id,"conversation.json#/messages/0","user"))
        self.assertEqual(result["provenance"]["example_sha256"], text_sha256(examples.EXAMPLE))
        self.assertNotIn("My actual words", str(result))
        self.assertNotIn(actual["resolved_node_sha256"], str(result["card"]))
        self.assertEqual(before, {p:p.read_bytes() for p in self.repo.rglob("*") if p.is_file()})

    def test_active_card_withholds_changed_or_unverified_evidence(self):
        from dataclasses import replace
        for obs in (replace(self.obs, quote="borrowed"), replace(self.obs, quote=self.obs.sentence),
                    replace(self.obs, message=1, quote="Teacher feedback."), replace(self.obs, unit="S02"),
                    replace(self.obs, package_sha256="0"*64), replace(self.obs, sentence="Another culture.")):
            with self.subTest(obs=obs):
                result = self.check(obs=obs)
                self.assertEqual(result["status"], "needs_user_evidence")
                self.assertNotIn("card", result)
        for edit in ({"user_wording":"replacement"}, {"status":"passed"}, {"pos":""},
                     {"translation":"The correct answer is D."}, {"writing_pattern_ref":"SP-001"},
                     {"example":examples.EXAMPLE + " Again."}, {"naturalness_check":"passed"},
                     {"naturalness_check":dict(self.proposal["naturalness_check"], reason="")}):
            with self.subTest(edit=edit):
                result = self.check(choice=dict(self.choice, example={**self.proposal, **edit}))
                self.assertNotIn("card", result)
                self.assertNotIn(examples.EXAMPLE, str(result))
        with patch.object(examples.selector, "check_example", side_effect=AssertionError("not an A/B selection")):
            self.assertNotIn("card",self.check(choice=dict(self.choice, priority="C")))

    def test_malformed_or_cross_target_selector_receipts_withhold_only_this_card(self):
        run = examples.selector.check_example
        for change in (dict(user_evidence=[]), dict(user_evidence=None), dict(evidence={}),
                       dict(target={"item":"other"}), dict(formal_write_count=False), dict(errors=None),
                       dict(old_word_sources=[{"id":"WORD-7"}]), dict(status="passed", errors=["gap"])):
            def altered(*args):
                return {**run(*args), **change}
            with self.subTest(change=change), patch.object(examples.selector, "check_example", side_effect=altered):
                result = self.check()
                self.assertNotIn("card", result)
                self.assertNotIn(examples.EXAMPLE, str(result))
                self.assertTrue(result["errors"])
        self.assertIn("card", self.check())
