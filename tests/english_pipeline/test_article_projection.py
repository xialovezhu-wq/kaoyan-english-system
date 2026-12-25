"""Article projection must respect scope changes without reordering the source."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import article_demo as demo, article_workspace as workspace


class ArticleProjectionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "synthetic"
        self.repo = self.root / "repo"
        demo.build_material(self.repo)
        self.ctx = demo.conversation(self.root, 0)
        self.initial = workspace.apply(self.repo, self.root, self.ctx, {
            "entity_key": demo.KEY, "operation": "open", "operation_id": "initial",
            "active_unit_id": "S03", "originals": ["S03", "S01", "S03"],
        })

    def project(self, **kwargs):
        return workspace.project(self.repo, self.root, demo.KEY, **kwargs)

    def release(self):
        return workspace.apply(self.repo, self.root, self.ctx, {
            "entity_key": demo.KEY, "operation": "patch", "operation_id": "release",
            **workspace.scope(self.initial), "expected_revision": self.initial["revision"],
            "originals": ["Q21", "S02"], "changes": [{"unit": "S03", "role": "focus"}],
        })

    def test_full_keeps_positions_but_omits_hidden_questions(self):
        epoch = self.initial["access_epoch"]
        rev = self.initial["revision"]
        for params in ({}, {"epoch": epoch}, {"since": rev}, {"since": -1, "epoch": epoch},
                       {"since": 0, "epoch": epoch}, {"since": rev + 1, "epoch": epoch}):
            with self.subTest(params=params):
                page = self.project(**params)
                self.assertTrue(page["full"])
                self.assertEqual(page["active_unit_id"], "S03")
                self.assertEqual([s["id"] for s in page["sections"]], ["S01", "S02", "S03"])
                self.assertEqual(page["sections"][1], {
                    "id": "S02", "paragraph_id": "P01", "stage": "before_translation", "blocks": [],
                })
                body = json.dumps(page)
                for hidden in ("Although the garden", "Q21", "Which detail", "The chair."):
                    self.assertNotIn(hidden, body)

    def test_delta_includes_new_permissions_and_changed_section_in_source_order(self):
        previous = {"since": self.initial["revision"], "epoch": self.initial["access_epoch"]}
        unchanged = self.project(**previous)
        self.assertFalse(unchanged["full"])
        self.assertEqual(unchanged["sections"], [])
        saved = self.release()
        delta = self.project(**previous)
        self.assertFalse(delta["full"])
        self.assertEqual(delta["content_hash"], saved["content_hash"])
        self.assertEqual([s["id"] for s in delta["sections"]], ["S02", "S03", "Q21"])
        self.assertIn("Although the garden", delta["sections"][0]["text"])
        question = delta["sections"][-1]
        self.assertEqual(question["tabs"]["STEM"], "Which detail is mentioned?")
        self.assertEqual(question["blocks"], [])
        self.assertNotIn("SYN-PRIVATE-EXPLANATION", json.dumps(delta))
        self.assertEqual(self.project(meta_only=True)["focus_anchors"], ["S03", "S01", "Q21", "S02"])
        self.assertEqual(self.project(since=saved["revision"], epoch=saved["access_epoch"])["sections"], [])

    def test_reset_rejects_old_epoch_and_old_revision_even_with_new_epoch(self):
        saved = self.release()
        reset = workspace.apply(self.repo, self.root, self.ctx, {
            "entity_key": demo.KEY, "operation": "reset", "operation_id": "reset",
            **workspace.scope(saved), "expected_revision": saved["revision"],
            "new_source_version": saved["source_version"], "active_unit_id": "S02",
        })
        self.assertNotEqual(reset["access_epoch"], saved["access_epoch"])
        for epoch in (saved["access_epoch"], reset["access_epoch"]):
            with self.subTest(epoch=epoch):
                page = self.project(since=saved["revision"], epoch=epoch)
                self.assertTrue(page["full"])
                self.assertEqual(page["active_unit_id"], "S02")
                self.assertEqual([s["id"] for s in page["sections"]], ["S01", "S02", "S03"])
                self.assertEqual(["text" in s for s in page["sections"]], [False, True, False])
                self.assertNotIn("Which detail", json.dumps(page))

    def test_projection_preserves_input_manifests_and_source(self):
        with workspace.database(self.root, demo.KEY) as db:
            state = workspace.head(db)
        article = workspace.verified(self.repo, self.root, state)
        original = deepcopy((state, article))
        with patch.object(workspace, "head", return_value=state), patch.object(workspace, "verified", return_value=article):
            self.project()
            self.project(since=state["revision"], epoch=state["access_epoch"])
            self.assertEqual(self.project(meta_only=True)["focus_anchors"], ["S03", "S01"])
        self.assertEqual((state, article), original)
