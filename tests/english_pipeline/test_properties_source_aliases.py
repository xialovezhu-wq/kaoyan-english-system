"""Generated article identity and completion properties over isolated source packages."""
from itertools import product
from os import scandir
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from english_pipeline import article_demo as demo, reading_preparation as reading
from english_pipeline.archive import VolumeContract, write_and_verify_locator
from english_pipeline.errors import SourceHashMismatch, ValidationError
from english_pipeline.packages import complete_article_packages, create_conversation_package
from english_pipeline.sources import resolve_article_source
from english_pipeline.util import atomic_write_json, file_sha256, load_json
from english_pipeline.vocab_handoff import create_vocab_handoff
from tests.english_pipeline.cold_fixture import install_cold_fixture


DAYS = ("2026-10-06", "2026-10-07")
NAMES = (demo.KEY, "EXAM-READING-2098-T1")


def files(root):
    # Build relative keys during traversal, but reread every file on each check.
    snapshot = {}

    def visit(directory, relative):
        with scandir(directory) as entries:
            for entry in entries:
                path = relative / entry.name
                if entry.is_dir(follow_symlinks=False):
                    visit(entry.path, path)
                elif entry.is_file():
                    with open(entry.path, "rb") as stream:
                        snapshot[path] = stream.read()

    if root.is_dir():  # An absent export tree has no files, as with rglob().
        visit(root, Path())
    return snapshot


