"""Byte locations for a single publisher question, without copying answers to practice data."""
from __future__ import annotations

import json
import mmap
import os
import re

from .errors import ValidationError
from .util import bytes_sha256


_HEADER = ("reference_id", "analysis_id", "visibility", "extraction_status", "year", "source_sha256")
_TOKEN = re.compile(
    rb'[ \r\n\t]*("(?:[^"\\\x00-\x1f]++|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*+"|'
    rb'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?|true|false|null|[][{}:,])'
)


def _locations(data):
    """Walk JSON delimiters and identifiers, skipping string bodies without decoding them.

    This also supports old, unindexed files with different indentation or escaped
    Unicode. The normal prepared read bypasses the structural scan entirely.
    """
    pos = 0
    header, questions, keys = {}, {}, {}

    def token():
        nonlocal pos
        match = _TOKEN.match(data, pos)
        if not match:
            raise ValidationError("invalid publisher JSON token")
        pos = match.end()
        return match.start(1), data[match.start(1)]

    def value(start, first, role=None):
        if first not in b"[{":
            if first in b"]}:," or role:
                raise ValidationError("invalid publisher JSON value")
            return
        is_object = first == ord("{")
        if role and is_object != (role != "questions"):
            raise ValidationError("invalid publisher JSON container")
        closing = ord("}") if is_object else ord("]")
        item_start, kind = token()
        seen = set()
        number = None
        while kind != closing:
            name = None
            if is_object:
                if kind != ord('"'):
                    raise ValidationError("invalid publisher field")
                if role:
                    name = json.loads(data[item_start:pos])
                    if name in seen:
                        raise ValidationError("duplicate publisher field")
                    seen.add(name)
                if token()[1] != ord(":"):
                    raise ValidationError("invalid publisher field separator")
                item_start, kind = token()
            child = ("question" if role == "questions" else
                     name if role == "record" and name in ("questions", "answer_key") else None)
            value(item_start, kind, child)
            span = [item_start, pos]
            if role == "record" and name in _HEADER:
                header[name] = span
            elif role == "answer_key":
                keys[name] = span
            elif role == "question" and name == "question_number":
                raw = data[item_start:pos]
                if not re.fullmatch(rb"[1-9][0-9]*", raw):
                    raise ValidationError("invalid publisher question number")
                number = raw.decode("ascii")
            _, kind = token()
            if kind == closing:
                break
            if kind != ord(","):
                raise ValidationError("invalid publisher value separator")
            item_start, kind = token()
            if kind == closing:
                raise ValidationError("trailing publisher separator")
        if role == "question":
            if not number or number in questions:
                raise ValidationError("publisher analysis lacks an exact question block")
            questions[number] = [start, pos]

    value(*token(), role="record")
    if data[pos:].strip() or set(header) != set(_HEADER):
        raise ValidationError("incomplete publisher analysis header")
    return dict(header=header, questions=questions, keys=keys, size=len(data))


def _parts(handle, layout, number):
    def read(span):
        start, end = span
        if (type(start) is not int or type(end) is not int or not 0 <= start < end <= layout["size"]):
            raise ValidationError("invalid publisher byte range")
        handle.seek(start)
        part = handle.read(end - start)
        if len(part) != end - start:
            raise ValidationError("truncated publisher byte range")
        return part

    return [*(read(layout["header"][name]) for name in _HEADER),
            read(layout["questions"][number]), read(layout["keys"][number])]


def _digest(parts):
    # Raw JSON values cannot contain an unescaped NUL. Bind the key together
    # with the whole question, never expose a guessable hash of a letter alone.
    return bytes_sha256(b"\x00".join(parts))


def publisher_ranges(path):
    """Preparation only. Commit each question with its header and matching key."""
    with path.open("rb", buffering=0) as handle:
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
            layout = _locations(data)
        if set(layout["questions"]) != set(layout["keys"]):
            raise ValidationError("publisher answer keys do not match the questions")
        layout["digests"] = {n: _digest(_parts(handle, layout, n)) for n in layout["questions"]}
        return layout


def read_question(path, number, layout):
    """Open only the designated fields and one question from a prepared file."""
    try:
        with path.open("rb", buffering=0) as handle:
            prepared = layout is not None
            if layout is None:
                with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    layout = _locations(data)
            if layout["size"] != os.fstat(handle.fileno()).st_size:
                raise ValidationError("publisher analysis length changed after preparation")
            parts = _parts(handle, layout, number)
            if prepared and _digest(parts) != layout["digests"][number]:
                raise ValidationError("publisher question changed after preparation")
            *metadata, question, answer = map(json.loads, parts)
            if not isinstance(question, dict) or question.get("question_number") != int(number):
                raise ValidationError("publisher analysis lacks an exact question block")
            return {**dict(zip(_HEADER, metadata, strict=True)), "questions": [question], "answer_key": {number: answer}}
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise ValidationError("publisher question or its locator is invalid") from exc
