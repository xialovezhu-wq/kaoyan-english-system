#!/usr/bin/env python3
"""Describe and read-check English resources without learning or formal writes."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from english_pipeline.runtime_paths import (
    bridge_root, codex_home, exam_source_root, memory_runtime_root,
    storage_map_root, writing_source_root,
)
from english_pipeline.errors import PipelineError


RESOURCES = (
    "kaoyan-english-intensive-reading/scripts/english_skill.py",
    "kaoyan-english-intensive-reading/scripts/render_sentence_diagram.py",
    "kaoyan-english-intensive-reading/assets/sentence-diagram.html",
    "kaoyan-english-intensive-reading/assets/question-diagram.html",
    "kaoyan-english-intensive-reading/assets/reading-evidence.html",
    "kaoyan-english-intensive-reading/references/LICENSE-baoyu-format-markdown.txt",
)


def direct_path(path: Path) -> bool:
    """Reject redirected roots or parents, allowing Darwin's normal temp directories."""
    for part in [path, *path.parents]:
        if not part.is_symlink():
            continue
        if (sys.platform == "darwin" and str(part) in ("/var", "/tmp")
                and os.readlink(part) in ("private/" + part.name, "/private/" + part.name)):
            continue
        return False
    return True


def check_installed_resources(source: Path, installed: Path) -> dict:
    """Verify the executable assets independently of the user's installed-only skill text."""
    from english_pipeline.util import file_sha256

    differences = []
    for relative in RESOURCES:
        try:
            left, right = source / relative, installed / relative
            for base, member in ((source, left), (installed, right)):
                if (not direct_path(base) or member.resolve() != base.resolve() / relative or not member.is_file()
                        or member.stat().st_size == 0):
                    raise ValueError("missing or indirect resource")
            if file_sha256(left) != file_sha256(right):
                differences.append(relative)
        except (OSError, ValueError, RuntimeError):
            differences.append(relative)
    return {"status": "FAIL" if differences else "PASS",
            "checked": len(RESOURCES), "differences": differences}


def paths() -> dict:
    bridge = bridge_root()
    venv = bridge / ".venv-study-mcp/bin/python"
    return {"repo_root": str(ROOT), "state_root": str(ROOT / "intake"),
            "python": sys.executable, "codex_home": str(codex_home()),
            "skills_root": str(codex_home() / "skills"),
            "bridge_root": str(bridge),
            "bridge_python": str(venv) if venv.is_file() and os.access(venv, os.X_OK) else sys.executable,
            "storage_map_root": str(storage_map_root()),
            "memory_runtime_root": str(memory_runtime_root()),
            "exam_source_root": str(exam_source_root()),
            "writing_source_root": str(writing_source_root()),
            "writing_course_root": str(ROOT / "learning/writing-course-2027")}


def check() -> dict:
    locations = paths()
    resources = []

    def read(path: Path, category: str, *, required=True):
        row = {"path": str(path), "category": category, "required": required}
        try:
            if path.is_dir():
                next(path.iterdir(), None)
                row.update(available=True, kind="directory")
            else:
                with path.open("rb") as source:
                    data = source.read(65536)
                if path.suffix.lower() == ".pdf" and not data.startswith(b"%PDF-"):
                    raise ValueError("PDF header missing")
                row.update(available=True, kind="file", bytes=path.stat().st_size)
        except (OSError, ValueError) as exc:
            row.update(available=False, error=type(exc).__name__)
        resources.append(row)

    for relative in ("bank/master_bank.csv", "bank/mastered_items.csv", "bank/sentence_patterns.md",
                     "intake/personal-summary/teaching-preferences.md", "intake/personal-summary/current.json",
                     "intake/reading-preparation", "raw/articles/exam-reading-corpus",
                     "learning/writing-course-2027/course.json", "learning/writing-course-2027/questions.json",
                     "scripts/english_learning_pipeline.py", "scripts/capture_current_english.py",
                     "scripts/prepare_english_readings.py", "scripts/english_vocab_handoff.py",
                     "scripts/english_web_workflow.py"):
        read(ROOT / relative, "hot_resource")
    for relative in ("study_publication.py", "study_mcp.py", "study_visual_dispatch.py",
                     "scripts/study_material_preprocess.py"):
        read(bridge_root() / relative, "companion")
    for relative in ("storage_map.py", "cold_storage.py", "storage-map.sqlite3"):
        read(storage_map_root() / relative, "storage_locator")
    for path in sorted((ROOT / "learning/writing-course-2027").rglob("*")):
        if path.is_file():
            read(path, "writing_course")
    for path in sorted((ROOT / "schema/english_pipeline").glob("*.json")):
        read(path, "schema")
    for relative, key in (("raw/reference_sources/exam_pdf_manifest.json", "external_path"),
                          ("raw/writing_reference/manifest.json", "external_source_path")):
        path = ROOT / relative
        read(path, "source_manifest")
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            for source in document["sources"]:
                read(Path(source[key]), "original_pdf")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            resources.append({"path": str(path), "category": "source_manifest_content", "required": True,
                              "available": False, "error": type(exc).__name__})
    path = ROOT / "raw/reference_sources/syllabus_vocabulary/manifest.json"
    read(path, "source_manifest")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        read(Path(document["source_pdf"]), "original_pdf")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        resources.append({"path": str(path), "category": "source_manifest_content", "required": True,
                          "available": False, "error": type(exc).__name__})
    names = ("kaoyan-english-intensive-reading", "kaoyan-english-reading-intake",
             "kaoyan-english-daily-intake-curation", "kaoyan-english-vocab-export",
             "kaoyan-english-web-bundle", "kaoyan-english-web-return")
    for name in names:
        base = codex_home() / "skills" / name
        read(base / "SKILL.md", "installed_skill", required=False)
        for path in sorted((base / "references").glob("*.md")):
            read(path, "skill_reference", required=False)
    assets = ROOT / "codex-skill-sources"
    for relative in RESOURCES:
        bundled = assets / relative
        read(bundled if bundled.is_file() else codex_home() / "skills" / relative, "reader_resource")
    volume = {"available": False}
    try:
        from english_pipeline.cold_storage import ensure_output, PRODUCTION_COLD_ROOT
        from english_pipeline.archive import verify_volume_contract, VolumeContract
        ensure_output(PRODUCTION_COLD_ROOT)
        contract = verify_volume_contract(VolumeContract())
        volume = {"available": True, "root": str(contract["archive_root"]), "uuid": contract["volume_uuid"]}
    except (OSError, ValueError, RuntimeError, PipelineError) as exc:
        volume["error"] = str(exc)
    failed = [row for row in resources if row["required"] and not row["available"]]
    return {"schema": "english-runtime-check-v1", "status": "PASS" if not failed and volume["available"] else "UNAVAILABLE",
            "paths": locations, "resource_count": len(resources), "unavailable_count": len(failed),
            "resources": resources, "volume": volume, "formal_write_count": 0,
            "learning_event_write_count": 0, "model_call_count": 0}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("paths", "check"))
    args = parser.parse_args()
    try:
        result = paths() if args.command == "paths" else check()
    except (OSError, ValueError, PipelineError) as exc:
        result = {"status": "UNAVAILABLE", "error": str(exc), "formal_write_count": 0}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status", "PASS") == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
