"""Read-only finite-domain checks. Run with python -m unittest tests.proofs.archive.

All paths below are synthetic. The in-memory tree exposes no mutation methods.
No writer, archive workflow, cleanup routine or publisher runs in these checks.
"""
from __future__ import annotations

import io
import unittest
from copy import deepcopy
from itertools import combinations, product
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest.mock import patch

from english_pipeline import archive, backlog, cli, display_assets, packages
from english_pipeline.errors import IdempotencyConflict, ValidationError
from english_pipeline.util import bytes_sha256, canonical_bytes, object_sha256


DAY = "2030-01-01"
PACKAGES = tuple("EN-PKG-20300101-" + letter * 16 for letter in "AB")
ROLES = ("question_image", "solution_image", "explanation_image",
         "user_work_image", "source_article_image", "other_attachment")


def subsets(values):
    for size in range(len(values) + 1):
        yield from combinations(values, size)


def memory_path(files, *, allow_scan=False):
    """Map POSIX names to fixture bytes. Resolve only literal, link-free paths."""
    class Node(PurePosixPath):
        def resolve(self, strict=False):
            if strict and not self.exists():
                raise FileNotFoundError(str(self))
            return self

        def expanduser(self):
            return self

        def is_symlink(self):
            return False

        def is_file(self):
            return str(self) in files

        def is_dir(self):
            return any(name.startswith(str(self) + "/") for name in files)

        def exists(self):
            return self.is_file() or self.is_dir()

        def stat(self):
            return SimpleNamespace(st_size=len(files[str(self)]))

        def read_text(self, encoding="utf-8"):
            return files[str(self)].decode(encoding)

        def open(self, mode="r", encoding="utf-8"):
            if not self.is_file():
                raise FileNotFoundError(str(self))
            if mode == "rb":
                return io.BytesIO(files[str(self)])
            if mode == "r":
                return io.StringIO(self.read_text(encoding))
            raise AssertionError("read-only fixture")

        def rglob(self, pattern):
            if not allow_scan:
                raise AssertionError("an exact lookup must not enumerate the volume")
            entries = set()
            for name in files:
                entry = Node(name)
                while entry != self and entry.is_relative_to(self):
                    if entry.match(pattern):
                        entries.add(entry)
                    entry = entry.parent
            return iter(sorted(entries))

    return Node


def archived_example():
    """Minimal legacy receipt with two messages and one descriptor per role."""
    pid = PACKAGES[0]
    files = {}
    node = memory_path(files)
    repo, volume = node("/example/repo"), node("/example/volume")
    package = volume / "sealed" / DAY / pid
    sentinel = canonical_bytes({"volume_name": "example", "volume_uuid": "synthetic"})
    files[str(volume / "sentinel.json")] = sentinel
    contract = archive.VolumeContract(
        archive_root=volume, subject_relative_root=node("sealed"),
        sentinel_relative_path=node("sentinel.json"), sentinel_sha256=bytes_sha256(sentinel),
        volume_name="example", volume_uuid="synthetic", rejected_mount_path=node("/example/other"),
    )
    messages = [{"sequence": 1, "role": "user", "content": "First line."},
                {"sequence": 2, "role": "assistant", "content": "Second line."}]
    components = {}
    attachments = []

    def component(name, role, data):
        files[str(package / name)] = data
        components[name] = {"role": role, "bytes": len(data), "sha256": bytes_sha256(data)}

    component("conversation.json", "conversation", canonical_bytes({"messages": messages}))
    component("source.json", "source_identity", canonical_bytes({"schema_version": packages.SOURCE_SCHEMA_VERSION}))
    for index, role in enumerate(ROLES):
        name = f"attachments/{index}.bin"
        component(name, role, f"synthetic body {index}".encode())
        attachments.append(dict(components[name], path=name, attachment_id=f"ATT-{index+1:03d}"))
    core = {"schema_version": packages.PACKAGE_SCHEMA_VERSION, "subject": "english",
            "study_date": DAY, "package_id": pid, "files": components}
    package_digest = object_sha256(core)
    manifest = canonical_bytes(dict(core, package_canonical_sha256=package_digest,
                                    formal_write_count=0, background_processing="none", attachments=attachments))
    files[str(package / "manifest.json")] = manifest
    files[str(package / "receipt.json")] = canonical_bytes({
        "schema_version": packages.LEGACY_PACKAGE_RECEIPT_SCHEMA_VERSION, "package_id": pid,
        "package_sha256": package_digest, "manifest_sha256": bytes_sha256(manifest)})
    locator = archive._render_locator(
        package_id=pid, formal_ids=[], archive_relative_path=str(package.relative_to(volume)),
        manifest_sha256=bytes_sha256(manifest), package_sha256=package_digest,
        verified_at=DAY + "T08:00:00Z", retrieval_keys=[pid, DAY])
    files[str(repo / "wiki/raw_archives" / (pid + ".md"))] = locator.encode()
    return repo, contract, files, messages, attachments


