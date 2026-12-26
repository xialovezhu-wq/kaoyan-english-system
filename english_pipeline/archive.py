from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .answer_safety import cites_answer_analysis, contains_answer_signal
from .errors import IdempotencyConflict, ValidationError
from .display_assets import (
    PROTECTED_ROLES,
    publish_display_assets,
    validate_display_asset_closure,
)
from .packages import (
    validate_canonical_writer_closeout,
    validate_conversation_package,
)
from .sentence_support import (
    sentence_support_required,
    sentence_support_closure_map,
    support_receipt_path,
    validate_sentence_support_refresh,
)
from .util import (
    atomic_write_json,
    atomic_write_text,
    file_sha256,
    load_json,
    object_sha256,
    text_sha256,
    utc_now,
)


T9_ARCHIVE_ROOT = Path("/Volumes/T9-Data")
ENGLISH_ARCHIVE_RELATIVE_ROOT = Path("02_英语/资料库/原始会话资料")
SENTINEL_RELATIVE_PATH = Path("00_迁移管理/状态/volume-sentinel.json")
T9_SENTINEL_SHA256 = os.environ.get("ENGLISH_ARCHIVE_SENTINEL_SHA256", "0" * 64)
T9_VOLUME_NAME = "T9-Data"
T9_VOLUME_UUID = os.environ.get("ENGLISH_ARCHIVE_VOLUME_UUID", "00000000-0000-0000-0000-000000000000")
_LOCATOR_POLICY = "include_unit_id_v1"


@dataclass(frozen=True)
class VolumeContract:
    archive_root: Path = T9_ARCHIVE_ROOT
    subject_relative_root: Path = ENGLISH_ARCHIVE_RELATIVE_ROOT
    sentinel_relative_path: Path = SENTINEL_RELATIVE_PATH
    sentinel_sha256: str = T9_SENTINEL_SHA256
    volume_name: str = T9_VOLUME_NAME
    volume_uuid: str = T9_VOLUME_UUID
    rejected_mount_path: Path = Path("/Volumes/T9-Data 1")


class SimulatedArchiveFailure(RuntimeError):
    """Test-only failure injected at a durable archive boundary."""


def verify_volume_contract(contract: VolumeContract) -> dict[str, Any]:
    if contract.subject_relative_root.is_absolute() or ".." in contract.subject_relative_root.parts:
        raise ValidationError("archive subject path must be relative and cannot contain '..'")
    if contract.rejected_mount_path.exists():
        raise ValidationError(f"ambiguous rejected archive mount exists: {contract.rejected_mount_path}")
    root = contract.archive_root.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValidationError("archive root must be an existing directory")
    sentinel_path = (root / contract.sentinel_relative_path).resolve(strict=True)
    try:
        sentinel_path.relative_to(root)
    except ValueError as exc:
        raise ValidationError("archive sentinel escapes configured archive root") from exc
    if not sentinel_path.is_file() or file_sha256(sentinel_path) != contract.sentinel_sha256:
        raise ValidationError("archive sentinel SHA-256 mismatch")
    sentinel = load_json(sentinel_path)
    if sentinel.get("volume_name") != contract.volume_name:
        raise ValidationError("archive sentinel volume_name mismatch")
    if sentinel.get("volume_uuid") != contract.volume_uuid:
        raise ValidationError("archive sentinel volume UUID mismatch")
    # A copied sentinel cannot identify the mounted device. Synthetic directory
    # contracts use non-UUID labels and do not require a physical disk.
    if (root.is_relative_to("/Volumes") or contract.archive_root.is_relative_to("/Volumes")
            or root.is_mount() or re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
                                               contract.volume_uuid)):
        try:
            info = plistlib.loads(subprocess.run(
                ["/usr/sbin/diskutil", "info", "-plist", str(root)],
                check=True, capture_output=True, timeout=10,
            ).stdout)
        except (OSError, ValueError, subprocess.SubprocessError, plistlib.InvalidFileException) as exc:
            raise ValidationError("mounted archive volume identity is unavailable") from exc
        if (not isinstance(info, dict) or info.get("MountPoint") != str(root)
                or info.get("VolumeName") != contract.volume_name
                or str(info.get("VolumeUUID", "")).casefold() != contract.volume_uuid.casefold()):
            raise ValidationError("mounted archive volume identity mismatch")
    expected_mount = sentinel.get("expected_mount_point")
    if expected_mount and Path(str(expected_mount)) != contract.archive_root:
        raise ValidationError("archive sentinel expected_mount_point mismatch")
    stop_suffix = sentinel.get("stop_if_mount_suffix_exists")
    if stop_suffix and Path(str(stop_suffix)).exists():
        raise ValidationError(f"archive sentinel rejected mount exists: {stop_suffix}")
    subject_root = (root / contract.subject_relative_root).resolve()
    try:
        subject_root.relative_to(root)
    except ValueError as exc:
        raise ValidationError("archive subject path escapes configured archive root") from exc
    return {
        "archive_root": root,
        "subject_root": subject_root,
        "sentinel_path": sentinel_path,
        "sentinel_sha256": contract.sentinel_sha256,
        "volume_name": contract.volume_name,
        "volume_uuid": contract.volume_uuid,
    }


