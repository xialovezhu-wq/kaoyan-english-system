"""Reading-turn matches must stay with their source, in the original encounter order."""
from itertools import permutations
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from english_pipeline import reading_followups as followups
from english_pipeline.packages import create_conversation_package


class TurnGroupProperties(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "intake"
        self.addCleanup(followups._parse_asset.cache_clear)
        self.docs = []
        self.sources = {}

    def add(self, sid, index, *, feedback=True, before="我先读成地点。", stamp=None):
        sentence = "They bought vehicles."
        source = dict(source_id=sid, source_hash="a" * 64, source_kind="article", answer_exposure="answer_free",
                      sentence_id="S01", source_sentence=sentence)
        key = f"lesson-{index}"
        def line(role, text, offset, **extra):
            return dict(role=role, content=text, message_id=f"{key}-{offset}",
                        created_at=f"2026-03-04T01:{index:02d}:0{offset}Z", **extra)

        rows = [line("user", before, 1, metadata={"turn_id": key})]
        attachments = []
        if feedback:
            path = self.root / f"{key}.html"
            fig = dict(schema="english-sentence-diagram-v1", sentence=sentence,
                       reading_feedback=[dict(span="vehicles", quote="地点", correction="车辆")])
            path.write_text('<script type="application/json" id="sentence-123456789abc-data">'
                            + json.dumps(fig) + '</script>', encoding="utf-8")
            attachments.append(dict(path=str(path), role="other_attachment", mime_type="text/html"))
            rows.append(line("assistant", "Check the noun.", 2, attachment_refs=["ATT-001"], metadata={"turn_id": key}))
            if stamp:
                rows[-1]["created_at"] = stamp
        rows.append(line("user", "我的改译是车辆。", 3))
        root, receipt = create_conversation_package(self.state, dict(
            capture_mode="thread_segment", idempotency_key=key, segment_key=key, thread_ref=key,
            occurred_at="2026-03-04T09:00:00+08:00", source=source, conversation=rows, attachments=attachments))
        self.docs.append(dict(path=str(root), **{k: receipt[k] for k in ("package_id", "package_sha256", "manifest_sha256")}))
        self.sources[receipt["package_id"]] = source

    def inventory(self, docs):
        manifest = dict(package_documents=docs, source_snapshot=self.sources, batch_id="sample")
        rows = followups.inventory(self.root, self.state, manifest)[0]["turns"]
        return {r["message_id"]: r for r in rows}

    def test_interleaved_sources_cannot_supply_another_readers_original(self):
        self.add("OTHER", 0)
        self.add("TARGET", 1, before="我还不确定。")
        self.add("TARGET", 2)
        self.add("TARGET", 3, feedback=False)
        for order in permutations(self.docs):
            with self.subTest(order=[d["package_id"] for d in order]):
                rows = self.inventory(order)
                self.assertEqual(rows["lesson-1-3"]["candidates"], [])
                self.assertEqual(rows["lesson-2-1"]["teaching_messages"], [1])
                for i in (0, 2, 3):
                    target = rows[f"lesson-{i}-3"]
                    self.assertEqual([c["teaching_package"] for c in target["candidates"]],
                                     [self.docs[min(i, 2)]["package_id"]])

    def test_unrelated_lessons_do_not_multiply_chronology_checks(self):
        for i in range(8):
            self.add(f"TEXT-{i}", i)
        with patch.object(followups, "_earlier", wraps=followups._earlier) as earlier:
            rows = self.inventory(self.docs)
        self.assertEqual(sum(len(r["candidates"]) for r in rows.values()), 8)
        self.assertLessEqual(earlier.call_count, 4 * len(self.docs))

    def test_invalid_clock_keeps_the_original_cross_package_error(self):
        self.add("OTHER", 0, feedback=False)
        self.add("TARGET", 1, stamp="0001-01-01T00:05:00+01:00")
        self.assertEqual(len(self.inventory(self.docs[1:])["lesson-1-3"]["candidates"]), 1)
        with self.assertRaises(OverflowError):
            self.inventory(self.docs)
