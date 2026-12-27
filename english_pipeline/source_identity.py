"""Validate canonical article handoffs for both standalone reading and Capture."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .errors import SourceHashMismatch, ValidationError
from .util import load_json


_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_HANDOFF_SCHEMA = "english-learning-pipeline-handoff-v1"
_HANDOFF_NORMALIZATION = (
    "UTF-8; LF line endings; trailing whitespace removed per line; no final LF"
)


def _resolve_repo_file(repo_root: Path, locator: str, *, label: str) -> tuple[Path, str]:
    if not isinstance(locator, str) or not locator.strip():
        raise ValidationError(f"{label} locator is required")
    root = repo_root.resolve(strict=True)
    supplied = Path(locator)
    candidate = supplied if supplied.is_absolute() else root / supplied
    try:
        resolved = candidate.resolve(strict=True)
        relative = resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        raise ValidationError(f"{label} locator must resolve to a repository file") from exc
    if not resolved.is_file():
        raise ValidationError(f"{label} locator must resolve to a regular file")
    return resolved, relative.as_posix()


def _article_metadata_value(article_text: str, key: str) -> str:
    pattern = re.compile(
        rf"^\s*-\s*{re.escape(key)}\s*[：:]\s*`?([^`\r\n]+?)`?\s*$",
        re.MULTILINE,
    )
    values = [match.group(1).strip() for match in pattern.finditer(article_text)]
    if len(values) != 1 or not values[0]:
        raise ValidationError(f"article page must contain exactly one {key} binding")
    return values[0]


def _resolve_canonical_payload(
    repo_root: Path,
    handoff_path: Path,
    locator: str,
) -> Path:
    if not isinstance(locator, str) or not locator.strip():
        raise ValidationError("canonical payload locator must be repository-contained and relative")
    relative_locator = Path(locator)
    if relative_locator.is_absolute() or ".." in relative_locator.parts:
        raise ValidationError("canonical payload locator must be repository-contained and relative")
    root = repo_root.resolve(strict=True)
    candidates: set[Path] = set()
    base = handoff_path.parent
    while True:
        try:
            resolved = (base / relative_locator).resolve(strict=True)
            resolved.relative_to(root)
        except (OSError, ValueError):
            pass
        else:
            if resolved.is_file():
                candidates.add(resolved)
        if base == root:
            break
        try:
            base.relative_to(root)
        except ValueError as exc:
            raise ValidationError("handoff file is outside repository root") from exc
        base = base.parent
    if len(candidates) != 1:
        raise ValidationError(
            "canonical payload locator must resolve to exactly one repository file"
        )
    return next(iter(candidates))


def _canonical_handoff_source_bytes(path: Path) -> bytes:
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationError("canonical payload must be readable UTF-8 text") from exc
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = "\n".join(line.rstrip() for line in normalized.split("\n")).rstrip("\n")
    if not normalized:
        raise ValidationError("canonical payload must not be empty")
    return normalized.encode("utf-8")


def _validate_capture_source_object(
    repo_root: Path,
    request: dict[str, Any],
    *,
    allow_library_fallback: bool = True,
) -> dict[str, Any]:
    article = request.get("article")
    if not isinstance(article, dict):
        raise ValidationError("capture request article must be an object")
    source_id = article.get("source_id")
    source_hash = article.get("source_hash")
    if not isinstance(source_id, str) or not source_id.strip():
        raise ValidationError("capture request article.source_id is required")
    if not isinstance(source_hash, str) or not _SHA256_RE.fullmatch(source_hash):
        raise ValidationError("capture request article.source_hash must be lowercase SHA-256")

    article_path, article_locator = _resolve_repo_file(
        repo_root,
        article.get("source_article"),
        label="source_article",
    )
    try:
        article_text = article_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValidationError("source_article must be readable UTF-8 text") from exc

    if allow_library_fallback and not re.search(r"^\s*-\s*pipeline_handoff\s*[：:]", article_text, re.MULTILINE):
        from .sources import resolve_article_source
        bound = resolve_article_source(repo_root, article_locator)
        if bound["source_id"] != source_id or bound["source_hash"] != source_hash:
            raise SourceHashMismatch("capture source differs from the current practice-safe library binding")
        article["source_article"] = article_locator
        article["source_hash"] = bound["source_hash"]
        return request

    page_source_id = _article_metadata_value(article_text, "source_id")
    page_source_hash = _article_metadata_value(article_text, "source_hash")
    handoff_locator = _article_metadata_value(article_text, "pipeline_handoff")
    if page_source_id != source_id:
        raise SourceHashMismatch(
            f"article source_id mismatch: expected {source_id}, got {page_source_id}"
        )
    if Path(handoff_locator).is_absolute() or ".." in Path(handoff_locator).parts:
        raise ValidationError("pipeline_handoff locator must be repository-relative")
    handoff_path, _ = _resolve_repo_file(
        repo_root,
        handoff_locator,
        label="pipeline_handoff",
    )
    try:
        handoff = load_json(handoff_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValidationError("pipeline handoff must be valid JSON") from exc
    canonical_payload = handoff.get("canonical_payload")
    if (
        handoff.get("schema_version") != _HANDOFF_SCHEMA
        or handoff.get("source_id") != source_id
        or not isinstance(canonical_payload, dict)
        or canonical_payload.get("visibility") != "practice_safe"
        or canonical_payload.get("normalization") != _HANDOFF_NORMALIZATION
    ):
        raise ValidationError("pipeline handoff identity or canonical payload contract is invalid")
    payload_path = _resolve_canonical_payload(
        repo_root,
        handoff_path,
        canonical_payload.get("path"),
    )
    actual_hash = hashlib.sha256(_canonical_handoff_source_bytes(payload_path)).hexdigest()
    expected_prefixed = f"sha256:{actual_hash}"
    declared_hashes = {
        "request": source_hash,
        "article": page_source_hash,
        "handoff": handoff.get("source_hash"),
    }
    if (
        declared_hashes["request"] != actual_hash
        or declared_hashes["article"] != expected_prefixed
        or declared_hashes["handoff"] != expected_prefixed
    ):
        raise SourceHashMismatch(
            "canonical article hash mismatch: "
            f"actual {actual_hash}, declarations {declared_hashes}"
        )
    article["source_article"] = article_locator
    article["source_hash"] = actual_hash
    return request
