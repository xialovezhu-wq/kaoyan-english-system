"""Immutable media metadata, read-only package checks and writer admission."""
from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from .errors import ValidationError
from .util import bytes_sha256, file_sha256, load_json, normalize_sentence, sentence_sha256


_ORIGINALS = {"video": {"video"}, "audio": {"audio"}, "podcast": {"audio"},
              "subtitle": {"video", "audio"}, "subtitles": {"video", "audio"}}
_NOTEBOOK = {"notebooklm", "notebooklm_summary", "nblm"}
_DERIVED = _NOTEBOOK | {"video_summary", "audio_summary", "video_notes", "audio_notes"}
_SOURCE_ID = re.compile(r"RAW-(VIDEO|AUDIO|NBLM)-([0-9]{8})-[0-9]{3}")
_POINT = re.compile(r"([0-9]+)(?::([0-5][0-9]))?(?::([0-5][0-9]))?([.,][0-9]+)?")
_INLINE = re.compile(r"^\[(-?[0-9][^\]\n]*|VISUAL_PENDING|待补充)\]\s*(.*)$", re.DOTALL)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _point(value: Any) -> Decimal | None:
    if type(value) in (int, float):
        number = Decimal(str(value))
        return number if number.is_finite() and number >= 0 else None
    match = _POINT.fullmatch(_text(value))
    if not match:
        return None
    first, minute, second, fraction = match.groups()
    total = Decimal(first)
    for part in (minute, second):
        if part is not None:
            total = total * 60 + int(part)
    return total + Decimal("0." + fraction[1:]) if fraction else total


def _time(value: Any, *, interval: bool = False) -> tuple[Decimal, ...] | None:
    if isinstance(value, str):
        parts = re.split(r"\s*(?:-->|[-–—])\s*", value.strip())
    elif isinstance(value, dict) and set(value) == {"start", "end"}:
        parts = [value["start"], value["end"]]
    else:
        parts = value if isinstance(value, list) else [value]
    if len(parts) == 1 and not interval and (point := _point(value)) is not None:
        return (point,)
    if len(parts) == 2:
        start, end = map(_point, parts)
        if start is not None and end is not None and start < end:
            return start, end
    return None


def _path(value: Any, folder: str) -> bool:
    return (isinstance(value, str) and value.startswith(folder + "/")
            and not any(c in value for c in ("\\", "\0", "\r", "\n"))
            and all(part.strip() == part and part not in {"", ".", ".."} for part in value.split("/")))


def media_gaps(source: dict[str, Any]) -> set[str] | None:
    """None denotes ordinary content. Diagnostics never change the submitted source."""
    kind = _text(source.get("source_kind")).casefold()
    sid = _text(source.get("source_id"))
    raw = _text(source.get("raw_path"))
    if (kind not in _ORIGINALS and kind not in _DERIVED
            and not sid.upper().startswith(("RAW-VIDEO-", "RAW-AUDIO-", "RAW-NBLM-"))
            and not raw.startswith(("raw/video/", "raw/audio/", "raw/notebooklm/"))):
        return None
    gaps = set()
    if (kind not in _ORIGINALS or source.get("summary_only") or source.get("is_summary")
            or _text(source.get("evidence_kind")).casefold() in {"summary", "notebooklm_summary"}):
        gaps.add("source.original_media")
    match = _SOURCE_ID.fullmatch(sid)
    medium = match[1].lower() if match else ""
    if (not match or (kind in _ORIGINALS and medium not in _ORIGINALS[kind])
            or (kind in _NOTEBOOK and medium != "nblm") or source["source_id"] != sid):
        gaps.add("source.source_id")
    else:
        try:
            date.fromisoformat(match[2])
        except ValueError:
            gaps.add("source.source_id")
    if not isinstance(source.get("source_hash"), str) or not re.fullmatch("[0-9a-f]{64}", source["source_hash"]):
        gaps.add("source.source_hash")
    folders = {"notebooklm"} if kind in _NOTEBOOK else _ORIGINALS.get(kind, {"video", "audio", "notebooklm"})
    medium_folder = "notebooklm" if medium == "nblm" else medium
    if medium_folder in folders:
        folders = {medium_folder}
    if not any(_path(source.get("raw_path"), "raw/" + folder) for folder in folders):
        gaps.add("source.raw_path")
    if not _path(source.get("wiki_path"), "wiki/video") or not source["wiki_path"].endswith(".md"):
        gaps.add("source.wiki_path")
    for key in ("title", "platform"):
        if _text(source.get(key)).casefold() in {"", "visual_pending", "待补充"}:
            gaps.add("source." + key)
    text = _text(source.get("source_sentence"))
    inline = _INLINE.fullmatch(text)
    if (inline[2].strip() if inline else text).casefold() in {"", "visual_pending", "待补充"}:
        gaps.add("source.source_sentence")
    if source.get("sentence_sha256") and source["sentence_sha256"] != sentence_sha256(text):
        gaps.add("source.sentence_sha256")
    times = _times(source, inline)
    if (not times or None in times or len({t[0] for t in times}) > 1
            or len({t[1] for t in times if len(t) == 2}) > 1):
        gaps.add("source.timestamp")
    return gaps


