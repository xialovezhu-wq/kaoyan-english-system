"""Publish only into synthetic article trees, using the normal package entry point."""
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline.display_assets import (
    SimulatedDisplayAssetFailure, build_display_asset_plan, publish_display_assets,
)
from english_pipeline.errors import IdempotencyConflict, SourceHashMismatch, ValidationError
from english_pipeline.packages import _write_immutable, create_conversation_package
from english_pipeline.sources import resolve_article_source
from english_pipeline.util import atomic_write_json
from tests.english_pipeline.cold_fixture import install_cold_fixture


class DisplayTargetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        install_cold_fixture(self, self.root)
        self.repo = self.root / "repo"
        self.state = self.repo / "intake"
        (self.repo / "articles").mkdir(parents=True)
        self.image = self.root / "sample.png"
        self.image.write_bytes(b"synthetic image")
        self.ids = count()

    def package(self, target, *, role=None, **overrides):
        key = f"fixture-{next(self.ids)}"
        source = dict(source_article=target, source_id="SOURCE-1", source_hash="a" * 64,
                      source_kind="article", answer_exposure="answer_free", sentence_id="S01",
                      source_sentence="A synthetic sentence.")
        request = dict(idempotency_key=key, segment_key=key, thread_ref=key,
                       occurred_at="2026-08-27T09:00:00+08:00", source={**source, **overrides},
                       conversation=[dict(role="user", content="A synthetic observation.")])
        if role:
            request["attachments"] = [dict(path=str(self.image), role=role)]
        return create_conversation_package(self.state, request)[0]

    def publish(self, package, **kwargs):
        return publish_display_assets(self.state, self.repo, package, **kwargs)

    def corpus_article(self, number):
        relative = f"articles/fixture-{number}.md"
        reference = f"EXAM-READING-2098-T{number}"
        (self.repo / relative).write_text("# " + reference)
        atomic_write_json(self.repo / f"raw/articles/exam-reading-corpus/2098/text-{number}.json",
                          dict(schema="exam_reading_practice_safe_v1", visibility="practice_safe",
                               source_id=f"SOURCE-{number}", reference_id=reference, article_path=relative,
                               passage_paragraphs=["A synthetic sentence."], questions=[]))
        return resolve_article_source(self.repo, relative)

    def reject(self, package, original):
        before = original.read_bytes()
        with self.assertRaises((ValidationError, SourceHashMismatch)):
            self.publish(package)
        self.assertEqual(original.read_bytes(), before)
        self.assertFalse((self.state / "receipts/display-assets").exists())

    def test_non_article_files_never_receive_a_display_block_even_without_attachments(self):
        for relative in ("articles/list.base", "articles/index.csv", "README.md", "bank/master.md",
                         "wiki/notes.md", "raw/articles/source.md"):
            with self.subTest(relative=relative):
                path = self.repo / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"original\r\n")
                self.reject(self.package(relative), path)

    def test_rejects_file_and_parent_symlinks_inside_the_article_tree(self):
        folder = self.repo / "articles/real"
        folder.mkdir()
        original = folder / "a.md"
        original.write_text("Text.")
        (self.repo / "articles/link.md").symlink_to(original)
        (self.repo / "articles/alias").symlink_to(folder, target_is_directory=True)
        for relative in ("articles/link.md", "articles/alias/a.md"):
            with self.subTest(relative=relative):
                self.reject(self.package(relative, role="question_image"), original)
        self.assertFalse((self.repo / "raw").exists())

    def test_wrong_article_version_or_alias_cannot_claim_a_registered_target(self):
        first = self.corpus_article(1)
        second = self.corpus_article(2)
        for change in (dict(source_id=second["source_id"]), dict(source_hash="0" * 64),
                       dict(reference_id=second["reference_id"]), dict(article_id=second["source_id"]),
                       dict(source_binding=second)):
            with self.subTest(change=change):
                pin = dict(source_id=first["source_id"], source_hash=first["source_hash"])
                self.reject(self.package(first["source_article"], **{**pin, **change}),
                            self.repo / first["source_article"])

    def test_registered_identity_cannot_be_redirected_to_an_unregistered_note(self):
        binding = self.corpus_article(1)
        other = self.repo / "articles/other.md"
        other.write_bytes(b"# Other\n")
        self.reject(self.package("articles/other.md", source_hash=binding["source_hash"]), other)

    def test_standalone_article_with_conflicting_declared_metadata_is_untouched(self):
        article = self.repo / "articles/standalone.md"
        for field, value in (("source_id", "SOURCE-2"), ("source_hash", "sha256:" + "0" * 64)):
            with self.subTest(field=field):
                article.write_text(f"# Article\n- {field}: `{value}`\n")
                self.reject(self.package("articles/standalone.md"), article)

    def test_registered_source_and_alias_preserve_the_binding_across_appends(self):
        binding = self.corpus_article(1)
        for name in ("source_id", "reference_id"):
            package = self.package(binding["source_article"], source_id=binding[name],
                                   source_hash="sha256:" + binding["source_hash"], source_binding=binding,
                                   role="question_image")
            _, report = self.publish(package)
            self.assertEqual(report["stable_asset_count"], 1)
            self.assertEqual(resolve_article_source(self.repo, binding["source_article"]), binding)

    def test_missing_article_still_allows_archive_only_and_protected_routes(self):
        for role, visibility in (("question_image", "archive_only"), ("solution_image", "protected")):
            with self.subTest(role=role):
                _, report = self.publish(self.package(None, role=role))
                self.assertEqual(report["assets"][0]["visibility"], visibility)
                self.assertEqual(list((self.repo / "articles").iterdir()), [])

    def test_original_bytes_survive_append_interruption_and_replay(self):
        for i, text in enumerate((b"# Title\r\nFirst  \nLast\t  ", b"A\rB\nC  \r\n\r\n\r\n", b"Last  \n")):
            with self.subTest(text=text):
                relative = f"articles/archive/note-{i}.md"
                path = self.repo / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(text)
                package = self.package(relative, role="question_image")
                with self.assertRaises(SimulatedDisplayAssetFailure):
                    self.publish(package, fault_at="after_markdown_write")
                first = path.read_bytes()
                self.assertEqual(first[:len(text)], text)
                self.assertEqual(first.count(b"<!-- english-display-assets:begin "), 1)
                self.publish(package)
                self.publish(package)
                self.assertEqual(path.read_bytes(), first)

    def test_redirected_generated_paths_do_not_write_files_or_touch_the_article(self):
        for role, subdir in (("question_image", "raw/articles/_display_assets"),
                             ("solution_image", "raw/protected/conversation-assets")):
            with self.subTest(role=role):
                original = self.repo / "articles/test.md"
                original.write_bytes(b"# Unchanged")
                redirect = self.root / role
                redirect.mkdir()
                path = self.repo / subdir
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(redirect, target_is_directory=True)
                self.reject(self.package("articles/test.md", role=role), original)
                self.assertEqual(list(redirect.iterdir()), [])

    def test_changed_article_during_copy_is_not_overwritten(self):
        article = self.repo / "articles/test.md"
        article.write_text("First.")
        package = self.package("articles/test.md", role="question_image")

        def change_after_copy(path, data):
            _write_immutable(path, data)
            article.write_bytes(b"Different article.  \r\n")

        with patch("english_pipeline.display_assets._write_immutable", change_after_copy):
            with self.assertRaises(IdempotencyConflict):
                self.publish(package)
        self.assertEqual(article.read_bytes(), b"Different article.  \r\n")
        self.assertFalse((self.state / "receipts/display-assets").exists())

    def test_damaged_markers_must_not_swallow_the_original(self):
        article = self.repo / "articles/test.md"
        article.write_text("Title.")
        package = self.package("articles/test.md", role="question_image")
        _, plan = build_display_asset_plan(self.state, self.repo, package)
        begin = f"<!-- english-display-assets:begin {plan['package_id']} -->"
        end = f"<!-- english-display-assets:end {plan['package_id']} -->"
        for body in (begin, end, f"{begin}\nPersonal notes.\n{end}", f"{begin}\nPersonal notes.\n{begin}\n{end}"):
            with self.subTest(body=body):
                article.write_text("Title.\n" + body)
                self.reject(package, article)
                self.assertFalse((self.repo / plan["assets"][0]["stable_vault_relative_path"]).exists())
