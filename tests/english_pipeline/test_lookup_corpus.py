"""Offline coverage and teaching examples on synthetic, read-only exam data."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import exam_lexicon as lex, exam_sense_examples as senses
from english_pipeline.article_figures import reading_lookup_texts
from english_pipeline.errors import ValidationError
from tests.english_pipeline import test_exam_lexicon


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

    def test_local_legacy_lookup_without_coverage_does_not_certify_the_inventory(self):
        fixture = test_exam_lexicon.LexiconCountTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with closing(sqlite3.connect(fixture.db)) as db, db:
            db.execute("UPDATE meta SET value=? WHERE name='manifest'", (json.dumps({"corpus_version":"local"}),))
        before = fixture.db.read_bytes()
        local = fixture.reference("make", "made", "lemma")
        self.assertEqual((local["counts"]["I"], local["coverage"], local["corpus_version"]), (3, {}, "local"))
        with self.assertRaises(ValueError):
            lex.status(db=fixture.db)
        self.assertEqual(fixture.db.read_bytes(), before)
        for manifest in ({"coverage": {}}, {"corpus_version": "local", "coverage": ["ambiguous"]},
                         {"corpus_version": "local", "coverage": {"I": "all"}}):
            with closing(sqlite3.connect(fixture.db)) as db, db:
                db.execute("UPDATE meta SET value=? WHERE name='manifest'", (json.dumps(manifest),))
            with self.subTest(manifest=manifest):
                ref = fixture.reference("make", "made", "lemma")
                self.assertEqual((ref["status"], ref["counts"]), ("unavailable", None))

    def test_refresh_keeps_only_complete_authorized_legacy_examples(self):
        sentence = "Two lights flashed."
        meaning = dict(pos="n.", meaning="lamp", example="A light shone.", translation="一盏灯亮了。")
        current = dict(meaning, source="current_sentence", example=sentence)
        stale = dict(meaning, source="current_sentence", example="A stale sentence.")
        partial = dict(meaning, example="An unfinished example.", translation="  ")
        note = dict(item="light", source_form="lights", evidence_kind="language_reference",
                    context_meaning="lamp", sense_cue="two lights", meanings=[partial])
        with self.assertRaises(ValueError):
            lex.enrich_vocabulary([note], node_text=sentence, references={lex.vocabulary_key(note): {}})
        for field in ("vocabulary", "comparison_vocabulary"):
            with self.subTest(field=field):
                entry = dict(note, meanings=[meaning, stale, partial, None, current])
                node = {field: [entry]}
                model = dict(sentence=sentence, nodes=[node])
                senses.attach(self.repo, model, "TEMP-1", "S01", prepare_example=None)
                self.assertEqual(entry["meanings"], [meaning, current])
                visible = list(reading_lookup_texts(model))
                self.assertIn(meaning["example"], visible)
                self.assertNotIn(stale["example"], visible)
                self.assertNotIn(partial["example"], visible)
                node["parts"] = [dict(translation_protected=True)]
                with self.assertRaises(ValidationError):
                    senses.attach(self.repo, model, "TEMP-1", "S01", prepare_example=None)

    def test_refresh_rechecks_exact_dictionary_sense_before_redacting_the_reference(self):
        sentence = "A light flashed."
        meaning = dict(pos="n.", meaning="lamp", example="A light shone.", translation="一盏灯亮了。",
                       source="oewn-light-1")
        note = dict(item="light", source_form="light", evidence_kind="language_reference",
                    context_meaning="lamp", sense_cue="a light", meanings=[meaning])
        valid_sense = {"id": meaning["source"], "examples": [meaning["example"]]}
        for senses_in, valid in (([valid_sense], True), ([], False),
                                  ([dict(valid_sense, examples=["Other example."])], False),
                                  ([dict(valid_sense, id="oewn-light-2")], False),
                                  ([dict(valid_sense, examples="A light shone. Longer passage.")], False),
                                  ([valid_sense, valid_sense], False)):
            with self.subTest(senses=senses_in):
                ref = dict(senses=senses_in)
                if not valid:
                    with self.assertRaises(ValueError):
                        lex.enrich_vocabulary([note], node_text=sentence, references={lex.vocabulary_key(note): ref})
                entries = [dict(note, reference=ref) for _ in range(2)]
                model = dict(sentence=sentence, nodes=[dict(vocabulary=entries)])
                senses.attach(self.repo, model, "TEMP-1", "S01", prepare_example=None)
                for entry in entries:
                    self.assertEqual(entry["meanings"], [meaning] if valid else [])
                    self.assertNotIn("senses", entry["reference"])
                self.assertEqual(ref, dict(senses=senses_in))
                senses.attach(self.repo, model, "TEMP-1", "S01", prepare_example=None)
                self.assertNotIn(meaning["example"], list(reading_lookup_texts(model)))

    def test_redacted_dictionary_refresh_requires_the_same_corpus_and_source(self):
        fixture = test_exam_lexicon.LexiconCountTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        repo = self.repo / "dictionary"
        path = repo / lex.LEXICON_DB
        path.parent.mkdir(parents=True)
        path.write_bytes(fixture.db.read_bytes())
        meaning = dict(pos="v.", meaning="produce", example="They make chairs.", translation="他们做椅子。",
                       source="oewn-make-1")
        sense = dict(id=meaning["source"], examples=[meaning["example"]])
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO entries VALUES (?,?)", ("make", json.dumps({"senses": [sense]})))
        sentence = "They made tables."
        note = dict(item="make", source_form="made", evidence_kind="language_reference",
                    context_meaning="produce", sense_cue="made tables", meanings=[meaning])
        entry, = lex.enrich_vocabulary([note], node_text=sentence, db=path)
        model = dict(sentence=sentence, nodes=[dict(vocabulary=[entry])])
        before = path.read_bytes()
        for _ in range(2):
            senses.attach(repo, model, "TEMP-1", "S01", prepare_example=None)
            self.assertEqual(entry["meanings"], [meaning])
            self.assertNotIn("senses", entry["reference"])
        self.assertEqual(path.read_bytes(), before)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE meta SET value=? WHERE name='manifest'", (json.dumps({"corpus_version": "v2"}),))
        senses.attach(repo, model, "TEMP-1", "S01", prepare_example=None)
        self.assertEqual(entry["meanings"], [])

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
