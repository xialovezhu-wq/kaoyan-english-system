"""Synthetic properties for teaching exports, linked captures and their study dates."""
from datetime import datetime, timedelta, timezone
from itertools import permutations, product
import json
from pathlib import Path
import tempfile
import unittest

from english_pipeline import current_unit
from english_pipeline.errors import IdempotencyConflict, ValidationError
from english_pipeline.packages import create_conversation_package
from english_pipeline.personal_summary import INDEX, SCHEMA, key_hash
from english_pipeline.publication import build_source_descriptors
from english_pipeline.util import canonical_bytes, file_sha256, object_sha256
from english_pipeline.web_review import web_reference_files


class PublicationProperties(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve()
        self.state = self.repo / "intake"
        self.article = self.repo / "articles/fixture.md"
        self.article.parent.mkdir()
        self.article.write_text("Synthetic source.\n", encoding="utf-8")

    def test_snapshot_keeps_sources_and_excludes_nested_local_memory(self):
        roots = ("intake/personal-summary", "intake/memory", "wiki/memory")
        members = ("note.md", "objects/current.json", "old/versions/previous.txt")
        for root, name in product(roots, members):
            path = self.repo / root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("LOCAL_ONLY")
        proposal = self.state / "sentence-support/proposals/fixture.json"
        proposal.parent.mkdir(parents=True)
        proposal.write_text("{}")
        for pending in (False, True):
            with self.subTest(include_pending=pending):
                manifest = build_source_descriptors(self.repo, include_pending=pending)
                paths = {entry["relative_path"] for entry in manifest["files"]}
                self.assertEqual(paths, {"articles/fixture.md", "intake/sentence-support/proposals/fixture.json"})
                for entry in manifest["files"]:
                    self.assertNotIn(b"LOCAL_ONLY", Path(entry["source_path"]).read_bytes())

    def _legacy_notes(self, *, tied=False, reverse=False, extra=False):
        # Simulate old summaries, including answer-bearing text incorrectly labelled answer_free.
        directory = self.state / "personal-summary"
        (directory / "objects").mkdir(parents=True, exist_ok=True)
        routes = {}
        cases = [("visible", "answer_free", "Public cue"), ("private", "protected", "HIDDEN-note")]
        if extra:
            cases.append(("added", "protected", "HIDDEN-later"))
        cases.extend((letter.lower(), "answer_free", f"HIDDEN-{letter} Correct answer: {letter}.")
                     for letter in "ABCD")
        for label, visibility, hint in cases:
            key, alias = f"syntax:{label}", f"syntax:alias-{label}"
            episodes = []
            for number in ((2, 1) if reverse else (1, 2)):
                episodes.append({
                    "episode_id": f"{label}-{number}", "source_id": "SYN-ARTICLE", "unit_id": "S01",
                    "study_date": "2026-09-01" if tied else f"2026-09-0{number}",
                    "first_attempt": "OLD-OBSERVATION" if number == 1 else "Current observation",
                    "correction": "Read the noun.", "later_observation": "Unobserved",
                    "hint_dependence": "explanation",
                    "evidence": [{"path": "articles/fixture.md", "locator": "lines/1-1",
                                  "sha256": file_sha256(self.article)}],
                })
            record = {"schema_version": SCHEMA, "key": key, "aliases": [alias], "visibility": visibility,
                      "teaching_hint": hint, "episodes": episodes}
            digest = object_sha256(record)
            (directory / "objects" / (digest + ".json")).write_bytes(canonical_bytes(record))
            for route in (key, alias):
                routes[key_hash(route)] = {"key": key, "sha256": digest}
        (directory / "current.json").write_bytes(canonical_bytes({"schema_version": INDEX, "routes": routes}))

    def _web_objects(self):
        exported = web_reference_files(self.repo, self.state)
        prefix = "context/personal-summary/"
        index = json.loads(exported[prefix + "current.json"])
        records = [json.loads(data) for path, data in exported.items() if path.startswith(prefix + "objects/")]
        for payload in exported.values():
            self.assertNotIn(b"HIDDEN-", payload)
            self.assertNotIn(b"OLD-OBSERVATION", payload)
        return index["routes"], records

    def test_unindexed_web_context_never_falls_back_to_raw_summaries(self):
        self._legacy_notes()
        self.assertEqual(self._web_objects(), ({}, []))

    def test_current_web_and_snapshot_share_only_the_latest_safe_note(self):
        from english_pipeline.memory_store import build_memory_projection

        self._legacy_notes()
        build_memory_projection(self.repo, self.state)
        routes, records = self._web_objects()
        self.assertEqual(set(routes), {key_hash("syntax:visible"), key_hash("syntax:alias-visible")})
        note, = records
        self.assertEqual(note["key"], "syntax:visible")
        self.assertEqual(note["teaching_hint"], "Public cue")
        self.assertEqual([ep["episode_id"] for ep in note["episodes"]], ["visible-2"])
        self.assertNotIn("evidence", note["episodes"][0])
        self.assertEqual({p["sha256"] for p in routes.values()}, {object_sha256(note)})
        snapshot = build_source_descriptors(self.repo)
        shared = []
        for entry in snapshot["files"]:
            if entry["relative_path"] == "articles/fixture.md":
                continue
            self.assertEqual(entry["visibility"], "answer_free")
            data = Path(entry["source_path"]).read_bytes()
            self.assertNotIn(b"HIDDEN-", data)
            self.assertNotIn(b"OLD-OBSERVATION", data)
            shared.extend(json.loads(data).get("records", []))
        self.assertEqual(shared, [note])

    def test_replaced_summary_cannot_reuse_the_previous_teaching_projection(self):
        from english_pipeline.memory_store import build_memory_projection

        self._legacy_notes()
        build_memory_projection(self.repo, self.state)
        self.assertEqual(len(self._web_objects()[1]), 1)
        # Keep the original safe object's digest intact. Only the index is now stale.
        self._legacy_notes(extra=True)
        self.assertEqual(self._web_objects(), ({}, []))
        with self.assertRaises(ValidationError):
            build_source_descriptors(self.repo)

    def test_tied_observations_cannot_elect_a_winner_by_insertion_order(self):
        from english_pipeline.memory_store import build_memory_projection

        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                self._legacy_notes(tied=True, reverse=reverse)
                build_memory_projection(self.repo, self.state)
                self.assertEqual(self._web_objects(), ({}, []))

    def _source(self, parents):
        args = current_unit.parser().parse_args([
            "--repo-root", str(self.repo), "--unit-id", "S01", "--source-kind", "user_provided",
            "--answer-exposure", "answer_free", "--source-text", "A synthetic sentence.",
            *[v for pid in parents for v in ("--supplement-of", pid)],
        ])
        return current_unit.source_for(args)

    def _capture(self, key, messages, *, parents=(), day="2026-01-01", writing=False):
        source = self._source(parents)
        if writing:
            source["writing_session"] = {"host": "codex", "session_id": "synthetic-session"}
        return create_conversation_package(self.state, {
            "capture_mode": "independent_unit", "thread_ref": "synthetic-thread",
            "idempotency_key": key, "segment_key": key,
            "occurred_at": "2026-01-01T00:05:00+08:00", "study_date": day,
            "source": source, "conversation": messages,
        })

    def test_links_preserve_every_prior_confirmation_and_reject_unknown_parents(self):
        originals = {}
        digests = {}
        for label in ("alpha", "beta"):
            root, receipt = self._capture(label, [{"role": "user", "content": f"I choose {label}."}])
            originals.update({path: path.read_bytes() for path in root.iterdir() if path.is_file()})
            digests[receipt["package_id"]] = receipt["package_sha256"]
        missing = "EN-PKG-20260101-0000000000000000"
        self.assertNotIn(missing, digests)
        for index, order in enumerate(permutations(digests)):
            with self.subTest(order=order):
                child, _ = self._capture(f"follow-{index}", [{"role": "user", "content": "Add a note."}],
                                         parents=order)
                source = json.loads((child / "source.json").read_bytes())["identity"]
                self.assertEqual(source["prior_package_ids"], list(order))
                self.assertEqual(source.get("prior_package_sha256s"), digests)
        for index in range(3):
            parents = list(digests)
            parents.insert(index, missing)
            with self.subTest(missing_at=index), self.assertRaises(ValidationError):
                self._source(parents)
        for path, original in originals.items():
            self.assertEqual(path.read_bytes(), original)

    def test_changed_retry_cannot_replace_the_original_or_its_supplement(self):
        parents, sealed = [], []
        for key in ("original", "extra"):
            messages = [{"role": "user", "content": f"I confirm {key}."}]
            root, receipt = self._capture(key, messages, parents=parents)
            sealed.append((key, messages, list(parents), root, (root / "conversation.json").read_bytes()))
            parents.append(receipt["package_id"])
        for key, messages, parents, root, original in sealed:
            with self.subTest(unit=key):
                with self.assertRaises(IdempotencyConflict):
                    self._capture(key, [{"role": "user", "content": "Changed."}], parents=parents)
                replay_root, replay = self._capture(key, messages, parents=parents)
                self.assertEqual((replay_root, replay["status"]), (root, "idempotent_noop"))
                self.assertEqual((root / "conversation.json").read_bytes(), original)
        self.assertEqual(len(list(self.state.glob("packages/*/*"))), 2)

    def test_a_supplement_requires_its_own_confirmation_to_change_a_choice(self):
        from english_pipeline import writing_habits as habits

        parents, choices = [], []
        for minute, expression in enumerate(("by email", "by phone")):
            message = {"role": "user", "message_id": f"m{minute}", "content": f"I choose {expression}.",
                       "created_at": f"2026-01-01T00:0{minute}:00+08:00"}
            root, receipt = self._capture(f"choice-{minute}", [message], parents=parents, writing=True)
            raw = {"kind": "phrase", "slot": "reply method", "expression": expression, "usage": "Reply",
                   "confirmation": {"message_id": message["message_id"], "quote": message["content"]}}
            if parents:
                original = choices[0]["confirmation"]
                with self.assertRaises(ValidationError):
                    habits.from_package(self.repo, self.state, root,
                                        {**raw, "confirmation": original, "expression": "by email"})
                self.assertEqual(habits.read_summary(self.repo, self.state)["items"][0]["expression"], "by email")
            choice = habits.from_package(self.repo, self.state, root, raw)
            habits.publish(self.repo, self.state, [choice], receipt["receipt_id"])
            choices.append(choice)
            parents.append(receipt["package_id"])
        events = habits.state_events(self.state)
        self.assertEqual(len(events), 2)
        for expected, pid in zip(choices, parents, strict=True):
            self.assertEqual(events[expected["event_id"]]["choice"]["confirmation"]["package_id"], pid)
        self.assertEqual(habits.read_summary(self.repo, self.state)["items"][0]["expression"], "by phone")

    def test_prior_day_requires_the_earliest_bound_message_in_shanghai(self):
        boundary = datetime(2025, 12, 31, 16, tzinfo=timezone.utc)
        # Explicit calendar oracle. Zero is already Jan 1 in Shanghai.
        patterns = [((-1, 0), True), ((0, -1), True), ((0, 1), False), ((-86401, -1), False)]
        cases = []
        for offset, (seconds, eligible) in product((-8, 0, 8, 14), patterns):
            zone = timezone(timedelta(hours=offset))
            stamps = [(boundary + timedelta(seconds=n)).astimezone(zone).isoformat() for n in seconds]
            cases.append((stamps, eligible))
        cases.extend([([None], False), (["2025-12-31T23:59:59"], False)])
        self.assertEqual(len(cases), 18)
        for index, (stamps, eligible) in enumerate(cases):
            with self.subTest(stamps=stamps):
                messages = [{"role": "user", "content": "Synthetic observation.", "created_at": stamp}
                            for stamp in stamps]
                key = f"midnight-{index}"
                before = set(self.state.glob("packages/*/*"))
                try:
                    root, receipt = self._capture(key, messages, day="2025-12-31")
                except ValidationError:
                    self.assertFalse(eligible, "a dated original was incorrectly rejected")
                    self.assertEqual(set(self.state.glob("packages/*/*")), before)
                else:
                    self.assertTrue(eligible, "an unsubstantiated earlier study day was accepted")
                    self.assertEqual(receipt["study_date"], "2025-12-31")
                    stored = json.loads((root / "conversation.json").read_bytes())["messages"]
                    self.assertEqual([m["created_at"] for m in stored], stamps)
