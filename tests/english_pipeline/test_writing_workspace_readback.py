"""Offline lesson receipts. The HTTP handler runs in memory and no window is opened."""
from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from english_pipeline import article_service, writing_plan, writing_workspace as ws
from english_pipeline.errors import ValidationError
from english_pipeline.util import atomic_write_json, file_sha256, object_sha256
from scripts import english_writing as cli


class LessonFixture(TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory()))
        self.root = base / "synthetic"
        self.repo = self.root / "repo"
        self.repo.mkdir(parents=True)
        thread = "synthetic-writing-reader"
        self.key = "SYN-WRITING-" + object_sha256(thread)[:24]
        self.enterContext(patch.dict("os.environ", CODEX_THREAD_ID=thread))
        self.enterContext(patch.object(cli, "REPO", self.repo))
        self.enterContext(patch.object(cli, "RUNTIME", base))
        clip = self.repo / "test.mp4"
        clip.write_bytes(b"synthetic clip identity")
        self.request = dict(lesson_id="L1", course="Synthetic", section="Section one", goal="Explain a trend.",
                            source_id="SYN-clip", task_profile="kaoyan_i_chart", prompt="Write one sentence.",
                            video_material=dict(path=str(clip), sha256=file_sha256(clip)))

    def current(self):
        return ws.current(self.root, self.key)

    def enter(self, request):
        return ws.enter(self.repo, self.root, self.key, request)


    def revision(self, rec, route):
        handler = SimpleNamespace(path=route, headers={"Host": "127.0.0.1:1"},
                                  server=SimpleNamespace(server_port=1, root=cli.RUNTIME, repo=self.repo))
        def respond(status, data):
            self.assertEqual(status, 200)
            return data
        handler.respond = respond
        return article_service.Reader.read_route(handler)

    @staticmethod
    def reply(payload, code=0):
        return SimpleNamespace(returncode=code, stdout=json.dumps(payload))


class LessonTests(LessonFixture):
    def test_incomplete_open_waits_without_replacing_or_reviving_a_lesson(self):
        first = self.enter({})
        self.assertEqual(first["stage"], "standby")
        self.assertEqual(ws.projection(self.repo, self.root, self.key)["inventory"], [])
        pdf = {k: v for k, v in self.request.items() if k != "video_material"}
        for request in (dict(self.request, video_material={}), dict(self.request, goal=" "), pdf):
            self.assertEqual(self.enter(request), first)
        opened = self.enter(self.request)
        self.assertEqual(opened["revision"], first["revision"] + 1)
        for status in ("active", "suspended"):
            before = self.current()
            self.assertEqual(before["status"], status)
            with self.assertRaises(ValidationError):
                self.enter(dict(self.request, goal=" "))
            self.assertEqual(self.current(), before)
            if status == "active":
                ws.pause(self.root, self.key)
        wrong = dict(self.request["video_material"], sha256="0"*64)
        with self.assertRaises(ValidationError):
            self.enter(dict(self.request, video_material=wrong))
        self.assertEqual(self.current(), before)

    def test_incomplete_open_preserves_paused_standby_and_bad_hash_is_rejected(self):
        wrong = dict(self.request["video_material"], sha256="0" * 64)
        with self.assertRaisesRegex(ValidationError, "hash mismatch"):
            self.enter(dict(self.request, video_material=wrong))
        self.assertFalse((ws.folder(self.root, self.key) / "current.json").exists())
        first = self.enter({})
        atomic_write_json(ws.edition_path(self.repo, ws.EDITION),
                          dict(source_manifest_sha256="a" * 64, sources={"S": dict(filename="One", pages=1)}))
        updated = ws.standby(self.repo, self.root, self.key)
        self.assertEqual((updated["source_version"], updated["revision"]), ("a" * 64, first["revision"] + 1))
        self.assertEqual(ws.projection(self.repo, self.root, self.key)["inventory"],
                         [dict(id="S", name="One", pages=1)])
        paused = ws.pause(self.root, self.key)
        with self.assertRaises(ValidationError):
            self.enter({})
        self.assertEqual(self.current(), paused)

    def test_update_returns_issued_figures_in_original_order(self):
        first = self.enter(self.request)
        notes = [dict(title=title, body="Example", diagram={
            "sentence": subject + " make progress.", "translation": "他们取得了进步。",
            "rows": [[["subject", subject, "他们", "主语"], ["verb", "make progress", "取得了进步", "谓语"]]],
            "edges": [["subject", "verb", "backbone", "主谓"]],
        }) for title, subject in (("One", "They"), ("Two", "We"))]
        notes.insert(1, dict(title="Reminder", body="Time frame"))
        request = json.dumps(dict(stage="review", notes=notes))
        with patch.object(cli.sys, "stdin", StringIO(request)), patch.object(cli, "deliver", return_value={}) as show:
            result = cli.run(Namespace(action="update", revision=first["revision"], synthetic=True, update_only=True))
        state = self.current()
        show.assert_called_once_with(self.root, self.key, state, False)
        self.assertEqual(result["saved"], cli.metadata(state))
        self.assertEqual(result["saved"]["revision"], first["revision"] + 1)
        self.assertEqual(result["figures"], [dict(sentence=i, figure=state["notes"][i-1]["figure"]) for i in (1, 3)])
        for item in result["figures"]:
            figure = self.root / "figures" / (item["figure"] + ".html")
            self.assertEqual(file_sha256(figure), item["figure"])
            self.assertIn(notes[item["sentence"]-1]["diagram"]["sentence"], figure.read_text())


