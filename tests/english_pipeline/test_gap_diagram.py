"""Exercise the standalone reading renderer and saved-review replay using synthetic material."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import article_demo as demo, article_workspace as workspace
from english_pipeline.article_figures import native_renderer
from english_pipeline.util import file_sha256


class SentenceBoundary(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.output = self.root / "panel.html"
        self.renderer = native_renderer(self.root)
        self.data = {"sentence": "Birds do not fly.", "translation": "鸟不会飞。",
                     "rows": [[["s", "Birds", "鸟", "subject"], ["v", "do not fly", "不会飞", "predicate"]]]}

    def test_review_withdrawal_checks_the_canonical_article_before_reading_evidence(self):
        repo = self.root / "synthetic" / "repo"
        demo.build_material(repo)
        renderer = native_renderer(repo)
        name = "EXAM-READING-2098-T1"
        question = {"schema": "english-question-diagram-v2", "mode": "review", "source_id": name,
                    "question_id": "Q21", "unlocked_question": name + "/Q21",
                    "options": [{"label": letter, "diagram": None} for letter in "ABCD"],
                    "review": {"tab": "stem", "summary": "Authorized review."}}
        with patch("english_pipeline.question_scope.review_withdrawn", create=True, return_value=True) as check, \
                patch.object(renderer, "review_fragment") as evidence:
            with self.assertRaisesRegex(ValueError, "withdrawn"):
                renderer.question_fragment(question, self.output)
            check.assert_called_once_with(demo.KEY, "Q21", repo=repo)
            evidence.assert_not_called()
            check.return_value = False
            evidence.return_value = "Authorized review."
            fragment = renderer.question_fragment(question, self.output)[1]
            self.assertIn(evidence.return_value, fragment)
            self.assertTrue(fragment.startswith(f"<!--english-question-review {demo.KEY} Q21 "))
            evidence.assert_called_once()
            for key in ("unlocked_question", "review"):
                question.pop(key)
            question["mode"] = "language"
            self.assertNotIn("english-question-review", renderer.question_fragment(question, self.output)[1])

    def test_current_review_replays_but_a_closed_or_changed_review_does_not(self):
        for reason in ("withdrawal", "version"):
            with self.subTest(reason=reason):
                root = self.root / reason / "synthetic"
                repo, page = root / "repo", root / "question.html"
                demo.build_material(repo)
                renderer = native_renderer(repo)
                request = {"schema": "english-question-diagram-v2", "mode": "review", "source_id": demo.KEY,
                           "question_id": "Q21", "unlocked_question": demo.KEY + "/Q21",
                           "options": [{"label": letter, "diagram": None} for letter in "ABCD"],
                           "review": {"tab": "stem", "summary": "Synthetic review."}}
                receipt = {}
                renderer.render(request, page, delivery=receipt)
                original = page.read_bytes()
                self.assertEqual(receipt["revision_sha256"], file_sha256(page))
                argv = ["diagram", "--reuse-lesson", "--output", str(page)]
                with patch.object(sys, "argv", argv), patch("english_pipeline.lesson_preview.lesson_url",
                        return_value=("http://127.0.0.1/example", file_sha256(page))) as preview:
                    stdout = StringIO()
                    with redirect_stdout(stdout):
                        renderer.main()
                    self.assertEqual(json.loads(stdout.getvalue())["revision_sha256"], receipt["revision_sha256"])
                    preview.assert_called_once()
                    if reason == "withdrawal":
                        opened = workspace.apply(repo, root, demo.conversation(root, 0),
                            {"operation": "open", "operation_id": "read", "entity_key": demo.KEY, "active_unit_id": "Q21"})
                        ctx = demo.conversation(root, 0, [("user", "stop", "先不要讲这道题")])
                        workspace.apply(repo, root, ctx, dict(
                            operation="patch", operation_id="withdraw", entity_key=demo.KEY, **workspace.scope(opened),
                            expected_revision=opened["revision"], changes=[dict(unit="Q21", role="protect")]))
                    else:
                        demo.build_material(repo, sentences=["The synthetic article changed."])
                    with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as refused:
                        renderer.main()
                    self.assertEqual(refused.exception.code, 2)
                    preview.assert_called_once()
                    self.assertEqual(page.read_bytes(), original)