class SourceAliasProperties(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        install_cold_fixture(self, self.root)
        self.repo = self.root / "synthetic/repo"
        demo.build_material(self.repo)
        self.article = "articles/synthetic-1.md"
        self.version = resolve_article_source(self.repo, self.article)["source_hash"]
        self.sentences = {1: load_json(demo.FIXTURE)["sentences"][0], 2: "A clock stood on the shelf."}

    def capture(self, state, name, tag, *, day=DAYS[0], version=None, article=1):
        source = dict(source_id=name, source_hash=self.version if version is None else version,
                      source_article=f"articles/synthetic-{article}.md", source_kind="article",
                      answer_exposure="answer_free", sentence_id="S01", source_sentence=self.sentences[article])
        request = dict(idempotency_key=tag, segment_key=tag, thread_ref=f"fixture:{tag}",
                       occurred_at=f"{day}T09:00:00+08:00", source=source,
                       conversation=[dict(role="user", content="An original synthetic observation.")])
        return create_conversation_package(state, request)

    def complete(self, state, name, **kwargs):
        return complete_article_packages(state, source_id=name, repo_root=state.parent,
                                         idempotency_key=f"finish-{state.name}", **kwargs)

    def test_both_names_reopen_the_exact_prepared_units_and_reject_stale_versions(self):
        output = self.repo / reading.DEFAULT_OUTPUT
        original = files(self.repo)
        checked = 0
        for number, primary in enumerate((demo.KEY, demo.OTHER), 1):
            alias = f"EXAM-READING-2098-T{number}"
            record = load_json(output / "articles" / f"{primary}.json")
            self.assertEqual(record["reference_id"], alias)
            self.assertEqual(record["units"][0]["text"], self.sentences[number])
            self.assertEqual(len(record["units"]), {1: 8, 2: 6}[number])
            self.assertNotIn("SYN-PRIVATE-EXPLANATION", str(record))
            for name, prefix in product((primary, alias), ("", "sha256:")):
                with self.subTest(name=name, prefix=prefix):
                    pin = dict(repo_root=self.repo, source_id=name, source_hash=prefix + record["source_hash"],
                               record_sha256=record["record_sha256"])
                    self.assertEqual(reading.query(output, **pin), record)
                    for expected in record["units"]:
                        view = reading.query(output, unit_id=expected["unit_id"], **pin)
                        self.assertEqual((view["source_id"], view["unit"]), (primary, expected))
                        self.assertNotIn("SYN-PRIVATE-EXPLANATION", str(view))
                    for field in ("source_hash", "record_sha256"):
                        with self.assertRaises(ValidationError):
                            reading.query(output, **{**pin, field: "0" * 64})
                    checked += 1
        self.assertEqual(checked, 8)
        self.assertEqual(files(self.repo), original)

    def test_cutoff_and_replay_follow_the_originals_under_either_name(self):
        checked = 0
        for i, (early, late, first, reverse) in enumerate(product(NAMES, NAMES, NAMES, (False, True))):
            with self.subTest(early=early, late=late, first=first, reverse=reverse):
                state = self.repo / f"case-{i}"
                items = [(DAYS[0], early, self.version), (DAYS[1], late, "sha256:" + self.version)]
                receipts = {}
                if reverse:
                    items.reverse()
                for day, name, version in items:
                    _, receipts[day] = self.capture(state, name, f"{i}-{day}", day=day, version=version)
                other = resolve_article_source(self.repo, "articles/synthetic-2.md")
                self.capture(state, demo.OTHER, f"{i}-other", version=other["source_hash"], article=2)
                originals = files(state)
                second = NAMES[1] if first == NAMES[0] else NAMES[0]
                for day in DAYS:
                    expected = [receipts[d] for d in DAYS if d <= day]
                    made = self.complete(state, first, study_date=day)
                    path = state / "receipts/completion" / day / (made["receipt_id"] + ".json")
                    self.assertEqual(load_json(path), made)
                    self.assertEqual((made["source_id"], made["status"]), (demo.KEY, "created"))
                    self.assertEqual(made["package_ids"], [r["package_id"] for r in expected])
                    self.assertEqual(made["package_sha256s"], [r["package_sha256"] for r in expected])
                    snapshot = load_json(Path(made["export_json"]))
                    self.assertEqual([p["package_id"] for p in snapshot["package_documents"]], made["package_ids"])
                    self.assertEqual((snapshot["formal_write_count"], snapshot["background_processing"]), (0, "none"))
                    artifacts = [path, Path(made["export_json"]), Path(made["export_markdown"])]
                    saved = [p.read_bytes() for p in artifacts]
                    replay = self.complete(state, second, study_date=day)
                    self.assertEqual(replay, {**made, "status": "idempotent_noop"})
                    self.assertEqual([p.read_bytes() for p in artifacts], saved)
                self.assertEqual(len(list((state / "receipts/completion").rglob("*.json"))), 2)
                self.assertEqual({p: (state / p).read_bytes() for p in originals}, originals)
                self.assertFalse((self.repo / "bank").exists())
                checked += 1
        self.assertEqual(checked, 16)

    def test_bad_version_of_either_name_blocks_all_outputs(self):
        other = resolve_article_source(self.repo, "articles/synthetic-2.md")["source_hash"]
        checked = 0
        for i, (stored, version) in enumerate(product(NAMES, ("", other, "sha256:" + other))):
            state = self.repo / f"case-{i}"
            self.capture(state, demo.KEY, f"valid-{i}")
            self.capture(state, stored, f"stale-{i}", version=version)
            original = files(self.root)
            for name in NAMES:
                with self.subTest(stored=stored, version=version, requested=name):
                    with self.assertRaises(SourceHashMismatch):
                        self.complete(state, name)
                    with self.assertRaises(SourceHashMismatch):
                        create_vocab_handoff(self.repo, state, source_id=name)
                    self.assertEqual(files(self.root), original)
                    checked += 1
        self.assertEqual(checked, 12)

    def test_name_overlap_blocks_even_a_unique_lookup_on_the_other_side(self):
        checked = 0
        for a, b in ((1, 2), (2, 1)):
            repo = self.root / f"case-{a}" / "synthetic/repo"
            demo.build_material(repo)
            corpus = repo / f"raw/articles/exam-reading-corpus/2098/text-{b}.json"
            shared = f"EXAM-READING-2098-T{a}"
            atomic_write_json(corpus, {**load_json(corpus), "source_id": shared})
            state = repo / "intake"
            for n in (a, b):
                binding = resolve_article_source(repo, f"articles/synthetic-{n}.md")
                self.capture(state, binding["source_id"], f"article-{n}", version=binding["source_hash"], article=n)
            original = files(self.root)
            for name in ((demo.KEY, demo.OTHER)[a - 1], shared, f"EXAM-READING-2098-T{b}"):
                with self.subTest(collision=shared, requested=name):
                    with self.assertRaises(ValidationError):
                        self.complete(state, name)
                    self.assertEqual(files(self.root), original)
                    checked += 1
        self.assertEqual(checked, 6)

    def test_receipt_created_before_registration_keeps_its_original_identity(self):
        for i, name in enumerate(NAMES):
            with self.subTest(requested=name):
                repo = self.root / f"old-{i}" / "synthetic/repo"
                state = repo / "intake"
                self.capture(state, NAMES[1], f"prior-{i}")
                legacy = self.complete(state, NAMES[1])
                self.assertEqual(legacy["source_id"], NAMES[1])
                demo.build_material(repo)
                snapshots = self.cold_root / "article-completions"
                before = files(state), files(snapshots)
                self.assertEqual(self.complete(state, name), {**legacy, "status": "idempotent_noop"})
                self.assertEqual((files(state), files(snapshots)), before)

    def test_duplicate_locations_count_once_but_distinct_evidence_is_retained(self):
        for i, (name, request) in enumerate(product(NAMES, repeat=2)):
            with self.subTest(stored=name, requested=request):
                state = self.repo / f"case-{i}"
                volume = self.root / f"volume-{i}"
                sentinel = volume / "identity.json"
                atomic_write_json(sentinel, {"volume_name": "fixture", "volume_uuid": "fixture"})
                contract = VolumeContract(archive_root=volume, subject_relative_root=Path("english"),
                                          sentinel_relative_path=Path(sentinel.name), sentinel_sha256=file_sha256(sentinel),
                                          volume_name="fixture", volume_uuid="fixture", rejected_mount_path=volume / "missing")
                local, live = self.capture(state, name, f"same-{i}")
                expected = []
                for tag in (f"same-{i}", f"different-{i}"):
                    package, receipt = self.capture(volume / "english", name, tag)
                    pid, day = receipt["package_id"], receipt["study_date"]
                    expected.append((pid, receipt["package_sha256"]))
                    rel = package.relative_to(volume).as_posix()
                    locator, _ = write_and_verify_locator(
                        self.repo, package_id=pid, formal_ids=[], archive_relative_path=rel,
                        manifest_sha256=receipt["manifest_sha256"], package_sha256=receipt["package_sha256"],
                        verified_at=receipt["captured_at"], retrieval_keys=[pid, day, name])
                    atomic_write_json(state / "archive-pointers" / day / f"{pid}.json", {
                        "schema_version": "english_archive_pointer_v1", "package_id": pid,
                        "package_sha256": receipt["package_sha256"], "archive_locator_path": str(locator),
                        "archive_root": str(volume), "archive_relative_path": rel})
                self.assertEqual(expected[0], (live["package_id"], live["package_sha256"]))
                self.assertNotEqual(expected[0][0], expected[1][0])
                originals = files(volume), files(local)
                result = self.complete(state, request, archive_contract=contract)
                self.assertEqual(list(zip(result["package_ids"], result["package_sha256s"], strict=True)), sorted(expected))
                docs = load_json(Path(result["export_json"]))["package_documents"]
                self.assertEqual(len(docs), 2)
                self.assertEqual([p["path"] for p in docs if p["package_id"] == live["package_id"]], [str(local)])
                self.assertEqual((files(volume), files(local)), originals)
