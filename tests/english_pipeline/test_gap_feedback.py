"""Offline, synthetic day receipts and a browser-independent evening page fixture."""
from contextlib import closing
from copy import deepcopy
from html.parser import HTMLParser
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import evening_feedback as feedback, evening_render, exam_lexicon
from english_pipeline.errors import ValidationError
from english_pipeline.memory_store import build_memory_projection
from english_pipeline.packages import create_conversation_package
from english_pipeline.util import atomic_write_json, file_sha256, load_json, object_sha256, sentence_sha256
from tests.english_pipeline.test_memory_store import MemoryFixture

DAY = "2026-09-01"
SOURCE = "Rare birds that pilots who fly here admire take off."
EXAMPLE = "A flock will take off."
LOCATOR = "2022-I:p-section2-part-a-2-3"
TRANSLATION = "一群鸟将飞起。"
PLAN = dict(minutes=30, tasks=[dict(label="读句", minutes=12), dict(label="回忆", minutes=18)])
NON_OBJECTS = ([], None, 7, "invalid", True)


def write_event(state, n, supersedes=None):
    eid = f"EVT-20260901-{n:016X}"
    sentence = "The birds fly."
    event = dict(schema_version="english_capture_event_v1", event_id=eid, event_type="sentence_captured",
                 idempotency_key=eid, request_sha256="a" * 64, occurred_at=DAY + "T08:00:00+08:00",
                 article=dict(article_id="A", source_id="A", source_hash="a" * 64, source_article="test.md"),
                 source=dict(source_sentence=sentence, sentence_id="S1", sentence_hash=sentence_sha256(sentence),
                             source_kind="article"),
                 learning=dict(first_translation="合成隐私", user_evidence_verbatim=None, evidence_states=[],
                               evidence_origin="synthetic_fixture", user_evidence=[]),
                 candidates=[], producer=dict(role="foreground_producer", name="tests", version="1"),
                 formal_write_count=0, formal_writeback="none")
    if supersedes:
        event.update(event_type="sentence_correction", supersedes_event_id=supersedes, correction_reason="fixture")
    atomic_write_json(state / "events" / DAY / f"{eid}.json", event)
    return eid


