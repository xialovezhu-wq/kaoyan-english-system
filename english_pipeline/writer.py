from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from .constants import MASTERED_HEADER, MASTER_HEADER, MASTER_TYPES, SP_FIELDS, WRITING_VALUES
from .errors import AuthorizationError, ValidationError
from .formal import (
    SP_HEADING_RE, SP_ID_PATTERN, read_csv, resolve_formal_paths, serialize_csv, validate_sentence_patterns_text,
)
from .review_status import (
    append_review_status_record,
    effective_mastered_norms,
    load_review_status_ledger,
    serialize_review_status_ledger,
)
from .learning_state import (
    append_learning_event, learning_events_path, load_learning_events,
    serialize_learning_events, validate_learning_event,
)
from .media_sources import media_gaps, validate_media_sentences
from .nightly import authorization_limits, frozen_batch_id
from .packages import (
    evidence_texts,
    validate_canonical_writer_closeout,
    validate_conversation_package,
    validate_evidence_refs,
    validate_receipt_resolved_evidence,
)
from .util import (
    atomic_write_bytes,
    atomic_write_json,
    bytes_sha256,
    captured_reference_text,
    file_sha256,
    learner_message_spans,
    load_json,
    normalize_item,
    normalize_sentence,
    object_sha256,
    parse_iso_date,
    utc_now,
    exclusive_lock,
)


ACTION_BASE = {"action_id", "action_type", "reason", "evidence_refs"}
ACTION_ARGUMENTS = {
    "master_bank_insert": {"row"},
    "master_bank_update": {"record_id", "updates"},
    "mastered_insert": {"mastery_evidence_kind", "row"},
    "sentence_pattern_append": {"fields"},
    "sentence_pattern_merge": {"existing_sp_id", "additions"},
    "review_exclusion_append": {"item", "bank_id", "sentence_evidence"},
    "review_reactivation_append": {"item", "bank_id", "sentence_evidence"},
    "learning_event_append": {"event"},
    "skip_duplicate": {"target", "item"},
}
NOOP_ACTIONS = {"skip_duplicate", "needs_user"}
SAFE_ACTIONS = set(ACTION_ARGUMENTS) - NOOP_ACTIONS
UNRESOLVED_FIELDS = {"action_id", "status", "reason", "evidence_refs", "target", "item"}
SP_MERGE_LIST_FIELDS = ("来源与示例", "常用变体", "相关词汇/搭配")
UPDATE_FIELDS = {"meaning", "source_sentence", "usage", "tags", "review_note", "appear_count", "last_seen"}


class SimulatedWriterCrash(BaseException):
    """Test-only process crash that intentionally bypasses in-process rollback."""


OPEN_TRANSACTION_STATUSES = {"prepared", "committing", "committed", "committed_pending_receipt"}


def _optional_file_bytes(path: Path) -> bytes:
    return path.read_bytes() if path.exists() else b""


def _optional_file_sha256(path: Path) -> str:
    return file_sha256(path) if path.exists() else bytes_sha256(b"")


def _open_transaction_paths(state_dir: Path) -> list[Path]:
    pending: list[Path] = []
    for path in sorted((state_dir / "nightly").glob("*/*/transactions/*/transaction.json")):
        try:
            status = load_json(path).get("status")
        except Exception:
            pending.append(path)
            continue
        if status in OPEN_TRANSACTION_STATUSES:
            pending.append(path)
    return pending


def _require_fields(value: dict[str, Any], required: set[str], context: str) -> None:
    missing = sorted(required - value.keys())
    if missing:
        raise ValidationError(f"{context} missing fields: {missing}")


def _validate_count(value: Any, field: str, context: str, minimum: int) -> None:
    if type(value) is not int or value < minimum:
        raise ValidationError(f"{context} {field} must be an integer of at least {minimum}")


def _cited_source(ref: dict, roots: dict[str, Path], sources: dict) -> dict:
    pid = ref["binding"]["package_id"]
    if pid not in sources:
        sources[pid] = load_json(roots[pid] / "source.json")["identity"]
    return sources[pid]


def _article_names(source: dict, label: str = "") -> tuple[str, ...]:
    if source.get("source_kind") not in ("article", "option", "question"):
        return ()
    declared = source.get("source_article")
    names = tuple(source[k] for k in ("source_id", "reference_id", "title") if isinstance(source.get(k), str))
    if isinstance(declared, str) and declared.strip():
        return (declared, Path(declared).name, *names)
    # Without a path, only a conflicting ID in a known namespace is conclusive.
    return tuple(n for n in names for prefix in ("RAW-ARTICLE-", "EXAM-READING-")
                 if label.startswith(prefix) and n.startswith(prefix))


def _question_quote(ref: dict, source: dict) -> bool:
    """Only a bound stem or option can quote a split question, never a message synthesis."""
    kind = source.get("source_kind")
    options = source.get("options")
    if kind not in ("question", "option") and not isinstance(options, (dict, list)):
        return True
    pointer = ref["binding"]["pointer"]
    if not pointer.startswith("source.json#/identity/"):
        return False
    field = pointer.removeprefix("source.json#/identity/")
    label = None
    for key in ("option_label", "option_id", "unit_id", "sentence_id"):
        if match := re.fullmatch(r"(?:Q[0-9]+-)?([A-D])", str(source.get(key, ""))):
            label = match[1]
            break
    if field.startswith("options/"):
        token = field.split("/")[1]
        if isinstance(options, list):
            option = options[int(token)]  # resolved by the package pointer validator
            token = (option.get("label") if isinstance(option, dict) else None) or "ABCD"[int(token):int(token) + 1]
        return (isinstance(token, str) and token in ("A", "B", "C", "D")
                and (field.count("/") == 1 or (field.count("/") == 2 and field.endswith("/text")))
                and (label is None or label == token))
    if field in ("prompt", "stem", "question_stem"):
        return kind != "option" and label is None
    if field not in ("source_sentence", "option_text"):
        return False
    if isinstance(options, (dict, list)):
        choices = options if isinstance(options, dict) else {
            (item.get("label") if isinstance(item, dict) else None) or "ABCD"[index]: item
            for index, item in enumerate(options[:4])
        }
        if label is not None or kind == "option":
            return any((label is None or label == key) and ref["value"] ==
                       (item.get("text") if isinstance(item, dict) else item) for key, item in choices.items())
        stems = [source[k] for k in ("prompt", "stem", "question_stem") if k in source]
        if stems:
            return ref["value"] in stems
    return True


def _bank_insert_source(row: dict, refs: list[dict], roots: dict[str, Path], sources: dict) -> bool:
    """Bind the sentence to its declared source and identify a media-backed insert."""
    article = row["source_article"]
    if not isinstance(article, str) or not article.strip():
        raise ValidationError("master_bank_insert needs_user: missing source_article")
    matched = False
    split_question = any((identity := _cited_source(ref, roots, sources)).get("source_kind") in ("question", "option")
                         or isinstance(identity.get("options"), (dict, list)) for ref in refs)
    for ref in refs:
        if split_question and ref["binding"]["resolved_role"] in {"assistant", "user"}:
            continue
        if not any(row["source_sentence"] in text for text in evidence_texts([ref])):
            continue
        source = _cited_source(ref, roots, sources)
        if not _question_quote(ref, source):
            continue
        # Older captures without a canonical article path can use a display label.
        names = _article_names(source, article)
        if names and article not in names:
            continue
        matched = True
        wiki = source.get("wiki_path")
        if (isinstance(wiki, str) and Path(wiki).name == article and media_gaps(source) is not None
                and ref["binding"]["pointer"] == "source.json#/identity/source_sentence"
                and ref["value"] == row["source_sentence"]):
            return True
    if not matched:
        raise ValidationError("master_bank_insert needs_user: source_sentence and source_article lack a common citation")
    return False


def _validate_sol_envelope(
    actions_doc: dict[str, Any],
    manifest: dict[str, Any],
    manifest_sha: str,
) -> dict[str, Path]:
    if actions_doc.get("schema_version") != "english_sol_actions_v2":
        raise ValidationError(
            "new formal writes require package-backed english_sol_actions_v2; historical evidence is read-only"
        )
    if manifest.get("schema_version") not in {
        "english_nightly_manifest_v2",
        "english_nightly_manifest_v3",
    }:
        raise ValidationError("Sol actions v2 requires a supported package manifest")
    required_top = {
        "schema_version", "action_set_id", "batch_id", "batch_manifest_sha256",
        "created_at", "producer", "formal_write_count", "formal_writeback",
        "actions", "unresolved",
    }
    if set(actions_doc) != required_top:
        raise ValidationError("Sol actions v2 top-level fields do not match schema")
    if actions_doc.get("batch_id") != manifest.get("batch_id"):
        raise ValidationError("Sol actions batch_id does not match frozen package batch")
    if actions_doc.get("batch_manifest_sha256") != manifest_sha:
        raise ValidationError("Sol actions manifest hash mismatch")
    if actions_doc.get("formal_write_count") != 0 or actions_doc.get("formal_writeback") != "none":
        raise ValidationError("Sol proposal must declare zero formal writes")
    producer = actions_doc.get("producer")
    if not isinstance(producer, dict) or producer.get("role") != "sol_nightly_reviewer":
        raise ValidationError("Sol producer role must be sol_nightly_reviewer")
    package_documents = manifest.get("package_documents")
    if not isinstance(package_documents, list):
        raise ValidationError("nightly manifest package_documents must be an array")
    frozen_sha256s: list[str] = []
    package_roots: dict[str, Path] = {}
    for index, record in enumerate(package_documents, start=1):
        if not isinstance(record, dict):
            raise ValidationError(f"package document {index} must be an object")
        package_root = Path(str(record.get("path", "")))
        package = validate_conversation_package(package_root)
        if (
            package.get("package_id") != record.get("package_id")
            or package.get("package_canonical_sha256") != record.get("package_sha256")
            or file_sha256(package_root / "manifest.json") != record.get("manifest_sha256")
        ):
            raise ValidationError(f"frozen conversation package drift: {package_root}")
        frozen_sha256s.append(record["package_sha256"])
        package_roots[record["package_id"]] = package_root
    if frozen_sha256s != manifest.get("package_sha256s"):
        raise ValidationError("nightly manifest package SHA order is inconsistent")
    if not isinstance(actions_doc.get("actions"), list) or not isinstance(actions_doc.get("unresolved"), list):
        raise ValidationError("Sol actions and unresolved must be arrays")
    return package_roots


