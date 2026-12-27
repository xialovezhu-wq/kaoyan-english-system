"""Native transport and preparation for the English web-review workflow.

Models supply semantic decisions. This module preserves their original artifacts,
binds them to native packages and delegates every formal write to the existing writer.
An optional evidence pre-screen produces advisory sidecars only; it never changes
the deterministic validation, review template, receipt identity or writer gates.
"""
from __future__ import annotations

import argparse
import copy
import io
import json
import os
import re
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from scripts.build_english_web_return import (ADVICE_SCHEMA, BUNDLE_SCHEMA, CONTRACT, DRAFTS, RETURN_SCHEMA,
                                              TRANSCRIPT_GAP, inventory, read_archive, return_validation,
                                              template_uncertainties, transcript_unavailable, validate_return)

from .errors import PipelineError, ValidationError, IdempotencyConflict
from .cold_storage import cold_artifacts, cold_directory, guard_write
from .runtime_paths import REPO_ROOT, bridge_root
from .transport_contracts import ENHANCEMENT, frozen_vocab_history, transport_files
from .packages import (validate_conversation_package, processed_package_sha256s,
                       create_conversation_package, validate_evidence_refs,
                       whole_article_unit_id)
from .util import (LOCAL_ZONE, canonical_bytes, file_sha256, bytes_sha256, object_sha256,
                   load_json, atomic_write_json, utc_now, exclusive_lock)

PACKAGE_ID = re.compile(r"^EN-PKG-(\d{8})-[A-F0-9]{16}$")
SHA = re.compile(r"^[a-f0-9]{64}$")
BRIDGE = bridge_root()


def day(value: str | None = None) -> str:
    value = value or datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    if datetime.strptime(value, "%Y-%m-%d").date().isoformat() != value:
        raise ValidationError("date must be YYYY-MM-DD in Asia/Shanghai")
    return value


def immutable(path: Path, data: bytes) -> None:
    from .packages import _write_immutable
    if path.exists():
        if path.is_symlink() or path.read_bytes() != data:
            raise IdempotencyConflict(f"immutable web artifact differs: {path}")
    else:
        guard_write(path, data)
        _write_immutable(path, data)


def jwrite(path: Path, value: Any) -> None:
    immutable(path, canonical_bytes(value))


def local_snapshot() -> dict[str, Any]:
    sys.path.insert(0, str(BRIDGE)) if str(BRIDGE) not in sys.path else None
    from study_mcp import LibraryStore
    store = LibraryStore(BRIDGE)
    try:
        snap = store.snapshot("english")
        fresh = store.freshness(snap)
        if fresh["status"] != "current":
            raise ValidationError("MCP_SNAPSHOT_PENDING: refresh the existing English publication before bundling")
        identity = snap.identity()
        return {"source_commit": identity["source_commit"],
                "snapshot_id": identity.get("snapshot_id", identity["source_commit"]),
                "publication_target": identity.get("publication_target", "local"),
                "formal_version": fresh["current_formal_version"]}
    finally:
        store.close()


def _freeze_targets(repo: Path, snapshot: dict[str, Any], *, published: bool) -> dict[str, Any]:
    """Bind the local lookup index to the same formal revision as the exported captures."""
    from .formal import validate_sentence_patterns_text
    from .learning_state import formal_versions

    if (not isinstance(snapshot, dict) or snapshot.get("publication_target") != "local"
            or not isinstance(snapshot.get("source_commit"), str)
            or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", snapshot["source_commit"])
            or snapshot.get("snapshot_id") != snapshot["source_commit"]
            or snapshot.get("formal_version") != object_sha256(formal_versions(repo))):
        raise ValidationError("bundle requires a current local formal_version and matching source_commit/snapshot_id")
    history = frozen_vocab_history(repo, snapshot["source_commit"])
    patterns = validate_sentence_patterns_text((repo / "bank/sentence_patterns.md").read_text(encoding="utf-8"))
    if snapshot["formal_version"] != object_sha256(formal_versions(repo)):
        raise ValidationError("FORMAL_CHANGED_DURING_BUNDLE: formal targets changed while freezing")
    return {**history, "formal_version": snapshot["formal_version"], "sentence_pattern_ids": patterns["ids"],
            "publication_verified": published}


def _read_targets(state: Path, original: dict[str, Any]) -> dict[str, Any] | None:
    digest = original.get("frozen_targets_sha256")
    if "frozen_targets_sha256" not in original:
        return None  # Historical ZIPs were sealed without a local target index.
    if not isinstance(digest, str) or not SHA.fullmatch(digest):
        raise ValidationError("invalid frozen web target index digest")
    path = state / "web-review/frozen-targets" / digest / "targets.json"
    data = path.read_bytes() if path.is_file() else b""
    if not data or bytes_sha256(data) != digest:
        raise ValidationError("frozen web target index is missing or changed")
    targets = json.loads(data)
    if (targets["formal_version"] != original["snapshot"]["formal_version"]
            or targets["source_commit"] != original["snapshot"]["source_commit"]):
        raise ValidationError("frozen web target index belongs to a different snapshot")
    return targets


def _target_refs(action: dict):
    kind = action["action_type"]
    if kind == "master_bank_update":
        yield "bank", action["record_id"]
    elif kind == "sentence_pattern_merge":
        yield "sentence_pattern_ids", action["existing_sp_id"]
    elif kind == "mastered_insert":
        if not isinstance(action["row"], dict):
            raise ValidationError("invalid mastery target row")
        if matched := action["row"].get("matched_id"):
            yield "bank", matched
    elif kind in {"review_exclusion_append", "review_reactivation_append"} and action["bank_id"]:
        yield "bank", action["bank_id"]
    elif kind == "learning_event_append":
        event = action["event"]
        for field in ("bank_ids", "sentence_pattern_ids", "concept_ids"):
            if not isinstance(event, dict) or not isinstance(event.get(field, []), list):
                raise ValidationError("invalid learning event target list")
            for value in event.get(field, []):
                if field != "concept_ids":
                    yield ("bank" if field == "bank_ids" else field), value
                elif isinstance(value, str) and value.startswith(("bank:", "sp:")):
                    namespace, _, target = value.partition(":")
                    yield ("bank" if namespace == "bank" else "sentence_pattern_ids"), target


def _action_targets(items: list[dict]):
    """Yield formal references in returned advice, before any local reviewer edits."""
    for item in items:
        for action in item["actions"]:
            yield from _target_refs(action)


def _check_local_targets(repo: Path, version: str, ordered_items: list[dict]) -> None:
    """Reject only impossible references. The native writer decides all new IDs."""
    from .constants import MASTER_HEADER
    from .formal import SP_HEADING_RE, read_csv
    from .learning_state import formal_versions

    may_create, required = set(), []
    for item in ordered_items:
        for action in item["actions"]:
            kind = action.get("action_type")
            if kind == "master_bank_insert":
                may_create.add("bank")
            elif kind == "sentence_pattern_append":
                may_create.add("sentence_pattern_ids")
            elif kind in {"master_bank_update", "sentence_pattern_merge", "learning_event_append"}:
                required.extend((key, value) for key, value in _target_refs(action) if key not in may_create)
    if not required:
        return
    known = {}
    for key in {key for key, _ in required}:
        if key == "bank":
            known[key] = {r["id"] for r in read_csv(repo / "bank/master_bank.csv", MASTER_HEADER)}
        else:
            text = (repo / "bank/sentence_patterns.md").read_text(encoding="utf-8")
            known[key] = {match[1] for match in SP_HEADING_RE.finditer(text)}
    if object_sha256(formal_versions(repo)) != version:
        raise ValidationError("LOCAL_REVIEW_STALE: formal values changed during target verification")
    for key, value in required:
        if not isinstance(value, str) or value not in known[key]:
            raise ValidationError(f"LOCAL_REVIEW_TARGET_MISSING: {key} {value}")


def _check_action_targets(repo: Path, original: dict, items: list[dict], targets: dict | None) -> None:
    """A later local addition cannot retroactively justify a returned ID."""
    for key, value in _action_targets(items):
        if targets is None:
            snap = original["snapshot"]
            targets = _freeze_targets(repo, {"snapshot_id": snap["source_commit"],
                                             "publication_target": "local", **snap}, published=False)
        if not isinstance(value, str) or value not in targets[key]:
            raise ValidationError(f"unknown frozen {key} target: {value}")


def _missing_legacy_proof(root: Path, original: dict, manifest: dict, return_sha: str, items: list[dict]):
    if "frozen_targets_sha256" in original or not any(_action_targets(items)):
        return None
    expected = {"input_zip_sha256": manifest["input_zip_sha256"], "return_zip_sha256": return_sha,
                "formal_version": original["snapshot"]["formal_version"], "source_commit": manifest["source_commit"]}
    path = root / "legacy-targets.json"
    if not path.is_file():
        return expected
    if load_json(path) != expected:
        raise ValidationError("legacy target verification differs from the frozen pair")
    return None


def _historical_readback(receipt: dict) -> dict:
    return {**receipt, "read_only": True, "formal_write_authorized": False,
            "unverified_components": ["frozen_action_targets"]}


def _sealed_bundle_manifest(state: Path, bid: str) -> dict:
    root = state / "web-review/bundles" / bid
    with zipfile.ZipFile(root / "study.zip") as archive:
        original = archive.read("manifest.json")
    if original != (root / "manifest.json").read_bytes():
        raise ValidationError("external bundle manifest differs from the sealed study ZIP")
    return json.loads(original)


def _revalidate_old_targets(repo: Path, state: Path, original: dict, manifest: dict, items: list[dict]) -> None:
    study = state / "web-review/bundles" / original["bundle_id"] / "study.zip"
    if original["bundle_id"] != manifest["bundle_id"] or file_sha256(study) != manifest["input_zip_sha256"]:
        raise ValidationError("historical target verification requires the exact original study ZIP")
    _check_action_targets(repo, original, items, None)


def _reopen_historical_return(root: Path, files: dict, expected: dict) -> dict:
    """Reopen a pre-upgrade receipt without sealing new evidence or rerunning the prescreen."""
    if ((root / "prepared.json").read_bytes() != canonical_bytes(expected)
            or file_sha256(root / "return.zip") != expected["return_zip_sha256"]
            or any((root / "original" / name).read_bytes() != data for name, data in files.items())):
        raise ValidationError("historical preparation differs from the original return bytes")
    template = load_json(root / "review.template.json")
    if (template.get("schema_version") != "english_local_web_review_v1"
            or template.get("return_id") != expected["return_id"]):
        raise ValidationError("historical review template belongs to another return")
    return _historical_readback(expected)


def package_root(state: Path, repo: Path, package_id: str) -> Path:
    match = PACKAGE_ID.fullmatch(package_id)
    if not match:
        raise ValidationError("invalid English package ID")
    token = match[1]
    date = day(f"{token[:4]}-{token[4:6]}-{token[6:]}")
    root = state / "packages" / date / package_id
    if root.exists():
        validate_conversation_package(root)
        return root
    from .archive import resolve_archived_package_from_pointer, verify_volume_contract, VolumeContract
    volume = verify_volume_contract(VolumeContract())
    root = resolve_archived_package_from_pointer(state, repo, study_date=date, package_id=package_id)
    root.relative_to(volume["subject_root"])
    validate_conversation_package(root)
    return root