def scoped_scan(pid, folder, suffix, managed, other):
    """One managed article and one independent formal document."""
    foreign = next(p for p in PACKAGES if p != pid)
    files = {}
    node = memory_path(files, allow_scan=True)
    repo = node("/example/repo")
    local = repo / "intake/packages" / DAY / pid
    host = repo / "articles/current.md"
    note = repo / folder / ("history." + suffix)
    mount = str(archive.T9_ARCHIVE_ROOT)
    texts = {
        "clean": "No links.",
        "foreign": f"{mount}/old/{foreign}/source.json",
        "own": f"{mount}/current/{pid}/source.json",
        "temporary": str(local / "source.json"),
        "relative": str(local.relative_to(repo) / "source.json"),
    }
    files[str(host)] = texts[managed].encode()
    files[str(note)] = texts[other].encode()
    plan = {"package_id": pid, "temporary_package_path": str(local)}
    with patch.object(display_assets, "Path", node):
        return display_assets._scan_package_references(repo, local, plan, [host])


class ArchiveProperties(unittest.TestCase):
    def test_reference_scope(self):
        # Provenance in another document is legitimate. A managed host must
        # remain portable even if its archive link names a different package.
        kinds = ("clean", "foreign", "own", "temporary", "relative")
        cases = product(PACKAGES, ("articles", "raw", "bank", "review", "wiki"),
                        ("md", "json", "csv"), kinds, kinds)
        for pid, directory, suffix, managed, other in cases:
            with self.subTest(pid=pid, folder=directory, suffix=suffix, host=managed, other=other):
                result = scoped_scan(pid, directory, suffix, managed, other)
                offending = set()
                if managed != "clean":
                    offending.add("articles/current.md")
                if other not in ("clean", "foreign"):
                    offending.add(f"{directory}/history.{suffix}")
                self.assertEqual(result["status"], "FAIL" if offending else "PASS")
                self.assertEqual({v["host_markdown_relative_path"] for v in result["violations"]},
                                 offending)

    def test_reopen_returns_only_requested_content(self):
        repo, contract, files, messages, attachments = archived_example()
        original = files.copy()

        def read(**kw):
            return archive.reopen_archived_package(repo, package_id=PACKAGES[0], contract=contract, **kw)

        for selection, roles in product((None, (), (1,), (2,), (1, 2), (2, 1)), (None, *subsets(ROLES))):
            options = {}
            if selection is not None:
                options["message_sequences"] = list(selection)
            if roles is not None:
                options["attachment_roles"] = list(roles)
            with self.subTest(**options):
                result = read(**options)
                self.assertEqual(result["selected_messages"], [messages[i-1] for i in selection or ()])
                expected = []
                for row in attachments:
                    if row["role"] in (roles or ()):
                        expected.append(dict(row, content_returned=False,
                            protected=row["role"] in {"solution_image", "explanation_image"},
                            archive_relative_path=f"sealed/{DAY}/{PACKAGES[0]}/{row['path']}"))
                self.assertEqual(result["selected_attachments"], expected)
                self.assertFalse(result["whole_volume_scanned"])
                self.assertEqual(result["formal_write_count"], 0)
        for options in ({"message_sequences": [0]}, {"message_sequences": [1, 3]},
                        {"attachment_roles": ["solution_image", "unclassified"]}):
            with self.subTest(**options), self.assertRaises(ValidationError):
                read(**options)
        self.assertEqual(files, original)

    def test_package_outcomes_are_scoped_and_order_independent(self):
        # Fold the most restrictive decision per package, regardless of order.
        actions = {
            "created": ("applied", "master_bank_insert"),
            "updated": ("applied", "master_bank_update"),
            "curated": ("applied", "learning_event_append"),
            "already_current": ("skipped", "master_bank_update"),
            "duplicate": ("skipped", "skip_duplicate"),
            "needs_user": ("needs_user", "needs_user"),
            "failed": ("failed", "master_bank_insert"),
        }
        choices = list(product(actions, ((PACKAGES[0],), (PACKAGES[1],), PACKAGES)))
        for size in range(4):
            for sample in product(choices, repeat=size):
                tags = {pid: set() for pid in PACKAGES}
                rows = []
                for label, refs in sample:
                    for pid in refs:
                        tags[pid].add(label)
                    result, kind = actions[label]
                    rows.append({"result": result, "action_type": kind,
                                 "resolved_evidence": [{"package_id": pid} for pid in refs]})
                recorded, outcomes = {}, {}
                for pid, labels in tags.items():
                    blocking = next((key for key in ("failed", "needs_user") if key in labels), None)
                    recorded[pid] = blocking or ("completed" if labels else "incomplete")
                    outcomes[pid] = [blocking] if blocking else sorted(labels) or ["incomplete"]
                receipt = {"action_results": rows, "package_dispositions": recorded}
                self.assertEqual(archive._terminal_outcomes_from_writer(receipt, list(PACKAGES)),
                                 (recorded, outcomes), sample)
                for pid in PACKAGES:
                    wrong = "incomplete" if recorded[pid] == "completed" else "completed"
                    altered = dict(receipt, package_dispositions={**recorded, pid: wrong})
                    with self.assertRaises(ValidationError, msg=(pid, sample)):
                        archive._terminal_outcomes_from_writer(altered, list(PACKAGES))

    def test_retry_selects_one_matching_pair(self):
        statuses = ("completed", "needs_user", "incomplete", "failed")
        for size in range(4):
            for states in product(statuses, repeat=size):
                rows = [{"disposition": status, "manifest_path": f"manifest-{i}",
                         "receipt_path": f"receipt-{i}"} for i, status in enumerate(states)]
                result = backlog._closeout_for_archive_pending(
                    PurePosixPath("/example"), {"trusted_closeouts": rows})
                eligible = [i for i, state in enumerate(states) if state == "completed"]
                expected = (f"manifest-{eligible[-1]}", f"receipt-{eligible[-1]}") if eligible else None
                self.assertEqual(tuple(map(str, result)) if result else None, expected, states)

    def test_first_pending_component_controls_resume(self):
        # An archive for the other package cannot satisfy this one's checkpoint.
        for flags in product((False, True), repeat=5):
            memory_pending, native_pending, missing_support, display, locator = flags
            for archive_row in (None, *PACKAGES):
                files = {}
                node = memory_path(files)
                state = node("/example/state")
                pid = PACKAGES[0]
                rid = "EN-RECEIPT-" + "1" * 16
                writer = {"receipt_id": rid}
                if memory_pending:
                    files[str(state / "memory/enabled.json")] = canonical_bytes({"enabled": True})
                    files[str(state / "memory/lifecycle.json")] = canonical_bytes(
                        {"pending_transactions": {rid: {}}})
                if native_pending:
                    writer["local_quality_policy"] = "native_teaching_readback_v1"
                files[str(state / "writer")] = canonical_bytes(writer)
                manifest = {"schema_version": "english_nightly_manifest_v2"}
                if missing_support:
                    manifest = {
                        "schema_version": "english_nightly_manifest_v3",
                        "postformal_contract_version": "sentence-support-v1",
                        "required_postformal_closures": ["sentence_support"],
                        "sentence_support_history_scope": {"mode": "full_local_date",
                            "selected_package_ids": [pid], "all_local_package_ids": [pid]},
                    }
                files[str(state / "manifest")] = canonical_bytes(manifest)
                if display:
                    files[str(state / "receipts/display-assets" / DAY / (pid + ".json"))] = b"{}"
                if locator:
                    files[str(state / "locator")] = b"locator"
                if archive_row:
                    files[str(state / "receipts/archive" / DAY / "batch.json")] = canonical_bytes({
                        "package_results": [{"package_id": archive_row, "locator_path": str(state / "locator")}]})
                closeout = {"batch_id": "batch", "receipt_id": rid,
                            "manifest_path": str(state / "manifest"), "receipt_path": str(state / "writer")}
                # The frontier routes recovery. Presence here is not a verification receipt.
                gaps = ((memory_pending, "formal_transaction"), (native_pending, "native_readback"),
                        (missing_support, "support_refresh"), (not display, "display_assets"),
                        (archive_row != pid, "archive"), (not locator, "locator"))
                expected = next((name for missing, name in gaps if missing), "cleanup")
                with self.subTest(flags=flags, archived=archive_row), patch.object(backlog, "Path", node):
                    before = files.copy()
                    self.assertEqual(backlog._pending_component_for_closeout(state, DAY, pid, closeout), expected)
                    self.assertEqual(files, before)

    def test_existing_archive_intent_pins_membership_and_evidence(self):
        # Exercise only the readback branch for a pre-existing modern intent.
        files = {}
        node = memory_path(files)
        state = node("/example/state")
        manifest, writer = state / "manifest", state / "writer"
        path = state / "archive-intents" / DAY / "batch.json"
        first, second = PACKAGES
        evidence = {"receipt_sha256": "display"}
        support = {"record_sha256": "support"}
        intent = {
            "schema_version": "english_archive_intent_v1", "batch_id": "batch",
            "manifest_sha256": bytes_sha256(b"manifest"), "writer_receipt_sha256": bytes_sha256(b"writer"),
            "completed_package_ids": [first], "retained_package_ids": [second],
            "display_closures": [evidence], "sentence_support_status": "closed",
            "sentence_support_refresh": {"index_snapshot_sha256": "index"},
            "sentence_support_closures": [support], "verified_at": DAY + "T08:00:00Z",
        }
        files[str(path)] = canonical_bytes(intent)
        for bits in product((False, True), repeat=6):
            change_manifest, change_writer, swap, change_display, change_index, change_support = bits
            done, waiting = (second, first) if swap else (first, second)
            files[str(manifest)] = b"new" if change_manifest else b"manifest"
            files[str(writer)] = b"new" if change_writer else b"writer"
            options = dict(
                completed_package_ids=[done], retained_package_ids=[waiting],
                display_closures={done: {"receipt_sha256": "new"} if change_display else evidence},
                sentence_support_status="closed",
                sentence_support_refresh={"index_snapshot_sha256": "new" if change_index else "index"},
                sentence_support_closures={done: {"record_sha256": "new"} if change_support else support},
            )
            arguments = (state, {"study_date": DAY, "batch_id": "batch"}, manifest, writer)
            with self.subTest(changes=bits):
                before = files.copy()
                if any(bits):
                    with self.assertRaises(IdempotencyConflict):
                        archive._archive_intent(*arguments, **options)
                else:
                    self.assertEqual(archive._archive_intent(*arguments, **options), (path, intent))
                self.assertEqual(files, before)

    def test_retry_identity_depends_on_evidence_and_cleanup_membership(self):
        def basis(receipt, cleaned):
            return archive._archive_publication_basis(receipt, list(cleaned))

        rows = [{"package_id": pid, "package_sha256": "package-" + pid,
                 "archive_manifest_sha256": "manifest", "tree_sha256": "tree",
                 "display_asset_closure": {"receipt_sha256": "display"},
                 "sentence_support_closure": {"record_sha256": "support"}}
                for pid in PACKAGES]
        receipt = {"manifest_sha256": "batch", "writer_receipt_sha256": "writer",
                   "package_results": rows}
        observed = []
        for cleaned in subsets(PACKAGES):
            initial = basis(receipt, cleaned)
            self.assertNotIn(initial, observed)
            observed.append(initial)
            retry = deepcopy(receipt)
            retry["verified_at"] = "later"
            retry["package_results"].reverse()
            for row in retry["package_results"]:
                row["copy_status"] = "idempotent_noop"
            self.assertEqual(initial, basis(retry, reversed(cleaned)))
            paths = [("manifest_sha256",), ("writer_receipt_sha256",)]
            for i in (0, 1):
                for key in ("package_sha256", "archive_manifest_sha256", "tree_sha256"):
                    paths.append(("package_results", i, key))
                paths.extend([("package_results", i, "display_asset_closure", "receipt_sha256"),
                              ("package_results", i, "sentence_support_closure", "record_sha256")])
            for path in paths:
                changed = deepcopy(receipt)
                target = changed
                for name in path[:-1]:
                    target = target[name]
                target[path[-1]] = "different"
                self.assertNotEqual(initial, basis(changed, cleaned), path)

    def test_command_defaults_keep_preview_and_reopen_bounded(self):
        parse = cli.build_parser().parse_args
        self.assertFalse(parse(["run-backlog", "--plan", "example"]).apply)
        self.assertFalse(parse(["apply-nightly", "--manifest", "m", "--actions", "a"]).apply)
        reopen = parse(["reopen-archive", "--package-id", PACKAGES[0]])
        self.assertEqual((reopen.message_sequence, reopen.attachment_role), ([], []))
        for keep, send in product((False, True), repeat=2):
            args = ["archive-nightly", "--manifest", "m", "--writer-receipt", "r"]
            if keep:
                args.append("--retain-local")
            if send:
                args.append("--retry-publication")
            options = parse(args)
            self.assertEqual((options.retain_local, options.retry_publication), (keep, send))


if __name__ == "__main__":
    unittest.main()
