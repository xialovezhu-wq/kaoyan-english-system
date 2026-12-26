"""Synthetic, offline media checks at capture and at the fresh writer boundary."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from english_pipeline import packages, writer
from english_pipeline.constants import MASTER_HEADER
from english_pipeline.errors import IdempotencyConflict, ValidationError
from english_pipeline.media_sources import media_gaps
from english_pipeline.util import file_sha256, load_json, object_sha256, sentence_sha256


SENTENCE = "The first boat leaves at noon."
DAY = "2031-02-03"
STAMP = DAY + "T10:00:00+08:00"
ORIGINAL = dict(source_id="RAW-VIDEO-20310203-001", source_kind="video", source_hash="a" * 64,
                raw_path="raw/video/ferry.srt", wiki_path="wiki/video/ferry.md",
                title="Winter crossing", platform="Fixture", source_sentence=SENTENCE,
                sentence_id="S01", answer_exposure="answer_free", timestamp=0)
POINTER = "source.json#/identity/source_sentence"


class MediaSources(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory()))
        self.state = self.repo / "intake"
        self.documents = []

    def request(self, source, key, mode="independent_unit"):
        return dict(source=source, segment_key=key, thread_ref=key, idempotency_key=key,
                    capture_mode=mode, occurred_at=STAMP,
                    conversation=[dict(role="user", content=SENTENCE)])

    def capture(self, source):
        request = self.request(source, f"clip-{len(self.documents)}")
        root, receipt = packages.create_conversation_package(self.state, request)
        manifest = packages.validate_conversation_package(root)
        self.assertEqual(manifest["missing_fields"], receipt["missing_fields"])
        self.assertEqual(load_json(root / "source.json")["identity"], source)
        self.assertEqual(receipt["formal_write_count"], 0)
        binding = {k: receipt[k] for k in ("package_id", "package_sha256")}
        self.documents.append(dict(binding, path=str(root), manifest_sha256=file_sha256(root / "manifest.json")))
        return dict(binding, pointer=POINTER, kind="source_text"), receipt["missing_fields"]

    def write(self, *refs, sentence=SENTENCE, article="ferry.md", update=False):
        manifest = dict(schema_version="english_nightly_manifest_v3", study_date=DAY, batch_id="clips",
                        package_documents=self.documents,
                        package_sha256s=[d["package_sha256"] for d in self.documents])
        digest = object_sha256(manifest)
        row = dict.fromkeys(MASTER_HEADER, "")
        row.update(type="单词", writing_value="一般", item="boat", source_article=article,
                   source_sentence=sentence, date=DAY, last_seen=DAY, appear_count=1)
        action = dict(action_id="one", action_type="master_bank_insert", reason="Fixture.",
                      evidence_refs=list(refs))
        if update:
            action.update(action_type="master_bank_update", record_id="existing", updates={"source_sentence": sentence})
        else:
            action["row"] = row
        doc = dict(schema_version="english_sol_actions_v2", action_set_id="test", batch_id="clips",
                   batch_manifest_sha256=digest, created_at=STAMP, formal_write_count=0, formal_writeback="none",
                   producer={"role": "sol_nightly_reviewer"}, actions=[action], unresolved=[])
        writer.validate_sol_actions(doc, manifest, digest, repo_root=self.repo)

    def test_points_ranges_and_inline_clocks_start_at_zero(self):
        plain = {k: v for k, v in ORIGINAL.items() if k != "timestamp"}
        for timing in (dict(timestamp=0), dict(timestamp=0.25), dict(timestamp="00:00"),
                       dict(timestamp="01:23:45.600"), dict(timestamp_range="00:00:00,010 --> 00:00:00,040"),
                       dict(timestamp_range=[0, 2.5]), dict(timestamp_range=dict(start="0:04", end="0:05")),
                       dict(start_seconds=0, end_seconds=1), dict(start_seconds=0),
                       dict(source_sentence="[00:01–00:02] " + SENTENCE),
                       dict(timestamp=62, source_sentence="[01:02] " + SENTENCE)):
            with self.subTest(timing=timing):
                self.assertEqual(media_gaps(dict(plain, **timing)), set())
        for bad in (None, True, False, -1, -0.1, float("nan"), float("inf"), "", "VISUAL_PENDING",
                    "a minute", "00:60", "0:60:00", "-0:02", "1:", "01:05-01:03",
                    "01:01-01:01", {"start": 1}, [0], [-1, 1], [5, 4], [False, 2], [1, 1], [0, 1, 2]):
            with self.subTest(bad=bad):
                self.assertIn("source.timestamp", media_gaps(dict(plain, timestamp=bad)))
        for conflict in (dict(timestamp_range="0:01"), dict(start_seconds=0, end_seconds=-1),
                         dict(end_seconds=3), dict(start_seconds=[0, 1]), dict(start_seconds=True),
                         dict(timestamp=0, source_sentence="[-00:01] " + SENTENCE),
                         dict(timestamp=0, source_sentence="[00:01] " + SENTENCE),
                         dict(timestamp=0, timestamp_range=[1, 2])):
            self.assertIn("source.timestamp", media_gaps(dict(plain, **conflict)))

    def test_capture_keeps_gaps_and_original_metadata_without_upgrading_a_summary(self):
        source = dict(source_kind="NotebookLM", source_id="RAW-NBLM-20310203-003",
                      raw_path="raw/notebooklm/overview.txt", summary=SENTENCE)
        ref, missing = self.capture(source)
        self.assertTrue({"source.source_sentence", "source.original_media", "source.timestamp",
                         "source.title", "source.platform", "source.wiki_path"} <= set(missing))
        self.assertFalse({"source.raw_path", "source.source_id"} & set(missing))
        with self.assertRaisesRegex(ValidationError, "media"):
            self.write(dict(ref, pointer="source.json#/identity/summary"))
        self.assertFalse((self.repo / "bank").exists())

    def test_original_sentence_and_wiki_belong_to_the_same_citation(self):
        ref, gaps = self.capture(dict(ORIGINAL, sentence_sha256=sentence_sha256(SENTENCE)))
        self.assertEqual(gaps, [])
        self.write(ref)
        self.write(ref, update=True)
        self.write(self.capture(dict(ORIGINAL, source_kind="subtitle"))[0])
        self.write(self.capture(dict(ORIGINAL, source_kind="podcast", source_id="RAW-AUDIO-20310203-001",
                                     raw_path="raw/audio/ferry.wav"))[0])
        for changes in (dict(sentence="first boat"), dict(article="other.md"), dict(article="../ferry.md")):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValidationError, "media"):
                self.write(ref, **changes)
        with self.assertRaisesRegex(ValidationError, "media"):
            self.write(dict(ref, kind="user_message", pointer="conversation.json#/messages/0"))

    def test_incomplete_media_cannot_borrow_an_unrelated_time_or_original(self):
        other, _ = self.capture(dict(ORIGINAL, source_sentence="A different announcement."))
        for change in (dict(timestamp=-1), dict(timestamp=None), dict(raw_path=""), dict(raw_path="/tmp/raw.mp4"),
                       dict(raw_path="raw/video/../fake.mp4"), dict(raw_path="raw/audio/fake.mp4"),
                       dict(source_id="RAW-VIDEO-20310230-001"), dict(source_id=" "), dict(source_hash="fake"),
                       dict(wiki_path="wiki/video/../other.md"), dict(sentence_sha256="b" * 64),
                       dict(source_kind="notebooklm"), dict(evidence_kind="summary"), dict(summary_only=True)):
            with self.subTest(change=change):
                ref, gaps = self.capture(dict(ORIGINAL, **change))
                self.assertTrue(gaps)
                for update in (True, False):
                    with self.assertRaisesRegex(ValidationError, "media"):
                        self.write(ref, other, update=update)
        self.assertFalse((self.repo / "bank").exists())

    def test_article_can_mention_a_video_and_include_a_secondary_summary(self):
        article, missing = self.capture(dict(source_id="news", source_kind="article", source_sentence=SENTENCE,
                                             source_hash="a" * 64, answer_exposure="answer_free", sentence_id="S01",
                                             title="A video about ferries", timestamp="yesterday"))
        self.assertEqual(missing, [])
        self.write(article, sentence="first boat", article="news")
        summary, _ = self.capture(dict(ORIGINAL, source_kind="notebooklm"))
        self.write(article, summary, article="news")
        self.write(article, summary, sentence="first boat", article="news")
        with self.assertRaisesRegex(ValidationError, "media"):
            self.write(article, summary)

    def test_older_sealed_packages_replay_without_rewriting_missing_fields(self):
        for mode in ("independent_unit", "thread_segment"):
            with self.subTest(mode=mode):
                request = self.request(dict(ORIGINAL, timestamp=None), mode, mode)
                with patch.object(packages, "media_gaps", return_value=None):
                    root, original = packages.create_conversation_package(self.state, request)
                before = {file.name: file.read_bytes() for file in root.iterdir() if file.is_file()}
                same, replay = packages.create_conversation_package(self.state, request)
                self.assertEqual((same, replay["request_sha256"]), (root, original["request_sha256"]))
                self.assertTrue(replay["replayed"])
                self.assertEqual(replay["missing_fields"], original["missing_fields"])
                self.assertEqual(before, {file.name: file.read_bytes() for file in root.iterdir() if file.is_file()})
                with self.assertRaises(IdempotencyConflict):
                    packages.create_conversation_package(self.state, dict(request, source=ORIGINAL))

    def test_old_committed_media_replays_without_relaxing_new_proposals(self):
        from tests.english_pipeline.test_formal_model_review import FormalModelReviewTests
        from tests.english_pipeline.test_properties_formal_receipts import review_policy, snapshot
        from english_pipeline.util import atomic_write_json

        case = FormalModelReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        review_policy(case, False)
        request = case.fixture._request("model-review-action", resolved=True)
        request["source"].update(source_kind="video", source_id="RAW-VIDEO-20260827-001")
        write_proposal = case.fixture._write_support_proposal_fixture

        def protected_proposal(*args):
            # Media uses the existing protected sidecar, with no ordinary teaching content.
            path = write_proposal(*args)
            proposal = load_json(path)
            record, = proposal["records"]
            record.update(record_kind="protected_sidecar", history_episodes=[])
            record["source_identity"]["source_kind"] = "unknown"
            atomic_write_json(path, proposal)
            return path

        with (patch.object(case.fixture, "_request", return_value=request),
              patch.object(case.fixture, "_write_support_proposal_fixture", protected_proposal),
              patch.object(packages, "media_gaps", return_value=None),
              patch.object(writer, "validate_media_sentences")):
            args = case.batch()
            original = writer.apply_nightly(case.state, case.repo, **args)
        self.assertEqual(original[1]["formal_write_count"], 1)
        before = snapshot(case.fixture.root)
        with self.assertRaisesRegex(ValidationError, "media"):
            writer.apply_nightly(case.state, case.repo, **dict(args, apply=False))
        self.assertEqual(writer.apply_nightly(case.state, case.repo, **args), original)
        self.assertEqual(snapshot(case.fixture.root), before)
        self.assertEqual(case.calls, [])