def package_files(root: Path, prefix: str = "") -> dict[str, bytes]:
    m = validate_conversation_package(root)
    paths = set(m["files"]) | {"manifest.json", "receipt.json"}
    return {prefix + p: (root / p).read_bytes() for p in sorted(paths)}


def zipped(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    return buffer.getvalue()


def checked_zip(path: Path) -> tuple[dict[str, Any], dict[str, bytes]]:
    try:
        return read_archive(path)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


@cold_artifacts("segment_zip")
def segment_zip(repo: Path, state: Path, package_id: str) -> dict[str, Any]:
    root = package_root(state, repo, package_id)
    m = validate_conversation_package(root)
    data = zipped(package_files(root))
    target = state / "web-review" / "segments" / m["study_date"] / (package_id + ".zip")
    if not target.exists():
        target = cold_directory(target.parent / package_id, "segments", package_id) / target.name
    immutable(target, data)
    with zipfile.ZipFile(target) as archive:
        if any(archive.read(k) != v for k, v in package_files(root).items()):
            raise ValidationError("segment ZIP differs from native package")
    return {"status": "READY", "package_id": package_id, "zip_path": str(target),
            "zip_sha256": bytes_sha256(data), "formal_write_count": 0}


def empty_support(root: Path) -> dict[str, Any]:
    from .sentence_support import _source_identity_from_package
    identity = _source_identity_from_package(root)
    pid, sha = identity.pop("package_id"), identity.pop("package_sha256")
    safe = (identity["source_kind"] in {"article", "user_provided"}
            and identity["answer_exposure"] == "answer_free" and identity["question_id"] is None
            and identity["segment_type"] == "sentence")
    return {"package_id": pid, "package_sha256": sha,
            "record_kind": "sentence" if safe else "protected_sidecar",
            "source_identity": identity,
            "evidence_refs": [{"package_id": pid, "package_sha256": sha,
                               "pointer": "conversation.json#/messages/0",
                               "kind": load_json(root / "conversation.json")["messages"][0]["role"] + "_message"}],
            "paragraph_context": {"text": None, "locator": None, "evidence_ref_indexes": []},
            "history_episodes": [],
            "teaching_cues": {k: [] for k in ("correct_observations", "first_breaks", "structure_cues",
                                              "meaning_constraints", "effective_explanations", "next_read_actions")},
            "vocabulary_candidates": []}


def _capture_order(row: dict[str, Any]):
    created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
    if created.tzinfo is None:
        created = created.replace(tzinfo=LOCAL_ZONE)
    return row["study_date"], created, row["package_id"]


def _article_bindings(repo: Path) -> dict[str, dict]:
    """Index the verified catalog once, including aliases, while retaining standalone IDs."""
    from .sources import build_source_catalog, package_article_ids
    bindings = {}
    for entry in build_source_catalog(repo, skip_unregistered=True)["entries"]:
        for name in package_article_ids(entry):
            if name in bindings:
                raise ValidationError("article source identifiers overlap another catalog entry")
            bindings[name] = entry
    return bindings


def _group_source(bindings: dict, source_id: str | None, package_id: str) -> str:
    return bindings[source_id]["source_id"] if source_id in bindings else source_id or package_id


def select_bundle_roots(repo: Path, state: Path, *, date: str | None = None, source_id: str | None = None,
                        package_ids: list[str] | None = None, bindings: dict | None = None):
    from .sources import package_belongs_to_article
    if bindings is None:
        bindings = _article_bindings(repo)
    requested = bindings.get(source_id, {"source_id": source_id})
    requested_date = date
    date = day(date)
    ids = list(dict.fromkeys(package_ids or []))
    if not ids:
        date_pattern = requested_date or "*"
        # A sealed package with a damaged manifest must still reach native validation.
        pending = {p.parent.name for p in (state / "packages").glob(date_pattern + "/*/manifest.json")}
        pending.update(p.parent.name for p in (state / "packages").glob(date_pattern + "/EN-PKG-*/receipt.json"))
        pending.update(p.stem for p in (state / "archive-pointers").glob(date_pattern + "/*.json"))
        ids = sorted(pending)
    roots, order = [], {}
    for pid in ids:
        if not package_ids:
            from .backlog import _trusted_consumed_pointer
            match = PACKAGE_ID.fullmatch(pid)
            if not match:
                raise ValidationError("invalid English package ID in pending inventory")
            token = match[1]
            original_date = f"{token[:4]}-{token[4:6]}-{token[6:]}"
            if _trusted_consumed_pointer(state, original_date, pid):
                continue
        root = package_root(state, repo, pid)
        m = validate_conversation_package(root)
        if not package_ids and requested_date and m["study_date"] != requested_date:
            raise ValidationError("daily bundle accidentally includes another study date")
        identity = m["source_identity"]
        if source_id and not package_belongs_to_article(identity, requested):
            continue
        if not source_id and (binding := bindings.get(identity.get("source_id"))):
            package_belongs_to_article(identity, binding)  # Raises on a version conflict.
        roots.append(root)
        if not package_ids:
            order[root] = _capture_order(m)
    if not package_ids:
        roots.sort(key=order.__getitem__)
    legacy = list((state / "events").glob((requested_date or "*") + "/*.json"))
    return date, roots, legacy


def _web_teaching_context(state: Path) -> dict[str, bytes]:
    """Export a bounded, answer-free view; old protected bytes stay local."""
    import sqlite3

    from .memory_query import _episode_public
    from .memory_store import is_answer_safe, lifecycle_fingerprint, open_memory_projection, read_lifecycle
    from .personal_summary import INDEX, SCHEMA, _latest_episode, _read_record, key_hash

    root = state / "personal-summary"
    index_path = root / "current.json"
    if not index_path.is_file():
        return {}
    prefix = "context/personal-summary/"
    routes, exported = {}, {}
    index_sha = file_sha256(index_path)
    index = load_json(index_path)
    if index.get("schema_version") != INDEX:
        raise ValidationError("personal summary index version mismatch")
    pointers = {p["key"]: p for p in index["routes"].values()}
    lifecycle = read_lifecycle(state)
    lifecycle_sha = lifecycle_fingerprint(lifecycle)
    invalid = set(lifecycle.get("invalidated_episode_ids", []))
    accepted = lifecycle.get("accepted_summary_hashes", {})
    generation = None
    reason = None
    try:
        db, manifest = open_memory_projection(state)
    except (OSError, ValueError, sqlite3.Error, ValidationError):
        reason = "projection_unavailable"
    else:
        try:
            if manifest["summary_index_sha256"] != index_sha:
                reason = "projection_not_current"
            elif lifecycle.get("global_pending"):
                reason = "summary_update_pending"
            else:
                generation = manifest["generation"]
                for key, digest, question_ids in db.execute(
                        "SELECT point_key,summary_sha256,question_ids_json FROM points WHERE answer_safe=1 ORDER BY point_key"):
                    pointer = pointers.get(key, {})
                    if pointer.get("sha256") != digest or key in lifecycle.get("pending_keys", {}):
                        continue
                    record = _read_record(root, pointer)
                    if not is_answer_safe(record, question_bound=bool(json.loads(question_ids))):
                        continue
                    ids = {e["episode_id"] for e in record["episodes"]}
                    if (ids & invalid or key in lifecycle.get("invalidated_summary_keys", [])) and accepted.get(key) != digest:
                        continue
                    active = [e for e in record["episodes"] if e["episode_id"] not in invalid]
                    if not active:
                        continue
                    current = {**record, "episodes": active}
                    if current.get("latest_episode_id") in invalid:
                        current.pop("latest_episode_id")
                    latest = _latest_episode(current)
                    if not latest:
                        continue
                    # No raw refs, quotes, or previous answer trajectories go
                    # in the ZIP. The compact view is advisory, not evidence.
                    view = {"schema_version": SCHEMA, "key": key, "aliases": record["aliases"],
                            "visibility": "answer_free", "publication_basis": "bounded_web_teaching_view",
                            "source_summary_sha256": digest, "teaching_hint": record["teaching_hint"],
                            "episodes": [_episode_public(latest)], "episodes_omitted": len(record["episodes"]) - 1}
                    if record.get("contrasts"):
                        contrasts = [{k: v for k, v in c.items() if k != "evidence_note"}
                                     for c in record["contrasts"] if set(c["source_episode_ids"]) == {latest["episode_id"]}]
                        if contrasts:
                            view["contrasts"] = contrasts
                    view_sha = object_sha256(view)
                    exported[prefix + "objects/" + view_sha + ".json"] = canonical_bytes(view)
                    for alias in [key, *record["aliases"]]:
                        routes[key_hash(alias)] = {"key": key, "sha256": view_sha}
        finally:
            db.close()
    if (file_sha256(index_path) != index_sha or lifecycle_fingerprint(read_lifecycle(state)) != lifecycle_sha
            or generation and load_json(state / "memory/current.json").get("generation") != generation):
        raise ValidationError("personal memory changed during web bundle freeze")
    exported[prefix + "current.json"] = canonical_bytes(
        {"schema_version": INDEX, "routes": routes, "snapshot_kind": "bounded_answer_free_advisory",
         "coverage": {"state": reason or "available", "generation": generation,
                      "included_points": len({p["key"] for p in routes.values()}), "total_local_points": len(pointers)}})
    exported[prefix + "README.txt"] = (
        "Bounded answer-free advice context. Latest intact observation only; no raw evidence is embedded here.\n"
        "Objects are content-addressed exports; source_summary_sha256 names the canonical local source.\n"
        "An absent route can be protected, pending, unavailable, or missing. Do not infer learner state.\n"
        "Selected original Capture packages are a separate, authorized curation surface.\n"
    ).encode("utf-8")
    return exported


def web_reference_files(repo: Path, state: Path) -> dict[str, bytes]:
    """Freeze the instructions and existing point notes once for every part."""
    files = transport_files(repo)
    files.update(_web_teaching_context(state))
    return files


@cold_artifacts("bundle")
def bundle(repo: Path, state: Path, *, date: str | None = None, source_id: str | None = None,
           package_ids: list[str] | None = None, snapshot: dict[str, Any] | None = None,
           part_prompt: str | None = None, reference_files: dict[str, bytes] | None = None,
           _bindings: dict | None = None, _targets: dict | None = None) -> dict[str, Any]:
    # An exact partition's date pins the ZIP identity, not a second study-day filter.
    requested_date = None if package_ids and part_prompt is not None else date
    bindings = _article_bindings(repo) if _bindings is None else _bindings
    date, roots, legacy = select_bundle_roots(repo, state, date=date, source_id=source_id,
                                             package_ids=package_ids, bindings=bindings)
    if not roots:
        return {"status": "NOOP", "date": date,
                "package_count": 0, "legacy_event_count": len(legacy), "zip_path": None,
                "formal_write_count": 0, "reason": "No complete conversation packages in the requested scope"}
    published = snapshot is None
    snapshot = local_snapshot() if published else snapshot
    targets = _freeze_targets(repo, snapshot, published=published) if _targets is None else _targets
    processed = processed_package_sha256s(state)
    files: dict[str, bytes] = {}
    rows, items = [], []
    for root in roots:
        m = validate_conversation_package(root)
        pid, sha = m["package_id"], m["package_canonical_sha256"]
        files.update(package_files(root, f"packages/{pid}/"))
        row = {"package_id": pid, "package_sha256": sha, "study_date": m["study_date"],
               "source_id": m["source_identity"].get("source_id"),
               "formal_status": "already_formal" if sha in processed else "awaiting_review",
               "missing_fields": m.get("missing_fields", [])}
        rows.append(row)
        try:
            support = empty_support(root)
            role = load_json(root / "conversation.json")["messages"][0]["role"]
            support["evidence_refs"][0]["kind"] = role + "_message"
        except ValidationError:
            support = None
        items.append({**row, "decision": "needs_context", "reason": "", "actions": [],
                      "support_record": support, "uncertainties": []})
    files.update(web_reference_files(repo, state) if reference_files is None else reference_files)
    if part_prompt is not None:
        files["PART_PROMPT.txt"] = part_prompt.encode("utf-8")
    core = {"schema_version": BUNDLE_SCHEMA, "contract_version": CONTRACT,
            "subject": "english", "date": date, "timezone": "Asia/Shanghai",
            "selection": "exact_packages" if package_ids else "date_pending" if requested_date else "source_pending" if source_id else "all_pending",
            "study_date_filter": requested_date,
            "snapshot": snapshot, "packages": rows, "source_id_filter": source_id,
            "original_files": inventory(files)}
    if validation := return_validation(files):
        core["return_validation"] = validation
        for item in items:
            item["uncertainties"] = template_uncertainties(files, item, item["support_record"])
    # Preserve a previously sealed ZIP exactly. Only an index digest travels with a new ZIP.
    previous_id = "EN-BUNDLE-" + object_sha256(core)[:24].upper()
    if not (state / "web-review/bundles" / previous_id / "study.zip").is_file():
        digest = core["frozen_targets_sha256"] = object_sha256(targets)
        index = cold_directory(state / "web-review/frozen-targets" / digest, "frozen-targets", digest)
        jwrite(index / "targets.json", targets)
    bid = "EN-BUNDLE-" + object_sha256(core)[:24].upper()
    template = {"schema_version": ADVICE_SCHEMA, "bundle_id": bid,
                "source_commit": snapshot["source_commit"], "items": items}
    files["advice.template.json"] = canonical_bytes(template)
    required_return_files = []
    if ENHANCEMENT in files:
        for name, schema, field in DRAFTS:
            files[name + ".template.json"] = canonical_bytes({
                "schema_version": schema, "bundle_id": bid,
                "source_commit": snapshot["source_commit"],
                "package_ids": [r["package_id"] for r in rows],
                "package_coverage": [{"package_id": r["package_id"], "status": "needs_context", "reason": ""} for r in rows],
                field: [], "uncertainties": [],
            })
            required_return_files.append(name + "-draft.json")
    manifest = {k: v for k, v in core.items() if k != "original_files"}
    manifest.update(bundle_id=bid, files=inventory(files), formal_write_count=0,
                    required_return_files=required_return_files)
    files["manifest.json"] = canonical_bytes(manifest)
    target_root = cold_directory(state / "web-review" / "bundles" / bid, "bundles", bid)
    target = target_root / "study.zip"
    immutable(target, zipped(files))
    if checked_zip(target)[0] != manifest:
        raise ValidationError("study ZIP manifest readback differs")
    jwrite(target_root / "manifest.json", manifest)
    if (target_root / "manifest.json").read_bytes() != files["manifest.json"]:
        raise ValidationError("external bundle manifest differs from study ZIP")
    with exclusive_lock(state / "locks/formal.lock"):
        from .learning_state import formal_versions
        if object_sha256(formal_versions(repo)) != snapshot["formal_version"]:
            raise ValidationError("FORMAL_CHANGED_DURING_BUNDLE: rebuild against the current published snapshot")
        for row in rows:
            if row["formal_status"] == "awaiting_review":
                jwrite(state / "web-review/holds" / (row["package_id"] + ".json"),
                       {"package_id": row["package_id"], "package_sha256": row["package_sha256"]})
    return {"status": "READY", "bundle_id": bid, "date": date, "package_count": len(rows),
            "article_count": len({_group_source(bindings, r["source_id"], r["package_id"]) for r in rows}),
            "zip_path": str(target),
            "zip_sha256": file_sha256(target), "snapshot": snapshot,
            "web_project_url": os.environ.get("ENGLISH_WEB_PROJECT_URL"),
            "web_start_prompt": "按本包 WEB_INSTRUCTIONS.txt 和固定 source_commit 核对证据，按 manifest 的包范围返回 advice.zip。",
            "legacy_event_count": len(legacy), "formal_write_count": 0}


def _verify_bundle_part(part: dict, group: list[dict], snapshot: dict, *, legacy_order: bool) -> None:
    """Read the completed copy, binding its exact bytes and contents to the original selection."""
    payload = Path(part["zip_path"]).read_bytes()
    prompt = Path(part["prompt_path"]).read_bytes()
    if bytes_sha256(payload) != part["zip_sha256"] or prompt != part["prompt"].encode("utf-8"):
        raise ValidationError("collection ZIP or prompt readback differs")
    try:
        # Inspect the bytes just hashed, not a second open of a possibly changed file.
        manifest, members = read_archive(io.BytesIO(payload))
    except (ValueError, zipfile.BadZipFile) as exc:
        raise ValidationError("collection ZIP member readback failed") from exc

    def identities(records):
        if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
            return None
        return [(row.get("package_id"), row.get("package_sha256"), row.get("study_date")) for row in records]

    expected = sorted(group, key=lambda row: row["package_id"]) if legacy_order else group
    if (manifest.get("bundle_id") != part["bundle_id"] or manifest.get("snapshot") != snapshot
            or members.get("PART_PROMPT.txt") != prompt
            or identities(manifest.get("packages")) != identities(expected)):
        raise ValidationError("collection part identity, coverage or paired prompt differs")


@cold_artifacts("bundle_parts")
def bundle_parts(repo: Path, state: Path, *, date: str | None = None, source_id: str | None = None,
                 package_ids: list[str] | None = None, snapshot: dict[str, Any] | None = None,
                 max_packages: int = 12, max_text_bytes: int = 65536,
                 max_attachments: int = 8, max_bytes: int = 32 * 1024 * 1024) -> dict[str, Any]:
    """Partition complete captures, never build a giant aggregate ZIP first."""
    if min(max_packages, max_text_bytes, max_attachments, max_bytes) < 1:
        raise ValidationError("partition budgets must be positive")
    bindings = _article_bindings(repo)
    packing_date, roots, legacy = select_bundle_roots(repo, state, date=date, source_id=source_id,
                                                      package_ids=package_ids, bindings=bindings)
    if not roots:
        return {"status": "NOOP", "parts": [], "package_count": 0, "legacy_event_count": len(legacy), "formal_write_count": 0}
    published = snapshot is None
    snapshot = local_snapshot() if published else snapshot
    targets = _freeze_targets(repo, snapshot, published=published)
    rows = []
    for root in roots:
        m = validate_conversation_package(root)
        content = package_files(root)
        rows.append({"package_id": m["package_id"], "package_sha256": m["package_canonical_sha256"],
                     "source_id": _group_source(bindings, m["source_identity"].get("source_id"), m["package_id"]),
                     "study_date": m["study_date"], "created_at": m["created_at"],
                     "text_bytes": sum(len(v) for k,v in content.items() if Path(k).suffix.lower() in {".json", ".txt", ".md", ".csv", ".jsonl"}),
                     "bytes": sum(map(len, content.values())), "attachments": len(m.get("attachments", []))})
    budgets = {"max_packages": max_packages, "max_text_bytes": max_text_bytes,
               "max_attachments": max_attachments, "max_bytes": max_bytes}
    references = web_reference_files(repo, state)
    collections = state / "web-review/collections"
    # Old collections grouped by timestamp text but packed each ZIP in ID order.
    # Only resume that layout for an existing frozen or partially written collection.
    rows.sort(key=lambda r: (r["source_id"], r["study_date"], r["created_at"], r["package_id"]))
    identity = {"snapshot": snapshot, "budgets": budgets, "packing_date": packing_date,
                "reference_files": inventory(references)}
    collection_id = "EN-PARTS-" + object_sha256({**identity, "rows": rows})[:24].upper()
    legacy_order = (collections / collection_id).is_dir()
    if not legacy_order:
        rows.sort(key=lambda r: (r["source_id"], _capture_order(r)))
        ordered = {**identity, "rows": rows, "package_order": "capture_time_v1"}
        collection_id = "EN-PARTS-" + object_sha256(ordered)[:24].upper()
        if not (collections / collection_id).is_dir():
            ordered["frozen_targets_sha256"] = object_sha256(targets)
            collection_id = "EN-PARTS-" + object_sha256(ordered)[:24].upper()
    groups, current = [], []
    def oversized(group):
        return (len(group) > max_packages or sum(r["text_bytes"] for r in group) > max_text_bytes
                or sum(r["bytes"] for r in group) > max_bytes
                or sum(r["attachments"] for r in group) > max_attachments)
    for row in rows:
        if current and (current[0]["source_id"] != row["source_id"] or oversized(current + [row])):
            groups.append(current)
            current = []
        current.append(row)
    if current:
        groups.append(current)
    destination = cold_directory(collections / collection_id, "collections", collection_id)
    parts = []
    for number, group in enumerate(groups, 1):
        prompt = (f"{collection_id} 第 {number}/{len(groups)} 部分\n"
                  f"source_commit={snapshot['source_commit']} scope=manifest.packages count={len(group)}\n"
                  f"protocol=WEB_INSTRUCTIONS.txt return=advice-part-{number:03d}.zip\n")
        prompt_path = destination / f"part-{number:03d}-prompt.txt"
        jwrite_path = destination / f"part-{number:03d}.zip"
        group_ids = [r["package_id"] for r in group]
        part_date = packing_date
        if legacy_order and jwrite_path.is_file():
            previous, frozen = checked_zip(jwrite_path)
            if (previous.get("snapshot") != snapshot or "PART_PROMPT.txt" not in frozen
                    or [r["package_id"] for r in previous["packages"]] != sorted(group_ids)):
                raise IdempotencyConflict("frozen web part differs from selected packages or snapshot")
            part_date = previous["date"]
            prompt = frozen["PART_PROMPT.txt"].decode("utf-8")
        result = bundle(repo, state, date=part_date, package_ids=sorted(group_ids) if legacy_order else group_ids,
                        snapshot=snapshot, part_prompt=prompt, reference_files=references,
                        _bindings=bindings, _targets=targets)
        # A copy preserves the exact input ZIP hash used by the native return contract.
        immutable(jwrite_path, Path(result["zip_path"]).read_bytes())
        immutable(prompt_path, prompt.encode("utf-8"))
        parts.append({"part": number, "bundle_id": result["bundle_id"], "zip_path": str(jwrite_path),
                      "zip_sha256": result["zip_sha256"], "prompt_path": str(prompt_path), "prompt": prompt,
                      "source_id": group[0]["source_id"], "package_ids": group_ids,
                      "study_dates": sorted({r["study_date"] for r in group}),
                      "raw_text_bytes": sum(r["text_bytes"] for r in group),
                      "oversized_single_capture": oversized(group)})
    actual = [pid for part in parts for pid in part["package_ids"]]
    if len(actual) != len(set(actual)) or set(actual) != {r["package_id"] for r in rows}:
        raise ValidationError("partition coverage is incomplete or duplicated")
    result = {"schema_version": "english_web_parts_v1", "status": "READY_WITH_OVERSIZED_CAPTURE" if any(p["oversized_single_capture"] for p in parts) else "READY",
              "collection_id": collection_id, "snapshot": snapshot, "budgets": budgets,
              "budget_note": "Raw UTF-8 text bytes are a conservative input-size signal, not measured model tokens. Leave room for contracts, history and output; large PDFs/images require additional judgement.",
              "package_count": len(actual), "part_count": len(parts), "parts": parts,
              "legacy_event_count": len(legacy), "formal_write_count": 0}
    jwrite(destination / "manifest.json", result)
    # Reopen every part after the last collection write, including on a legacy retry.
    if (destination / "manifest.json").read_bytes() != canonical_bytes(result):
        raise ValidationError("collection manifest readback differs")
    for part, group in zip(parts, groups, strict=True):
        _verify_bundle_part(part, group, snapshot, legacy_order=legacy_order)
    return {**result, "manifest_path": str(destination / "manifest.json"),
            "web_project_url": os.environ.get("ENGLISH_WEB_PROJECT_URL")}


@cold_artifacts("prepare_return")
def prepare_return(repo: Path, state: Path, path: Path) -> dict[str, Any]:
    from .learning_state import formal_versions
    manifest, files = checked_zip(path)
    if (manifest.get("schema_version") != RETURN_SCHEMA
            or manifest.get("subject") != "english" or manifest.get("contract_version") != CONTRACT):
        raise ValidationError("not an English web-review return ZIP")
    bid = manifest.get("bundle_id", "")
    if not isinstance(bid, str) or not re.fullmatch(r"EN-BUNDLE-[A-F0-9]{24}", bid):
        raise ValidationError("invalid original bundle ID")
    original_path = state / "web-review/bundles" / bid / "study.zip"
    original, original_files = checked_zip(original_path)
    if manifest.get("input_zip_sha256") != file_sha256(original_path):
        raise ValidationError("return ZIP does not bind the original study ZIP bytes")
    if original.get("bundle_id") != bid:
        raise ValidationError("original bundle ID differs")
    try:
        try:
            targets = _read_targets(state, original)
            if original.get("return_validation") and targets is None:
                raise ValidationError("current web return requires its frozen local target index")
        except ValidationError:
            # An invalid wire document has the same diagnosis in the portable and local readers.
            validate_return(original, files, original_files=original_files)
            raise
        # Even a caller-supplied snapshot has a local bank bound by the formal version.
        # Publication provenance is separate from whether that bank is empty.
        items = validate_return(original, files, original_files=original_files,
                                verified_history=targets if original.get("return_validation") else None)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    if manifest.get("source_commit") != original["snapshot"]["source_commit"]:
        raise ValidationError("return uses a different MCP snapshot")
    return_sha = file_sha256(path)
    rid = "EN-RETURN-" + return_sha[:24].upper()
    target = (state / "web-review/returns" / rid).absolute()
    template_path = target / "review.template.json"
    receipt = {"status": "PREPARED", "return_id": rid, "bundle_id": bid,
               "return_zip_sha256": return_sha, "package_count": len(items),
               "review_template": str(template_path), "original_directory": str(target / "original"),
               "base_formal_version": original["snapshot"]["formal_version"], "formal_write_count": 0}
    current_version = object_sha256(formal_versions(repo))
    current = {"current_formal_version": current_version,
               "formal_changed_since_web": current_version != receipt["base_formal_version"]}
    legacy_proof = _missing_legacy_proof(target, original, manifest, return_sha, items)
    if legacy_proof and (target / "prepared.json").is_file():
        return {**_reopen_historical_return(target, files, receipt), **current}
    if targets is not None or legacy_proof:
        _check_action_targets(repo, original, items, targets)
    target = cold_directory(target, "returns", rid)
    immutable(target / "return.zip", path.read_bytes())
    if legacy_proof:
        jwrite(target / "legacy-targets.json", legacy_proof)
    for name, data in files.items():
        immutable(target / "original" / name, data)
    template = {"schema_version": "english_local_web_review_v1", "return_id": rid,
                "reviewed_formal_version": current_version,
                "reviewer_model": "unknown", "items": [
                    {**i, "local_decision": "needs_user"} for i in items]}
    if not template_path.exists():
        jwrite(template_path, template)
    jwrite(target / "prepared.json", receipt)
    result = {**receipt, **current}
    # Only the returned envelope gets this additive advisory. The immutable
    # prepare receipt and review template remain byte-for-byte native inputs.
    try:
        from .web_prescreen import prescreen_return
        result['evidence_prescreen'] = prescreen_return(repo=repo, state=state,
            original=original, manifest=manifest, items=items, return_id=rid,
            return_sha256=result['return_zip_sha256'], output_dir=target / 'evidence-prescreen')
    except Exception as exc:
        result['evidence_prescreen'] = {'status': 'not_screened', 'advisory_only': True,
            'not_flagged_is_not_approved': True, 'reason': 'prescreen_unavailable',
            'error_type': type(exc).__name__, 'report_path': None,
            'formal_write_count': 0, 'learner_evidence_write_count': 0}
    return result


def resolved_review_source(repo: Path, root: Path, resolution: dict[str, Any]) -> dict[str, Any]:
    """Validate a local correction against the native source and a real user quote."""
    from .reading_preparation import DEFAULT_OUTPUT, query
    from .util import sentence_sha256
    original = validate_conversation_package(root)
    identity = copy.deepcopy(original["source_identity"])
    if (isinstance(resolution, dict)
            and set(resolution) == {"source_id", "attachment_pointer", "reason"}):
        if (identity.get("source_kind") != "user_provided"
                or identity.get("source_id") or identity.get("source_hash")
                or not str(resolution["reason"]).strip()):
            raise ValidationError("attachment source binding requires unbound user text")
        match = re.fullmatch(r"manifest.json#/attachments/(\d+)", str(resolution["attachment_pointer"]))
        attachments = original.get("attachments", [])
        if match is None or int(match[1]) >= len(attachments):
            raise ValidationError("source binding requires an exact article attachment")
        attachment = attachments[int(match[1])]
        if "derivation" in attachment:
            raise ValidationError("a derived attachment cannot prove the original article")
        record = query(repo / DEFAULT_OUTPUT, source_id=resolution["source_id"], repo_root=repo)
        attached = (root / attachment["path"]).read_text(encoding="utf-8")
        if (record["source_id"] not in attached
                or not record.get("paragraphs")
                or any(p["text"] not in attached for p in record["paragraphs"])
                or any(u["text"] not in attached for q in record.get("questions", []) for u in q["units"])):
            raise ValidationError("article attachment does not prove the complete canonical source")
        identity.update(source_id=record["source_id"], source_hash=record["source_hash"],
                        source_article=record["source_article"], answer_exposure="protected")
        identity["source_unit_correction"] = {
            "original_package_id": original["package_id"],
            "original_package_sha256": original["package_canonical_sha256"],
            "original_unit_id": identity.get("sentence_id"),
            "canonical_record_sha256": record["record_sha256"], **resolution,
            "new_learner_observation": False,
        }
        return identity
    additional = isinstance(resolution, dict) and resolution.get("additional_unit") is True
    fields = {"unit_id", "evidence_pointer", "reason"} | ({"additional_unit"} if additional else set())
    if (identity.get("source_kind") != "article" or identity.get("answer_exposure") != "answer_free"
            or not isinstance(resolution, dict) or set(resolution) != fields
            or not str(resolution.get("reason", "")).strip()):
        raise ValidationError("source resolution requires a bounded local article correction")
    match = re.fullmatch(r"conversation.json#/messages/(\d+)", str(resolution["evidence_pointer"]))
    messages = load_json(root / "conversation.json")["messages"]
    if match is None or int(match[1]) >= len(messages):
        raise ValidationError("source resolution requires an exact user message pointer")
    message = messages[int(match[1])]
    record = query(repo / DEFAULT_OUTPUT, source_id=identity["source_id"], repo_root=repo)
    units = [u for u in record["units"] if u["unit_id"] == resolution["unit_id"]]
    if (record["source_hash"] != identity["source_hash"] or record["source_article"] != identity["source_article"]
            or len(units) != 1 or units[0]["kind"] != "article" or message["role"] != "user"
            or units[0]["text"] not in message["content"]):
        raise ValidationError("source resolution is not proved by the same source and verbatim user quote")
    unit = units[0]
    if unit["unit_id"] == identity.get("sentence_id"):
        raise ValidationError("source resolution does not change the mistaken unit")
    if additional and not any(m["role"] == "user" and identity["source_sentence"] in m["content"] for m in messages):
        raise ValidationError("additional unit requires the original sentence to remain proved by a user quote")
    identity.update(unit_id=unit["unit_id"], sentence_id=unit["sentence_id"],
                    source_sentence=unit["text"], sentence_sha256=sentence_sha256(unit["text"]),
                    paragraph_id=unit["paragraph_id"],
                    paragraph_context=next(p["text"] for p in record["paragraphs"] if p["paragraph_id"] == unit["paragraph_id"]))
    identity["source_unit_correction"] = {
        "original_package_id": original["package_id"], "original_package_sha256": original["package_canonical_sha256"],
        "original_unit_id": original["source_identity"].get("sentence_id"),
        "canonical_record_sha256": record["record_sha256"], **resolution,
        "new_learner_observation": False,
    }
    return identity


def _preserved_grouped_identity(identity: dict[str, Any], canonical: dict[str, Any]) -> dict[str, Any]:
    """Fill a missing article locator only from a verified, same-source record."""
    if (not identity.get("source_id")
            or identity["source_id"] not in {canonical.get("source_id"), canonical.get("reference_id")}
            or not identity.get("source_hash")
            or canonical.get("source_hash") != identity["source_hash"]
            or (identity.get("source_article") is not None
                and canonical.get("source_article") != identity["source_article"])):
        raise ValidationError("grouped source preservation differs from the original source")
    preserved = copy.deepcopy(identity)
    if preserved.get("source_article") is None and canonical.get("source_article") is not None:
        preserved["source_article"] = canonical["source_article"]
    return preserved


def _review_breakdown(approved: dict, review: dict, original: dict) -> dict:
    """Only original captures receive a local decision. Supplements have separate native IDs."""
    decisions = {item["package_id"]: item["local_decision"] for item in review["items"]}
    selected = {row["package_id"] for row in approved["packages"]}
    groups = {}
    for row in original["packages"]:
        pid = row["package_id"]
        by_decision = groups.setdefault(row["study_date"], {
            "accepted": [], "modified": [], "rejected": [], "needs_user": [], "already_formal": []})
        # A previously committed original is skipped even if an old template proposed a new action.
        decision = decisions[pid] if pid in selected or pid in approved["needs_user"] else "already_formal"
        by_decision[decision].append(pid)
    for group in groups.values():
        for ids in group.values():
            ids.sort()
    return groups


def _prior_dispositions(state: Path, groups: dict, original: dict) -> dict:
    from .archive import _formal_ids_by_package
    from .backlog import _pending_component_for_closeout, _trusted_closeouts_for_package, _trusted_consumed_pointer

    digests = {row["package_id"]: row["package_sha256"] for row in original["packages"]}
    prior, pending = {}, []
    for date, decisions in sorted(groups.items()):
        for pid in decisions["needs_user"]:
            pending.append({"study_date": date, "package_id": pid, "pending_component": "needs_user"})
        for pid in decisions["already_formal"]:
            closed = _trusted_consumed_pointer(state, date, pid, digests[pid])
            rows = [row for row in _trusted_closeouts_for_package(state, pid, digests[pid])
                    if row["disposition"] == "completed"]
            if not rows:
                component = "writer_receipt"
            else:
                row = rows[-1]
                writer = load_json(Path(row["receipt_path"]))
                prior[pid] = {"writer_receipt": str(Path(row["receipt_path"]).resolve()),
                              "formal_ids": _formal_ids_by_package(writer, [pid])[pid], **(closed or {})}
                if closed:
                    archive = load_json(Path(closed["archive_receipt_path"]))
                    package = next(p for p in archive["package_results"] if p["package_id"] == pid)
                    prior[pid]["display_closure"] = package["display_asset_closure"]
                    if archive.get("sentence_support_refresh"):
                        prior[pid]["support_receipt"] = archive["sentence_support_refresh"]["receipt_path"]
                    quality = state / "receipts/local-quality" / (row["receipt_id"] + ".json")
                    if quality.is_file():
                        prior[pid]["local_quality_receipt"] = str(quality)
                component = None if closed else _pending_component_for_closeout(state, date, pid, row)
            if component:
                pending.append({"study_date": date, "package_id": pid, "pending_component": component})
    return {"prior_formal": prior, "outstanding": pending}


def _approval_report(state: Path, approved: dict, review: dict, original: dict) -> dict:
    groups = _review_breakdown(approved, review, original)
    return {**approved, "decisions_by_date": groups, **_prior_dispositions(state, groups, original)}


@cold_artifacts("approve_return")
def approve_return(repo: Path, state: Path, review_path: Path) -> dict[str, Any]:
    """Seal local model decisions and original returned bytes, never apply them."""
    from .learning_state import formal_versions
    review = load_json(review_path)
    if review.get("schema_version") != "english_local_web_review_v1":
        raise ValidationError("expected a local English web review decision document")
    preserve_grouped = review.get("preserve_grouped_source_evidence", False)
    if type(preserve_grouped) is not bool:
        raise ValidationError("grouped source evidence preservation must be an explicit boolean")
    rid = str(review.get("return_id", ""))
    if not re.fullmatch(r"EN-RETURN-[A-F0-9]{24}", rid):
        raise ValidationError("invalid return ID")
    imported = state / "web-review/returns" / rid
    prepared = load_json(imported / "prepared.json")
    manifest, files = checked_zip(imported / "return.zip")
    if (prepared["return_id"] != rid or prepared["bundle_id"] != manifest["bundle_id"]
            or prepared["return_zip_sha256"] != file_sha256(imported / "return.zip")):
        raise ValidationError("the sealed return differs from its preparation receipt")
    original = _sealed_bundle_manifest(state, manifest["bundle_id"])
    wanted = {p["package_id"]: p for p in original["packages"]}
    items = review.get("items", [])
    if (len(items) != len(wanted) or {i.get("package_id") for i in items} != set(wanted)
            or not str(review.get("reviewer_model", "")).strip()):
        raise ValidationError("local review must cover the input set exactly and name its actual reviewer")
    review_bytes = canonical_bytes(review)
    review_id = "EN-REVIEW-" + bytes_sha256(review_bytes)[:24].upper()
    root = state / "web-review/reviews" / review_id
    advice_items = json.loads(files["advice.json"])["items"]
    if _missing_legacy_proof(imported, original, manifest, prepared["return_zip_sha256"], advice_items):
        if (root / "approval.json").is_file():
            from .web_review_gate import approval
            return _historical_readback(_approval_report(state, approval(state, review_id), review, original))
        # Explicit continuation may recheck the identical formal revision in memory.
        # This never upgrades a historical receipt or creates a retrospective proof.
        _revalidate_old_targets(repo, state, original, manifest, advice_items)
    root = cold_directory(root, "reviews", review_id)
    if (root / "approval.json").exists():
        from .web_review_gate import approval
        return _approval_report(state, approval(state, review_id), review, original)
    try:
        transcript_gap = transcript_unavailable(original, files)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    # A local edit cannot erase a gap recorded in the original returned evidence.
    transcript_gaps = {item["package_id"] for item in [*advice_items, *items]
                       if isinstance(item.get("uncertainties"), list) and TRANSCRIPT_GAP in item["uncertainties"]}
    if review.get("reviewed_formal_version") != object_sha256(formal_versions(repo)):
        raise ValidationError("LOCAL_REVIEW_STALE: reread changed formal values and update the local decision")
    processed = processed_package_sha256s(state)
    superseded = None
    previous_id = review.get("supersedes_review_id") or review.get("continues_review_id")
    if previous_id:
        previous_id = str(previous_id)
        if not re.fullmatch(r"EN-REVIEW-[A-F0-9]{24}", previous_id):
            raise ValidationError("invalid superseded review ID")
        superseded = load_json(state / "web-review/reviews" / previous_id / "approval.json")
        if (superseded["return_id"] != rid or superseded["bundle_id"] != manifest["bundle_id"]
                or (review.get("supersedes_review_id") and any(p["package_sha256"] in processed for p in superseded["packages"]))):
            raise ValidationError("only an uncommitted review of this same return can be superseded")
    available, selected, unresolved = {}, [], []
    for item in items:
        pid = item["package_id"]
        if item.get("package_sha256") != wanted[pid]["package_sha256"]:
            raise ValidationError("local review package differs from original bundle")
        if item.get("local_decision") not in {"accepted", "modified", "rejected", "needs_user", "already_formal"}:
            raise ValidationError("local decision must be accepted/modified/rejected/needs_user/already_formal")
        path = package_root(state, repo, pid)
        m = validate_conversation_package(path)
        if m["package_canonical_sha256"] != item["package_sha256"]:
            raise ValidationError("local original package changed after export")
        available[pid] = {"path": str(path), "package_id": pid, "package_sha256": item["package_sha256"]}
        if item["package_sha256"] in processed:
            continue  # A previously committed original never becomes a second learning episode.
        if item["local_decision"] == "already_formal":
            raise ValidationError("already_formal was claimed without a native formal receipt")
        if item["local_decision"] == "needs_user":
            unresolved.append(pid)
            continue
        if not item.get("reason") or not isinstance(item.get("support_record"), dict):
            raise ValidationError("completed local decisions need a reason and a completed native support record")
        if not isinstance(item.get("actions"), list):
            raise ValidationError("local actions must be an array")
        if item.get("source_resolution"):
            resolved_review_source(repo, path, item["source_resolution"])
        if item["local_decision"] == "rejected" and item["actions"]:
            raise ValidationError("rejected web advice must not retain executable formal actions")
        selected.append(item)
    for item in selected:
        for action in item["actions"]:
            resolved = validate_evidence_refs(action.get("evidence_refs", []), list(available.values()))
            if any(wanted[r["binding"]["package_id"]]["study_date"] != wanted[item["package_id"]]["study_date"] for r in resolved):
                raise ValidationError("formal actions cannot mix original study dates")
            if action.get("action_type") == "master_bank_insert" and action.get("row", {}).get("date") != wanted[item["package_id"]]["study_date"]:
                raise ValidationError("new formal vocabulary must preserve its original study date")
    # prepare_day emits original dates in order and preserves review order within each date.
    _check_local_targets(repo, review["reviewed_formal_version"],
                         sorted(selected, key=lambda item: wanted[item["package_id"]]["study_date"]))
    jwrite(root / "review.json", review)
    started_path = root / "started.json"
    if not started_path.exists():
        jwrite(started_path, {"captured_at": utc_now()})
    captured_at = load_json(started_path)["captured_at"]
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in selected:
        row = wanted[item["package_id"]]
        groups.setdefault((row["study_date"], row["source_id"]), []).append(item)
    supplements, bound, corrections = [], [wanted[i["package_id"]] for i in selected], []
    for item in selected:
        if not item.get("source_resolution"):
            continue
        pid = item["package_id"]
        original_root = Path(available[pid]["path"])
        identity = resolved_review_source(repo, original_root, item["source_resolution"])
        original_manifest = validate_conversation_package(original_root)
        key = review_id + ":source-resolution:" + pid
        corrected_path, _ = create_conversation_package(state, {
            "idempotency_key": key, "segment_key": key, "thread_ref": "english-source-resolution:" + key,
            "capture_mode": "independent_unit", "occurred_at": captured_at,
            "study_date": wanted[pid]["study_date"], "source": identity,
            "conversation": load_json(original_root / "conversation.json")["messages"],
            "attachments": [
                {"path": str(original_root / a["path"]), "role": a["role"],
                 "expected_sha256": original_manifest["files"][a["path"]]["sha256"],
                 **{k: a[k] for k in ("message_sequence", "mime_type", "derivation") if k in a}}
                for a in original_manifest.get("attachments", [])
            ],
            "missing_fields": original_manifest.get("missing_fields", []),
        })
        corrected = validate_conversation_package(corrected_path)
        row = {"package_id": corrected["package_id"], "package_sha256": corrected["package_canonical_sha256"],
               "study_date": wanted[pid]["study_date"], "source_id": identity["source_id"],
               "original_package_id": pid, "unit_id": identity["sentence_id"]}
        if item["source_resolution"].get("additional_unit") is True:
            row["additional_unit"] = True
        corrections.append(row)
        bound.append(row)
    supplement_group_size = review.get("supplement_group_size", 2)
    if type(supplement_group_size) is not int or supplement_group_size not in {1, 2}:
        raise ValidationError("supplement_group_size must be 1 or 2")
    for (study_date, source_id), group in sorted(groups.items()):
        # Each supplemental closure lists its bound formal actions. Bound that
        # list so the native 12-KiB protected support record stays readable.
        for start in range(0, len(group), supplement_group_size):
            chunk = group[start:start + supplement_group_size]
            identity = copy.deepcopy(validate_conversation_package(Path(available[chunk[0]["package_id"]]["path"]))["source_identity"])
            if chunk[0].get("source_resolution"):
                identity = resolved_review_source(repo, Path(available[chunk[0]["package_id"]]["path"]),
                                                 chunk[0]["source_resolution"])
            supplement_bindings = []
            for item in chunk:
                binding = item
                if identity.get("source_id") != wanted[item["package_id"]].get("source_id"):
                    binding = next(c for c in corrections if c["original_package_id"] == item["package_id"])
                supplement_bindings.append({"package_id": binding["package_id"],
                                            "package_sha256": binding["package_sha256"]})
            identity.update(source_kind="explanation", answer_exposure="protected", review_route="web",
                            web_result={"origin": "project-E", "task_id": rid, "source_commit": manifest["source_commit"]},
                            supplement_of=supplement_bindings,
                            artifact_capture=True)
            key = review_id + ":" + object_sha256([study_date, source_id, start])[:16]
            messages = [
                {"role": "assistant", "content": files["advice.json"].decode("utf-8"),
                 "metadata": {"origin": "project-E", "evidence_type": "exact_downloaded_advice_artifact", "not_learner_attempt": True}},
                {"role": "assistant", "content": review_bytes.decode("utf-8"),
                 "metadata": {"origin": "local-GPT6", "evidence_type": "exact_local_review_artifact",
                              "not_learner_attempt": True, "review_document": review}},
            ]
            attachments = [{"path": str(imported / "return.zip"), "role": "other_attachment"}]
            if preserve_grouped:
                # The original Capture stays immutable. Preserve exact user nodes
                # and a verified canonical source in this labelled supplement so
                # grouped units can use the existing evidence validator unchanged.
                from .reading_preparation import DEFAULT_OUTPUT, query
                canonical = query(repo / DEFAULT_OUTPUT, source_id=source_id, repo_root=repo)
                identity = _preserved_grouped_identity(identity, canonical)
                canonical_path = root / "source-evidence" / (object_sha256(source_id) + ".json")
                immutable(canonical_path, canonical_bytes(canonical))
                attachments.append({"path": str(canonical_path), "role": "other_attachment"})
                for item in chunk:
                    original_root = Path(available[item["package_id"]]["path"])
                    for index, message in enumerate(load_json(original_root / "conversation.json")["messages"]):
                        if message["role"] != "user":
                            continue
                        independent_actions = [
                            action["action_id"] for action in item["actions"]
                            if action.get("action_type") == "learning_event_append"
                            and action["event"]["kind"] in {"answer", "review"}
                            and action["event"]["origin"] == "daily"
                            and action["event"]["outcome"] == "correct"
                            and action["event"]["hint_dependence"] == "none"
                            and action["event"]["reasoning_status"] == "valid"
                            and action["event"]["user_response"].strip()
                            and action["event"]["reasoning"].strip()
                            and action["event"]["user_response"] in message["content"]
                            and action["event"]["reasoning"] in message["content"]
                            and any(ref["package_id"] == item["package_id"]
                                    and ref["pointer"] == f"conversation.json#/messages/{index}"
                                    and ref["kind"] == "user_message"
                                    for ref in action["evidence_refs"])
                        ]
                        # This is a formal-review annotation of an exact copy,
                        # never a new tag written into the immutable quick Capture.
                        # Scope it to the accepted action so another answer in
                        # the same user message cannot inherit correct-use proof.
                        reviewed_tags = ({
                            "evidence_tags": ["independent_correct_use"],
                            "independent_correct_use_action_ids": independent_actions,
                            "independent_correct_use_review_id": review_id,
                        } if independent_actions else {})
                        messages.append({
                            "role": "user", "content": message["content"],
                            "created_at": message.get("created_at", captured_at),
                            "metadata": {"origin": "original_package_preservation",
                                         "original_package_id": item["package_id"],
                                         "original_package_sha256": item["package_sha256"],
                                         "original_message_pointer": f"conversation.json#/messages/{index}",
                                         "original_message_sha256": object_sha256(message),
                                         "not_new_learner_observation": True, **reviewed_tags},
                        })
            incomplete = transcript_gap or any(item["package_id"] in transcript_gaps for item in chunk)
            request = {"idempotency_key": key, "segment_key": key, "thread_ref": "english-web-review:" + key,
                       "occurred_at": captured_at, "study_date": study_date, "source": identity,
                       "conversation": messages,
                       "attachments": attachments,
                       "missing_fields": ["web_full_conversation_not_supplied"] if incomplete else []}
            path, receipt = create_conversation_package(state, request)
            m = validate_conversation_package(path)
            row = {"package_id": m["package_id"], "package_sha256": m["package_canonical_sha256"],
                   "study_date": study_date, "source_id": source_id,
                   "original_package_ids": [i["package_id"] for i in chunk]}
            supplements.append(row)
            bound.append(row)
    if superseded:
        # Keep failed pre-commit evidence in the successful native archive set;
        # it is an administrative artifact, never another learner observation.
        for previous in [*superseded["supplements"], *superseded.get("corrections", [])]:
            if previous["package_sha256"] in processed:
                continue
            row = {**previous, "original_package_ids": [], "superseded_review_id": superseded["review_id"]}
            supplements.append(row)
            bound.append(row)
    result = {"status": "APPROVED_FOR_PREPARATION", "schema_version": "english_web_local_approval_v1", "review_id": review_id,
              "return_id": rid, "bundle_id": manifest["bundle_id"], "review_sha256": bytes_sha256(review_bytes),
              "return_zip_sha256": prepared["return_zip_sha256"], "captured_at": captured_at,
              "reviewed_formal_version": review["reviewed_formal_version"],
              "packages": bound, "supplements": supplements, "corrections": corrections, "needs_user": unresolved,
              "daily_dates": sorted({r["study_date"] for r in bound}), "formal_write_count": 0}
    jwrite(root / "approval.json", result)
    if superseded and review.get("supersedes_review_id"):
        previous_root = cold_directory(state / "web-review/reviews" / superseded["review_id"], "reviews", superseded["review_id"])
        jwrite(previous_root / "superseded.json",
               {"review_id": superseded["review_id"], "replacement_review_id": review_id,
                "reason": "Uncommitted review corrected after native validation; evidence retained in replacement archive set."})
    return _approval_report(state, result, review, original)


def _validate_target_fields(actions) -> None:
    """Native SP lists and increments are additive. Scalar replacements must agree per day."""
    writes = {}
    for action in actions:
        kind = action.get("action_type")
        if kind == "master_bank_update":
            target, fields = action.get("record_id"), action.get("updates")
        elif kind == "sentence_pattern_merge":
            target, fields = action.get("existing_sp_id"), action.get("additions")
        else:
            continue
        if not isinstance(target, str) or not isinstance(fields, dict):
            raise ValidationError("invalid reviewed action target or fields")
        for field, value in fields.items():
            if kind == "sentence_pattern_merge" and field != "last_used":
                continue
            key = (kind, target, field)
            if writes.setdefault(key, str(value)) != str(value):
                raise ValidationError(f"conflicting reviewed updates for {target}.{field}")


def recheck_legacy_targets(repo: Path, state: Path, approved: dict) -> None:
    """A pre-upgrade preparation is evidence of import, not proof of target identity."""
    reviews = state / "web-review"
    original = _sealed_bundle_manifest(state, approved["bundle_id"])
    if "frozen_targets_sha256" not in original:
        imported = reviews / "returns" / approved["return_id"]
        manifest, files = checked_zip(imported / "return.zip")
        advice_items = json.loads(files["advice.json"])["items"]
        if _missing_legacy_proof(imported, original, manifest, approved["return_zip_sha256"], advice_items):
            _revalidate_old_targets(repo, state, original, manifest, advice_items)


def _check_review_version(repo: Path, state: Path, approved: dict, date: str) -> str:
    from .learning_state import formal_versions
    root = state / "web-review/reviews" / approved["review_id"]
    recheck_legacy_targets(repo, state, approved)
    earlier = [d for d in approved["daily_dates"] if d < date]
    expected = approved["reviewed_formal_version"]
    if earlier:
        previous = root / earlier[-1] / "complete.json"
        if not previous.exists():
            raise ValidationError("process original learning dates in order")
        expected = load_json(previous)["formal_version"]
    if object_sha256(formal_versions(repo)) != expected:
        raise ValidationError("LOCAL_REVIEW_STALE: formal values changed outside this reviewed sequence")
    return expected


@cold_artifacts("prepare_day")
def prepare_day(repo: Path, state: Path, review_id: str, date: str) -> dict[str, Any]:
    from .web_review_gate import approval
    from .nightly import freeze_nightly
    from .sentence_support import current_index_sha256
    date = day(date)
    superseded_path = state / "web-review/reviews" / review_id / "superseded.json"
    if superseded_path.exists():
        raise ValidationError("review superseded; resume " + load_json(superseded_path)["replacement_review_id"])
    approved = approval(state, review_id)
    root = state / "web-review/reviews" / review_id
    dest = cold_directory(root / date, "review-days", review_id + "-" + date)
    if (dest / "prepared.json").exists():
        prepared = load_json(dest / "prepared.json")
        for key in ("manifest", "actions", "support"):
            if file_sha256(Path(prepared[key + "_path"])) != prepared[key + "_sha256"]:
                raise ValidationError("prepared web formal files changed; preserve them and create a new local review")
        return prepared
    review = load_json(root / "review.json")
    wanted = [r for r in approved["packages"] if r["study_date"] == date]
    if not wanted:
        raise ValidationError("review has no approved packages for this date")
    version = _check_review_version(repo, state, approved, date)
    selected = {r["package_id"] for r in wanted}
    reserved_ids = {"WEB-" + pid for pid in selected} | {"RETAIN-" + pid for pid in selected}
    day_items = [item for item in review["items"] if item["package_id"] in selected]
    _check_local_targets(repo, version, day_items)
    _validate_target_fields(action for item in day_items for action in item["actions"])
    manifest_path, m = freeze_nightly(state, repo, study_date=date,
                                    package_ids=selected, web_review_id=review_id)
    if m["status"] == "NOOP":
        raise ValidationError("already committed packages require existing native closeout recovery, not another prepare")
    native = {r["package_id"]: r for r in m["package_documents"]}
    actions: dict[str, Any] = {}
    supports = []
    for item in review["items"]:
        pid = item["package_id"]
        if pid not in selected:
            continue
        supplement = next(r for r in approved["supplements"] if pid in r["original_package_ids"])
        sref = {"package_id": supplement["package_id"], "package_sha256": supplement["package_sha256"],
                "pointer": "conversation.json#/messages/1", "kind": "assistant_message"}
        corrected = next((r for r in approved.get("corrections", []) if r["original_package_id"] == pid), None)
        correction_ref = ({"package_id": corrected["package_id"], "package_sha256": corrected["package_sha256"],
                           "pointer": "source.json#/identity/source_sentence", "kind": "source_text"} if corrected else None)
        for supplied in item["actions"]:
            action = copy.deepcopy(supplied)
            if sref not in action["evidence_refs"]:
                action["evidence_refs"].append(sref)
            if review.get("preserve_grouped_source_evidence") and action.get("action_type") == "learning_event_append":
                supplemental_root = Path(native[supplement["package_id"]]["path"])
                supplemental_messages = load_json(supplemental_root / "conversation.json")["messages"]
                original_user_pointers = {
                    ref["pointer"] for ref in action["evidence_refs"]
                    if ref["package_id"] == pid and ref["kind"] in {"user_message", "independent_correct_use"}
                }
                for index, message in enumerate(supplemental_messages):
                    metadata = message.get("metadata", {})
                    if (message["role"] == "user" and metadata.get("original_package_id") == pid
                            and action["event"]["user_response"]
                            and (action["event"]["user_response"] in message["content"]
                                 or metadata.get("original_message_pointer") in original_user_pointers)):
                        action["evidence_refs"].append({**sref, "pointer": f"conversation.json#/messages/{index}",
                                                        "kind": ("independent_correct_use"
                                                                 if action["action_id"] in metadata.get("independent_correct_use_action_ids", [])
                                                                 else "user_message")})
                for index, attachment in enumerate(validate_conversation_package(supplemental_root)["attachments"]):
                    if attachment["mime_type"] == "application/json":
                        action["evidence_refs"].append({**sref, "pointer": f"manifest.json#/attachments/{index}",
                                                        "kind": "other_attachment"})
            if correction_ref:
                action["evidence_refs"].append(correction_ref)
            aid = action["action_id"]
            if aid in reserved_ids:
                raise ValidationError("review action_id collides with a generated native action")
            if aid in actions and actions[aid] != action:
                raise ValidationError("two items gave different actions with the same action_id")
            actions[aid] = action
        source = validate_conversation_package(Path(native[corrected["package_id"] if corrected else pid]["path"]))["source_identity"]
        unit = next((source.get(k) for k in ("sentence_id", "question_id", "paragraph_id", "knowledge_point_id") if source.get(k)), None)
        if unit is None:
            unit = whole_article_unit_id(source)
        if not unit:
            raise ValidationError("web adjudication requires the original exact learning unit")
        original_first = load_json(Path(native[pid]["path"]) / "conversation.json")["messages"][0]
        refs = [{"package_id": pid, "package_sha256": item["package_sha256"],
                 "pointer": "conversation.json#/messages/0", "kind": original_first["role"] + "_message"}, sref]
        if correction_ref:
            refs.append(correction_ref)
        key = approved["return_id"] + ":" + pid
        actions["WEB-" + pid] = {
            "action_id": "WEB-" + pid, "action_type": "learning_event_append",
            "reason": item["reason"], "evidence_refs": refs,
            "event": {"event_key": key, "kind": "adjudication", "origin": "project-E",
                      "task_id": approved["return_id"], "source_commit": load_json(state / "web-review/returns" / approved["return_id"] / "original/manifest.json")["source_commit"],
                      "source_id": source["source_id"], "unit_id": unit,
                      "bank_ids": [], "sentence_pattern_ids": [], "concept_ids": [],
                      "observed_at": approved["captured_at"], "outcome": item["local_decision"],
                      "hint_dependence": "not_observed", "reasoning_status": "not_observed",
                      "user_response": "", "reasoning": "", "correction": ""}}
        support = copy.deepcopy(item["support_record"])
        if support.get("package_id") != pid or support.get("package_sha256") != item["package_sha256"]:
            raise ValidationError("local support proposal must retain original package identity")
        if corrected and not corrected.get("additional_unit"):
            if (support["history_episodes"] or support["vocabulary_candidates"]
                    or any(support["teaching_cues"].values()) or support["paragraph_context"]["text"] is not None):
                raise ValidationError("superseded source identity must retain only a protected locator")
            support["record_kind"] = "protected_sidecar"
        supports.append(support)
        if corrected:
            corrected_support = empty_support(Path(native[corrected["package_id"]]["path"]))
            supplied_support = item.get("resolved_support_record")
            if supplied_support:
                for field in ("paragraph_context", "history_episodes", "teaching_cues", "vocabulary_candidates"):
                    corrected_support[field] = copy.deepcopy(supplied_support[field])
                corrected_support["evidence_refs"] = []
                for ref in supplied_support["evidence_refs"]:
                    if ref["package_id"] != pid or ref["package_sha256"] != item["package_sha256"]:
                        raise ValidationError("resolved support must cite only its exact original capture")
                    corrected_support["evidence_refs"].append({**ref, "package_id": corrected["package_id"],
                                                               "package_sha256": corrected["package_sha256"]})
            supports.append(corrected_support)
    for row in approved["supplements"]:
        if row["study_date"] == date:
            supports.append(empty_support(Path(native[row["package_id"]]["path"])))
            if row.get("superseded_review_id"):
                pid = row["package_id"]
                actions["RETAIN-" + pid] = {
                    "action_id": "RETAIN-" + pid, "action_type": "skip_duplicate",
                    "reason": "Retain superseded local review evidence without repeating a learner observation or formal update.",
                    "target": "superseded_web_review_artifact", "item": pid,
                    "evidence_refs": [{"package_id": pid, "package_sha256": row["package_sha256"],
                                       "pointer": "conversation.json#/messages/0", "kind": "assistant_message"}],
                }
    producer = {"role": "sol_nightly_reviewer", "model": review["reviewer_model"], "prompt_version": CONTRACT}
    action_id = "EN-ACTIONS-" + review_id + "-" + date
    action_doc = {"schema_version": "english_sol_actions_v2", "action_set_id": action_id,
                  "batch_id": m["batch_id"], "batch_manifest_sha256": file_sha256(manifest_path),
                  "created_at": approved["captured_at"], "producer": producer,
                  "formal_write_count": 0, "formal_writeback": "none", "actions": list(actions.values()), "unresolved": []}
    support_doc = {"schema_version": "english_sentence_support_proposal_v1", "proposal_id": "SUPPORT-" + action_id,
                   "batch_id": m["batch_id"], "batch_manifest_sha256": file_sha256(manifest_path),
                   "action_set_id": action_id, "expected_index_sha256": current_index_sha256(state),
                   "created_at": approved["captured_at"], "producer": producer, "records": supports,
                   "formal_write_count": 0, "background_processing": "none"}
    jwrite(dest / "actions.json", action_doc)
    jwrite(dest / "support.json", support_doc)
    result = {"status": "PREPARED", "review_id": review_id, "study_date": date, "batch_id": m["batch_id"],
              "package_ids": m["package_ids"], "formal_write_count": 0}
    for key, path in (("manifest", manifest_path), ("actions", dest / "actions.json"), ("support", dest / "support.json")):
        result[key + "_path"] = str(path)
        result[key + "_sha256"] = file_sha256(path)
    jwrite(dest / "prepared.json", result)
    return result


def _require_previous_terminal(state: Path, review_id: str) -> None:
    """Serialize actual web commits, not independent preparations or dry runs."""
    from .backlog import _trusted_consumed_pointer
    from .web_review_gate import approval
    from .writer import OPEN_TRANSACTION_STATUSES

    # This hot locator is written under the web lock immediately before the writer.
    # On upgrade, discover in-flight returns from existing native transactions.
    owner = state / "web-review/last-apply.json"
    if owner.is_file():
        previous = {load_json(owner)["review_id"]}
    else:
        previous = set()
        for path in (state / "nightly").glob("*/*/transactions/*/transaction.json"):
            batch = path.parents[2]
            manifest = batch.parent / (batch.name + ".manifest.json")
            if manifest.is_file() and (prior := load_json(manifest).get("web_review_id")):
                previous.add(prior)
    for prior in sorted(previous - {review_id}):
        root = state / "web-review/reviews" / prior
        old = approval(state, prior)
        started = False
        for date in old["daily_dates"]:
            prepared = root / date / "prepared.json"
            if not prepared.is_file():
                continue
            folder = state / "nightly" / date / load_json(prepared)["batch_id"] / "transactions"
            if any(load_json(path)["status"] in OPEN_TRANSACTION_STATUSES | {"closed"}
                   for path in folder.glob("*/transaction.json")):
                started = True
                break
        if started:
            for row in old["packages"]:
                if not _trusted_consumed_pointer(state, row["study_date"], row["package_id"], row["package_sha256"]):
                    raise ValidationError(f"WEB_RETURN_PENDING: resume {prior} on {row['study_date']} before another return")
    if previous != {review_id}:
        atomic_write_json(owner, {"review_id": review_id})


def _day_report(repo: Path, state: Path, manifest: dict, result: dict) -> dict:
    """Report the native evidence for this batch, including after archive-only recovery."""
    from .archive import _formal_ids_by_package
    from .backlog import _pending_component_for_closeout, _trusted_consumed_pointer
    from .display_assets import validate_display_asset_closure
    from .sentence_support import support_receipt_path, validate_sentence_support_refresh

    date, batch = manifest["study_date"], manifest["batch_id"]
    root = state / "web-review/reviews" / result["review_id"]
    approved = load_json(root / "approval.json")
    original = load_json(state / "web-review/bundles" / approved["bundle_id"] / "manifest.json")
    decisions = _review_breakdown(approved, load_json(root / "review.json"), original)[date]
    report = {**result, "decisions": decisions, **_prior_dispositions(state, {date: decisions}, original),
              "formal_ids": [], "formal_ids_by_package": {}, "display_closures": {}}
    terminal = result["status"] in {"COMPLETE", "ALREADY_COMPLETE"}
    archive_path = state / "receipts/archive" / date / (batch + ".json")
    try:
        archived = load_json(archive_path) if archive_path.is_file() else None
    except (OSError, ValueError):
        archived = None  # A failed post-commit step still has a writer receipt to report.
    if terminal:
        # run_day has independently verified every pointer, including the writer binding.
        if not archived:
            raise ValidationError("completed web day lacks readable native archive receipt")
        report["writer_receipt"] = archived["writer_receipt_path"]
    committed = False
    if report.get("writer_receipt"):
        writer_path = Path(report["writer_receipt"])
        writer = load_json(writer_path)
        committed = (writer.get("mode") == "apply" and writer.get("batch_id") == batch
                     and writer.get("status") in {"APPLIED", "NO_ACTION", "PARTIAL"})
        report["writer_status"] = writer["status"]
    if committed:
        report["formal_ids_by_package"] = _formal_ids_by_package(writer, manifest["package_ids"])
        report["formal_ids"] = sorted({r["assigned_id"] for r in writer["action_results"] if r.get("assigned_id")})
        manifest_path = state / "nightly" / date / (batch + ".manifest.json")
        support = support_receipt_path(state, date, batch)
        if support.is_file() and "support_status" not in report:
            try:
                proof, _ = validate_sentence_support_refresh(state, manifest_path=manifest_path,
                                                              writer_receipt_path=writer_path, receipt_path=support)
                report["support_status"] = proof["status"]
            except (OSError, ValueError, PipelineError):
                report["support_status"] = "PENDING"
        if support.is_file() and report.get("support_status") == "PASS":
            report["support_receipt"] = str(support)
        quality = state / "receipts/local-quality" / (writer["receipt_id"] + ".json")
        if quality.is_file():
            try:
                receipt = load_json(quality)
            except (OSError, ValueError):
                receipt = {}
            if receipt.get("writer_receipt_sha256") == object_sha256(writer):
                report["local_quality_receipt"] = str(quality)
                if not isinstance(report.get("local_quality"), dict) or terminal:
                    report["local_quality"] = receipt
        if (archived and archived.get("status") == "PASS" and archived.get("batch_id") == batch
                and archived.get("writer_receipt_sha256") == file_sha256(writer_path)
                and archived.get("receipt_id") == "EN-ARCHIVE-" + object_sha256(
                    {k: v for k, v in archived.items() if k != "receipt_id"})[:16].upper()):
            report["archive_receipt"] = str(archive_path)
            report["display_closures"] = {row["package_id"]: row["display_asset_closure"]
                                          for row in archived["package_results"]}
        elif report.get("support_status") == "PASS":
            for package in manifest["package_documents"]:
                pid = package["package_id"]
                display = state / "receipts/display-assets" / date / (pid + ".json")
                if display.is_file():
                    try:
                        report["display_closures"][pid] = validate_display_asset_closure(
                            state, repo, Path(package["path"]), display)
                    except (OSError, ValueError, PipelineError):
                        pass  # Preserve the original failure and report this package as pending.
        report["display_status"] = "PASS" if set(report["display_closures"]) == set(manifest["package_ids"]) else "PENDING"
        report.setdefault("support_status", "PENDING")
        report.setdefault("archive_status", "PENDING")
    if not terminal:
        for package in manifest["package_documents"]:
            pid = package["package_id"]
            if not committed:
                component = {"DRY_RUN_VALID": "formal_apply", "RECOVERY_REQUIRED": "writer_recovery",
                             "RECOVERY_PENDING": "writer_recovery"}.get(result["status"], "formal_writer")
            elif writer["package_dispositions"].get(pid) != "completed":
                component = writer["package_dispositions"].get(pid) or "formal_writer"
            elif _trusted_consumed_pointer(state, date, pid, package["package_sha256"]):
                continue
            else:
                component = _pending_component_for_closeout(state, date, pid, {
                    "batch_id": batch, "receipt_id": writer["receipt_id"], "receipt_path": str(writer_path),
                    "manifest_path": str(manifest_path)})
            report["outstanding"].append({"study_date": date, "package_id": pid, "pending_component": component})
    return report


@cold_artifacts("run_day")
def run_day(repo: Path, state: Path, review_id: str, date: str, *, apply: bool = False,
            authorization: str | None = None, archive_contract: Any = None) -> dict[str, Any]:
    from .writer import apply_nightly, recover_nightly, OPEN_TRANSACTION_STATUSES
    from .backlog import (_existing_closeout_for_batch, _trusted_consumed_pointer,
                          _trusted_closeouts_for_package, _ensure_support_refresh)
    from .sentence_support import preflight_sentence_support
    from .archive import archive_committed_batch, VolumeContract
    from .learning_state import formal_versions
    if apply and authorization != review_id:
        raise ValidationError("apply requires --authorization equal to the reviewed review_id")
    date = day(date)
    with exclusive_lock(state / "locks/english-web-review.lock"):
        prepared = prepare_day(repo, state, review_id, date)
        root = cold_directory(state / "web-review/reviews" / review_id / date, "review-days", review_id + "-" + date)
        mp, ap, sp = (Path(prepared[k + "_path"]) for k in ("manifest", "actions", "support"))
        m = load_json(mp)
        result = {"review_id": review_id, "study_date": date, "batch_id": m["batch_id"],
                  "package_ids": m["package_ids"], "formal_write_count": 0}

        def finish(status, **extra):
            report = _day_report(repo, state, m, {**result, **extra, "status": status})
            if status == "COMPLETE":
                jwrite(root / "complete.json", report)
            return report

        if (root / "complete.json").exists():
            for p in m["package_documents"]:
                if not _trusted_consumed_pointer(state, date, p["package_id"], p["package_sha256"]):
                    raise ValidationError("completed web day lacks current native archive closure proof")
            closed = load_json(root / "complete.json")
            if closed.get("status") != "COMPLETE" or any(
                    closed.get(key) != result[key] for key in ("review_id", "study_date", "batch_id", "package_ids")):
                raise ValidationError("web completion receipt differs from the prepared batch")
            result.update(closed)
            return finish("ALREADY_COMPLETE", formal_write_count=0)
        transactions = sorted((state / "nightly" / date / m["batch_id"] / "transactions").glob("*/transaction.json"))
        all_closed = all(_trusted_consumed_pointer(state, date, p["package_id"], p["package_sha256"])
                         for p in m["package_documents"])
        if all_closed:
            archive_path = state / "receipts/archive" / date / (m["batch_id"] + ".json")
            result.update(writer_receipt=load_json(archive_path)["writer_receipt_path"],
                          support_status="PASS", archive_status="COMPLETE")
            if not apply:
                return finish("FORMAL_COMMITTED_LOCAL_VERIFICATION_PENDING")
            quality_receipts = []
            for transaction in transactions:
                recovered = recover_nightly(state, repo, transaction_path=transaction,
                                            archive_contract=archive_contract)
                if recovered["status"] != "PASS":
                    return finish("FORMAL_COMMITTED_LOCAL_VERIFICATION_PENDING", recovery=recovered)
                quality_receipts.extend(recovered.get("local_quality", []))
            return finish("COMPLETE", formal_version=object_sha256(formal_versions(repo)), local_quality=quality_receipts)
        for transaction in transactions:
            if load_json(transaction).get("status") in OPEN_TRANSACTION_STATUSES:
                if not apply:
                    return finish("RECOVERY_REQUIRED", transaction_path=str(transaction))
                recovered = recover_nightly(state, repo, transaction_path=transaction,
                                            archive_contract=archive_contract)
                if recovered["status"] != "PASS":
                    return finish("RECOVERY_PENDING", recovery=recovered)
        existing = _existing_closeout_for_batch(state, m, load_json(ap)["action_set_id"])
        if existing is None:
            # After partial cleanup the ordinary native root is gone. Every
            # package must independently bind the same canonical closeout.
            candidates = None
            for p in m["package_documents"]:
                paths = {r["receipt_path"] for r in _trusted_closeouts_for_package(state, p["package_id"], p["package_sha256"])
                         if r["batch_id"] == m["batch_id"] and r["disposition"] == "completed"}
                candidates = paths if candidates is None else candidates & paths
            if candidates:
                path = Path(sorted(candidates)[0])
                receipt = load_json(path)
                if receipt.get("action_set_id") == load_json(ap)["action_set_id"]:
                    existing = (path, receipt)
        if not existing:
            _check_review_version(repo, state, load_json(root.parent / "approval.json"), date)
            _validate_target_fields(load_json(ap)["actions"])
            dry_binding_path = root / "dry-binding.json"
            if dry_binding_path.exists():
                binding = load_json(dry_binding_path)
                dry_path, pf_path = Path(binding["dry_run_path"]), Path(binding["preflight_path"])
                if file_sha256(dry_path) != binding["dry_run_sha256"] or file_sha256(pf_path) != binding["preflight_sha256"]:
                    raise ValidationError("reviewed dry-run/preflight evidence changed")
                from .sentence_support import validate_sentence_support_preflight
                validate_sentence_support_preflight(state, manifest_path=mp, actions_path=ap, receipt_path=pf_path)
            else:
                dry_path, dry = apply_nightly(state, repo, manifest_path=mp, actions_path=ap, apply=False)
                if dry["status"] not in {"DRY_RUN_VALID", "DRY_RUN_NO_ACTION"}:
                    return finish(dry["status"], dry_run_receipt=str(dry_path))
                pf_path, pf = preflight_sentence_support(state, manifest_path=mp, proposal_path=sp,
                                                        dry_run_receipt_path=dry_path, expected_completed_ids=set(m["package_ids"]))
                jwrite(dry_binding_path, {"dry_run_path": str(dry_path), "dry_run_sha256": file_sha256(dry_path),
                                         "preflight_path": str(pf_path), "preflight_sha256": file_sha256(pf_path)})
            if not apply:
                return finish("DRY_RUN_VALID", dry_run_receipt=str(dry_path), support_preflight=str(pf_path))
            _require_previous_terminal(state, review_id)
            writer_path, writer = apply_nightly(state, repo, manifest_path=mp, actions_path=ap, apply=True,
                                               authorization=m["batch_id"], support_preflight_path=pf_path,
                                               authorization_origin={"command": "run-day", "id": review_id})
            if writer["status"] not in {"APPLIED", "PARTIAL", "NO_ACTION"}:
                return finish(writer["status"], writer_receipt=str(writer_path))
            result["formal_write_count"] = writer.get("formal_write_count", 0)
        else:
            writer_path, writer = existing
            if not apply:
                return finish("FORMAL_COMMITTED_CLOSEOUT_PENDING", writer_receipt=str(writer_path))
        result.update(writer_receipt=str(writer_path), writer_status=writer["status"])
        try:
            support_path, support = _ensure_support_refresh(
                state, repo, study_date=date, manifest_path=mp, writer_receipt_path=writer_path,
                support_provider=None, support_dir=None, actions_path=ap, proposal_path_override=sp)
            result["support_status"] = support["status"]
        except (OSError, ValueError, PipelineError) as exc:
            return finish("FORMAL_COMMITTED_SUPPORT_PENDING", error=str(exc))
        try:
            archived = archive_committed_batch(state, repo, manifest_path=mp, writer_receipt_path=writer_path,
                                              contract=archive_contract or VolumeContract())
            result["archive_status"] = archived["status"]
            if archived["status"] != "COMPLETE":
                return finish("FORMAL_COMMITTED_ARCHIVE_PENDING", archive=archived)
            result["local_quality"] = archived["local_quality"]
            if result["local_quality"]["status"] != "VERIFIED_CURRENT":
                return finish(result["local_quality"]["status"])
            for p in m["package_documents"]:
                if not _trusted_consumed_pointer(state, date, p["package_id"], p["package_sha256"]):
                    raise ValidationError("native package archive/locator/cleanup proof is incomplete")
        except (OSError, ValueError, PipelineError) as exc:
            return finish("FORMAL_COMMITTED_ARCHIVE_PENDING", error=str(exc))
        return finish("COMPLETE", formal_version=object_sha256(formal_versions(repo)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--state-dir", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("bundle")
    b.add_argument("--date")
    b.add_argument("--source-id")
    b.add_argument("--package-id", action="append", default=[])
    b.add_argument("--max-packages", type=int, default=12)
    b.add_argument("--max-text-bytes", type=int, default=65536)
    b.add_argument("--max-attachments", type=int, default=8)
    b.add_argument("--max-bytes", type=int, default=32 * 1024 * 1024)
    s = sub.add_parser("segment-zip")
    s.add_argument("--package-id", required=True)
    r = sub.add_parser("prepare-return")
    r.add_argument("--zip", type=Path, required=True)
    a = sub.add_parser("approve-return")
    a.add_argument("--review-json", type=Path, required=True)
    for command in ("prepare-day", "run-day"):
        c = sub.add_parser(command)
        c.add_argument("--review-id", required=True)
        c.add_argument("--date", required=True)
        if command == "run-day":
            c.add_argument("--apply", action="store_true")
            c.add_argument("--authorization")
    args = parser.parse_args(argv)
    repo = args.repo_root.resolve()
    state = (args.state_dir or repo / "intake").resolve()
    try:
        if args.command == "bundle":
            result = bundle_parts(repo, state, date=args.date, source_id=args.source_id, package_ids=args.package_id,
                                  max_packages=args.max_packages, max_text_bytes=args.max_text_bytes,
                                  max_attachments=args.max_attachments, max_bytes=args.max_bytes)
        elif args.command == "segment-zip":
            result = segment_zip(repo, state, args.package_id)
        elif args.command == "prepare-return":
            result = prepare_return(repo, state, args.zip)
        elif args.command == "approve-return":
            result = approve_return(repo, state, args.review_json)
        elif args.command == "prepare-day":
            result = prepare_day(repo, state, args.review_id, args.date)
        else:
            result = run_day(repo, state, args.review_id, args.date, apply=args.apply, authorization=args.authorization)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") in {"READY", "PREPARED", "NOOP", "DRY_RUN_VALID", "COMPLETE", "ALREADY_COMPLETE", "APPROVED_FOR_PREPARATION"} else 2
    except (PipelineError, OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        failure = {"status": "FAILED", "error": str(exc), "command": args.command}
        if notes := getattr(exc, "__notes__", None):
            failure["notes"] = notes
        print(json.dumps(failure, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