class FeedbackReadbackTests(MemoryFixture):
    def published_day(self):
        from tests.english_pipeline import test_evening_coverage as coverage

        case = coverage.EveningCoverageTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        document = case.prepare()
        ready = feedback.publish_day(case.repo, case.state, coverage.DAY, document)
        return case, document, ready

    def test_non_object_author_and_current_receipt_follow_distinct_recovery_paths(self):
        case, document, ready = self.published_day()
        author, current = case.day_state / "author.json", case.day_state / "current.json"
        page = Path(ready["page"])
        unchanged = (author.read_bytes(), current.read_bytes(), page.read_bytes())
        for value in NON_OBJECTS:
            data = json.dumps(value).encode()
            with self.subTest(author=value):
                author.write_bytes(data)
                result = case.resume("AUTHORING_REQUIRED")
                self.assertEqual(result["reason"], "invalid_author_document")
                self.assertEqual((author.read_bytes(), current.read_bytes(), page.read_bytes()), (data, *unchanged[1:]))
            with self.subTest(receipt=value):
                atomic_write_json(author, document)
                current.write_bytes(data)
                self.assertEqual(case.resume("READY"), ready)
                self.assertEqual((author.read_bytes(), current.read_bytes(), page.read_bytes()), unchanged)

    def test_non_object_nightly_receipts_preserve_pending_diagnostics_and_input(self):
        directory = self.state / "receipts/nightly" / DAY
        directory.mkdir(parents=True)
        files = {directory / f"{i}.json": json.dumps(v).encode() for i, v in enumerate(NON_OBJECTS)}
        for path, data in files.items():
            path.write_bytes(data)
        result = feedback.after_formal(self.repo, self.state, {"authorization": {"study_date": DAY}},
                                       {"status": "VERIFIED_CURRENT"})
        self.assertEqual(result["status"], "FEEDBACK_PENDING")
        self.assertEqual(result["unverified_receipt_count"], len(files))
        self.assertEqual(result["verified_completed"], [])
        self.assertEqual(result["formal_write_count"], 0)
        self.assertEqual({path: path.read_bytes() for path in files}, files)

    def test_malformed_closeout_inputs_do_not_claim_verified_delivery(self):
        local = {"status": "VERIFIED_CURRENT"}
        receipt = {"authorization": {"study_date": DAY}}
        for value in NON_OBJECTS:
            for submitted, readback, expected in [(value, local, "NO_STUDY_DATE"),
                                                  ({"authorization": value}, local, "NO_STUDY_DATE"),
                                                  (receipt, value, "WAITING_FOR_NATIVE_READBACK")]:
                with self.subTest(submitted=submitted, readback=readback):
                    result = feedback.after_formal(self.repo, self.state, submitted, readback)
                    self.assertEqual(result["status"], expected)
                    self.assertEqual(result["formal_write_count"], 0)
        self.assertFalse((self.state / "evening-feedback").exists())

    def test_non_object_dispositions_cannot_interrupt_pending_readback(self):
        batch = "EN-BATCH-20260901-123456789012"
        manifest = dict(study_date=DAY, package_documents=[])
        atomic_write_json(self.state / "nightly" / DAY / (batch + ".manifest.json"), manifest)
        for value in NON_OBJECTS:
            receipt = dict(receipt_id="EN-RECEIPT-1234567890ABCDEF", batch_id=batch, mode="apply", status="APPLIED",
                           package_ids=["fixture"], package_sha256s=["a" * 64], package_dispositions=value)
            atomic_write_json(self.state / "receipts/nightly" / DAY / "synthetic.json", receipt)
            with self.subTest(value=value), patch.object(feedback, "validate_canonical_writer_closeout",
                                                         return_value=(receipt, manifest)):
                result = feedback.after_formal(self.repo, self.state, {"authorization": {"study_date": DAY}},
                                               {"status": "VERIFIED_CURRENT"})
                self.assertEqual(result["status"], "FEEDBACK_PENDING")
                self.assertEqual(result["unverified_receipt_count"], 1)
                self.assertFalse(result["verified_completed"])

    def test_incompatible_author_draft_returns_to_authoring_without_replacing_files(self):
        case, document, ready = self.published_day()
        author, current = case.day_state / "author.json", case.day_state / "current.json"
        page = Path(ready["page"])
        existing = page.read_bytes()
        for card in [None, dict(unit="S01", zh="见解析"), dict(unit="S01", zh="纸船漂浮。",
                     nodes=[dict(en="float", zh="drift", role="verb", relation="predicate")])]:
            with self.subTest(card=card):
                draft = deepcopy(document)
                draft["groups"][0]["cards"] = [card]
                atomic_write_json(author, draft)
                atomic_write_json(current, dict(ready, author_sha256=object_sha256(draft), reference_basis="old"))
                prior = (author.read_bytes(), current.read_bytes())
                result = case.resume("AUTHORING_REQUIRED")
                self.assertEqual(result["next_action"], "prepare-evening-feedback")
                self.assertEqual(result["prior_draft"], str(author))
                self.assertEqual((author.read_bytes(), current.read_bytes(), page.read_bytes()), (*prior, existing))

    def test_cached_brief_is_bound_to_current_checked_content(self):
        case, _, ready = self.published_day()
        current = case.day_state / "current.json"
        for i, field, value in [(0, "title", "Q31: D"), (1, "first_action", "PROTECTED-LEAK")]:
            with self.subTest(field=field):
                bad = deepcopy(ready)
                bad["brief"][i][field] = value
                bad["unreviewed_text"] = "PROTECTED-LEAK"
                atomic_write_json(current, bad)
                self.assertEqual(case.resume("READY"), ready)
                self.assertEqual(load_json(current)["brief"], ready["brief"])

    def test_stale_page_and_matching_receipt_cannot_replace_the_checked_render(self):
        case, _, ready = self.published_day()
        page = Path(ready["page"])
        original = page.read_bytes()
        page.write_bytes(original.replace(b"Paper boats float.", b"Other text."))
        atomic_write_json(case.day_state / "current.json", dict(ready, page_sha256=file_sha256(page)))
        self.assertEqual(case.resume("READY"), ready)
        self.assertEqual(page.read_bytes(), original)

    def test_readback_accepts_only_the_bound_legacy_capture_receipt_for_that_day(self):
        from english_pipeline.events import load_events
        from english_pipeline.migrations import write_migration_receipt
        from english_pipeline.views import quick_capture_projection_binding

        eid = write_event(self.state, 1)
        path = self.state / "events" / DAY / (eid + ".json")
        legacy = load_json(path)
        legacy["candidates"] = [dict(item="birds", candidate_type="单词", meaning="鸟", decision="长期库候选")]
        atomic_write_json(path, legacy)
        original = path.read_bytes()
        store = self.state / "migrations/event-v2"
        self.assertEqual(feedback.resume_day(self.repo, self.state, DAY)["status"], "FEEDBACK_PENDING")
        self.assertFalse(store.exists())
        receipt_path, receipt = write_migration_receipt(path, store)
        seal = receipt_path.read_bytes()
        expected, = load_events(self.state)
        self.assertEqual(expected["candidates"][0]["decision"], "long_term_candidate")
        captures = quick_capture_projection_binding([expected], article_id=None, study_date=DAY)
        # Neither the event nor a content-addressed receipt from a different day is a dependency.
        atomic_write_json(self.state / "events/2026-09-02/unrelated.json", {"unrelated": True})
        atomic_write_json(store / "EN-MIG-000000000000000000000000.json", {"unrelated": True})
        current = feedback.resume_day(self.repo, self.state, DAY)
        self.assertEqual(current["status"], "NO_COMPLETED_UNITS")
        self.assertEqual(current["card_readback"]["captures"], 1)
        self.assertEqual(current["card_readback"]["sha256"], object_sha256([captures, [], 0]))
        self.assertEqual(current, feedback.after_formal(
            self.repo, self.state, {"authorization": {"study_date": DAY}}, {"status": "VERIFIED_CURRENT"}))
        self.assertEqual((path.read_bytes(), receipt_path.read_bytes()), (original, seal))
        for changes in (dict(source_event_id=eid + "-other"), dict(effective_event_sha256="0" * 64),
                        dict(migration_id="EN-MIG-000000000000000000000000"), dict(formal_write_count=1)):
            with self.subTest(changes=changes):
                atomic_write_json(receipt_path, {**receipt, **changes})
                self.assertEqual(feedback.resume_day(self.repo, self.state, DAY)["status"], "FEEDBACK_PENDING")
        self.assertEqual(path.read_bytes(), original)

    def test_missing_original_does_not_hide_other_verified_identities(self):
        ids = [f"EN-PKG-20260901-{i:016X}" for i in range(5)]
        directory = self.state / "receipts/nightly" / DAY
        for i, selected in enumerate((ids[:2], ids[2:3], ids[3:4], ids[4:])):
            receipt = dict(mode="apply" if i != 3 else "dry_run", status="APPLIED", receipt_id=f"receipt-{i}",
                           package_ids=selected, package_sha256s=["a" * 64] * len(selected),
                           package_dispositions={p: "completed" for p in selected})
            atomic_write_json(directory / f"{i}.json", receipt)

        def batch(repo, state, day, path, receipt):
            if receipt["receipt_id"] == "receipt-0":
                raise FileNotFoundError("sensitive original text")
            return receipt, {}, "native_readback" if receipt["receipt_id"] == "receipt-2" else None

        def original(repo, state, pid, digest):
            if pid == ids[1]:
                raise FileNotFoundError("sensitive original text")
            self.assertEqual(digest, "a" * 64)
            return self.repo

        invocation = (self.repo, self.state, {"authorization": {"study_date": DAY}}, {"status": "VERIFIED_CURRENT"})
        with patch.object(feedback, "_writer_batch", side_effect=batch), \
                patch.object(feedback, "package_root", side_effect=original):
            result = feedback.after_formal(*invocation)
            self.assertEqual(result, feedback.after_formal(*invocation))
            self.assertEqual(result, feedback.resume_day(self.repo, self.state, DAY))
        self.assertEqual(result["status"], "FEEDBACK_PENDING")
        self.assertEqual(result["formal_write_count"], 0)
        self.assertEqual(result["verified_receipts"], ["receipt-1", "receipt-2"])
        self.assertEqual(result["unverified_receipt_count"], 1)
        self.assertEqual([x["package_id"] for x in result["verified_completed"]], [ids[2]])
        self.assertEqual([x["package_id"] for x in result["readable_originals"]], [ids[0], *ids[2:4]])
        self.assertEqual([x["package_id"] for x in result["unavailable_originals"]], [ids[1]])
        self.assertNotIn("sensitive", str(result))
        self.assertNotIn(ids[4], str(result))
        self.assertFalse((self.state / "evening-feedback").exists())

    def test_unsealed_batch_still_verifies_real_fixture_packages_individually(self):
        originals = []
        for name in ("good", "broken"):
            root, package = create_conversation_package(self.state, dict(
                segment_key=name, idempotency_key=name, thread_ref=name, occurred_at=DAY + "T08:00:00+08:00",
                source=dict(source_kind="article", answer_exposure="answer_free", sentence_id="S01",
                            source_id="SYN", source_hash="a" * 64, source_sentence=SOURCE),
                conversation=[dict(role="user", content="Private synthetic response.")]))
            originals.append(dict(package_id=package["package_id"], sha256=package["package_sha256"]))
        # Simulate an unreadable hot original. Both directories stay local.
        (root / "conversation.json").write_text("{", encoding="utf-8")
        atomic_write_json(self.state / "receipts/nightly" / DAY / "missing-manifest.json", dict(
            mode="apply", status="APPLIED", batch_id="EN-BATCH-20260901-123456789012",
            package_ids=[p["package_id"] for p in originals], package_sha256s=[p["sha256"] for p in originals]))
        result = feedback.resume_day(self.repo, self.state, DAY)
        self.assertEqual(result["readable_originals"], originals[:1])
        self.assertEqual(result["unavailable_originals"], originals[1:])
        self.assertEqual(result["verified_completed"], [])
        self.assertNotIn("Private", str(result))

    def test_day_cards_follow_native_budget_and_keep_protected_text_out(self):
        self.record["episodes"] = [{**self.record["episodes"][0], "episode_id": f"E-{i:02}",
                                    "first_attempt": "较长的合成首译" * 75} for i in range(16)]
        self.record["episodes"].append({**self.record["episodes"][0], "episode_id": "E-OTHER",
                                        "study_date": "2026-09-02"})
        self.publish()
        private = deepcopy(self.record)
        private.update(key="syntax:secret", aliases=[], visibility="protected")
        private["episodes"] = [{**private["episodes"][0], "episode_id": "E-SECRET"}]
        self.publish(private)
        build_memory_projection(self.repo, self.state)
        eid = write_event(self.state, 1)
        write_event(self.state, 2, eid)
        write_event(self.state, 3)
        atomic_write_json(self.state / "events/2026-09-02/unrelated.json", {"no": "other day scan"})
        result = feedback.resume_day(self.repo, self.state, DAY)
        self.assertEqual(result["status"], "NO_COMPLETED_UNITS")
        proof = result["card_readback"]
        self.assertEqual((proof["captures"], proof["observations"]), (2, 16))
        self.assertEqual(len(proof["sha256"]), 64)
        self.assertNotIn("secret", str(result))
        self.assertNotIn("合成", str(result))
        self.assertEqual(result, feedback.resume_day(self.repo, self.state, DAY))
        write_event(self.state, 4)
        self.assertNotEqual(proof["sha256"], feedback.resume_day(self.repo, self.state, DAY)["card_readback"]["sha256"])

    def test_unreadable_summary_is_not_reported_as_an_empty_day(self):
        self.publish()
        result = feedback.resume_day(self.repo, self.state, DAY)
        self.assertEqual(result["card_readback"]["status"], "summary_index_unavailable")
        self.assertIsNone(result["card_readback"]["observations"])

    def lexicon_day(self):
        group, entry, _ = fixture()
        entry["cards"][0].pop("observation")
        entry["terms"][1].pop("user_translation")
        path = self.repo / exam_lexicon.LEXICON_DB
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db, db:
            lexicon(db)
            db.execute("CREATE TABLE meta(name,value)")
            db.executemany("INSERT INTO meta VALUES (?,?)", [("schema", json.dumps(exam_lexicon.SCHEMA)),
                                                              ("manifest", "{}")])
        scope = dict(study_date=DAY, receipts=["fixture"], pending={}, packages=group["packages"])
        scope["scope_sha256"] = object_sha256(scope)
        self.enterContext(patch.object(feedback, "collect_day", return_value=scope))
        self.enterContext(patch.object(feedback, "sources_for_day", return_value={"g": group}))
        document = dict(schema_version=feedback.SCHEMA, study_date=DAY, groups=[entry],
                        scope_sha256=scope["scope_sha256"], reviewed_visibility="answer_free", review_plan=PLAN)
        return path, document

    def test_bad_event_time_and_nested_legacy_values_stay_pending_without_writing(self):
        eid = write_event(self.state, 1)
        path = self.state / "events" / DAY / (eid + ".json")
        original = load_json(path)
        legacy = dict(original, candidates=[
            dict(item="birds", candidate_type="单词", meaning="鸟", decision="长期库候选")])
        invalid = [dict(original, occurred_at=v) for v in (
            None, True, 7, {}, [], "", "wrong-date", "0001-01-01T00:00:00+14:00",
            "9999-12-31T23:59:59-12:00", "2026-08-31T15:59:59Z")]
        for field in ("source", "learning"):
            invalid.extend(dict(legacy, **{field: v}) for v in NON_OBJECTS)
        invalid.extend(dict(legacy, observed_signals=[v]) for v in NON_OBJECTS)
        for i, event in enumerate(invalid):
            with self.subTest(case=i):
                atomic_write_json(path, event)
                before = path.read_bytes()
                result = feedback.after_formal(self.repo, self.state, {"authorization": {"study_date": DAY}},
                                               {"status": "VERIFIED_CURRENT"})
                self.assertEqual(result["status"], "FEEDBACK_PENDING")
                self.assertEqual(result["formal_write_count"], 0)
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse((self.state / "migrations").exists())
        atomic_write_json(path, dict(original, occurred_at="2026-08-31T16:00:00Z"))
        self.assertEqual(feedback.resume_day(self.repo, self.state, DAY)["card_readback"]["captures"], 1)

    def test_bad_dictionary_entries_preserve_prior_page_until_reference_recovers(self):
        path, document = self.lexicon_day()
        ready = feedback.publish_day(self.repo, self.state, DAY, document)
        state = self.state / "evening-feedback" / DAY
        files = (state / "author.json", state / "current.json", Path(ready["page"]))
        before = [p.read_bytes() for p in files]
        malformed = [None, "{", *map(json.dumps, NON_OBJECTS)]
        malformed += [json.dumps(dict(translations=v)) for v in [None, True, 7, "一群鸟", {"一群鸟": "鸟群"},
                                                                  [None], ["一群鸟", {}], [["一群鸟"]]]]
        for value in malformed:
            with self.subTest(value=value):
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("UPDATE entries SET data=? WHERE item='flock'", (value,))
                result = feedback.after_formal(self.repo, self.state, {"authorization": {"study_date": DAY}},
                                               {"status": "VERIFIED_CURRENT"})
                self.assertEqual(result["status"], "FEEDBACK_PENDING")
                self.assertEqual(result["formal_write_count"], 0)
                self.assertEqual([p.read_bytes() for p in files], before)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE entries SET data=? WHERE item='flock'", (json.dumps(dict(translations=["一群"])),))
        self.assertEqual(feedback.resume_day(self.repo, self.state, DAY), ready)

    def test_card_change_during_render_cannot_seal_a_stale_ready_page(self):
        path, document = self.lexicon_day()
        render = evening_render.render

        def interrupted(*args):
            write_event(self.state, 9)
            return render(*args)

        with patch.object(evening_render, "render", side_effect=interrupted), \
                self.assertRaisesRegex(ValidationError, "day scope changed"):
            feedback.publish_day(self.repo, self.state, DAY, document)
        self.assertFalse((self.state / "evening-feedback" / DAY / "current.json").exists())
        ready = feedback.resume_day(self.repo, self.state, DAY)
        self.assertEqual(ready["status"], "READY")
        self.assertEqual(ready["card_readback"]["captures"], 1)
        self.assertEqual(ready["scope_sha256"], document["scope_sha256"])
        self.assertIn("30 分钟复盘", Path(ready["page"]).read_text(encoding="utf-8"))
        self.assertEqual(ready, feedback.resume_day(self.repo, self.state, DAY))
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE entries SET data=? WHERE item='flock'", (json.dumps(dict(translations=["一群飞鸟"])),))
        history = self.repo / "review/personalized/history/index.html"
        history.parent.mkdir()
        history.write_text("Synthetic history", encoding="utf-8")
        with patch.object(evening_render, "render", wraps=render) as renderer:
            refreshed = feedback.resume_day(self.repo, self.state, DAY)
            self.assertEqual(renderer.call_count, 1)
        self.assertNotEqual(ready["page_sha256"], refreshed["page_sha256"])
        page = Path(refreshed["page"]).read_text(encoding="utf-8")
        self.assertIn("词典义 · 一群飞鸟", page)
        self.assertIn('../history/index.html', page)
        write_event(self.state, 10)
        self.assertEqual(feedback.resume_day(self.repo, self.state, DAY)["card_readback"]["captures"], 2)


