"""Synthetic article, CLI and receipt boundaries. No browser, live transcript or external storage."""
import contextlib
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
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
from scripts import english_article as article, english_runtime_paths as runtime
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


class SyntheticReader(unittest.TestCase):
    def setUp(self):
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
        with patch("english_pipeline.expression_receipts.Conversation", return_value=self.ctx), \
             patch("english_pipeline.expression_receipts.live_session", return_value=demo.SESSION):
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
        fallback = display.fallback_text(page, page, root=self.root)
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

    def test_all_synthetic_demo_rounds_keep_their_real_text_and_replay(self):
        demo_root = self.root / "replay"
        for n in range(4):
            saved = demo.run_round(demo_root, n)
            self.assertEqual(saved["revision"], n + 1)
            self.assertEqual(saved["content_hash"], demo.run_round(demo_root, n)["content_hash"])
        page = workspace.project(demo_root / "synthetic/repo", demo_root / "synthetic", demo.KEY)
        for section in page["sections"][:3]:
            self.assertTrue({"first_attempt", "translation", "figure"} <= {b["role"] for b in section["blocks"]})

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
        self.receipt = dict(operation_id="display", entity_key="SYN-example", revision=7, content_hash="current",
                            source_version="source", attempt_id="attempt", access_epoch="epoch")
        self.display = dict(entity_key="SYN-example", operation_id="display", requested_revision=7, observed_revision=7,
                            errors=[], checks={key: "pass" for key in display.CHECKS})
        self.feedback = dict(status="pass", expected=1, covered=1, missing=[])
        self.inline = dict(visualize_reference="current", reading_feedback_check=self.feedback, revision_sha256="drawing")
        self.page = dict(self.receipt, active_unit_id="Q21", sections=[
            dict(id="Q21", tabs={"STEM": "Stem", "A": "A text", "B": "Other text"}, active_tab="A",
                 blocks=[dict(role="question_language", tab="A", text="A meaning"),
                         dict(role="question_language", tab="B", text="Other teaching"),
                         dict(role="answer", text="Hidden solution")])])

    def run_article(self, *, mode="present", inline=None, result=None, service_error=None):
        args = ["english_article.py", "--repo", str(self.root), "--runtime", str(self.root),
                "present", "--mode", mode, "--inline-root", str(self.root)]
        with patch.object(sys, "argv", args), patch.object(article.os, "umask"), \
             patch.object(article, "input_object", return_value=dict(self.receipt, visualize_reference="stale")), \
             patch.object(article, "ensure", side_effect=service_error), \
             patch.object(article, "present", return_value=deepcopy(result or self.display)), \
             patch.object(article, "project", return_value=self.page), \
             patch.object(figures, "article_inline", return_value=inline or self.inline), \
             contextlib.redirect_stdout(io.StringIO()) as captured:
            code = article.main()
        return code, json.loads(captured.getvalue())

    def test_changed_projection_replaces_the_prior_worker_but_reuses_the_current_one(self):
        old = dict(protocol="study-display/v1", subject="english", service_version="english-article/1.9.5",
                   instance_id="earlier")
        active = article_service.health_fields("current")
        self.assertEqual(active["protocol"], old["protocol"])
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

    def test_inline_offers_require_current_display_and_every_feedback_check(self):
        for bad in (dict(self.display, errors=["render_failed"]), dict(self.display, observed_revision=6),
                    dict(self.display, operation_id="earlier"),
                    *(dict(self.display, checks=dict(self.display["checks"], **{k: "not_checked"}))
                      for k in display.CHECKS)):
            with self.subTest(bad=bad):
                code, response = self.run_article(result=bad)
                self.assertEqual((code, response["delivery_status"]), (2, "display_pending"))
                self.assertNotIn("visualize_reference", response)
        for part in (dict(status="incomplete", expected=1, covered=0, missing=["item"]),
                     dict(self.feedback, expected=2), dict(self.feedback, covered=True), None):
            for key in ("reading_feedback_check", "reading_feedback_by_tab"):
                payload = dict(self.inline, **{key: part if key == "reading_feedback_check" else {"A": part}})
                code, response = self.run_article(inline=payload)
                self.assertEqual((code, response["delivery_status"]), (2, "feedback_incomplete"))
                self.assertNotIn("visualize_reference", response)
        for payload in (self.inline, dict(visualize_reference="current", reading_feedback_required=False),
                        dict(self.inline, reading_feedback_check=dict(status="not_applicable", expected=0, covered=0, missing=[]))):
            code, ready = self.run_article(inline=payload)
            self.assertEqual((code, ready["delivery_status"], ready["visualize_reference"]), (0, "ready", "current"))
        code, generated = self.run_article(mode="update_only")
        self.assertEqual((code, generated["delivery_status"]), (0, "generated_only"))
        self.assertNotIn("visualize_reference", generated)

    def test_offline_fallback_is_scoped_and_never_reoffers_old_inline_content(self):
        code, response = self.run_article(service_error=OSError("offline"))
        self.assertEqual(code, 2)
        self.assertNotIn("visualize_reference", response)
        self.assertEqual(response["display"]["link_status"], "unavailable")
        self.assertEqual(response["display"]["text_fallback"]["text"], "A text")
        self.page["access_epoch"] = "withdrawn"
        _, changed = self.run_article(service_error=OSError("offline"))
        self.assertNotIn("text_fallback", changed["display"])

    def test_disabled_or_unregistered_display_keeps_only_current_tab_and_stable_route(self):
        def read(rec, route):
            return self.page if route.endswith("/projection") else self.receipt

        with patch.object(display, "read_http", side_effect=read), \
             patch.object(display, "manifest", return_value={"link_argv": ["fixture"]}), \
             patch.object(display, "chat_link", return_value="current-link"), \
             patch.object(display, "register", side_effect=OSError("no registration")), \
             patch.object(display.subprocess, "run", side_effect=AssertionError("no opener")):
            for disabled in (True, False):
                flag = self.root / "external-disabled"
                if disabled:
                    flag.touch()
                else:
                    flag.unlink()
                result = display.present(dict(port=7890, instance_id="fake"), self.root, self.receipt,
                                         mode="present", operation_id="display", home=self.root)
                self.assertEqual(result["chat_link"], "current-link")
                self.assertEqual(result["checks"]["rendered"], "not_checked")
                self.assertEqual(result["text_fallback"], dict(unit_id="Q21", revision=7, tab="A", text="A text",
                    details=[dict(role="question_language", text="A meaning")]))
                self.assertNotIn("Hidden solution", json.dumps(result))
                self.assertNotIn("Other", json.dumps(result))
            self.page["revision"] += 1
            changed = display.present(dict(port=7890, instance_id="fake"), self.root, self.receipt,
                                      mode="present", operation_id="display", home=self.root)
            self.assertNotIn("text_fallback", changed)
            self.assertNotIn("chat_link", changed)


