"""ZIP attachment lookup preserves the selected transcript, original bytes and ambiguity."""
import json
from pathlib import Path
import tempfile
import unittest
import warnings
from unittest.mock import patch
from zipfile import ZipFile

from english_pipeline import writing_sources as sources
from english_pipeline.errors import ValidationError


class WritingZipMemberTests(unittest.TestCase):
    session = "00000000-0000-0000-0000-000000000019"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "archive.zip"

    def message(self, key, ids, **meta):
        return dict(id=key, author={"role": "user"}, create_time=1700000000,
                    metadata=dict(attachments=[dict(id=i) for i in ids], **meta),
                    content={"content_type": "text", "parts": ["Sample."]})

    def archive(self, ids, files, *, other_nodes=None):
        mapping = {"last": {"message": self.message("draft", ids), "parent": None}}
        if other_nodes:
            mapping.update(other_nodes)
        data = json.dumps({"id": self.session, "current_node": "last", "mapping": mapping}).encode()
        with ZipFile(self.path, "w") as archive:
            archive.writestr("conversations.json", data)
            for name, content in files:
                archive.writestr(name, content)

    def read(self):
        return sources.external_export(self.path, self.session)

    def bodies(self):
        return [body for _, body, _ in self.read().messages[-1]["original_attachments"]]

    def test_zip_paths_and_original_member_names_survive_repeated_lookup(self):
        ids = ["item", "two2", "dash", "host", "id42", "notes", "item"]
        self.archive(ids, [
            ("inner/item", b"exact"), ("two2.png", b"dot"), ("inner/dash-file", b"dash"),
            ("file-host-picture", b"prefixed"), ("inner/id42/.", b"terminal-dot"),
            ("notes.json", b"standalone"), ("nested/item/", b""), ("not/itemOther", b"irrelevant")])
        self.assertEqual(self.bodies(), [b"exact", b"dot", b"dash", b"prefixed", b"terminal-dot", b"standalone", b"exact"])

    def test_duplicate_entries_and_distinct_paths_stay_ambiguous(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)  # This fixture intentionally writes a duplicate member.
            self.archive(["item", "same", "many", "item"], [
                ("item.png", b"first"), ("item.png", b"second"), ("a/same", b"same"),
                ("b/same", b"same"), ("many", b"exact"), ("file-many-other", b"extra")])
        self.assertEqual(self.bodies(), [None] * 4)

    def test_only_visible_current_branch_contributes_targets(self):
        hidden = self.message("hidden", ["hide"], is_visually_hidden_from_conversation=True)
        analysis = dict(self.message("internal", ["think"]), channel="analysis")
        first = self.message("first", ["seen"])
        last = self.message("last", ["next", "next"])
        last["content"]["parts"].append({"asset_pointer": "file-service://more"})
        last["metadata"]["attachments"][0].update(size=4, mime_type="text/plain")
        last["metadata"]["attachments"][1].update(size=40)
        self.archive([], [(n, n.encode()) for n in ("seen", "hide", "think", "next", "more")], other_nodes={
            "first": dict(message=first, parent=None),
            "hidden": dict(message=hidden, parent="first"), "reasoning": dict(message=analysis, parent="hidden"),
            "inactive": dict(message=self.message("other", ["other"]), parent="first"),
            "last": dict(message=last, parent="reasoning")})
        result = self.read()
        self.assertEqual([m["message_id"] for m in result.messages], ["first", "last"])
        self.assertEqual(set(result.export_nodes), {"first", "last"})
        self.assertEqual(result.messages[0]["original_attachments"][0][1], b"seen")
        self.assertEqual(result.messages[1]["original_attachments"],
                         [(2, b"next", "text/plain"), (3, None, "application/octet-stream"),
                          (4, b"more", "application/octet-stream")])

    def test_invalid_lengths_and_path_characters_cannot_select_a_member(self):
        ids = ["a/bc", "abc", "x" * 161, "word!", "file_name"]
        self.archive(ids, [(value, b"data") for value in ids])
        self.assertEqual(self.bodies(), [None, None, None, None, b"data"])

    def test_work_is_lazy_bounded_and_scoped_to_one_archive(self):
        files = [("a/item", b"one"), ("dir/", b"")]
        count = 1 + len(files)
        size = len("conversations.json") + sum(len(name) for name, _ in files)
        for ids, limit, chars, scans in [
            ([], count, size, 0), (["bad", "a/bc"], count, size, 0), (["item"], count, size, 1),
            (["item"] * 4, count, size, 2), (["item"] * 4, count - 1, size, 4),
            (["item"] * 4, count, size - 1, 4),
        ]:
            with self.subTest(ids=ids, limit=limit, chars=chars):
                self.archive(ids, files)
                with patch.object(sources, "_MAX_CACHED_ZIP_MEMBERS", limit), \
                        patch.object(sources, "_MAX_CACHED_ZIP_NAME_CHARS", chars), \
                        patch.object(sources, "Path", wraps=Path) as constructor:
                    self.assertEqual(self.bodies(), [b"one" if x == "item" else None for x in ids])
                    self.assertEqual(constructor.call_count, scans * 2)
        self.archive(["item"] * 3, [("different/item.png", b"new")])
        self.assertEqual(self.bodies(), [b"new"] * 3)

    def test_corrupt_selected_member_is_not_hidden_by_the_cache(self):
        self.archive(["item", "missing", "more"], [("item", b"ok"), ("more", b"uniqueFixtureBytes")])
        self.path.write_bytes(self.path.read_bytes().replace(b"uniqueFixtureBytes", b"brokenFixtureBytes"))
        with self.assertRaisesRegex(ValidationError, "导出压缩包成员损坏"):
            self.read()
