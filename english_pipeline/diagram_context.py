"""Prepare and reuse one answer-free context for an English sentence diagram."""
from __future__ import annotations

import re

from .errors import ValidationError
from .exam_lexicon import LEXICON_DB, contains_form, vocabulary_key, vocabulary_references
from .memory_query import _fit, _refresh_diagram_access, _state_identity, query_memory_context
from .personal_summary import normalize_key
from .reading_preparation import DEFAULT_OUTPUT, query as read_unit
from .util import atomic_write_bytes, canonical_bytes, load_json, object_sha256, text_sha256


SCHEMA = "english_diagram_context_v1"
MAX_CONTEXT_BYTES = 1_000_000


def parse_vocabulary_terms(terms):
    vocabulary = []
    for term in terms:
        parts = [part.strip() for part in term.split("|")]
        if len(parts) not in {2, 3} or not all(parts):
            raise ValidationError("diagram vocabulary requires ITEM|SOURCE_FORM[|MODE]")
        vocabulary.append(dict(zip(("item", "source_form", "frequency_mode"), parts)))
    return vocabulary


def _file_identity(path):
    try:
        stat = path.stat()
        return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]
    except FileNotFoundError:
        return None


def _memory_identity(state):
    return [list(stat) if stat is not None else None for stat in _state_identity(state)]


def _projection_identity(state, memory):
    # An immutable database can disappear independently of its current pointer.
    generation = (memory or {}).get("generation")
    if isinstance(generation, str) and re.fullmatch(r"[0-9a-f]{64}", generation):
        return _file_identity(state / "memory/generations" / generation / "memory.sqlite3")
    return None


def _check_article_owner(repo, scope, receipt, root):
    """The saved receipt is a precondition, never authority to open another chat's lesson."""
    from .article_workspace import RUNTIME, database, head, metadata
    from .constants import REPO_ROOT
    from .expression_receipts import live_session

    if root is None:
        root = RUNTIME if repo.resolve() == REPO_ROOT.resolve() else repo.parent
    session = live_session(None)
    if not session or not isinstance(receipt, dict) or not scope.get("source_id"):
        raise ValidationError("article context requires the current conversation")
    with database(root, scope["source_id"]) as db:
        current = head(db)
        if not current or current.get("session") != session:
            raise ValidationError("article context requires the current conversation")
        binding = {key: scope.get(key) for key in ("source_id", "source_hash", "record_sha256")}
        if (metadata(current) != receipt or current["entity_key"] != scope["source_id"]
                or current["binding"] != binding or object_sha256(binding) != current["source_version"]
                or scope.get("kind") != "article" or scope.get("question_id")
                or scope.get("unit_id") not in current["originals"]):
            raise ValidationError("article context revision or permission changed")


def _source_scope(repo, source_id, unit_id, *, source_hash=None, record_sha256=None, bound=False):
    selected = read_unit(repo / DEFAULT_OUTPUT, repo_root=repo, source_id=source_id, unit_id=unit_id,
                         source_hash=source_hash, record_sha256=record_sha256)
    unit = selected["unit"]
    if unit.get("answer_exposure") != "answer_free":
        raise ValidationError("diagram context requires a practice-safe unit")
    if text_sha256(unit["text"]) != unit["text_sha256"]:
        raise ValidationError("diagram source sentence differs from its indexed digest")
    scope = {"source_id": selected["source_id"], "source_hash": selected["source_hash"],
             "reference_id": selected["reference_id"], "unit_id": unit["unit_id"], "kind": unit["kind"],
             "question_id": unit.get("question_id"), "text_sha256": unit["text_sha256"]}
    if record_sha256 is not None or bound:
        scope["record_sha256"] = selected["record_sha256"]
    return scope, unit["text"], unit.get("paragraph_id")


