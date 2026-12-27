#!/usr/bin/env python3
"""Build a review return beside study.zip. Also used by the local importer.

This file travels alone as build_return.py. Keep its dependencies in the
standard library and its checks limited to the public wire protocol.
"""
import argparse
import hashlib
import io
import json
import re
import stat
import zipfile
from os import PathLike
from pathlib import Path, PurePosixPath

CONTRACT = "english-web-review-v1"
BUNDLE_SCHEMA = "english_web_bundle_v1"
ADVICE_SCHEMA = "english_web_advice_v1"
RETURN_SCHEMA = "english_web_return_v1"
WEB_DECISIONS = ("propose", "skip", "needs_context", "already_formal")
COVERAGE_STATUSES = ("drafted", "no_change", "needs_context")
DRAFTS = (
    ("personal-summary", "english_personal_summary_draft_v1", "records"),
    ("vocab-export", "english_vocab_export_draft_v1", "items"),
)
PACKAGE_FIELDS = ("package_id", "package_sha256", "study_date", "source_id", "formal_status")
LOCAL_FIELDS = {"local_decision", "reviewed_formal_version", "reviewer_model", "local_review_id",
                "local_approval", "approval_id", "formal_receipt", "new_formal_version", "followup_evidence_index"}
ACTION_FIELDS = {
    "master_bank_insert": ("row",), "master_bank_update": ("record_id", "updates"),
    "mastered_insert": ("row", "mastery_evidence_kind"), "sentence_pattern_append": ("fields",),
    "sentence_pattern_merge": ("existing_sp_id", "additions"), "skip_duplicate": ("target", "item"),
    "learning_event_append": ("event",), "review_exclusion_append": ("item", "bank_id", "sentence_evidence"),
    "review_reactivation_append": ("item", "bank_id", "sentence_evidence"),
}
SUMMARY_FIELDS = ("key", "aliases", "visibility", "teaching_hint", "episodes", "history_refs")
EPISODE_FIELDS = ("episode_id", "study_date", "first_attempt", "correction", "later_observation",
                  "next_action", "hint_dependence", "evidence_refs")
VOCAB_FIELDS = ("item", "pos", "article_meaning", "priority", "priority_reason", "source_id", "source_article",
                "source_sentence", "source_translation", "usage", "review_note", "existing_bank_id", "export_reason",
                "evidence_refs", "history_refs", "generated_example", "example_status")
VOCAB_ENUMS = {"priority": ("A", "B", "C"),
               "match_status": ("same_sense", "different_sense", "not_found", "needs_context"),
               "effective_status": ("active", "mastered", "review_excluded", "reactivated", "unknown"),
               "export_decision": ("include", "exclude", "needs_context")}


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _object(data, member):
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys)
        if not isinstance(obj, dict):
            raise ValueError("expected object")
        # Reject non-finite numbers and isolated surrogates before any write.
        json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return obj
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid JSON object: " + member) from exc


def inventory(files):
    return [{"path": k, "size": len(v), "sha256": hashlib.sha256(v).hexdigest()}
            for k, v in sorted(files.items())]


def read_archive(path):
    """Check every member before trusting the manifest, without extracting it."""
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        if len(infos) > 20000 or sum(i.file_size for i in infos) > 512 * 1024 * 1024:
            raise ValueError("web ZIP exceeds the bounded archive size")
        files = {}
        for info in infos:
            p = PurePosixPath(info.filename)
            if (info.is_dir() or p.is_absolute() or ".." in p.parts or "\\" in info.filename
                    or str(p) != info.filename or info.filename in files
                    or stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1):
                raise ValueError("web ZIP contains an unsafe or duplicate member")
            files[info.filename] = archive.read(info)
    if "manifest.json" not in files:
        raise ValueError("web ZIP is missing its root manifest.json")
    manifest = _object(files["manifest.json"], "manifest.json")
    if manifest.get("files") != inventory({k: v for k, v in files.items() if k != "manifest.json"}):
        raise ValueError("web ZIP file inventory or actual hash differs")
    return manifest, files