def _review_effect(event: dict) -> str | None:
    if {"writing", "writing_memory"} & event.keys() or event["kind"] not in {"answer", "review"}:
        return None
    if event["outcome"] == "incorrect" or event["reasoning_status"] == "invalid":
        return "reactivate_for_review"
    if event["outcome"] == "correct" and event["hint_dependence"] == "none" and event["reasoning_status"] == "valid":
        return "independent_mastery_confirmed"
    return None


def _bank_targets(event: dict) -> set[str]:
    return set(event["bank_ids"]) | {key[5:] for key in event["concept_ids"] if key.startswith("bank:")}


def _authorize_actions(actions: list[dict], manifest: dict) -> dict:
    """Check declared destinations, including review effects of mastery and learning writes."""
    auth = manifest.get("authorization")
    if not isinstance(auth, dict):
        raise AuthorizationError("missing frozen writer authorization")
    limits = authorization_limits(auth.get("scope"), auth.get("fields"), auth.get("targets"))
    targets = limits.get("targets", {})
    columns = limits.get("fields", {}).get("master_bank")

    def permit(name, *keys):
        if name not in limits["scope"] or (name in targets and any(k not in targets[name] for k in keys)):
            raise AuthorizationError(f"action outside frozen {name} authorization")

    for action in actions:
        kind = action["action_type"]
        if kind == "skip_duplicate":
            continue
        if kind in {"master_bank_insert", "master_bank_update"}:
            row = action["row"] if kind == "master_bank_insert" else action["updates"]
            permit("master_bank", action["record_id"] if kind == "master_bank_update" else row["item"])
            if columns is not None and (set(row) - {"id"}) - set(columns):
                raise AuthorizationError("bank field outside frozen authorization")
        elif kind in {"sentence_pattern_append", "sentence_pattern_merge"}:
            permit("sentence_patterns", action["existing_sp_id"] if kind == "sentence_pattern_merge"
                   else action["fields"]["title"])
        elif kind == "mastered_insert":
            key = action["row"]["matched_id"] or action["row"]["item"]
            permit("mastered_items", key)
            permit("review_exclusion_ledger", key)
        elif kind in {"review_exclusion_append", "review_reactivation_append"}:
            permit("review_exclusion_ledger", action["bank_id"] or action["item"])
        elif kind == "learning_event_append":
            event = action["event"]
            permit("learning_events", event["event_key"])
            if _review_effect(event) and (bank_ids := _bank_targets(event)):
                permit("review_exclusion_ledger", *bank_ids)
        else:
            raise AuthorizationError("no destination defined for formal action")
    return limits


def _validated_origin(manifest: dict, origin: dict | None) -> dict:
    if origin is None:
        return {"command": "apply-nightly", "id": manifest["batch_id"]}
    if isinstance(origin, dict) and origin.get("command") == "run-day":
        if origin.get("id") and origin["id"] == manifest.get("web_review_id"):
            return {"command": "run-day", "id": origin["id"]}
    if isinstance(origin, dict) and origin.get("command") == "run-backlog" and origin.get("plan_path"):
        from .backlog import load_backlog_plan
        plan = load_backlog_plan(Path(origin["plan_path"]))
        approved = {(r["package_id"], r.get("package_sha256"), r.get("manifest_sha256"))
                    for r in plan["packages"] if r["study_date"] == manifest["study_date"] and r["status"] != "failed"}
        if (plan["plan_id"] == origin.get("id") and plan.get("local_review_id") == manifest.get("local_review_id")
                and all((d["package_id"], d["package_sha256"], d["manifest_sha256"]) in approved
                        for d in manifest["package_documents"])):
            return {"command": "run-backlog", "id": plan["plan_id"], "plan_sha256": plan["plan_canonical_sha256"],
                    "plan_path": plan["plan_path"], "plan_file_sha256": plan["plan_file_sha256"]}
    raise AuthorizationError("writer authorization origin differs from the frozen review or plan")


def _validate_fresh_actions(
    actions_doc: dict[str, Any],
    manifest: dict[str, Any],
    package_roots: dict[str, Path],
    repo_root: Path | None,
    *, require_assets: bool = False,
) -> None:
    package_documents = manifest["package_documents"]
    if any("learning_event_scope" in row for row in package_documents):
        actions = actions_doc["actions"]
        if (len(package_documents) != 1 or len(actions) != 1 or actions_doc["unresolved"] or not isinstance(actions[0], dict)
                or actions[0].get("action_type") != "learning_event_append"):
            raise ValidationError("scoped learning write requires exactly the authorized learning event")
    action_ids: set[str] = set()
    sources = {}
    for index, action in enumerate(actions_doc["actions"], start=1):
        context = f"action {index}"
        if not isinstance(action, dict):
            raise ValidationError(f"{context} must be an object")
        _require_fields(action, ACTION_BASE, context)
        if action["action_id"] in action_ids:
            raise ValidationError(f"duplicate action_id: {action['action_id']}")
        action_ids.add(action["action_id"])
        kind = action["action_type"]
        if not isinstance(kind, str) or kind not in ACTION_ARGUMENTS:
            raise ValidationError(f"unsupported action_type: {kind}")
        refs = validate_evidence_refs(action["evidence_refs"], package_documents)
        if set(action) != ACTION_BASE | ACTION_ARGUMENTS[kind]:
            raise ValidationError(f"{context} fields do not match typed action schema")
        action["_resolved_evidence"] = refs
        if kind == "learning_event_append":
            if "learning_events" not in manifest.get("formal_snapshot", {}):
                raise ValidationError("formal learning events require a current learning-ledger snapshot")
            action["_learning_visibility"] = validate_learning_event(
                action["event"], refs, study_date=manifest["study_date"],
                package_documents=package_documents, repo_root=repo_root,
            )
            continue
        if kind == "skip_duplicate":
            if not str(action.get("item", "")).strip() or not str(action.get("target", "")).strip():
                raise ValidationError(f"{context} skip_duplicate needs target and item")
            continue
        if kind in {"review_exclusion_append", "review_reactivation_append"}:
            if not str(action.get("item", "")).strip() or not str(action.get("sentence_evidence", "")).strip():
                raise ValidationError(f"{context} review status action lacks raw evidence")
            continue
        if kind == "master_bank_insert":
            row = action.get("row")
            if not isinstance(row, dict) or set(row) != set(MASTER_HEADER):
                raise ValidationError(f"{context} master row must contain exactly 13 formal columns")
            if row["id"] not in {"", None}:
                raise ValidationError(f"{context} Sol must not allocate master_bank id")
            if row["type"] not in MASTER_TYPES or row["writing_value"] not in WRITING_VALUES:
                raise ValidationError(f"{context} master row enum is invalid")
            sentence = row["source_sentence"]
            if not str(row["item"]).strip() or not isinstance(sentence, str) or not sentence.strip():
                raise ValidationError(f"{context} master row lacks item/source_sentence")
            action["_media_insert"] = _bank_insert_source(row, refs, package_roots, sources)
            _validate_count(row["appear_count"], "appear_count", context, 1)
        elif kind == "master_bank_update":
            if not str(action.get("record_id", "")).strip():
                raise ValidationError(f"{context} record_id is required")
            updates = action.get("updates")
            if not isinstance(updates, dict) or not updates or not set(updates).issubset(UPDATE_FIELDS):
                raise ValidationError(f"{context} updates contain unsupported fields")
            if "appear_count" in updates:
                _validate_count(updates["appear_count"], "appear_count", context, 1)
            if "source_sentence" in updates:
                sentence = updates["source_sentence"]
                normalized = normalize_sentence(sentence) if isinstance(sentence, str) else ""
                originals: dict[str, list[tuple[str, ...]]] = {}
                for ref in refs:
                    pointer = ref["binding"]["pointer"]
                    if (pointer != "source.json#/identity/source_sentence"
                            and not pointer.startswith("source.json#/identity/options/")):
                        continue
                    value = ref["value"]
                    if not normalized or not isinstance(value, str) or normalize_sentence(value) != normalized:
                        continue
                    source = _cited_source(ref, package_roots, sources)
                    if _question_quote(ref, source):
                        originals.setdefault(value, []).append(_article_names(source))
                if not originals:
                    raise ValidationError(f"{context} corrected source sentence must match the frozen source sentence")
                # Normalize only for lookup. Keep the frozen proposal on disk untouched and always
                # simulate, review and write the exact bytes of a uniquely identified original.
                if sentence not in originals:
                    if len(originals) != 1:
                        raise ValidationError(f"{context} needs_user: corrected source sentence has multiple originals")
                    sentence = next(iter(originals))
                    action["updates"] = {**updates, "source_sentence": sentence}
                origins = originals[sentence]
                if all(origins):
                    action["_correction_sources"] = [label for names in origins for label in names if label]
            if "meaning" in updates:
                meaning = updates["meaning"]
                if not isinstance(meaning, str) or not meaning.strip() or not any(
                    meaning.casefold() in text.casefold() for text in evidence_texts(refs)
                ):
                    raise ValidationError(f"{context} corrected meaning is absent from raw evidence")
        elif kind == "mastered_insert":
            row = action.get("row")
            if action.get("mastery_evidence_kind") != "independent_correct_use":
                raise ValidationError(f"{context} mastery gate requires independent_correct_use")
            if not isinstance(row, dict) or set(row) != set(MASTERED_HEADER):
                raise ValidationError(f"{context} mastered row must contain exactly 7 columns")
            for field in ("item", "evidence_sentence", "evidence_context", "proof_note"):
                if not isinstance(row[field], str) or not row[field].strip():
                    raise ValidationError(f"{context} mastered row missing {field}")
            if not any(
                row["evidence_sentence"] in span
                for ref in refs if ref["binding"]["kind"] == "independent_correct_use"
                for span in learner_message_spans(
                    ref["value"], captured_reference_text(package_roots[ref["binding"]["package_id"]] / "conversation.json")
                )
            ):
                raise ValidationError(f"{context} evidence_sentence requires matching independent_correct_use learner text")
        elif kind == "sentence_pattern_append":
            fields = action.get("fields")
            if not isinstance(fields, dict) or set(fields) != set(SP_FIELDS):
                raise ValidationError(f"{context} SP proposal must contain exactly 15 fields")
            if re.search(rf"\b{SP_ID_PATTERN}\b", str(fields["title"])):
                raise ValidationError(f"{context} Sol must not allocate SP id")
            if not isinstance(fields["结构拆解"], list) or not isinstance(fields["来源与示例"], list):
                raise ValidationError(f"{context} SP list fields are invalid")
            _validate_count(fields["use_count"], "use_count", context, 0)
        elif kind == "sentence_pattern_merge":
            if not re.fullmatch(SP_ID_PATTERN, str(action.get("existing_sp_id", ""))):
                raise ValidationError(f"{context} existing_sp_id is invalid")
            additions = action.get("additions")
            allowed = {*SP_MERGE_LIST_FIELDS, "use_count_increment", "last_used"}
            if not isinstance(additions, dict) or not additions or not set(additions).issubset(allowed):
                raise ValidationError(f"{context} merge additions are invalid")
            if "use_count_increment" in additions:
                _validate_count(additions["use_count_increment"], "use_count_increment", context, 0)
            for field in SP_MERGE_LIST_FIELDS:
                if field not in additions:
                    continue
                entries = additions[field]
                if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
                    raise ValidationError(f"{context} merge field {field} must be an array of strings")
    for index, decision in enumerate(actions_doc["unresolved"], start=1):
        context = f"unresolved {index}"
        if not isinstance(decision, dict) or set(decision) != UNRESOLVED_FIELDS:
            raise ValidationError(f"{context} fields do not match unresolved schema")
        if decision["action_id"] in action_ids:
            raise ValidationError(f"duplicate action_id: {decision['action_id']}")
        action_ids.add(decision["action_id"])
        if decision["status"] != "needs_user":
            raise ValidationError(f"unsupported unresolved status: {decision['status']}")
        decision["_resolved_evidence"] = validate_evidence_refs(
            decision["evidence_refs"], package_documents
        )
        if not str(decision["item"]).strip() or not str(decision["target"]).strip():
            raise ValidationError(f"{context} needs target and item")
    if "authorization" in manifest and manifest.get("schema_version") == "english_nightly_manifest_v3":
        _authorize_actions(actions_doc["actions"], manifest)
    validate_media_sentences(actions_doc["actions"], package_roots, repo_root=repo_root, require_assets=require_assets)
    _require_exact_independent_tags(actions_doc)


