"""Derive and cross-check the syllabus headword index without importing OCR tools."""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Sequence


SOURCE_ID = "SRC-SYLLABUS-VOCABULARY-BOOKLET-001"
VERIFIED = "verified_manual_visual"


class SyllabusIndexError(ValueError):
    """A derived headword cannot be traced to its original occurrences."""


def status_rollup(statuses: Iterable[str]) -> str:
    values = set(statuses)
    if values == {VERIFIED}:
        return VERIFIED
    if values and all(
        value.startswith(("ocr_consensus", "ocr_majority")) and "pending_review" not in value
        for value in values
    ):
        return "ocr_consensus_unreviewed"
    if VERIFIED in values or any(
        value.startswith(("ocr_consensus", "ocr_majority")) for value in values
    ):
        return "mixed_with_pending_review"
    return "pending_review_only"


def build_unique(entries: Sequence[dict[str, object]]) -> list[dict[str, object]]:
    grouped: dict[str, list[dict[str, object]]] = defaultdict(list)
    for entry in entries:
        grouped[str(entry["normalized"])].append(entry)
    unique_rows: list[dict[str, object]] = []
    for normalized in sorted(grouped):
        occurrences = grouped[normalized]
        canonical = next(
            (row for row in occurrences if row["verification_status"] == VERIFIED),
            occurrences[0],
        )
        unique_rows.append(
            {
                "normalized": normalized,
                "canonical_entry_id": canonical["entry_id"],
                "occurrence_count": len(occurrences),
                "entry_ids": [row["entry_id"] for row in occurrences],
                "sections": list(dict.fromkeys(str(row["section"]) for row in occurrences)),
                "verification_status": status_rollup(str(row["verification_status"]) for row in occurrences),
            }
        )
    return unique_rows


def validate_syllabus_index(
    entries: Sequence[dict[str, Any]],
    unique_rows: Sequence[dict[str, Any]],
    *,
    source_id: str = SOURCE_ID,
) -> dict[str, dict[str, Any]]:
    """Match all derived fields, preserving occurrence order and ignoring reader metadata."""
    if source_id != SOURCE_ID:
        raise SyllabusIndexError("syllabus source does not match the booklet")
    by_id = {}
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or any(
            not isinstance(entry.get(field), str) or not entry[field].strip()
            for field in ("entry_id", "normalized", "section", "verification_status")
        ):
            raise SyllabusIndexError(f"invalid syllabus occurrence at row {index}")
        entry_id = entry["entry_id"]
        if entry_id in by_id:
            raise SyllabusIndexError(f"duplicate syllabus occurrence: {entry_id}")
        if entry.get("source_id") != source_id:
            raise SyllabusIndexError(f"syllabus source mismatch: {entry_id}")
        status = entry["verification_status"]
        if status.startswith("verified_") and status != VERIFIED:
            raise SyllabusIndexError(f"unsupported syllabus verification status: {entry_id}")
        by_id[entry_id] = entry

    expected = {row["normalized"]: row for row in build_unique(entries)}
    if len(unique_rows) != len(expected):
        raise SyllabusIndexError(f"unique mismatch: expected={len(expected)} actual={len(unique_rows)}")
    for index, row in enumerate(unique_rows, 1):
        name = row.get("normalized") if isinstance(row, dict) else None
        if not isinstance(name, str) or name not in expected:
            raise SyllabusIndexError(f"unknown or duplicate syllabus headword at row {index}")
        for field, value in expected.pop(name).items():
            # JSON booleans and floats can compare equal to integer counts.
            if type(row.get(field)) is not type(value) or row[field] != value:
                raise SyllabusIndexError(f"syllabus index mismatch for {name}: {field}")
    return by_id
