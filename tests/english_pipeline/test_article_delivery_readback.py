"""Exercise synthetic CLI retries and saved local article outputs without a display service."""
import contextlib
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import article_demo as demo, article_figures as figures, article_present as display
from english_pipeline import article_workspace as workspace
from scripts import english_article as article


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.receipt = dict(operation_id="display", entity_key="SYN-example", revision=7, content_hash="current",
                            source_version="source", attempt_id="attempt", access_epoch="epoch")
        self.display = dict(entity_key="SYN-example", operation_id="display", requested_revision=7, observed_revision=7,
                            errors=[], checks={key: "pass" for key in display.CHECKS})
        self.feedback = dict(status="pass", expected=1, covered=1, missing=[])
        self.inline = dict(visualize_reference="current", reading_feedback_check=self.feedback, revision_sha256="drawing")
        self.page = dict(self.receipt, active_unit_id="Q21", focus_anchors=["Q21"], sections=[
            dict(id="Q21", tabs={"STEM": "Stem", "A": "A text", "B": "Other text"}, active_tab="A",
                 blocks=[dict(role="question_language", tab="A", text="A meaning"),
                         dict(role="question_language", tab="B", text="Other teaching"),
                         dict(role="answer", text="Hidden solution")])])

    def run_article(self, *, mode="present", inline=None, result=None, service_error=None, anchor="Q21"):
        args = ["english_article.py", "--repo", str(self.root), "--runtime", str(self.root),
                "present", "--mode", mode, "--inline-root", str(self.root)]
        if anchor:
            args.extend(("--anchor", anchor))
        with patch.object(sys, "argv", args), patch.object(article.os, "umask"), \
             patch.object(article, "input_object", return_value=dict(self.receipt, visualize_reference="stale")), \
             patch.object(article, "ensure", side_effect=service_error), \
             patch.object(article, "present", return_value=deepcopy(result or self.display)), \
             patch.object(article, "project", return_value=self.page), \
             patch.object(figures, "article_inline", return_value=inline or self.inline), \
             contextlib.redirect_stdout(io.StringIO()) as captured:
            code = article.main()
        return code, json.loads(captured.getvalue())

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
                                         mode="present", operation_id="display", home=self.root, anchor="Q21")
                self.assertEqual(result["chat_link"], "current-link")
                self.assertEqual(result["checks"]["rendered"], "not_checked")
                self.assertEqual(result["text_fallback"], dict(unit_id="Q21", revision=7, tab="A", text="A text",
                    details=[dict(role="question_language", text="A meaning")]))
                self.assertNotIn("Hidden solution", json.dumps(result))
                self.assertNotIn("Other", json.dumps(result))
            self.page["revision"] += 1
            changed = display.present(dict(port=7890, instance_id="fake"), self.root, self.receipt,
                                      mode="present", operation_id="display", home=self.root, anchor="Q21")
            self.assertNotIn("text_fallback", changed)
            self.assertNotIn("chat_link", changed)

    def test_all_synthetic_demo_rounds_keep_their_real_text_and_replay(self):
        demo_root = self.root / "replay"
        for n in range(4):
            saved = demo.run_round(demo_root, n)
            self.assertEqual(saved["revision"], n + 1)
            self.assertEqual(saved["content_hash"], demo.run_round(demo_root, n)["content_hash"])
        page = workspace.project(demo_root / "synthetic/repo", demo_root / "synthetic", demo.KEY)
        for section in page["sections"][:3]:
            self.assertTrue({"first_attempt", "translation", "figure"} <= {b["role"] for b in section["blocks"]})

    def present_saved(self, state, *, offline=False, extra=(), anchor="S01", error=None):
        # Real CLI, store, projection and HTML. Only the display transport is simulated.
        command = ["english_article.py", "--repo", str(self.root), "--runtime", str(self.root),
                   "present", "--mode", "present", "--inline-root", str(self.root / "chat"), *extra]
        if anchor:
            command.extend(("--anchor", anchor))
        revision = state["revision"]
        shown = dict(self.display, entity_key=state["entity_key"], requested_revision=revision,
                     observed_revision=revision, errors=[error] if error else [])
        incoming = dict(state, display={"operation_id": "display"}, visualize_reference="stale")
        with patch.object(sys, "argv", command), patch.object(article.os, "umask"), \
             patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(incoming).encode()))), \
             patch.object(article, "ensure", side_effect=OSError("offline") if offline else None), \
             patch.object(article, "present", return_value=shown), \
             contextlib.redirect_stdout(io.StringIO()) as captured:
            code = article.main()
        return code, json.loads(captured.getvalue())

    def test_live_revision_is_required_for_fallback_and_inline_delivery_on_retry(self):
        from english_pipeline.lesson_display import REVISION_DIR
        from english_pipeline.util import file_sha256

        demo.run_round(self.root, 0)
        saved = demo.run_round(self.root, 1)
        code, offline = self.present_saved(saved, offline=True)
        self.assertEqual((code, offline["delivery_status"]), (2, "display_pending"))
        self.assertNotIn("visualize_reference", offline)
        fallback = offline["display"]["text_fallback"]
        self.assertEqual(fallback["unit_id"], "S01")
        self.assertIn("Mira placed", fallback["text"])
        self.assertNotIn("Although the garden", str(fallback))
        self.assertNotIn("first_attempt", str(fallback))
        code, ready = self.present_saved(saved)
        self.assertEqual((code, ready["delivery_status"]), (0, "ready"))
        self.assertNotEqual(ready["visualize_reference"], "stale")
        path = self.root / "chat" / REVISION_DIR / (ready["revision_sha256"] + ".html")
        self.assertEqual(file_sha256(path), ready["revision_sha256"])
        self.assertIn("Mira placed", path.read_text())
        root = self.root / "synthetic"
        workspace.apply(root / "repo", root, demo.conversation(root, 1), dict(
            operation="patch", operation_id="stop", entity_key=demo.KEY, expected_revision=saved["revision"],
            **workspace.scope(saved), changes=[dict(unit="S01", role="protect")]))
        for disconnected in (False, True):
            code, stale = self.present_saved(saved, offline=disconnected)
            self.assertEqual(code, 2)
            self.assertNotIn("text_fallback", stale["display"])
            self.assertNotIn("visualize_reference", stale)
        self.assertEqual(file_sha256(path), ready["revision_sha256"])

    def test_review_figure_keeps_its_own_authorization_and_never_becomes_fallback_text(self):
        root = self.root / "synthetic"
        repo = root / "repo"
        demo.build_material(repo)
        request = demo.KEY + " Q21 给我答案和解析"
        ctx = demo.conversation(root, 0, [("user", "review", request)])
        opened = workspace.apply(repo, root, ctx, dict(
            operation="open", operation_id="open", entity_key=demo.KEY, active_unit_id="Q21"))
        grant = dict(unit="Q21", role="question_request", permission="review",
                     unlocked_question=demo.KEY + "/Q21", evidence=dict(message_id="review", quote=request))
        figure = dict(unit="Q21", role="review_figure", review=dict(tab="A", summary="CURRENT-REVIEW"))
        saved = workspace.apply(repo, root, ctx, dict(
            operation="patch", operation_id="review", entity_key=demo.KEY, expected_revision=opened["revision"],
            **workspace.scope(opened), changes=[grant, figure]))
        options = ("--tab", "A", "--block-id", "review_figure")
        code, ready = self.present_saved(saved, extra=options, anchor="Q21")
        self.assertEqual((code, ready["delivery_status"]), (0, "ready"))
        self.assertIs(ready["reading_feedback_required"], False)
        code, offline = self.present_saved(saved, extra=options, offline=True, anchor="Q21")
        self.assertEqual(code, 2)
        self.assertNotIn("visualize_reference", offline)
        fallback = offline["display"]["text_fallback"]
        self.assertEqual((fallback["text"], fallback["details"]), ("The chair.", []))
        self.assertNotIn("CURRENT-REVIEW", str(offline))
        self.assertNotIn("SYN-PRIVATE", str(offline))

    def test_health_and_opener_faults_only_recheck_a_requested_versioned_unit(self):
        for stage in ("health", "opener"):
            for scenario in ("no_anchor", "unversioned", "stale", "update_only", "current", "withdrawn"):
                with self.subTest(stage=stage, scenario=scenario):
                    anchor = None if scenario == "no_anchor" else "Q21"
                    mode = "update_only" if scenario == "update_only" else "present"
                    calls = []

                    def read(rec, route):
                        part = route.rsplit("/", 1)[-1]
                        calls.append(part)
                        if part == "revision":
                            return self.receipt
                        if part == "health":
                            if stage == "health":
                                raise OSError("health unavailable")
                            return display.health_fields("fake")
                        self.assertEqual(part, "projection")
                        if scenario == "unversioned":
                            return {"sections": self.page["sections"]}
                        if scenario == "stale" or (scenario == "withdrawn" and calls.count(part) == 2):
                            return dict(self.page, access_epoch="revoked")
                        return self.page

                    def opener(*args, **kwargs):
                        calls.append("opener")
                        raise OSError("opener unavailable")

                    ready = {"invocation": {"argv": ["fixture"]}, "endpoint_dir": str(self.root / "endpoints")}
                    with patch.object(display, "read_http", side_effect=read), \
                         patch.object(display, "manifest", return_value=ready), \
                         patch.object(display.subprocess, "run", side_effect=opener), \
                         patch.object(display, "chat_link", side_effect=AssertionError("no link request")):
                        result = display.present(dict(port=7890, instance_id="fake"), self.root, self.receipt,
                                                 mode=mode, operation_id="display", home=self.root, anchor=anchor)
                    expected = ["revision"] + (["projection"] if anchor else []) + ["health"]
                    if stage == "opener":
                        expected.append("opener")
                    if scenario in ("current", "withdrawn"):
                        expected.append("projection")
                    self.assertEqual(calls, expected)
                    self.assertEqual(result["errors"], ["service_unavailable"])
                    if scenario == "current":
                        self.assertEqual(result["text_fallback"]["text"], "A text")
                        self.assertNotIn("Hidden solution", str(result))
                    else:
                        self.assertNotIn("text_fallback", result)

    def test_offline_cli_does_not_read_a_default_or_refused_unit(self):
        with patch.object(figures, "article_inline", side_effect=AssertionError("no stale inline generation")), \
             patch.object(article, "project", side_effect=AssertionError("no speculative read")):
            for offline, anchor, error in ((True, None, None), (False, None, "service_unavailable"),
                                           (False, "Q21", "scope_expired"), (False, "Q21", "focus_outside_scope"),
                                           (False, "Q21", "invalid_opener_receipt")):
                with self.subTest(offline=offline, anchor=anchor, error=error):
                    code, result = self.present_saved(self.receipt, offline=offline, anchor=anchor, error=error)
                    self.assertEqual((code, result["delivery_status"]), (2, "display_pending"))
                    self.assertNotIn("text_fallback", result["display"])
                    self.assertNotIn("visualize_reference", result)
        for metadata in (dict(self.receipt, focus_anchors=["S01"]),
                         dict(self.receipt, focus_anchors=["Q21"], access_epoch="revoked"),
                         dict(self.receipt, focus_anchors=["Q21"], revision=True)):
            with self.subTest(metadata=metadata), patch.object(article, "project", return_value=metadata) as read, \
                 patch.object(figures, "article_inline", side_effect=AssertionError("no stale inline generation")):
                code, result = self.present_saved(self.receipt, offline=True, anchor="Q21")
                self.assertEqual(code, 2)
                self.assertNotIn("text_fallback", result["display"])
                read.assert_called_once()
                self.assertEqual(read.call_args.kwargs, {"meta_only": True})
