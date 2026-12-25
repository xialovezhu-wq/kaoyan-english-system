"""The native memory reader must see current claims through equivalent state paths."""
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from english_pipeline.memory_query import query_memory_context
from english_pipeline.memory_store import build_memory_projection
from english_pipeline.personal_summary import SCHEMA, publish_personal_summaries
from english_pipeline.util import canonical_bytes, file_sha256


class ClaimReadProperties(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.repo / "intake"
        source = self.repo / "articles/fixture.md"
        source.parent.mkdir()
        source.write_text("A synthetic observation.\n")
        ref = dict(path="articles/fixture.md", sha256=file_sha256(source), locator="lines/1-1")
        self.keys = [f"word:term{i}" for i in range(8)]
        records = []
        for i, key in enumerate([*self.keys, "word:other", "word:protected"]):
            records.append(dict(
                key=key, aliases=[f"word:alias{i}"], teaching_hint="Check the term.",
                visibility="protected" if key == "word:protected" else "answer_free",
                episodes=[dict(episode_id=f"event-{i}", study_date="2024-02-29",
                               source_id="OTHER" if key == "word:other" else "SELECTED",
                               first_attempt="Initial reading.", correction="Reviewed.",
                               later_observation="Unknown.", evidence=[ref])]))
        publish_personal_summaries(self.repo, self.state, dict(schema_version=SCHEMA, records=records),
                                   bootstrap_existing_formal=True)
        build_memory_projection(self.repo, self.state)
        self.claims = self.state / "memory/claims.json"
        self.claims.write_bytes(self.claim_bytes("old"))
        alias = self.repo / "alias"
        alias.symlink_to(self.state, target_is_directory=True)
        relative = Path(os.path.relpath(self.state)) / "memory" / ".."
        self.paths = {"direct": self.state, "symlink": alias, "relative": relative}

    def claim_bytes(self, version):
        claims = {f"c{i}": dict(claim_id=f"c{i}", point_key=key, status="confirmed",
                                 content=f"{version} claim {i}", evidence_episode_ids=[f"event-{i}"])
                  for i, key in enumerate(self.keys)}
        return canonical_bytes({"claims": claims})

    def check_read(self, state, requested, expected, version="old"):
        # Match the opened file by identity, independently of the caller's path spelling.
        identity = self.claims.stat()
        real_open = io.open
        opens = 0

        def observe(*args, **kwargs):
            nonlocal opens
            handle = real_open(*args, **kwargs)
            if handle.readable() and os.path.samestat(os.fstat(handle.fileno()), identity):
                opens += 1
            return handle

        with patch("io.open", observe), patch("builtins.open", observe):
            result = query_memory_context(self.repo, state, keys=requested, source_id="SELECTED", max_bytes=16384)
        self.assertCountEqual([row["key"] for row in result["matched"]], expected)
        for point in result["matched"]:
            i = self.keys.index(point["key"])
            claim, = point["claims"]
            self.assertEqual((claim["claim_id"], claim["content"], claim["evidence_episode_ids"]),
                             (f"c{i}", f"{version} claim {i}", [f"event-{i}"]))
        self.assertEqual(opens, 1 if expected else 0)
        return result

    def test_eligible_and_withheld_points_across_state_paths(self):
        withheld = ["word:missing", "word:other", "word:protected"]
        for label, state in self.paths.items():
            for count in (1, 3, 8):
                with self.subTest(path=label, eligible=count):
                    self.check_read(state, self.keys[:count], self.keys[:count])
            with self.subTest(path=label, mixed=True):
                self.check_read(state, [*withheld, "word:alias7", self.keys[1], self.keys[7]],
                                [self.keys[1], self.keys[7]])
            with self.subTest(path=label, eligible=0):
                result = self.check_read(state, withheld, [])
                self.assertEqual(result["misses"], ["word:missing"])
                self.assertCountEqual([row["reason"] for row in result["unavailable"]],
                                      ["no_evidence_in_scope", "protected"])

    def test_replacing_claims_between_requests_never_reuses_an_old_answer(self):
        keys = self.keys[:3]
        original = self.check_read(self.paths["symlink"], keys, keys)
        old = self.claims.stat()
        self.claims.write_bytes(self.claim_bytes("new"))
        os.utime(self.claims, ns=(old.st_atime_ns, old.st_mtime_ns))
        current = self.claims.stat()
        self.assertEqual((current.st_ino, current.st_size, current.st_mtime_ns),
                         (old.st_ino, old.st_size, old.st_mtime_ns))
        self.check_read(self.paths["relative"], keys, keys, "new")
        replacement = self.claims.with_suffix(".next")
        replacement.write_bytes(self.claim_bytes("end"))
        replacement.replace(self.claims)
        self.check_read(self.paths["symlink"], keys, keys, "end")
        self.assertCountEqual([point["claims"][0]["content"] for point in original["matched"]],
                              ["old claim 0", "old claim 1", "old claim 2"])
