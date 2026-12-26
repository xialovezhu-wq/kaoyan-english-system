#!/usr/bin/env python3
"""Check the live CLI, runtime assets, schema discriminators and project instruction inventory."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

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


def tracked_violations(root: Path) -> list[str]:
    """Reject forced additions of ignored personal data and indirect Git entries."""
    entries = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=root)
    paths, errors = [], []
    for entry in entries.split(b"\0"):
        if entry:
            metadata, name = entry.split(b"\t", 1)
            mode, _, stage = metadata.split()
            if mode not in (b"100644", b"100755") or stage != b"0":
                errors.append("non-regular or unresolved Git entry: " + name.decode())
            paths.append(name)
    if not paths:
        return ["the public checkout has no tracked files"]
    result = subprocess.run(
        ["git", "-c", "core.excludesFile=/dev/null", "check-ignore", "-z", "--no-index", "--stdin"],
        cwd=root, input=b"\0".join(paths) + b"\0", capture_output=True,
    )
    if result.returncode not in (0, 1):
        raise ValueError("cannot compare tracked paths to repository exclusions")
    errors.extend("excluded file in public index: " + name.decode() for name in result.stdout.split(b"\0") if name)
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
