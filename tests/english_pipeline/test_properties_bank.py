"""BANK01: establish exactly which old CSV rows still support a teaching point."""
import csv
import io
from itertools import permutations, product

from english_pipeline.constants import MASTER_HEADER
from english_pipeline.memory_query import query_memory_context
from english_pipeline.memory_store import _SourceAudit, build_memory_projection
from english_pipeline.util import atomic_write_json, file_sha256
from tests.english_pipeline.test_memory_store import MemoryFixture


def table(rows, header=MASTER_HEADER):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(header)
    writer.writerows(rows)
    return stream.getvalue().encode()


def row(i):
    return (f"20261021-{i:03}", "2026-10-21", "单词", f"example{i}", "fixture", "A short sentence.",
            f"义项 {i}", 'One, "quoted" usage.', "一般", "reading", "First line.\nSecond line.", "1", "2026-10-23")


class BankRowProperties(MemoryFixture):
    def setUp(self):
        super().setUp()
        self.bank = self.repo / "bank/master_bank.csv"
        self.bank.parent.mkdir()

    def snapshot(self, old, folder="preimages", status="APPLIED", mode="apply"):
        day, rid, batch = "2026-10-23", "EN-RECEIPT-ABCD0123456789AB", "EN-BATCH-20261023-ABCDEF012345"
        image = self.state / "nightly" / day / batch / "transactions" / rid / folder / self.bank.name
        image.parent.mkdir(parents=True, exist_ok=True)
        image.write_bytes(old)
        field = "formal_prehashes" if folder == "preimages" else "formal_posthashes"
        self.digest = file_sha256(image)
        atomic_write_json(self.state / "receipts/nightly" / day / (rid + ".json"), {
            "mode": mode, "status": status, "receipt_id": rid, "batch_id": batch, field: {"master_bank": self.digest},
        })
        return image

    def reference(self, locator):
        return {"path": "bank/master_bank.csv", "sha256": self.digest, "locator": locator}

    def compare(self, rows, cited, target):
        self.bank.write_bytes(table(rows))
        observed = file_sha256(self.bank)
        self.assertNotEqual(observed, self.digest)
        reader = _SourceAudit(self.repo, self.state, True)
        for pinned in (False, True):
            position = f"; row={target + 2}" if pinned else ""
            locator = f"csv: id={cited[0]}{position}; item={cited[3]}; fields=meaning"
            audit, _ = reader.audit(self.reference(locator))
            self.assertEqual(audit["observed_sha256"], observed)
            yield pinned, audit

    def test_unrelated_edit_and_every_order_respect_the_optional_record_number(self):
        checked = accepted = 0
        for size in range(2, 5):
            original = [row(i + 1) for i in range(size)]
            self.snapshot(table(original))
            for target, other in permutations(range(size), 2):
                edited = original.copy()
                edited[other] = (*original[other][:-1], "2026-10-24")
                for order in permutations(range(size)):
                    for pinned, audit in self.compare([edited[i] for i in order], original[target], target):
                        with self.subTest(target=target, other=other, order=order, pinned=pinned):
                            allowed = not pinned or order[target] == target
                            checked += 1
                            accepted += allowed
                            if allowed:
                                self.assertEqual(audit["status"], "verified")
                                self.assertEqual(audit["row_ids"], [original[target][0]])
                                self.assertEqual(audit["row_check"], "referenced_rows_unchanged")
                            else:
                                self.assertEqual(audit["status"], "mutable_revision_drift")
        # Each ordered pair has n! ID-only matches and (n-1)! matches with a fixed row.
        self.assertEqual((checked, accepted), (656, 414))

    def test_all_cited_columns_and_nonunique_or_missing_rows_block_reuse(self):
        replacement = ("20261021-099", "2026-10-22", "词组", "another term", "elsewhere", "A new sentence.",
                       "另一义项", "A new use.", "适合", "writing", "Revised.", "2", "2026-10-24")
        checked = 0
        for size in range(2, 5):
            original = [row(i + 1) for i in range(size)]
            self.snapshot(table(original))
            for target, cited in enumerate(original):
                edits = {"deleted": [], "duplicate": [cited, cited], "short": [cited[:-1]],
                         "wide": [(*cited, "extra")]}
                for i, field in enumerate(MASTER_HEADER):
                    self.assertNotEqual(cited[i], replacement[i])
                    edits[field] = [(*cited[:i], replacement[i], *cited[i + 1:])]
                for change, part in edits.items():
                    current = original[:target] + part + original[target + 1:]
                    for pinned, audit in self.compare(current, cited, target):
                        with self.subTest(size=size, target=target, change=change, pinned=pinned):
                            checked += 1
                            self.assertEqual(audit["status"], "mutable_revision_drift")
                            if change in MASTER_HEADER[1:]:
                                self.assertEqual(audit["row_check"], "referenced_rows_changed")
                                self.assertEqual(audit["row_ids"], [cited[0]])
        self.assertEqual(checked, 306)

    def test_old_row_and_receipt_must_both_support_the_locator(self):
        a, b = row(1), row(2)
        variants = {"valid": table([a, b]), "missing": table([b]), "moved": table([b, a]),
                    "duplicate": table([a, b, a]),
                    "short": table([a[:-1], b]), "wrong_header": table([a, b], reversed(MASTER_HEADER))}
        self.bank.write_bytes(table([a, row(3)]))
        checked = 0
        for folder, status in product(("preimages", "staged"), ("APPLIED", "PARTIAL")):
            for kind in (*variants, "corrupt", "no_image", "dry_run", "wrong_item", "wrong_row"):
                with self.subTest(folder=folder, status=status, kind=kind):
                    image = self.snapshot(variants.get(kind, variants["valid"]), folder, status,
                                          mode="dry_run" if kind == "dry_run" else "apply")
                    if kind == "corrupt":
                        image.write_bytes(table([a, row(4)]))
                    elif kind == "no_image":
                        image.unlink()
                    item = b[3] if kind == "wrong_item" else a[3]
                    position = 3 if kind == "wrong_row" else 2
                    ref = self.reference(f"id={a[0]}; row={position}; item={item}")
                    audit, _ = _SourceAudit(self.repo, self.state, True).audit(ref)
                    checked += 1
                    self.assertEqual(audit["status"], "verified" if kind == "valid" else "mutable_revision_drift")
        self.assertEqual(checked, 44)

    def test_teaching_requires_all_cited_rows_but_ignores_an_uncited_row(self):
        a, b, c = row(1), row(2), row(3)
        image = self.snapshot(table([a, b, c]))
        ref = self.reference(f"id={c[0]}, {a[0]}; fields=meaning")
        self.record["episodes"][0].update(study_date="2026-10-23", evidence=[ref])
        self.bank.write_bytes(image.read_bytes())
        self.publish()
        for changed in (1, 0, 2):
            with self.subTest(changed=changed):
                current = [a, b, c]
                current[changed] = (*current[changed][:-1], "2026-10-26")
                self.bank.write_bytes(table(current))
                build_memory_projection(self.repo, self.state)
                view = query_memory_context(self.repo, self.state, keys=[self.record["key"]])
                if changed == 1:
                    point, = view["matched"]
                    source, = point["sources"]
                    self.assertEqual(source["verification"], "referenced_rows_unchanged")
                    self.assertEqual(source["row_ids"], [c[0], a[0]])
                    self.assertEqual(source["sha256"], self.digest)
                    self.assertEqual(source["observed_file_sha256"], file_sha256(self.bank))
                else:
                    self.assertFalse(view["matched"])
                    self.assertEqual(view["unavailable"][0]["reason"], "source_revision_requires_review")
                self.assertEqual(file_sha256(image), self.digest)
                self.assertEqual(self.bank.read_bytes(), table(current))
