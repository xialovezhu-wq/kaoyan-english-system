"""Offline writing review regression tests. No real browser, local service or user state."""
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from itertools import count
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from english_pipeline.article_figures import native_renderer
from english_pipeline.errors import ValidationError
from english_pipeline.util import object_sha256
from scripts import english_writing_review as service
from scripts import writing_review_pair as pair
from tests.english_pipeline import test_display_correction_binding as legacy


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.d = legacy.fake_owner()
        self.d.time = SimpleNamespace(monotonic=count().__next__, sleep=lambda _: None)
        self.figures = {}
        self.renderer = native_renderer(self.temp)
        self.key = "WRITING-" + "a" * 24
        self.projection = dict(entity_key=self.key, session_id=self.key, lesson_id="synthetic",
                               presentation_profile="english_writing", revision=2, stage="guided",
                               source_version="v1", content_hash="hash", access_epoch="current", attempt_id="a1")
        self.first = "📖 We lead and lead.\n\nI agree.  She walk and walk?"
        self.rewrite = "She walks."
        self.projection["review_drafts"] = [dict(id="first", text=self.first), dict(id="rewrite", text=self.rewrite)]
        self.projection["cards"] = [self.card(0, "📖 We lead and lead.", "lead", "led"),
                                    self.card(1, "I agree."), self.card(2, "She walk and walk?", "walk", "walks"),
                                    self.card(3, self.rewrite, version="rewrite")]
        self.build()

    def card(self, index, text, old=None, new=None, *, version="first"):
        ident = "note-" + str(index)
        start = next(v["text"].index(text) for v in self.projection["review_drafts"] if v["id"] == version)
        nodes = [dict(id=key, text=label, translation="词块" + str(i), role="成分" + str(i),
                      row=0, column=i * 3, span=3, parts=[])
                 for i, (key, label) in enumerate(zip(("a", "b"), text.split(" ", 1)))]
        model = dict(schema="english-sentence-diagram-v1", sentence=text, translation="译文 " + str(index),
                     nodes=nodes, edges=[dict(kind="backbone", label="关系", **{"from": "a", "to": "b"})])
        _, fragment = self.renderer.render_sentence(model, self.temp / (ident + ".html"))
        digest = sha256(fragment.encode()).hexdigest()
        self.figures[digest] = fragment.encode()
        rows = [] if not old else [dict(id=f"reason-{index}-{i}", offset=m.start(), original=old,
                                       replacement=new, reason="Use a time-sensitive form.", label="Tense")
                                   for i, m in enumerate(re.finditer(old, text))]
        return dict(id=ident, draft_id=version, original_text=text, draft_offset=start, title="Line " + str(index),
                    body="Teacher’s explanation", figure=digest, corrections=rows)

    def build(self):
        self.bundle = pair.render_pair(self.projection, self.figures.__getitem__, service.assets())
        self.binding, self.review = self.bundle["binding"], self.bundle["review"]
        self.d.check_binding(self.binding, self.projection, self.review)

    def panes(self, index=0):
        draft = self.review["drafts"][index]
        left = dict(url=self.d.OVERVIEW, visible=True, layout=True, token=self.binding["token"], vocab=None,
                    versions=[[d["id"], d["label"]] for d in self.review["drafts"]], version=draft["id"],
                    draft=dict(id=draft["id"], text=draft["text"]), marks=[], cards=[])
        right = dict(url=self.d.DETAIL, visible=True, token=self.binding["token"], fits=True, vocab=None)
        for c in self.review["cards"]:
            if c["draft_id"] and c["draft_id"] != draft["id"]:
                continue
            shown = {k: deepcopy(c[k]) for k in ("id", "title", "body", "model", "figure")}
            shown["corrections"] = []
            for r in c["corrections"]:
                left["marks"].append(dict(original=r["original"], offset=c["draft_offset"] + r["offset"],
                                          id=r["id"], valid=True))
                shown["corrections"].append([r["id"], r["original"], r["replacement"], r["reason"]])
            left["cards"].append(shown)
        if not left["marks"]:
            c = left["cards"][-1]
            right.update(mark=None, active=False, noteVisible=True, sentence=c["id"], title=c["title"], body=c["body"])
        return left, right, self.review, self.binding, draft

    def test_bound_service_updates_both_pages_and_rejects_mid_read_revision(self):
        def project(repo, root, key, *, meta_only=False):
            self.assertEqual(key, self.key)
            return {k: self.projection[k] for k in ("entity_key", "revision", "content_hash")} if meta_only else self.projection
        with patch.object(service, "projection", side_effect=project), patch.object(
                service, "read_figure", side_effect=lambda root, digest: self.figures[digest]):
            src = service.ReviewSource(self.key)
            old = src.snapshot()
            self.assertIs(src.snapshot(), old)
            self.projection.update(revision=3, content_hash="next")
            self.projection["cards"][0]["body"] = "Newly released explanation."
            current = src.snapshot()
            for path in service.ROUTES:
                self.assertIn(b"Newly released explanation.", current["pages"][path])
                self.assertIn(b'/writing-review-word.js', current["pages"][path])
                self.assertNotEqual(old["pages"][path], current["pages"][path])
            self.assertNotEqual(old["binding"]["token"], current["binding"]["token"])
            self.assertEqual(src.health()["binding"], current["binding"])
            with patch.object(service, "health", return_value=src.health()), patch.object(service.subprocess, "Popen") as launch:
                self.assertEqual(service.start_review(self.key)["binding"], current["binding"])
                launch.assert_not_called()
            with patch.object(service, "health", return_value={**src.identity, "binding": old["binding"]}):
                with self.assertRaises(ValidationError):
                    service.start_review(self.key)
            with patch.object(service, "projection", side_effect=[dict(revision=3), self.projection, dict(revision=4)]):
                with self.assertRaises(ValidationError):
                    service.ReviewSource(self.key).snapshot()

    def test_preflight_rejects_mixed_lessons_attempts_figures_and_missing_cards(self):
        for field in ("entity_key", "lesson_id", "attempt_id", "revision", "source_version", "access_epoch", "content_hash"):
            with self.subTest(field=field), patch.dict(self.binding, {field: "stale"}), self.assertRaises(legacy.DisplayError):
                self.d.check_binding(self.binding, self.projection, self.review)
        for field in ("figure", "title", "draft_offset", "original_text"):
            with self.subTest(field=field), patch.dict(self.projection["cards"][1], {field: "stale"}), self.assertRaises(legacy.DisplayError):
                self.d.check_binding(self.binding, self.projection, self.review)
        with patch.dict(self.projection, cards=self.projection["cards"][:-1]), self.assertRaises(legacy.DisplayError):
            self.d.check_binding(self.binding, self.projection, self.review)
        for changes in (dict(stage="attempt"), dict(stage="course"), dict(session_id="elsewhere")):
            with self.subTest(changes=changes), patch.dict(self.projection, changes), self.assertRaises(ValidationError):
                self.build()
        with self.assertRaises(ValidationError):
            pair.released_review(self.projection, lambda _: b"Another diagram")
        with patch.dict(self.projection["cards"][1], figure=self.projection["cards"][0]["figure"]), self.assertRaises(ValidationError):
            self.build()

    def test_html_input_supplies_only_template_styles_and_never_old_teaching_data(self):
        pages = {route: self.temp / (route[1:] + ".html") for route in service.ROUTES}
        for route, path in pages.items():
            path.write_bytes(self.bundle["pages"][route].replace(b"Teacher", b"OLD-LESSON"))
        src = service.ReviewSource(self.key, pages)
        current = pair.render_pair(self.projection, self.figures.__getitem__, service.assets(), src.styles)
        for route, body in current["pages"].items():
            self.assertNotIn(b"OLD-LESSON", body)
            self.assertIn(b"Teacher", body)
            self.assertEqual(sha256(body).hexdigest(), current["binding"]["documents"][route[1:]])
        with self.assertRaises(ValidationError):
            service.ReviewSource(self.key, {"/overview": pages["/detail"], "/detail": pages["/overview"]})

    def test_full_draft_and_repeated_redlines_respect_unicode_offsets_and_paragraphs(self):
        visible = self.panes()
        bound = self.d.check_panes(*visible)
        self.assertEqual(list(bound), ["reason-0-0", "reason-0-1", "reason-2-0", "reason-2-1"])
        self.assertEqual([r["offset"] for r in visible[0]["marks"]], [m.start() for m in re.finditer("lead|walk", self.first)])
        markup = pair.original_markup(self.review["drafts"][0], self.review["cards"])
        self.assertEqual(re.sub(r"<[^>]+>", "", markup), self.first)
        for change in ("punctuation", "paragraphs", "offset", "color", "extra", "missing", "layout", "label"):
            left, *rest = self.panes()
            if change == "punctuation":
                left["draft"]["text"] = self.first[:-1] + "."
            elif change == "paragraphs":
                left["draft"]["text"] = self.first.replace("\n\n", " ")
            elif change == "offset":
                left["marks"][0]["offset"] += 1
            elif change == "color":
                left["marks"][0]["valid"] = False
            elif change == "extra":
                left["marks"].append(left["marks"][0])
            elif change == "missing":
                left["marks"].pop()
            elif change == "layout":
                left["layout"] = False
            else:
                left["versions"][0][1] = "Rewrite"
            with self.subTest(change=change), self.assertRaises(legacy.DisplayError):
                self.d.check_panes(left, *rest)

    def test_every_sentence_including_correct_sentence_needs_its_own_rendered_graph(self):
        self.d.check_panes(*self.panes())
        for change in ("missing", "order", "english", "chinese", "nodes", "role", "translation", "edges", "duplicate", "detail"):
            left, *rest = self.panes()
            cards = left["cards"]
            model = cards[1]["model"]
            if change == "missing":
                cards.pop(1)
            elif change == "order":
                cards.reverse()
            elif change == "english":
                model["sentence"] = "Someone else's text."
            elif change == "chinese":
                model["translation"] = "别句译文"
            elif change in ("nodes", "edges"):
                model[change] = []
            elif change in ("role", "translation"):
                model["nodes"][-1][change] = ""
            elif change == "duplicate":
                cards[-1]["model"]["root"] = model["root"]
            else:
                cards[-1]["corrections"][-1][-1] = "Stale reason"
            with self.subTest(change=change), self.assertRaises(legacy.DisplayError):
                self.d.check_panes(left, *rest)
        with patch.dict(self.projection, cards=self.projection["cards"][::-1]), self.assertRaises(ValidationError):
            self.build()
        with patch.dict(self.projection["cards"][1], figure=None), self.assertRaises(ValidationError):
            self.build()

    def test_no_error_review_and_handout_or_practice_labels(self):
        for version in ("handout", "practice"):
            self.projection["review_drafts"] = [dict(id=version, text="I agree.")]
            self.projection["cards"] = [self.card(0, "I agree.", version=version)]
            self.build()
            left, right, *rest = self.panes()
            self.assertEqual(left["versions"], [[version, "Handout" if version == "handout" else "Practice material"]])
            self.assertEqual(self.d.check_panes(left, right, *rest), {})
            for changes in (dict(body="Old lesson"), dict(mark="reason-old"), dict(noteVisible=False)):
                with self.subTest(changes=changes), patch.dict(right, changes), self.assertRaises(legacy.DisplayError):
                    self.d.check_panes(left, right, *rest)
            with patch.dict(left, versions=[[version, "First draft"]]), self.assertRaises(legacy.DisplayError):
                self.d.check_panes(left, right, *rest)
        self.projection.pop("review_drafts")
        self.projection["cards"] = [dict(id="note-1", title="Course", body="Already released note.")]
        self.build()
        self.assertEqual(self.d.check_panes(*self.panes()), {})
        self.assertIn(b"Already released note.", self.bundle["pages"]["/detail"])

    def test_identical_vocabulary_on_both_pages_and_same_order(self):
        items = [dict(id="practice-1", en="bring about", zh="导致", stars=1, label="Handout", exact_hits=7, exact_texts=3),
                 dict(id="practice-2", en="time-sensitive", zh="时效性", stars=0, label="Forecast", exact_hits=None, exact_texts=None)]
        self.projection["question_vocabulary"] = dict(items=items, revision=object_sha256(items))
        self.build()
        left, right, *rest = self.panes()
        vocab = dict(revision=object_sha256(items), rows=[
            ["practice-1", "bring about", "导致", "Handout", "7 occurrences in 3 texts"],
            ["practice-2", "time-sensitive", "时效性", "Forecast", "Unverified"]])
        left["vocab"], right["vocab"] = deepcopy(vocab), deepcopy(vocab)
        self.d.check_panes(left, right, *rest)
        for page in (left, right):
            with patch.dict(page["vocab"], rows=vocab["rows"][::-1]), self.assertRaises(legacy.DisplayError):
                self.d.check_panes(left, right, *rest)
        items[0]["exact_hits"] += 1
        with self.assertRaises(ValidationError):
            self.build()

    def test_lookup_allows_only_exact_word_in_bound_visible_section(self):
        def words(**action):
            return service.published_review_words(self.bundle, {"binding": self.binding["token"], "word": "unused", **action})
        self.assertIn("Teacher's", words(sentence="note-1"))
        self.assertIn("walk", words(draft="first"))
        self.assertNotIn("lead", words(draft="rewrite"))
        self.assertIn("time-sensitive", words(correction="reason-0-0"))
        self.assertIn("led", words(correction="reason-0-0"))
        self.assertNotIn("walks", words(correction="reason-0-0"))
        self.assertFalse(words(correction="reason-0-0", binding="stale"))
        self.assertFalse(words(correction="reason-absent"))
        with self.assertRaises(ValueError):
            words(correction="reason-0-0", draft="first")

    def test_post_lookup_rejects_stale_word_or_scope_before_dictionary(self):
        def post(**action):
            data = json.dumps({"binding": self.binding["token"], "correction": "reason-0-0", **action}).encode()
            fake = SimpleNamespace(path="/lookup-word", rfile=BytesIO(data), reply=Mock(),
                                   server=SimpleNamespace(source=SimpleNamespace(snapshot=lambda: self.bundle)),
                                   headers={"Host": "127.0.0.1:65213", "Origin": service.ORIGIN,
                                            "Content-Type": "application/json", "Content-Length": str(len(data))})
            service.ReviewHandler.do_POST(fake)
            return fake.reply.call_args.args[0]
        with patch.object(service, "open_study_word", return_value=True) as dictionary:
            self.assertEqual(post(word="led"), 200)
            for data in (dict(word="led", binding="old"), dict(word="walks"), dict(word="led", correction="stale")):
                self.assertEqual(post(**data), 409)
            dictionary.assert_called_once_with("led")

    def owner(self):
        """Use the real owner control flow with synthetic HTTP bytes and two stateful pane responses."""
        fixture = legacy.WritingDisplayTests("test_waits_for_the_second_identical_word_to_update")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        d = self.d = fixture.display
        self.visit, self.clicks = [], []
        self.selected = "reason-0-1" if self.review["cards"][0]["corrections"] else None
        self.index = 0
        self.initial = [
            dict(session="synthetic", version="first", mark=self.selected, sentence="note-0",
                 page=[0, 0], analysis=36, draft=19, open=["reason-0-1"], focus="review-version"),
            dict(session="synthetic", version="first", mark=self.selected, sentence="note-0",
                 page=[0, 11], analysis=0, draft=0, open=[], focus=None)]
        self.views = deepcopy(self.initial)
        self.fault = None
        def read(origin, path):
            if path == "/health":
                return {"service": "english-writing-review", "binding": self.binding}
            if path == "/review":
                return self.review
            if path.endswith("/revision"):
                return {k: self.projection[k] for k in fixture.meta}
            if path.endswith("/projection"):
                return self.projection
            raise AssertionError(path)
        d.get.side_effect = read
        def http(*args, **kw):
            result = BytesIO()
            result.status = 200
            result.getheader = lambda *_: "text/html"
            def request(method, path, **headers):
                self.assertEqual(method, "GET")
                result.write(self.bundle["pages"][path])
                result.seek(0)
            return SimpleNamespace(request=request, getresponse=lambda: result, close=result.close)
        d.http = SimpleNamespace(client=SimpleNamespace(HTTPConnection=http))
        fixture.digests.update({i: self.binding["documents"][v] for i, v in enumerate(("overview", "detail"), 1)})
        def evaluate(rpc, page, js):
            if js == d.READY:
                return True
            if js == d.CAPTURE:
                return deepcopy(self.views[page - 1])
            if js.startswith("return window.WritingReview.restore("):
                self.views[page - 1] = json.loads(js.split("restore(")[1][:-1])
                if self.fault == "focus":
                    self.views[page - 1]["focus"] = None
                self.index = 0
                self.selected = self.views[page - 1]["mark"]
                return True
            if js.startswith("return window.WritingReview.switchDraft("):
                version = json.loads(js.split("switchDraft(")[1][:-1])
                self.visit.append(version)
                self.index = 1 if version == "rewrite" else 0
                self.selected = None if self.index else "reason-0-0"
                return True
            if js == d.INSPECT:
                view = self.panes(self.index)[page - 1]
                if self.fault == "rewrite" and self.index and page == 1:
                    view["draft"]["text"] = self.first
                if self.fault == "return" and self.visit == ["rewrite", "first"] and page == 1:
                    view["cards"][1]["model"]["translation"] = "错句"
                if self.fault == "missing" and page == 1:
                    view["cards"].pop()
                return view
            if js == d.OVERVIEW_STATE:
                return dict(url=d.OVERVIEW, visible=True, columns=True, pageScroll=[0, 0], analysisScroll=145,
                            draft=dict(version="first", text=self.first,
                                       scroll=21 if self.fault == "drift" and self.clicks else 19))
            if "a.click()" in js:
                self.selected = json.loads(js.split("const id=")[1].split(";")[0])
                self.clicks.append(self.selected)
                card, row = self.selected_row()
                for view in self.views:
                    view.update(mark=self.selected, sentence=card["id"])
                return dict(text=self.first, interaction=str(len(self.clicks)), sentence="note-1" if self.fault == "wrong-card" else card["id"],
                            original=row["original"], offset=card["draft_offset"] + row["offset"], open=False)
            if js == d.RIGHT_STATE:
                _, row = self.selected_row()
                return dict(visible=True, active=True, fits=True, url=d.DETAIL, mark=self.selected,
                            interaction="stale" if self.fault == "no-ack" else str(len(self.clicks)),
                            recordedMark=None if self.fault == "no-id" else self.selected, original=row["original"],
                            corrected=row["replacement"], reason="Stale" if self.fault == "wrong-reason" else row["reason"])
            if "diagramVisible" in js:
                c, _ = self.selected_row()
                return dict(selected=True, titleVisible=True, diagramVisible=True, open=False, rowGap="14px",
                            figure=c["figure"], selectedLink="true", sentence=c["model"]["sentence"],
                            translation="Old" if self.fault == "post-click" else c["model"]["translation"])
            raise AssertionError(js)
        d.page_eval.side_effect = evaluate
        return fixture

    def selected_row(self):
        return next((c, row) for c in self.review["cards"] for row in c["corrections"] if row["id"] == self.selected)

    def test_paired_receipt_clicks_all_sentences_and_returns_to_original_selection(self):
        fixture = self.owner()
        report = self.d.control(dict(operation="verify", entity_key=self.key, marks=["reason-0-0"]))
        self.assertTrue(report["paired_verified"])
        self.assertTrue(report["position_restored"])
        self.assertEqual(report["selected"], "reason-0-1")
        self.assertEqual(len(report["sentences"]), 4)
        self.assertEqual(self.visit, ["rewrite", "first"])
        self.assertEqual(self.clicks, ["reason-0-0", "reason-0-1", "reason-2-0", "reason-2-1"])
        self.assertEqual(self.views, self.initial)
        self.assertEqual(report["document_sha256"], self.binding["documents"])
        fixture.display.select_tab.assert_not_called()
        self.clicks.clear()
        replay = self.d.control(dict(operation="verify", entity_key=self.key))
        self.assertEqual(report["checks"], replay["checks"])
        self.assertEqual(self.views, self.initial)

    def test_paired_receipt_rejects_stale_rewrite_linkage_or_lost_position(self):
        self.owner()
        for fault in ("rewrite", "return", "missing", "wrong-card", "post-click", "no-id", "no-ack", "wrong-reason", "drift", "focus"):
            self.fault = fault
            self.visit.clear()
            self.clicks.clear()
            self.views = deepcopy(self.initial)
            with self.subTest(fault=fault), self.assertRaises(legacy.DisplayError):
                self.d.control(dict(operation="verify", entity_key=self.key))
            if fault != "focus":
                self.assertEqual(self.views, self.initial)
        before = len(self.clicks)
        with self.assertRaises(legacy.DisplayError):
            self.d.control(dict(operation="verify", entity_key=self.key, marks=["reason-not-published"]))
        self.assertEqual(len(self.clicks), before)

    def test_scope_preflight_occurs_before_selecting_or_placing_either_tab(self):
        self.owner()
        with patch.dict(self.binding, lesson_id="yesterday"):
            for action in ("present", "verify"):
                with self.subTest(action=action), self.assertRaises(legacy.DisplayError):
                    self.d.control(dict(operation=action, entity_key=self.key))
        self.d.connection.assert_not_called()
        self.d.window.assert_not_called()
        self.d.select_tab.assert_not_called()

    def test_versioned_refresh_restores_scroll_open_reason_focus_and_selection(self):
        fixture = self.owner()
        rpc, d = fixture.rpc, self.d
        rpc.instance_key = "local"
        rpc.resolve = rpc.session = lambda p: p
        rpc.loader = lambda _: "old-loader"
        d.digest.return_value = "sample"
        for page, url in ((1, d.OVERVIEW), (2, d.DETAIL)):
            digest = fixture.digests[page]
            rpc.document_digest = lambda _: "old"
            def refresh(which):
                self.views[which - 1].update(mark=None, draft=0, page=[0, 0], open=[], focus=None)
                return "new-loader", digest
            rpc.refresh_document_digest = refresh
            self.assertEqual(d.current_document(rpc, page, url, preserve=True), digest)
        self.assertEqual(self.views, self.initial)
        self.assertEqual(d.atomic.call_count, 2)
        self.fault = "focus"
        rpc.refresh_document_digest = lambda _: ("new-loader", fixture.digests[1])
        with self.assertRaises(legacy.DisplayError):
            d.current_document(rpc, 1, d.OVERVIEW, preserve=True)
        self.assertEqual(d.atomic.call_count, 2)

    def test_zero_mark_control_verifies_current_note_without_clicking_or_inventing_an_error(self):
        self.projection["review_drafts"] = [dict(id="first", text="I agree.")]
        self.projection["cards"] = [self.card(0, "I agree.")]
        self.build()
        self.owner()
        report = self.d.control(dict(operation="verify", entity_key=self.key, marks=[]))
        self.assertTrue(report["paired_verified"])
        self.assertEqual(report["checks"], [])
        self.assertEqual(self.clicks, [])
        self.assertEqual(report["sentences"][0]["id"], "note-0")
        self.assertEqual(self.views, self.initial)

    def test_repeated_approved_sentence_gets_independent_native_roots_and_exact_offsets(self):
        self.projection["review_drafts"] = [dict(id="first", text="I agree.\r\nI agree.")]
        first = self.card(0, "I agree.")
        self.projection["cards"] = [first, dict(first, id="note-1", draft_offset=10)]
        self.build()
        html = self.bundle["pages"]["/overview"].decode()
        roots = [c["model"]["root"] for c in self.review["cards"]]
        self.assertEqual(len(set(roots)), 2)
        for root in roots:
            self.assertEqual(html.count(f'id="{root}"'), 1)
            self.assertEqual(html.count(f'id="{root}-data"'), 1)
        self.assertIn("I agree.&#13;\nI agree.", html)
        with patch.dict(self.projection["cards"][1], draft_offset=0), self.assertRaises(ValidationError):
            self.build()

    def test_a_wrong_word_block_or_hidden_translation_cannot_be_released(self):
        card = self.projection["cards"][1]
        fragment = self.figures[card["figure"]].decode()
        original = json.loads(service.SENTENCE_PAYLOAD.findall(fragment)[0])
        for defect in ("wrong-node", "order", "protected", "empty-role", "no-arrow"):
            model = deepcopy(original)
            if defect == "wrong-node":
                model["nodes"][0]["text"] = "Outside the source"
            elif defect == "order":
                model["nodes"].reverse()
            elif defect == "protected":
                model["translation_protected"] = True
            elif defect == "empty-role":
                model["nodes"][0]["role"] = " "
            else:
                model["edges"] = []
            _, forged = self.renderer.render_sentence(model, self.temp / "bad.html")
            digest = sha256(forged.encode()).hexdigest()
            self.figures[digest] = forged.encode()
            with self.subTest(defect=defect), patch.dict(card, figure=digest), self.assertRaises(ValidationError):
                self.build()

    def test_unversioned_legacy_diagnostic_cannot_attest_to_a_current_native_review(self):
        fixture = self.owner()
        old = self.d.get.side_effect
        self.d.get.side_effect = lambda origin, path: {"service": "english-writing-review"} if path == "/health" else old(origin, path)
        with self.assertRaises(legacy.DisplayError):
            self.d.control(dict(operation="verify", entity_key=self.key))
        fixture.display.connection.assert_not_called()
        old_case = legacy.WritingDisplayTests("test_waits_for_the_second_identical_word_to_update")
        old_case.setUp()
        self.addCleanup(old_case.doCleanups)
        old_case.shown[0].pop("mark")
        diagnostic = old_case.verify()
        self.assertFalse(diagnostic["paired_verified"])
        self.assertEqual(diagnostic["verification"], "legacy_spot_check")

    def test_unanchored_phrase_requires_a_click_acknowledgement_and_visible_same_row_evidence(self):
        self.projection.pop("review_drafts")
        proof = dict(status="unavailable", form="make progress", scope="Reading A", exact=None)
        row = dict(id="reason-phrase", original="move ahead", replacement="make progress",
                   reason="Usage", reading_evidence=proof)
        self.projection["cards"] = [dict(id="current-feedback", title="Usage", body="Note", corrections=[row])]
        self.build()
        card = self.review["cards"][0]
        left = dict(url=self.d.OVERVIEW, visible=True, layout=True, token=self.binding["token"], vocab=None,
                    version="lesson", versions=[["lesson", "Lesson notes"]], draft=dict(id="lesson", text="Note"),
                    marks=[], cards=[dict(id=card["id"], title="Usage", body="Note", figure=None, model=None,
                        corrections=[["reason-phrase","move ahead","make progress","Usage"]],
                        evidence=[["reason-phrase", "make progress · Reading A · Exact form unverified"]],
                        phrases=[["reason-phrase", "move ahead"]])])
        right = dict(url=self.d.DETAIL, visible=True, fits=True, token=self.binding["token"], vocab=None)
        draft = self.review["drafts"][0]
        bound = self.d.check_panes(left, right, self.review, self.binding, draft)
        with patch.dict(left["cards"][0], phrases=[]), self.assertRaises(legacy.DisplayError):
            self.d.check_panes(left, right, self.review, self.binding, draft)
        shown = dict(visible=True, active=True, url=self.d.DETAIL, mark=row["id"], recordedMark=row["id"],
                     original=row["original"], corrected=row["replacement"], reason=row["reason"], fits=True,
                     evidence=card["corrections"][0]["evidence_lines"][0], interaction="fresh")
        def evaluate(_, page, js):
            if js == self.d.RIGHT_STATE:
                return shown
            if js == self.d.OVERVIEW_STATE:
                return dict(visible=True, columns=True, url=self.d.OVERVIEW, analysisScroll=7,
                            pageScroll=[0, 0], draft=dict(text="Note", version="lesson", scroll=3))
            if "a.click()" in js:
                return dict(sentence=card["id"], text="Note", original=row["original"], open=False,
                            offset=None, phrase=True, interaction="fresh")
            if "diagramVisible" in js:
                return dict(selected=True, selectedLink="true", titleVisible=True, diagramVisible=True, open=False,
                            figure="", rowGap="normal")
            raise AssertionError(js)
        self.d.page_eval.side_effect = evaluate
        def check():
            return self.d.verify(None, 1, 2, list(bound), bound=bound)
        self.assertEqual(check()[0]["source"], "phrase")
        for changes in (dict(interaction="previous"), dict(evidence=""), dict(mark="unrelated")):
            with self.subTest(changes=changes), patch.dict(shown, changes), self.assertRaises(legacy.DisplayError):
                check()
        for changes in (dict(form="a different phrase"), dict(exact=dict(hits=0, texts=0))):
            with self.subTest(changes=changes), patch.dict(proof, changes), self.assertRaises(ValidationError):
                self.build()
