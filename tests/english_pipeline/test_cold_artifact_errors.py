"""Exercise finalization only. All roots, artifacts and registration outcomes live in memory."""
from itertools import combinations, product
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from english_pipeline import cold_storage as cold
from english_pipeline.errors import ValidationError


class ColdArtifactErrorTests(TestCase):
    def setUp(self):
        self.calls = []
        self.checks = []
        self.failures = {}
        self.outputs = {}
        self.bodies = []
        self.result = object()
        self.parent = []
        token = cold._active.set(self.parent)
        self.addCleanup(cold._active.reset, token)
        self.enterContext(patch.object(cold, "ensure_output", self.check))
        self.enterContext(patch.object(cold, "_central", return_value=SimpleNamespace(register_tree=self.register)))

    def check(self, root):
        self.checks.append(root)
        return PurePosixPath("physical", root.name) if root.name == "B" else root

    def register(self, root, *, subject, purpose, aliases):
        self.calls.append((root, subject, purpose, aliases, cold._active.get()))
        if root.name in self.failures:
            raise self.failures[root.name]

    @cold.cold_artifacts("example")
    def produce(self, names, error=None):
        self.bodies.append(names)
        queue = cold._active.get()
        queue.append((PurePosixPath("unmanaged"), "legacy", "unmanaged", False))
        for name in names:
            self.outputs[name] = name.encode()
            queue.append((PurePosixPath("logical", name), "batch", name, True))
        if error is not None:
            raise error
        return self.result

    def test_all_failure_subsets_preserve_the_primary_error_and_visit_each_root_once(self):
        for names, partial in product(("AB", "ABC"), (False, True)):
            for size in range(len(names) + 1):
                for failed in combinations(names, size):
                    with self.subTest(roots=names, failed=failed, partial=partial):
                        self.calls.clear()
                        self.checks.clear()
                        self.bodies.clear()
                        self.outputs.clear()
                        self.failures = {key: OSError("fault-" + key) for key in failed}
                        original = RuntimeError("unfinished") if partial else None
                        if partial or failed:
                            expected = RuntimeError if partial else ValidationError
                            with self.assertRaises(expected) as caught:
                                self.produce(names, original)
                            primary = caught.exception
                            if partial:
                                self.assertIs(primary, original)
                            else:
                                self.assertIs(primary.__cause__, self.failures[failed[0]])
                                self.assertIn("logical/" + failed[0], str(primary))
                            notes = getattr(primary, "__notes__", [])
                            extra = failed if partial else failed[1:]
                            self.assertEqual(len(notes), len(extra))
                            for key, note in zip(extra, notes):
                                self.assertIn("logical/" + key, note)
                                self.assertIn(str(self.failures[key]), note)
                        else:
                            self.assertIs(self.produce(names), self.result)
                        self.assertEqual(self.bodies, [names])
                        self.assertEqual(self.outputs, {key: key.encode() for key in names})
                        self.assertEqual([r.name for r in self.checks], list(names))
                        self.assertEqual([r.name for r, *_ in self.calls], list(names))
                        self.assertIs(cold._active.get(), self.parent)
                        for root, subject, purpose, aliases, parent in self.calls:
                            self.assertEqual(subject, "english")
                            self.assertEqual(purpose, "example:batch:partial" if partial else "example:batch")
                            self.assertEqual(aliases, ["logical/B"] if root.name == "B" else [])
                            self.assertIs(parent, self.parent)

    def test_first_cause_survives_mixed_errors_and_an_explicit_retry_keeps_the_same_identity(self):
        for error_type in (OSError, ValueError, RuntimeError, ValidationError):
            with self.subTest(error_type=error_type.__name__):
                self.calls.clear()
                self.bodies.clear()
                first = error_type("first")
                self.failures = {"A": first, "B": LookupError("second")}
                with self.assertRaises(ValidationError) as caught:
                    self.produce("ABC")
                self.assertIs(caught.exception.__cause__, first)
                self.assertEqual(len(self.calls), 3)
                self.assertEqual(self.bodies, ["ABC"])
                self.failures.clear()
                self.assertIs(self.produce("ABC"), self.result)
                self.assertEqual(self.calls[:3], self.calls[3:])
                self.assertEqual(self.bodies, ["ABC", "ABC"])

    def test_business_exit_keeps_its_identity_and_existing_notes(self):
        for error_type in (SystemExit, KeyboardInterrupt, GeneratorExit):
            with self.subTest(error_type=error_type.__name__):
                self.calls.clear()
                self.failures = {"A": OSError("first"), "B": RuntimeError("second")}
                stop = error_type()
                stop.add_note("earlier note")
                with self.assertRaises(error_type) as caught:
                    self.produce("ABC", stop)
                self.assertIs(caught.exception, stop)
                self.assertEqual(stop.__notes__[0], "earlier note")
                self.assertEqual(len(stop.__notes__), 3)
                self.assertEqual([r.name for r, *_ in self.calls], list("ABC"))
                self.assertIs(cold._active.get(), self.parent)

    def test_registration_exit_is_not_wrapped_or_suppressed(self):
        for error_type, earlier in product((SystemExit, KeyboardInterrupt, GeneratorExit), ("", "A", "AB")):
            with self.subTest(error_type=error_type.__name__, earlier=earlier):
                self.calls.clear()
                stop = error_type()
                stop.add_note("already attached")
                self.failures = {name: OSError("fault-" + name) for name in earlier}
                self.failures["C"] = stop
                with self.assertRaises(error_type) as caught:
                    self.produce("ABCD")
                self.assertIs(caught.exception, stop)
                self.assertEqual([r.name for r, *_ in self.calls], list("ABC"))
                self.assertIs(cold._active.get(), self.parent)
                self.assertEqual(stop.__notes__[0], "already attached")
                self.assertEqual(len(stop.__notes__), 1 + len(earlier))
                for name, note in zip(earlier, stop.__notes__[1:]):
                    self.assertIn("logical/" + name, note)

    def test_no_managed_roots_preserve_return_or_business_error(self):
        self.assertIs(self.produce(""), self.result)
        original = ValueError("failed without outputs")
        with self.assertRaises(ValueError) as caught:
            self.produce("", original)
        self.assertIs(caught.exception, original)
        self.assertEqual(self.checks, [])
        self.assertEqual(self.calls, [])
        self.assertIs(cold._active.get(), self.parent)

    def test_nested_boundary_retains_the_inner_cause_and_outer_scope(self):
        self.failures = {"A": OSError("inner"), "X": ValueError("outer")}
        outer_scope = []

        @cold.cold_artifacts("outer")
        def outer():
            queue = cold._active.get()
            outer_scope.append(queue)
            queue.append((PurePosixPath("logical/X"), "report", "X", True))
            self.produce("AB")

        with self.assertRaises(ValidationError) as caught:
            outer()
        self.assertIs(caught.exception.__cause__, self.failures["A"])
        self.assertIn("logical/X", caught.exception.__notes__[0])
        self.assertEqual([(r.name, purpose) for r, _, purpose, *_ in self.calls],
                         [("A", "example:batch"), ("B", "example:batch"), ("X", "outer:report:partial")])
        self.assertIs(self.calls[0][-1], outer_scope[0])
        self.assertIs(self.calls[-1][-1], self.parent)
        self.assertIs(cold._active.get(), self.parent)
