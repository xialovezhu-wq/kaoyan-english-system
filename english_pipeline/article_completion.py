"""Exact source and package bindings for article snapshots and vocabulary handoffs."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .errors import ValidationError
from .util import bytes_sha256, load_json


def matches_snapshot(completion: dict, rows: list, sources: tuple) -> bool:
    if not isinstance(completion, dict) or not isinstance(rows, list) or not rows:
        return False
    count = completion.get("formal_write_count")
    source = completion.get("source_id")
    if (completion.get("schema_version") != "english_article_completion_receipt_v2"
            or completion.get("status") not in ("created", "idempotent_noop")
            or not isinstance(source, str) or not source.strip() or source not in sources
            or type(count) is not int or count != 0 or completion.get("background_processing") != "none"):
        return False
    ids, hashes = completion.get("package_ids"), completion.get("package_sha256s")
    if not isinstance(ids, list) or not isinstance(hashes, list) or len(ids) != len(rows) or len(hashes) != len(rows):
        return False
    seen = set()
    for row, key, digest in zip(rows, ids, hashes, strict=True):
        if (not isinstance(row, dict) or not isinstance(key, str) or not key.strip() or key in seen
                or not isinstance(digest, str) or not digest.strip()
                or row.get("package_id") != key or row.get("package_sha256") != digest):
            return False
        seen.add(key)
    return True


def completion_matches(completion: Any, rows: Any, binding: Any) -> bool:
    """The caller has verified source versions. The receipt must still cover every closed row."""
    if not isinstance(binding, dict):
        return False
    source, alias = binding.get("source_id"), binding.get("reference_id")
    return bool(isinstance(source, str) and source.strip()
                and (alias is None or isinstance(alias, str) and alias.strip())
                and matches_snapshot(completion, rows, (source, alias))
                and all(row.get("closure_status") == "already_consumed" for row in rows))


def article_pointers(state: Path, *, cutoff: str | None = None):
    """A missing pointer cannot make a completed package disappear from the index."""
    known = set()
    for folder in ("archive-pointers", "cleanup-intents", "receipts/archive-cleanup"):
        for path in (state / folder).glob("*/*.json"):
            if cutoff is None or path.parent.name <= cutoff:
                known.add((path.parent.name, path.name))
    for day, filename in sorted(known):
        path = state / "archive-pointers" / day / filename
        if not path.is_file():
            # A transaction may have staged its intent while the original still exists.
            if (state / "packages" / day / path.stem / "manifest.json").is_file():
                continue
            raise ValidationError("missing archive pointer for a previously recorded package")
        yield path


def only_paths_changed(previous: dict, current: dict) -> bool:
    """A staged package can move to its verified archive. All non-locator fields stay exact."""
    def stable(document):
        rows = document.get("package_documents")
        if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get("path"), str) for r in rows):
            raise ValidationError("invalid article snapshot documents")
        return {**document, "package_documents": [{k: v for k, v in r.items() if k != "path"} for r in rows]}

    from .util import canonical_bytes
    return isinstance(previous, dict) and canonical_bytes(stable(previous)) == canonical_bytes(stable(current))


def article_pointer(state: Path, repo: Path, path: Path, names: set[str]) -> dict | None:
    """Verify the exact local index bytes before using retrieval keys to skip an archive."""
    from .archive import _parse_locator

    key, day = path.stem, path.parent.name
    locator = repo / "wiki/raw_archives" / (key + ".md")
    intent = state / "cleanup-intents" / day / path.name
    try:
        if any(p.is_symlink() or not p.is_file() for p in (path, locator)) or intent.is_symlink():
            raise ValidationError("unverified article archive locator")
        pointer = load_json(path)
        raw = locator.read_bytes()
        item = _parse_locator(raw.decode("utf-8"))
        keys = item.get("retrieval_keys")
        if (not isinstance(pointer, dict) or pointer.get("schema_version") != "english_archive_pointer_v1"
                or pointer.get("package_id") != key or item.get("package_id") != key
                or pointer.get("package_sha256") != item.get("raw_archive_package_sha256")
                or pointer.get("archive_locator_path") != str(locator)
                or not isinstance(keys, list) or not all(isinstance(k, str) for k in keys)
                or day not in keys or key not in keys):
            raise ValidationError("article archive locator changed")
        matching = not names.isdisjoint(keys)
        # A matching legacy pointer will still be reopened against the original package.
        # A negative lookup, however, needs independent proof before excluding it.
        if matching and not intent.exists():
            return pointer
        proof = load_json(intent)
        if (not isinstance(proof, dict) or proof.get("schema_version") != "english_archive_cleanup_intent_v1"
                or proof.get("package_id") != key or pointer.get("package_sha256") != proof.get("package_sha256")
                or proof.get("locator_path") != str(locator) or proof.get("locator_sha256") != bytes_sha256(raw)):
            raise ValidationError("article archive locator differs from its recorded binding")
    except (OSError, ValueError, TypeError, IndexError) as exc:
        raise ValidationError("unverified article archive locator") from exc
    return pointer if matching else None
