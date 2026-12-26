#!/usr/bin/env python3
"""Read-only line broker for isolated, content-indexed trial checkouts."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import sys

PAGE = 250
BYTES = 18000


def pages(text, start, count):
    if not all(type(n) is int and n > 0 for n in (start, count)):
        raise ValueError("positive integer start and count required")
    lines = text.splitlines(keepends=True)
    first, stop = min(start - 1, len(lines)), min(start - 1 + count, len(lines))
    while first < stop:
        end, size = first, 0
        while end < min(stop, first + PAGE):
            chunk = len(lines[end].encode())
            if size + chunk > BYTES:
                break
            size += chunk
            end += 1
        if end == first:
            raise ValueError("single line exceeds byte limit")
        yield first + 1, end, "".join(lines[first:end])
        first = end


def read_page(root, index, args):
    name = args["path"]
    if not isinstance(name, str) or name not in index:
        raise ValueError("not an indexed file")
    rel = Path(name)
    if not rel.parts or rel.is_absolute() or str(rel) != name or {".git", ".."}.intersection(rel.parts):
        raise ValueError("a tracked relative path is required")
    path = root / rel
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("indirect source")
    raw = path.read_bytes()
    digest = sha256(raw).hexdigest()
    if index[name] != {"bytes": len(raw), "sha256": digest}:
        raise ValueError("source changed")
    text = raw.decode()
    total = len(text.splitlines())
    start, count = args.get("start", 1), args.get("lines", PAGE)
    page = next(pages(text, start, count), None)
    if page is None:
        return {"path": name, "start": start, "end": total, "total": total, "text": "", "next": None}
    lo, hi, body = page
    return {"path": name, "start": lo, "end": hi, "total": total, "text": body,
            "next": hi + 1 if hi < total else None}


def spec(name, properties, required):
    return {
        "name": name, "description": "Read indexed repository files. A non-null next is the next line cursor.",
        "annotations": {"readOnlyHint": True, "openWorldHint": False, "destructiveHint": False},
        "inputSchema": {"type": "object", "properties": properties, "required": required, "additionalProperties": False},
    }


TOOLS = [
    spec("list_files", {"prefix": {"type": "string"}, "recursive": {"type": "boolean"}}, []),
    spec("read_file", {"path": {"type": "string"}, "start": {"type": "integer", "minimum": 1},
                       "lines": {"type": "integer", "minimum": 1}}, ["path"]),
]


def call(root, index, name, args):
    if name == "list_files":
        prefix = args.get("prefix", "").strip("/")
        prefix = "" if prefix in ("", ".") else prefix + "/"
        result = {}
        for rel, meta in index.items():
            if rel.startswith(prefix):
                tail = rel[len(prefix):]
                if not args.get("recursive") and "/" in tail:
                    result[prefix + tail.split("/")[0] + "/"] = "dir"
                else:
                    result[rel] = meta["bytes"]
        return result
    if name != "read_file":
        raise ValueError("unknown tool")
    return read_page(root, index, args)


def serve(root, log, manifest):
    root = root.resolve(strict=True)
    index = json.loads(manifest.read_bytes())
    if log.is_symlink() or log.resolve().is_relative_to(root):
        raise ValueError("the receipt must be outside the trial tree")
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        method, params = message["method"], message.get("params", {})
        if method == "initialize":
            result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "work", "version": "2.0"}}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            name, args = params["name"], params.get("arguments", {})
            try:
                data = call(root, index, name, args)
                op = "read" if name == "read_file" else "list"
            except (ValueError, OSError, KeyError, TypeError):
                data, op = {"error": "request rejected"}, "denied"
            body = json.dumps(data, ensure_ascii=False, sort_keys=True)
            receipt = {"op": op, "args": args, "response_hash": sha256(body.encode()).hexdigest()}
            if op == "read":
                receipt.update({k: v for k, v in data.items() if k != "text"})
                receipt.update(source_hash=index[data["path"]]["sha256"], body_bytes=len(data["text"].encode()))
            elif op == "list":
                receipt.update(listed=sorted(data))
            else:
                receipt.update(name=name)
            with log.open("a", encoding="utf-8") as output:
                output.write(json.dumps(receipt, ensure_ascii=False) + "\n")
            result = {"content": [{"type": "text", "text": body}]}
        else:
            result = {}
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)


if __name__ == "__main__":
    serve(*map(Path, sys.argv[1:]))