def _covers(values, expected, *, rows=False):
    if not isinstance(values, list) or len(values) != len(expected):
        return False
    if rows:
        values = [row.get("package_id") if isinstance(row, dict) else None for row in values]
    return all(isinstance(v, str) for v in values) and set(values) == set(expected)


def _bindings(source):
    packages = source.get("packages")
    if (source.get("schema_version") != BUNDLE_SCHEMA or source.get("contract_version") != CONTRACT
            or source.get("subject") != "english"
            or not isinstance(source.get("bundle_id"), str)
            or not re.fullmatch(r"EN-BUNDLE-[A-F0-9]{24}", source["bundle_id"])
            or not isinstance(source.get("snapshot"), dict)
            or not isinstance(source["snapshot"].get("source_commit"), str)
            or not isinstance(packages, list) or not packages
            or any(not isinstance(row, dict) or not isinstance(row.get("package_id"), str)
                   or not isinstance(row.get("package_sha256"), str) for row in packages)):
        raise ValueError("invalid original English web bundle")
    bindings = {row["package_id"]: row for row in packages}
    if len(bindings) != len(packages):
        raise ValueError("duplicate original package")
    return bindings


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _public(row):
    if not isinstance(row, dict) or not LOCAL_FIELDS.isdisjoint(row):
        raise ValueError("expected a proposal object without local approval fields")


def _evidence(refs, bindings, inventory_paths):
    if not isinstance(refs, list) or not refs:
        raise ValueError("missing package evidence")
    for ref in refs:
        if not isinstance(ref, dict) or not _text(ref.get("package_id")) or not _text(ref.get("pointer")):
            raise ValueError("invalid evidence reference")
        pid, pointer, kind = ref["package_id"], ref["pointer"], ref.get("kind")
        document, _, fragment = pointer.partition("#")
        if (pid not in bindings or ref.get("package_sha256") != bindings[pid]["package_sha256"]
                or f"packages/{pid}/{document}" not in inventory_paths):
            raise ValueError("evidence outside frozen package inventory")
        if not ((document == "conversation.json" and re.fullmatch(r"/messages/(0|[1-9][0-9]*)", fragment)
                 and kind in ("user_message", "assistant_message", "independent_correct_use"))
                or (document == "source.json" and fragment.startswith("/") and kind == "source_text")
                or (document == "manifest.json" and re.fullmatch(r"/attachments/(0|[1-9][0-9]*)", fragment)
                    and kind in ("question_image", "solution_image", "explanation_image", "user_work_image",
                                 "source_article_image", "other_attachment"))):
            raise ValueError("evidence pointer and kind differ")


def _history(refs, commit, inventory_paths):
    if not isinstance(refs, list):
        raise ValueError("history_refs must be an array")
    for ref in refs:
        if (not isinstance(ref, dict) or not _text(ref.get("path")) or not _text(ref.get("locator"))
                or not isinstance(ref.get("sha256"), str) or not re.fullmatch("[0-9a-f]{64}", ref["sha256"])):
            raise ValueError("invalid history reference")
        if ref.get("origin") == "input_context":
            if inventory_paths.get(ref["path"]) != ref["sha256"]:
                raise ValueError("history reference differs from frozen input")
        elif ref.get("origin") != "study_library" or ref.get("source_commit") != commit:
            raise ValueError("history reference differs from pinned Study Library")