def _require_exact_independent_tags(actions_doc: dict[str, Any]) -> None:
    for group in ("actions", "unresolved"):
        for action in actions_doc[group]:
            for ref in action["_resolved_evidence"]:
                kind = ref["binding"]["kind"]
                if kind != "independent_correct_use":
                    continue
                tags = ref["value"]["metadata"]["evidence_tags"]
                if tags != kind and not (isinstance(tags, list) and kind in tags
                                         and all(isinstance(tag, str) for tag in tags)):
                    raise ValidationError("independent use needs an exact tag or a list of text tags")


def validate_sol_actions(
    actions_doc: dict[str, Any],
    manifest: dict[str, Any],
    manifest_sha: str,
    *, repo_root: Path | None = None,
) -> None:
    package_roots = _validate_sol_envelope(actions_doc, manifest, manifest_sha)
    _validate_fresh_actions(actions_doc, manifest, package_roots, repo_root)


def _next_master_id(rows: list[dict[str, Any]], row_date: str) -> str:
    prefix = row_date.replace("-", "")
    used = {
        int(match.group(1))
        for row in rows
        if (match := re.fullmatch(re.escape(prefix) + r"-(\d{3})", str(row.get("id", ""))))
    }
    sequence = max(used, default=0) + 1
    while sequence in used:
        sequence += 1
    return f"{prefix}-{sequence:03d}"


def _next_sp_id(text: str) -> str:
    # Reserve even a heading whose title is still blank.
    used = [int(value.removeprefix("SP-")) for value in re.findall(rf"^## ({SP_ID_PATTERN})｜", text, re.MULTILINE)]
    return f"SP-{max(used, default=0) + 1:03d}"


def _render_sp_card(card_id: str, fields: dict[str, Any]) -> str:
    lines = [
        f"## {card_id}｜{fields['title']}",
        "",
        f"**骨架**：`{fields['骨架']}`",
        f"**难度等级**：{fields['难度等级']}",
        f"**基本句型**：{fields['基本句型']}",
        f"**从句类型**：{fields['从句类型']}",
        f"**场景标签**：{fields['场景标签']}",
        f"**可复用程度**：{fields['可复用程度']}",
        f"**中文解释**：{fields['中文解释']}",
        "**结构拆解**：",
        *[f"- {line}" for line in fields["结构拆解"]],
        f"**生成模板**：`{fields['生成模板']}`",
        f"**相关词汇/搭配**：{fields['相关词汇/搭配']}",
        f"**常用变体**：{fields['常用变体']}",
        "**来源与示例**：",
        *[f"{index}. {line}" for index, line in enumerate(fields["来源与示例"], start=1)],
        f"**use_count**：{fields['use_count']}",
        f"**last_used**：{fields['last_used']}",
        "",
    ]
    return "\n".join(lines)


def _merge_sp_card(text: str, existing_sp_id: str, additions: dict[str, Any]) -> tuple[str, bool]:
    headings = list(SP_HEADING_RE.finditer(text))
    matches = [(index, match) for index, match in enumerate(headings) if match.group(1) == existing_sp_id]
    if len(matches) != 1:
        raise ValidationError(f"sentence_pattern_merge target not unique: {existing_sp_id}")
    index, heading = matches[0]
    start = heading.start()
    end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
    block = text[start:end]
    original = block

    def append_inline(field: str, separator: str) -> None:
        nonlocal block
        additions_list = [str(value).strip() for value in additions.get(field, []) if str(value).strip()]
        if not additions_list:
            return
        pattern = re.compile(rf"^(\*\*{re.escape(field)}\*\*：)(.*)$", flags=re.MULTILINE)
        match = pattern.search(block)
        if not match:
            raise ValidationError(f"{existing_sp_id} missing merge field {field}")
        existing = [value.strip() for value in re.split(r"[、；|]", match.group(2)) if value.strip()]
        for value in additions_list:
            if value not in existing:
                existing.append(value)
        block = block[: match.start()] + match.group(1) + separator.join(existing) + block[match.end() :]

    append_inline("相关词汇/搭配", "、")
    append_inline("常用变体", "；")

    sources_to_add = [str(value).strip() for value in additions.get("来源与示例", []) if str(value).strip()]
    if sources_to_add:
        source_match = re.search(
            r"^\*\*来源与示例\*\*：\n(?P<body>.*?)(?=^\*\*use_count\*\*：)",
            block,
            flags=re.MULTILINE | re.DOTALL,
        )
        if not source_match:
            raise ValidationError(f"{existing_sp_id} missing 来源与示例 block")
        existing_sources = [match.group(1).strip() for match in re.finditer(r"^\d+\.\s*(.+)$", source_match.group("body"), re.MULTILINE)]
        for value in sources_to_add:
            if value not in existing_sources:
                existing_sources.append(value)
        rendered = "".join(f"{number}. {value}\n" for number, value in enumerate(existing_sources, start=1))
        block = block[: source_match.start("body")] + rendered + block[source_match.end("body") :]

    increment = int(additions.get("use_count_increment", 0))
    if increment:
        count_match = re.search(r"^(\*\*use_count\*\*：)(\d+)$", block, flags=re.MULTILINE)
        if not count_match:
            raise ValidationError(f"{existing_sp_id} missing use_count")
        new_count = int(count_match.group(2)) + increment
        block = block[: count_match.start()] + count_match.group(1) + str(new_count) + block[count_match.end() :]
    if additions.get("last_used"):
        last_match = re.search(r"^(\*\*last_used\*\*：)(.+)$", block, flags=re.MULTILINE)
        if not last_match:
            raise ValidationError(f"{existing_sp_id} missing last_used")
        desired = str(additions["last_used"])
        block = block[: last_match.start()] + last_match.group(1) + desired + block[last_match.end() :]
    return text[:start] + block + text[end:], block != original


def _bind_corrections(changes: list[tuple[dict, str, str]], records: list[dict]) -> list[dict]:
    """Only a new, evidence-sharing correction for this bank row can replace an old fact."""
    bindings = []
    for action, field, value in changes:
        item_id = action["record_id"]
        cited = [ref["binding"] for ref in action["_resolved_evidence"]
                 if any(value in text for text in evidence_texts([ref]))]
        for record in records:
            event = record["event"]
            if (event["kind"] == "correction" and item_id in _bank_targets(event)
                    and value in event["correction"]
                    and any(ref in cited for ref in record["evidence_refs"])):
                bindings.append({"action_id": action["action_id"], "record_id": item_id,
                                 "field": field, "event_id": record["event_id"]})
                break
        else:
            raise ValidationError(f"corrected {field} needs a matching new correction event for the same bank row")
    return bindings


