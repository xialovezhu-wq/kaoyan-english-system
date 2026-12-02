from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import unicodedata
import fcntl
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo


LOCAL_ZONE = ZoneInfo("Asia/Shanghai")


@contextmanager
def exclusive_lock(path: Path, *, deadline: float | None = None) -> Iterator[Path]:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if deadline is None:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        else:
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError("local operation budget expired before lock acquisition")
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(min(0.01, max(0, deadline - time.monotonic())))
        yield path
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso_date(value: str) -> str:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=LOCAL_ZONE)
    return parsed.astimezone(LOCAL_ZONE).date().isoformat()


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def object_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def text_sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_sentence(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).split())


def _learner_ranges(message: Any, source_text: str):
    if not isinstance(message, dict) or message.get("role") != "user" or not isinstance(message.get("content"), str):
        return
    text = message["content"]
    start = 0
    for span in (text.split(source_text) if source_text else [text]):
        if re.search(r"(?m)^[ \t]{0,3}>", span):
            offset = 0
            for part in re.split(r"(\r?\n[ \t]*\r?\n)", span):
                prefix = re.split(r"(?m)^[ \t]{0,3}>", part, maxsplit=1)[0]
                if prefix.strip():
                    yield start + offset, start + offset + len(prefix)
                offset += len(part)
        elif span.strip():
            yield start, start + len(span)
        start += len(span) + len(source_text)


def learner_message_spans(message: Any, source_text: str = "") -> tuple[str, ...]:
    """Read learner-authored spans without treating a quoted source as their words."""
    return tuple(message["content"][a:b] for a, b in _learner_ranges(message, source_text))


def learner_quote_at(message: dict, source_text: str, quote: str, offset: int) -> bool:
    end = offset + len(quote)
    return (message["content"][offset:end] == quote
            and any(a <= offset and end <= b for a, b in _learner_ranges(message, source_text)))


def captured_reference_text(conversation: Path) -> str:
    path = conversation.with_name("source.json")
    if conversation.name != "conversation.json" or not path.is_file():
        return ""
    source = load_json(path)
    if source.get("schema_version") != "english_conversation_source_v1":
        return ""
    identity = source.get("identity")
    text = identity.get("source_sentence") if isinstance(identity, dict) else None
    return text if isinstance(text, str) and text.strip() else ""


def sentence_sha256(value: str) -> str:
    return text_sha256(normalize_sentence(value))


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def bytes_sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def normalize_item(value: str) -> str:
    return " ".join(value.strip().casefold().split())


def load_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def relative_or_absolute(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path.resolve())
