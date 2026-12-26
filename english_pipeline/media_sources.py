"""Media evidence checks over immutable package metadata. Never open the named raw asset."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from .errors import ValidationError
from .util import load_json, normalize_sentence, sentence_sha256


_ORIGINALS = {"video": {"video"}, "audio": {"audio"}, "podcast": {"audio"},
              "subtitle": {"video", "audio"}, "subtitles": {"video", "audio"}}
_DERIVED = {"notebooklm", "notebooklm_summary", "nblm", "video_summary", "audio_summary",
            "video_notes", "audio_notes"}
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
    if not match or (kind in _ORIGINALS and medium not in _ORIGINALS[kind]) or source["source_id"] != sid:
        gaps.add("source.source_id")
    else:
        try:
            date.fromisoformat(match[2])
        except ValueError:
            gaps.add("source.source_id")
    if not isinstance(source.get("source_hash"), str) or not re.fullmatch("[0-9a-f]{64}", source["source_hash"]):
        gaps.add("source.source_hash")
    folders = _ORIGINALS.get(kind, {"video", "audio", "notebooklm"})
    if medium in folders:
        folders = {medium}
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
    if (not times or None in times or len({t[0] for t in times}) > 1
            or len({t[1] for t in times if len(t) == 2}) > 1):
        gaps.add("source.timestamp")
    return gaps


def validate_media_sentences(actions: list[dict[str, Any]], roots: dict[str, Path]) -> None:
    """Only new bank sentences need a verbatim original from one cited package."""
    cache = {}
    for action in actions:
        if action["action_type"] not in {"master_bank_insert", "master_bank_update"}:
            continue
        row = action.get("row", action.get("updates"))
        if "source_sentence" not in row:
            continue
        refs = action["_resolved_evidence"]
        cited = {ref["binding"]["package_id"] for ref in refs}
        for key in cited - cache.keys():
            source = load_json(roots[key] / "source.json")["identity"]
            cache[key] = source, media_gaps(source)
        if all(cache[key][1] is None for key in cited):
            continue
        for ref in refs:
            source, gaps = cache[ref["binding"]["package_id"]]
            original = ref["binding"]["pointer"] == "source.json#/identity/source_sentence"
            sentence = row["source_sentence"]
            if gaps is None:
                # An article may cite a media note as additional context.
                value = ref["value"]
                if "source_article" not in row:
                    if original and isinstance(value, str) and normalize_sentence(value) == normalize_sentence(sentence):
                        break
                elif row["source_article"] and row["source_article"] in (
                    source.get("source_article"), source.get("source_id"), source.get("reference_id")
                ):
                    text = value.get("content") if isinstance(value, dict) else value
                    if isinstance(text, str) and sentence in text:
                        break
            elif (original and ref["value"] == sentence and not gaps - {"source.title", "source.platform"}
                  and ("source_article" not in row or row["source_article"] == Path(source["wiki_path"]).name)):
                break
        else:
            raise ValidationError("media source_sentence requires a cited original, raw path, "
                                  "matching wiki filename and valid timestamp in the same package")
