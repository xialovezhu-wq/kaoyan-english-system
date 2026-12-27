"""Only synthetic package validation. No media player, device, writer or external collection."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from english_pipeline import cli, packages
from english_pipeline.errors import ValidationError
from english_pipeline.media_sources import validate_media_sentences
from english_pipeline.util import file_sha256


QUOTE = "The first boat leaves at noon."
RAW = dict(source_id="RAW-VIDEO-20310203-001", source_kind="video", raw_path="raw/video/clip.srt",
           wiki_path="wiki/video/clip.md", title="Crossing", platform="Fixture", source_sentence=QUOTE,
           sentence_id="S01", answer_exposure="answer_free", timestamp=0)
SRT = "1\r\n00:00:00,000 --> 00:00:02,000\r\nThe first boat\r\nleaves at noon.\r\n\r\n" \
      "2\r\n00:00:03,000 --> 00:00:05,000\r\nAnother announcement.\r\n"
VTT = "WEBVTT\n\ncue-one\n00:00.000 --> 00:02.000 align:start\n" + QUOTE + "\n\n" \
      "00:03.000 --> 00:05.000\nAnother announcement.\n"


class PackageMediaTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state = self.repo / "intake"
        self.serial = 0

    def asset(self, name, content):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return file_sha256(path)

    def package(self, source, *, mode="independent_unit"):
        self.serial += 1
        key = f"media-{self.serial}"
        return packages.create_conversation_package(self.state, dict(
            thread_ref=key, idempotency_key=key, segment_key=key, source=source, capture_mode=mode,
            conversation=[dict(role="user", content="Synthetic request.")],
            occurred_at="2031-02-03T09:30:00+08:00"))[0]

    def inspect(self, root, *, check=True, error=None):
        args = ["validate-package", "--package-root", str(root), "--repo-root", str(self.repo),
                "--state-dir", str(self.state)]
        if check:
            args.append("--check-media")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(args)
        self.assertNotIn(QUOTE, out.getvalue() + err.getvalue())
        if error:
            self.assertEqual(code, 2, out.getvalue())
            self.assertEqual(out.getvalue(), "")
            failure = json.loads(err.getvalue())
            self.assertEqual(failure["status"], "ERROR")
            self.assertIn(error, failure["message"])
            return
        self.assertEqual(code, 0, err.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result["formal_write_count"], 0)
        return result

    def check_proposal(self, root, quote, *, require_assets):
        ref = {"binding": {"package_id": root.name, "pointer": "source.json#/identity/source_sentence"},
               "value": quote}
        action = dict(action_type="master_bank_update", updates={"source_sentence": quote},
                      _resolved_evidence=[ref])
        validate_media_sentences([action], {root.name: root}, repo_root=self.repo, require_assets=require_assets)

    def test_proposal_and_read_only_inspection_agree_on_wrapping_and_false_cues(self):
        for track, quote, valid in ((SRT, QUOTE, True), (SRT, "oat", False), ("0 --> 2\n" + QUOTE, QUOTE, False),
                                    ("WEBVTT\n\nNOTE\n00:00.000 --> 00:02.000\n" + QUOTE, QUOTE, False)):
            with self.subTest(quote=quote, track=track):
                digest = self.asset(RAW["raw_path"], track.encode())
                root = self.package(dict(RAW, source_sentence=quote, source_hash=digest))
                if valid:
                    self.assertTrue(self.inspect(root)["media_check"]["quote_matched"])
                    self.check_proposal(root, quote, require_assets=True)
                else:
                    self.inspect(root, error="subtitle time")
                    with self.assertRaisesRegex(ValidationError, "subtitle time"):
                        self.check_proposal(root, quote, require_assets=True)

    def test_only_portable_proposals_can_omit_a_single_unmounted_asset(self):
        source = dict(RAW, source_hash="a"*64)
        root = self.package(source)
        self.check_proposal(root, QUOTE, require_assets=False)
        with self.assertRaisesRegex(ValidationError, "missing or unreadable"):
            self.check_proposal(root, QUOTE, require_assets=True)
        self.inspect(root, error="missing or unreadable")
        paired = self.package(dict(source, subtitle_path="raw/video/pair.vtt", subtitle_sha256="b"*64))
        with self.assertRaisesRegex(ValidationError, "missing or unreadable"):
            self.check_proposal(paired, QUOTE, require_assets=False)

    def test_both_formats_bind_quoted_words_and_the_full_interval_to_one_cue(self):
        for ext, track in (("srt", SRT), ("vtt", VTT)):
            name = f"raw/video/clip.{ext}"
            source = dict(RAW, raw_path=name, source_hash=self.asset(name, track.encode("utf-8-sig")))
            for timing in (dict(timestamp=0), dict(timestamp=1.25), dict(timestamp=[0, 2]),
                           dict(source_sentence="[00:00–00:02] " + QUOTE),
                           dict(source_sentence="first boat"), dict(timestamp_range=[0, 2])):
                with self.subTest(ext=ext, timing=timing):
                    check = self.inspect(self.package(dict(source, **timing)))["media_check"]
                    self.assertEqual(check["status"], "CUE_MATCHED")
                    self.assertEqual(check["cue_seconds"], ["0.000", "2.000"])
                    self.assertTrue(check["quote_matched"])
            for bad in (dict(timestamp=2), dict(timestamp=[1, 3]), dict(timestamp=3),
                        dict(source_sentence="Another announcement."), dict(source_sentence="oat"),
                        dict(source_sentence="first boat leaves at noon. Another announcement.")):
                with self.subTest(ext=ext, bad=bad):
                    self.inspect(self.package(dict(source, **bad)), error="subtitle time")
            self.inspect(self.package(dict(source, timestamp_range=[1, 2])), error="consistent timestamps")

    def test_malformed_time_rows_and_comments_never_supply_a_quote(self):
        for track in ("0 --> 2\n" + QUOTE,
                      "WEBVTT\n\nNOTE\n00:00.000 --> 00:02.000\n" + QUOTE,
                      "00:00.000 --> 00:02.000\nUnrelated.\n2\n00:03.000 --> 00:05.000\n" + QUOTE):
            with self.subTest(track=track):
                digest = self.asset(RAW["raw_path"], track.encode())
                self.inspect(self.package(dict(RAW, source_hash=digest)), error="subtitle time")

    def test_source_identity_is_checked_against_the_sealed_member(self):
        root = self.package(dict(RAW, source_hash=self.asset(RAW["raw_path"], SRT.encode())))
        path = root / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["source_identity"]["timestamp"] = 4
        path.write_text(json.dumps(manifest))
        receipt = root / "receipt.json"
        record = json.loads(receipt.read_text())
        record["manifest_sha256"] = file_sha256(path)
        receipt.write_text(json.dumps(record))
        self.inspect(root, error="differs from the packaged source")

    def test_optional_bound_subtitle_and_manual_recording_have_distinct_results(self):
        raw, subtitle = "raw/audio/fixture.wav", "raw/audio/fixture.vtt"
        source = dict(RAW, source_kind="audio", source_id="RAW-AUDIO-20310203-001", raw_path=raw,
                      source_hash=self.asset(raw, b"synthetic recording"))
        root = self.package(source)
        self.assertEqual(self.inspect(root)["media_check"], dict(
            status="RAW_BYTES_ONLY", raw_bytes_verified=True, quote_matched=False,
            timestamp_seconds=["0"], cue_seconds=None))
        with_track = dict(source, subtitle_path=subtitle, subtitle_sha256=self.asset(subtitle, VTT.encode()))
        paired = self.package(with_track)
        self.assertTrue(self.inspect(paired)["media_check"]["quote_matched"])
        self.inspect(self.package(dict(with_track, timestamp=3)), error="subtitle time")
        self.inspect(self.package(dict(source, subtitle_path=subtitle)), error="SHA-256")
        self.inspect(self.package(dict(source, subtitle_sha256="a"*64)), error="SHA-256")
        self.inspect(self.package(dict(with_track, subtitle_path="raw/video/clip.vtt")), error="SRT/VTT")
        self.asset(subtitle, VTT.replace("noon", "midnight").encode())
        self.inspect(paired, error="subtitle differs")
        self.asset(raw, b"different recording")
        self.inspect(paired, error="media file differs")

    def test_asset_contents_are_checked_on_each_read_without_changing_the_seal(self):
        digest = self.asset(RAW["raw_path"], SRT.encode())
        root = self.package(dict(RAW, source_hash=digest))
        def snapshot():
            return {p.relative_to(self.state): p.read_bytes() for p in self.state.rglob("*") if p.is_file()}
        before = snapshot()
        self.assertTrue(self.inspect(root)["media_check"]["raw_bytes_verified"])
        self.asset(RAW["raw_path"], (SRT + " ").encode())
        self.inspect(root, error="frozen hash")
        self.assertEqual(before, snapshot())
        self.assertFalse((self.repo / "bank").exists())

    def test_legacy_receipts_and_default_validation_work_without_raw_files(self):
        for mode in ("thread_segment", "independent_unit"):
            root = self.package(dict(RAW, source_hash="a"*64), mode=mode)
            if mode == "thread_segment":
                file = root / "receipt.json"
                legacy = json.loads(file.read_text())
                legacy["schema_version"] = packages.LEGACY_PACKAGE_RECEIPT_SCHEMA_VERSION
                file.write_text(json.dumps(legacy))
            before = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
            default = self.inspect(root, check=False)
            self.assertEqual(set(default), {"schema_version", "status", "subject", "package_id", "package_sha256",
                                           "manifest_sha256", "message_count", "attachment_count", "formal_write_count"})
            self.assertEqual(default["status"], "PASS")
            self.inspect(root, error="missing or unreadable")
            self.assertEqual(default, self.inspect(root, check=False))
            self.assertEqual(before, {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()})

    def test_derived_or_unrelated_sources_do_not_become_verified_media(self):
        for kind in ("NotebookLM", "notebooklm_summary", "nblm"):
            self.inspect(self.package(dict(RAW, source_kind=kind, source_hash="a"*64)), error="NotebookLM")
            summary = dict(RAW, source_kind=kind, source_id="RAW-NBLM-20310203-001",
                           raw_path="raw/notebooklm/summary.txt", source_hash="a"*64)
            self.inspect(self.package(summary), error="original source")
        article = dict(source_kind="article", source_id="clip", sentence_id="S01", source_hash="a"*64,
                       source_sentence=QUOTE, answer_exposure="answer_free")
        root = self.package(article)
        self.assertNotIn("media_check", self.inspect(root, check=False))
        self.inspect(root, error="does not contain a media source")

    def test_unreadable_tracks_and_cross_collection_paths_do_not_match(self):
        name = RAW["raw_path"]
        digest = self.asset(name, b"\xff\xff")
        self.inspect(self.package(dict(RAW, source_hash=digest)), error="not UTF-8")
        linked = self.repo / "raw/video/linked.vtt"
        other = "raw/audio/other.vtt"
        digest = self.asset(other, VTT.encode())
        linked.symlink_to(self.repo / other)
        self.inspect(self.package(dict(RAW, raw_path="raw/video/linked.vtt", source_hash=digest)),
                     error="outside its raw collection")