class DisplayTests(LessonFixture):
    def setUp(self):
        super().setUp()
        # Standby is the single-page mode. Active courses and short writing
        # now both have an independently verified reference page.
        self.state = self.enter({})
        self.layout = dict(entity_key=self.key, target_display_id=9, draft_display_id=8)
        self.receipt = dict(status="presented", errors=[], entity_key=self.key, observed_revision=self.state["revision"],
                            checks=dict(rendered="pass", placed="pass"), display_id=9, on_screen=True)
        self.enterContext(patch.object(cli, "display_home", return_value=self.root))
        self.enterContext(patch.object(cli, "ensure", return_value={}))
        self.enterContext(patch.object(cli, "register"))
        self.enterContext(patch.object(cli, "manifest", return_value={"html_argv": ["fixture"]}))
        self.owner = self.enterContext(patch.object(cli, "call_owner", return_value=self.layout))
        self.host = self.enterContext(patch.object(cli.subprocess, "run"))
        self.read = self.enterContext(patch.object(cli, "read_http", side_effect=self.revision))

    def show(self):
        return cli.deliver(self.root, self.key, self.state, True)

    def owner_actions(self):
        return [c.args[0] for c in self.owner.call_args_list]

    def test_screen_and_revision_require_positive_proof(self):
        for change in (dict(display_id=11), dict(on_screen=False), dict(observed_revision=2),
                       dict(observed_revision=True), dict(checks=dict(rendered="fail", placed="pass")),
                       dict(checks=dict(rendered="pass", placed="not_checked")),
                       dict(access_epoch="other"), dict(attempt_id="other"), dict(entity_key="other"),
                       dict(source_version="other"), dict(content_hash="other"), dict(window={}),
                       dict(requested_revision=2), dict(subject="other"),
                       dict(checks=dict(rendered="pass", placed="pass", served="fail"))):
            with self.subTest(change=change):
                self.host.return_value = self.reply({**self.receipt, **change})
                report = self.show()
                self.assertEqual((report["status"], report["saved_revision"]), ("pending", self.state["revision"]))
                self.assertEqual(self.current(), self.state)
        self.assertNotIn("enter", self.owner_actions())
        self.host.return_value = self.reply(self.receipt)
        self.assertEqual(self.show()["status"], "presented")

    def test_no_takeover_and_one_verified_recovery(self):
        for conflict in (dict(entity_key="other"), dict(occupied_by="other"), dict(owner_entity_key="other"),
                         dict(target_display_id=None)):
            with self.subTest(conflict=conflict):
                self.owner.return_value = {**self.layout, **conflict}
                self.assertEqual(self.show()["status"], "pending")
        self.host.assert_not_called()
        self.assertNotIn("enter", self.owner_actions())
        self.owner.reset_mock()
        self.owner.return_value = self.layout
        gone = self.reply(dict(errors=["tab_gone"]))
        self.host.side_effect = [gone, self.reply(self.receipt)]
        self.assertEqual(self.show()["status"], "presented")
        self.assertEqual(self.owner_actions().count("enter"), 1)
        self.assertEqual(self.owner_actions()[:3], ["status", "status", "enter"])
        self.assertEqual(self.host.call_count, 2)
        self.assertEqual(self.current(), self.state)

    def test_missing_tab_for_another_lesson_never_reenters(self):
        self.host.return_value = self.reply(dict(errors=["tab_gone"], entity_key="another"))
        self.assertEqual(self.show()["status"], "pending")
        self.assertNotIn("enter", self.owner_actions())
        self.assertEqual(self.host.call_count, 1)
        self.assertEqual(self.current(), self.state)

    def test_recovery_stops_when_target_or_version_changes(self):
        self.host.return_value = self.reply(dict(errors=["tab_gone"]))
        self.owner.side_effect = [self.layout, dict(self.layout, target_display_id=17)]
        self.assertEqual(self.show()["status"], "pending")
        self.assertNotIn("enter", self.owner_actions())
        self.assertEqual(self.host.call_count, 1)
        self.owner.side_effect = None
        meta = cli.metadata(self.state)
        self.read.side_effect = [meta, dict(meta, access_epoch="new-epoch")]
        self.assertEqual(self.show()["status"], "pending")
        self.assertNotIn("enter", self.owner_actions())
        self.assertEqual(self.host.call_count, 2)
        self.assertEqual(self.current(), self.state)

    def test_served_binding_rechecked_after_placement(self):
        self.host.return_value = self.reply(self.receipt)
        meta = cli.metadata(self.state)
        self.read.side_effect = [meta, dict(meta, revision=2)]
        self.assertEqual(self.show()["status"], "pending")
        self.assertNotIn("enter", self.owner_actions())
        self.assertEqual(self.current(), self.state)

    def test_unconfirmed_open_keeps_the_saved_lesson_even_if_the_link_is_unavailable(self):
        self.state = self.enter(self.request)
        self.owner.return_value = {"layout": self.layout, "occupied_by": "other"}
        with patch.object(cli, "chat_link", side_effect=ValidationError("no link")), \
                patch.object(cli.sys, "stdin", StringIO(json.dumps(self.request))):
            result = cli.run(Namespace(action="open", synthetic=True, revision=None, video_id=None,
                                       chat_id=None, chat_title=None))
        self.assertEqual(result["saved"], cli.metadata(self.state))
        self.assertEqual(result["display"]["status"], "pending")
        self.assertNotIn("enter", self.owner_actions())
        self.host.assert_not_called()
        self.assertEqual(self.current(), self.state)

    def test_active_course_checks_both_pages_and_rejects_layout_change_between_them(self):
        self.state = self.enter(self.request)
        main = dict(self.receipt, observed_revision=self.state["revision"])
        draft = dict(main, entity_key=self.key + "-DRAFT", display_id=8)
        self.host.side_effect = [self.reply(draft), self.reply(main)]
        self.assertEqual(self.show()["status"], "presented")
        self.host.reset_mock()
        self.owner.side_effect = [self.layout, dict(self.layout, draft_display_id=98)]
        self.host.side_effect = [self.reply(draft)]
        self.assertEqual(self.show()["status"], "pending")
        self.assertEqual(self.host.call_count, 1)
        self.assertNotIn("enter", self.owner_actions())

    def test_micro_both_pages_or_pending_and_quiet_is_passive(self):
        self.state = self.enter(self.request)
        self.state = ws.commit(ws.folder(self.root, self.key),
                               dict(self.state, revision=self.state["revision"]+1, micro={"drafts": [], "task": {"mode": "training"}}))
        main = dict(self.receipt, observed_revision=self.state["revision"])
        draft = dict(main, entity_key=self.key + "-DRAFT", display_id=8)
        self.host.side_effect = [self.reply(draft), self.reply(main)]
        result = self.show()
        self.assertEqual(result["draft_reference"]["entity_key"], self.key + "-DRAFT")
        for page in (result, result["draft_reference"]):
            self.assertEqual(page["status"], "presented")
            self.assertEqual(page["content_hash"], object_sha256(self.state))
            self.assertEqual(page["attempt_id"], self.state["attempt_id"])
        self.host.side_effect = [self.reply(dict(draft, on_screen=False)), self.reply(main)]
        self.assertEqual(self.show()["status"], "pending")
        self.owner.reset_mock()
        self.host.reset_mock()
        with patch.object(cli, "present", return_value={}) as quiet:
            cli.deliver(self.root, self.key, self.state, False)
        self.assertEqual(quiet.call_args.kwargs["mode"], "update_only")
        self.owner.assert_not_called()
        self.host.assert_not_called()

    def test_existing_short_writing_cli_opens_each_bound_page_once(self):
        from english_pipeline import article_present, writing_practice_cli as micro
        session = "synthetic-micro-reader"
        key = "WRITING-" + object_sha256(session)[:24]
        self.owner.return_value = dict(self.layout, entity_key=key)
        main = dict(self.receipt, entity_key=key)
        draft = dict(main, entity_key=key + "-DRAFT", display_id=8)
        self.host.side_effect = [self.reply(draft), self.reply(main)]
        self.enterContext(patch.dict("os.environ", KAOYAN_ENGLISH_MICRO_WRITING="on"))
        self.enterContext(patch.object(micro, "REPO_ROOT", self.repo))
        self.enterContext(patch.object(micro, "RUNTIME", self.root))
        self.enterContext(patch.object(cli, "RUNTIME", self.root))
        self.enterContext(patch.object(article_service, "ensure", return_value={}))
        self.enterContext(patch.object(article_service, "read_http", side_effect=self.revision))
        self.enterContext(patch.object(article_present, "display_home", return_value=self.root))
        self.enterContext(patch.object(article_present, "manifest", return_value={}))
        self.enterContext(patch.object(article_present, "register"))
        prompt = "Write to a group about a visit."
        task = dict(task_id="SYN-visit", task_version="1", rubric_version="1", context_id="visit",
                    task_type="genre", task_genre="letter", target_skill_id="writing_skill:reader_action",
                    target_description="Request a reply.", prompt=prompt, context_basis="A visit.",
                    opportunity="applicable", opportunity_reason="A reply is needed.", mode="open",
                    task_relation="new_context", observed_scope_complete=True,
                    surfaces={k: dict(text=prompt if k == "prompt" else "", cue="none", support="none")
                              for k in ("prompt", "sidebar", "adjacent")})
        result = StringIO()
        with patch.object(cli.sys, "stdin", StringIO(json.dumps({"task": task}))), redirect_stdout(result):
            self.assertEqual(micro.main(["start", "--session", session]), 0, result.getvalue())
        payload = json.loads(result.getvalue())
        self.assertEqual(payload["presentation_status"], "presented")
        self.assertEqual(payload["draft_reference"], payload["display"]["draft_reference"])
        self.assertEqual([json.loads(c.kwargs["input"])["entity_key"] for c in self.host.call_args_list],
                         [key + "-DRAFT", key])
        self.assertEqual(self.owner_actions().count("enter"), 1)
        self.assertEqual(ws.current(self.root, key)["micro"]["drafts"], [])