def _times(source: dict, inline: re.Match | None) -> list[tuple[Decimal, ...] | None]:
    times = [_time(source[key], interval=key == "timestamp_range")
             for key in ("timestamp", "timestamp_range") if key in source]
    if "start_seconds" in source or "end_seconds" in source:
        start, end = source.get("start_seconds"), source.get("end_seconds")
        if type(start) not in (float, int) or (end is not None and type(end) not in (float, int)):
            times.append(None)
        else:
            times.append(_time(start) if end is None else _time([start, end]))
    if inline:
        times.append(_time(inline[1]))
    return times


_CUE_CLOCK = r"(?:[0-9]+:)?[0-5][0-9]:[0-5][0-9][.,][0-9]{3}"
_CUE_TIMING = re.compile(rf"({_CUE_CLOCK})\s*-->\s*({_CUE_CLOCK})(?:\s+[a-zA-Z0-9_-]+:\S+)*")


def _matching_cue(track: str, quote: str, stamp: tuple[Decimal, ...]) -> tuple[Decimal, Decimal]:
    """Match one contiguous quote in one cue. Point timestamps use a half-open interval."""
    quote = normalize_sentence(quote)
    # Subtitle line wrapping can vary. Do not match a fragment inside another word.
    pattern = re.compile((r"(?<!\w)" if quote[0].isalnum() else "") + re.escape(quote)
                         + (r"(?!\w)" if quote[-1].isalnum() else ""))
    track = track.replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n[ \t]*\n+", track.strip()):
        lines = block.split("\n")
        if re.match(r"^(?:WEBVTT|NOTE|STYLE|REGION)(?:\s|$)", lines[0]):
            continue
        if "-->" not in lines[0]:
            lines = lines[1:]  # SRT index or WebVTT cue identifier.
        # A missing separator must not lend a later cue's text to an earlier timestamp.
        if len(lines) < 2 or any("-->" in line for line in lines[1:]):
            continue
        timing = _CUE_TIMING.fullmatch(lines[0].strip())
        cue = _time(list(timing.groups()), interval=True) if timing else None
        if (cue and cue[0] <= stamp[0] < cue[1] and stamp[-1] <= cue[1]
                and pattern.search(normalize_sentence(" ".join(lines[1:])))):
            return cue[0], cue[1]
    raise ValidationError("media quote does not match the cited subtitle time")


def check_package_media(repo_root: Path, package_root: Path, manifest: dict) -> dict:
    """Optional read-only check after the native package and receipt have passed."""
    data = (package_root / "source.json").read_bytes()
    if bytes_sha256(data) != manifest["files"]["source.json"]["sha256"]:
        raise ValidationError("media source changed after package validation")
    source = json.loads(data).get("identity")
    if not isinstance(source, dict) or source != manifest.get("source_identity", source):
        raise ValidationError("media identity differs from the packaged source")
    gaps = media_gaps(source)
    if gaps is None:
        raise ValidationError("package does not contain a media source")
    kind = _text(source.get("source_kind")).casefold()
    if kind in _NOTEBOOK and (
            not _text(source.get("source_id")).startswith("RAW-NBLM-")
            or not _path(source.get("raw_path"), "raw/notebooklm")):
        raise ValidationError("NotebookLM notes need their own source ID and raw collection")
    if gaps - {"source.title", "source.platform"}:
        raise ValidationError("media check needs the original source, quoted text, hash and consistent timestamps")

    result = _check_local_media(source, repo_root, require_assets=True)
    if result is None:
        raise ValidationError("media file is missing or unreadable")
    return result