def fixture():
    identity = dict(source_kind="article", answer_exposure="answer_free")
    group = dict(id="g", packages=[dict(package_id="p", sentence_id="S01", unit_id="S01", **identity)],
                 units={"S01": SOURCE}, prepared_article=True)
    roots = {"p": ([dict(role="user", content="稀有的鸟被脱下。")], dict(source_sentence=SOURCE, **identity))}
    nodes = [dict(id="outer", en="that pilots who fly here admire", zh="飞行员欣赏的", role="定语从句",
                  relation="修饰 birds"),
             dict(id="inner", parent="outer", en="who fly here", zh="飞到此地的", role="定语从句",
                  relation="修饰 pilots", parts=[dict(en="who", zh="那些人", role="主语"),
                                               dict(en="fly here", zh="飞到这里", role="谓语与状语")])]
    card = dict(unit="S01", zh="在这里飞行的飞行员欣赏的珍稀鸟类起飞了。", nodes=nodes,
                observation=dict(package_id="p", message=0, quote="稀有的鸟被脱下。", feedback="这里在说鸟起飞。"))
    exam = dict(locator=LOCATOR, quote=EXAMPLE, translation=TRANSLATION,
                glosses=[dict(form="flock", meaning="鸟群")])
    phrase = dict(unit="S01", item="take off", form="take off", pos="v.", meaning="起飞",
                  collocation="birds take off", translation=card["zh"], user_translation="脱下",
                  parts=[dict(form="take", meaning="与 off 构成动词短语"), dict(form="off", meaning="离开地面")],
                  exam_example=exam, writing="可用于描述突然增长。", example="Sales take off.",
                  example_zh="销量激增。", other_uses=[
                      dict(example="A flock may take off.", meaning="起飞", translation="一群鸟可能飞起来。",
                           glosses=[dict(form="flock", meaning="一群鸟")]),
                      dict(example=EXAMPLE, meaning="起飞", kind="exam", locator=LOCATOR, translation=TRANSLATION)])
    word = dict(unit="S01", item="rare", form="Rare", pos="adj.", meaning="稀有的",
                collocation="rare birds", translation=card["zh"])
    entry = dict(id="g", mode="reading", title="Flight", cards=[card], terms=[word, phrase],
                 patterns=[dict(unit="S01", title="动词短语", relation="take off 表示离地。", examples=[exam])])
    return group, entry, roots


