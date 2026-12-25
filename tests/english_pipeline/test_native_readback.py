"""Native closeout must verify each teaching view against the current files."""
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from english_pipeline import memory_query, publication
from english_pipeline.errors import ValidationError
from english_pipeline.memory_store import build_memory_projection
from english_pipeline.personal_summary import key_hash
from english_pipeline.util import atomic_write_json, object_sha256
from tests.english_pipeline import test_memory_store


class NativeReadbackTests(test_memory_store.MemoryFixture):
    def setUp(self):
        super().setUp()
        self.keys = ["word:alpha", "word:beta", "word:gamma", "word:hidden"]
        for key in self.keys:
            self.raw_publish({**self.record, "key": key, "aliases": [],
                              "visibility": "protected" if key == "word:hidden" else "answer_free"})
        build_memory_projection(self.repo, self.state)
        self.version = object_sha256(publication.formal_versions(self.repo))
        self.index = self.state / "personal-summary/current.json"

    def read(self, keys, *, state=None):
        return publication.verify_native_readback(
            self.repo, self.state if state is None else state, self.version, {"status": "ready", "affected_keys": keys}
        )

    def test_distinct_keys_reuse_parsing_only_within_this_readback(self):
        cache = memory_query._PageJsonCache
        with patch.object(cache, "_parse", autospec=True, side_effect=cache._parse) as parse:
            self.read([self.keys[0], self.keys[1], self.keys[0]])
            self.assertEqual(parse.call_count, 0)
            self.read(self.keys[:3])
            self.assertEqual(parse.call_count, 1)
            first = self.read(list(reversed(self.keys)))
            self.assertEqual(list(first["points"]), self.keys)
            self.assertEqual(first["points"]["word:hidden"]["teaching_visibility"], "withheld")
            self.assertEqual(first, self.read(self.keys))
            self.assertEqual(parse.call_count, 3)

    def test_index_error_precedes_malformed_key(self):
        self.index.write_text("{", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            self.read([{}])

    def test_same_length_index_change_between_points_is_not_reused(self):
        original = self.index.read_text(encoding="utf-8")
        digest = json.loads(original)["routes"][key_hash("word:beta")]["sha256"]
        changed = original.replace(digest, "0" * len(digest))
        self.assertNotEqual(original, changed)
        self.assertEqual(len(original), len(changed))
        real_open = Path.open
        index = self.index.resolve()
        direct = self.state.resolve()
        alias = direct / ".." / direct.name
        self.assertNotEqual(direct, alias)
        self.assertTrue(direct.samefile(alias))
        for state in (direct, alias):
            with self.subTest(state=state):
                versions = iter([original, original, changed])
                supplied = []

                def open_input(path, mode="r", *args, **kwargs):
                    # The initial read uses the caller's spelling. Point lookups resolve it.
                    if mode == "r" and path.name == index.name and path.resolve() == index:
                        value = next(versions)
                        supplied.append(value == changed)
                        return io.StringIO(value)
                    return real_open(path, mode, *args, **kwargs)

                with patch.object(Path, "open", open_input):
                    with self.assertRaisesRegex(ValidationError, "native teaching summary not available:word:beta"):
                        self.read(self.keys, state=state)
                self.assertEqual(supplied, [False, False, True])

    def test_claim_expiration_still_checked_for_each_point(self):
        claims = {key: {"claim_id": key, "point_key": key, "status": "confirmed",
                        "content": "An observed distinction.", "evidence_episode_ids": ["E-OLD"],
                        "valid_to": "2035-01-01"} for key in self.keys[:3]}
        atomic_write_json(self.state / "memory/claims.json", {"claims": claims})

        class Clock(datetime):
            years = iter([2034, 2036, 2036])

            @classmethod
            def now(cls, tz=None):
                return datetime(next(cls.years), 1, 1, tzinfo=timezone.utc)

        with patch.object(memory_query, "datetime", Clock):
            observed = self.read(self.keys)
        Clock.years = iter([2034, 2036, 2036])
        with patch.object(memory_query, "datetime", Clock):
            for key in self.keys[:3]:
                view = memory_query.query_memory_context(
                    self.repo, self.state, keys=[key], view="teaching", max_bytes=16384
                )
                self.assertEqual(bool(view["matched"][0]["claims"]), key == "word:alpha")
                self.assertEqual(observed["points"][key]["readback_sha256"], object_sha256(view))
