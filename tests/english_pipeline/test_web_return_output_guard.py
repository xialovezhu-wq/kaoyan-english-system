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
