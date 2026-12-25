"""AUTH03: a message locator must distinguish authorship from source material."""
import io
import unittest
from itertools import product
from pathlib import PurePosixPath
from unittest.mock import patch

from english_pipeline import archive, personal_summary as summary
from english_pipeline.errors import ValidationError
from english_pipeline.util import bytes_sha256, canonical_bytes


SOURCE = "The train arrived early."
OWN = "I read this as a change in timing."
QUOTE = "An editor wrote this."
PID = "EN-PKG-20300101-" + "A" * 16
DIGEST = "1" * 64


def bundle(messages):
    files = {
        "source.json": canonical_bytes({"schema_version": "english_conversation_source_v1",
            "identity": {"source_sentence": SOURCE, "source_id": "example", "unit_id": "S01"}}),
        "conversation.json": canonical_bytes({"messages": messages}),
        "manifest.json": canonical_bytes({"package_id": PID, "package_canonical_sha256": DIGEST,
                                          "files": {"conversation.json": {}, "source.json": {}}}),
    }

    class Member(PurePosixPath):
        def resolve(self, strict=False):
            return self

        def is_file(self):
            return self.name in files

        def open(self, mode="r", encoding="utf-8"):
            if mode == "rb":
                return io.BytesIO(files[self.name])
            if mode == "r":
                return io.StringIO(self.read_text(encoding))
            raise AssertionError("read-only fixture")

        def read_text(self, encoding="utf-8"):
            return files[self.name].decode(encoding)

    return Member("/example/package")


class ArchiveLocatorProperties(unittest.TestCase):
    def test_authored_message_or_content(self):
        examples = ((OWN, True), (SOURCE, False), (SOURCE + "\n" + OWN, True),
                    ("   ", False), (SOURCE + "\n" + SOURCE, False),
                    ("> " + QUOTE + "\ncontinued quotation", False),
                    ("> " + QUOTE + "\n\n" + OWN, True))
        for role, (text, authored), index in product(("user", "assistant"), examples, (0, 1)):
            messages = [{"role": "user", "content": OWN}]
            messages.insert(index, {"role": role, "content": text})
            target = bundle(messages) / "conversation.json"
            for locator in (f"/messages/{index}", f"/messages/{index}/content",
                            f"#/messages/{index}", f"#/messages/{index}/content", f"messages/{index}"):
                with self.subTest(role=role, text=text, locator=locator):
                    self.assertIs(summary._validate_archive_locator(target, locator), role == "user" and authored)

    def test_attempt_in_mixed_message_must_be_authored(self):
        for nl in ("\n", "\r\n"):
            for external, quoted in ((SOURCE, SOURCE), ("> " + QUOTE, QUOTE)):
                for layout in ((external, OWN), (OWN, external)):
                    for role in ("user", "assistant"):
                        text = (nl * 2).join(layout)
                        target = bundle([{"role": role, "content": text}]) / "conversation.json"
                        for attempt in (OWN, quoted, "Absent words"):
                            with self.subTest(role=role, text=text, attempt=attempt):
                                actual = summary._validate_archive_locator(target, "/messages/0/content", attempt=attempt)
                                self.assertIs(actual, role == "user" and attempt == OWN)

    def test_role_metadata_and_invalid_pointers_are_not_answers(self):
        target = bundle([{"role": "user"}, {"role": "user", "content": OWN, "metadata": {"note": OWN}}]) / "conversation.json"
        for locator in ("#", "/messages", "/messages/0", "/messages/1/role", "/messages/1/metadata/note"):
            with self.subTest(locator=locator):
                self.assertIs(summary._validate_archive_locator(target, locator), False)
        for locator in ("", "/messages/0/content", "/messages/2", "/messages/1/~2"):
            with self.subTest(locator=locator), self.assertRaises(ValidationError):
                summary._validate_archive_locator(target, locator)

    def test_first_quote_requires_the_same_receipt_member_unit_author_and_offset(self):
        # Only the package lookup is replaced. The validator reads the fixture
        # manifest, source identity, message bytes and quoted offset itself.
        text = OWN + "\n\n" + SOURCE
        root = bundle([{"role": role, "content": text} for role in ("user", "assistant")])
        repo = PurePosixPath("/example/repo")
        digest = bytes_sha256((root / "conversation.json").read_text().encode())
        for flags in product((False, True), repeat=6):
            foreign, drift, wrong_source, wrong_unit, assistant, shifted = flags
            receipt = {"schema_version": "english_formal_receipt_validation_v1", "subject": "english",
                       "status": "PASS", "receipt_id": "fixture", "writer_receipt_sha256": "2" * 64,
                       "package_ids": [PID], "package_sha256s": ["3" * 64 if foreign else DIGEST]}
            ref = {"package_id": PID, "package_sha256": DIGEST, "member": "conversation.json",
                   "sha256": "4" * 64 if drift else digest, "locator": f"/messages/{int(assistant)}/content"}
            ep = {"source_id": "other" if wrong_source else "example", "unit_id": "S02" if wrong_unit else "S01"}
            anchor = {"quote": OWN, "offset": int(shifted)}
            with self.subTest(flags=flags), patch.object(archive, "resolve_archived_package_from_pointer", return_value=root):
                args = (repo, repo / "intake", ref, receipt)
                if any(flags):
                    with self.assertRaises(ValidationError):
                        summary._validate_archive_evidence(*args, first_quote=(ep, anchor))
                else:
                    self.assertTrue(summary._validate_archive_evidence(*args, first_quote=(ep, anchor)))
