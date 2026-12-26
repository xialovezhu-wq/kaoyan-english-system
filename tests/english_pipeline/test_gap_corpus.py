"""Offline corpus guards. All databases, captures and answer blocks here are invented."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import exam_lexicon as lex, exam_sense_examples as senses, reading_preparation as reading
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, load_json, object_sha256, text_sha256
from tests.english_pipeline import test_example_evidence as examples, test_properties_reading as papers


class CorpusTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.db = self.repo / lex.LEXICON_DB
        self.db.parent.mkdir(parents=True)
        db = self.enterContext(closing(sqlite3.connect(self.db, isolation_level=None)))
        db.executescript("""
            CREATE TABLE meta(name, value);
            CREATE TABLE papers(id, series, year);
            CREATE TABLE units(id, paper_id, scope, kind, text, surface_text, lemma_text);
        """)
        db.executemany("INSERT INTO meta VALUES (?,?)", [
            ("schema", json.dumps(lex.SCHEMA)),
            ("manifest", json.dumps({"coverage":{"I":"2010–2026","II":"2010–2026"}, "corpus_version":"fixture"})),
        ])
        db.executemany("INSERT INTO papers VALUES(?,?,?)",
                       [(f"{y}-{s}", s, y) for y in range(2010, 2027) for s in ("I", "II")] + [("2009-I", "I", 2009)])
        self.conn = db

    def test_status_uses_unique_modern_papers_not_manifest_totals(self):
        self.assertEqual(lex.status(db=self.db)["status"], "ready")
        for series in ("I", "II"):
            with self.subTest(series=series):
                self.conn.execute("UPDATE papers SET year=2011 WHERE series=? AND year=2010", (series,))
                with self.assertRaises(ValueError):
                    lex.status(db=self.db)
                self.conn.execute("UPDATE papers SET year=2010 WHERE id=?", ("2010-" + series,))
                self.conn.execute("INSERT INTO papers VALUES('extra',?,2026)", (series,))
                with self.assertRaises(ValueError):
                    lex.status(db=self.db)
                self.conn.execute("DELETE FROM papers WHERE id='extra'")
        self.conn.execute("DELETE FROM papers WHERE id='2026-I'")
        with self.assertRaises(ValueError):
            lex.status(db=self.db)

    def test_frequency_ignores_nonmain_years_but_keeps_legacy_i_separate(self):
        self.assertEqual(lex._counts([dict(series=s, year=y, n=1) for s in ("I","II") for y in (2009,2010,2026,2027)]),
                         dict(I=2, II=2, I_modern=2, I_legacy=1, I_with_legacy_reference=3))

    def passage(self, year, n, sentence):
        uid = f"{year}-I:p-section2-part-a-{n}-1"
        tokens = " ".join(lex.key(w) for w in lex.WORD.findall(sentence))
        self.conn.execute("INSERT INTO units VALUES(?,?,'main','passage',?,?,?)",
                          (uid, f"{year}-I", sentence, tokens, tokens))
        return uid

    def test_teaching_and_verified_earlier_exam_examples_survive_refresh_separately(self):
        current = "A light flashed."
        meaning = dict(pos="n.", meaning="lamp", example="A light shone.", translation="一盏灯亮了。")
        note = dict(item="light", source_form="light", context_meaning="lamp", sense_cue="a light",
                    evidence_kind="language_reference", meanings=[meaning])
        entry, = lex.enrich_vocabulary([note], node_text=current, references={lex.vocabulary_key(note): {}})
        model = dict(sentence=current, nodes=[dict(vocabulary=[entry])])
        earlier = "The light went out."
        layout = dict(rows=[[["s", earlier, "灯灭了。", "clause"]]], edges=[])
        uses = [dict(unit_id=self.passage(year, 1, earlier), surface="light", meaning="lamp",
                     example=earlier, translation="灯灭了。", structure=layout) for year in (2020, 2023)]

        def prepare(data):
            return dict(nodes=[dict(id="s")], aligned_text=dict(sentence=[["s", data["sentence"]]]))

        with patch.object(senses, "query", return_value=dict(reference_id="EXAM-READING-2022-T3")):
            for extra in ({"light": uses}, None):
                senses.attach(self.repo, model, "source", "S01", extra, prepare_example=prepare)
                self.assertEqual(entry["meanings"], [meaning])
                self.assertEqual([u["unit_id"] for u in entry["exam_usages"]], [uses[0]["unit_id"]])
        senses.attach(self.repo, model, "TEMP-1", "S01", prepare_example=prepare)
        self.assertEqual((entry["meanings"], entry["exam_usages"]), ([meaning], []))
        entry["meanings"] = [dict(meaning, example="The correct answer is A.")]
        with self.assertRaises(ValidationError):
            senses.attach(self.repo, model, "TEMP-1", "S01", prepare_example=prepare)

    def test_2025_binds_the_local_paper_to_english_i_part_a_and_the_same_text(self):
        article = self.repo / "articles/2025-english-i-text-2.md"
        article.parent.mkdir()
        alias = "EXAM-READING-2025-T2"
        article.write_text("# " + alias)
        paper = self.repo / "paper.pdf"
        paper.write_bytes(b"synthetic paper")
        atomic_write_json(self.repo / "raw/reference_sources/exam_pdf_manifest.json",
                          dict(sources=[dict(year=2025, role="exam_paper_authority", external_path=str(paper),
                                             sha256=reading.file_sha256(paper))]))
        corpus = self.repo / "raw/articles/exam-reading-corpus/2025/text-2.json"
        sentence = "Bright stars shone above the garden."
        atomic_write_json(corpus, dict(schema="exam_reading_practice_safe_v1", visibility="practice_safe",
                                       year=2025, text_no=2, reference_id=alias, source_id="SYN-2025",
                                       truth_pdf=str(paper), article_path=article.relative_to(self.repo).as_posix(),
                                       passage_paragraphs=[sentence], questions=[]))
        record = reading._article_record(self.repo, reading.resolve_article_source(
            self.repo, article.relative_to(self.repo).as_posix()))
        output = self.repo / reading.DEFAULT_OUTPUT
        atomic_write_json(output / "articles/SYN-2025.json", record)

        def check():
            return reading.query(output, source_id="SYN-2025", repo_root=self.repo, unit_id="S01")

        self.passage(2025, 1, sentence)
        with self.assertRaises(ValidationError):
            check()
        self.passage(2025, 2, "Another passage entirely.")
        with self.assertRaises(ValidationError):
            check()
        self.conn.execute("UPDATE units SET text=? WHERE id LIKE '%-2-1'", (sentence,))
        self.assertEqual(check()["unit"]["text"], sentence)
        self.conn.execute("UPDATE papers SET series='II' WHERE id='2025-I'")
        with self.assertRaises(ValidationError):
            check()
        self.conn.execute("UPDATE papers SET series='I' WHERE id='2025-I'")
        paper.write_bytes(b"changed")
        with self.assertRaises(ValidationError):
            check()


    def test_registered_paper_mirror_is_an_explicit_source_not_a_pdf_fallback(self):
        sentence = "Wind energy rose by 15 percent."
        self.passage(2025, 2, sentence)
        path = self.repo / "local-source.html"
        path.write_text("<html>" + sentence + "</html>")
        self.conn.execute("ALTER TABLE papers ADD COLUMN source TEXT")
        mirror = dict(paper_id="2025-I", series="I", year=2025, path=str(path),
                      role="original_question_page_mirror", sha256=reading.file_sha256(path))
        raw = self.repo / "raw/articles/exam-reading-corpus/2025/text-2.json"
        original = dict(source_id="LOCAL", reference_id="EXAM-READING-2025-T2", year=2025,
                        visibility="practice_safe", text_no=2, module_id="mod-section2-part-a-2",
                        paper_id=mirror["paper_id"], mirror_sha256=mirror["sha256"],
                        truth_extraction={"passage":"registered_paper_mirror"},
                        truth_pdf="related-booklet.pdf", passage_paragraphs=[sentence])
        record = dict(source_id="LOCAL",reference_id=original["reference_id"],
                      canonical_path=raw.relative_to(self.repo).as_posix(),
                      paragraphs=[{"text":sentence}], units=[{"kind":"article","text":sentence}])

        def check(src=mirror, page=original):
            self.conn.execute("UPDATE papers SET source=? WHERE id='2025-I'", (json.dumps(src),))
            atomic_write_json(raw, page)
            reading._check_2025_reading(self.repo, record)

        check()
        for edits in ({"module_id":"mod-section2-part-a-1"}, {"paper_id":"2025-II"},
                      {"truth_extraction":{}}, {"mirror_sha256":"d"*64}):
            with self.subTest(edits=edits), self.assertRaises(ValidationError):
                check(page=dict(original,**edits))
        for altered in (None, dict(mirror,year=2024), dict(mirror,series="II"),
                        dict(mirror,role="answer_analysis"), dict(mirror,sha256="c"*64)):
            with self.subTest(row=altered), self.assertRaises(ValidationError):
                check(src=altered)
        path.write_text("a replaced mirror")
        with self.assertRaises(ValidationError):
            check()
        path.write_text("<html>" + sentence + "</html>")
        # An existing PDF registration must never be bypassed by a mirror.
        paper = self.repo / original["truth_pdf"]
        paper.write_bytes(b"synthetic related document")
        atomic_write_json(self.repo/"raw/reference_sources/exam_pdf_manifest.json",
                          dict(sources=[dict(year=2025, role="exam_paper_authority",
                                             external_path=str(paper), sha256=reading.file_sha256(paper))]))
        check()
        paper.write_bytes(b"changed related document")
        with self.assertRaises(ValidationError):
            check()

    def test_2025_text_keeps_amounts_percentages_and_dates_in_order(self):
        sentence = "On 2025-12-09, costs rose by 15.5% to $1,234,567."
        uid = self.passage(2025, 2, sentence)
        source = dict(reference_id="EXAM-READING-2025-T2", canonical_path="articles/synthetic.md",
                      paragraphs=[dict(text=sentence)], units=[dict(kind="article", text=sentence)])

        def check(text):
            self.conn.execute("UPDATE units SET text=? WHERE id=?", (text, uid))
            reading._check_2025_reading(self.repo, source)

        for text in (sentence, sentence.replace("1,234,567", "1234567"), sentence.replace("1,234,567", "1 234 567"),
                     sentence.replace("1,234,567", "1 234 567"), sentence.replace("15.5%", "15.5 %")):
            check(text)
        for before, after in (("15.5", "99.5"), ("15.5", "155"), ("%", ""), ("$1,234,567", "$123,456"),
                              ("2025-12-09", "2025-09-12"), ("2025", "2024"), ("15.5", "-15.5"),
                              ("1,234,567", "1,23,4567")):
            with self.subTest(after=after), self.assertRaises(ValidationError):
                check(sentence.replace(before, after))

    def test_2025_numeric_suffixes_keep_units_clock_markers_and_magnitudes(self):
        sentence = "Costs fell by 15% while weight rose from 5kg to 15kg."
        uid = self.passage(2025, 2, sentence)

        def check(original, indexed):
            self.conn.execute("UPDATE units SET text=? WHERE id=?", (indexed, uid))
            reading._check_2025_reading(self.repo, dict(
                reference_id="EXAM-READING-2025-T2", canonical_path="articles/synthetic.md",
                paragraphs=[dict(text=original)], units=[dict(kind="article", text=original)]))

        check(sentence, sentence)
        check(sentence, sentence.replace("kg", " kg"))
        check(sentence.replace("kg", " kg"), sentence)
        for before, after in (("5kg", "5lb"), ("5kg", "5g"), ("5kg", "5"), ("15kg", "15 g")):
            with self.subTest(after=after), self.assertRaises(ValidationError):
                check(sentence, sentence.replace(before, after, 1))

        for original, spaced, changed in (
            ("9:30am", "9:30 AM", "9:30pm"),
            ("9:30 p.m.", "9:30PM", "9:30 a.m."),
            ("2h30min", "2 h 30 min", "2h30s"),
            ("1,024MB", "1024 MB", "1,024GB"),
            ("5MW", "5 MW", "5mW"),
            ("12Mbps", "12 Mbps", "12MBps"),
            ("2.5million", "2.5 million", "2.5billion"),
            ("5M", "5 M", "5m"),
            ("25µg", "25 μg", "25g"),
        ):
            with self.subTest(original=original):
                check("Reported " + original, "Reported " + spaced)
                with self.assertRaises(ValidationError):
                    check("Reported " + original, "Reported " + changed)


class ProtectedTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.source = "synthetic-review"
        fixture = papers.ReadingProperties()
        fixture.repo = self.repo
        fixture._paper(self.source, {"Q31":"A","Q32":"B","Q33":"D"})
        self.output = self.repo / reading.DEFAULT_OUTPUT
        self.path = self.repo / f"raw/protected/exam-reading-analysis/{self.source}.json"
        self.record = load_json(self.path)
        self.record["full_source_analysis_text"] = "private-full-source"
        self.record["questions"][0]["analysis_text"] = 'Earlier private analysis with \"quotes\" and } ]'
        self.record["questions"][1]["analysis_text"] = 'Chosen, quoted "分析" with { } and a new\nline.'
        self.record["questions"][2]["analysis_text"] = "Later private analysis"
        atomic_write_json(self.path, self.record)

    def query(self, grant="synthetic-review/Q32"):
        return reading.query_review(self.output, repo_root=self.repo, source_id=self.source, question_id="Q32",
                                    unlocked_question=grant)

    def test_legacy_reader_decodes_only_granted_block_and_its_key(self):
        decode = json.loads
        parsed = []

        def inspect(data, *args, **kwargs):
            parsed.append(str(data))
            return decode(data, *args, **kwargs)

        for compact in (False, True):
            self.path.write_text(json.dumps(self.record, ensure_ascii=compact, indent=None if compact else 2))
            with patch.object(json, "loads", side_effect=inspect):
                result = self.query()
            self.assertEqual(result["analysis_text"], self.record["questions"][1]["analysis_text"])
            self.assertEqual(result["correct_answer"], "B")
            for hidden in ("Earlier private", "Later private", "private-full-source"):
                self.assertNotIn(hidden, "".join(parsed))
                self.assertNotIn(hidden, str(result))

    def test_no_wrong_grant_or_duplicate_questions_or_key_drift(self):
        with patch.object(reading, "load_json", side_effect=AssertionError("no source read before a grant")):
            with self.assertRaises(ValidationError):
                self.query(self.source + "/Q31")
        for invalid in (dict(self.record, questions=self.record["questions"] * 2),
                        dict(self.record, answer_key={"32":"D"}), dict(self.record, year=2098)):
            atomic_write_json(self.path, invalid)
            with self.assertRaises(ValidationError):
                self.query()
        atomic_write_json(self.path, self.record)
        self.assertEqual(self.query()["correct_answer"], "B")

    def test_prepared_reader_seeks_only_one_question_and_refuses_stale_ranges(self):
        alias = "EXAM-READING-2099-T3"
        self.record["reference_id"] = alias
        atomic_write_json(self.path, self.record)
        index_path = self.path.with_name("index.json")
        index = load_json(index_path)
        index["records"][0]["reference_id"] = alias
        atomic_write_json(index_path, index)
        companion = self.path.with_suffix(".md")
        companion.write_text("Publisher companion")
        (self.repo / "articles").mkdir()
        (self.repo / "articles/test.md").write_text("# " + alias)
        atomic_write_json(self.repo / "raw/articles/exam-reading-corpus/2099/text-3.json", dict(
            schema="exam_reading_practice_safe_v1", visibility="practice_safe", source_id=self.source,
            reference_id=alias, article_path="articles/test.md", passage_paragraphs=["Synthetic passage."],
            protected_analysis_path=companion.relative_to(self.repo).as_posix(),
            questions=[dict(number=n, prompt="Prompt", options={k:"option" for k in "ABCD"}) for n in (31,32,33)]))
        self.output = self.repo / "prepared"
        self.assertEqual(reading.build(self.repo, self.output)["protected_reference_count"], 1)
        for path in self.output.rglob("*.json"):
            self.assertNotIn("private", path.read_text())
            self.assertNotIn("Chosen, quoted", path.read_text())
        locator = load_json(self.output / "protected-reference-index.json")
        layout = locator["entries"][0]["question_ranges"]
        permitted = [*layout["header"].values(), layout["questions"]["32"], layout["keys"]["32"]]
        seen = []
        original = Path.open

        def tracked(path, *args, **kwargs):
            file = original(path, *args, **kwargs)
            if path == self.path:
                read = file.read

                def bounded(n=-1):
                    seen.append([file.tell(), file.tell() + n])
                    self.assertIn(seen[-1], permitted)
                    return read(n)

                file.read = bounded
            return file

        with patch.object(Path, "open", tracked), patch("english_pipeline.review_ranges._locations",
                                                        side_effect=AssertionError("rescanned source")):
            first, second = self.query(), self.query()
            self.assertEqual(first, second)
            self.assertCountEqual(seen, permitted * 2)
        self.record["questions"][1]["analysis_text"] = self.record["questions"][1]["analysis_text"].replace("Chosen", "Edited")
        atomic_write_json(self.path, self.record)
        with self.assertRaises(ValidationError):
            self.query()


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
