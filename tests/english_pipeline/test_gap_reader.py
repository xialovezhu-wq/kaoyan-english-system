"""Synthetic article, CLI and receipt boundaries. No browser, live transcript or external storage."""
from copy import deepcopy
from itertools import product
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from english_pipeline import (
    article_demo as demo, article_figures as figures, article_present as display, article_workspace as workspace,
    article_service, diagram_context, lesson_display,
)
from english_pipeline.errors import ValidationError
from english_pipeline.memory_store import build_memory_projection
from english_pipeline.util import atomic_write_json, file_sha256
from scripts import english_article as article
from tests.english_pipeline.test_memory_store import MemoryFixture


class DiagramAliasTests(MemoryFixture):
    def setUp(self):
        super().setUp()
        self.publish()
        lamp = dict(deepcopy(self.record), key="word:lamp", aliases=["word:lamps"])
        lamp["episodes"][0]["episode_id"] = "LAMP"
        self.publish(lamp)
        hidden = dict(deepcopy(self.record), key="syntax:private", aliases=["syntax:受限"], visibility="protected")
        hidden["episodes"][0].update(episode_id="PRIVATE", question_id="Q21", first_attempt="PRIVATE_ONLY")
        self.publish(hidden)
        build_memory_projection(self.repo, self.state)
        self.previous = self.read(["word:lamp"])
        self.assertEqual(self.previous["status"], "ready")

    def read(self, keys, budget=6144):
        return diagram_context.query_memory_context(
            self.repo, self.state, keys=keys, source_id="ARTICLE-A", unit_id="S01",
            diagram=True, article_container_id="ARTICLE-A", max_bytes=budget)

    def same_as_fresh(self, keys, budget=6144):
        reused = diagram_context._reuse_points(self.previous, keys, lambda k: self.read(k, budget), budget)
        self.assertEqual(reused, self.read(keys, budget))
        self.assertNotIn("PRIVATE_ONLY", json.dumps(reused))
        return reused

    def test_mixed_and_all_aliases_keep_canonical_matches_in_native_order(self):
        for keys in (["word:lamp", "syntax:同位语"], ["syntax:同位语", "word:lamp"],
                     ["syntax:同位语", "word:lamps"], ["word:lamps", "syntax:同位语"]):
            with self.subTest(keys=keys):
                result = self.same_as_fresh(keys)
                self.assertEqual(result["coverage"]["points_returned"], 2)
                self.assertEqual({row["key"] for row in result["matched"]}, {"word:lamp", "syntax:apposition"})

    def test_alias_duplicates_misses_and_protected_points_keep_native_counts(self):
        for keys in (["word:lamp", "word:lamps"], ["word:lamp", "syntax:同位语", "syntax:apposition"],
                     ["WORD:LAMP", "word:lamp", "syntax:同位语", "syntax:同位语"],
                     ["word:lamp", "word:missing"], ["word:lamp", "syntax:受限"]):
            with self.subTest(keys=keys):
                self.same_as_fresh(keys)
        self.same_as_fresh(["word:lamp", "syntax:同位语"], budget=512)

    def test_cached_hits_cannot_bypass_native_key_or_budget_limits(self):
        for keys, budget in ((["word:lamp", *[f"word:w{i}" for i in range(8)]], 6144),
                             (["word:lamp"], 511), (["word:lamp"], 16385)):
            with self.subTest(keys=keys, budget=budget), self.assertRaises(ValidationError):
                diagram_context._reuse_points(self.previous, keys, lambda k: self.read(k, budget), budget)

    def test_alias_order_and_budget_matrix_matches_native_reader(self):
        choices = ["word:lamp", "word:lamps", "syntax:apposition", "syntax:同位语", "word:missing", "syntax:受限"]
        for request in product(choices, repeat=3):
            for budget in (512, 2048, 6144):
                with self.subTest(keys=request, budget=budget):
                    self.same_as_fresh(list(request), budget)

    def test_exact_cache_never_carries_over_evidence_or_a_different_lookup_mode(self):
        for field in ("evidence_bundle", "exact_id", "external_candidate"):
            previous = deepcopy(self.previous)
            if field == "evidence_bundle":
                previous[field] = {"text": "OLD_EVIDENCE"}
            else:
                previous["matched"][0]["retrieval_method"] = field
            with self.subTest(field=field):
                self.assertEqual(diagram_context._reuse_points(previous, ["word:lamp"], self.read, 6144),
                                 self.previous)


