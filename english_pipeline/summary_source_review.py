"""Explicit raw-source review for teaching summaries, separate from formal intake."""
from __future__ import annotations

import json
import math
import mimetypes
import re
import subprocess
import wave
from datetime import datetime
from pathlib import Path
from typing import Any

from .errors import ValidationError
from .util import (atomic_write_json, bytes_sha256, captured_reference_text, file_sha256,
                   learner_message_spans, load_json, object_sha256)

REVIEW_SCHEMA = "english_summary_source_review_v1"
MEDIA_REVIEW_SCHEMA = "english_summary_media_review_v1"
SOURCE_KINDS = {"learner_dialogue", "learner_record", "assistant_explanation", "formal_advice",
                "previous_summary", "source_text", "media"}
_MESSAGE = re.compile(r"/messages/\d+(?:/content)?")
_LINES = re.compile(r"lines/(\d+)-(\d+)")


def _unread_ranges(ranges: list[tuple[int, int]], count: int, unit: str) -> list[str]:
    """Pages and lines are inclusive and one-based; time intervals are [start, end)."""
    unread = []
    offset = 0 if unit == "ms" else 1
    cursor = offset
    for start, end in sorted(ranges):
        if start > cursor:
            unread.append(f"{unit}/{cursor}-{start - offset}")
        cursor = max(cursor, end + offset)
    if cursor < count + offset:
        unread.append(f"{unit}/{cursor}-{count}")
    return unread


def _media_extent(path: Path, mime: str) -> tuple[str, int] | None:
    """Resolve a boundary from the original. Unavailable decoders never imply full coverage."""
    try:
        if mime == "application/pdf":
            from scripts.english_runtime_paths import pdf_pages
            return "pages", pdf_pages(path)
        if mime.startswith("image/"):
            try:
                from PIL import Image
            except ImportError:
                # A static PNG has one image. Other formats need a local decoder.
                raw = path.read_bytes()
                if (raw.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR") and b"IDAT" in raw
                        and b"acTL" not in raw and raw.endswith(b"IEND\xaeB\x60\x82")):
                    return "pages", 1
                return None
            with Image.open(path) as image:
                frames = getattr(image, "n_frames", 1)
                if frames == 1:
                    image.verify()
                return "pages", frames
        if mime in {"audio/wav", "audio/x-wav", "audio/vnd.wave"}:
            with wave.open(str(path), "rb") as audio:
                frames, rate = audio.getnframes(), audio.getframerate()
                if frames and rate:
                    audio.setpos(frames - 1)
                    if audio.readframes(1):
                        return "ms", (frames * 1000 + rate - 1) // rate
        elif mime.startswith(("audio/", "video/")):
            probe = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                                    "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                                   check=True, timeout=10, capture_output=True)
            duration = math.ceil(float(probe.stdout) * 1000)
            if duration > 0:
                return "ms", duration
    except (OSError, ImportError, ValueError, EOFError, OverflowError, SyntaxError, wave.Error, subprocess.SubprocessError):
        return None
    return None


def _unread_json(document: Any, pointers: list[str]) -> list[str]:
    """Report an untouched subtree once, descending only into partially read nodes."""
    read = set(pointers)
    ancestors = {p[:i] for p in read for i, ch in enumerate(p) if i and ch == "/"}
    unread = []
    todo = [("", document)]
    while todo:
        base, value = todo.pop()
        children = enumerate(value) if isinstance(value, list) else value.items()
        for name, child in children:
            key = base + "/" + str(name).replace("~", "~0").replace("/", "~1")
            if key in read:
                continue
            if key in ancestors and isinstance(child, (dict, list)):
                todo.append((key, child))
            else:
                unread.append(key)
    return unread