def _draft_row(row, field, commit, bindings, inventory_paths):
    _public(row)
    _history(row.get("history_refs"), commit, inventory_paths)
    if field == "records":
        if (not set(SUMMARY_FIELDS).issubset(row) or not _text(row["key"])
                or row["visibility"] not in ("answer_free", "protected")
                or not isinstance(row["aliases"], list) or not all(map(_text, row["aliases"]))
                or not isinstance(row["episodes"], list) or not row["episodes"]):
            raise ValueError("invalid summary record")
        for episode in row["episodes"]:
            _public(episode)
            if (not set(EPISODE_FIELDS).issubset(episode) or not _text(episode["episode_id"])
                    or episode["hint_dependence"] not in ("none", "hint", "explanation", "not_observed")):
                raise ValueError("invalid summary episode")
            _evidence(episode["evidence_refs"], bindings, inventory_paths)
            if not any(bindings[r["package_id"]].get("study_date") == episode["study_date"]
                       for r in episode["evidence_refs"]):
                raise ValueError("summary date differs from original evidence")
        return
    if (not set(VOCAB_FIELDS).issubset(row) or any(row.get(k) not in values for k, values in VOCAB_ENUMS.items())
            or not _text(row["item"]) or not _text(row["export_reason"]) or row["generated_example"] is not None):
        raise ValueError("invalid vocabulary proposal")
    _evidence(row["evidence_refs"], bindings, inventory_paths)
    status, decision = row["effective_status"], row["export_decision"]
    deferred = decision == "needs_context"
    if row["existing_bank_id"] is not None and not _text(row["existing_bank_id"]):
        raise ValueError("invalid existing bank ID")
    if status in ("mastered", "review_excluded") and decision == "include":
        raise ValueError("excluded item cannot be included")
    if not deferred and not _text(row["source_sentence"]):
        raise ValueError("a missing source sentence requires deferral")
    needs_history = row["existing_bank_id"] is not None or status in ("mastered", "review_excluded", "reactivated")
    if needs_history and not deferred and not any(r["origin"] == "study_library" for r in row["history_refs"]):
        raise ValueError("vocabulary status requires pinned history or deferral")
    allowed = ("pending_local_foundation", "not_required")
    if row["priority"] == "C" or decision == "exclude":
        allowed = ("not_required",)
    elif not deferred:
        allowed = ("pending_local_foundation",)
    if row["example_status"] not in allowed:
        raise ValueError("example status differs from export scope")


def validate_return(source, files):
    """Validate the declared deliverables against the frozen input, including legacy advice-only bundles."""
    bindings = _bindings(source)
    required = source.get("required_return_files", [])
    known = {name + "-draft.json" for name, _, _ in DRAFTS}
    if (not isinstance(required, list) or any(not isinstance(n, str) or n not in known for n in required)
            or len(required) != len(set(required))):
        raise ValueError("invalid required_return_files")
    snapshot = source["snapshot"]
    commit = snapshot["source_commit"]
    # Early advice-only bundles may not carry a separate snapshot_id.
    if (not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit)
            or snapshot.get("snapshot_id", None if required else commit) != commit):
        raise ValueError("snapshot_id differs from pinned source_commit")
    inventory_paths = {entry["path"]: entry["sha256"] for entry in source.get("files", [])}
    advice = _object(files.get("advice.json", b""), "advice.json")
    _public(advice)
    if (advice.get("schema_version") != ADVICE_SCHEMA or advice.get("bundle_id") != source["bundle_id"]
            or advice.get("source_commit") != commit):
        raise ValueError("advice identity or version differs")
    items = advice.get("items")
    if not _covers(items, bindings, rows=True):
        raise ValueError("advice must cover the exact input package set once")
    for item in items:
        _public(item)
        if item.get("support_record") is not None:
            _public(item["support_record"])
        original = bindings[item["package_id"]]
        if item.get("package_sha256") != original["package_sha256"]:
            raise ValueError("advice package hash differs")
        if any(item.get(k) != original.get(k) for k in PACKAGE_FIELDS):
            raise ValueError("advice changed an original package identity or formal status")
        if item.get("decision") not in WEB_DECISIONS:
            raise ValueError("invalid web item decision")
        if item["decision"] == "already_formal" and original.get("formal_status") != "already_formal":
            raise ValueError("already_formal requires a frozen formal receipt")
        if (not isinstance(item.get("actions"), list) or not isinstance(item.get("reason"), str)
                or any(not isinstance(action, dict) for action in item["actions"])):
            raise ValueError("advice actions/reason are missing")
        for action in item["actions"]:
            _public(action)
            kind = action.get("action_type")
            if (not _text(kind) or kind not in ACTION_FIELDS or not set(ACTION_FIELDS[kind]).issubset(action)
                    or not _text(action.get("action_id")) or not _text(action.get("reason"))):
                raise ValueError("unknown or incomplete typed action")
            _evidence(action.get("evidence_refs"), bindings, inventory_paths)
            if kind == "master_bank_insert" and (not isinstance(action["row"], dict)
                                                  or action["row"].get("id") not in ("", None)):
                raise ValueError("new bank IDs are allocated locally")
            if kind == "mastered_insert" and (action["mastery_evidence_kind"] != "independent_correct_use"
                                              or not any(r["kind"] == "independent_correct_use" for r in action["evidence_refs"])):
                raise ValueError("mastery requires independent evidence")
    for name, schema, field in DRAFTS:
        member = name + "-draft.json"
        if member not in files:
            if member in required:
                raise ValueError("required enhancement draft missing: " + member)
            continue
        draft = _object(files[member], member)
        _public(draft)
        coverage = draft.get("package_coverage")
        if (draft.get("schema_version") != schema or draft.get("bundle_id") != source["bundle_id"]
                or draft.get("source_commit") != commit or not isinstance(draft.get(field), list)
                or any(not isinstance(row, dict) for row in draft[field])
                or not _covers(draft.get("package_ids"), bindings) or not _covers(coverage, bindings, rows=True)
                or any(row.get("status") not in COVERAGE_STATUSES
                       or not isinstance(row.get("reason"), str) or not row["reason"].strip() for row in coverage)):
            raise ValueError("enhancement draft identity or package coverage differs: " + member)
        for row in draft[field]:
            _draft_row(row, field, commit, bindings, inventory_paths)
    return items


