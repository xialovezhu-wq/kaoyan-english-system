"""Exercise the writing display owner with synthetic pages and a fake RPC only."""
from contextlib import nullcontext
from hashlib import sha256
import importlib.util
from io import BytesIO
from itertools import count
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class DisplayError(Exception):
    pass


def fake_owner():
    source = Path(__file__).resolve().parents[2] / "scripts/english_writing_review_display.py"
    spec = importlib.util.spec_from_file_location("_review_display", source)
    module = importlib.util.module_from_spec(spec)
    stubs = {}
    for name, names in (
        ("browser", "connection create_reading_tab normal_page observe_html page_eval pages select_tab window"),
        ("protocol", "atomic digest endpoint get home load lock path_for"),
        ("screen", "inventory restore_front target"),
    ):
        stubs[name] = SimpleNamespace(**{k: Mock(name=k) for k in names.split()})
    stubs["protocol"].DisplayError = DisplayError
    with patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    return module


class WritingDisplayTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        d = self.display = fake_owner()
        d.home.return_value = root
        d.lock.return_value = nullcontext()
        d.time = SimpleNamespace(monotonic=count().__next__, sleep=lambda _: None)
        d.endpoint.return_value = dict(origin="synthetic", entity_route_template="/a/{entity_key}",
                                       revision_path_template="/a/{entity_key}/revision")
        d.path_for.side_effect = lambda template, key: template.format(entity_key=key)
        self.key = "WRITING-" + "a" * 24
        self.meta = dict(entity_key=self.key, presentation_profile="english_writing", revision=5,
                         source_version="source", attempt_id="attempt", access_epoch="epoch", content_hash="hash")
        self.draft = "📖 We lead today and lead yesterday."
        self.rows = [
            dict(original="lead", replacement="are leading", reason="In progress.", offset=self.draft.index("lead")),
            dict(original="lead", replacement="led", reason="Past tense.", offset=self.draft.rindex("lead")),
        ]
        self.projection = dict(self.meta, session_id=self.key, lesson_id="fixture", stage="guided",
                               cards=[dict(original_text=self.draft, corrections=self.rows)])
        d.get.side_effect = self.read
        d.load.return_value = dict(reference="right")
        d.target.side_effect = lambda binding, _: dict(uuid=binding.get("display_uuid", "left"), frame=dict(h=8, w=5))
        d.inventory.return_value = dict(screens=[], front="front")
        d.pages.return_value = [dict(pageId=i, windowId=i, isActive=True, url=url)
                                for i, url in enumerate((d.OVERVIEW, d.DETAIL), 1)]
        d.normal_page.side_effect = lambda pages, url: next((p for p in pages if p["url"] == url), None)
        d.window.side_effect = lambda *args, page, **kw: dict(native_id=page["windowId"], visible_points=4)
        self.digests = {i: sha256(path).hexdigest() for i, path in enumerate((b"/overview", b"/detail"), 1)}
        self.rpc = SimpleNamespace(document_digest=self.digests.__getitem__)
        d.connection.return_value = nullcontext((None, 10, self.rpc))
        d.http = SimpleNamespace(client=SimpleNamespace(HTTPConnection=self.http))
        d.page_eval.side_effect = self.evaluate
        self.left = dict(url=d.OVERVIEW, visible=True, columns=True, pageScroll=[0, 0],
                         draft=dict(version="first", text=self.draft, scroll=3), analysisScroll=0)
        self.shown = [self.detail(1)]
        self.clicked = []

    def read(self, origin, path):
        if path == "/health":
            return {"service": "english-writing-review"}
        if path == "/a/" + self.key + "/revision":
            return self.meta.copy()
        self.assertEqual(path, "/a/" + self.key + "/projection")
        return self.projection

    def http(self, *args, **kwargs):
        response = BytesIO()
        response.status = 200
        response.getheader = lambda *_: "text/html"
        def request(method, path, **kwargs):
            self.assertEqual(method, "GET")
            response.write(path.encode())
            response.seek(0)
        return SimpleNamespace(request=request, getresponse=lambda: response, close=response.close)

    def detail(self, i):
        row = self.rows[i]
        return dict(url=self.display.DETAIL, visible=True, active=True, fits=True, original=row["original"],
                    corrected=row["replacement"], reason=row["reason"], mark=f"reason-{i}")

    def evaluate(self, rpc, page, js):
        self.assertIs(rpc, self.rpc)
        if js == self.display.OVERVIEW_STATE:
            return self.left.copy()
        if js == self.display.RIGHT_STATE:
            return self.shown.pop(0) if len(self.shown) > 1 else self.shown[0]
        if "a.click()" in js:
            i = 1 if '"reason-1"' in js else 0
            self.clicked.append(i)
            return dict(original="lead", sentence="sentence-1", open=False,
                        text=self.draft, offset=self.rows[i]["offset"])
        if "diagramVisible" in js:
            return dict(open=False, selected=True, titleVisible=True, diagramVisible=True, rowGap="4px")
        self.assertIn("#reason", js)
        return True

    def verify(self, *marks):
        return self.display.control(dict(operation="verify", entity_key=self.key, marks=list(marks or ("reason-1",))))

    def test_waits_for_the_second_identical_word_to_update(self):
        self.shown = [self.detail(0), self.detail(0), self.detail(1)]
        report = self.verify("reason-0", "reason-1")
        self.assertEqual([row["right_correction"] for row in report["checks"]], ["are leading", "led"])
        self.assertEqual(report["checks"][1]["right_reason"], "Past tense.")
        self.assertEqual(self.clicked, [0, 1])
        self.display.select_tab.assert_not_called()
        self.display.create_reading_tab.assert_not_called()

    def test_sentence_offset_is_local_and_legacy_detail_can_omit_the_mark(self):
        self.shown[0].pop("mark")
        self.projection["cards"][0]["original_text"] = "lead yesterday."
        self.projection["cards"][0]["corrections"] = [{**self.rows[1], "offset": 0}]
        report = self.verify()
        self.assertEqual(report["checks"][0]["right_correction"], "led")
        self.assertEqual(report["document_sha256"], dict(overview=self.digests[1], detail=self.digests[2]))

    def test_identical_details_need_a_mark_to_distinguish_the_occurrences(self):
        self.rows[0].update(replacement="led", reason="Past tense.")
        with patch.dict(self.shown[0], mark=None), self.assertRaises(DisplayError):
            self.verify()
        self.assertEqual(self.verify()["checks"][0]["mark"], "reason-1")

    def test_changed_revision_during_readback_is_not_verified(self):
        def read(origin, path):
            result = self.read(origin, path)
            if path.endswith("/revision") and self.clicked:
                return {**result, "revision": 6}
            return result
        self.display.get.side_effect = read
        with self.assertRaises(DisplayError):
            self.verify()
        self.assertEqual(self.clicked, [1])

    def test_lesson_without_corrections_cannot_click_a_stale_redline(self):
        self.projection["cards"] = [dict(id="note-0", title="Example", body="Current explanation.")]
        for marks in ([], ["reason-1"]):
            with self.subTest(marks=marks), self.assertRaises(DisplayError):
                self.display.control(dict(operation="verify", entity_key=self.key, marks=marks))
        self.assertEqual(self.clicked, [])

    def test_different_session_profile_or_independent_stage_cannot_use_corrections(self):
        for changes in (dict(session_id="other"), dict(presentation_profile="english_draft_reference"),
                        dict(stage="attempt")):
            with self.subTest(changes=changes), patch.dict(self.projection, changes), self.assertRaises(DisplayError):
                self.verify()
        self.assertEqual(self.clicked, [])

    def test_cannot_combine_checks_from_different_drafts(self):
        for changed in (dict(version="rewrite"), dict(text=self.draft + " A new sentence.")):
            with self.subTest(changed=changed):
                views = iter((self.left, self.left, {**self.left, "draft": {**self.left["draft"], **changed}},
                              {**self.left, "draft": {**self.left["draft"], **changed}}))
                def evaluate(rpc, page, js):
                    return next(views) if js == self.display.OVERVIEW_STATE else self.evaluate(rpc, page, js)
                self.display.page_eval.side_effect = evaluate
                self.shown = [self.detail(0), self.detail(1)]
                self.clicked.clear()
                with self.assertRaises(DisplayError):
                    self.verify("reason-0", "reason-1")
                self.assertEqual(self.clicked, [0])

    def test_switched_document_during_readback_is_not_verified(self):
        def evaluate(rpc, page, js):
            result = self.evaluate(rpc, page, js)
            if self.clicked:
                self.digests[2] = "changed"
            return result
        self.display.page_eval.side_effect = evaluate
        with self.assertRaises(DisplayError):
            self.verify()
        self.assertEqual(self.clicked, [1])

    def test_missing_ambiguous_or_blank_source_is_not_verified(self):
        card = self.projection["cards"][0]
        for changes in (dict(original_text=" "), dict(corrections=[]), dict(corrections=self.rows * 2),
                        dict(corrections=[{**self.rows[1], "reason": " "}])):
            with self.subTest(changes=changes), patch.dict(card, changes), self.assertRaises(DisplayError):
                self.verify()

    def test_rejects_wrong_or_empty_detail_fields(self):
        for field, value in (("corrected", "are leading"), ("reason", "In progress."), ("reason", "  \n"),
                             ("corrected", "\t"), ("mark", "reason-0"), ("url", self.display.OVERVIEW)):
            with self.subTest(field=field, value=value), self.assertRaises(DisplayError):
                self.shown = [{**self.detail(1), field: value}]
                self.verify()

    def test_rejects_the_previous_lesson_and_draft(self):
        for field in ("entity_key", "source_version", "revision", "access_epoch", "attempt_id", "content_hash"):
            with self.subTest(field=field), patch.dict(self.projection, {field: "old"}), self.assertRaises(DisplayError):
                self.verify()
        self.draft = self.draft.replace("yesterday", "tomorrow")
        with self.assertRaises(DisplayError):
            self.verify()

    def test_stale_documents_are_rejected_without_reloading_or_clicking(self):
        for page in (1, 2):
            with self.subTest(page=page), patch.dict(self.digests, {page: "stale"}), self.assertRaises(DisplayError):
                self.verify()
        self.assertEqual(self.clicked, [])

    def test_legacy_rpc_can_present_but_cannot_attest_to_loaded_bytes(self):
        self.rpc = SimpleNamespace(call=Mock())
        self.display.connection.return_value = nullcontext((None, 10, self.rpc))
        with self.assertRaises(DisplayError):
            self.verify()
        self.rpc.call.assert_not_called()
        report = self.display.control(dict(operation="present", entity_key=self.key))
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.rpc.call.call_count, 2)
        self.assertEqual(self.clicked, [])

    def test_rejects_invisible_or_wrong_overview(self):
        for change in (dict(visible=False), dict(url=self.display.DETAIL)):
            with self.subTest(change=change), patch.dict(self.left, change), self.assertRaises(DisplayError):
                self.verify()