def _simulate(
    actions: list[dict[str, Any]],
    unresolved: list[dict[str, Any]],
    *,
    master_rows: list[dict[str, Any]],
    mastered_rows: list[dict[str, Any]],
    sp_text: str,
    review_status_records: list[dict[str, Any]],
    learning_event_records: list[dict[str, Any]],
    study_date: str,
    dry_run: bool,
    correction_bindings: list[dict] | None = None,
) -> tuple[
    list[dict[str, Any]], list[dict[str, Any]], str, list[dict[str, Any]],
    list[dict[str, Any]], int, int, list[dict[str, Any]],
]:
    master = [dict(row) for row in master_rows]
    mastered = [dict(row) for row in mastered_rows]
    patterns = sp_text
    review_records = [dict(row) for row in review_status_records]
    learning_records = [dict(row) for row in learning_event_records]
    results: list[dict[str, Any]] = []
    safe_count = 0
    unresolved_count = 0
    counted: dict[tuple[str, ...], set[tuple[str, str]]] = {}
    corrections: list[tuple[dict, str, str]] = []

    def claim_increase(action: dict, *target: str) -> None:
        # A citation may document several uses. Reordering or repeating it adds no new evidence.
        cited = {(ref["package_sha256"], ref["pointer"]) for ref in action.get("evidence_refs", ())}
        previous = counted.setdefault(target, set())
        if cited and cited <= previous:
            raise ValidationError("repeated count increase requires new evidence for the same target")
        previous.update(cited)

    for action in actions:
        kind = action["action_type"]
        result = {
            "action_id": action["action_id"],
            "action_type": kind,
            "target": action.get("target", kind),
        }
        if "evidence_refs" in action:
            result["evidence_refs"] = action["evidence_refs"]
        if "_resolved_evidence" in action:
            result["resolved_evidence"] = [
                row["binding"] for row in action["_resolved_evidence"]
            ]
        if kind == "skip_duplicate":
            result.update(result="skipped", message=action["reason"])
            results.append(result)
            continue
        if kind == "master_bank_insert":
            row = dict(action["row"])
            normalized = normalize_item(row["item"])
            existing_rows = [existing for existing in master if normalize_item(existing["item"]) == normalized]
            if existing_rows:
                proposed = {key: str(value) for key, value in row.items() if key != "id"}
                exact = any(all(str(existing.get(key, "")) == value for key, value in proposed.items()) for existing in existing_rows)
                if exact:
                    result.update(result="skipped", message="idempotent existing master_bank row")
                    results.append(result)
                    continue
                raise ValidationError(f"master_bank_insert conflicts with existing item: {row['item']}")
            if action.get("_media_insert") and normalized in effective_mastered_norms(mastered, review_records):
                raise ValidationError("media master_bank_insert requires reactivation of the mastered item")
            row["id"] = _next_master_id(master, row["date"])
            claim_increase(action, "bank", row["id"], str(row["meaning"]))
            master.append(row)
            result["assigned_id"] = row["id"]
        elif kind == "master_bank_update":
            matches = [row for row in master if row["id"] == action["record_id"]]
            if len(matches) != 1:
                raise ValidationError(f"master_bank_update record_id not unique: {action['record_id']}")
            updates = {key: str(value) for key, value in action["updates"].items()}
            changes = {key: value for key, value in updates.items() if str(matches[0].get(key, "")) != value}
            if not changes:
                result.update(result="skipped", assigned_id=action["record_id"], message="idempotent no-change update")
                results.append(result)
                continue
            if "source_sentence" in changes and action.get("_correction_sources"):
                article = str(matches[0].get("source_article", ""))
                if ((article.endswith(".md") or article.startswith(("RAW-ARTICLE-", "EXAM-READING-")))
                        and article not in action["_correction_sources"]):
                    raise ValidationError("needs_user: corrected source_sentence conflicts with the recorded article")
            if "appear_count" in changes:
                previous = str(matches[0].get("appear_count", "")).strip()
                if not previous or (previous.isdecimal() and int(changes["appear_count"]) > int(previous)):
                    meaning = changes.get("meaning", str(matches[0].get("meaning", "")))
                    claim_increase(action, "bank", action["record_id"], meaning)
            for field in ("meaning", "source_sentence"):
                if field in changes:
                    corrections.append((action, field, changes[field]))
            matches[0].update(changes)
            result["assigned_id"] = action["record_id"]
        elif kind == "mastered_insert":
            row = dict(action["row"])
            normalized = normalize_item(row["item"])
            existing_rows = [existing for existing in mastered if normalize_item(existing["item"]) == normalized]
            if existing_rows:
                if any(all(str(existing.get(key, "")) == str(value) for key, value in row.items()) for existing in existing_rows):
                    result.update(result="skipped", message="idempotent existing mastered row")
                    results.append(result)
                    continue
                if str(row["mastered_date"]) < max(str(existing["mastered_date"]) for existing in existing_rows):
                    raise ValidationError("new mastery proof cannot regress the recorded chronology")
            mastered.append(row)
            review_records.append(append_review_status_record(
                review_records, event_type="independent_mastery_confirmed", item=row["item"],
                bank_id=row["matched_id"], study_date=study_date,
                source_capture_event_ids=[ref["package_id"] for ref in action["evidence_refs"]],
                sentence_evidence=[{"evidence_sentence": row["evidence_sentence"], "proof_note": row["proof_note"]}],
                reason=action["reason"],
            ))
        elif kind == "sentence_pattern_append":
            title_norm = normalize_item(action["fields"]["title"])
            if any(title_norm == normalize_item(match[2]) for match in SP_HEADING_RE.finditer(patterns)):
                raise ValidationError("sentence_pattern_append duplicate title must use sentence_pattern_merge")
            card_id = _next_sp_id(patterns)
            if action["fields"]["use_count"]:
                claim_increase(action, "pattern", card_id)
            if not patterns.endswith("\n"):
                patterns += "\n"
            patterns += "\n" + _render_sp_card(card_id, action["fields"])
            result["assigned_id"] = card_id
        elif kind == "sentence_pattern_merge":
            if action["additions"].get("use_count_increment"):
                claim_increase(action, "pattern", action["existing_sp_id"])
            patterns, changed = _merge_sp_card(patterns, action["existing_sp_id"], action["additions"])
            if not changed:
                result.update(result="skipped", assigned_id=action["existing_sp_id"], message="idempotent SP merge")
                results.append(result)
                continue
            result["assigned_id"] = action["existing_sp_id"]
        elif kind in {"review_exclusion_append", "review_reactivation_append"}:
            source_ids = action.get("source_capture_event_ids") or [
                ref["package_id"] for ref in action.get("evidence_refs", [])
            ]
            event_type = (
                "exclude_from_review"
                if kind == "review_exclusion_append"
                else "reactivate_for_review"
            )
            if any(
                row.get("event_type") == event_type
                and normalize_item(str(row.get("item", "")))
                == normalize_item(action["item"])
                and row.get("bank_id") == action["bank_id"]
                and row.get("source_capture_event_ids") == source_ids
                for row in review_records
            ):
                result.update(result="skipped", message="idempotent review status event")
                results.append(result)
                continue
            record = append_review_status_record(
                review_records,
                event_type=event_type,
                item=action["item"],
                bank_id=action["bank_id"],
                study_date=study_date,
                source_capture_event_ids=source_ids,
                sentence_evidence=action["sentence_evidence"],
                reason=action["reason"],
            )
            review_records.append(record)
            result["assigned_id"] = record["event_id"]
        elif kind == "learning_event_append":
            event = action["event"]
            bank_ids = {row["id"] for row in master}
            sp_ids = {match[1] for match in SP_HEADING_RE.finditer(patterns)}
            if not set(event["bank_ids"]).issubset(bank_ids) or not set(event["sentence_pattern_ids"]).issubset(sp_ids):
                raise ValidationError("learning event targets missing formal bank/SP identities")
            known_concepts = {"bank:" + key for key in bank_ids} | {"sp:" + key for key in sp_ids}
            if not set(event["concept_ids"]).issubset(known_concepts):
                raise ValidationError("learning event concept identity is not a current bank/SP concept")
            record, created = append_learning_event(
                learning_records, event, [row["binding"] for row in action["_resolved_evidence"]],
                visibility=action["_learning_visibility"],
            )
            result["assigned_id"] = record["event_id"]
            result["learning_event_sha256"] = record["record_sha256"]
            result["learning_event_visibility"] = action["_learning_visibility"]
            if "writing_memory" in event:
                w = event["writing_memory"]
                result["writing_contract"] = w["version"]
                result["writing_binding"] = {k:w[k] for k in ("point_key","stage","attempt_id","message_id")}
            if "writing" in event:
                w = event["writing"]
                result["writing_contract"] = w["contract"]
                result["writing_binding"] = {k:w[k] for k in ("lesson_sha256", "asset_id", "direction", "phase")}
                result["writing_binding"].update(source_id=event["source_id"], unit_id=event["unit_id"])
            result["learning_event_targets"] = {
                "vocabulary": sorted(set(event["bank_ids"]) | {key[5:] for key in event["concept_ids"] if key.startswith("bank:")}),
                "sentence_patterns": sorted(set(event["sentence_pattern_ids"]) | {key[3:] for key in event["concept_ids"] if key.startswith("sp:")}),
            }
            if not created:
                result.update(result="skipped", message="idempotent formal learning event")
                results.append(result)
                continue
            # Only actual learning evidence changes eligibility. A's proposal
            # acceptance/rejection is retained without inventing learner mastery.
            if status_event := _review_effect(event):
                affected = _bank_targets(event)
                for bank_row in master:
                    if bank_row["id"] in affected:
                        review_records.append(append_review_status_record(
                            review_records, event_type=status_event, item=bank_row["item"], bank_id=bank_row["id"],
                            study_date=parse_iso_date(event["observed_at"]),
                            source_capture_event_ids=[ref["package_id"] for ref in action["evidence_refs"]],
                            sentence_evidence=[{"learning_event_id": record["event_id"], "user_response": event["user_response"]}],
                            reason=action["reason"],
                            observed_at=event["observed_at"],
                        ))
        safe_count += 1
        result.update(result="would_apply" if dry_run else "applied", message=action["reason"])
        results.append(result)
    if correction_bindings is not None:
        correction_bindings.extend(_bind_corrections(corrections, learning_records[len(learning_event_records):]))
    for decision in unresolved:
        unresolved_count += 1
        unresolved_result = {
                "action_id": decision["action_id"],
                "action_type": "needs_user",
                "target": decision["target"],
                "result": "needs_user",
                "message": decision["reason"],
            }
        if "evidence_refs" in decision:
            unresolved_result["evidence_refs"] = decision["evidence_refs"]
        if "_resolved_evidence" in decision:
            unresolved_result["resolved_evidence"] = [
                row["binding"] for row in decision["_resolved_evidence"]
            ]
        results.append(unresolved_result)
    return (
        master, mastered, patterns, review_records, results,
        safe_count, unresolved_count,
        learning_records,
    )