class InstalledOwnerContractTests(LessonFixture):
    """Synthetic study-display/v1 lease and flat HTML receipts, without a viewer or network."""

    def setUp(self):
        super().setUp()
        self.state = self.enter({})
        self.url = "http://127.0.0.1:1/english/a/" + self.key
        self.active = dict(state="active", entity_key=self.key, url=self.url, pid=17,
                           page_id=41, window_id=42, native_id=43,
                           targets=dict(reference="portrait", video="reading", chat="internal"),
                           placements={"reference": dict(status="verified", screen="portrait", native_id=43)})
        self.layout = self.active
        self.calls = []
        self.overrides = {}
        self.enterContext(patch.object(cli, "display_home", return_value=self.root))
        self.enterContext(patch.object(cli, "ensure", return_value={}))
        self.enterContext(patch.object(cli, "register"))
        self.enterContext(patch.object(cli, "manifest", return_value={"writing_argv": ["layout-fixture"],
                                                                    "html_argv": ["html-fixture"]}))
        self.enterContext(patch.object(cli, "read_http", side_effect=self.revision))
        self.enterContext(patch.object(cli.subprocess, "run", side_effect=self.host))

    def host(self, argv, **options):
        request = json.loads(options["input"])
        if argv[0] == "layout-fixture":
            self.assertEqual(request["entity_key"], self.key)
            self.calls.append(argv[1])
            if argv[1] == "enter":
                self.layout = self.active
            return self.reply(self.layout)
        self.assertEqual(argv, ["html-fixture"])
        self.assertEqual(request["subject"], "english")
        key = request["entity_key"]
        self.assertIn(key, (self.key, self.key + "-DRAFT"))
        self.calls.append(key)
        draft = key.endswith("-DRAFT")
        revision = self.state["revision"]
        # browser_checks emits proof at the top level and omits its internal active/rendered flags.
        receipt = dict(protocol="study-display/v1", status="presented", subject="english",
                       entity_key=key, operation_id="html-synthetic", errors=[],
                       canonical_url=self.url + ("-DRAFT" if draft else ""),
                       requested_revision=revision, observed_revision=revision, browser_revision=revision,
                       checks=dict(saved="pass", served="pass", rendered="pass", placed="pass"),
                       display_id="reading" if draft else "portrait", on_screen=True, visible_points=4,
                       page_id=71 if draft else 41, window_id=72 if draft else 42, native_id=73 if draft else 43)
        receipt.update(self.overrides.get(key, {}))
        return self.reply(receipt, int(bool(receipt["errors"])))

    def show(self):
        return cli.deliver(self.root, self.key, self.state, True)

    def pair(self):
        active = self.enter(self.request)
        self.state = ws.commit(ws.folder(self.root, self.key), dict(
            active, revision=active["revision"] + 1, micro={"drafts": [], "task": {"mode": "training"}}))

    def test_active_lease_routes_lesson_to_reference_and_draft_to_reading(self):
        self.assertEqual(self.show()["status"], "presented")
        self.assertEqual(self.calls, ["status", self.key, "status"])
        self.pair()
        self.calls.clear()
        report = self.show()
        self.assertEqual(report["status"], "presented")
        self.assertEqual(report["display_id"], "portrait")
        self.assertEqual(report["draft_reference"]["display_id"], "reading")
        self.assertEqual(report["draft_reference"]["content_hash"], report["content_hash"])
        self.assertEqual(self.calls, ["status", self.key + "-DRAFT", "status", self.key, "status"])

    def test_installed_owner_covers_ordinary_course_pair_and_separate_review_tabs(self):
        self.state = self.enter(self.request)
        self.assertEqual(self.show()["status"], "presented")
        self.assertEqual(self.calls, ["status", self.key + "-DRAFT", "status", self.key, "status"])
        self.calls.clear()
        # Review tabs have their own verified identities. They are not the
        # registered course tab and do not carry its page_id or canonical_url.
        self.key = self.key.removeprefix("SYN-")
        self.layout = dict(self.active, entity_key=self.key, url=self.url.replace("SYN-", ""))
        self.state = dict(self.state, entity_key=self.key, stage="review", notes=[{"title":"One"}])
        pair = dict(status="presented", paired_verified=True, overview={"page_id":100}, detail={"page_id":101})
        with patch.object(ws, "current", return_value=self.state), \
             patch.object(cli, "read_http", return_value=cli.metadata(self.state)), \
             patch.object(cli, "_review_pair", return_value=pair) as verify_pair:
            self.assertEqual(self.show(), pair)
            verify_pair.assert_called_once()
        self.assertEqual(self.calls, ["status", "status"])

    def test_missing_or_inactive_ownership_cannot_present_or_retry(self):
        for lease in ({"status": "inactive"}, {}, dict(self.active, entity_key=None),
                      dict(self.active, entity_key="other"), dict(self.active, state="exiting"),
                      dict(self.active, page_id=None), dict(self.active, window_id=None),
                      dict(self.active, targets={"video": "reading"}), dict(self.active, placements=["wrong"]),
                      dict(self.active, placements={"reference": {"status": "manual"}})):
            with self.subTest(lease=lease):
                self.calls.clear()
                self.layout = lease
                self.assertEqual(self.show()["status"], "pending")
                self.assertEqual(self.calls, ["status"])
        self.layout = {"status": "inactive"}
        self.calls.clear()
        self.assertEqual(cli.enter_layout(self.key)["entity_key"], self.key)
        self.assertEqual(self.calls, ["status", "enter"])

    def test_wrong_browser_or_placement_proof_stays_pending_without_reopening(self):
        for change in (dict(display_id="reading"), dict(browser_revision=999), dict(visible_points=2),
                       dict(on_screen=False), dict(window_id=1), dict(page_id=2), dict(native_id=3),
                       dict(canonical_url=self.url + "-DRAFT")):
            with self.subTest(change=change):
                self.calls.clear()
                self.overrides[self.key] = change
                self.assertEqual(self.show()["status"], "pending")
                self.assertNotIn("enter", self.calls)
                self.assertEqual(self.current(), self.state)

    def test_unconfirmed_draft_does_not_reopen_the_lease(self):
        self.pair()
        for change in (dict(display_id="portrait"), dict(status="unavailable", errors=["tab_gone"])):
            with self.subTest(change=change):
                self.calls.clear()
                self.overrides[self.key + "-DRAFT"] = change
                self.assertEqual(self.show()["status"], "pending")
                self.assertNotIn("enter", self.calls)
                self.assertEqual(self.calls.count(self.key), 1)
                self.assertEqual(self.current(), self.state)
        self.layout = dict(self.active, targets={"reference":"portrait", "video":None, "chat":"internal"})
        self.calls.clear()
        self.assertEqual(self.show()["status"], "pending")
        self.assertEqual(self.calls, ["status"])


