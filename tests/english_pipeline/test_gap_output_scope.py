"""Only a single output may be routed. Mixed trees remain untouched."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import cold_storage as cold
from english_pipeline.errors import ValidationError


class OutputScopeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state = root / "intake"
        self.state.mkdir()
        self.enterContext(patch.object(cold, "PRODUCTION_STATE_ROOT", self.state))
        self.checked = self.enterContext(patch.object(
            cold, "ensure_output", side_effect=AssertionError("must stop before touching the volume")
        ))

    def test_mixed_roots_never_reach_allocation_or_legacy_copy(self):
        for suffix in ("", "web-review", "views"):
            path = self.state / suffix
            path.mkdir(exist_ok=True)
            marker = path / "live-fixture"
            marker.write_bytes(b"unchanged")
            for explicit in (False, True):
                with self.subTest(suffix=suffix, explicit=explicit):
                    with self.assertRaisesRegex(ValidationError, "mixed"):
                        cold.cold_directory(path, "bundles", "unit", explicit=explicit)
            with self.assertRaisesRegex(ValidationError, "mixed"):
                cold._relocate_legacy(path, "bundles", "unit")
            self.assertFalse(path.is_symlink())
            self.assertEqual(marker.read_bytes(), b"unchanged")
        self.checked.assert_not_called()

    def test_fixture_and_worktree_aliases_cannot_hide_a_mixed_root(self):
        alias = self.state.parent / "single"
        alias.symlink_to(self.state / "web-review")
        with patch.object(cold, "COLD_ROOT", self.state.parent / "fake-volume"):
            for path in (self.state, self.state / "views", self.state / "web-review", alias):
                with self.subTest(path=path), self.assertRaisesRegex(ValidationError, "mixed"):
                    cold._require_logical_scope(path)
        self.checked.assert_not_called()

    def test_scoped_work_does_not_require_an_existing_parent(self):
        for suffix in ("web-review/bundles/example", "web-review/reviews/one/2099-12-31",
                       "views/2099-12-31/completed", "vocab-handoffs/source/item",
                       "local-authoring/one", "formal-model-review/one"):
            cold._require_logical_scope(self.state / suffix)
        self.assertEqual(list(self.state.iterdir()), [])
        self.checked.assert_not_called()