def _validated_journal_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    expected_previous = "0" * 64
    for expected_sequence, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip():
            raise ValidationError(f"journal blank record at {path}:{expected_sequence}")
        record = json.loads(line)
        if not isinstance(record, dict):
            raise ValidationError(f"journal record is not an object at {path}:{expected_sequence}")
        core = {key: value for key, value in record.items() if key != "record_sha256"}
        if record.get("sequence") != expected_sequence:
            raise ValidationError(f"journal sequence break at {path}:{expected_sequence}")
        if record.get("previous_sha256") != expected_previous:
            raise ValidationError(f"journal previous hash break at {path}:{expected_sequence}")
        if object_sha256(core) != record.get("record_sha256"):
            raise ValidationError(f"journal record hash mismatch at {path}:{expected_sequence}")
        expected_previous = record["record_sha256"]
        records.append(record)
    return records


def _append_journal(path: Path, receipt_id: str, event_type: str, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    file_existed = path.exists()
    previous_hash = "0" * 64
    sequence = 1
    if path.exists():
        records = _validated_journal_records(path)
        if records:
            previous_hash = records[-1]["record_sha256"]
            sequence = len(records) + 1
    core = {
        "sequence": sequence,
        "receipt_id": receipt_id,
        "event_type": event_type,
        "at": utc_now(),
        "previous_sha256": previous_hash,
        "data": data,
    }
    record = {**core, "record_sha256": object_sha256(core)}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    if not file_existed:
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def _restore_preimages(transaction: dict, paths: dict[str, Path], *, snapshot: dict | None = None) -> dict[str, str]:
    """Validate the whole rollback before replacing anything, including the absent-file state."""
    before = transaction["prehashes"]
    proposed = transaction["proposed_hashes"]
    existed = transaction.get("preexists")
    if existed is not None and (not isinstance(existed, dict) or set(existed) != set(paths)
            or any(type(v) is not bool for v in existed.values())):
        raise ValidationError("invalid rollback file existence map")
    if snapshot is not None:
        if any(snapshot.get(name, {}).get("sha256") != digest for name, digest in before.items()):
            raise ValidationError("rollback snapshot differs from the original formal hashes")
        frozen = {k: row.get("exists", True) for k, row in snapshot.items() if k in paths}
        if existed is not None and any(frozen[k] != existed[k] for k in frozen if "exists" in snapshot[k]):
            raise ValidationError("rollback presence map differs from the frozen snapshot")
        if existed is None and all("exists" in snapshot[k] for k in paths if k in {"learning_events", "review_exclusion_ledger"}):
            existed = frozen
    restore = {}
    for name, path in paths.items():
        backup = Path(transaction["preimages"][name])
        if not backup.is_file() or file_sha256(backup) != before[name]:
            raise ValidationError(f"recovery preimage missing or corrupt: {backup}")
        current = _optional_file_sha256(path)
        if current not in {before[name], proposed[name]}:
            raise ValidationError(f"external drift during rollback: {name}")
        # Old transactions have no presence map. Never infer that an empty file may be removed.
        present = existed[name] if existed is not None else (before[name] != bytes_sha256(b"") or path.exists())
        if not present and (name not in {"learning_events", "review_exclusion_ledger"}
                            or before[name] != bytes_sha256(b"")):
            raise ValidationError(f"invalid absent preimage: {name}")
        if path.exists() == present and current == before[name]:
            continue
        if not present and (current != proposed[name] or proposed[name] == before[name]):
            raise ValidationError(f"unexpected new ledger during rollback: {name}")
        restore[name] = backup if present else None
    for name, backup in restore.items():
        if backup is not None:
            atomic_write_bytes(paths[name], backup.read_bytes())
        else:
            paths[name].unlink()
            directory = os.open(paths[name].parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    restored = {name: _optional_file_sha256(path) for name, path in paths.items()}
    if restored != before or (existed is not None and existed != {k: p.exists() for k, p in paths.items()}):
        raise ValidationError("recovery rollback differs from the original files")
    return restored


def _verify_csv(path: Path, header: list[str], expected: list[dict]) -> None:
    rows = read_csv(path, header)
    if len(rows) != len(expected) or any(
            row[key] != ("" if original[key] is None else str(original[key]))
            for row, original in zip(rows, expected) for key in header):
        raise ValidationError(f"written CSV rows differ from the validated proposal: {path.name}")


def apply_nightly(
    state_dir: Path,
    repo_root: Path,
    *,
    manifest_path: Path,
    actions_path: Path,
    apply: bool = False,
    authorization: str | None = None,
    authorized_at: str | None = None,
    authorization_origin: dict[str, str] | None = None,
    support_preflight_path: Path | None = None,
    fault_after_replacements: int | None = None,
    fault_after_commit: bool = False,
    fault_after_receipt: bool = False,
    publication_runner: Any = None,
) -> tuple[Path, dict[str, Any]]:
    state_dir = state_dir.resolve()
    repo_root = repo_root.resolve()
    manifest_path = manifest_path.resolve()
    actions_path = actions_path.resolve()
    manifest = load_json(manifest_path)
    if apply and manifest.get("schema_version") == "english_nightly_manifest_v2":
        raise ValidationError(
            "english_nightly_manifest_v2 is legacy read-only; new formal apply requires v3"
        )
    if manifest.get("schema_version") == "english_nightly_manifest_v3":
        from .sentence_support import sentence_support_required

        sentence_support_required(manifest)
    actions_doc = load_json(actions_path)
    manifest_sha = file_sha256(manifest_path)
    actions_sha = file_sha256(actions_path)
    from .web_review_gate import validate_writer_admission
    validate_writer_admission(state_dir, manifest, actions_path)
    package_roots = _validate_sol_envelope(actions_doc, manifest, manifest_sha)
    if apply:
        from .writing_author import require_reviewed_capture
        require_reviewed_capture(manifest,actions_path,state_dir)
    if apply and authorization != manifest["batch_id"]:
        raise AuthorizationError("apply requires --authorization equal to the exact frozen batch_id")
    model_review_required = False
    if apply and manifest.get("schema_version") == "english_nightly_manifest_v3" and manifest["package_documents"]:
        from .formal_model_review import formal_model_review_enabled, prepare_formal_model_review
        model_review_required = formal_model_review_enabled(state_dir)
    if apply:
        from .backlog import _existing_closeout_for_batch
        committed = _existing_closeout_for_batch(state_dir, manifest, actions_doc["action_set_id"])
        if committed:
            if committed[1]["actions_sha256"] != actions_sha:
                raise ValidationError("committed action set has different bytes")
            return committed
    # Current proposal rules apply only after ruling out a byte-identical, committed retry.
    _validate_fresh_actions(actions_doc, manifest, package_roots, repo_root, require_assets=apply)
    if manifest.get("schema_version") == "english_nightly_manifest_v3":
        auth = manifest.get("authorization", {})
        if (not isinstance(auth, dict) or auth.get("command") != "apply-nightly"
                or auth.get("batch_id") != manifest.get("batch_id") or auth.get("study_date") != manifest.get("study_date")):
            raise AuthorizationError("writer authorization does not identify the frozen batch")
        limits = authorization_limits(auth.get("scope"), auth.get("fields"), auth.get("targets"))
        if frozen_batch_id(manifest, limits) != manifest["batch_id"]:
            raise AuthorizationError("writer scope or frozen batch identity changed")
    if apply:
        origin = _validated_origin(manifest, authorization_origin)
    support_preflight_binding: dict[str, Any] | None = None
    if apply and manifest.get("schema_version") == "english_nightly_manifest_v3":
        from .sentence_support import (
            support_preflight_receipt_path,
            validate_sentence_support_preflight,
        )

        resolved_preflight = support_preflight_path or support_preflight_receipt_path(
            state_dir, manifest["study_date"], manifest["batch_id"]
        )
        preflight_receipt, _ = validate_sentence_support_preflight(
            state_dir,
            manifest_path=manifest_path,
            actions_path=actions_path,
            receipt_path=resolved_preflight,
        )
        resolved_preflight = resolved_preflight.resolve(strict=True)
        support_preflight_binding = {
            "support_preflight_receipt_id": preflight_receipt["receipt_id"],
            "support_preflight_receipt_path": str(resolved_preflight),
            "support_preflight_receipt_sha256": file_sha256(resolved_preflight),
            "support_proposal_sha256": preflight_receipt["proposal_sha256"],
        }
    scoped_event = next((row["learning_event_scope"] for row in manifest["package_documents"]
                         if "learning_event_scope" in row), None)
    started_at = utc_now()
    mode = "apply" if apply else "dry_run"
    receipt_id = "EN-RECEIPT-" + object_sha256(
        {"batch_id": manifest["batch_id"], "action_set_id": actions_doc["action_set_id"], "mode": mode, "time_ns": time.time_ns()}
    )[:16].upper()
    study_date = manifest["study_date"]
    journal_path = state_dir / "nightly" / study_date / f"{manifest['batch_id']}.journal.jsonl"
    receipt_path = state_dir / "receipts" / "nightly" / study_date / f"{receipt_id}.json"
    lock_path = state_dir / "locks" / "formal.lock"
    formal_paths = resolve_formal_paths(repo_root)
    formal_paths["review_exclusion_ledger"] = (
        repo_root / "bank" / "review_exclusion_ledger.jsonl"
    ).resolve()
    if "learning_events" in manifest.get("formal_snapshot", {}):
        formal_paths["learning_events"] = learning_events_path(repo_root).resolve()
    expected = {name: manifest["formal_snapshot"][name]["sha256"] for name in formal_paths}
    model_review = None
    # Hash before calling a provider. The writer repeats the CAS under its
    # original lock, so reviewing a draft cannot race a different commit.
    if (model_review_required and not _open_transaction_paths(state_dir)
            and {name: _optional_file_sha256(path) for name, path in formal_paths.items()} == expected):
        model_review = prepare_formal_model_review(state_dir, repo_root, manifest, actions_doc,
                                                   manifest_sha, actions_sha)
    evidence_binding = dict(support_preflight_binding or {})
    if model_review:
        evidence_binding["formal_model_review"] = model_review

    with exclusive_lock(lock_path):
        pending_transactions = _open_transaction_paths(state_dir)
        if pending_transactions:
            raise ValidationError(f"recovery_required: open formal transactions {pending_transactions}")
        if apply:
            committed = _existing_closeout_for_batch(state_dir, manifest, actions_doc["action_set_id"])
            if committed:
                if committed[1]["actions_sha256"] != actions_sha:
                    raise ValidationError("committed action set has different bytes")
                return committed
        prehashes = {
            name: _optional_file_sha256(path)
            for name, path in formal_paths.items()
        }
        preexists = {name: path.exists() for name, path in formal_paths.items()}
        _append_journal(journal_path, receipt_id, "started", {"mode": mode, "prehashes": prehashes})
        if prehashes != expected or any(manifest["formal_snapshot"][name].get("exists", present) != present
                                         for name, present in preexists.items()):
            receipt = {
                "schema_version": "english_apply_receipt_v1",
                "receipt_id": receipt_id,
                "batch_id": manifest["batch_id"],
                "action_set_id": actions_doc["action_set_id"],
                "mode": mode,
                "status": "CAS_CONFLICT",
                "started_at": started_at,
                "completed_at": utc_now(),
                "authorization": None,
                "manifest_sha256": manifest_sha,
                "actions_sha256": actions_sha,
                "lock_path": str(lock_path),
                "journal_path": str(journal_path),
                "formal_prehashes": prehashes,
                "proposed_posthashes": {},
                "formal_posthashes": prehashes,
                "formal_files_changed": False,
                "formal_write_count": 0,
                "action_results": [],
                "validation": {"status": "FAIL", "reason": "formal prehash drift", "expected": expected},
                **evidence_binding,
            }
            _append_journal(journal_path, receipt_id, "cas_conflict", receipt["validation"])
            atomic_write_json(receipt_path, receipt)
            return receipt_path, receipt
        if model_review_required and not model_review:
            raise ValidationError("formal model review pre-transaction binding is missing; resume this batch")
        if model_review_required:
            if file_sha256(manifest_path) != manifest_sha or file_sha256(actions_path) != actions_sha:
                raise ValidationError("formal draft changed while preparing model review")
            # Source packages are immutable by contract. Recheck the bytes
            # after network work before using the already resolved action set.
            validate_sol_actions(load_json(actions_path), manifest, manifest_sha, repo_root=repo_root)

        master_rows = read_csv(formal_paths["master_bank"], MASTER_HEADER)
        mastered_rows = read_csv(formal_paths["mastered_items"], MASTERED_HEADER)
        sp_text = formal_paths["sentence_patterns"].read_text(encoding="utf-8")
        review_status_records = load_review_status_ledger(
            formal_paths["review_exclusion_ledger"]
        )
        original_review_count = len(review_status_records)
        learning_event_records = load_learning_events(learning_events_path(repo_root))
        correction_bindings = []
        (
            master, mastered, patterns, review_status_records,
            results, safe_count, unresolved_count,
            learning_event_records,
        ) = _simulate(
            actions_doc["actions"],
            actions_doc["unresolved"],
            master_rows=master_rows,
            mastered_rows=mastered_rows,
            sp_text=sp_text,
            review_status_records=review_status_records,
            learning_event_records=learning_event_records,
            study_date=study_date,
            dry_run=not apply,
            correction_bindings=correction_bindings if manifest["schema_version"] == "english_nightly_manifest_v3" else None,
        )
        changed_action_types = {
            result["action_type"]
            for result in results
            if result["result"] in {"would_apply", "applied"}
        }
        proposed_bytes = {
            "master_bank": (
                serialize_csv(master, MASTER_HEADER)
                if changed_action_types & {"master_bank_insert", "master_bank_update"}
                else _optional_file_bytes(formal_paths["master_bank"])
            ),
            "mastered_items": (
                serialize_csv(mastered, MASTERED_HEADER)
                if "mastered_insert" in changed_action_types
                else _optional_file_bytes(formal_paths["mastered_items"])
            ),
            "sentence_patterns": (
                patterns.encode("utf-8")
                if changed_action_types & {"sentence_pattern_append", "sentence_pattern_merge"}
                else _optional_file_bytes(formal_paths["sentence_patterns"])
            ),
            "review_exclusion_ledger": (
                serialize_review_status_ledger(review_status_records)
                if len(review_status_records) != original_review_count
                else _optional_file_bytes(
                    formal_paths["review_exclusion_ledger"]
                )
            ),
        }
        if "learning_events" in formal_paths:
            proposed_bytes["learning_events"] = (
                serialize_learning_events(learning_event_records)
                if "learning_event_append" in changed_action_types
                else _optional_file_bytes(formal_paths["learning_events"])
            )
        validate_sentence_patterns_text(patterns)
        proposed_hashes = {name: bytes_sha256(data) for name, data in proposed_bytes.items()}
        if (manifest["schema_version"] == "english_nightly_manifest_v3"
                and any(name not in limits["scope"] and proposed_hashes[name] != prehashes[name] for name in formal_paths)):
            raise AuthorizationError("proposed files exceed the frozen authorization")
        _append_journal(
            journal_path,
            receipt_id,
            "validated",
            {"safe_action_count": safe_count, "unresolved_count": unresolved_count, "proposed_hashes": proposed_hashes},
        )
        authorization_record = None
        if apply:
            authorization_record = {
                "command": "apply-nightly",
                "batch_id": manifest["batch_id"],
                "study_date": study_date,
                "authorized_at": authorized_at or utc_now(),
                **limits,
                "origin": origin,
                **{key: manifest[key] for key in ("local_review_id", "web_review_id") if key in manifest},
                **({"learning_event_scope": scoped_event} if scoped_event is not None else {}),
            }
            before_commit = {
                name: _optional_file_sha256(path)
                for name, path in formal_paths.items()
            }
            if before_commit != prehashes or preexists != {key: path.exists() for key, path in formal_paths.items()}:
                raise ValidationError("formal files drifted after lock acquisition")
            transaction_dir = state_dir / "nightly" / study_date / manifest["batch_id"] / "transactions" / receipt_id
            backup_dir = transaction_dir / "preimages"
            staged_dir = transaction_dir / "staged"
            for name, path in formal_paths.items():
                atomic_write_bytes(
                    backup_dir / path.name, _optional_file_bytes(path)
                )
                atomic_write_bytes(staged_dir / path.name, proposed_bytes[name])
            transaction_path = transaction_dir / "transaction.json"
            transaction = {
                "schema_version": "english_formal_transaction_v1",
                "receipt_id": receipt_id,
                "batch_id": manifest["batch_id"],
                "study_date": study_date,
                "status": "prepared",
                "journal_path": str(journal_path),
                "formal_paths": {name: str(path) for name, path in formal_paths.items()},
                "preimages": {name: str(backup_dir / path.name) for name, path in formal_paths.items()},
                "staged": {name: str(staged_dir / path.name) for name, path in formal_paths.items()},
                "prehashes": prehashes,
                "preexists": preexists,
                "authorization": authorization_record,
                "proposed_hashes": proposed_hashes,
                "safe_action_count": safe_count,
                "unresolved_count": unresolved_count,
                "receipt_path": str(receipt_path),
                **evidence_binding,
                "replaced": [],
            }
            atomic_write_json(transaction_path, transaction)
            _append_journal(journal_path, receipt_id, "transaction_prepared", {"path": str(transaction_path)})
            from .memory_lifecycle import mark_transaction_memory_pending
            mark_transaction_memory_pending(repo_root, state_dir, transaction_path, transaction,
                manifest_sha256=manifest_sha, actions_sha256=actions_sha,
                package_ids=manifest.get("package_ids", []), package_sha256s=manifest.get("package_sha256s", []),
                action_results=results)
            replaced: list[str] = []
            try:
                for name, path in formal_paths.items():
                    if proposed_hashes[name] != prehashes[name]:
                        atomic_write_bytes(path, proposed_bytes[name])
                        replaced.append(name)
                        transaction["status"] = "committing"
                        transaction["replaced"] = list(replaced)
                        atomic_write_json(transaction_path, transaction)
                        if fault_after_replacements is not None and len(replaced) >= fault_after_replacements:
                            raise SimulatedWriterCrash(str(transaction_path))
                posthashes = {
                    name: _optional_file_sha256(path)
                    for name, path in formal_paths.items()
                }
                if posthashes != proposed_hashes or any(path.exists() != (preexists[name] or name in replaced)
                                                          for name, path in formal_paths.items()):
                    raise ValidationError("post-write hashes differ from proposed hashes")
                _verify_csv(formal_paths["master_bank"], MASTER_HEADER, master)
                _verify_csv(formal_paths["mastered_items"], MASTERED_HEADER, mastered)
                if file_sha256(manifest_path) != manifest_sha or file_sha256(actions_path) != actions_sha:
                    raise ValidationError("writer inputs drifted before post-write verification")
                _validate_sol_envelope(load_json(actions_path), manifest, manifest_sha)
                validate_receipt_resolved_evidence({"action_results": results}, manifest)
                validate_media_sentences(actions_doc["actions"], package_roots, repo_root=repo_root, require_assets=True)
            except Exception:
                restored = _restore_preimages(transaction, formal_paths)
                _append_journal(journal_path, receipt_id, "rolled_back", {"replaced": replaced})
                transaction["status"] = "rolled_back"
                transaction["posthashes"] = restored
                atomic_write_json(transaction_path, transaction)
                from .memory_lifecycle import release_rolled_back_memory_intent
                release_rolled_back_memory_intent(repo_root, state_dir, transaction_path, transaction)
                raise
            status = "PARTIAL" if unresolved_count else ("APPLIED" if safe_count else "NO_ACTION")
            write_count = safe_count
            changed = posthashes != prehashes
            _append_journal(journal_path, receipt_id, "committed_pending_receipt", {"status": status, "posthashes": posthashes})
            transaction["status"] = "committed_pending_receipt"
            transaction["posthashes"] = posthashes
            atomic_write_json(transaction_path, transaction)
            if fault_after_commit:
                raise SimulatedWriterCrash(str(transaction_path))
        else:
            posthashes = {
                name: _optional_file_sha256(path)
                for name, path in formal_paths.items()
            }
            status = "DRY_RUN_PARTIAL" if unresolved_count else ("DRY_RUN_VALID" if safe_count else "DRY_RUN_NO_ACTION")
            write_count = 0
            changed = False
            _append_journal(journal_path, receipt_id, "dry_run_complete", {"status": status})

        receipt = {
            "schema_version": "english_apply_receipt_v1",
            "receipt_id": receipt_id,
            "batch_id": manifest["batch_id"],
            "action_set_id": actions_doc["action_set_id"],
            "mode": mode,
            "status": status,
            "started_at": started_at,
            "completed_at": utc_now(),
            "authorization": authorization_record,
            "manifest_sha256": manifest_sha,
            "actions_sha256": actions_sha,
            "package_ids": manifest.get("package_ids", []),
            "package_sha256s": manifest.get("package_sha256s", []),
            "lock_path": str(lock_path),
            "journal_path": str(journal_path),
            "formal_prehashes": prehashes,
            "proposed_posthashes": proposed_hashes,
            "formal_posthashes": posthashes,
            "formal_files_changed": changed,
            "formal_write_count": write_count,
            "action_results": results,
            "package_dispositions": {
                package_id: (
                    "incomplete" if scoped_event is not None else
                    "needs_user"
                    if any(
                        result.get("result") == "needs_user"
                        and any(
                            ref.get("package_id") == package_id
                            for ref in result.get("evidence_refs", [])
                            if isinstance(ref, dict)
                        )
                        for result in results
                    )
                    else (
                        "completed"
                        if any(
                            result.get("result") in {"applied", "skipped"}
                            and any(
                                ref.get("package_id") == package_id
                                for ref in result.get("evidence_refs", [])
                                if isinstance(ref, dict)
                            )
                            for result in results
                        )
                        else "incomplete"
                    )
                )
                for package_id in manifest.get("package_ids", [])
            },
            "validation": {
                "status": "PASS" if not unresolved_count else "PARTIAL",
                "safe_action_count": safe_count,
                "unresolved_count": unresolved_count,
                **({"correction_events": correction_bindings} if correction_bindings else {}),
                **({"post_write": {"csv": "PASS", "evidence": "PASS"}} if apply else {}),
                "formal_schema": {"master_bank_columns": 13, "mastered_items_columns": 7, "sentence_pattern_fields": 15},
            },
            "archive_status": "pending" if apply else "not_started",
            "workflow_status": (
                "FORMAL_COMMITTED_SUPPORT_PENDING" if apply else status
            ),
            **evidence_binding,
        }
        if apply:
            from .publication import LOCAL_QUALITY_POLICY
            receipt["local_quality_policy"] = LOCAL_QUALITY_POLICY
        atomic_write_json(receipt_path, receipt)
        if apply and fault_after_receipt:
            raise SimulatedWriterCrash(str(receipt_path))
        if apply:
            transaction["status"] = "closed"
            transaction["receipt_sha256"] = file_sha256(receipt_path)
            atomic_write_json(transaction_path, transaction)
            _append_journal(journal_path, receipt_id, "receipt_closed", {"receipt_path": str(receipt_path), "receipt_sha256": transaction["receipt_sha256"]})
    if apply:
        from .publication import complete_formal_closeout
        complete_formal_closeout(repo_root, state_dir, receipt, runner=publication_runner)
    return receipt_path, receipt


def _validate_recovery_commit_binding(
    state_dir: Path,
    transaction_path: Path,
    transaction: dict[str, Any],
    formal_paths: dict[str, Path],
    current_hashes: dict[str, str],
) -> tuple[Path, Path, dict[str, Any], Path]:
    required = {
        "receipt_id", "batch_id", "study_date", "journal_path", "formal_paths",
        "preimages", "staged", "prehashes", "proposed_hashes", "posthashes",
        "receipt_path",
    }
    if not required.issubset(transaction):
        raise ValidationError("recovery committed transaction binding is incomplete")
    receipt_id = str(transaction["receipt_id"])
    batch_id = str(transaction["batch_id"])
    study_date = str(transaction["study_date"])
    canonical_transaction_path = (
        state_dir
        / "nightly"
        / study_date
        / batch_id
        / "transactions"
        / receipt_id
        / "transaction.json"
    ).resolve()
    if transaction_path.resolve() != canonical_transaction_path:
        raise ValidationError("recovery transaction path is not canonical")
    canonical_journal_path = (
        state_dir / "nightly" / study_date / f"{batch_id}.journal.jsonl"
    ).resolve()
    if Path(str(transaction["journal_path"])).resolve() != canonical_journal_path:
        raise ValidationError("recovery transaction journal path is not canonical")
    canonical_receipt_path = (
        state_dir / "receipts" / "nightly" / study_date / f"{receipt_id}.json"
    ).resolve()
    if Path(str(transaction["receipt_path"])).resolve() != canonical_receipt_path:
        raise ValidationError("recovery transaction receipt path is not canonical")
    if not canonical_receipt_path.is_file():
        raise ValidationError("recovery committed receipt is missing")
    receipt = load_json(canonical_receipt_path)
    if (
        receipt.get("schema_version") != "english_apply_receipt_v1"
        or receipt.get("receipt_id") != receipt_id
        or receipt.get("batch_id") != batch_id
        or receipt.get("mode") != "apply"
        or receipt.get("status") not in {"APPLIED", "PARTIAL", "NO_ACTION"}
    ):
        raise ValidationError("recovery committed receipt identity or status mismatch")
    manifest_path = (
        state_dir / "nightly" / study_date / f"{batch_id}.manifest.json"
    ).resolve()
    if not manifest_path.is_file() or receipt.get("manifest_sha256") != file_sha256(manifest_path):
        raise ValidationError("recovery committed receipt manifest binding mismatch")
    manifest = load_json(manifest_path)
    if manifest.get("batch_id") != batch_id or manifest.get("study_date") != study_date:
        raise ValidationError("recovery committed manifest identity mismatch")
    if manifest.get("schema_version") == "english_nightly_manifest_v3":
        binding_fields = {
            "support_preflight_receipt_id",
            "support_preflight_receipt_path",
            "support_preflight_receipt_sha256",
            "support_proposal_sha256",
        }
        if any(
            transaction.get(field) != receipt.get(field)
            for field in binding_fields
        ):
            raise ValidationError(
                "recovery committed support preflight binding mismatch"
            )
        if "authorization" in transaction and transaction["authorization"] != receipt.get("authorization"):
            raise ValidationError("recovery committed authorization binding mismatch")
        if transaction.get("formal_model_review") != receipt.get("formal_model_review"):
            raise ValidationError("recovery committed formal model review binding mismatch")
        preflight_path = Path(
            str(receipt.get("support_preflight_receipt_path") or "")
        )
        if (
            preflight_path.is_symlink()
            or not preflight_path.is_file()
            or file_sha256(preflight_path)
            != receipt.get("support_preflight_receipt_sha256")
        ):
            raise ValidationError(
                "recovery committed support preflight receipt drift"
            )
        preflight = load_json(preflight_path)
        if (
            preflight.get("receipt_id")
            != receipt.get("support_preflight_receipt_id")
            or preflight.get("proposal_sha256")
            != receipt.get("support_proposal_sha256")
            or preflight.get("actions_sha256") != receipt.get("actions_sha256")
        ):
            raise ValidationError(
                "recovery committed support proposal binding mismatch"
            )
    expected_formal_paths = {name: str(value) for name, value in formal_paths.items()}
    if transaction.get("formal_paths") != expected_formal_paths:
        raise ValidationError("recovery committed formal path binding mismatch")
    prehashes = transaction["prehashes"]
    proposed = transaction["proposed_hashes"]
    if current_hashes != proposed or transaction.get("posthashes") != proposed:
        raise ValidationError("recovery committed formal posthash binding mismatch")
    if (
        receipt.get("formal_prehashes") != prehashes
        or receipt.get("proposed_posthashes") != proposed
        or receipt.get("formal_posthashes") != proposed
    ):
        raise ValidationError("recovery committed receipt formal hash binding mismatch")
    for name, digest in prehashes.items():
        preimage = Path(str(transaction["preimages"].get(name, "")))
        staged = Path(str(transaction["staged"].get(name, "")))
        if not preimage.is_file() or file_sha256(preimage) != digest:
            raise ValidationError(f"recovery committed preimage binding mismatch: {name}")
        if not staged.is_file() or file_sha256(staged) != proposed[name]:
            raise ValidationError(f"recovery committed staged binding mismatch: {name}")
    validate_receipt_resolved_evidence(receipt, manifest)
    records = _validated_journal_records(canonical_journal_path)
    receipt_events = [
        record.get("event_type")
        for record in records
        if record.get("receipt_id") == receipt_id
    ]
    for event_type in (
        "started", "validated", "transaction_prepared", "committed_pending_receipt"
    ):
        if event_type not in receipt_events:
            raise ValidationError(f"recovery committed journal missing {event_type}")
    close_records = [
        record
        for record in records
        if record.get("receipt_id") == receipt_id
        and record.get("event_type") == "receipt_closed"
    ]
    if len(close_records) > 1:
        raise ValidationError("recovery committed journal has duplicate receipt_closed")
    if close_records:
        data = close_records[0].get("data", {})
        if (
            data.get("receipt_path") != str(canonical_receipt_path)
            or data.get("receipt_sha256") != file_sha256(canonical_receipt_path)
        ):
            raise ValidationError("recovery committed receipt_closed binding mismatch")
    return canonical_receipt_path, canonical_journal_path, receipt, manifest_path


def recover_nightly(
    state_dir: Path,
    repo_root: Path,
    *,
    transaction_path: Path | None = None,
    publication_runner: Any = None,
    archive_contract: Any = None,
    retry_publication: bool = False,
) -> dict[str, Any]:
    state_dir = state_dir.resolve()
    repo_root = repo_root.resolve()
    candidates = (
        [transaction_path.resolve()]
        if transaction_path is not None
        else sorted((state_dir / "nightly").glob("*/*/transactions/*/transaction.json"))
    )
    lock_path = state_dir / "locks" / "formal.lock"
    base_formal_paths = resolve_formal_paths(repo_root)
    base_formal_paths["review_exclusion_ledger"] = (
        repo_root / "bank" / "review_exclusion_ledger.jsonl"
    ).resolve()
    recovered: list[dict[str, Any]] = []
    closed_receipts: list[tuple[dict[str, Any], Path]] = []
    with exclusive_lock(lock_path):
        for path in candidates:
            transaction = load_json(path)
            formal_paths = dict(base_formal_paths)
            if "learning_events" in transaction.get("formal_paths", {}):
                formal_paths["learning_events"] = learning_events_path(repo_root).resolve()
            if transaction.get("status") not in OPEN_TRANSACTION_STATUSES:
                if transaction.get("status") in {"rolled_back", "recovered_rollback"}:
                    try:
                        from .memory_lifecycle import release_rolled_back_memory_intent
                        release_rolled_back_memory_intent(repo_root, state_dir, path, transaction)
                    except (OSError, ValueError, ValidationError) as exc:
                        recovered.append({"transaction": str(path), "status": "failed", "reason": "memory_rollback_intent:" + type(exc).__name__})
                        continue
                if transaction.get("status") == "closed":
                    try:
                        from .packages import frozen_package_overrides
                        if (not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(transaction.get("study_date", "")))
                                or not re.fullmatch(r"EN-BATCH-\d{8}-[0-9A-F]{12}", str(transaction.get("batch_id", "")))
                                or not re.fullmatch(r"EN-RECEIPT-[0-9A-F]{16}", str(transaction.get("receipt_id", "")))
                                or transaction.get("formal_paths") != {name: str(value) for name, value in formal_paths.items()}):
                            raise ValidationError("closed transaction identity/path binding is invalid")
                        canonical_receipt = state_dir / "receipts/nightly" / transaction["study_date"] / f"{transaction['receipt_id']}.json"
                        manifest_path = state_dir / "nightly" / transaction["study_date"] / f"{transaction['batch_id']}.manifest.json"
                        if transaction.get("receipt_sha256") != file_sha256(canonical_receipt):
                            raise ValidationError("closed transaction receipt hash drift")
                        manifest = load_json(manifest_path)
                        overrides = frozen_package_overrides(state_dir, repo_root, manifest, archive_contract=archive_contract)
                        verified, _ = validate_canonical_writer_closeout(state_dir, canonical_receipt,
                            expected_manifest_path=manifest_path, package_root_overrides=overrides)
                        closed_receipts.append((verified, canonical_receipt))
                    except (OSError, ValueError, ValidationError) as exc:
                        recovered.append({"transaction": str(path), "status": "postformal_pending", "reason": type(exc).__name__})
                        continue
                recovered.append({"transaction": str(path), "status": "skipped", "reason": transaction.get("status")})
                continue
            if transaction.get("formal_paths") != {name: str(value) for name, value in formal_paths.items()}:
                recovered.append({"transaction": str(path), "status": "failed", "reason": "formal path mismatch"})
                continue
            current = {
                name: _optional_file_sha256(value)
                for name, value in formal_paths.items()
            }
            prehashes = transaction["prehashes"]
            proposed = transaction["proposed_hashes"]
            unknown = [name for name, digest in current.items() if digest not in {prehashes[name], proposed[name]}]
            journal_path = Path(transaction["journal_path"])
            if unknown:
                recovered.append({"transaction": str(path), "status": "failed", "reason": f"unknown external drift: {unknown}"})
                _append_journal(journal_path, transaction["receipt_id"], "recovery_blocked", {"unknown": unknown})
                continue
            receipt_path = Path(transaction.get("receipt_path", ""))
            if receipt_path.is_file() and transaction.get("status") in {"committed", "committed_pending_receipt"}:
                canonical_receipt, canonical_journal, _, manifest_path = (
                    _validate_recovery_commit_binding(
                        state_dir,
                        path,
                        transaction,
                        formal_paths,
                        current,
                    )
                )
                close_count = sum(
                    1
                    for record in _validated_journal_records(canonical_journal)
                    if record.get("receipt_id") == transaction["receipt_id"]
                    and record.get("event_type") == "receipt_closed"
                )
                if close_count == 0:
                    _append_journal(
                        canonical_journal,
                        transaction["receipt_id"],
                        "receipt_closed",
                        {
                            "receipt_path": str(canonical_receipt),
                            "receipt_sha256": file_sha256(canonical_receipt),
                        },
                    )
                validate_canonical_writer_closeout(
                    state_dir,
                    canonical_receipt,
                    expected_manifest_path=manifest_path,
                )
                transaction["status"] = "closed"
                transaction["receipt_sha256"] = file_sha256(canonical_receipt)
                atomic_write_json(path, transaction)
                recovered.append({"transaction": str(path), "status": "RECOVERED_COMMIT_WITH_RECEIPT"})
                closed_receipts.append((load_json(canonical_receipt), canonical_receipt))
                continue
            manifest_path = state_dir / "nightly" / transaction["study_date"] / f"{transaction['batch_id']}.manifest.json"
            frozen = load_json(manifest_path) if manifest_path.is_file() else {}
            restored = _restore_preimages(transaction, formal_paths, snapshot=frozen.get("formal_snapshot"))
            transaction["status"] = "recovered_rollback"
            transaction["posthashes"] = restored
            atomic_write_json(path, transaction)
            _append_journal(journal_path, transaction["receipt_id"], "recovered_rollback", {"posthashes": restored})
            from .memory_lifecycle import release_rolled_back_memory_intent
            release_rolled_back_memory_intent(repo_root, state_dir, path, transaction)
            recovered.append({"transaction": str(path), "status": "RECOVERED_ROLLBACK"})
    from .publication import complete_formal_closeout
    from .archive import retry_archived_publication
    from .sentence_visuals import refresh_after_support
    publication_results, teaching_results = [], []
    for receipt, receipt_path in closed_receipts:
        stage = refresh_after_support(repo_root, state_dir, receipt)
        if stage["status"] != "not_required":
            teaching_results.append({"writer_receipt_id": receipt["receipt_id"], **{
                key: stage[key] for key in ("status", "reason", "generation", "components") if key in stage
            }})
        final = retry_archived_publication(state_dir, repo_root, receipt, writer_receipt_path=receipt_path,
            publication_runner=publication_runner, retry_publication=retry_publication)
        publication_results.append(final["publication"] if final is not None else
            complete_formal_closeout(repo_root, state_dir, receipt, runner=publication_runner,
                                    retry_publication=retry_publication))
    local_results = [row["local_quality"] for row in publication_results]
    local_pending = any(row.get("status") != "VERIFIED_CURRENT" for row in local_results)
    publication_pending = (retry_publication or publication_runner is not None) and any(
        row.get("snapshot_status", row.get("status")) not in {"PUBLISHED", "NOT_PRODUCTION_REPO"}
        for row in publication_results)
    recovery_receipt = {
        "schema_version": "english_recovery_receipt_v1",
        "status": "PASS" if not local_pending and not publication_pending and not any(row["status"] in {"failed", "postformal_pending"} for row in recovered) else "PARTIAL",
        "recovered": recovered,
        "formal_write_count": 0,
        "publication": publication_results,
        "local_quality": local_results,
    }
    if teaching_results:
        recovery_receipt["sentence_teaching"] = teaching_results
        if any(row["status"] == "pending" for row in teaching_results):
            recovery_receipt["status"] = "PARTIAL"
    receipt_id = "EN-RECOVERY-" + object_sha256({"time_ns": time.time_ns(), "recovered": recovered})[:16].upper()
    receipt_day = next((load_json(path).get("study_date") for path in candidates if path.is_file()), "unknown-date")
    receipt_path = state_dir / "receipts" / "recovery" / str(receipt_day) / f"{receipt_id}.json"
    recovery_receipt["receipt_id"] = receipt_id
    recovery_receipt["receipt_path"] = str(receipt_path)
    atomic_write_json(receipt_path, recovery_receipt)
    return recovery_receipt
