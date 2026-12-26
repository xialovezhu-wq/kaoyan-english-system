"""Locate reviewable project instructions without reading private course content."""
from __future__ import annotations

from hashlib import sha256
import os
from pathlib import Path

LICENSE_FILE = "codex-skill-sources/kaoyan-english-intensive-reading/references/LICENSE-baoyu-format-markdown.txt"
LICENSE_DIGEST = "601839401f6ce68b7a8aec0f7ba247ab8ef0848113378220bec4b2615cc84ee7"

IGNORED = {".git", ".obsidian", ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules"}
PROSE = {".md", ".mdx", ".rst", ".mdc", ".txt", ".markdown", ".rules", ".prompt", ".adoc"}
RULE_DIRS = {
    ".cursor", ".agents", ".claude", ".codex", ".windsurf", ".clinerules", ".continue", ".roo",
    "skills", "prompts", "codex-skill-sources", "web-projects", "rules", "instructions",
}
SPEC_DIRS = {"docs", "doc", "spec", "specs", "specifications", "architecture", "design", "adr", "rfcs"}
PRIVATE_CONTENT = {"bank", "articles", "learning", "raw", "intake", "wiki", "review", "planning",
                   "tmp", "deferred-intake", "output", "exports"}
GUIDANCE = {
    "agents.md", "agents.override.md", "claude.md", "claude.local.md", "gemini.md", "skill.md",
    ".cursorrules", ".clinerules", ".windsurfrules", ".roorules", "copilot-instructions.md",
    "copilot-instructions", ".aider.conf.yml", ".aider.conf.yaml",
}


def is_instruction(path: Path) -> bool:
    parts = tuple(v.casefold() for v in path.parts)
    name, ext = parts[-1], path.suffix.casefold()
    if name in GUIDANCE or name.endswith((".instructions.md", ".agent.md", ".prompt.md",
                                         ".mdc", ".rules", ".prompt", ".skill", ".chatmode.md")):
        return True
    parents = set(parts[:-1])
    if parents.intersection({"rules", ".clinerules", "instructions"}) or parts[:2] in {
        (".github", "agents"), (".github", "chatmodes"), (".github", "prompts"),
    }:
        return True
    if name == "evals.json" and "evals" in parents:
        return True
    if parents & RULE_DIRS or parts[-2:] == ("agents", "openai.yaml"):
        return ext in PROSE | {".json", ".jsonl", ".yaml", ".yml", ".toml", ".xml", ""}
    if ext not in PROSE:
        return False
    if parents & SPEC_DIRS or name in {"architecture.md", "spec.md", "specification.md"}:
        return True
    if parts[:2] in {("wiki", k) for k in ("workflows", "operation_center", "tutor", "video")}:
        return True
    if name == "readme.md" and (parts[:2] == ("wiki", "study_vaults") or
            len(parts) == 3 and parts[0] == "raw" and parts[1] in {"audio", "articles", "notebooklm", "video", "web"}):
        return True
    if parts[0] in PRIVATE_CONTENT:
        return "开课提示词" in name
    if parts[0] == "requirements" and ext == ".txt":
        return False
    return not (parts[0] == "tests" and parents & {"golden", "fixtures"})


def _raise(exc):
    raise exc


def inventory(root: Path, skills_root: Path | None = None):
    def walk(base, prefix=""):
        if base.is_symlink():
            yield prefix or ".", base
            return
        if not base.exists():
            return
        for here, dirs, files in os.walk(base, followlinks=False, onerror=_raise):
            directory = Path(here)
            relative = directory.relative_to(base)
            blocked = set(IGNORED)
            if not prefix:
                if not relative.parts:
                    blocked.add("codex-skill-sources")
                if relative.as_posix() == "intake":
                    blocked.update({"memory", "nightly", "packages", "web-review", "events", "archive-pointers"})
                if relative.as_posix() == "wiki":
                    blocked.update({"memory", "raw_archives"})
                if relative.as_posix() == "raw":
                    blocked.update({"protected", "reference_sources", "writing_reference"})
                if relative.as_posix() == "raw/articles":
                    blocked.update(dirs)
            for name in sorted(files):
                local = directory / name
                logical = Path(prefix) / relative / name
                if is_instruction(logical):
                    if not local.is_symlink() and local.is_file():
                        if not local.stat().st_size:
                            continue
                        if logical.as_posix() == LICENSE_FILE and sha256(local.read_bytes()).hexdigest() == LICENSE_DIGEST:
                            continue
                    yield logical.as_posix(), local
            for name in dirs:
                local = directory / name
                logical = Path(prefix) / relative / name
                if local.is_symlink() and (name.casefold() in RULE_DIRS | SPEC_DIRS
                        or is_instruction(logical / "guide.md") and
                        (prefix or any(d.casefold() in RULE_DIRS | SPEC_DIRS | {".github"} for d in logical.parts))):
                    yield logical.as_posix(), local
            dirs[:] = sorted(set(dirs) - blocked)
    yield from walk(root)
    yield from walk(skills_root or root / "codex-skill-sources", "codex-skill-sources")
