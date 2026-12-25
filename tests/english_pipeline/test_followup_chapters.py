"""Section boundaries for frozen reading messages and the scoped evidence reader."""
import unittest
from unittest.mock import patch

from english_pipeline import reading_review_evidence as evidence
from english_pipeline.formal_review_evidence import message_ref
from english_pipeline.nightly import freeze_nightly
from english_pipeline.packages import create_conversation_package
from english_pipeline.reading_followups import inventory


class FollowupChaptersTests(unittest.TestCase):
    def frozen(self, texts):
        from tests.english_pipeline.test_direct_packages import DirectConversationPackageTests

        fixture = DirectConversationPackageTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.addCleanup(fixture.doCleanups)
        req = fixture._request("chapter-boundaries", resolved=True)
        req["conversation"] = [
            dict(role="user", content=text, message_id=f"turn-{i}") for i, text in enumerate(texts)
        ]
        create_conversation_package(fixture.state, req)
        _, manifest = freeze_nightly(fixture.state, fixture.repo, study_date="2026-08-27")
        units = [dict(unit_id=uid, text=f"Material for {uid}.")
                 for uid in ("S01", "S02", "S03", "Q21-STEM", "Q21-A", "Q22-D", "Q23-A")]
        units[0]["text"] = req["source"]["source_sentence"]
        catalog = {"units": units, "record_sha256": "b" * 64}
        with patch.object(evidence, "prepared_article", return_value=catalog):
            return inventory(fixture.repo, fixture.state, manifest)

    def test_inventory_scans_each_message_once_per_heading_mode(self):
        intro = "先看条件。🍃\n"
        texts = [
            intro + "S01：甲。第22题我在想。第2句我改了。\nQ21-A：第一项。\nQ21-B：第二项。\nS03：丙。",
            "换一轮。\nS03：新的末句。\nS01：新的首句。",
        ]
        with patch.object(evidence, "UNIT_HEADING", wraps=evidence.UNIT_HEADING) as headings:
            doc, _ = self.frozen(texts)
        self.assertEqual(headings.finditer.call_count, 4)
        first, second = [row["sections"] for row in doc["turns"]]
        self.assertEqual(list(first), ["Q21", "Q22", "S01", "S02", "S03"])
        self.assertEqual([s["text"] for s in first["Q21"]], [intro, "Q21-A：第一项。\n", "Q21-B：第二项。\n"])
        self.assertEqual(first["Q22"][-1]["text"], "第22题我在想。第2句我改了。\n")
        self.assertEqual(first["S01"][-1]["text"], "S01：甲。第22题我在想。")
        self.assertEqual(first["S02"][-1]["text"], "第2句我改了。\n")
        self.assertEqual(list(second), ["S01", "S03"])
        for text, sections in zip(texts, (first, second)):
            for spans in sections.values():
                for row in spans:
                    start, end = row["utf8_range"]
                    self.assertEqual(text.encode()[start:end].decode(), row["text"])

    def test_numbered_lists_keep_the_order_of_this_article(self):
        text = "前提。\n1\\. 第21题，第一处\n2\\. 中间一处\n3\\. 最后一处"
        parts = evidence._chapter(text, "Q22-D", ["Q21", "Q22", "Q23"], inline=True)
        self.assertEqual([text[a:b] for a, b in parts], ["前提。\n", "2\\. 中间一处\n"])
        self.assertEqual(evidence._chapter(text, "Q22", ["Q23", "Q21", "Q22"]), [(0, len(text))])
        self.assertEqual(evidence._chapter(text, "S02", []), [(0, len(text))])

    def test_missing_and_single_labels_keep_the_full_message(self):
        for text, uid in [("Q21-A：甲\nQ21-B：乙", "Q21"), ("S01：甲\nS02：乙", "S03"),
                          ("第一句：甲\n第十一十句：近似标题\nS02extra：续文", "S01")]:
            with self.subTest(text=text):
                self.assertEqual(evidence._chapter(text, uid, [], inline=True), [(0, len(text))])
        self.assertEqual(evidence._chapter("", "S01", []), [])

    def test_project_still_uses_learner_offsets_and_excludes_assets_and_restricted_text(self):
        text = ("# Applications mentioned by the user:\nQ21: App heading\n## My request:\n"
                "开头。\nQ21-A：保留。<image name='fixture'></image>后半句。\n"
                "Q22-D：authorization: synthetic\nQ23-A：无关。")
        _, reader = self.frozen([text])
        pid, = reader.packages
        ref = message_ref(reader.packages[pid], 0, reader.conversations[pid][0])

        def selected(uid):
            result = reader.project({"_resolved_evidence": [ref], "event": {"unit_id": uid}}, "", 2048)
            user = [row for row in result[0] if row["role"] == "user"]
            for row in user:
                left, right = row["utf8_range"]
                self.assertEqual(text.encode()[left:right].decode(), row["text"])
            return "".join(row["text"] for row in user), result[2]

        scoped, errors = selected("Q21-A")
        self.assertEqual(scoped.strip(), "开头。\nQ21-A：保留。后半句。")
        self.assertNotIn("restricted_text", errors)
        restricted, errors = selected("Q22-D")
        self.assertNotIn("authorization", restricted)
        self.assertIn("restricted_text", errors)
