import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from english_pipeline import reading_review_evidence as evidence
from english_pipeline.errors import FormalModelReviewPending
from english_pipeline.packages import create_conversation_package, validate_evidence_refs
from english_pipeline.reading_followups import inventory
from english_pipeline.util import bytes_sha256


class FollowupFigureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.addCleanup(evidence._parse_asset.cache_clear)
        self.repo = Path(temporary.name).resolve()
        self.state = self.repo / "intake"

    def freeze(self, *members):
        source = dict(source_id="SYNTHETIC", source_hash="a" * 64, source_kind="article",
                      answer_exposure="answer_free", sentence_id="S01", source_sentence="They buy vehicles.")
        attachments = []
        for i, data in enumerate(members):
            path = self.repo / f"member-{i}.html"
            path.write_bytes(data)
            attachments.append(dict(path=str(path), role="other_attachment", mime_type="text/html"))
        root, row = create_conversation_package(self.state, dict(
            capture_mode="independent_unit", idempotency_key="sample", segment_key="sample",
            thread_ref="synthetic", occurred_at="2026-08-27T09:00:00+08:00", source=source,
            conversation=[
                dict(role="user", content="I read vehicles as places."),
                dict(role="assistant", content="Check the word.",
                     attachment_refs=[f"ATT-{i+1:03d}" for i in range(len(members))]),
                dict(role="user", content="Now I read vehicles as cars."),
            ], attachments=attachments,
        ))
        binding = {key: row[key] for key in ("package_id", "package_sha256")}
        docs = [dict(**binding, path=str(root), manifest_sha256=row["manifest_sha256"])]
        self.manifest = dict(package_documents=docs, source_snapshot={row["package_id"]: source}, batch_id="sample")
        card = dict(**binding, pointer="manifest.json#/attachments/0", kind="other_attachment")
        self.refs = validate_evidence_refs([card], docs)
        return root / self.refs[0]["value"]["path"]

    def test_inventory_skips_card_and_later_project_reads_original_utf8_spans(self):
        figure = dict(schema="english-sentence-diagram-v1", sentence="They buy vehicles.",
                      reading_feedback=[dict(span="vehicles", quote="places", correction="cars")])
        script = '<script type="application/json" id="sentence-0123456789ab-data">'
        card = "<details><summary>车辆</summary><b>vehicles</b></details>".encode()
        self.freeze(card, ("<details>mixed</details>" + script + json.dumps(figure) + "</script>").encode())
        with patch.object(evidence, "_CardText", side_effect=AssertionError("unneeded card extraction")):
            inv, reader = inventory(self.repo, self.state, self.manifest)
        self.assertEqual([c["meaning"] for c in inv["turns"][-1]["candidates"]], ["cars"])
        action = {"_resolved_evidence": self.refs}
        result = reader.project(action, "vehicles", 2200)
        excerpts, sources, errors = result[:3]
        self.assertEqual(errors, [])
        self.assertEqual(excerpts[0]["text"], "card/text/0 = 车辆\ncard/text/1 = vehicles")
        self.assertEqual([card[a:b].decode() for a, b in sources[0]["read_utf8_ranges"]], ["车辆", "vehicles"])
        again, reader = inventory(self.repo, self.state, self.manifest)
        self.assertEqual(again, inv)
        self.assertEqual(reader.project(action, "vehicles", 2200), result)

    def test_inventory_checks_member_even_after_evidence_cache_hit(self):
        card = b"<details>cars</details>"
        path = self.freeze(card)
        _, reader = inventory(self.repo, self.state, self.manifest)
        reader.project({"_resolved_evidence": self.refs}, "cars", 2200)
        for bad in (card.replace(b"cars", b"vans"), card + b" "):
            path.write_bytes(bad)
            with self.assertRaisesRegex(FormalModelReviewPending, "attachment bytes changed"):
                inventory(self.repo, self.state, self.manifest)

    def test_large_or_ambiguous_members_keep_the_normal_parser_path(self):
        package = {"path": str(self.repo)}
        path = self.repo / "item.html"
        card = b"<details>card</details>"
        for data in (card + b"<![bad]>", card + b"<ScRiPt></ScRiPt>", card.ljust(64 * 1024 + 1)):
            path.write_bytes(data)
            node = dict(path=path.name, bytes=len(data), sha256=bytes_sha256(data))
            self.assertEqual(evidence.checked_asset(package, node, figures_only=True), path)
        with self.assertRaisesRegex(FormalModelReviewPending, "invalid frozen attachment path"):
            evidence.checked_asset(package, {**node, "path": "../item.html"}, figures_only=True)

    def test_invalid_card_is_still_reported_by_explicit_projection(self):
        self.freeze(b"<details>\xff</details>")
        inv, reader = inventory(self.repo, self.state, self.manifest)
        self.assertFalse(inv["turns"][-1]["candidates"])
        result = reader.project({"_resolved_evidence": self.refs}, "vehicles", 2200)
        self.assertIn("invalid_reading_html", result[2])
