#!/usr/bin/env python3
"""Serve two views of a released writing lesson on the existing loopback review origin."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from threading import Lock
import time
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

REPO = Path(__file__).resolve().parents[1]
UI = REPO / "english_pipeline" / "article_web"
sys.path.insert(0, str(REPO))
from english_pipeline.article_figures import read_figure, reading_lookup_texts, SENTENCE_PAYLOAD
from english_pipeline.article_workspace import RUNTIME
from english_pipeline.errors import PipelineError, ValidationError
from english_pipeline.study_word_lookup import STUDY_WORD, open_study_word, words_in
from english_pipeline.util import object_sha256
from english_pipeline.writing_common import reading_surface_frequency
from english_pipeline.writing_workspace import projection
from scripts.writing_review_pair import evidence_lines, render_pair, REVIEW_STYLE, template_styles

HOST = "127.0.0.1"
PORT = 65213
ORIGIN = f"http://{HOST}:{PORT}"
POLICY = (
    "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'none'"
)
FREQUENCY_ASSETS = {
    "/reading-frequency.js": "text/javascript",
    "/reading-frequency.css": "text/css",
    "/writing-review-word.js": "text/javascript",
    "/writing-review-word.css": "text/css",
}
ROUTES = ("/overview", "/detail")


def assets():
    # Inline the existing CSS under the review origin's original style policy.
    return REVIEW_STYLE + "".join(
        f'<script defer src="{path}"></script>' if mime == "text/javascript" else
        "<style>" + (UI / path[1:]).read_text() + "</style>" for path, mime in FREQUENCY_ASSETS.items()
    )


class ReviewSource:
    """Cache a coherent pair, invalidating it on every native revision or access change."""
    def __init__(self, key, pages=None):
        if not isinstance(key, str) or not re.fullmatch(r"WRITING-[a-f0-9]{24}", key):
            raise ValidationError("The current writing session is unavailable")
        self.key = key
        self.pages = pages or {}
        if self.pages and set(self.pages) != set(ROUTES):
            raise ValidationError("Supply both writing review pages")
        self.styles = {}
        for route, path in self.pages.items():
            if not path.is_file() or path.suffix.lower() != ".html":
                raise ValidationError("Both pages must be existing HTML files")
            self.styles[route] = template_styles(path.read_text(), route)
        self.identity = {"service": "english-writing-review", "pages": {k: str(v) for k, v in self.pages.items()}}
        self.lock, self.cached, self.meta = Lock(), None, None

    def snapshot(self):
        with self.lock:
            meta = projection(REPO, RUNTIME, self.key, meta_only=True)
            if meta != self.meta:
                lesson = projection(REPO, RUNTIME, self.key)
                if lesson.get("entity_key") != self.key or any(lesson.get(k) != v for k, v in meta.items()):
                    raise ValidationError("The writing lesson changed during review")
                pair = render_pair(lesson, lambda digest: read_figure(RUNTIME, digest), assets(), self.styles)
                if projection(REPO, RUNTIME, self.key, meta_only=True) != meta:
                    raise ValidationError("The writing lesson changed during review")
                self.cached, self.meta = pair, meta
            return self.cached

    def health(self):
        return {**self.identity, "binding": self.snapshot()["binding"]}


def published_review_words(pair, action):
    """Resolve the exact word form only inside this revision's clicked, released section."""
    scopes = [name for name in ("correction", "draft", "sentence", "vocabulary") if name in action]
    if len(scopes) != 1 or set(action) != {"word", "binding", scopes[0]}:
        raise ValueError("invalid lookup scope")
    if action["binding"] != pair["binding"]["token"]:
        return ()
    scope = scopes[0]
    ident = action[scope]
    review = pair["review"]
    if scope == "draft":
        return words_in(next((d["text"] for d in review["drafts"] if d["id"] == ident), ""))
    if scope == "vocabulary":
        items = (review.get("question_vocabulary") or {}).get("items", [])
        return words_in(next((" ".join(v[k] for k in ("en", "zh", "label")) for v in items if v["id"] == ident), ""))
    if scope == "sentence":
        for material in review.get("materials", []):
            if material["id"] == ident:
                return words_in(" ".join([material["title"], material["body"], *evidence_lines(material)]))
    for card in review["cards"]:
        if scope == "correction":
            for row in card["corrections"]:
                if row["id"] == ident:
                    return words_in(" ".join([row["original"], row["replacement"], row["reason"],
                                              *row.get("evidence_lines", [])]))
        elif card["id"] == ident:
            parts = [card["title"], card["body"], *card.get("evidence_lines", [])]
            if model := card["model"]:
                parts.extend([model["sentence"], model["translation"]])
                parts.extend(v for n in model["nodes"] for v in (n["text"], n["translation"], n["role"]))
                parts.extend(e["label"] for e in model["edges"])
                # Native expanded examples and vocabulary belong to this figure alone.
                payload = next((s for s in SENTENCE_PAYLOAD.finditer(pair["pages"]["/overview"].decode())
                                if f'id="{model["root"]}-data"' in s.group(0)), None)
                if payload:
                    parts.extend(reading_lookup_texts(json.loads(payload.group(1))))
            return words_in(" ".join(s for s in parts if s))
    return ()


class ReviewHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if (self.headers.get("Host") != f"{HOST}:{PORT}"
                or self.headers.get("Origin") not in (None, ORIGIN)
                or self.headers.get("Sec-Fetch-Site") in ("same-site", "cross-site")):
            self.send_error(403)
            return
        url = urlsplit(self.path)
        if url.path == "/reading-frequency":
            try:
                params = parse_qs(url.query, strict_parsing=True, max_num_fields=1)
                if set(params) != {"form"} or len(params["form"]) != 1:
                    raise ValueError("invalid frequency request")
                data = reading_surface_frequency(REPO, params["form"][0])
            except ValueError:
                return self.reply(400, {"error": "invalid_form"})
            except (OSError, sqlite3.Error, PipelineError):
                return self.reply(503, {"error": "frequency_unavailable"})
            return self.reply(200, data)
        if self.path in FREQUENCY_ASSETS:
            return self.reply(200, (UI / self.path[1:]).read_bytes(), FREQUENCY_ASSETS[self.path])
        try:
            if self.path == "/health":
                return self.reply(200, self.server.source.health())
            if self.path in ROUTES:
                return self.reply(200, self.server.source.snapshot()["pages"][self.path], "text/html")
            if self.path == "/review":
                return self.reply(200, self.server.source.snapshot()["review"])
        except (OSError, ValueError, KeyError, TypeError, PipelineError):
            return self.reply(409, {"error": "scope_expired"})
        self.send_error(404)

    def reply(self, status, body, mime="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", POLICY)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/lookup-word":
            return self.reply(404, {"error": "unknown_route"})
        if (self.headers.get("Host") != f"{HOST}:{PORT}" or self.headers.get("Origin") != ORIGIN
                or self.headers.get("Sec-Fetch-Site") not in (None, "same-origin")
                or self.headers.get("Content-Type") != "application/json"):
            return self.reply(403, {"error": "origin_rejected"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 512:
                raise ValueError("invalid action size")
            request = json.loads(self.rfile.read(length))
            word = request["word"]
            if not isinstance(word, str) or not STUDY_WORD.fullmatch(word):
                raise ValueError("invalid word lookup")
            allowed = published_review_words(self.server.source.snapshot(), request)
        except (KeyError, TypeError, ValueError):
            return self.reply(400, {"error": "invalid_lookup"})
        except (OSError, PipelineError):
            return self.reply(409, {"error": "correction_unavailable"})
        if word not in allowed:
            return self.reply(409, {"error": "word_outside_correction"})
        if not open_study_word(word):
            return self.reply(503, {"error": "word_card_unavailable"})
        self.reply(200, {"opened": True})


def health():
    try:
        with urlopen(ORIGIN + "/health", timeout=1) as response:
            return json.load(response)
    except (URLError, TimeoutError, ConnectionResetError):
        return None


def start_review(key, pages=None):
    source = ReviewSource(key, pages)
    expected = source.health()
    observed = health()
    if observed is None:
        paths = [str(source.pages[route]) for route in ROUTES] if source.pages else []
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "serve", *paths, "--entity-key", key],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and observed is None:
            time.sleep(0.08)
            observed = health()
    if observed != expected:
        raise ValidationError("The local review origin is unavailable or is serving a different lesson or pair")
    return {"overview": ORIGIN + "/overview", "detail": ORIGIN + "/detail", "binding": expected["binding"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("start", "serve"))
    parser.add_argument("overview", type=Path, nargs="?")
    parser.add_argument("detail", type=Path, nargs="?")
    parser.add_argument("--entity-key")
    args = parser.parse_args()
    thread = os.getenv("CODEX_THREAD_ID")
    key = args.entity_key or (thread and "WRITING-" + object_sha256(thread)[:24])
    try:
        pages = {k: p.resolve(strict=True) for k, p in zip(ROUTES, (args.overview, args.detail)) if p}
        if args.operation == "serve":
            source = ReviewSource(key, pages)
            source.snapshot()
            with ThreadingHTTPServer((HOST, PORT), ReviewHandler) as server:
                server.source = source
                server.serve_forever()
            return
        print(json.dumps(start_review(key, pages)))
    except (OSError, TypeError, ValueError, KeyError, PipelineError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