class SummarySourceReview:
    def __init__(self, repo: Path, manifest: dict[str, Any], document: dict[str, Any]):
        if (manifest.get("schema_version") != REVIEW_SCHEMA
                or manifest.get("purpose") != "explicit_summary_maintenance"
                or manifest.get("summary_input_sha256") != object_sha256(document)):
            raise ValidationError("raw summary review must bind the exact reviewed input")
        self.repo = repo
        self.review_id = object_sha256(manifest)
        self.input_sha256 = manifest["summary_input_sha256"]
        self.sources = {}
        self.contents = {}
        self.documents = {}
        self.package_dates = {}
        self.packages = {}
        self.media = {}
        self.media_receipts = {}
        self.reference_text = {}
        self.scope = manifest.get("scope", "partial")
        if self.scope not in ("partial", "full"):
            raise ValidationError("unknown original-source review scope")
        rows = []
        packages = []
        attachments = {}
        comparison_started = False
        for source in manifest.get("sources", []):
            if (not isinstance(source, dict) or not isinstance(source.get("kind"), str)
                    or source.get("kind") not in SOURCE_KINDS or not isinstance(source.get("path"), str)
                    or not isinstance(source.get("locators"), list)
                    or not isinstance(source.get("study_dates", []), list)
                    or any(not isinstance(d, str) for d in source.get("study_dates", []))
                    or any(not isinstance(x, str) for x in source["locators"])):
                raise ValidationError("review source requires a kind and reviewed locators")
            path = (repo / source["path"]).resolve(strict=True)
            if path in self.sources:
                raise ValidationError("duplicate review source")
            self.sources[path] = source
            row = self._coverage(path, source)
            rows.append(row)
            if source["kind"] == "learner_dialogue" and path.name == "conversation.json" and (
                    self.scope == "full" or (path.parent / "manifest.json").is_file()):
                original = self._package(path.parent)
                if (original["files"]["conversation.json"]["sha256"] != row["sha256"]
                        or original["package_id"] != path.parent.name):
                    raise ValidationError("reviewed conversation differs from its original package")
                self.package_dates[path] = original["study_date"]
                row["package_id"] = original["package_id"]
                packages.append(row["package_id"])
                attachments[path] = original.get("attachments", [])
            if self.scope == "full":
                if row["unread"] or row["unresolved"] or not row["read"]:
                    raise ValidationError("full source review has an unread or unresolved range")
                if source["kind"] in {"formal_advice", "previous_summary"}:
                    comparison_started = True
                elif comparison_started:
                    raise ValidationError("review original trajectories before formal advice and previous summaries")
                if source["kind"] == "learner_dialogue" and path not in self.package_dates:
                    raise ValidationError("full dialogue review needs the original conversation package")
        if not self.sources:
            raise ValidationError("raw summary review requires explicitly read original sources")
        by_path = dict(zip(self.sources, rows, strict=True))
        for path, row in by_path.items():
            if path in attachments:
                missing = []
                for attachment in attachments[path]:
                    item = by_path.get((path.parent / attachment["path"]).resolve())
                    if (not item or not item["read"] or item["unread"] or item["unresolved"]
                            or item["sha256"] != attachment["sha256"]):
                        missing.append(attachment["path"])
                if missing:
                    row["unread_attachments"] = missing
                    if self.scope == "full":
                        raise ValidationError("full review omits original package attachments")
        if self.scope == "full":
            inventory = manifest.get("package_ids")
            if (not packages or not isinstance(inventory, list) or any(not isinstance(p, str) for p in inventory)
                    or sorted(inventory) != sorted(packages) or len(set(packages)) != len(packages)
                    or any(row.get("package_id") not in packages for row in self.media.values())
                    or not any(r["kind"] == "formal_advice" for r in rows)):
                raise ValidationError("full review needs each declared original package once and a formal comparison")
        self.report = {"review_id": self.review_id, "scope": self.scope, "package_ids": packages,
                       "summary_input_sha256": manifest["summary_input_sha256"], "sources": rows}
        self.report["coverage_sha256"] = object_sha256(self.report)

    @staticmethod
    def prior_report(root: Path, manifest: dict[str, Any], document: dict[str, Any]) -> Path | None:
        identity = object_sha256(manifest)
        path = root / "source-reviews" / (identity + ".json")
        if not path.is_file():
            return None
        saved = load_json(path)
        digest = saved.pop("coverage_sha256", None)
        if (object_sha256(saved) != digest or saved.get("review_id") != identity
                or saved.get("summary_input_sha256") != object_sha256(document)):
            raise ValidationError("original-source review receipt does not match the completed input")
        return path

    def _package(self, root: Path) -> dict[str, Any]:
        from .packages import validate_conversation_package
        if root not in self.packages:
            self.packages[root] = validate_conversation_package(root)
        return self.packages[root]

    def _media_coverage(self, path: Path, source: dict[str, Any], mime: str) -> dict[str, Any]:
        """A separate direct-inspection receipt attests review, never learner performance."""
        row = {**{k: source[k] for k in ("path", "kind", "sha256")},
               "read": [], "unread": ["file"], "unresolved": source["locators"]}
        self.media[path] = row
        extent = _media_extent(path, mime)
        if extent:
            unit, count = extent
            row["unread"] = _unread_ranges([], count, unit)
        if "media_review" not in source or not extent:
            return row
        ref = source["media_review"]
        if (not isinstance(ref, dict) or set(ref) != {"path", "sha256"} or not isinstance(ref["path"], str)
                or path.parent.name != "attachments" or source["kind"] not in {"media", "source_text", "learner_record"}):
            raise ValidationError("reviewed media needs a separate inspection receipt for a sealed attachment")
        package_root = path.parent.parent
        package = self._package(package_root)
        match = [a for a in package["attachments"] if a["path"] == path.relative_to(package_root).as_posix()]
        if (len(match) != 1 or match[0]["sha256"] != row["sha256"] or "derivation" in match[0]
                or package["files"][match[0]["path"]]["sha256"] != row["sha256"]):
            raise ValidationError("media source does not match the sealed original attachment")
        try:
            receipt_path = (self.repo / ref["path"]).resolve(strict=True)
            if receipt_path.is_relative_to(package_root) or file_sha256(receipt_path) != ref["sha256"]:
                raise ValidationError("media inspection receipt is not independently bound")
            receipt = load_json(receipt_path)
            stamp = datetime.fromisoformat(receipt["reviewed_at"].replace("Z", "+00:00"))
        except (OSError, KeyError, AttributeError, TypeError, ValueError, OverflowError) as exc:
            raise ValidationError("invalid media inspection receipt") from exc
        expected = dict(schema_version=MEDIA_REVIEW_SCHEMA, purpose="explicit_summary_maintenance",
                        summary_input_sha256=self.input_sha256, package_id=package["package_id"],
                        package_sha256=package["package_canonical_sha256"], attachment_id=match[0]["attachment_id"],
                        source_sha256=row["sha256"], method="direct_inspection", locators=source["locators"])
        if (stamp.tzinfo is None or not isinstance(receipt.get("reviewer"), str) or not receipt["reviewer"].strip()
                or set(receipt) != {*expected, "reviewer", "reviewed_at"}
                or any(receipt[k] != v for k, v in expected.items()) or not source["locators"]):
            raise ValidationError("media inspection differs from the source, reviewer, purpose or reviewed ranges")
        ranges = []
        for locator in source["locators"]:
            position = re.fullmatch(unit + r"/([0-9]{1,15})-([0-9]{1,15})", locator)
            if not position:
                raise ValidationError("media review requires a page or time interval")
            start, end = map(int, position.groups())
            if not (0 <= start < end <= count if unit == "ms" else 1 <= start <= end <= count):
                raise ValidationError("media review range is outside the original")
            ranges.append((start, end))
        self.media_receipts[receipt_path] = ref["sha256"]
        row.update(read=source["locators"], unread=_unread_ranges(ranges, count, unit), unresolved=[],
                   package_id=expected["package_id"], attachment_id=expected["attachment_id"],
                   media_review_sha256=ref["sha256"], media_review_path=ref["path"])
        return row

    def _coverage(self, path: Path, source: dict[str, Any]) -> dict[str, Any]:
        """Record resolved declarations, never infer that parsing read every turn."""
        mime = mimetypes.guess_type(path.name)[0] or ""
        if path.parent.name == "attachments" and (path.parent.parent / "manifest.json").is_file():
            member = self._package(path.parent.parent)["files"].get("attachments/" + path.name, {})
            mime = member.get("mime_type") or mime
        if (source["kind"] == "media" or "media_review" in source or mime == "application/pdf"
                or mime.startswith(("image/", "audio/", "video/"))):
            if file_sha256(path) != source.get("sha256"):
                raise ValidationError("reviewed original media changed")
            return self._media_coverage(path, source, mime)
        raw = path.read_bytes()
        if bytes_sha256(raw) != source.get("sha256"):
            raise ValidationError("reviewed original source changed")
        try:
            self.contents[path] = raw.decode("utf-8")
        except UnicodeDecodeError:
            return self._media_coverage(path, source, mime)
        read, unresolved, ranges, turns = [], [], [], set()
        for locator in dict.fromkeys(source["locators"]):
            try:
                self.read_locator(path, locator)
            except ValidationError:
                # A legacy manifest can include unused stale locators. Report
                # those separately; citing one or claiming full review fails.
                unresolved.append(locator)
                continue
            read.append(locator)
            if match := _LINES.fullmatch(locator):
                ranges.append(tuple(map(int, match.groups())))
            if _MESSAGE.fullmatch(locator):
                turns.add(int(locator.split("/")[2]))
        unread = _unread_ranges(ranges, len(self.contents[path].splitlines()), "lines")
        if source["kind"] == "learner_dialogue":
            document = self._document(path)
            messages = document.get("messages") if isinstance(document, dict) else None
            if not isinstance(messages, list) or not messages:
                raise ValidationError("learner dialogue requires original messages")
            if unread:
                unread = [] if "/messages" in read else [
                    f"/messages/{i}" for i in range(len(messages)) if i not in turns]
        elif not ranges and path in self.documents and isinstance(self.documents[path], (dict, list)):
            unread = _unread_json(self.documents[path], read)
        return {**{k: source[k] for k in ("path", "kind", "sha256")},
                "read": read, "unread": unread, "unresolved": unresolved}

    def _document(self, path: Path) -> Any:
        if path not in self.documents:
            try:
                self.documents[path] = json.loads(self.contents[path])
            except ValueError as exc:
                raise ValidationError("review source is not a JSON document") from exc
        return self.documents[path]

    def check_previous(self, root: Path, pointer: dict[str, Any] | None) -> None:
        if self.scope == "full" and pointer:
            path = (root / "objects" / (pointer["sha256"] + ".json")).resolve()
            if self.sources.get(path, {}).get("kind") != "previous_summary":
                raise ValidationError("full review did not compare the current prior summary")

    def store(self, root: Path) -> Path:
        if (any(file_sha256(path) != row["sha256"] for path, row in self.sources.items())
                or any(file_sha256(path) != digest for path, digest in self.media_receipts.items())):
            raise ValidationError("reviewed original changed before publication")
        path = root / "source-reviews" / (self.review_id + ".json")
        if not path.exists():
            atomic_write_json(path, self.report)
        if load_json(path) != self.report:
            raise ValidationError("original-source review coverage changed")
        return path

    def read_locator(self, path: Path, locator: str) -> Any:
        if path in self.media:
            raise ValidationError("binary media locators cannot establish an original text quote")
        if path not in self.contents:
            self.contents[path] = path.read_text(encoding="utf-8")
        content = self.contents[path]
        match = _LINES.fullmatch(locator)
        if match:
            lines = content.splitlines()
            start, end = map(int, match.groups())
            if not 1 <= start <= end <= len(lines):
                raise ValidationError("review source line range is outside the original")
            return "\n".join(lines[start - 1:end])
        if not locator.startswith("/"):
            raise ValidationError("review source requires an exact JSON pointer or line range")
        try:
            value = self._document(path)
            for part in locator[1:].split("/"):
                if re.search(r"~(?![01])", part):
                    raise ValidationError("review source locator has an invalid JSON pointer escape")
                part = part.replace("~1", "/").replace("~0", "~")
                value = value[int(part)] if isinstance(value, list) and part.isdigit() else value[part]
            return value
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            raise ValidationError("review source locator does not resolve") from exc

    def validate_episode(self, episode: dict[str, Any], *, assertion: str | None = None) -> None:
        has_learner_evidence = False
        reference_only = False
        quoted_assertion = authored_assertion = False
        reviewed_dates = set()
        for ref in episode["evidence"]:
            if (not isinstance(ref, dict) or not isinstance(ref.get("path"), str)
                    or any(k in ref for k in ("pointer", "pointers", "snapshot_pointer"))):
                raise ValidationError("reviewed evidence requires a path and declared review locators")
            path = (self.repo / ref["path"]).resolve(strict=True)
            source = self.sources.get(path)
            if not source or ref.get("sha256") != source["sha256"]:
                raise ValidationError("summary cites an original outside its reviewed source manifest")
            locators = ref.get("locators", [])
            if not isinstance(locators, list) or ("locators" in ref and not locators):
                raise ValidationError("summary evidence requires explicit locators")
            locators = [*locators, *([ref["locator"]] if "locator" in ref else [])]
            if not locators or any(not isinstance(x, str) for x in locators):
                raise ValidationError("summary evidence requires explicit locators")
            if path in self.media:
                if ref.get("quote") or not set(locators) <= set(self.media[path]["read"]):
                    raise ValidationError("media evidence must cite an inspected range without a text quote")
                reference_only = True
                continue
            for locator in locators:
                if locator not in source["locators"]:
                    raise ValidationError("summary locator was not included in the explicit source review")
                value = self.read_locator(path, locator)
                text = ""
                if ref.get("quote") or assertion:
                    text = (value if isinstance(value, str) else value["content"]
                            if isinstance(value, dict) and isinstance(value.get("content"), str)
                            else json.dumps(value, ensure_ascii=False))
                if ref.get("quote") and ref["quote"] not in text:
                    raise ValidationError("summary quote does not occur at its original locator")
                if source["kind"] in {"learner_dialogue", "learner_record"} and _MESSAGE.fullmatch(locator):
                    message = self.read_locator(path, locator.removesuffix("/content"))
                    if not isinstance(message, dict) or message.get("role") != "user":
                        continue
                    reviewed_dates.update(source.get("study_dates", []))
                    if path not in self.reference_text:
                        self.reference_text[path] = captured_reference_text(path)
                    spans = learner_message_spans(message, self.reference_text[path])
                    if assertion:
                        owned = any(assertion in span for span in spans)
                        authored_assertion |= owned
                        quoted_assertion |= assertion in text and not owned
                    if spans == (message.get("content"),):
                        has_learner_evidence = True
                    elif spans and any(episode["first_attempt"] in part for part in spans):
                        has_learner_evidence |= not ref.get("quote") or any(ref["quote"] in part for part in spans)
                    else:
                        reference_only = True
                elif source["kind"] == "learner_record":
                    relative = path.relative_to(self.repo.resolve()) if path.is_relative_to(self.repo.resolve()) else path
                    is_reference = (path.name in {"source.json", "conversation.json", "manifest.json"}
                                    or relative.parts[:2] in {("raw", "articles"), ("raw", "protected"), ("raw", "reference_sources")})
                    reference_only |= is_reference
                    has_learner_evidence |= not is_reference
                    if not is_reference:
                        reviewed_dates.update(source.get("study_dates", []))
                    if assertion and assertion in text:
                        quoted_assertion |= is_reference
                        authored_assertion |= not is_reference
                elif source["kind"] == "source_text":
                    reference_only = True
                    quoted_assertion |= bool(assertion and assertion in text)
            if ref.get("study_date") and source.get("study_dates") and ref["study_date"] not in source["study_dates"]:
                raise ValidationError("summary must retain a reviewed original study date")
        if reviewed_dates and episode.get("study_date") not in reviewed_dates:
            raise ValidationError("summary must retain a reviewed original study date")
        if not has_learner_evidence:
            if reference_only:
                raise ValidationError("an external reference alone cannot establish a learner observation")
            raise ValidationError("formal advice or assistant explanation alone cannot establish a learner observation")
        if quoted_assertion and not authored_assertion:
            raise ValidationError("an external reference cannot confirm a claim without the learner's own assertion")