def _check_local_media(source: dict, repo_root: Path | None, require_assets: bool) -> dict | None:
    """Both readers verify the same bytes. Only portable proposals can omit the raw collection."""
    if repo_root is None:
        if require_assets:
            raise ValidationError("media check needs a local repository root")
        return None
    raw = source["raw_path"]
    folder = "/".join(raw.split("/")[:2])
    assets = [(raw, source["source_hash"])]
    if "subtitle_path" in source or "subtitle_sha256" in source:
        subtitle = source.get("subtitle_path")
        if (not _path(subtitle, folder) or Path(subtitle).suffix.lower() not in {".srt", ".vtt"}
                or not re.fullmatch(r"[0-9a-f]{64}", _text(source.get("subtitle_sha256")))):
            raise ValidationError("media subtitle needs a local SRT/VTT path and its own SHA-256")
        assets.append((subtitle, source["subtitle_sha256"]))

    text = source["source_sentence"].strip()
    inline = _INLINE.fullmatch(text)
    quote = inline[2] if inline else text
    stamp = max(_times(source, inline), key=len)  # media_gaps checked each clock and their agreement.
    repo = repo_root.resolve()
    cue = None
    for name, expected in assets:
        try:
            path = (repo / name).resolve()
            if not path.is_relative_to(repo / folder):
                raise ValidationError("media file is outside its raw collection")
            if not path.exists() and not require_assets and len(assets) == 1:
                return None
            if not path.is_file():
                raise ValidationError("media file is missing or unreadable")
            if {Path(name).suffix.lower(), path.suffix.lower()} & {".srt", ".vtt"}:
                # Hash and inspect the same bytes, even if the path changes during the check.
                payload = path.read_bytes()
                if bytes_sha256(payload) != expected:
                    raise ValidationError("media subtitle differs from its frozen hash")
                cue = _matching_cue(payload.decode("utf-8-sig"), quote, stamp)
            elif file_sha256(path) != expected:
                raise ValidationError("media file differs from its frozen hash")
        except UnicodeDecodeError as exc:
            raise ValidationError("media timed text is not UTF-8") from exc
        except (OSError, RuntimeError) as exc:
            raise ValidationError("media file is missing or unreadable") from exc
    if cue is None and _text(source.get("source_kind")).casefold() in {"subtitle", "subtitles"}:
        raise ValidationError("subtitle source needs a timed text file")
    return {"status": "CUE_MATCHED" if cue else "RAW_BYTES_ONLY",
            "raw_bytes_verified": True, "quote_matched": bool(cue),
            "timestamp_seconds": [str(t) for t in stamp],
            "cue_seconds": [str(t) for t in cue] if cue else None}


def validate_media_sentences(
    actions: list[dict[str, Any]], roots: dict[str, Path], *, repo_root: Path | None = None,
    require_assets: bool = False,
) -> None:
    """All formal media actions need timed evidence. An unrelated summary cannot supply it."""
    cache = {}
    checked = set()
    for action in actions:
        if action["action_type"] == "skip_duplicate":
            continue
        refs = action["_resolved_evidence"]
        cited = {ref["binding"]["package_id"] for ref in refs}
        for key in cited - cache.keys():
            source = load_json(roots[key] / "source.json")["identity"]
            cache[key] = source, media_gaps(source)
        media = {key for key in cited if cache[key][1] is not None}
        if not media:
            continue
        row = action.get("row", action.get("updates", {}))
        sentence = row.get("source_sentence")
        if sentence is not None:
            # Prefer a matching article: another citation may simply discuss a video.
            article_match = False
            for ref in refs:
                key = ref["binding"]["package_id"]
                if key in media:
                    continue
                source, _ = cache[key]
                value = ref["value"]
                if "source_article" not in row:
                    article_match = (ref["binding"]["pointer"] == "source.json#/identity/source_sentence"
                                     and value == sentence)
                elif row["source_article"] in (source.get("source_article"), source.get("source_id"),
                                               source.get("reference_id")):
                    text = value.get("content") if isinstance(value, dict) else value
                    article_match = isinstance(text, str) and sentence in text
                if article_match:
                    break
            if article_match:
                continue
            media = {ref["binding"]["package_id"] for ref in refs
                     if ref["binding"]["package_id"] in media
                     and ref["binding"]["pointer"] == "source.json#/identity/source_sentence"
                     and ref["value"] == sentence
                     and ("source_article" not in row or row["source_article"] ==
                          Path(_text(cache[ref["binding"]["package_id"]][0].get("wiki_path"))).name)}
            if not media:
                raise ValidationError("media source_sentence needs an original and matching wiki filename")
        for key in media - checked:
            source, gaps = cache[key]
            if gaps - {"source.title", "source.platform"}:
                raise ValidationError("media action needs original evidence, a raw path and a valid timestamp")
            _check_local_media(source, repo_root, require_assets)
            checked.add(key)
