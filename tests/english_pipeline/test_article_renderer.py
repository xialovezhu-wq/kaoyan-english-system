"""The renderer may reuse compiled instructions, but never a lesson's module state."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from english_pipeline import article_figures


SKILL = Path("codex-skill-sources/kaoyan-english-intensive-reading")
SCRIPT = SKILL / "scripts/render_sentence_diagram.py"
SAMPLE = b"""state = []
def identify(value: int):
    state.append(value)
    return project_root(), list(state), 'first'
"""


class ArticleRendererTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        article_figures._cached_renderer_code.cache_clear()
        self.addCleanup(article_figures._cached_renderer_code.cache_clear)
        self.root = Path(directory.name).resolve()
        self.script = self.write_script(self.root, SAMPLE)

    def write_script(self, root, data):
        script = root / SCRIPT
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_bytes(data)
        return script

    def load(self, repo, root=None):
        owner = (root or self.root) / "english_pipeline/article_figures.py"
        with patch.object(article_figures, "__file__", str(owner)):
            return article_figures.native_renderer(repo)

    def test_calls_keep_separate_repo_bindings_globals_and_loader_metadata(self):
        first = self.load(self.root / "repo-a")
        self.assertEqual(first.identify(1), (self.root / "repo-a", [1], "first"))
        second = self.load(self.root / "repo-b")
        self.assertIsNot(first, second)
        self.assertIs(first.identify.__code__, second.identify.__code__)
        self.assertIsNot(first.identify.__globals__, second.identify.__globals__)
        self.assertEqual(second.identify(2), (self.root / "repo-b", [2], "first"))
        self.assertEqual(first.identify(3), (self.root / "repo-a", [1, 3], "first"))
        self.assertIs(first.identify.__annotations__["value"], int)
        self.assertEqual(first.__file__, str(self.script))
        self.assertEqual(first.__spec__.origin, first.__file__)
        self.assertEqual(first.__name__, "english_article_figure")

    def test_same_bytes_in_different_locations_preserve_the_source_filename(self):
        other = self.root / "another"
        path = self.write_script(other, SAMPLE)
        one = self.load(self.root)
        two = self.load(self.root, other)
        self.assertEqual(one.identify.__code__.co_filename, str(self.script))
        self.assertEqual(two.identify.__code__.co_filename, str(path))
        self.assertEqual(article_figures._cached_renderer_code.cache_info().currsize, 1)

    def test_oversized_source_runs_without_displacing_the_cached_script(self):
        initial = self.load(self.root)
        large = SAMPLE + b"#" + b" " * article_figures._MAX_CACHED_RENDERER_BYTES
        self.write_script(self.root, large)
        self.assertEqual(self.load(self.root).identify(1)[2], "first")
        self.write_script(self.root, SAMPLE)
        self.assertIs(initial.identify.__code__, self.load(self.root).identify.__code__)

    def test_same_size_and_timestamp_edits_and_missing_source_take_effect(self):
        before = self.load(self.root)
        stamp = self.script.stat()
        self.script.write_bytes(SAMPLE.replace(b"first", b"other"))
        os.utime(self.script, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(self.script.stat().st_size, stamp.st_size)
        self.assertEqual(self.script.stat().st_mtime_ns, stamp.st_mtime_ns)
        self.assertEqual(self.load(self.root).identify(1)[2], "other")
        self.assertEqual(before.identify(1)[2], "first")
        self.script.rename(self.script.with_suffix(".missing"))
        with self.assertRaises(FileNotFoundError):
            self.load(self.root)

    def test_retries_after_syntax_and_module_initialization_failures(self):
        self.script.write_bytes(b"def invalid(\n")
        with self.assertRaises(SyntaxError):
            self.load(self.root)
        self.script.write_bytes(
            b"from pathlib import Path\n"
            b"if not Path(__file__).with_suffix('.ready').exists():\n"
            b"    raise RuntimeError('try again')\n" + SAMPLE
        )
        with self.assertRaisesRegex(RuntimeError, "try again"):
            self.load(self.root)
        self.script.with_suffix(".ready").touch()
        self.assertEqual(self.load(self.root).identify(1)[1], [1])

    def test_real_renderer_reads_the_current_template_on_each_call(self):
        project = Path(article_figures.__file__).resolve().parents[1]
        self.write_script(self.root, (project / SCRIPT).read_bytes())
        template = self.root / SKILL / "assets/sentence-diagram.html"
        template.parent.mkdir(parents=True)
        template.write_text("first __SENTENCE_DATA__", encoding="utf-8")
        renderer = self.load(self.root)
        path = self.root / "test.html"
        self.assertEqual(renderer.render_sentence({}, path)[1], "first {}")
        template.write_text("other __SENTENCE_DATA__", encoding="utf-8")
        self.assertEqual(renderer.render_sentence({}, path)[1], "other {}")
        self.assertEqual(self.load(self.root).render_sentence({}, path)[1], "other {}")

    def test_warm_renderer_rechecks_translation_protection(self):
        data = {
            "sentence": "Birds sing.",
            "translation": "鸟儿歌唱。",
            "rows": [[["s", "Birds", "鸟儿", "主语"], ["v", "sing", "歌唱", "谓语"]]],
        }
        first = article_figures.native_renderer(self.root)
        self.assertEqual(first.prepare_sentence(data)["translation"], data["translation"])
        second = article_figures.native_renderer(self.root)
        with self.assertRaisesRegex(ValueError, "protected translation"):
            second.prepare_sentence({**data, "translation_protected": True})