class DirectionTests(LessonFixture):
    def test_direction_receipts_deduplicate_only_identical_event_observations(self):
        asset = dict(lemma="make progress", sense="advance", collocation="make progress", function="verb",
                     register="neutral", asset_id="RW-a", edition="test", source_id="S1", source_sha256="a"*64,
                     pdf_page=1, source_quote="Word", lines=[1],
                     readings=[dict(source_id="S", unit_id="U", sentence="Private")])
        other = dict(asset, sense="another sense", asset_id="RW-b")
        atomic_write_json(self.repo / ws.COURSE / "shared-language-assets.json", {"assets": [asset, other]})
        row = dict(event_id="E1", outcome="correct", hint_dependence="hint", phase="revision", matched=True,
                   task_profile="p")
        directions = dict(reading_recognition=[row, row], writing_production=[dict(row, event_id="E2")],
                          paraphrase_or_summary=[dict(row, event_id="E3")])
        path = self.repo / "intake/writing-view/current.json"
        atomic_write_json(path, {"directions": {"RW-a": directions, "RW-b": directions}})
        args = Namespace(action="links", asset_id=None, source_id="S", unit="U")
        a, b = cli.run(args)["assets"]
        self.assertNotIn("Private", json.dumps(a))
        self.assertNotIn("scheduled", json.dumps(a))
        self.assertEqual(ws.links(self.repo, asset_id="RW-a")["assets"], [a])
        self.assertEqual(a["directions"]["reading_recognition"], [row])
        receipts = a["direction_receipts"]
        self.assertEqual(receipts["writing_production"]["event_ids"], ["E2"])
        self.assertEqual(receipts["paraphrase_or_summary"]["event_ids"], ["E3"])
        self.assertEqual({r["plan_status"] for r in receipts.values()}, {"unverified"})
        keys = {r["review_key"] for item in (a, b) for r in item["direction_receipts"].values()}
        self.assertEqual(len(keys), 6)
        current = receipts["reading_recognition"]
        slot = {k: current[k] for k in ("review_key", "readback_sha256")}
        old = dict(slot, readback_sha256="f"*64)
        calendar = self.repo / writing_plan.PLAN
        days = [dict(date="2026-12-04", language_reviews=[slot, slot]),
                dict(date="2026-12-05", language_reviews=[old]),
                dict(date="2026-12-07", language_reviews=[slot])]
        atomic_write_json(calendar, {"days": days})
        snapshot = calendar.read_bytes()
        planned, unplanned = cli.run(args)["assets"]
        self.assertEqual(planned["direction_receipts"]["reading_recognition"]["planned_dates"],
                         ["2026-12-04", "2026-12-07"])
        self.assertEqual(planned["direction_receipts"]["reading_recognition"]["plan_status"], "scheduled")
        self.assertEqual(planned["direction_receipts"]["writing_production"]["plan_status"], "unverified")
        self.assertEqual(unplanned["direction_receipts"]["reading_recognition"]["plan_status"], "unverified")
        self.assertEqual(calendar.read_bytes(), snapshot)
        for day in (dict(date="2026-02-30", language_reviews=[slot]),
                    dict(date="2026-12-04", language_reviews=[slot, old])):
            atomic_write_json(calendar, {"days": [day]})
            with self.assertRaises(ValidationError):
                cli.run(args)
        atomic_write_json(calendar, {"days": [days[1]]})
        changed = cli.run(args)["assets"][0]["direction_receipts"]
        self.assertEqual(changed["reading_recognition"]["plan_status"], "unverified")
        self.assertNotIn("planned_dates", changed["reading_recognition"])
        directions["reading_recognition"][1] = dict(row, outcome="incorrect")
        atomic_write_json(path, {"directions": {"RW-a": directions}})
        with self.assertRaises(ValidationError):
            cli.run(args)
        atomic_write_json(path, {"directions": {}})
        empty = cli.run(args)["assets"][0]["direction_receipts"]
        self.assertEqual(empty["reading_recognition"]["event_ids"], [])
        self.assertEqual(empty["writing_production"]["plan_status"], "unverified")
