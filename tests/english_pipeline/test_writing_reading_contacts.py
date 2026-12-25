"""Writing lessons check original reading material and one current, validated formal ledger."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline import learning_state as history, reading_preparation as reading
from english_pipeline import writing_contract as writing, writing_materials as materials
from english_pipeline.errors import ValidationError
from english_pipeline.util import object_sha256, text_sha256


class WritingReadingContactsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.ledger = history.learning_events_path(self.repo)
        self.ledger.parent.mkdir()
        self.ledger.write_bytes(self.events())
        catalog = materials.edition_path(self.repo, materials.EDITION)
        catalog.parent.mkdir(parents=True)
        source = dict(sha256="f" * 64, role="course", filename="sample.pdf", page_index={"1": "page"}, issues=[])
        catalog.write_text(json.dumps(dict(bundle="sample", sources={"course": source})))
        self.request = dict(course="Course", section="Unit", lesson_id="Lesson1", goal="Check examples",
                            task_profile="course_overview", source_id="course", pdf_page=1, source_sha256=source["sha256"])
        self.asset = dict(lemma="word", sense="sample", collocation="a word", function="example", register="general")
        self.path = self.repo / reading.DEFAULT_OUTPUT / "articles/SAMPLE.json"
        self.path.parent.mkdir(parents=True)
        self.units = [dict(unit_id=uid, kind="article", answer_exposure="answer_free", paragraph_id="P01",
                           text=uid, text_sha256=text_sha256(uid)) for uid in ("S01", "S02")]
        self.record = dict(source_id="SAMPLE", reference_id="REFERENCE", units=self.units, visibility="practice_safe",
                           answer_exposure="answer_free", source_article="source.txt", canonical_path="source.txt",
                           source_hash=text_sha256("S01 S02"), practice_source_sha256=text_sha256("S01 S02"))
        (self.repo / "source.txt").write_text("S01 S02")
        self.write_article()
        self.links = [dict(source_id="SAMPLE", unit_id=u["unit_id"], source_hash=self.record["source_hash"],
                           sentence_sha256=u["text_sha256"]) for u in self.units]

    def write_article(self):
        self.path.write_text(json.dumps({**self.record, "record_sha256": object_sha256(self.record)}))

    @staticmethod
    def events(*, remove=None, adjudicate=None):
        rows = []
        for uid in ("S01", "S02"):
            decision = uid == adjudicate
            event = dict(event_key=uid, source_id="FILLER" if uid == remove else "SAMPLE", unit_id=uid,
                         origin="project-A" if decision else "daily", task_id=uid if decision else None,
                         source_commit="1" * 40 if decision else None, kind="adjudication" if decision else "answer",
                         observed_at="2026-01-10T13:00:00+08:00", outcome="accepted" if decision else "correct",
                         user_response="first\u2028second", reasoning="", correction="", bank_ids=[], concept_ids=[],
                         sentence_pattern_ids=[], hint_dependence="none", reasoning_status="not_observed")
            history.append_learning_event(rows, event, [], visibility="answer_free")
        return history.serialize_learning_events(rows)

    def lesson(self, links=None):
        asset = dict(self.asset, readings=self.links if links is None else links)
        return writing.lesson(self.repo, dict(self.request, assets=[asset]))

    def test_zero_single_and_direct_requests_do_not_share_or_reread(self):
        read = Path.read_text
        opens = []

        def observed(path, *args, **kwargs):
            if path == self.ledger:
                opens.append(path)
            return read(path, *args, **kwargs)

        with patch.object(Path, "read_text", observed):
            self.lesson([])
            self.assertEqual(len(opens), 0)
            result = self.lesson(self.links[:1])
            self.assertEqual(len(opens), 1)
            actual = writing.reading_source(self.repo, self.links[0])
            self.assertEqual(len(opens), 2)
            self.assertEqual(next(iter(result["assets"].values()))["reading_sources"], [actual])
            self.ledger.write_bytes(self.events(remove="S01"))
            with self.assertRaisesRegex(ValidationError, "no recorded learning contact"):
                writing.reading_source(self.repo, self.links[0])

    def test_catalog_and_inline_links_validate_one_chain_but_each_original(self):
        catalog = self.repo / materials.COURSE / "shared-language-assets.json"
        supplied = dict(self.asset, readings=[self.links[0], self.links[0]])
        other = dict(self.asset, lemma="other", asset_id="A", readings=[self.links[1]])
        catalog.write_text(json.dumps({"assets": [other]}))
        with patch.object(history, "_validate_event_fields", wraps=history._validate_event_fields) as event_check, \
                patch.object(reading, "query", wraps=reading.query) as query:
            result = writing.lesson(self.repo, dict(self.request, assets=[supplied], asset_ids=["A"]))
            self.assertEqual(event_check.call_count, 2)
            self.assertEqual(query.call_count, 3)
        self.assertEqual([r["unit_id"] for a in result["assets"].values() for r in a["reading_sources"]],
                         ["S01", "S01", "S02"])
        self.ledger.write_bytes(self.events(remove="S02"))
        with self.assertRaisesRegex(ValidationError, "no recorded learning contact"):
            self.lesson()

    def test_missing_wrong_source_adjudicated_or_corrupt_history_cannot_authorize_a_link(self):
        self.ledger.unlink()
        with self.assertRaisesRegex(ValidationError, "no recorded learning contact"):
            self.lesson()
        for bad in (self.events(remove="S02"), self.events(adjudicate="S02")):
            self.ledger.write_bytes(bad)
            with self.assertRaisesRegex(ValidationError, "no recorded learning contact"):
                self.lesson()
        self.ledger.write_bytes(self.events().replace(b'"unit_id":"S02"', b'"unit_id":"S03"'))
        with self.assertRaisesRegex(ValidationError, "formal learning event chain is invalid"):
            self.lesson([self.links[0], self.links[0]])
        self.ledger.rename(self.ledger.with_name("original"))
        self.ledger.symlink_to("original")
        with self.assertRaisesRegex(ValidationError, "must be a regular file"):
            self.lesson()

    def test_material_is_checked_before_history_and_again_for_every_link(self):
        for field in ("sentence_sha256", "source_hash", "unit_id"):
            with self.subTest(field=field), patch.object(history, "load_learning_events") as load:
                with self.assertRaisesRegex(ValidationError, "reading sentence, visibility or version mismatch"):
                    self.lesson([dict(self.links[0], **{field: "wrong"}), self.links[1]])
                load.assert_not_called()
        for change in ({"answer_exposure": "protected"}, {"kind": "question"}):
            with self.subTest(change=change):
                self.units[1].update(kind="article", answer_exposure="answer_free")
                self.units[1].update(change)
                self.write_article()
                with self.assertRaisesRegex(ValidationError, "reading sentence, visibility or version mismatch"):
                    self.lesson()

    def test_validated_text_is_rechecked_even_when_file_metadata_looks_unchanged(self):
        original = self.ledger.stat()
        replacement = self.events(remove="S01")
        self.assertEqual(original.st_size, len(replacement))
        query = reading.query

        def change(*args, **kwargs):
            record = query(*args, **kwargs)
            if change.calls:
                self.ledger.write_bytes(replacement)
                os.utime(self.ledger, ns=(original.st_atime_ns, original.st_mtime_ns))
            change.calls += 1
            return record

        change.calls = 0
        with patch.object(writing, "_ledger_identity", return_value=("fixed",)), patch.object(reading, "query", change):
            with self.assertRaisesRegex(ValidationError, "no recorded learning contact"):
                self.lesson()

    def test_replacement_or_removal_during_initial_and_final_reads_cannot_bind_old_contacts(self):
        read = Path.read_text
        for at in (1, 2):
            for remove in (False, True):
                with self.subTest(at=at, remove=remove):
                    self.ledger.write_bytes(self.events())
                    calls = 0

                    def change(path, *args, **kwargs):
                        nonlocal calls
                        text = read(path, *args, **kwargs)
                        if path == self.ledger:
                            calls += 1
                            if calls == at:
                                if remove:
                                    path.unlink()
                                else:
                                    other = path.with_name("replacement")
                                    other.write_bytes(self.events(remove="S01"))
                                    stamp = path.stat()
                                    os.utime(other, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                                    other.replace(path)
                        return text

                    with patch.object(Path, "read_text", change):
                        with self.assertRaisesRegex(ValidationError, "no recorded learning contact"):
                            self.lesson()
                    self.assertGreaterEqual(calls, at)

    def test_fresh_valid_ledger_is_revalidated_once_and_continual_replacement_is_rejected(self):
        read = Path.read_text
        for unstable in (False, True):
            with self.subTest(unstable=unstable):
                calls = 0

                def replace(path, *args, **kwargs):
                    nonlocal calls
                    text = read(path, *args, **kwargs)
                    if path == self.ledger:
                        calls += 1
                        if calls == 2 or (unstable and calls == 4):
                            other = path.with_name("replacement")
                            other.write_text(text)
                            other.replace(path)
                    return text

                with patch.object(Path, "read_text", replace), \
                        patch.object(history, "_validate_event_fields", wraps=history._validate_event_fields) as check:
                    if unstable:
                        with self.assertRaisesRegex(ValidationError, "ledger changed"):
                            self.lesson()
                    else:
                        self.assertEqual(len(self.lesson()["assets"]), 1)
                    self.assertEqual(check.call_count, 4)

    def test_unverified_chain_never_reports_a_digest_or_accepts_injected_contacts(self):
        self.ledger.write_bytes(self.events().replace(b'"unit_id":"S02"', b'"unit_id":"S03"'))
        digests = []
        with self.assertRaisesRegex(ValidationError, "formal learning event chain is invalid"):
            history.load_learning_events(self.ledger, on_digest=digests.append)
        self.assertEqual(digests, [])
        with self.assertRaises(TypeError):
            writing.reading_source(self.repo, self.links[0], contacts={("SAMPLE", "S01")})
        with self.assertRaisesRegex(ValidationError, "formal learning event chain is invalid"):
            self.lesson([dict(link, contacts=[["SAMPLE", "S01"]]) for link in self.links])
