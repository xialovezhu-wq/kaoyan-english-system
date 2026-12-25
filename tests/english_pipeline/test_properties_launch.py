"""Bounded input generation for the study-display/v1 consumer, with no live launcher."""
from itertools import product
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline import article_present as display


MODES = ("present", "update_only")
SCOPE = {"source_version": "v2", "attempt_id": "attempt-3", "access_epoch": "epoch-5"}
STATE = {**SCOPE, "entity_key": "SYN-page", "revision": 7, "content_hash": "fixture"}
ROUTE = "/english/a/SYN-page"
IDENTITY = {
    "protocol": "study-display/v1", "subject": "english", "entity_key": "SYN-page",
    "operation_id": "show-3", "canonical_url": "http://127.0.0.1:12345" + ROUTE,
    "requested_revision": 7,
}
UNCHECKED = dict.fromkeys(("saved", "served", "rendered", "placed"), "not_checked")
SERVED = dict(UNCHECKED, saved="pass", served="pass")
DISPLAYED = dict(SERVED, rendered="pass", placed="pass")
LINKS = ("http://127.0.0.1:12346/page-a", "http://127.0.0.1:12346/page-b")


def receipt(checks=DISPLAYED, revision=7, errors=()):
    return {**IDENTITY, "checks": dict(checks), "observed_revision": revision, "errors": list(errors)}


def non_objects():
    atoms = [None, False, True, -1, 0, 1, 2**53 + 1, 0.5, "", "{}", "é\n"]
    yield from atoms
    yield []
    for item in [*atoms, [], {}]:
        yield [item]
    yield from (list(pair) for pair in product([None, 7, "ok", {"x": [1]}, [True]], repeat=2))


def mutations(source, replacements):
    for key, values in replacements.items():
        yield {k: v for k, v in source.items() if k != key}
        for value in values:
            yield {**source, key: value}