def _reuse_points(previous, keys, query, budget, *, refresh=None):
    """Reuse only complete exact-key results from the same verified teaching generation."""
    keys = list(dict.fromkeys(normalize_key(key) for key in keys))
    if (not 1 <= len(keys) <= 8 or not 512 <= budget <= 16384
            or not previous or previous.get("status") != "ready"
            or previous.get("view") != "teaching" or not previous.get("generation")
            or previous.get("coverage", {}).get("budget_limited")
            or "evidence_bundle" in previous or "evidence_bundle" in previous.get("coverage", {})
            or any(point.get("retrieval_method", "exact_key") != "exact_key"
                   or point.get("visibility", "answer_free") != "answer_free" for point in previous["matched"])):
        return query(keys)
    saved = {point["key"]: point for point in previous["matched"] if point["key"] in keys}
    missing = [key for key in keys if key not in saved]
    if not saved:
        return query(keys)
    result = query(missing) if missing else previous
    if missing and (result.get("status") != "ready" or [point["key"] for point in result["matched"]] != missing):
        # The native reader resolves aliases, folds duplicates, and scopes all
        # diagnostics. A partial lookup cannot map those results to input slots.
        return query(keys)
    if any(result.get(k) != previous.get(k) for k in ("generation", "summary_index_sha256")):
        raise ValidationError("personal memory changed during diagram reuse")
    if refresh is not None:
        refreshed = refresh({**previous, "matched": list(saved.values())})
        saved = {point["key"]: point for point in refreshed["matched"]}
    if missing:
        saved.update({point["key"]: point for point in result["matched"]})
    points = [saved[key] for key in keys]
    coverage = {**result["coverage"], "points_returned": len(points), "candidate_count": len(keys),
                "points_in_scope": len(points)}
    return _fit({**result, "matched": points, "coverage": coverage}, budget)


def prepare_diagram_context(repo, state, path, *, source_id=None, unit_id=None, text=None,
                            keys=(), ids=(), query=None, focus_key=None, vocabulary=(),
                            max_bytes=6144, lexicon_db=None, include_evidence=False,
                            source_hash=None, record_sha256=None, article_receipt=None, reuse=False,
                            article_root=None):
    if path is not None and (not path.is_absolute() or not path.name.endswith(".context.json") or path.is_symlink()):
        raise ValidationError("diagram context output must be an absolute .context.json file")
    scope = {"source_id": None}
    previous = {}
    if article_receipt is not None and not (source_id and unit_id):
        raise ValidationError("article context requires an indexed sentence")
    if reuse:
        if path is None or not article_receipt or not source_id or not unit_id or ids or query or include_evidence:
            raise ValidationError("reuse requires this article's exact sentence context")
        previous = _read_context(path)
        if previous.get("article_receipt") != article_receipt:
            raise ValidationError("article context revision or permission changed")
        _check_article_owner(repo, previous["scope"], article_receipt, article_root)
    paragraph_id = None
    if source_id or unit_id:
        if not (source_id and unit_id):
            raise ValidationError("a diagram source requires both source ID and unit ID")
        scope, original, paragraph_id = _source_scope(
            repo, source_id, unit_id, source_hash=source_hash, record_sha256=record_sha256,
            bound=article_receipt is not None)
        if article_receipt is not None and not previous:
            _check_article_owner(repo, scope, article_receipt, article_root)
        if previous and (previous["scope"] != scope or previous["sentence"] != original):
            raise ValidationError("reading source changed since this diagram context was prepared")
        if text is not None and text != original:
            raise ValidationError("diagram text differs from the indexed source unit")
        text = original
    elif not isinstance(text, str) or not text.strip():
        raise ValidationError("an unindexed diagram requires its current sentence text")
    if len(text.encode()) > 12_288:
        raise ValidationError("diagram source sentence exceeds the text limit")
    scope["text_sha256"] = text_sha256(text)
    if len(vocabulary) > 12 or any(not contains_form(text, item["source_form"]) for item in vocabulary):
        raise ValidationError("prepared vocabulary must identify original forms in the current sentence")

    lexicon_db = lexicon_db or repo / LEXICON_DB
    ordered = list(dict.fromkeys([*([focus_key] if focus_key else []), *keys]))
    if not scope.get("question_id") and len(ordered) < 8:
        for target in vocabulary:
            item = target["item"].strip().lower()
            point = ("phrase:" if " " in item else "word:") + item
            if point not in ordered:
                ordered.append(point)
            if len(ordered) == 8:
                break
    memory_state = _memory_identity(state) if ordered or ids or query else None
    lexicon_state = _file_identity(lexicon_db) if vocabulary else None
    history = None
    if memory_state is not None:
        container = (scope["reference_id"] or scope["source_id"]) if scope.get("kind") == "article" else None
        def read_points(requested):
            return query_memory_context(repo, state, keys=requested, ids=ids, query=query,
                source_id=scope["source_id"], unit_id=scope.get("unit_id"), question_id=scope.get("question_id"),
                max_bytes=max_bytes, diagram=True, article_container_id=container, include_evidence=include_evidence)
        if (previous and previous["memory_state"] == memory_state
                and previous.get("projection_state") == _projection_identity(state, previous["memory"])):
            history = _reuse_points(previous["memory"], ordered, read_points, max_bytes,
                                    refresh=lambda cached: _refresh_diagram_access(repo, state, cached))
        else:
            history = read_points(ordered)
    cached = {}
    if previous and previous["lexicon_state"] == lexicon_state:
        cached = {tuple(row["target"]): row["reference"] for row in previous["vocabulary"]
                  if row["reference"].get("status") == "ready"}
    targets = {vocabulary_key(item): item for item in vocabulary}
    missing = [item for key, item in targets.items() if key not in cached]
    if missing:
        cached.update(vocabulary_references(missing, db=lexicon_db))
    references = {key: cached[key] for key in targets}
    if ((memory_state is not None and _memory_identity(state) != memory_state)
            or (vocabulary and _file_identity(lexicon_db) != lexicon_state)):
        raise ValidationError("English diagram context changed while being prepared")
    payload = {"schema_version": SCHEMA, "scope": scope, "sentence": text, "memory": history,
               "vocabulary": [{"target": list(target), "reference": ref} for target, ref in references.items()],
               "memory_state": memory_state, "lexicon_state": lexicon_state}
    if article_receipt is not None:
        # A direct caller need not hold the workspace's read transaction.
        _check_article_owner(repo, scope, article_receipt, article_root)
        payload.update(article_receipt=article_receipt, paragraph_id=paragraph_id,
                       projection_state=_projection_identity(state, history))
    encoded = canonical_bytes(payload if path is None else {**payload, "context_sha256": object_sha256(payload)})
    if len(encoded) > MAX_CONTEXT_BYTES:
        raise ValidationError("diagram context exceeds the byte limit")
    if path is None:
        return payload
    if previous != payload:
        atomic_write_bytes(path, encoded)
    return {key: payload[key] for key in ("schema_version", "scope", "sentence", "memory", "vocabulary",
                                          "paragraph_id") if key in payload} | {
        "status": "prepared", "context_path": str(path), "focus_key": focus_key,
        "model_requests": 0, "formal_write_count": 0}


