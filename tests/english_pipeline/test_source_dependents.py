import copy
from pathlib import Path
from unittest.mock import patch

from english_pipeline import memory_store
from english_pipeline.errors import ValidationError
from tests.english_pipeline.test_memory_store import MemoryFixture


class SourceDependentsTests(MemoryFixture):
    def add_point(self, key, path):
        record = copy.deepcopy(self.record)
        record.update(key=key, aliases=[])
        episode = record["episodes"][0]
        episode["episode_id"] = "event-" + key
        episode["evidence"][0]["path"] = path.as_posix()
        self.raw_publish(record)

    def lookup(self, *paths):
        return memory_store.source_dependents(self.repo, self.state, list(paths))

    def test_repeated_equivalent_bindings_query_once_and_keep_sorted_union(self):
        first = self.source.relative_to(self.repo)
        second = Path("second.md")
        (self.repo / second).write_bytes(self.source.read_bytes())
        self.add_point("word:zebra", first)
        self.add_point("word:ant", first)
        self.add_point("word:bee", second)
        memory_store.build_memory_projection(self.repo, self.state)
        statements = []
        db, manifest = memory_store.open_memory_projection(self.state)
        self.addCleanup(db.close)
        db.set_trace_callback(statements.append)
        with patch.object(memory_store, "open_memory_projection", return_value=(db, manifest)):
            result = self.lookup(first, second, self.source, first, self.repo / second)
        self.assertEqual(result, ["word:ant", "word:bee", "word:zebra"])
        self.assertEqual(sum("FROM dependencies" in sql for sql in statements), 2)

    def test_same_target_does_not_merge_distinct_reference_paths(self):
        left, right = Path("left.md"), Path("right.md")
        for link in (left, right):
            (self.repo / link).symlink_to(self.source)
        self.add_point("word:left", left)
        self.add_point("word:right", right)
        # Without a file audit only the original path is indexed, not its resolved target.
        memory_store.build_memory_projection(self.repo, self.state, audit_sources=False)
        self.assertEqual(self.lookup(left), ["word:left"])
        self.assertEqual(self.lookup(right), ["word:right"])
        self.assertEqual(self.lookup(right, left, right), ["word:left", "word:right"])
        with self.assertRaisesRegex(ValidationError, "no indexed English memory dependency"):
            self.lookup(left, self.source)

    def test_same_input_is_resolved_again_before_deduplication(self):
        second = self.repo / "second.md"
        second.write_bytes(self.source.read_bytes())
        self.add_point("word:first", self.source.relative_to(self.repo))
        self.add_point("word:second", second.relative_to(self.repo))
        memory_store.build_memory_projection(self.repo, self.state)
        alias = self.repo / "moving-link.md"
        targets = iter((self.source, second))
        resolve = Path.resolve

        def changing_target(path, *args, **kwargs):
            return next(targets) if path == alias else resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", changing_target):
            self.assertEqual(self.lookup(alias, alias), ["word:first", "word:second"])

    def test_unknown_path_still_fails_at_either_end(self):
        self.add_point("word:known", self.source.relative_to(self.repo))
        memory_store.build_memory_projection(self.repo, self.state)
        missing = Path("missing.md")
        for paths in ((missing, self.source), (self.source, self.source, missing)):
            with self.subTest(paths=paths), self.assertRaisesRegex(ValidationError, "no indexed English memory dependency"):
                self.lookup(*paths)
        self.assertEqual(self.lookup(), [])

    def test_later_request_uses_new_projection(self):
        path = self.source.relative_to(self.repo)
        self.add_point("word:first", path)
        memory_store.build_memory_projection(self.repo, self.state)
        self.assertEqual(self.lookup(path, path), ["word:first"])
        self.add_point("word:next", path)
        memory_store.build_memory_projection(self.repo, self.state)
        self.assertEqual(self.lookup(path, path), ["word:first", "word:next"])