def lexicon(conn):
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE counts(item,mode,scope,series,year,n);
        CREATE TABLE phrase_cache(item);
        INSERT INTO phrase_cache VALUES ('take off');
        CREATE TABLE papers(id,year,series);
        INSERT INTO papers VALUES ('2022-I',2022,'I');
        CREATE TABLE units(id,paper_id,text,kind,scope);
        CREATE TABLE entries(item,data);
    """)
    conn.execute("INSERT INTO units VALUES (?,?,?,?,?)", (LOCATOR, "2022-I", EXAMPLE, "passage", "main"))
    conn.executemany("INSERT INTO entries VALUES (?,?)", [
        (item, json.dumps(dict(translations=[meaning]))) for item, meaning in
        (("flock", "一群"), ("sales", "销量"), ("may", "见解析"), ("will", "正确答案是 A"))])


def checked(repo, conn, group, entry, roots):
    return feedback._check_semantics(repo, repo / "intake", group, entry, conn, roots)


class FeedbackSemanticsTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        lexicon(self.db)
        self.group, self.entry, self.roots = fixture()

    def checked(self):
        return checked(self.repo, self.db, self.group, self.entry, self.roots)

    def test_mixed_other_uses_require_exact_sources_and_per_example_labels(self):
        page = evening_render.render(DAY, [self.checked()], dict(pending={}))
        self.assertEqual(page.count("真题 · " + LOCATOR), 3)
        self.assertEqual(page.count("教学变式"), 2)
        self.assertNotIn("正确答案", page)
        self.assertNotIn("见解析", page)
        alternate = self.entry["terms"][1]["other_uses"][1]
        for fields in [dict(locator="other"), dict(example="The wrong passage."), dict(kind="teaching_variant"),
                       dict(kind="exam", locator=None), dict(kind="official")]:
            with self.subTest(fields=fields), patch.dict(alternate, fields), self.assertRaises(ValidationError):
                self.checked()

    def test_exact_translation_and_phrase_parts_bind_one_source(self):
        term = self.entry["terms"][1]
        page = evening_render.render(DAY, [self.checked()], dict(pending={}))
        self.assertIn("原话摘录「稀有的鸟被<mark>脱下</mark>。」 · 本句义「起飞」", page)
        self.assertIn("组内义 · 离开地面", page)
        for fields in [dict(user_translation="虚构"), dict(parts=[]), dict(parts=term["parts"][:1]),
                       dict(parts=[dict(form="here", meaning="此地")])]:
            with self.subTest(fields=fields), patch.dict(term, fields), self.assertRaises(ValidationError):
                self.checked()
        self.group["units"]["S02"] = "The birds take off."
        term["unit"] = "S02"
        with self.assertRaisesRegex(ValidationError, "verified translation"):
            self.checked()

    def test_mixed_article_cannot_publish_protected_personal_evidence(self):
        secret = "这句话含有仅限本题使用的内容。"
        private = dict(question_id="Q31", unit_id="Q31", answer_exposure="protected", source_kind="question")
        public = dict(unit_id="S01", answer_exposure="answer_free", source_kind="article")
        self.entry["cards"][0]["observation"].update(
            package_id="q", message=1, prompt_message=0, quote=secret)
        self.entry["terms"][1]["user_translation"] = "仅限本题"
        for frozen, source in [(private, private), (private, public), (public, private),
                               (public, dict(public, unit_id="Q31-A"))]:
            self.group["packages"] = self.group["packages"][:1] + [dict(package_id="q", **frozen)]
            self.roots["q"] = ([dict(role="assistant", content=SOURCE), dict(role="user", content=secret)],
                               dict(source, source_sentence="Different question."))
            with self.subTest(frozen=frozen, source=source), self.assertRaises(ValidationError):
                self.checked()
        self.roots["q"] = ([dict(role="assistant", content=SOURCE),
                            dict(role="user", content=secret, metadata={"protected": True})],
                           dict(public, source_sentence=SOURCE))
        with self.assertRaises(ValidationError):
            self.checked()

    def test_later_reply_and_negation_keep_their_full_quoted_context(self):
        reply = "不是“脱下”，这里是起飞。"
        self.roots["p"][0].extend([dict(role="assistant", content="What is the subject?"),
                                   dict(role="user", content=reply)])
        self.entry["cards"][0]["observation"].update(message=2, quote=reply)
        page = evening_render.render(DAY, [self.checked()], dict(pending={}))
        self.assertIn("不是“<mark>脱下</mark>”，这里是起飞。", page)
        self.assertNotIn("首译", page)
        self.assertNotIn("我的原译", page)

    def test_writing_title_cannot_override_question_or_protected_message_identity(self):
        draft = "A synthetic draft about bird migration."
        group = dict(id="writing", units={}, prepared_article=False)
        entry = dict(mode="writing", title="Draft", writing=[
            dict(package_id="q", message=0, quote=draft, stage="原稿", feedback="请明确主语。")])
        question = dict(unit_id="Q31", question_id="Q31", source_kind="question",
                        answer_exposure="protected", title="Article on writing technology")
        task = dict(task_id="essay-unit")
        essay = dict(unit_id=task["task_id"], source_hash=object_sha256(task),
                     source_id="WRUNIT-" + object_sha256(task)[:32], source_kind="explanation",
                     answer_exposure="protected", writing_session=dict(schema="english-writing-session/2", task=task))
        for frozen, source, protected in [(question, question, False), (question, essay, False),
                                           (essay, question, False), (essay, essay, True), (essay, essay, False)]:
            with self.subTest(frozen=frozen["unit_id"], source=source["unit_id"], protected=protected):
                group["packages"] = [dict(package_id="q", **frozen)]
                roots = {"q": ([dict(role="user", content=draft, metadata={"protected": protected})], source)}
                if frozen is essay and source is essay and not protected:
                    accepted = checked(self.repo, self.db, group, entry, roots)
                    self.assertEqual(accepted["writing"][0]["quote"], draft)
                else:
                    with self.assertRaises(ValidationError):
                        checked(self.repo, self.db, group, entry, roots)

    def test_glosses_bind_occurrences_and_do_not_cross_examples(self):
        phrase = next(row for row in self.checked()["terms"] if row["item"] == "take off")
        self.assertEqual([r["glosses"][0]["meaning"] for r in phrase["other_uses"]], ["一群鸟", "一群"])
        self.assertEqual(phrase["exam_example"]["glosses"][0]["meaning"], "鸟群")
        self.assertEqual(phrase["glosses"][0]["meaning"], "销量")
        self.assertEqual(len(phrase["exam_example"]["glosses"]), 1)
        text = "A flock and a flock."
        one = dict(form="flock", meaning="鸟群")
        for case in [[one], [dict(one, offset=0)], [dict(one, form="lock")],
                     [dict(one, offset=2), dict(one, offset=2)]]:
            with self.subTest(case=case), self.assertRaises(ValidationError):
                feedback._glosses(self.db, text, case)
        words = feedback._glosses(self.db, text, [dict(one, offset=text.rindex("flock"))])
        self.assertEqual([row["meaning"] for row in words], ["一群", "鸟群"])

    def test_dictionary_fallback_handles_inflections_without_inventing_context(self):
        self.db.executescript("""
            CREATE TABLE occurrences(surface,lemma,scope,lemma_status);
            INSERT INTO occurrences VALUES ('flocks','flock','main','verified');
        """)
        words = feedback._glosses(self.db, "Two flocks.")
        self.assertEqual(words, [dict(form="flocks", offset=4, meaning="一群", source="dictionary")])
        self.db.execute("INSERT INTO occurrences VALUES ('flocks','flocking','main','verified')")
        self.assertEqual(feedback._glosses(self.db, "Two flocks."), [])
        for data in ({}, {"translations": []}):
            self.db.execute("UPDATE entries SET data=? WHERE item='flock'", (json.dumps(data),))
            self.assertEqual(feedback._glosses(self.db, "A flock."), [])

    def test_phrase_cannot_silently_lose_a_word_on_a_new_publication(self):
        self.entry["terms"][1].pop("parts")
        with self.assertRaisesRegex(ValidationError, "each word"):
            self.checked()
        old = feedback._check_semantics(self.repo, self.repo / "intake", self.group, self.entry,
                                        self.db, self.roots, restoring=True)
        self.assertIn("词组整体 · 起飞", evening_render.render(DAY, [old], dict(pending={})))
        self.db.executemany("INSERT INTO entries VALUES (?,?)", [
            ("take", json.dumps(dict(translations=["拿"]))), ("off", json.dumps(dict(translations=["离开"])))])
        page = evening_render.render(DAY, [self.checked()], dict(pending={}))
        self.assertIn("词典义 · 拿", page)
        self.assertNotIn("组内义 · 拿", page)

    def test_chinese_required_for_glosses_and_translations_only(self):
        card = self.entry["cards"][0]
        phrase = self.entry["terms"][1]
        for target, field in [(card, "zh"), (card["nodes"][0], "zh"), (phrase, "meaning"),
                              (phrase, "translation"), (phrase["parts"][0], "meaning"), (phrase, "example_zh"),
                              (phrase["exam_example"], "translation"), (phrase["other_uses"][0], "meaning"),
                              (phrase["exam_example"]["glosses"][0], "meaning")]:
            for text in (" ", "English only", "详见解析。", "take off · 见解析", "同上", "选项 A",
                         "中文释义：English only", "请见下方解析。"):
                with self.subTest(field=field, text=text), patch.dict(target, {field: text}), \
                        self.assertRaises(ValidationError):
                    self.checked()
        self.assertEqual(self.checked()["title"], "Flight")
        self.assertEqual(feedback.chinese_text("take off 在此指起飞。"), "take off 在此指起飞。")
        self.assertEqual(feedback.chinese_text("飞"), "飞")

    def test_nested_nodes_resolve_both_directions_and_reject_broken_parts(self):
        nodes = self.entry["cards"][0]["nodes"]
        compiled = self.checked()["cards"][0]["nodes"]
        self.assertEqual([row["depth"] for row in compiled], [0, 1])
        self.assertEqual(compiled[1]["parts"][1]["zh"], "飞到这里")
        for target, fields in [(nodes[0], dict(parent="inner")), (nodes[1], dict(parent="unknown")),
                               (nodes[1], dict(id="outer")), (nodes[1], dict(parts=[])),
                               (nodes[1], dict(parts=nodes[1]["parts"][:1])),
                               (nodes[1], dict(parts=nodes[1]["parts"][::-1]))]:
            with self.subTest(fields=fields), patch.dict(target, fields), self.assertRaises(ValidationError):
                self.checked()
        for n in nodes:
            for field in ("id", "parent", "parts"):
                n.pop(field, None)
        self.assertEqual(self.checked()["cards"][0]["nodes"][1]["parent"], "n0")
        self.assertIn('data-parts lang="en">who · fly · here', evening_render.card(self.checked()["cards"][0], "s"))

    def test_timed_review_is_optional_and_cannot_silently_change_the_total(self):
        self.assertIsNone(feedback._review_plan(None))
        self.assertEqual(feedback._review_plan(PLAN), PLAN)
        for plan in (dict(PLAN, minutes=29), dict(minutes=30, tasks=[]),
                     dict(minutes=1, tasks=[dict(label="Task", minutes=True)]),
                     dict(minutes=-1, tasks=[dict(label="Task", minutes=-1)]),
                     dict(minutes=12, tasks=[dict(label="Q21", minutes=12)])):
            with self.subTest(plan=plan), self.assertRaises(ValidationError):
                feedback._review_plan(plan)


class Tree(HTMLParser):
    """Feed the exact offline HTML and inline script to the Node interaction checks."""
    def __init__(self):
        super().__init__()
        self.root = dict(tag="root", attrs={}, children=[])
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = dict(tag=tag, attrs=dict(attrs), children=[])
        self.stack[-1]["children"].append(node)
        if tag != "meta":
            self.stack.append(node)

    def handle_endtag(self, tag):
        if tag != self.stack.pop()["tag"]:
            raise ValueError("mismatched HTML close tag")

    def handle_data(self, data):
        self.stack[-1]["children"].append(data)


def offline_page():
    with TemporaryDirectory() as root, closing(sqlite3.connect(":memory:")) as conn:
        lexicon(conn)
        group = checked(Path(root), conn, *fixture())
        page = evening_render.render(DAY, [group], dict(pending={}, review_plan=feedback._review_plan(PLAN)))
        tree = Tree()
        tree.feed(page)
        tree.close()
        if len(tree.stack) != 1:
            raise ValueError("incomplete HTML")
        return dict(html=page, root=tree.root)
