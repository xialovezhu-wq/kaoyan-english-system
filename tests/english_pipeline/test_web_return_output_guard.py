"""The portable return builder must never open an input as its output."""
import hashlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts import build_english_web_return as builder


class ReturnOutputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.subdir = self.root / "other"
        self.subdir.mkdir()
        binding = {"bundle_id": "EN-BUNDLE-" + "A" * 24, "source_commit": "a" * 40}
        package = {"package_id": "one", "package_sha256": "c" * 64, "source_id": "sample",
                   "study_date": "2026-08-27", "formal_status": "awaiting_review"}
        study = io.BytesIO()
        with zipfile.ZipFile(study, "w") as archive:
            archive.writestr("manifest.json", json.dumps({
                "schema_version": "english_web_bundle_v1", "contract_version": "english-web-review-v1",
                "subject": "english", "bundle_id": binding["bundle_id"], "snapshot": binding,
                "packages": [package], "files": [],
            }))
        self.paths = {}
        self.payloads = {
            "study.zip": study.getvalue(),
            "advice.json": json.dumps(dict(binding, schema_version="english_web_advice_v1", items=[
                dict(package, decision="skip", actions=[], reason="Reviewed")])).encode(),
            "web_conversation.json": b'{"messages":[]}',
        }
        for name, schema, field in (("personal-summary", "english_personal_summary_draft_v1", "records"),
                                    ("vocab-export", "english_vocab_export_draft_v1", "items")):
            data = dict(binding, schema_version=schema, package_ids=["one"],
                        package_coverage=[{"package_id": "one", "status": "no_change", "reason": "Reviewed"}])
            data[field] = []
            self.payloads[name + "-draft.json"] = json.dumps(data).encode()
        for name, content in self.payloads.items():
            path = self.root / name
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444), "wb") as handle:
                handle.write(content)
            self.paths[name] = path
        self.study, self.advice, *self.optional = self.paths.values()

    def capture(self, output):
        # Real reads and ZIP serialization. A regression can only write to memory.
        original = zipfile.ZipFile
        sink = io.BytesIO()
        self.writes = []

        def open_zip(path, mode="r", **kwargs):
            if mode != "r":
                self.writes.append(path)
                path = sink
            return original(path, mode, **kwargs)

        with patch.object(builder.zipfile, "ZipFile", open_zip):
            builder.build(self.study, self.advice, output, *self.optional)
        return sink.getvalue()

    def test_reject_every_input_alias_before_opening_for_write(self):
        for name, path in self.paths.items():
            symlink, hardlink = self.root / ("sym-" + name), self.root / ("hard-" + name)
            symlink.symlink_to(path)
            hardlink.hardlink_to(path)
            for alias in (path, str(path), self.subdir / ".." / name, symlink, hardlink):
                with self.subTest(name=name, alias=repr(alias)):
                    with self.assertRaises(ValueError):
                        self.capture(alias)
                    self.assertEqual(self.writes, [])
                    self.assertEqual(path.read_bytes(), self.payloads[name])

    def test_nearby_and_same_named_distinct_outputs_preserve_the_archive(self):
        separate = self.subdir / self.study.name
        with separate.open("xb") as other:
            other.write(self.payloads[self.study.name])
        independent = self.root / "study.zip.return.zip"
        first = self.capture(independent)
        self.assertEqual(self.writes, [independent])
        self.assertEqual(self.capture(separate), first)
        self.assertEqual(self.writes, [separate])
        with zipfile.ZipFile(io.BytesIO(first)) as result:
            manifest = json.loads(result.read("manifest.json"))
            self.assertEqual(manifest["input_zip_sha256"], hashlib.sha256(self.study.read_bytes()).hexdigest())
            for name, path in self.paths.items():
                if path != self.study:
                    self.assertEqual(result.read(name), self.payloads[name])

    def test_completed_path_and_stream_are_identical_and_keep_the_callers_cursor(self):
        output = self.root / "advice.zip"
        self.assertIs(builder.build(self.study, self.advice, output, *self.optional), output)
        expected = output.read_bytes()
        stream = io.BytesIO()
        self.assertIs(builder.build(self.study, self.advice, stream, *self.optional), stream)
        self.assertFalse(stream.closed)
        self.assertEqual(stream.tell(), len(expected))
        self.assertEqual(stream.getvalue(), expected)
        with (self.root / "named.zip").open("wb") as sink:
            self.assertIs(builder.build(self.study, self.advice, sink, *self.optional), sink)
            self.assertEqual(sink.tell(), len(expected))
        self.assertEqual((self.root / "named.zip").read_bytes(), expected)
        # The early advice-only snapshot has no snapshot_id or enhancement requirement.
        legacy = str(self.root / "legacy.zip")
        self.assertEqual(builder.build(self.study, self.advice, legacy), legacy)
        _, entries = builder.read_archive(legacy)
        self.assertEqual(entries["advice.json"], self.payloads["advice.json"])
        self.assertEqual(set(entries), {"manifest.json", "advice.json"})

    def test_post_close_substitution_cannot_report_success_even_with_a_valid_inventory(self):
        target = self.root / "return.zip"
        builder.build(self.study, self.advice, target, *self.optional)
        original, members = builder.read_archive(target)
        close = zipfile.ZipFile.close
        for name in ("manifest.json", "advice.json", "web_conversation.json",
                     "personal-summary-draft.json", "vocab-export-draft.json", "broken"):
            changed = dict(members)
            if name == "broken":
                substitute = b"not a ZIP"
            else:
                changed[name] += b" "
                if name != "manifest.json":
                    inventory = builder.inventory({k: v for k, v in changed.items() if k != "manifest.json"})
                    changed["manifest.json"] = json.dumps({**original, "files": inventory}).encode()
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w") as replacement:
                    for key, data in changed.items():
                        replacement.writestr(key, data)
                substitute = buffer.getvalue()
                self.assertEqual(builder.read_archive(buffer)[1], changed)

            def swap_finished(archive):
                writing = archive.mode == "w" and archive.fp is not None
                close(archive)
                if writing:
                    target.write_bytes(substitute)

            with self.subTest(member=name), patch.object(zipfile.ZipFile, "close", swap_finished):
                with self.assertRaises(ValueError):
                    builder.build(self.study, self.advice, target, *self.optional)
                self.assertEqual(target.read_bytes(), substitute)

    def test_unverifiable_anonymous_output_is_refused_before_the_first_write(self):
        for member in ("readable", "seekable"):
            with self.subTest(member=member):
                stream = io.BytesIO(b"original")
                with patch.object(stream, member, return_value=False), self.assertRaisesRegex(
                        ValueError, "support readback"):
                    builder.build(self.study, self.advice, stream, *self.optional)
                self.assertEqual(stream.getvalue(), b"original")
                self.assertEqual(stream.tell(), 0)

    def test_failed_stream_readback_preserves_the_post_write_position(self):
        stream = io.BytesIO()
        read = builder.read_archive
        positions = []

        def interrupted(target):
            if target is stream:
                positions.append(stream.tell())
                stream.seek(0)
                raise OSError("Synthetic interrupted read")
            return read(target)

        with patch.object(builder, "read_archive", interrupted), self.assertRaises(ValueError):
            builder.build(self.study, self.advice, stream, *self.optional)
        self.assertEqual(positions, [len(stream.getvalue())])
        self.assertEqual(stream.tell(), positions[0])
        self.assertFalse(stream.closed)