class PdfResourceTests(unittest.TestCase):
    @staticmethod
    def single_page():
        data = b"%PDF-1.4\n"
        offsets = []
        for i, obj in enumerate((b"/Type /Catalog /Pages 2 0 R", b"/Type /Pages /Kids [3 0 R] /Count 1",
                                 b"/Type /Page /Parent 2 0 R /MediaBox [0 0 100 100]"), 1):
            offsets.append(len(data))
            data += f"{i} 0 obj\n<< ".encode() + obj + b" >>\nendobj\n"
        footer = len(data)
        data += b"xref\n0 4\n0000000000 65535 f \n"
        data += b"".join(f"{off:010d} 00000 n \n".encode() for off in offsets)
        return data + f"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n{footer}\n%%EOF\n".encode()

    def test_poppler_requires_a_readable_page_in_addition_to_a_count(self):
        import subprocess
        import sys

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.pdf"
            path.write_bytes(self.single_page())
            args = ["pdfinfo", "-f", "1", "-l", "1", str(path.resolve())]
            good = b"Pages:  3\nPage    1 size: 100 x 100 pts (square)\n"
            cases = ((0, good, 3), (1, good, None), (0, b"Pages:  3\n", None),
                     (0, good.replace(b" 3", b" 0"), None), (0, b"", None))
            for code, report, pages in cases:
                with self.subTest(code=code, report=report), patch.dict(sys.modules, pypdf=None), \
                        patch.object(runtime.subprocess, "run",
                                     return_value=subprocess.CompletedProcess(args, code, report)) as run:
                    if pages is None:
                        with self.assertRaises(ValueError):
                            runtime.pdf_pages(path)
                    else:
                        self.assertEqual(runtime.pdf_pages(path), pages)
                    self.assertEqual(run.call_args.args[0], args)
                    self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "C")
            with patch.dict(sys.modules, pypdf=None), \
                    patch.object(runtime.subprocess, "run", side_effect=FileNotFoundError):
                with self.assertRaises(FileNotFoundError):
                    runtime.pdf_pages(path)

    def test_check_opens_a_real_page_and_rejects_the_header_only_fixture_without_writes(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        broken, valid = root / "broken.pdf", root / "page.pdf"
        broken.write_bytes(b"%PDF-1.7\n")
        valid.write_bytes(self.single_page())
        atomic_write_json(root / "raw/reference_sources/exam_pdf_manifest.json",
                          {"sources": [{"external_path": str(p)} for p in (broken, valid)]})
        before = {path: file_sha256(path) for path in root.rglob("*") if path.is_file()}
        with patch.multiple(runtime, ROOT=root, paths=lambda: {}, bridge_root=lambda: root, codex_home=lambda: root,
                            storage_map_root=lambda: root), \
             patch("english_pipeline.cold_storage.ensure_output", side_effect=ValidationError("synthetic volume")):
            result = runtime.check()
        bad, good = [row for row in result["resources"] if row["category"] == "original_pdf"]
        self.assertFalse(bad["available"], bad)
        # The portable runner has no installation step. Without either parser
        # an intact page must be reported as unverified, never counted as read.
        from importlib.util import find_spec
        from shutil import which

        if find_spec("pypdf") is not None or which("pdfinfo"):
            self.assertTrue(good["available"], good)
            self.assertEqual(good["pages"], 1)
        else:
            self.assertFalse(good["available"], good)
            self.assertEqual(good["error"], "FileNotFoundError")
            self.assertNotIn("pages", good)
        self.assertEqual(result["formal_write_count"], 0)
        self.assertEqual(before, {p: file_sha256(p) for p in root.rglob("*") if p.is_file()})