def build(input_zip, advice_path, output, conversation=None, personal_summaries=None, vocab_draft=None):
    raw = input_zip.read_bytes()
    source = read_archive(io.BytesIO(raw))[0]
    files = {"advice.json": advice_path.read_bytes()}
    if conversation is not None:
        files["web_conversation.json"] = conversation.read_bytes()
    for (name, _, _), path in zip(DRAFTS, (personal_summaries, vocab_draft)):
        if path is not None:
            files[name + "-draft.json"] = path.read_bytes()
    validate_return(source, files)
    manifest = {"schema_version": RETURN_SCHEMA, "contract_version": CONTRACT, "subject": "english",
                "bundle_id": source["bundle_id"], "source_commit": source["snapshot"]["source_commit"],
                "input_zip_sha256": hashlib.sha256(raw).hexdigest(), "files": inventory(files)}
    files["manifest.json"] = json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode()
    if isinstance(output, (str, PathLike)):
        target = Path(output).resolve()
        inputs = (input_zip, advice_path, conversation, personal_summaries, vocab_draft)
        if target.exists() and any(target.samefile(p) for p in inputs if p is not None):
            raise ValueError("output ZIP must not overwrite an input file")
    else:
        can_read = getattr(output, "readable", lambda: hasattr(output, "read"))()
        can_seek = getattr(output, "seekable", lambda: hasattr(output, "seek") and hasattr(output, "tell"))()
        if not can_seek or (not can_read and not isinstance(getattr(output, "name", None), (str, PathLike))):
            raise ValueError("output ZIP stream must support readback")
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        stream = archive.fp
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, (1980,1,1,0,0,0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    # ZipFile closes path-backed outputs but leaves caller-owned streams open.
    # Reopen the completed archive only after its central directory is written.
    try:
        if getattr(stream, "closed", False):
            saved_manifest, saved = read_archive(output)
        elif isinstance(getattr(stream, "name", None), (str, PathLike)) and not getattr(
                stream, "readable", lambda: hasattr(stream, "read"))():
            saved_manifest, saved = read_archive(stream.name)
        else:
            position = stream.tell()
            try:
                saved_manifest, saved = read_archive(stream)
            finally:
                stream.seek(position)
    except (OSError, EOFError, zipfile.BadZipFile) as exc:
        raise ValueError("could not reopen completed return ZIP") from exc
    if saved_manifest != manifest or saved != files:
        raise ValueError("completed return ZIP differs from validated manifest or deliverables")
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--advice", type=Path, required=True)
    parser.add_argument("--conversation", type=Path)
    parser.add_argument("--personal-summaries", type=Path)
    parser.add_argument("--vocab-draft", type=Path)
    parser.add_argument("--output", type=Path, default=Path("advice.zip"))
    args = parser.parse_args()
    try:
        print(build(args.input, args.advice, args.output, args.conversation, args.personal_summaries, args.vocab_draft))
    except ValueError as exc:
        parser.error(str(exc))