class LaunchProperties(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {"HOME": temp.name, "TMPDIR": temp.name}))
        self.state = STATE.copy()
        self.actual = STATE.copy()
        self.ready = {"invocation": {"argv": ["fixture-opener"]}, "link_argv": [sys.executable],
                      "endpoint_dir": str(self.root / "endpoints")}
        self.link = LINKS[0]
        self.link_exit = 0
        self.health = display.health_fields("fixture")
        self.fault = {}
        self.enterContext(patch.object(display, "manifest", return_value=self.ready))
        self.enterContext(patch.object(display, "read_http", self.read_http))
        self.enterContext(patch.object(display.subprocess, "run", self.run_fixture))

    def visit(self, stage):
        self.calls.append(stage)
        if stage in self.fault:
            raise self.fault[stage]

    def read_http(self, rec, path):
        self.visit(path)
        return {ROUTE + "/revision": self.actual, ROUTE + "/projection": {"sections": [{"id": "S01", "text": "A"}]},
                "/english/health": self.health}[path]

    def run_fixture(self, argv, **kwargs):
        if argv == ["fixture-opener"]:
            self.visit("opener")
            self.assertEqual(json.loads(kwargs["input"]), {
                "protocol": "study-display/v1", "subject": "english", "entity_key": "SYN-page",
                "relative_path": ROUTE, "focus_anchor": "S01", "operation_id": "show-3",
                "expected_scope": SCOPE, "expected_revision": 7, "present_mode": self.mode,
            })
            return subprocess.CompletedProcess(argv, self.exit_code, self.stdout)
        self.assertEqual(argv, [sys.executable, "link", "english", "SYN-page"])
        self.visit("link")
        return subprocess.CompletedProcess(argv, self.link_exit, self.link)

    def show(self, stdout, mode="present", exit_code=0, *, root=None):
        self.stdout, self.mode, self.exit_code = stdout, mode, exit_code
        self.calls = []
        root = root or self.root
        result = display.present({"port": 12345, "instance_id": "fixture"}, root, self.state,
                                 operation_id="show-3", mode=mode, anchor="S01", home=root)
        self.assertEqual(self.state, STATE)
        return result

    def reject(self, stdout, mode="present", code=0, error="invalid_opener_receipt"):
        self.assertEqual(self.show(stdout, mode, code), receipt(SERVED, errors=[error]))
        self.assertEqual(self.calls.count("opener"), 1)
        self.assertNotIn("link", self.calls)

    def test_non_object_json(self):
        values = [json.dumps(item, ensure_ascii=False) for item in non_objects()]
        self.assertEqual(len(values), 50)
        self.assertEqual(len(set(values)), 50)
        for raw, mode, code in product(values, MODES, (0, 1)):
            with self.subTest(raw=raw, mode=mode, code=code):
                self.reject(raw, mode, code)

    def test_missing_null_or_foreign_identity_overrides_even_a_reported_failure(self):
        foreign = {"protocol": "study-display/v2", "subject": "math", "entity_key": "SYN-other",
                   "operation_id": "show-4", "canonical_url": IDENTITY["canonical_url"] + "-other",
                   "requested_revision": 6}
        for errors in ([], ["render_failed"]):
            base = receipt(dict(SERVED, rendered="fail") if errors else DISPLAYED, errors=errors)
            changed = list(mutations(base, {key: [None, value] for key, value in foreign.items()}))
            self.assertEqual(len(changed), 18)
            for item in changed:
                with self.subTest(item=item):
                    self.reject(json.dumps(item), code=int(bool(errors)))

    def test_incomplete_or_unknown_checks_and_error_containers(self):
        cases = list(mutations(receipt(), {"checks": [None, [], "pass"], "errors": [None, {}, "failed"]}))
        for checks in mutations(DISPLAYED, {name: [None, "unknown", 0, False] for name in DISPLAYED}):
            cases.append(receipt(checks))
        self.assertEqual(len(cases), 28)
        for item in cases:
            with self.subTest(item=item):
                self.reject(json.dumps(item))

    def test_clean_success_requires_matching_revision_and_zero_exit(self):
        for mode in MODES:
            base = receipt(DISPLAYED if mode == "present" else SERVED)
            for item in mutations(base, {"observed_revision": [None, 6, 8, "7"]}):
                with self.subTest(mode=mode, item=item):
                    self.reject(json.dumps(item), mode)
            for code in (-9, 1):
                with self.subTest(mode=mode, code=code):
                    self.reject(json.dumps(base), mode, code)

    def test_partial_failure_preserves_checks_revision_and_errors(self):
        failures = [(dict(SERVED, rendered="fail"), ["render_failed"]),
                    (dict(DISPLAYED, placed="fail"), ["placement_failed", "screen_unavailable"])]
        for (checks, errors), revision, code in product(failures, (None, 6, 7), (0, 1)):
            with self.subTest(checks=checks, revision=revision, code=code):
                item = receipt(checks, revision, errors)
                self.assertEqual(self.show(json.dumps(item), exit_code=code), dict(item, chat_link=self.link))

    def test_stale_inputs_stop_before_launch(self):
        for field in (*SCOPE, "revision", "content_hash"):
            with self.subTest(field=field):
                self.actual = {**STATE, field: 6 if field == "revision" else "stale"}
                error = "scope_expired" if field in SCOPE else "revision_conflict"
                self.assertEqual(self.show(json.dumps(receipt())), receipt(UNCHECKED, None, [error]))
                self.assertEqual(self.calls, [ROUTE + "/revision"])

    def test_decode_errors_are_service_failures(self):
        for raw in ("", "  ", "{", "[1,", "null\n{}", '"unterminated'):
            with self.subTest(raw=raw):
                self.reject(raw, error="service_unavailable")

    def test_wrong_service_identity_blocks_registration_and_launch(self):
        fields = ("protocol", "subject", "service_version", "instance_id")
        for health in mutations(self.health, {key: ["foreign"] for key in fields}):
            with self.subTest(health=health):
                self.health = health
                result = self.show(json.dumps(receipt()))
                self.assertEqual(result, receipt(SERVED, errors=["service_identity_mismatch"]))
                self.assertNotIn("opener", self.calls)
                self.assertNotIn("link", self.calls)
                self.assertFalse((self.root / "endpoints" / "english.json").exists())

    def test_exception_preserves_only_completed_stages(self):
        stages = (ROUTE + "/revision", ROUTE + "/projection", "/english/health", "opener", "link")
        for index, stage in enumerate(stages):
            if stage in ("opener", "link"):
                faults = (OSError("fixture"), subprocess.TimeoutExpired("fixture", 1))
            else:
                faults = (OSError("fixture"), ValueError("fixture"), display.ValidationError("service_unavailable"))
            for exc in faults:
                with self.subTest(stage=stage, exc=type(exc).__name__):
                    self.fault = {stage: exc}
                    result = self.show(json.dumps(receipt()))
                    if stage == "link":
                        expected = dict(receipt(), chat_link_status="unavailable")
                    elif index == 0:
                        expected = receipt(UNCHECKED, None, ["service_unavailable"])
                    else:
                        expected = receipt(SERVED, errors=["service_unavailable"])
                    self.assertEqual(result, expected)
                    self.assertEqual(self.calls, list(stages[:index + 1]))

    def test_bad_link_receipts_do_not_invalidate_display_or_publish_a_link(self):
        bad = ("", "https://127.0.0.1:12346/a", "http://example.invalid:12346/a",
               "http://127.0.0.1/a", "http://127.0.0.1:12346", LINKS[0] + " x")
        cases = [(value, 0) for value in bad] + [(LINKS[0], 1)]
        for link, code in cases:
            with self.subTest(link=link, code=code):
                self.link, self.link_exit = link, code
                result = self.show(json.dumps(receipt()))
                self.assertEqual(result, dict(receipt(), chat_link_status="unavailable"))
                self.assertFalse((self.root / "synthetic" / "links" / "SYN-page.json").exists())

    def test_replaying_success_keeps_first_seen_link_order_without_duplicates(self):
        for mode, sequence in product(MODES, product(LINKS, repeat=3)):
            with self.subTest(mode=mode, sequence=sequence):
                with tempfile.TemporaryDirectory(dir=self.root) as directory:
                    self.ready["endpoint_dir"] = directory
                    path = Path(directory) / "synthetic" / "links" / "SYN-page.json"
                    base = receipt(DISPLAYED if mode == "present" else SERVED)
                    for index, link in enumerate(sequence, 1):
                        self.link = link
                        result = self.show(json.dumps(base), mode, root=Path(directory))
                        self.assertEqual(result, dict(base, chat_link=link))
                        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {
                            "entity_key": "SYN-page", "chat_links": list(dict.fromkeys(sequence[:index])),
                        })