def _read_context(path):
    if (not path.is_absolute() or path.is_symlink() or not path.is_file()
            or path.stat().st_size > MAX_CONTEXT_BYTES):
        raise ValidationError("diagram context path or size is invalid")
    payload = load_json(path)
    digest = payload.pop("context_sha256", None)
    if payload.get("schema_version") != SCHEMA or object_sha256(payload) != digest:
        raise ValidationError("diagram context integrity could not be verified")
    return payload


def load_diagram_context(repo, state, path, *, lexicon_db=None, article_receipt=None, article_root=None):
    payload = _read_context(path)
    if "article_receipt" in payload:
        if article_receipt is not None and payload["article_receipt"] != article_receipt:
            raise ValidationError("article context revision or permission changed")
        _check_article_owner(repo, payload["scope"], payload["article_receipt"], article_root)
    if payload["memory"] is not None and (
            payload["memory_state"] != _memory_identity(state)
            or ("projection_state" in payload
                and payload["projection_state"] != _projection_identity(state, payload["memory"]))):
        raise ValidationError("personal memory changed since this diagram context was prepared")
    lexicon_db = lexicon_db or repo / LEXICON_DB
    if payload["vocabulary"] and payload["lexicon_state"] != _file_identity(lexicon_db):
        raise ValidationError("exam vocabulary changed since this diagram context was prepared")
    scope = payload["scope"]
    if scope["source_id"]:
        current, _, _ = _source_scope(repo, scope["source_id"], scope["unit_id"],
                                      record_sha256=scope.get("record_sha256"))
        if current != scope:
            raise ValidationError("reading source changed since this diagram context was prepared")
    if text_sha256(payload["sentence"]) != scope["text_sha256"]:
        raise ValidationError("diagram context sentence differs from its source identity")
    if payload["memory"] is not None:
        payload["memory"] = _refresh_diagram_access(repo, state, payload["memory"])
        if payload["memory_state"] != _memory_identity(state):
            raise ValidationError("personal memory changed since this diagram context was prepared")
    if "article_receipt" in payload:
        _check_article_owner(repo, scope, payload["article_receipt"], article_root)
    return payload