def _copy_file_exact(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if not destination.is_file() or file_sha256(destination) != file_sha256(source):
            raise IdempotencyConflict(f"archive stage file differs: {destination}")
        return
    from .packages import _write_immutable

    _write_immutable(destination, source.read_bytes())


def _tree_hashes(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): file_sha256(path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _stage_and_finalize_package(
    local_root: Path,
    final_root: Path,
    *,
    batch_id: str,
    expected_package_sha256: str,
    fault_at: str | None = None,
) -> tuple[dict[str, str], str]:
    local_manifest = validate_conversation_package(local_root)
    if local_manifest["package_canonical_sha256"] != expected_package_sha256:
        raise ValidationError("local package differs from frozen package SHA")
    local_hashes = _tree_hashes(local_root)
    if final_root.exists():
        archived_manifest = validate_conversation_package(final_root)
        if (
            archived_manifest["package_canonical_sha256"] != expected_package_sha256
            or _tree_hashes(final_root) != local_hashes
        ):
            raise IdempotencyConflict(f"final archive path contains different bytes: {final_root}")
        return local_hashes, "idempotent_noop"

    stage_root = final_root.parent / f".{final_root.name}.stage-{batch_id}"
    stage_root.mkdir(parents=True, exist_ok=True)
    for source in sorted(path for path in local_root.rglob("*") if path.is_file()):
        _copy_file_exact(source, stage_root / source.relative_to(local_root))
    staged_manifest = validate_conversation_package(stage_root)
    if (
        staged_manifest["package_canonical_sha256"] != expected_package_sha256
        or _tree_hashes(stage_root) != local_hashes
    ):
        raise ValidationError(f"archive stage verification failed: {stage_root}")
    if fault_at == "after_stage_verify":
        raise SimulatedArchiveFailure(str(stage_root))
    final_root.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(stage_root, final_root)
    except OSError as exc:
        raise ValidationError(f"atomic archive finalization failed: {final_root}") from exc
    final_manifest = validate_conversation_package(final_root)
    if (
        final_manifest["package_canonical_sha256"] != expected_package_sha256
        or _tree_hashes(final_root) != local_hashes
    ):
        raise ValidationError(f"final archive verification failed: {final_root}")
    return local_hashes, "created"


def _quote_yaml(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _render_locator(
    *,
    package_id: str,
    formal_ids: list[str],
    archive_relative_path: str,
    manifest_sha256: str,
    package_sha256: str,
    verified_at: str,
    retrieval_keys: list[str],
) -> str:
    formal_id_lines = (
        ["formal_ids:", *[f"  - {_quote_yaml(value)}" for value in formal_ids]]
        if formal_ids
        else ["formal_ids: []"]
    )
    retrieval_key_lines = (
        ["retrieval_keys:", *[f"  - {_quote_yaml(value)}" for value in retrieval_keys]]
        if retrieval_keys
        else ["retrieval_keys: []"]
    )
    lines = [
        "---",
        "type: raw_archive_locator",
        "subject: english",
        f"package_id: {_quote_yaml(package_id)}",
        *formal_id_lines,
        *retrieval_key_lines,
        "archive_volume: T9-Data",
        f"raw_archive_relpath: {_quote_yaml(archive_relative_path)}",
        f"raw_archive_manifest_sha256: {_quote_yaml(manifest_sha256)}",
        f"raw_archive_package_sha256: {_quote_yaml(package_sha256)}",
        f"archive_verified_at: {_quote_yaml(verified_at)}",
        "archive_status: verified",
        "---",
        "",
        "该页只保存已验真的数据盘相对定位；完整原始会话包保存在 T9-Data。",
        "",
    ]
    return "\n".join(lines)


def _parse_locator(text: str) -> dict[str, Any]:
    if not text.startswith("---\n") or "\n---\n" not in text[4:]:
        raise ValidationError("archive locator frontmatter is missing")
    frontmatter = text.split("\n---\n", 1)[0].splitlines()[1:]
    scalar: dict[str, str] = {}
    list_values: dict[str, list[str]] = {"formal_ids": [], "retrieval_keys": []}
    active_list: str | None = None
    for line in frontmatter:
        if line in {"formal_ids:", "retrieval_keys:"}:
            active_list = line[:-1]
            continue
        if active_list and line.startswith("  - "):
            list_values[active_list].append(json.loads(line[4:]))
            continue
        active_list = None
        if line in {"formal_ids: []", "retrieval_keys: []"}:
            scalar[line.split(":", 1)[0]] = []
            continue
        if ": " in line:
            key, value = line.split(": ", 1)
            scalar[key] = json.loads(value) if value.startswith('"') else value
    for key, values in list_values.items():
        if values:
            scalar[key] = values
    return scalar


def validate_archive_locator_binding(
    locator_path: Path,
    *,
    package_id: str,
    formal_ids: list[str],
    archive_relative_path: str,
    manifest_sha256: str,
    package_sha256: str,
    verified_at: str,
    retrieval_keys: list[str] | None = None,
    expected_locator_sha256: str | None = None,
) -> dict[str, Any]:
    """Reread one exact locator and verify every archive identity binding."""

    if locator_path.is_symlink() or not locator_path.is_file():
        raise ValidationError("archive locator must be a regular file")
    resolved = locator_path.resolve(strict=True)
    parsed = _parse_locator(resolved.read_text(encoding="utf-8"))
    required = {
        "type": "raw_archive_locator",
        "subject": "english",
        "package_id": package_id,
        "formal_ids": formal_ids,
        "archive_volume": "T9-Data",
        "raw_archive_relpath": archive_relative_path,
        "raw_archive_manifest_sha256": manifest_sha256,
        "raw_archive_package_sha256": package_sha256,
        "archive_verified_at": verified_at,
        "archive_status": "verified",
    }
    if retrieval_keys is not None:
        required["retrieval_keys"] = retrieval_keys
    for key, value in required.items():
        if parsed.get(key) != value:
            raise ValidationError(f"archive locator field mismatch: {key}")
    locator_sha256 = file_sha256(resolved)
    if (
        expected_locator_sha256 is not None
        and locator_sha256 != expected_locator_sha256
    ):
        raise ValidationError("archive locator SHA-256 mismatch")
    return {
        "locator_path": str(resolved),
        "locator_sha256": locator_sha256,
        "locator": parsed,
    }


def write_and_verify_locator(
    repo_root: Path,
    *,
    package_id: str,
    formal_ids: list[str],
    archive_relative_path: str,
    manifest_sha256: str,
    package_sha256: str,
    verified_at: str,
    retrieval_keys: list[str],
) -> tuple[Path, str]:
    locator_path = repo_root.resolve() / "wiki" / "raw_archives" / f"{package_id}.md"
    expected = _render_locator(
        package_id=package_id,
        formal_ids=formal_ids,
        archive_relative_path=archive_relative_path,
        manifest_sha256=manifest_sha256,
        package_sha256=package_sha256,
        verified_at=verified_at,
        retrieval_keys=retrieval_keys,
    )
    if locator_path.exists():
        existing = locator_path.read_text(encoding="utf-8")
        parsed = _parse_locator(existing)
        expected_parsed = _parse_locator(expected)
        comparable = {
            key: value for key, value in parsed.items() if key != "archive_verified_at"
        }
        comparable_expected = {
            key: value for key, value in expected_parsed.items() if key != "archive_verified_at"
        }
        if comparable != comparable_expected:
            raise IdempotencyConflict(f"archive locator already binds different evidence: {locator_path}")
    else:
        atomic_write_text(locator_path, expected)
    verification = validate_archive_locator_binding(
        locator_path,
        package_id=package_id,
        formal_ids=formal_ids,
        archive_relative_path=archive_relative_path,
        manifest_sha256=manifest_sha256,
        package_sha256=package_sha256,
        verified_at=verified_at,
        retrieval_keys=retrieval_keys,
    )
    return locator_path, verification["locator_sha256"]


def _formal_ids_by_package(
    writer_receipt: dict[str, Any],
    package_ids: list[str],
) -> dict[str, list[str]]:
    result = {package_id: [] for package_id in package_ids}
    for row in writer_receipt.get("action_results", []):
        assigned_id = row.get("assigned_id")
        if not assigned_id:
            continue
        evidence_refs = row.get("resolved_evidence", [])
        for ref in evidence_refs:
            package_id = ref.get("package_id") if isinstance(ref, dict) else None
            if package_id in result and assigned_id not in result[package_id]:
                result[package_id].append(str(assigned_id))
    return {key: sorted(values) for key, values in result.items()}


def _retrieval_keys_for_package(
    package_root: Path,
    formal_ids: list[str],
    *,
    include_unit_id: bool = True,
) -> list[str]:
    manifest = validate_conversation_package(package_root)
    source = load_json(package_root / "source.json").get("identity", {})
    values = {
        manifest["package_id"],
        manifest["study_date"],
        *formal_ids,
    }
    if isinstance(source, dict):
        for field in (
            "source_id",
            "article_id",
            "paragraph_id",
            "sentence_id",
            "knowledge_point_id",
            "question_id",
        ):
            value = source.get(field)
            if isinstance(value, str) and value.strip():
                values.add(value.strip())
        unit = source.get("unit_id")
        if include_unit_id and isinstance(unit, str) and unit.strip():
            values.add(unit.strip())
    return sorted(values)


def _historical_intent(intent: dict[str, Any]) -> bool:
    """Only the original, pre-destination-seal schema can use historical evidence."""
    return not {"package_bindings", "archive_root", "writer_receipt_path", "display_receipts"}.intersection(intent)


def _legacy_locator(archived: Path, result: dict[str, Any], verified_at: str) -> tuple[list[str], str]:
    """The only historical rendering difference is omission of the standalone unit ID."""
    keys = _retrieval_keys_for_package(archived, result["formal_ids"], include_unit_id=False)
    text = _render_locator(package_id=result["package_id"], formal_ids=result["formal_ids"],
                           archive_relative_path=result["archive_relative_path"],
                           manifest_sha256=result["archive_manifest_sha256"], package_sha256=result["package_sha256"],
                           verified_at=verified_at, retrieval_keys=keys)
    return keys, text


def resolve_archived_package_from_pointer(
    state_dir: Path,
    repo_root: Path,
    *,
    study_date: str,
    package_id: str,
    expected_package_sha256: str | None = None,
    expected_manifest_sha256: str | None = None,
) -> Path:
    """Resolve one exact local pointer -> locator -> archived package chain without scanning T9."""
    state_root = state_dir.resolve()
    repo = repo_root.resolve(strict=True)
    pointer_path = state_root / "archive-pointers" / study_date / f"{package_id}.json"
    if not pointer_path.is_file():
        raise ValidationError("exact archive pointer is missing")
    pointer = load_json(pointer_path)
    if (
        pointer.get("schema_version") != "english_archive_pointer_v1"
        or pointer.get("package_id") != package_id
        or (
            expected_package_sha256 is not None
            and pointer.get("package_sha256") != expected_package_sha256
        )
    ):
        raise ValidationError("exact archive pointer identity mismatch")
    locator_path = Path(str(pointer.get("archive_locator_path", ""))).resolve(strict=True)
    expected_locator = (repo / "wiki" / "raw_archives" / f"{package_id}.md").resolve(strict=True)
    if locator_path != expected_locator:
        raise ValidationError("exact archive pointer locator is not canonical")
    locator = _parse_locator(locator_path.read_text(encoding="utf-8"))
    relative_value = locator.get("raw_archive_relpath")
    relative = Path(str(relative_value or ""))
    archive_root = Path(str(pointer.get("archive_root", ""))).resolve(strict=True)
    if (
        locator.get("type") != "raw_archive_locator"
        or locator.get("subject") != "english"
        or locator.get("archive_volume") != "T9-Data"
        or locator.get("archive_status") != "verified"
        or locator.get("package_id") != package_id
        or ("locator_sha256" in pointer and pointer["locator_sha256"] != file_sha256(locator_path))
        or locator.get("raw_archive_package_sha256") != pointer.get("package_sha256")
        or not isinstance(locator.get("retrieval_keys"), list)
        or package_id not in locator.get("retrieval_keys", [])
        or study_date not in locator.get("retrieval_keys", [])
        or relative.is_absolute()
        or ".." in relative.parts
        or pointer.get("archive_relative_path") != relative.as_posix()
    ):
        raise ValidationError("exact archive locator binding mismatch")
    if "archive_receipt_sha256" in pointer:
        archive_path = Path(pointer["archive_receipt_path"])
        if (archive_path.parent != state_root / "receipts/archive" / study_date
                or file_sha256(archive_path) != pointer["archive_receipt_sha256"]):
            raise ValidationError("exact archive pointer receipt mismatch")
        receipt = load_json(archive_path)
        _verified_archive_intent(archive_path, receipt, Path(receipt["writer_receipt_path"]))
        results = [r for r in receipt["package_results"] if r["package_id"] == package_id]
        if (len(results) != 1 or receipt["archive_root"] != str(archive_root)
                or any(pointer.get(key) != value for key, value in _cleanup_evidence(results[0], archive_path).items())):
            raise ValidationError("exact archive pointer evidence mismatch")
    archived_root = (archive_root / relative).resolve(strict=True)
    try:
        archived_root.relative_to(archive_root)
    except ValueError as exc:
        raise ValidationError("exact archived package escapes its pointer root") from exc
    if archived_root.name != package_id:
        raise ValidationError("exact archived package terminal identity mismatch")
    manifest = validate_conversation_package(archived_root)
    if (
        manifest.get("package_id") != package_id
        or manifest.get("study_date") != study_date
        or manifest.get("package_canonical_sha256") != pointer.get("package_sha256")
        or file_sha256(archived_root / "manifest.json")
        != locator.get("raw_archive_manifest_sha256")
        or (
            expected_manifest_sha256 is not None
            and file_sha256(archived_root / "manifest.json") != expected_manifest_sha256
        )
    ):
        raise ValidationError("exact archived package bytes differ from pointer/locator")
    return archived_root


def _terminal_outcomes_from_writer(
    writer_receipt: dict[str, Any],
    package_ids: list[str],
) -> tuple[dict[str, str], dict[str, list[str]]]:
    dispositions: dict[str, str] = {}
    terminal_outcomes: dict[str, list[str]] = {}
    event_scope = (writer_receipt.get("authorization") or {}).get("learning_event_scope") or {}
    for package_id in package_ids:
        if event_scope.get("package_id") == package_id:
            # An authorization for one event never consumes the whole capture.
            dispositions[package_id] = "incomplete"
            terminal_outcomes[package_id] = ["incomplete"]
            continue
        rows = [
            row
            for row in writer_receipt.get("action_results", [])
            if any(
                isinstance(ref, dict) and ref.get("package_id") == package_id
                for ref in row.get("resolved_evidence", [])
            )
        ]
        if any(row.get("result") == "failed" for row in rows):
            dispositions[package_id] = "failed"
            terminal_outcomes[package_id] = ["failed"]
            continue
        if any(row.get("result") == "needs_user" for row in rows):
            dispositions[package_id] = "needs_user"
            terminal_outcomes[package_id] = ["needs_user"]
            continue
        completed = [row for row in rows if row.get("result") in {"applied", "skipped"}]
        if not completed:
            dispositions[package_id] = "incomplete"
            terminal_outcomes[package_id] = ["incomplete"]
            continue
        outcomes: set[str] = set()
        for row in completed:
            action_type = row.get("action_type")
            if action_type == "skip_duplicate":
                outcomes.add("duplicate")
            elif row.get("result") == "skipped":
                outcomes.add("already_current")
            elif action_type in {
                "master_bank_insert", "mastered_insert", "sentence_pattern_append",
                "review_exclusion_append", "review_reactivation_append",
            }:
                outcomes.add("created")
            elif action_type in {"master_bank_update", "sentence_pattern_merge"}:
                outcomes.add("updated")
            else:
                outcomes.add("curated")
        dispositions[package_id] = "completed"
        terminal_outcomes[package_id] = sorted(outcomes)
    recorded = writer_receipt.get("package_dispositions")
    if not isinstance(recorded, dict) or any(
        recorded.get(package_id) != dispositions[package_id]
        for package_id in package_ids
    ):
        raise ValidationError("writer receipt package dispositions do not match action results")
    return dispositions, terminal_outcomes


def _archive_intent(
    state_dir: Path,
    manifest: dict[str, Any],
    manifest_path: Path,
    writer_receipt_path: Path,
    *,
    volume: dict[str, Any],
    formal_ids: dict[str, list[str]],
    package_roots: dict[str, Path],
    completed_package_ids: list[str],
    retained_package_ids: list[str],
    display_closures: dict[str, dict[str, Any]],
    sentence_support_status: str,
    sentence_support_refresh: dict[str, Any] | None,
    sentence_support_closures: dict[str, dict[str, Any]],
) -> tuple[Path, dict[str, Any]]:
    path = (
        state_dir.resolve()
        / "archive-intents"
        / manifest["study_date"]
        / f"{manifest['batch_id']}.json"
    )
    existing = load_json(path) if path.exists() else None
    verified_at = existing.get("verified_at") if existing is not None else utc_now()
    if not isinstance(verified_at, str) or not verified_at:
        raise ValidationError("archive intent lacks a verification timestamp")
    writer_sha = file_sha256(writer_receipt_path)
    package_bindings = {}
    for record in manifest["package_documents"]:
        pid = record["package_id"]
        if pid not in completed_package_ids:
            continue
        root = package_roots[pid]
        relative = (volume["subject_root"] / manifest["study_date"] / pid).relative_to(volume["archive_root"])
        locator = dict(package_id=pid, formal_ids=formal_ids[pid], archive_relative_path=relative.as_posix(),
                       manifest_sha256=record["manifest_sha256"], package_sha256=record["package_sha256"],
                       verified_at=verified_at, retrieval_keys=_retrieval_keys_for_package(root, formal_ids[pid]))
        package_bindings[pid] = {
            "package_id": pid, "package_sha256": record["package_sha256"],
            "archive_root": str(volume["archive_root"]), "archive_relative_path": relative.as_posix(),
            "archive_manifest_sha256": record["manifest_sha256"], "tree_sha256": object_sha256(_tree_hashes(root)),
            "writer_receipt_path": str(writer_receipt_path), "writer_receipt_sha256": writer_sha,
            "locator_path": str(state_dir.resolve().parent / "wiki/raw_archives" / f"{pid}.md"),
            "locator_sha256": text_sha256(_render_locator(**locator)),
            "formal_ids": formal_ids[pid], "retrieval_keys": locator["retrieval_keys"],
            "display_asset_closure": display_closures[pid], "sentence_support_status": sentence_support_status,
            "sentence_support_closure": sentence_support_closures.get(pid), "local_path": record["path"],
        }
    binding = {
        "schema_version": "english_archive_intent_v1",
        "batch_id": manifest["batch_id"],
        "manifest_sha256": file_sha256(manifest_path),
        "writer_receipt_sha256": writer_sha,
        "writer_receipt_path": str(writer_receipt_path),
        "archive_root": str(volume["archive_root"]),
        "package_bindings": package_bindings,
        "completed_package_ids": completed_package_ids,
        "retained_package_ids": retained_package_ids,
        "display_closures": [display_closures[package_id] for package_id in completed_package_ids],
        "sentence_support_status": sentence_support_status,
        "sentence_support_refresh": sentence_support_refresh,
        "sentence_support_closures": (
            [
                sentence_support_closures[package_id]
                for package_id in completed_package_ids
            ]
            if sentence_support_status == "closed"
            else []
        ),
    }
    # The closure includes the original verification instant and the original
    # copy dispositions. Recreating it later with a fresh timestamp changes its
    # hash even when every displayed asset is identical.
    if existing is None or "display_receipts" in existing:
        binding["display_receipts"] = {
            pid: load_json(Path(display_closures[pid]["receipt_path"])) for pid in completed_package_ids
        }
    if existing is not None:
        comparable = {key: value for key, value in existing.items() if key != "verified_at"}
        comparable_binding = dict(binding)
        if "locator_policy" in existing or not _historical_intent(existing):
            comparable_binding["locator_policy"] = _LOCATOR_POLICY
        if _historical_intent(existing):
            # A historical intent has no destination. Never create a copy from
            # it. Require the exact final tree at the verified canonical path.
            prior_path = state_dir / "receipts/archive" / manifest["study_date"] / f"{manifest['batch_id']}.json"
            prior = load_json(prior_path) if prior_path.is_file() else None
            if path.is_symlink() or prior is not None and (
                    prior.get("archive_intent_sha256") != file_sha256(path)
                    or prior.get("archive_root") != binding["archive_root"]
                    or prior.get("writer_receipt_path") != str(writer_receipt_path)):
                raise ValidationError("legacy archive intent destination differs")
            for key in ("package_bindings", "archive_root", "writer_receipt_path"):
                comparable_binding.pop(key)
            sealed = {r["package_id"]: r for r in prior["package_results"]} if prior else {}
            for pid, result in package_bindings.items():
                final = volume["archive_root"] / result["archive_relative_path"]
                if (not final.is_dir() or final.resolve(strict=True) != final
                        or object_sha256(_tree_hashes(final)) != result["tree_sha256"]
                        or file_sha256(final / "manifest.json") != result["archive_manifest_sha256"]
                        or validate_conversation_package(final)["package_canonical_sha256"] != result["package_sha256"]):
                    raise ValidationError("historical intent requires the verified original archive copy")
                if "locator_policy" not in existing:
                    locator = Path(result["locator_path"])
                    keys, text = _legacy_locator(final, result, verified_at)
                    # Before the archive seal, the locator itself must match
                    # byte for byte. After it, the receipt pins those bytes.
                    legacy = (sealed.get(pid, {}).get("locator_sha256") == text_sha256(text) if prior else
                              locator.is_file() and not locator.is_symlink() and locator.read_bytes() == text.encode())
                    if legacy:
                        result.update(retrieval_keys=keys, locator_sha256=text_sha256(text))
        if sentence_support_status == "legacy_support_not_required":
            for key in (
                "sentence_support_status",
                "sentence_support_refresh",
                "sentence_support_closures",
            ):
                comparable.pop(key, None)
                comparable_binding.pop(key, None)
        if comparable != comparable_binding:
            raise IdempotencyConflict("archive intent already binds different committed evidence")
        return path, {**existing, "package_bindings": package_bindings}
    intent = {**binding, "locator_policy": _LOCATOR_POLICY, "verified_at": verified_at}
    atomic_write_json(path, intent)
    reopened = load_json(path)
    if reopened != intent:
        raise ValidationError("archive intent failed byte-stable reopen")
    return path, intent


def _cleanup_evidence(result: dict[str, Any], archive_path: Path) -> dict[str, Any]:
    """Preserve historical cleanup receipts while pinning every new link."""
    if "writer_receipt_sha256" not in result:
        return {}
    return {**{key: result[key] for key in ("writer_receipt_path", "writer_receipt_sha256",
                                            "locator_sha256", "archive_relative_path")},
            "archive_receipt_sha256": file_sha256(archive_path)}


def _display_cleanup_binding(package_result: dict[str, Any]) -> dict[str, Any]:
    closure = package_result.get("display_asset_closure")
    if not isinstance(closure, dict):
        raise ValidationError("archive package result lacks display asset closure")
    required = {
        "receipt_id",
        "receipt_path",
        "receipt_sha256",
        "formal_reference_scan_sha256",
        "stable_asset_count",
        "no_display",
    }
    if not required.issubset(closure):
        raise ValidationError("display asset closure binding is incomplete")
    support = package_result.get("sentence_support_closure")
    support_required = {
        "support_refresh_receipt_id",
        "support_refresh_receipt_path",
        "support_refresh_receipt_sha256",
        "index_snapshot_path",
        "index_snapshot_sha256",
        "support_key",
        "record_kind",
        "record_path",
        "record_sha256",
        "old_record_sha256",
        "new_record_sha256",
        "published_record_path",
        "published_record_sha256",
        "record_bytes",
        "resolved_formal_ids",
        "formal_locator_policy",
        "dependency_locator_sha256",
    }
    legacy_support = package_result.get("sentence_support_status") == "legacy_support_not_required"
    if not legacy_support and (
        not isinstance(support, dict) or not support_required.issubset(support)
    ):
        raise ValidationError("archive package result lacks sentence-support closure")
    binding = {
        "display_closure_receipt_id": closure["receipt_id"],
        "display_closure_receipt_path": closure["receipt_path"],
        "display_closure_receipt_sha256": closure["receipt_sha256"],
        "formal_reference_scan_sha256": closure["formal_reference_scan_sha256"],
        "stable_asset_count": closure["stable_asset_count"],
        "no_display": closure["no_display"],
    }
    if not legacy_support:
        assert isinstance(support, dict)
        binding.update({key: support[key] for key in sorted(support_required)})
    return binding


def _cleanup_local_package(
    state_dir: Path,
    local_root: Path,
    *,
    package_result: dict[str, Any],
    archive_receipt_path: Path,
    locator_path: Path,
    fault_at: str | None = None,
) -> tuple[Path, Path]:
    state_root = state_dir.resolve()
    local_root = local_root.resolve(strict=True)
    packages_root = state_root / "packages"
    try:
        relative = local_root.relative_to(packages_root)
    except ValueError as exc:
        raise ValidationError("local cleanup target is outside the package staging root") from exc
    if len(relative.parts) != 2 or relative.parts[1] != package_result["package_id"]:
        raise ValidationError("local cleanup target identity is invalid")
    display_verification = validate_display_asset_closure(
        state_root,
        state_root.parent,
        local_root,
        Path(str(package_result["display_asset_closure"]["receipt_path"])),
    )
    if display_verification != package_result["display_asset_closure"]:
        raise ValidationError("display asset closure changed before local cleanup")
    pointer_path = (
        state_root
        / "archive-pointers"
        / relative.parts[0]
        / f"{package_result['package_id']}.json"
    )
    cleanup_intent_path = (
        state_root
        / "cleanup-intents"
        / relative.parts[0]
        / f"{package_result['package_id']}.json"
    )
    cleanup_binding = {
        "schema_version": "english_archive_cleanup_intent_v1",
        "package_id": package_result["package_id"],
        "package_sha256": package_result["package_sha256"],
        "local_package_path": str(local_root),
        "archive_root": package_result["archive_root"],
        "archive_relative_path": package_result["archive_relative_path"],
        "archive_receipt_path": str(archive_receipt_path),
        "archive_receipt_sha256": file_sha256(archive_receipt_path),
        "locator_path": str(locator_path),
        "locator_sha256": file_sha256(locator_path),
        **_cleanup_evidence(package_result, archive_receipt_path),
        **_display_cleanup_binding(package_result),
        "pending_component": "cleanup",
        "cleanup_authorized": True,
    }
    if cleanup_intent_path.exists():
        cleanup_intent = load_json(cleanup_intent_path)
        comparable = {
            key: value for key, value in cleanup_intent.items()
            if key != "pointer_created_at"
        }
        if comparable != cleanup_binding:
            raise IdempotencyConflict("cleanup intent already binds different archive evidence")
    else:
        cleanup_intent = {**cleanup_binding, "pointer_created_at": utc_now()}
        atomic_write_json(cleanup_intent_path, cleanup_intent)
    if load_json(cleanup_intent_path) != cleanup_intent:
        raise ValidationError("cleanup intent failed durable reopen")
    if fault_at == "after_cleanup_intent":
        raise SimulatedArchiveFailure(str(cleanup_intent_path))
    pointer = {
        "schema_version": "english_archive_pointer_v1",
        "package_id": package_result["package_id"],
        "package_sha256": package_result["package_sha256"],
        "archive_root": package_result["archive_root"],
        "archive_relative_path": package_result["archive_relative_path"],
        "archive_receipt_path": str(archive_receipt_path),
        "archive_locator_path": str(locator_path),
        **_cleanup_evidence(package_result, archive_receipt_path),
        **_display_cleanup_binding(package_result),
        "pending_component": "cleanup",
        "created_at": cleanup_intent["pointer_created_at"],
    }
    if pointer_path.exists():
        if load_json(pointer_path) != pointer:
            raise IdempotencyConflict("archive pointer already binds different cleanup evidence")
    else:
        atomic_write_json(pointer_path, pointer)
    reopened = load_json(pointer_path)
    if reopened != pointer:
        raise ValidationError("archive pointer verification failed")
    if fault_at == "after_pointer":
        raise SimulatedArchiveFailure(str(pointer_path))
    receipt = load_json(archive_receipt_path)
    archive_root = Path(package_result["archive_root"])
    archived_root = archive_root / package_result["archive_relative_path"]
    if (not any({**row, "sentence_support_status": row.get("sentence_support_status", "legacy_support_not_required")}
                == package_result for row in receipt["package_results"])
            or file_sha256(archive_receipt_path) != cleanup_intent["archive_receipt_sha256"]
            or file_sha256(Path(receipt["archive_intent_path"])) != receipt["archive_intent_sha256"]
            or file_sha256(Path(receipt["writer_receipt_path"])) != receipt["writer_receipt_sha256"]
            or file_sha256(locator_path) != package_result["locator_sha256"]
            or load_json(cleanup_intent_path) != cleanup_intent
            or object_sha256(_tree_hashes(archived_root)) != package_result["tree_sha256"]
            or object_sha256(_tree_hashes(local_root)) != package_result["tree_sha256"]):
        raise ValidationError("archive evidence changed before cleanup")
    if package_result.get("sentence_support_status") == "closed":
        _, support = validate_sentence_support_refresh(
            state_root, manifest_path=state_root / "nightly" / relative.parts[0] / f"{receipt['batch_id']}.manifest.json",
            writer_receipt_path=Path(receipt["writer_receipt_path"]), package_id=package_result["package_id"],
        )
        if support != package_result.get("sentence_support_closure"):
            raise ValidationError("sentence-support closure changed before local cleanup")
    shutil.rmtree(local_root)
    if local_root.exists():
        raise ValidationError("local package cleanup did not complete")
    if fault_at == "after_local_delete":
        raise SimulatedArchiveFailure(str(local_root))
    cleanup_receipt_path = (
        state_root
        / "receipts"
        / "archive-cleanup"
        / relative.parts[0]
        / f"{package_result['package_id']}.json"
    )
    cleanup_receipt = {
        "schema_version": "english_archive_cleanup_receipt_v1",
        "status": "PASS",
        "package_id": package_result["package_id"],
        "package_sha256": package_result["package_sha256"],
        "archive_root": package_result["archive_root"],
        "pointer_path": str(pointer_path),
        "archive_receipt_path": str(archive_receipt_path),
        "locator_path": str(locator_path),
        **_cleanup_evidence(package_result, archive_receipt_path),
        **_display_cleanup_binding(package_result),
        "pending_component": None,
        "local_package_removed": True,
        "completed_at": utc_now(),
    }
    atomic_write_json(cleanup_receipt_path, cleanup_receipt)
    if load_json(cleanup_receipt_path) != cleanup_receipt:
        raise ValidationError("archive cleanup receipt failed durable reopen")
    return pointer_path, cleanup_receipt_path


def _resume_cleanup_after_local_delete(
    state_dir: Path,
    study_date: str,
    package_result: dict[str, Any],
    *,
    archive_receipt_path: Path,
) -> tuple[Path, Path]:
    state_root = state_dir.resolve()
    package_id = package_result["package_id"]
    pointer_path = state_root / "archive-pointers" / study_date / f"{package_id}.json"
    intent_path = state_root / "cleanup-intents" / study_date / f"{package_id}.json"
    if not pointer_path.is_file() or not intent_path.is_file():
        raise ValidationError("local package is absent without durable pointer and cleanup intent")
    pointer = load_json(pointer_path)
    intent = load_json(intent_path)
    if (
        pointer.get("schema_version") != "english_archive_pointer_v1"
        or pointer.get("package_id") != package_id
        or pointer.get("package_sha256") != package_result["package_sha256"]
        or pointer.get("archive_root") != package_result["archive_root"]
        or pointer.get("archive_relative_path") != package_result["archive_relative_path"]
        or pointer.get("archive_receipt_path") != str(archive_receipt_path)
        or pointer.get("archive_locator_path") != package_result["locator_path"]
        or intent.get("schema_version") != "english_archive_cleanup_intent_v1"
        or intent.get("package_id") != package_id
        or intent.get("package_sha256") != package_result["package_sha256"]
        or intent.get("archive_root") != package_result["archive_root"]
        or intent.get("archive_relative_path") != package_result["archive_relative_path"]
        or intent.get("archive_receipt_path") != str(archive_receipt_path)
        or intent.get("archive_receipt_sha256") != file_sha256(archive_receipt_path)
        or intent.get("locator_path") != package_result["locator_path"]
        or intent.get("locator_sha256") != file_sha256(Path(package_result["locator_path"]))
        or any(pointer.get(key) != value or intent.get(key) != value
               for key, value in _cleanup_evidence(package_result, archive_receipt_path).items())
        or any(
            pointer.get(key) != value or intent.get(key) != value
            for key, value in _display_cleanup_binding(package_result).items()
        )
        or pointer.get("pending_component") != "cleanup"
        or intent.get("pending_component") != "cleanup"
        or intent.get("cleanup_authorized") is not True
    ):
        raise ValidationError("cleanup resume evidence binding mismatch")
    cleanup_receipt_path = (
        state_root / "receipts" / "archive-cleanup" / study_date / f"{package_id}.json"
    )
    if not cleanup_receipt_path.exists():
        atomic_write_json(
            cleanup_receipt_path,
            {
                "schema_version": "english_archive_cleanup_receipt_v1",
                "status": "PASS",
                "package_id": package_id,
                "package_sha256": package_result["package_sha256"],
                "archive_root": package_result["archive_root"],
                "pointer_path": str(pointer_path),
                "archive_receipt_path": str(archive_receipt_path),
                "locator_path": package_result["locator_path"],
                **_cleanup_evidence(package_result, archive_receipt_path),
                **_display_cleanup_binding(package_result),
                "pending_component": None,
                "local_package_removed": True,
                "completed_at": utc_now(),
                "resumed_from_cleanup_intent": True,
            },
        )
    reopened_cleanup = load_json(cleanup_receipt_path)
    expected_cleanup = {
        "schema_version": "english_archive_cleanup_receipt_v1",
        "status": "PASS",
        "package_id": package_id,
        "package_sha256": package_result["package_sha256"],
        "archive_root": package_result["archive_root"],
        "pointer_path": str(pointer_path),
        "archive_receipt_path": str(archive_receipt_path),
        "locator_path": package_result["locator_path"],
        **_cleanup_evidence(package_result, archive_receipt_path),
        **_display_cleanup_binding(package_result),
        "pending_component": None,
        "local_package_removed": True,
    }
    if any(reopened_cleanup.get(key) != value for key, value in expected_cleanup.items()):
        raise ValidationError("cleanup resume receipt binding mismatch")
    if not isinstance(reopened_cleanup.get("completed_at"), str):
        raise ValidationError("cleanup resume receipt lacks completed_at")
    return pointer_path, cleanup_receipt_path


def _archive_publication_basis(receipt: dict[str, Any], cleaned_package_ids: list[str]) -> dict[str, Any]:
    return {
        "manifest_sha256": receipt["manifest_sha256"],
        "writer_receipt_sha256": receipt["writer_receipt_sha256"],
        "package_hashes": {
            row["package_id"]: {
                "package_sha256": row["package_sha256"],
                "archive_manifest_sha256": row["archive_manifest_sha256"],
                "tree_sha256": row["tree_sha256"],
                "display_receipt_sha256": row["display_asset_closure"]["receipt_sha256"],
                "support_hashes": {
                    key: value for key, value in (row.get("sentence_support_closure") or {}).items()
                    if key.endswith("_sha256")
                },
            }
            for row in receipt["package_results"]
        },
        "cleaned_package_ids": sorted(cleaned_package_ids),
    }


def _verified_archive_intent(archive_path: Path, receipt: dict[str, Any], writer_path: Path) -> dict[str, Any]:
    """Validate the seal independently of local staging or cleanup state."""
    state = archive_path.parents[3]
    batch = receipt.get("batch_id")
    day = archive_path.parent.name
    intent_path = state / "archive-intents" / day / f"{batch}.json"
    manifest_path = state / "nightly" / day / f"{batch}.manifest.json"
    core = {k: v for k, v in receipt.items() if k != "receipt_id"}
    if (archive_path.name != f"{batch}.json" or archive_path.is_symlink()
            or receipt.get("schema_version") != "english_package_archive_receipt_v2"
            or receipt.get("status") != "PASS" or receipt.get("local_cleanup_authorized") is not True
            or receipt.get("receipt_id") != "EN-ARCHIVE-" + object_sha256(core)[:16].upper()
            or receipt.get("writer_receipt_path") != str(writer_path)
            or receipt.get("writer_receipt_sha256") != file_sha256(writer_path)
            or receipt.get("manifest_sha256") != file_sha256(manifest_path)
            or receipt.get("archive_intent_path") != str(intent_path) or intent_path.is_symlink()
            or receipt.get("archive_intent_sha256") != file_sha256(intent_path)):
        raise ValidationError("archive receipt seal mismatch")
    intent = load_json(intent_path)
    results = receipt["package_results"]
    if (intent.get("schema_version") != "english_archive_intent_v1"
            or ("locator_policy" in intent or not _historical_intent(intent))
            and intent.get("locator_policy") != _LOCATOR_POLICY
            or any(intent.get(key) != receipt.get(key) for key in (
                "batch_id", "manifest_sha256", "writer_receipt_sha256", "verified_at",
                "retained_package_ids", "display_closures", "sentence_support_refresh", "sentence_support_closures"))
            or intent.get("completed_package_ids") != [r["package_id"] for r in results]):
        raise ValidationError("archive receipt differs from intent")
    if "package_bindings" in intent:
        if (intent.get("archive_root") != receipt.get("archive_root")
                or intent.get("writer_receipt_path") != str(writer_path)
                or set(intent["package_bindings"]) != set(intent["completed_package_ids"])):
            raise ValidationError("archive intent destination mismatch")
        for result in results:
            expected = intent["package_bindings"][result["package_id"]]
            if (not expected or any(result.get(k) != v for k, v in expected.items())
                    or result.get("archive_root") != receipt.get("archive_root")
                    or result.get("writer_receipt_sha256") != receipt["writer_receipt_sha256"]):
                raise ValidationError("archive package differs from intent")
    return intent


def _verify_archived_files(receipt: dict[str, Any], result: dict[str, Any], day: str) -> Path:
    root = Path(receipt["archive_root"])
    relative = Path(receipt["subject_relative_root"]) / day / result["package_id"]
    final = root / relative
    if (relative.is_absolute() or ".." in relative.parts or result["archive_root"] != str(root)
            or result["archive_relative_path"] != relative.as_posix() or final.resolve(strict=True) != final
            or result.get("verification") != "PASS"):
        raise ValidationError("archive package destination mismatch")
    manifest = validate_conversation_package(final)
    if (manifest["package_id"] != result["package_id"] or manifest["study_date"] != day
            or manifest["package_canonical_sha256"] != result["package_sha256"]
            or file_sha256(final / "manifest.json") != result["archive_manifest_sha256"]
            or object_sha256(_tree_hashes(final)) != result["tree_sha256"]):
        raise ValidationError("archived package evidence mismatch")
    if _retrieval_keys_for_package(final, result["formal_ids"]) != result["retrieval_keys"]:
        intent_path = Path(receipt["archive_intent_path"])
        intent = load_json(intent_path)
        keys, text = _legacy_locator(final, result, receipt["verified_at"])
        if (not _historical_intent(intent) or "locator_policy" in intent
                or file_sha256(intent_path) != receipt["archive_intent_sha256"]
                or result["retrieval_keys"] != keys or result["locator_sha256"] != text_sha256(text)):
            raise ValidationError("archived package retrieval keys differ from the sealed locator policy")
    return final


def _verify_result_locator(repo: Path, receipt: dict[str, Any], result: dict[str, Any], *,
                           restore_missing: bool = False) -> None:
    locator = repo.resolve() / "wiki/raw_archives" / f"{result['package_id']}.md"
    fields = {key: result[key] for key in ("package_id", "formal_ids", "archive_relative_path",
                                          "package_sha256", "retrieval_keys")}
    fields.update(manifest_sha256=result["archive_manifest_sha256"], verified_at=receipt["verified_at"])
    if result["locator_path"] != str(locator) or locator.is_symlink():
        raise ValidationError("archive locator path differs from package")
    if restore_missing and not locator.exists():
        if text_sha256(_render_locator(**fields)) != result["locator_sha256"]:
            raise ValidationError("missing archive locator cannot reproduce the sealed bytes")
        write_and_verify_locator(repo, **fields)
    validate_archive_locator_binding(locator, **fields, expected_locator_sha256=result["locator_sha256"])


def retry_archived_publication(
    state_dir: Path, repo_root: Path, writer_receipt: dict[str, Any], *,
    writer_receipt_path: Path, cleanup_local: bool | None = None,
    publication_runner: Callable[..., dict[str, Any]] | None = None,
    retry_publication: bool = False,
) -> dict[str, Any] | None:
    """Reopen an existing archive for local readback or explicit publication.

    The caller has validated the canonical writer closeout. Reconstructing the
    content basis also supports hooks written before that basis was stored.
    """
    day = writer_receipt_path.parent.name
    archive_path = state_dir / "receipts/archive" / day / f"{writer_receipt['batch_id']}.json"
    if not archive_path.is_file():
        return None
    receipt = load_json(archive_path)
    _verified_archive_intent(archive_path, receipt, writer_receipt_path)
    if (receipt.get("status") != "PASS" or receipt.get("batch_id") != writer_receipt["batch_id"]
            or receipt.get("manifest_sha256") != writer_receipt["manifest_sha256"]
            or receipt.get("writer_receipt_sha256") != file_sha256(writer_receipt_path)):
        raise ValidationError("archive publication writer binding mismatch")
    cleaned = []
    for row in receipt["package_results"]:
        archived = _verify_archived_files(receipt, row, day)
        _verify_result_locator(repo_root, receipt, row)
        if validate_display_asset_closure(
            state_dir, repo_root, archived, Path(row["display_asset_closure"]["receipt_path"])
        ) != row["display_asset_closure"]:
            raise ValidationError("archive publication display closure mismatch")
        if row.get("sentence_support_status") == "closed":
            _, support = validate_sentence_support_refresh(
                state_dir, manifest_path=state_dir / "nightly" / day / f"{receipt['batch_id']}.manifest.json",
                writer_receipt_path=writer_receipt_path, package_id=row["package_id"])
            if support != row["sentence_support_closure"]:
                raise ValidationError("archive publication sentence-support mismatch")
        cleanup = state_dir / "receipts/archive-cleanup" / day / f"{row['package_id']}.json"
        if cleanup.is_file():
            value = load_json(cleanup)
            if (value.get("status") != "PASS" or value.get("package_sha256") != row["package_sha256"]
                    or value.get("archive_receipt_path") != str(archive_path)
                    or value.get("local_package_removed") is not True
                    or Path(row["local_path"]).exists()):
                raise ValidationError("archive publication cleanup binding mismatch")
            _resume_cleanup_after_local_delete(state_dir, day, row, archive_receipt_path=archive_path)
            cleaned.append(row["package_id"])
    if cleanup_local is True and len(cleaned) != len(receipt["package_results"]):
        return None
    # An explicit retain-local closeout has a different stable publication basis.
    basis = _archive_publication_basis(receipt, [] if cleanup_local is False else cleaned)
    digest = object_sha256(basis)
    event_id = writer_receipt["receipt_id"] + ":closeout:" + digest[:24]
    target = state_dir / "publication" / f"{event_id}.json"
    if (retry_publication or publication_runner is not None) and target.is_file():
        previous = load_json(target)
        if (previous.get("event_id") != event_id or previous.get("schema_version") != "english_publication_hook_receipt_v1"
                or previous.get("archive_basis_sha256", digest) != digest):
            raise ValidationError("archive publication event binding mismatch")
    from .publication import complete_formal_closeout
    publication = complete_formal_closeout(repo_root, state_dir, writer_receipt,
        runner=publication_runner, retry_publication=retry_publication, archive_basis_sha256=digest)
    return {"schema_version": "english_archive_workflow_receipt_v1",
            "status": "PARTIAL" if receipt["retained_package_ids"] else ("COMPLETE" if len(cleaned) == len(receipt["package_results"]) else "ARCHIVE_VERIFIED"),
            "batch_id": receipt["batch_id"], "archive_receipt_path": str(archive_path),
            "archive_receipt_sha256": file_sha256(archive_path), "package_results": receipt["package_results"],
            "cleanup_results": [{"package_id": key, "status": "idempotent_noop"} for key in cleaned],
            "retained_package_ids": receipt["retained_package_ids"], "publication": publication,
            "local_quality": publication["local_quality"], "publication_only": retry_publication,
            "formal_write_count": 0}


def archive_committed_batch(
    state_dir: Path,
    repo_root: Path,
    *,
    manifest_path: Path,
    writer_receipt_path: Path,
    contract: VolumeContract = VolumeContract(),
    cleanup_local: bool = True,
    fault_at: str | None = None,
    publication_runner: Callable[..., dict[str, Any]] | None = None,
    retry_publication: bool = False,
) -> dict[str, Any]:
    volume = verify_volume_contract(contract)
    manifest_path = manifest_path.resolve(strict=True)
    writer_receipt_path = writer_receipt_path.resolve(strict=True)
    manifest = load_json(manifest_path)
    writer_receipt = load_json(writer_receipt_path)
    if manifest.get("schema_version") not in {
        "english_nightly_manifest_v2",
        "english_nightly_manifest_v3",
    }:
        raise ValidationError("archive requires a supported package manifest")
    if writer_receipt.get("batch_id") != manifest.get("batch_id"):
        raise ValidationError("writer receipt batch does not match archive manifest")
    if writer_receipt.get("mode") != "apply" or writer_receipt.get("status") not in {
        "APPLIED", "PARTIAL", "NO_ACTION",
    }:
        raise ValidationError("archive requires a successful committed formal writer receipt")
    if writer_receipt.get("package_sha256s") != manifest.get("package_sha256s"):
        raise ValidationError("writer receipt package binding mismatch")
    package_ids = list(manifest.get("package_ids", []))
    archive_receipt_path = (
        state_dir.resolve()
        / "receipts"
        / "archive"
        / manifest["study_date"]
        / f"{manifest['batch_id']}.json"
    )
    package_root_overrides: dict[str, Path] = {}
    prior_intent: dict[str, Any] | None = None
    if archive_receipt_path.exists():
        existing_archive_receipt = load_json(archive_receipt_path)
        prior_intent = _verified_archive_intent(archive_receipt_path, existing_archive_receipt, writer_receipt_path)
        if any(existing_archive_receipt.get(key) != str(volume[key]) for key in (
                "archive_root", "volume_name", "volume_uuid", "sentinel_sha256")) or (
                existing_archive_receipt.get("subject_relative_root") != contract.subject_relative_root.as_posix()):
            raise ValidationError("archive resume volume differs from the sealed destination")
        for row in existing_archive_receipt.get("package_results", []):
            if not isinstance(row, dict) or row.get("package_id") not in package_ids:
                continue
            relative = Path(str(row.get("archive_relative_path", "")))
            if relative.is_absolute() or ".." in relative.parts:
                raise ValidationError("archive resume package override path is unsafe")
            archived_root = (volume["archive_root"] / relative).resolve(strict=True)
            try:
                archived_root.relative_to(volume["subject_root"])
            except ValueError as exc:
                raise ValidationError("archive resume package override escapes subject root") from exc
            package_root_overrides[row["package_id"]] = archived_root
    else:
        prior = state_dir.resolve() / "archive-intents" / manifest["study_date"] / f"{manifest['batch_id']}.json"
        if prior.is_file():
            prior_intent = load_json(prior)
            if (prior.is_symlink()
                    or (not _historical_intent(prior_intent)
                        and prior_intent.get("archive_root") != str(volume["archive_root"]))
                    or prior_intent.get("writer_receipt_sha256") != file_sha256(writer_receipt_path)
                    or prior_intent.get("manifest_sha256") != file_sha256(manifest_path)):
                raise IdempotencyConflict("archive intent differs from writer or destination")
    validated_receipt, validated_manifest = validate_canonical_writer_closeout(
        state_dir,
        writer_receipt_path,
        expected_manifest_path=manifest_path,
        package_root_overrides=package_root_overrides,
    )
    if validated_receipt != writer_receipt or validated_manifest != manifest:
        raise ValidationError("canonical writer closeout reopen differs from loaded evidence")
    if retry_publication:
        publication_retry = retry_archived_publication(
            state_dir.resolve(), repo_root, writer_receipt, writer_receipt_path=writer_receipt_path,
            cleanup_local=cleanup_local, publication_runner=publication_runner, retry_publication=True)
        if publication_retry is not None:
            return publication_retry
    dispositions, terminal_outcomes = _terminal_outcomes_from_writer(
        writer_receipt, package_ids
    )
    completed_package_ids = [
        package_id for package_id in package_ids
        if dispositions.get(package_id) == "completed"
    ]
    retained_package_ids = [
        package_id for package_id in package_ids
        if package_id not in completed_package_ids
    ]
    formal_ids = _formal_ids_by_package(writer_receipt, package_ids)
    support_required_for_batch = sentence_support_required(manifest)
    sentence_support_status = (
        "closed" if support_required_for_batch else "legacy_support_not_required"
    )
    sentence_support_refresh: dict[str, Any] | None = None
    sentence_support_closures: dict[str, dict[str, Any]] = {}
    if support_required_for_batch:
        support_path = support_receipt_path(
            state_dir.resolve(), manifest["study_date"], manifest["batch_id"]
        )
        support_receipt, _ = validate_sentence_support_refresh(
            state_dir,
            manifest_path=manifest_path,
            writer_receipt_path=writer_receipt_path,
            receipt_path=support_path,
        )
        sentence_support_refresh = {
            "receipt_id": support_receipt["receipt_id"],
            "receipt_path": str(support_path.resolve(strict=True)),
            "receipt_sha256": file_sha256(support_path),
            "index_snapshot_path": support_receipt["index_snapshot_path"],
            "index_snapshot_sha256": support_receipt["index_snapshot_sha256"],
            "history_complete_through": support_receipt["history_complete_through"],
        }
        all_support_closures = sentence_support_closure_map(
            support_receipt, support_path
        )
        for package_id in completed_package_ids:
            closure = all_support_closures.get(package_id)
            if closure is None:
                raise ValidationError(
                    "completed package lacks sentence-support closure"
                )
            sentence_support_closures[package_id] = closure
    display_closures: dict[str, dict[str, Any]] = {}
    records_by_id = {
        record["package_id"]: record for record in manifest.get("package_documents", [])
    }
    for package_id in completed_package_ids:
        record = records_by_id.get(package_id)
        if record is None:
            raise ValidationError("completed package is absent from frozen manifest")
        package_root = package_root_overrides.get(package_id, Path(record["path"]))
        receipt_path = (
            state_dir.resolve()
            / "receipts"
            / "display-assets"
            / manifest["study_date"]
            / f"{package_id}.json"
        )
        if prior_intent is not None and not receipt_path.exists():
            snapshot = prior_intent.get("display_receipts", {}).get(package_id)
            expected = prior_intent.get("package_bindings", {}).get(package_id, {}).get("display_asset_closure", {})
            if (not isinstance(snapshot, dict) or snapshot.get("package_id") != package_id
                    or snapshot.get("package_sha256") != record["package_sha256"]
                    or expected.get("receipt_path") != str(receipt_path) or receipt_path.is_symlink()
                    or expected.get("receipt_sha256") != text_sha256(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")):
                raise ValidationError("missing display receipt lacks its original verified bytes")
            atomic_write_json(receipt_path, snapshot)
        if receipt_path.is_file():
            closure = validate_display_asset_closure(
                state_dir,
                repo_root,
                package_root,
                receipt_path,
                repair_missing=True,
            )
        else:
            receipt_path, _ = publish_display_assets(
                state_dir,
                repo_root,
                package_root,
                fault_at=(
                    fault_at
                    if fault_at in {
                        "after_stable_copy",
                        "after_markdown_write",
                        "after_display_receipt",
                    }
                    else None
                ),
            )
            closure = validate_display_asset_closure(
                state_dir,
                repo_root,
                package_root,
                receipt_path,
            )
        display_closures[package_id] = closure
    if fault_at == "after_display_assets":
        raise SimulatedArchiveFailure("display assets closed before archive")
    archive_intent_path, archive_intent = _archive_intent(
        state_dir,
        manifest,
        manifest_path,
        writer_receipt_path,
        volume=volume,
        formal_ids=formal_ids,
        package_roots={pid: package_root_overrides.get(pid, Path(records_by_id[pid]["path"]))
                       for pid in completed_package_ids},
        completed_package_ids=completed_package_ids,
        retained_package_ids=retained_package_ids,
        display_closures=display_closures,
        sentence_support_status=sentence_support_status,
        sentence_support_refresh=sentence_support_refresh,
        sentence_support_closures=sentence_support_closures,
    )
    verified_at = archive_intent["verified_at"]
    package_results: list[dict[str, Any]] = []
    if archive_receipt_path.exists():
        existing_receipt = load_json(archive_receipt_path)
        if (
            existing_receipt.get("status") != "PASS"
            or existing_receipt.get("batch_id") != manifest["batch_id"]
            or existing_receipt.get("manifest_sha256") != file_sha256(manifest_path)
            or existing_receipt.get("writer_receipt_sha256") != file_sha256(writer_receipt_path)
        ):
            raise IdempotencyConflict("existing archive receipt does not bind this committed batch")
        package_results = existing_receipt.get("package_results", [])
        if not support_required_for_batch:
            package_results = [
                {
                    **row,
                    "sentence_support_status": row.get("sentence_support_status")
                    or "legacy_support_not_required",
                }
                for row in package_results
            ]
        if [row.get("package_id") for row in package_results] != completed_package_ids:
            raise ValidationError("existing archive receipt package set mismatch")
        for result in package_results:
            expected = archive_intent["package_bindings"][result["package_id"]]
            if (any(result.get(k) != v for k, v in expected.items()
                    if k not in ("writer_receipt_path", "writer_receipt_sha256"))
                    or result.get("terminal_outcomes") != terminal_outcomes[result["package_id"]]):
                raise ValidationError("existing archive receipt package evidence mismatch")
            _verify_archived_files(existing_receipt, result, manifest["study_date"])
            _verify_result_locator(repo_root, existing_receipt, result, restore_missing=True)
            closure = display_closures.get(result["package_id"])
            if result.get("display_asset_closure") != closure:
                raise ValidationError("existing archive receipt display closure binding mismatch")
            if support_required_for_batch and (
                result.get("sentence_support_closure")
                != sentence_support_closures.get(result["package_id"])
            ):
                raise ValidationError("existing archive receipt sentence-support closure binding mismatch")
            if (
                result.get("sentence_support_status")
                or (
                    "legacy_support_not_required"
                    if not support_required_for_batch
                    else None
                )
            ) != sentence_support_status:
                raise ValidationError("existing archive receipt sentence-support status mismatch")
    else:
        for record in manifest.get("package_documents", []):
            if record["package_id"] not in completed_package_ids:
                continue
            local_root = Path(record["path"])
            if not local_root.is_dir():
                raise ValidationError("local package is missing before archive receipt creation")
            local_root = local_root.resolve(strict=True)
            final_root = (
                volume["subject_root"]
                / manifest["study_date"]
                / record["package_id"]
            )
            expected = archive_intent["package_bindings"][record["package_id"]]
            if final_root.exists():
                if (final_root.resolve(strict=True) != final_root or _tree_hashes(final_root) != _tree_hashes(local_root)
                        or validate_conversation_package(final_root)["package_canonical_sha256"] != record["package_sha256"]):
                    raise IdempotencyConflict("existing archive package differs from local bytes")
                tree_hashes, copy_status = _tree_hashes(final_root), "idempotent_noop"
            else:
                if prior_intent is not None and _historical_intent(prior_intent):
                    raise ValidationError("historical archive copy disappeared before verification")
                tree_hashes, copy_status = _stage_and_finalize_package(
                    local_root,
                    final_root,
                    batch_id=manifest["batch_id"],
                    expected_package_sha256=record["package_sha256"],
                    fault_at=fault_at,
                )
            archive_relpath = final_root.relative_to(volume["archive_root"]).as_posix()
            if (expected["tree_sha256"] != object_sha256(tree_hashes)
                    or expected["archive_manifest_sha256"] != file_sha256(final_root / "manifest.json")
                    or expected["archive_relative_path"] != archive_relpath):
                raise ValidationError("archive copy differs from intent")
            _verify_result_locator(repo_root, archive_intent, expected, restore_missing=True)
            package_results.append(
                {
                    **expected,
                    "terminal_outcomes": terminal_outcomes[record["package_id"]],
                    "copy_status": copy_status,
                    "verification": "PASS",
                }
            )
            if fault_at == "after_locator":
                raise SimulatedArchiveFailure(expected["locator_path"])
    receipt_core = {
        "schema_version": "english_package_archive_receipt_v2",
        "status": "PASS",
        "batch_id": manifest["batch_id"],
        "manifest_sha256": file_sha256(manifest_path),
        "writer_receipt_path": str(writer_receipt_path),
        "writer_receipt_sha256": file_sha256(writer_receipt_path),
        "archive_intent_path": str(archive_intent_path),
        "archive_intent_sha256": file_sha256(archive_intent_path),
        "archive_root": str(volume["archive_root"]),
        "volume_name": volume["volume_name"],
        "volume_uuid": volume["volume_uuid"],
        "sentinel_sha256": volume["sentinel_sha256"],
        "subject_relative_root": contract.subject_relative_root.as_posix(),
        "package_results": package_results,
        "retained_package_ids": retained_package_ids,
        "display_closures": [display_closures[package_id] for package_id in completed_package_ids],
        "sentence_support_status": sentence_support_status,
        "sentence_support_refresh": sentence_support_refresh,
        "sentence_support_closures": (
            [
                sentence_support_closures[package_id]
                for package_id in completed_package_ids
            ]
            if sentence_support_status == "closed"
            else []
        ),
        "verified_at": verified_at,
        "formal_write_count": 0,
        "local_cleanup_authorized": True,
    }
    receipt = {
        **receipt_core,
        "receipt_id": "EN-ARCHIVE-" + object_sha256(receipt_core)[:16].upper(),
    }
    if archive_receipt_path.exists():
        receipt = load_json(archive_receipt_path)
    else:
        atomic_write_json(archive_receipt_path, receipt)
    reopened_receipt = load_json(archive_receipt_path)
    if reopened_receipt != receipt:
        raise ValidationError("archive receipt did not reopen as PASS")
    _verified_archive_intent(archive_receipt_path, reopened_receipt, writer_receipt_path)
    if fault_at == "after_archive_receipt":
        raise SimulatedArchiveFailure(str(archive_receipt_path))

    cleanup_results: list[dict[str, Any]] = []
    if cleanup_local:
        if verify_volume_contract(contract) != volume:
            raise ValidationError("archive volume changed before local cleanup")
        for result in package_results:
            local_root = Path(result["local_path"])
            if not local_root.exists():
                pointer, cleanup_receipt_path = _resume_cleanup_after_local_delete(
                    state_dir,
                    manifest["study_date"],
                    result,
                    archive_receipt_path=archive_receipt_path,
                )
                cleanup_results.append(
                    {
                        "package_id": result["package_id"],
                        "status": "idempotent_noop",
                        "pointer_path": str(pointer),
                        "cleanup_receipt_path": str(cleanup_receipt_path),
                    }
                )
                continue
            pointer_path, cleanup_receipt_path = _cleanup_local_package(
                state_dir,
                local_root,
                package_result=result,
                archive_receipt_path=archive_receipt_path,
                locator_path=Path(result["locator_path"]),
                fault_at=fault_at,
            )
            cleanup_results.append(
                {
                    "package_id": result["package_id"],
                    "status": "cleaned",
                    "pointer_path": str(pointer_path),
                    "cleanup_receipt_path": str(cleanup_receipt_path),
                }
            )
    # All support/display/archive/cleanup evidence is now durable and verified.
    # Use only existing content/dependency hashes and cleanup membership; retries
    # do not gain a new publication identity from timestamps or copy status.
    publication_basis = _archive_publication_basis(receipt, [row["package_id"] for row in cleanup_results])
    from .publication import complete_formal_closeout
    publication = complete_formal_closeout(
        repo_root, state_dir.resolve(), writer_receipt, runner=publication_runner,
        archive_basis_sha256=object_sha256(publication_basis), retry_publication=retry_publication,
    )
    return {
        "schema_version": "english_archive_workflow_receipt_v1",
        "status": (
            "PARTIAL"
            if retained_package_ids
            else ("COMPLETE" if cleanup_local else "ARCHIVE_VERIFIED")
        ),
        "batch_id": manifest["batch_id"],
        "archive_receipt_path": str(archive_receipt_path),
        "archive_receipt_sha256": file_sha256(archive_receipt_path),
        "package_results": package_results,
        "cleanup_results": cleanup_results,
        "retained_package_ids": retained_package_ids,
        "publication": publication,
        "local_quality": publication["local_quality"],
        "formal_write_count": 0,
    }


def _protected_message_sequences(messages: list[dict[str, Any]], attachments: list[dict[str, Any]]) -> set[int]:
    """A solution can be linked from the attachment, the message, or both."""
    linked: dict[str, set[int]] = {}
    for row in messages:
        for ref in row.get("attachment_refs", []):
            linked.setdefault(ref, set()).add(row["sequence"])
    protected = set()
    for attachment in attachments:
        if attachment.get("role") not in PROTECTED_ROLES:
            continue
        sequences = linked.get(attachment.get("attachment_id"), set())
        if attachment.get("message_sequence") is not None:
            sequences.add(attachment["message_sequence"])
        if not sequences:
            # Package-level answer evidence has no reliable per-message boundary.
            return {row["sequence"] for row in messages}
        protected.update(sequences)
    return protected


def _protected_message_content(row: dict[str, Any]) -> bool:
    metadata = row.get("metadata") or {}
    blocks = metadata.get("original_content_blocks", [])
    if not isinstance(blocks, list):
        return True
    for part in (metadata, *blocks):
        if not isinstance(part, dict):
            return True
        if (part.get("answer_exposure") == "protected" or part.get("protected") is True
                or part.get("question_id") is not None or part.get("unlocked_question") is not None
                or part.get("source_kind") in ("question", "option", "explanation")
                or part.get("visibility") in ("protected", "hidden_until_review")
                or part.get("role") in (*PROTECTED_ROLES, "answer", "review_figure")):
            return True
    text = row["content"]
    return (
        contains_answer_signal(text) or cites_answer_analysis({"path": text})
        or bool(re.search(r"data:(?:image/|[^,\s]*;base64,)|!\[[^\]]*\]\(|<(?:image|img)\b", text, re.I))
    )


def _package_for_retrieval_key(repo: Path, key: str) -> str:
    """Search the local locator notes only. Never enumerate archive packages."""
    if not isinstance(key, str) or not key.strip() or key.strip() != key or re.fullmatch(r"\d{4}-\d{2}-\d{2}", key):
        raise ValidationError("archive lookup needs an exact retrieval key")
    if re.fullmatch(r"EN-PKG-[0-9]{8}-[A-F0-9]{16}", key):
        return key
    candidates = []
    for path in (repo / "wiki/raw_archives").glob("EN-PKG-*.md"):
        if path.is_symlink() or not re.fullmatch(r"EN-PKG-[0-9]{8}-[A-F0-9]{16}", path.stem):
            continue
        note = _parse_locator(path.read_text(encoding="utf-8"))
        keys = note.get("retrieval_keys")
        if isinstance(keys, list) and key in keys:
            candidates.append(path.stem)
    if len(candidates) != 1:
        raise ValidationError("archive retrieval key is absent or ambiguous")
    return candidates[0]


def reopen_archived_package(
    repo_root: Path,
    *,
    package_id: str | None = None,
    retrieval_key: str | None = None,
    message_sequences: list[int] | None = None,
    attachment_roles: list[str] | None = None,
    contract: VolumeContract = VolumeContract(),
) -> dict[str, Any]:
    """Reopen exact locators and ordinary prose. Exam answers require query_review's own scope."""
    if retrieval_key is not None:
        if package_id is not None:
            raise ValidationError("choose one archive lookup key")
        package_id = _package_for_retrieval_key(repo_root.resolve(), retrieval_key)
    if not isinstance(package_id, str) or not re.fullmatch(r"EN-PKG-[0-9]{8}-[A-F0-9]{16}", package_id):
        raise ValidationError("archive reopen requires an exact package_id")
    volume = verify_volume_contract(contract)
    locator_path = repo_root.resolve() / "wiki" / "raw_archives" / f"{package_id}.md"
    if locator_path.is_symlink() or not locator_path.is_file():
        raise ValidationError("exact raw archive locator note is missing")
    locator_text = locator_path.read_text(encoding="utf-8")
    locator = _parse_locator(locator_text)
    required = {
        "type": "raw_archive_locator",
        "subject": "english",
        "package_id": package_id,
        "archive_volume": "T9-Data",
        "archive_status": "verified",
    }
    for key, value in required.items():
        if locator.get(key) != value:
            raise ValidationError(f"raw archive locator field mismatch: {key}")
    relative_value = locator.get("raw_archive_relpath")
    if not isinstance(relative_value, str) or not relative_value:
        raise ValidationError("raw archive locator lacks relative path")
    relative = Path(relative_value)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValidationError("raw archive locator path is not safe relative data")
    archived_root = (volume["archive_root"] / relative).resolve(strict=True)
    try:
        archived_root.relative_to(volume["subject_root"])
    except ValueError as exc:
        raise ValidationError("raw archive locator escapes the English archive root") from exc
    if archived_root.name != package_id:
        raise ValidationError("raw archive locator terminal package identity mismatch")
    manifest = validate_conversation_package(archived_root)
    if manifest["package_id"] != package_id:
        raise ValidationError("archived package ID mismatch")
    if file_sha256(archived_root / "manifest.json") != locator.get("raw_archive_manifest_sha256"):
        raise ValidationError("archived manifest SHA does not match locator")
    if manifest["package_canonical_sha256"] != locator.get("raw_archive_package_sha256"):
        raise ValidationError("archived package SHA does not match locator")
    retrieval_keys = locator.get("retrieval_keys")
    formal_ids = locator.get("formal_ids")
    if (
        not isinstance(retrieval_keys, list)
        or not isinstance(formal_ids, list)
        or not all(isinstance(value, str) and value.strip() for value in formal_ids)
        or (retrieval_key is not None and retrieval_key not in retrieval_keys)
    ):
        raise ValidationError("archived package locator retrieval_keys are incomplete")
    if retrieval_keys != _retrieval_keys_for_package(archived_root, formal_ids):
        # The narrow, pre-unit-ID exception requires the original archive
        # seal. No arbitrary note can elect itself into historical handling.
        state = repo_root.resolve() / "intake"
        day = manifest["study_date"]
        pointer_path = state / "archive-pointers" / day / f"{package_id}.json"
        if not pointer_path.is_file() or pointer_path.is_symlink():
            raise ValidationError("historical locator requires its verified archive pointer")
        pointer = load_json(pointer_path)
        archive_path = Path(str(pointer.get("archive_receipt_path", "")))
        if (archive_path.parent != state / "receipts/archive" / day
                or resolve_archived_package_from_pointer(
                    state, repo_root, study_date=day, package_id=package_id,
                    expected_package_sha256=manifest["package_canonical_sha256"]) != archived_root):
            raise ValidationError("historical locator archive pointer mismatch")
        seal = load_json(archive_path)
        _verified_archive_intent(archive_path, seal, Path(seal["writer_receipt_path"]))
        rows = [r for r in seal["package_results"] if r["package_id"] == package_id]
        if len(rows) != 1 or _verify_archived_files(seal, rows[0], day) != archived_root:
            raise ValidationError("historical locator archive identity mismatch")
        _verify_result_locator(repo_root, seal, rows[0])

    from .current_unit import capture_identity_issue

    source = load_json(archived_root / "source.json").get("identity")
    protected_package = (
        not isinstance(source, dict)
        or source.get("answer_exposure") != "answer_free"
        or source.get("source_kind") not in ("article", "user_provided")
        or source.get("question_id") is not None
        or capture_identity_issue(source) is not None
    )
    selected_messages: list[dict[str, Any]] = []
    requested_sequences = [] if message_sequences is None else message_sequences
    if not isinstance(requested_sequences, list) or any(type(value) is not int or value < 1 for value in requested_sequences):
        raise ValidationError("message sequences must be positive integers")
    if requested_sequences:
        conversation = load_json(archived_root / "conversation.json")
        messages = conversation["messages"]
        for position, row in enumerate(messages, start=1):
            if type(row.get("sequence")) is not int or row["sequence"] != position:
                raise ValidationError("archived message sequence differs from its position")
        by_sequence = {row["sequence"]: row for row in messages}
        missing = [value for value in requested_sequences if value not in by_sequence]
        if missing:
            raise ValidationError(f"requested archived message sequences are missing: {missing}")
        protected_sequences = _protected_message_sequences(messages, manifest.get("attachments", []))
        for value in requested_sequences:
            row = by_sequence[value]
            protected = protected_package or value in protected_sequences or _protected_message_content(row)
            # A raw row can carry image bytes and unrelated text in host metadata.
            returned = not protected and bool(row["content"].strip())
            selected = {"sequence": value, "role": row["role"], "protected": protected, "content_returned": returned}
            if returned:
                selected["content"] = row["content"]
            selected_messages.append(selected)

    allowed_roles = {
        "question_image", "solution_image", "explanation_image",
        "user_work_image", "source_article_image", "other_attachment",
    }
    requested_roles = attachment_roles or []
    if any(role not in allowed_roles for role in requested_roles):
        raise ValidationError("requested archived attachment role is invalid")
    selected_attachments: list[dict[str, Any]] = []
    if requested_roles:
        for row in manifest.get("attachments", []):
            if row.get("role") not in requested_roles:
                continue
            protected = protected_package or row["role"] in PROTECTED_ROLES
            selected = {key: row[key] for key in ("attachment_id", "role", "message_sequence") if key in row}
            if not protected:
                selected.update({key: row[key] for key in ("path", "bytes", "sha256") if key in row})
                mime = row.get("mime_type")
                if isinstance(mime, str) and re.fullmatch(r"[\w.+-]+/[\w.+-]+", mime):
                    selected["mime_type"] = mime
                selected["archive_relative_path"] = (relative / row["path"]).as_posix()
            selected_attachments.append({**selected, "protected": protected, "content_returned": False})
    return {
        "schema_version": "english_archive_reopen_receipt_v1",
        "status": "PASS",
        "package_id": package_id,
        "package_sha256": manifest["package_canonical_sha256"],
        "manifest_sha256": file_sha256(archived_root / "manifest.json"),
        "locator_path": str(locator_path),
        "locator_sha256": file_sha256(locator_path),
        "archive_relative_path": relative.as_posix(),
        "retrieval_keys": retrieval_keys,
        "selected_messages": selected_messages,
        "selected_attachments": selected_attachments,
        "whole_volume_scanned": False,
        "formal_write_count": 0,
    }
