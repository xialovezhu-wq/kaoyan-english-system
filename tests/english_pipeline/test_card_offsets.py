import tempfile
import unittest
from pathlib import Path

from english_pipeline.errors import FormalModelReviewPending
from english_pipeline.packages import create_conversation_package, validate_evidence_refs
from english_pipeline.reading_review_evidence import ReadingEvidence, _CardText, _parse_asset


class CardOffsetTests(unittest.TestCase):
    def test_original_utf8_ranges_include_skipped_markup_and_entities(self):
        text = (
            '<!doctype html>未选\r\n<details title="hidden"><summary>résumé 🙂</summary>'
            '<p>甲&amp;乙&#x4e09;丁</p>  \n<template>skip 漢字</template>'
            '<style>skip</style><script>skip</script><noscript>skip</noscript>'
            '<details>e\u0301\r\n尾声</details><!--ignored--><span>重复</span>重复</details>外'
        )
        reader = _CardText(text)
        reader.feed(text)
        reader.close()
        expected = [("résumé 🙂", 56, 69), ("甲", 82, 85), ("乙", 90, 93), ("丁", 101, 104),
                    ("e\u0301\r\n尾声", 217, 228), ("重复", 258, 264), ("重复", 271, 277)]
        self.assertEqual(reader.fragments, [(f"card/text/{i}", *row) for i, row in enumerate(expected)])
        for _, value, start, end in reader.fragments:
            self.assertEqual(text.encode()[start:end].decode(), value)

    def test_chunked_feed_and_reset_keep_absolute_positions(self):
        chunks = ["<det", "ails>甲", "乙&amp;", "丙\r", "\n丁", "</details>"]
        reader = _CardText("".join(chunks))
        for chunk in chunks:
            reader.feed(chunk)
        reader.close()
        self.assertEqual(reader.fragments, [
            ("card/text/0", "甲", 9, 12), ("card/text/1", "乙", 12, 15),
            ("card/text/2", "丙\r", 20, 24), ("card/text/3", "\n丁", 24, 28),
        ])
        reader.reset()
        reader.feed(reader.text)
        reader.close()
        self.assertEqual(reader.fragments[4:], [
            ("card/text/4", "甲乙", 9, 15), ("card/text/5", "丙\r\n丁", 20, 28),
        ])

    def test_encoding_error_reports_the_original_prefix_and_character_position(self):
        for prefix, suffix, position in [
            ("<details>已读</details>\ud800<details>", "next</details>", 21),
            ("<details>开头<br>mid\udfffend", "</details>", 18),
        ]:
            with self.subTest(position=position):
                reader = _CardText(prefix + suffix)
                with self.assertRaises(UnicodeEncodeError) as error:
                    reader.feed(reader.text)
                self.assertEqual(error.exception.object, prefix)
                self.assertEqual((error.exception.start, error.exception.end), (position, position + 1))
                self.assertEqual(len(reader.fragments), 1)

    def test_projection_rechecks_a_cached_card_before_reusing_ranges(self):
        self.addCleanup(_parse_asset.cache_clear)
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            state = repo / "intake"
            raw = "前言<details><summary>café</summary>核实</details>".encode()
            asset = repo / "card.html"
            asset.write_bytes(raw)
            source = dict(source_id="GENERATED-CARD", source_kind="article", unit_id="S01",
                          sentence_id="S01", source_sentence="They checked the report.",
                          source_hash="a" * 64, answer_exposure="answer_free")
            package, receipt = create_conversation_package(state, dict(
                thread_ref="generated-thread", segment_key="card", idempotency_key="card", source=source,
                conversation=[dict(role="assistant", content="Review the example.", attachment_refs=["ATT-001"])],
                attachments=[dict(path=str(asset), mime_type="text/html")],
            ))
            package_id = receipt["package_id"]
            record = dict(package_id=package_id, package_sha256=receipt["package_sha256"],
                          path=str(package), manifest_sha256=receipt["manifest_sha256"])
            manifest = dict(package_documents=[record], source_snapshot={package_id: source})
            ref = dict(package_id=package_id, package_sha256=record["package_sha256"],
                       pointer="manifest.json#/attachments/0", kind="other_attachment")
            action = {"_resolved_evidence": validate_evidence_refs([ref], [record])}
            reader = ReadingEvidence(repo, state, manifest)
            result = reader.project(action, "check", 2200)
            excerpts, sources, errors, *_ = result
            self.assertEqual(errors, [])
            self.assertEqual(excerpts[0]["role"], "assistant_display")
            self.assertEqual(excerpts[0]["text"], "card/text/0 = café\ncard/text/1 = 核实")
            ranges = sources[0]["read_utf8_ranges"]
            self.assertEqual([raw[a:b].decode() for a, b in ranges], ["café", "核实"])
            self.assertEqual(reader.project(action, "check", 2200), result)
            (package / sources[0]["member"]).write_bytes(raw.replace(b"caf", b"cap"))
            with self.assertRaisesRegex(FormalModelReviewPending, "^frozen attachment bytes changed$"):
                reader.project(action, "check", 2200)