class SyntheticReader(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("english_pipeline.expression_receipts.live_session", return_value=demo.SESSION))
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "synthetic"
        self.repo = self.root / "repo"
        demo.build_material(self.repo, ["The lamps blinked.", "A bell rang."])
        self.ctx = demo.conversation(self.root, 0, [("user", "u1", "请直接翻译这句话。")])
        self.open = workspace.apply(self.repo, self.root, self.ctx, dict(
            operation="open", entity_key=demo.KEY, operation_id="start", active_unit_id="S01"))

    def save(self, changes, *, previous=None):
        previous = previous or self.open
        return workspace.apply(self.repo, self.root, self.ctx, dict(
            operation="patch", operation_id="edit-" + str(previous["revision"]), entity_key=demo.KEY,
            expected_revision=previous["revision"], **workspace.scope(previous), changes=changes))

    def prepare(self, keys, *, terms=(), reuse=False, unit="S01"):
        args = SimpleNamespace(entity=demo.KEY, unit=unit, key=keys, diagram_vocab=terms,
                               context=self.root / "sentence.context.json", reuse_context=reuse)
        with patch("english_pipeline.expression_receipts.Conversation", return_value=self.ctx):
            return article.prepare_sentence(args, self.repo, self.root)

    def test_reuse_rechecks_source_and_witness_and_reads_only_missing_points(self):
        def memory(*args, keys, **kwargs):
            return dict(status="ready", view="teaching", generation="g", summary_index_sha256="i",
                        matched=[dict(key=k) for k in keys], coverage=dict(points_returned=len(keys)),
                        misses=[], unavailable=[], pending=[], conflicts=[])

        def dictionary(notes, **kwargs):
            return {diagram_context.vocabulary_key(note): {"status": "ready", "item": note["item"]} for note in notes}

        with patch.object(workspace, "read_article", side_effect=AssertionError("second article read")), \
             patch.object(diagram_context, "read_unit", wraps=diagram_context.read_unit) as units, \
             patch.object(diagram_context, "query_memory_context", side_effect=memory) as reads, \
             patch.object(diagram_context, "vocabulary_references", side_effect=dictionary) as vocab:
            first = self.prepare([], terms=["lamp|lamps"])
            self.ctx = demo.conversation(self.root, 0, [("user", "u2", "Check the verb.")])
            second = self.prepare(["word:lamp"], terms=["lamp|lamps", "blink|blinked"], reuse=True)
            self.assertEqual(first["text"], "The lamps blinked.")
            self.assertEqual(first["content_hash"], second["content_hash"])
            self.assertEqual((first["message_id"], second["message_id"]), ("u1", "u2"))
            self.assertEqual([call.kwargs["keys"] for call in reads.call_args_list], [["word:lamp"], ["word:blink"]])
            self.assertEqual([r["item"] for r in vocab.call_args.args[0]], ["blink"])
            self.assertEqual([r["key"] for r in second["memory"]["matched"]], ["word:lamp", "word:blink"])
            narrowed = self.prepare(["word:blink"], reuse=True)
            self.assertEqual(narrowed["memory"]["matched"], [{"key": "word:blink"}])
            self.assertEqual(narrowed["vocabulary"], [])
            self.assertEqual((units.call_count, reads.call_count, vocab.call_count), (3, 2, 2))
            atomic_write_json(self.repo / "intake/memory/current.json", {"generation": "new"})
            self.prepare(["word:blink"], reuse=True)
            self.assertEqual(reads.call_count, 3)

    def test_reuse_rejects_wrong_unit_changed_source_and_changed_permission(self):
        checked = self.prepare([])
        self.assertEqual(checked["paragraph_id"], "P01")
        with self.assertRaisesRegex(ValidationError, "outside_scope"):
            self.prepare([], reuse=True, unit="S02")
        path = self.repo / "raw/articles/exam-reading-corpus/2098/text-1.json"
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        with self.assertRaises(ValidationError):
            self.prepare([], reuse=True)
        path.write_bytes(original)
        reset = self.save([dict(unit="S01", role="protect")])
        with self.assertRaisesRegex(ValidationError, "permission changed"):
            self.prepare([], reuse=True)
        direct = dict(unit="S01", role="direct_request", extent="sentence",
                      evidence=dict(message_id="u1", quote="请直接翻译这句话。"))
        with self.assertRaisesRegex(ValidationError, "permission changed"):
            self.save([direct, dict(self.figure(), context=checked["context_path"])], previous=reset)
        self.assertEqual(workspace.project(self.repo, self.root, demo.KEY)["revision"], 2)

    def figure(self):
        return dict(unit="S01", role="figure", kind="diagram", data=dict(
            sentence="The lamps blinked.", translation="灯闪了闪。",
            rows=[[["subject", "The lamps", "灯", "主语"], ["verb", "blinked", "闪了闪", "谓语"]]],
            edges=[["subject", "verb", "backbone", "主谓"]]))

    def test_standalone_load_rechecks_the_bound_revision_and_preserves_legacy_input(self):
        state = self.repo / "intake"
        legacy = self.root / "legacy.context.json"
        diagram_context.prepare_diagram_context(self.repo, state, legacy, source_id=demo.KEY, unit_id="S01")
        checked = self.prepare([])
        bound = Path(checked["context_path"])
        before = [p.read_bytes() for p in (bound, legacy)]
        self.assertEqual(diagram_context.load_diagram_context(self.repo, state, bound)["sentence"], checked["text"])
        self.save([dict(unit="S01", role="protect")])
        with self.assertRaisesRegex(ValidationError, "permission changed"):
            diagram_context.load_diagram_context(self.repo, state, bound)
        with patch("english_pipeline.expression_receipts.live_session", side_effect=AssertionError("legacy context")):
            self.assertEqual(diagram_context.load_diagram_context(self.repo, state, legacy)["sentence"], checked["text"])
        self.assertEqual([p.read_bytes() for p in (bound, legacy)], before)

    def build_context_memory(self, *, grouped=False, linked=False):
        fixture = MemoryFixture()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        source = self.repo / "articles/record.md"
        if linked:
            source.symlink_to(self.repo / "articles/audited-record.md")
        source.write_bytes(fixture.source.read_bytes())
        fixture.repo, fixture.state = self.repo, self.repo / "intake"
        episode = fixture.record["episodes"][0]
        episode.update(source_id=demo.KEY, first_attempt="OLD_OBSERVATION")
        if grouped:
            episode["evidence"] = [dict(episode["evidence"][0], locator=f"lines/{n}-{n}") for n in (1, 2)]
        fixture.publish()
        projection = build_memory_projection(self.repo, fixture.state)
        return fixture, projection, [fixture.record["key"]]

    def test_lost_projection_never_serves_the_previous_exact_key_from_cache(self):
        fixture, projection, keys = self.build_context_memory()
        first = self.prepare(keys)
        self.assertIn("OLD_OBSERVATION", str(first))
        database = Path(projection["database_path"])
        archive = database.with_suffix(".saved")
        database.rename(archive)
        context = Path(first["context_path"])
        with self.assertRaisesRegex(ValidationError, "memory changed"):
            diagram_context.load_diagram_context(self.repo, fixture.state, context)
        reread = self.prepare(keys, reuse=True)
        self.assertNotIn("OLD_OBSERVATION", str(reread))
        self.assertEqual(reread["memory"]["matched"], [])
        archive.rename(database)
        self.assertIn("OLD_OBSERVATION", str(self.prepare(keys, reuse=True)))

    def test_direct_load_and_reuse_require_the_live_owner_even_with_a_matching_receipt(self):
        state = self.repo / "intake"
        path = Path(self.prepare([])["context_path"])
        receipt = diagram_context._read_context(path)["article_receipt"]
        options = dict(source_id=demo.KEY, unit_id="S01", article_receipt=receipt, reuse=True)
        before = path.read_bytes()
        fresh = diagram_context.prepare_diagram_context(self.repo, state, path, **options)
        self.assertEqual(fresh["sentence"], "The lamps blinked.")
        self.assertEqual(diagram_context.load_diagram_context(
            self.repo, state, path, article_receipt=receipt)["sentence"], fresh["sentence"])
        for owner in ("another-synthetic-conversation", None):
            with self.subTest(owner=owner), patch(
                    "english_pipeline.expression_receipts.live_session", return_value=owner), patch.object(
                    diagram_context, "read_unit", side_effect=AssertionError("foreign article read")):
                for supplied in (None, receipt):
                    with self.assertRaisesRegex(ValidationError, "current conversation"):
                        diagram_context.load_diagram_context(self.repo, state, path, article_receipt=supplied)
                with self.assertRaisesRegex(ValidationError, "current conversation"):
                    diagram_context.prepare_diagram_context(self.repo, state, path, **options)
        with self.assertRaisesRegex(ValidationError, "permission changed"):
            diagram_context.prepare_diagram_context(self.repo, state, path, source_id=demo.KEY,
                                                    unit_id="S02", article_receipt=receipt)
        self.save([dict(unit="S01", role="protect")])
        with self.assertRaisesRegex(ValidationError, "permission changed"):
            diagram_context.load_diagram_context(self.repo, state, path, article_receipt=receipt)
        with self.assertRaisesRegex(ValidationError, "permission changed"):
            diagram_context.prepare_diagram_context(self.repo, state, path, **options)
        self.assertEqual(path.read_bytes(), before)

    def test_bound_context_cannot_cross_protection_in_either_patch_order(self):
        first = self.prepare([])
        command = dict(unit="S01", role="direct_request", extent="sentence",
                       evidence=dict(message_id="u1", quote="请直接翻译这句话。"))
        figure = dict(self.figure(), context=first["context_path"])
        hold = dict(unit="S01", role="protect")
        before = workspace.project(self.repo, self.root, demo.KEY)
        with patch("english_pipeline.article_figures.native_renderer", side_effect=AssertionError("stale render")):
            for changes in ([hold, command, figure], [command, figure, hold]):
                with self.subTest(first=changes[0]["role"]), self.assertRaisesRegex(ValidationError, "permission changed"):
                    self.save(changes)
                self.assertEqual(workspace.project(self.repo, self.root, demo.KEY), before)
        saved = self.save([command, figure])
        self.assertEqual(saved["status"], "saved")
        protected = self.save([hold], previous=saved)
        self.ctx = demo.conversation(self.root, 0, [("user", "u1", "请直接翻译这句话。"),
                                                    ("user", "u2", "请直接翻译这句话。")])
        fresh = self.prepare([])
        self.assertNotEqual(first["access_epoch"], fresh["access_epoch"])
        command["evidence"]["message_id"] = "u2"
        result = self.save([command, dict(figure, context=fresh["context_path"])], previous=protected)
        self.assertEqual(result["status"], "saved")

    def test_direct_calls_recheck_permission_if_it_changes_during_source_verification(self):
        state = self.repo / "intake"
        read = diagram_context.read_unit

        def withdraw(*args, **kwargs):
            result = read(*args, **kwargs)
            self.open = self.save([dict(unit="S01", role="protect")])
            return result

        for reuse in (False, True):
            path = Path(self.prepare([])["context_path"])
            receipt = diagram_context._read_context(path)["article_receipt"]
            before = path.read_bytes()
            with self.subTest(reuse=reuse), patch.object(diagram_context, "read_unit", side_effect=withdraw), \
                    self.assertRaisesRegex(ValidationError, "permission changed"):
                if reuse:
                    diagram_context.prepare_diagram_context(self.repo, state, path, source_id=demo.KEY,
                                                            unit_id="S01", article_receipt=receipt, reuse=True)
                else:
                    diagram_context.load_diagram_context(self.repo, state, path, article_receipt=receipt)
            self.assertEqual(path.read_bytes(), before)

    def test_reuse_refreshes_moved_and_restored_evidence_without_reopening_originals(self):
        fixture, _, keys = self.build_context_memory(grouped=True)
        source = self.repo / "articles/record.md"
        moved = source.with_suffix(".moved")
        first = self.prepare(keys)
        context = Path(first["context_path"])
        original = source.read_bytes()
        path_open = Path.open

        def no_evidence_read(path, *args, **kwargs):
            if path in (source, moved):
                self.fail("source availability must not reopen the original")
            return path_open(path, *args, **kwargs)

        for old, new, expected in ((source, moved, "source_unavailable_now"),
                                   (moved, source, "available_not_reopened")):
            old.rename(new)
            before = context.read_bytes()
            with self.subTest(expected=expected), patch.object(Path, "open", new=no_evidence_read):
                loaded = diagram_context.load_diagram_context(self.repo, fixture.state, context)
                self.assertEqual(context.read_bytes(), before)
                with patch.object(diagram_context, "query_memory_context", side_effect=AssertionError("duplicate lookup")):
                    reused = self.prepare(keys, reuse=True)
                fresh = self.prepare(keys)
                self.assertEqual(reused, fresh)
                self.assertEqual(loaded["memory"], fresh["memory"])
                self.assertFalse(fresh["memory"]["coverage"]["original_sources_reopened"])
                point, = reused["memory"]["matched"]
                self.assertEqual(point["source_format"], "shared_documents_exact_references")
                ref, = point["sources"]
                self.assertEqual((ref["current_access"], ref["verification"]), (expected, "verified_at_build"))
                self.assertCountEqual([r["locator"] for r in ref["references"]], ["lines/1-1", "lines/2-2"])
        self.assertEqual(original, source.read_bytes())

    def test_reuse_keeps_the_build_time_audit_until_revision_or_withdrawal_is_published(self):
        fixture, _, keys = self.build_context_memory()
        source = self.repo / "articles/record.md"
        original = source.read_bytes()
        first = self.prepare(keys)
        context = Path(first["context_path"])
        source.write_text("Revised synthetic answer.\nNew follow-up.\n")
        # Availability alone is not a new claim that the contents were verified.
        self.assertEqual(self.prepare(keys, reuse=True), self.prepare(keys))
        self.assertEqual(first["memory"], self.prepare(keys)["memory"])
        build_memory_projection(self.repo, fixture.state)
        with self.assertRaisesRegex(ValidationError, "memory changed"):
            diagram_context.load_diagram_context(self.repo, fixture.state, context)
        changed = self.prepare(keys, reuse=True)
        self.assertEqual(changed, self.prepare(keys))
        self.assertEqual(changed["memory"]["matched"], [])
        self.assertNotIn("OLD_OBSERVATION", str(changed))
        source.write_bytes(original)
        build_memory_projection(self.repo, fixture.state)
        self.assertIn("OLD_OBSERVATION", str(self.prepare(keys, reuse=True)))
        atomic_write_json(fixture.state / "memory/lifecycle.json", {"invalidated_episode_ids": ["E-OLD"]})
        with self.assertRaisesRegex(ValidationError, "memory changed"):
            diagram_context.load_diagram_context(self.repo, fixture.state, context)
        withdrawn = self.prepare(keys, reuse=True)
        self.assertEqual(withdrawn, self.prepare(keys))
        self.assertNotIn("OLD_OBSERVATION", str(withdrawn))
        self.assertEqual(source.read_bytes(), original)

    def test_reuse_checks_the_audited_target_even_if_the_public_path_still_exists(self):
        fixture, _, keys = self.build_context_memory(linked=True)
        source = self.repo / "articles/record.md"
        target = source.resolve()
        self.prepare(keys)
        standalone = self.root / "standalone.context.json"
        diagram_context.prepare_diagram_context(self.repo, fixture.state, standalone, keys=keys,
                                                source_id=demo.KEY, unit_id="S01")
        old_context = standalone.read_bytes()
        target.rename(self.repo / "relocated.md")
        source.unlink()
        source.write_text("Unrelated replacement.\nA second line.\n")
        self.assertTrue(source.is_file())
        self.assertFalse(target.is_file())
        reused = self.prepare(keys, reuse=True)
        self.assertEqual(reused, self.prepare(keys))
        loaded = diagram_context.load_diagram_context(self.repo, fixture.state, standalone)
        self.assertEqual(loaded["memory"], reused["memory"])
        self.assertEqual(standalone.read_bytes(), old_context)
        ref, = reused["memory"]["matched"][0]["sources"]
        self.assertEqual(ref["current_access"], "source_unavailable_now")
        self.assertEqual(ref["path"], "articles/record.md")
        self.assertNotIn(str(target), str(reused))

    def test_whole_explanation_is_atomic_and_replays_at_the_same_revision(self):
        direct = dict(unit="S01", role="direct_request", extent="sentence",
                      evidence=dict(message_id="u1", quote="请直接翻译这句话。"))
        partial = dict(unit="S01", role="translation", text="灯闪了闪。")
        incomplete = self.figure()
        incomplete["data"]["edges"] = []
        for changes in ([direct, partial], [direct, incomplete]):
            with self.assertRaisesRegex(ValidationError, "complete_sentence_diagram"):
                self.save(changes)
            self.assertEqual(workspace.project(self.repo, self.root, demo.KEY)["revision"], 1)
        approved = [direct, self.figure()]
        self.assertEqual(self.save(approved)["revision"], 2)
        self.assertEqual(self.save(approved)["status"], "idempotent")
        page = workspace.project(self.repo, self.root, demo.KEY)
        figure, = page["sections"][0]["blocks"]
        self.assertIn("灯闪了闪。", figures.read_figure(self.root, figure["figure"]).decode())
        self.assertIsNone(display.fallback_text(page, page, root=self.root))
        fallback = display.fallback_text(page, page, "S01", root=self.root)
        self.assertEqual(fallback["details"], [{"role": "translation", "text": "灯闪了闪。"}])
        self.assertNotIn("A bell rang.", str(fallback))

    def test_diagnosed_words_and_saved_corrections_cannot_be_silently_dropped(self):
        self.ctx = demo.conversation(self.root, 0, [("user", "u1", "台子闪了闪。")])
        attempt = dict(unit="S01", role="first_attempt", evidence=dict(message_id="u1", quote="台子闪了闪。"))
        figure = self.figure()
        word = dict(source_form="lamps", user_translation="台子", context_meaning="灯")
        figure["confirmed_mistakes"] = [word]
        with self.assertRaisesRegex(ValidationError, "incomplete_reading_feedback"):
            self.save([attempt, figure])
        figure["data"]["rows"][0][0].append({"vocabulary": [dict(
            word, item="lamp", issue="sense", sense_cue="Look for the light source.")]})
        saved = self.save([attempt, figure])
        with self.assertRaisesRegex(ValidationError, "incomplete_reading_feedback"):
            self.save([self.figure()], previous=saved)
        page = workspace.project(self.repo, self.root, demo.KEY)
        self.assertEqual(page["revision"], saved["revision"])
        row, = page["sections"][0]["words"]
        self.assertEqual({k: row[k] for k in word}, word)

    def test_first_attempt_alone_is_legal_but_partial_full_translation_does_not_commit(self):
        self.ctx = demo.conversation(self.root, 0, [("user", "u1", "灯闪了闪。")])
        attempt = dict(unit="S01", role="first_attempt", evidence=dict(message_id="u1", quote="灯闪了闪。"))
        with self.assertRaisesRegex(ValidationError, "complete_sentence_diagram"):
            self.save([attempt, dict(unit="S01", role="translation", text="灯闪了闪。")])
        self.assertEqual(self.save([attempt])["revision"], 2)

    def test_explicit_text_only_explanation_stays_lightweight(self):
        request = "请翻译整句，只要纯文字，不制图。"
        self.ctx = demo.conversation(self.root, 0, [("user", "u1", request)])
        self.save([dict(unit="S01", role="direct_request", extent="sentence",
                        evidence=dict(message_id="u1", quote=request)),
                   dict(unit="S01", role="translation", text="灯闪了闪。")])
        page = workspace.project(self.repo, self.root, demo.KEY)
        self.assertEqual([b["role"] for b in page["sections"][0]["blocks"]], ["translation"])

    def test_explicit_prose_only_phrasing_keeps_the_underlying_request_gate(self):
        previous = self.open
        for text in ("Please translate this sentence in plain text only.",
                     "Translate this sentence without a diagram.", "请翻译，纯文字就行，不要图。"):
            with self.subTest(text=text):
                self.ctx = demo.conversation(self.root, 0, [("user", "u1", text)])
                request = dict(unit="S01", role="direct_request", extent="sentence",
                               evidence=dict(message_id="u1", quote=text))
                translation = dict(unit="S01", role="translation", text="灯闪了闪。")
                with self.assertRaisesRegex(ValidationError, "complete_sentence_diagram"):
                    self.save([request], previous=previous)
                with self.assertRaisesRegex(ValidationError, "text_only_lesson"):
                    self.save([request, translation, self.figure()], previous=previous)
                previous = self.save([request, translation], previous=previous)
                self.assertEqual(previous["status"], "saved")
        page = workspace.project(self.repo, self.root, demo.KEY)
        self.assertEqual([b["role"] for b in page["sections"][0]["blocks"]], ["translation"])

    def test_quoted_text_only_examples_do_not_silently_waive_the_current_bilingual_diagram(self):
        request = "Please explain this sentence."
        for example in ("\x60\x60\x60\ntext only\n\x60\x60\x60", "“Example. No diagrams.”", "> text only",
                        "> Translate this sentence without a diagram.", "Do not use plain text only."):
            self.ctx = demo.conversation(self.root, 0, [("user", "u1", request + "\n" + example)])
            direct = dict(unit="S01", role="direct_request", extent="sentence",
                          evidence=dict(message_id="u1", quote=request))
            with self.subTest(example=example), self.assertRaisesRegex(ValidationError, "complete_sentence_diagram"):
                self.save([direct, dict(unit="S01", role="translation", text="灯闪了闪。")])
        self.assertEqual(workspace.project(self.repo, self.root, demo.KEY)["revision"], 1)

    def test_current_language_replaces_review_without_republishing_a_historical_reference(self):
        renderer = figures.native_renderer(self.repo)
        page = self.root / "question.html"
        language = dict(schema="english-question-diagram-v2", mode="language", source_id=demo.KEY,
                        question_id="Q21", options=[dict(label=label, diagram=None) for label in "ABCD"],
                        stem=dict(sentence="Which detail is mentioned?", translation="提到了哪一个细节？",
                                  rows=[[["q", "Which detail is mentioned", "提到了哪一个细节", "问句"]]]))
        review = dict(language, mode="review", unlocked_question=demo.KEY + "/Q21",
                      review=dict(tab="stem", summary="Synthetic private review."))
        old, current = {}, {}
        renderer.render(review, page, delivery=old)
        historical = page.read_bytes()
        self.assertIn(b"Synthetic private review.", historical)
        self.assertEqual(lesson_display.display_targets(page, repo=self.repo)["revision_sha256"], old["revision_sha256"])
        self.save([dict(unit="Q21", role="protect")], previous=self._release_question())
        with self.assertRaisesRegex(ValidationError, "withdrawn"):
            lesson_display.display_targets(page, repo=self.repo)
        renderer.render(language, page, delivery=current)
        self.assertNotEqual(old["visualize_reference"], current["visualize_reference"])
        self.assertNotIn(b"Synthetic private review.", page.read_bytes())
        self.assertEqual(file_sha256(page), current["revision_sha256"])
        archived = page.parent / lesson_display.REVISION_DIR / (old["revision_sha256"] + ".html")
        self.assertEqual(archived.read_bytes(), historical)
        for target, fragment in ((page, historical), (archived, None)):
            with self.assertRaises(ValidationError):
                lesson_display.display_targets(target, fragment=fragment)
        with self.assertRaisesRegex(ValueError, "withdrawn"):
            renderer.render(review, page, delivery={})
        self.assertEqual(file_sha256(page), current["revision_sha256"])

    def _release_question(self):
        return workspace.apply(self.repo, self.root, self.ctx, dict(
            operation="patch", operation_id="show-question", entity_key=demo.KEY,
            active_unit_id="Q21", expected_revision=1, **workspace.scope(self.open),
            changes=[dict(unit="Q21", role="focus")]))


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_changed_projection_replaces_the_prior_worker_but_reuses_the_current_one(self):
        for version in ("english-article/1.9.5", "english-article/1.9.6"):
            with self.subTest(version=version):
                self.assert_worker_replaced(version)

    def assert_worker_replaced(self, version):
        old = dict(protocol="study-display/v1", subject="english", service_version=version,
                   instance_id="earlier")
        active = article_service.health_fields("current")
        self.assertEqual(active["protocol"], old["protocol"])
        self.assertNotIn(active["service_version"], ("english-article/1.9.5", "english-article/1.9.6"))
        prior = dict(old, port=12345, pid=100)
        current = dict(active, port=12345, pid=101)
        config = self.root / "service.json"
        atomic_write_json(config, prior)
        worker = SimpleNamespace(pid=101, stdout=io.BytesIO(json.dumps(current).encode()))
        with patch.object(article_service, "read_http", side_effect=[old, active, active]), \
             patch.object(article_service, "stop_worker") as stop, \
             patch.object(article_service.subprocess, "Popen", return_value=worker) as start, \
             patch.object(article_service.select, "select", return_value=([worker.stdout], [], [])):
            self.assertEqual(article_service.ensure(self.root, self.root), current)
            atomic_write_json(config, current)
            self.assertEqual(article_service.ensure(self.root, self.root), current)
            stop.assert_called_once_with(prior, self.root, self.root)
            start.assert_called_once()
