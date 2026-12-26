#!/usr/bin/env python3
"""Check the live CLI, runtime assets, schema discriminators and project instruction inventory."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from english_pipeline import backlog, packages, sentence_support
from english_pipeline.cli import build_parser
from english_pipeline.util import file_sha256, load_json
from scripts.context_paths import inventory
from scripts.english_runtime_paths import RESOURCES, check_installed_resources, direct_path

APPROVED = {}
READER_FILES = {"README.md": "2eebe87cf7228fb478144fa4506a947353c8965422a9b1b275a5bf114d71cf9d"}
SCHEMAS = {
    "conversation-package-v1": packages.PACKAGE_SCHEMA_VERSION,
    "conversation-source-v1": packages.SOURCE_SCHEMA_VERSION,
    "backlog-plan-v1": backlog.BACKLOG_PLAN_SCHEMA_VERSION,
    "backlog-global-gate-v1": backlog.BACKLOG_GATE_SCHEMA_VERSION,
    "sentence-support-proposal-v1": sentence_support.PROPOSAL_SCHEMA_VERSION,
    "sentence-support-preflight-receipt-v1": sentence_support.PREFLIGHT_SCHEMA_VERSION,
    "sentence-support-record-v1": sentence_support.RECORD_SCHEMA_VERSION,
    "sentence-support-index-v1": sentence_support.INDEX_SCHEMA_VERSION,
    "sentence-support-refresh-receipt-v1": sentence_support.RECEIPT_SCHEMA_VERSION,
}
COMMANDS = {
    "capture", "recover-segment-gate", "resolve-source", "query-learning-context",
    "validate-package", "validate-formal-receipt", "complete-article", "apply-nightly",
    "plan-local-intake", "author-local-day", "bind-local-actions", "export-publication-sources",
}


def verify(skills_root: Path | None = None, installed_root: Path | None = None, *, root=ROOT) -> dict:
    skills_root = skills_root or root / "codex-skill-sources"
    failures, files, readers = [], {}, {}
    if not direct_path(skills_root):
        failures.append("indirect skills root")
    else:
        try:
            for key, path in inventory(root, skills_root):
                if path.is_symlink() or not path.is_file():
                    failures.append("indirect or irregular instruction: " + key)
                    continue
                proof = {"bytes": path.stat().st_size, "sha256": file_sha256(path)}
                if READER_FILES.get(key) == proof["sha256"]:
                    readers[key] = proof
                    continue
                files[key] = proof
                if APPROVED.get(key) != proof["sha256"]:
                    failures.append("unmeasured instruction: " + key)
        except OSError as exc:
            failures.append(f"cannot verify instruction inventory: {exc}")
    failures.extend("missing measured instruction: " + k for k in APPROVED.keys() - files.keys())
    failures.extend("missing or changed reader entry: " + k for k in READER_FILES.keys() - readers.keys())
    for k in RESOURCES:
        path = skills_root / k
        if (not direct_path(path) or not path.is_file() or not path.stat().st_size):
            failures.append("missing or indirect reader resource: " + k)

    parser = build_parser()
    commands = set(next(a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction)))
    failures.extend("missing command: " + k for k in sorted(COMMANDS - commands))
    for name, version in SCHEMAS.items():
        try:
            path = root / "schema/english_pipeline" / (name + ".schema.json")
            spec = load_json(path)
            if (not direct_path(path) or "schema_version" not in spec["required"]
                    or spec["properties"]["schema_version"] != {"const": version}):
                failures.append("schema version mismatch: " + name)
        except (TypeError, KeyError, ValueError, OSError) as exc:
            failures.append(f"unreadable schema {name}: {exc}")
    if not (root / "schema/english_pipeline/learning-event-v1.schema.json").is_file():
        failures.append("missing learning-event-v1 schema")
    source_status = "FAIL" if failures else "PASS"
    installed = None
    if installed_root is not None:
        installed = check_installed_resources(skills_root, installed_root)
        failures.extend("installed asset differs: " + k for k in installed["differences"])
    return {
        "schema_version": "english_instruction_stack_validation_v3",
        "status": "FAIL" if failures else "PASS", "source_status": source_status,
        "instructions": files, "reader_files": readers, "bytes": sum(row["bytes"] for row in files.values()),
        "registered_commands": sorted(commands), "installed_runtime": installed,
        "failures": sorted(set(failures)), "model_call_count": 0, "formal_write_count": 0,
    }


def _learner_record(value) -> bool:
    from english_pipeline.learning_state import EVENT_SCHEMA
    from english_pipeline.personal_summary import SCHEMA as SUMMARY_SCHEMA

    kinds = {
        packages.PACKAGE_SCHEMA_VERSION, packages.SOURCE_SCHEMA_VERSION, packages.CONVERSATION_SCHEMA_VERSION,
        packages.PACKAGE_RECEIPT_SCHEMA_VERSION, packages.UNIT_RECEIPT_SCHEMA_VERSION, EVENT_SCHEMA, SUMMARY_SCHEMA,
        sentence_support.RECORD_SCHEMA_VERSION, sentence_support.INDEX_SCHEMA_VERSION,
    }
    stack = [value]
    while stack:
        obj = stack.pop()
        if isinstance(obj, list):
            stack.extend(obj)
        if not isinstance(obj, dict):
            continue
        schema = obj.get("schema_version")
        if isinstance(schema, str) and (schema in kinds or schema.startswith(
            ("english_archive_", "english_package_archive_", "english_nightly_manifest_", "english_apply_receipt_")
        )):
            return True
        if (obj.get("role") in ("user", "assistant") and "content" in obj
                or obj.get("learning_evidence") is True
                or {"work", "times", "phase", "revision", "item"} <= obj.keys()):
            return True
        stack.extend(obj.values())
    return False


def _private_payload(path: str, data: bytes) -> bool:
    """Content checks cover identifiable records and raw artifacts, not arbitrary prose."""
    from english_pipeline.constants import MASTER_HEADER, MASTERED_HEADER

    if b"\0" in data or data.startswith((b"%PDF-", b"PK\x03\x04", b"ID3")):
        return True
    try:
        text = data.decode("utf-8-sig").lstrip()
    except UnicodeDecodeError:
        return True
    if text.partition("\n")[0].rstrip("\r") in (",".join(MASTER_HEADER), ",".join(MASTERED_HEADER)):
        return True
    example = path.startswith("examples/") and path.endswith(".json")
    if not text.startswith(("[", "{")):
        return example
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        if example:
            return True
        for line in text.splitlines():
            if line.lstrip().startswith("{"):
                try:
                    if _learner_record(json.loads(line)):
                        return True
                except json.JSONDecodeError:
                    continue
        return False
    if example and not (isinstance(value, dict) and (
        value.get("example_only") is True
        or value.get("synthetic") is True and value.get("learning_evidence") is False
    )):
        return True
    return _learner_record(value)


def _unpublishable_blobs(root: Path, index: dict[bytes, bytes]) -> list[str]:
    # Inspect the bytes in the index, even if the working copy has since changed.
    if not index:
        return []
    errors = []
    with subprocess.Popen(["git", "cat-file", "--batch"], cwd=root,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as reader:
        # One object at a time bounds memory and avoids blocked duplex pipes on large indexes.
        for name, oid in index.items():
            reader.stdin.write(oid + b"\n")
            reader.stdin.flush()
            found, kind, length = reader.stdout.readline().split()
            if kind != b"blob" or found != oid:
                raise ValueError("invalid Git blob response")
            blob = reader.stdout.read(int(length))
            if reader.stdout.read(1) != b"\n":
                raise ValueError("truncated Git blob response")
            if _private_payload(name.decode(), blob):
                errors.append("unapproved material in public index: " + name.decode())
        reader.stdin.close()
        if reader.wait():
            raise ValueError("cannot inspect the public index")
    return errors


def tracked_violations(root: Path) -> list[str]:
    """Reject forced additions of ignored personal data and indirect Git entries."""
    entries = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=root)
    paths, errors, blobs = [], [], {}
    for entry in entries.split(b"\0"):
        if entry:
            metadata, name = entry.split(b"\t", 1)
            mode, oid, stage = metadata.split()
            if mode not in (b"100644", b"100755") or stage != b"0":
                errors.append("non-regular or unresolved Git entry: " + name.decode())
            else:
                blobs[name] = oid
            paths.append(name)
    if not paths:
        return ["the public checkout has no tracked files"]
    # A large ignored set can fill both pipes while Git is still reading.
    # Spool only names, without decoding or reinterpreting path separators.
    with TemporaryFile() as names:
        for path in paths:
            names.write(path + b"\0")
        names.seek(0)
        result = subprocess.run(
            ["git", "-c", "core.excludesFile=/dev/null", "check-ignore", "-z", "--no-index", "--stdin"],
            cwd=root, stdin=names, capture_output=True,
        )
    if result.returncode not in (0, 1):
        raise ValueError("cannot compare tracked paths to repository exclusions")
    excluded = set(result.stdout.split(b"\0")) - {b""}
    errors.extend("excluded file in public index: " + name.decode() for name in sorted(excluded))
    errors.extend(_unpublishable_blobs(root, {p: oid for p, oid in blobs.items() if p not in excluded}))
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skills-root", type=Path)
    parser.add_argument("--installed-root", type=Path)
    parser.add_argument("--tracked", action="store_true", help="Check the public Git index before release.")
    args = parser.parse_args()
    result = verify(args.skills_root, args.installed_root)
    if args.tracked:
        result["failures"].extend(tracked_violations(ROOT))
        if result["failures"]:
            result["status"] = result["source_status"] = "FAIL"
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result["status"] != "PASS")


if __name__ == "__main__":
    raise SystemExit(main())
