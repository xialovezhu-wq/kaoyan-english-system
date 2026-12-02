#!/usr/bin/env python3
"""Serve the two pages of a writing review on one local browser origin."""

import argparse
from html import unescape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

REPO = Path(__file__).resolve().parents[1]
UI = REPO / "english_pipeline" / "article_web"
sys.path.insert(0, str(REPO))
from english_pipeline.article_figures import SENTENCE_PAYLOAD
from english_pipeline.errors import PipelineError
from english_pipeline.study_word_lookup import STUDY_WORD, open_study_word, words_in
from english_pipeline.writing_common import reading_surface_frequency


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
FREQUENCY_LINKS = (b'<link rel="stylesheet" href="/reading-frequency.css">'
                   b'<script defer src="/reading-frequency.js"></script>')

OVERVIEW_LOOKUP_LINKS = (b'<link rel="stylesheet" href="/writing-review-word.css">'
                         b'<script defer src="/writing-review-word.js"></script>')


class CorrectionText(HTMLParser):
    def __init__(self, correction_id):
        super().__init__()
        self.correction_id = correction_id
        self.matching = False
        self.field = None
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag == "details":
            attributes = dict(attrs)
            self.matching = attributes.get("id") == self.correction_id and "draft-reason" in attributes.get("class", "").split()
        elif self.matching and tag in ("summary", "p"):
            self.field = tag
            self.text.append(" ")

    def handle_endtag(self, tag):
        if tag == "details":
            self.matching = False
            self.field = None
        elif tag == self.field:
            self.field = None

    def handle_data(self, data):
        if self.matching and self.field:
            self.text.append(data)


def published_review_words(document, action):
    """Allow a clicked word only from the named visible lesson section."""
    scopes = [name for name in ("correction", "draft", "sentence") if name in action]
    if len(scopes) != 1 or set(action) != {"word", scopes[0]}:
        raise ValueError("invalid lookup scope")
    scope = scopes[0]
    identifier = action[scope]
    if not isinstance(identifier, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,79}", identifier):
        raise ValueError("invalid lookup scope")
    if scope == "correction":
        parser = CorrectionText(identifier)
        parser.feed(document)
        parser.close()
        return words_in("".join(parser.text))

    if scope == "draft":
        pattern = r'<p class="review-draft" data-draft="' + re.escape(identifier) + r'"[^>]*>(.*?)</p>'
    else:
        pattern = r'<article id="' + re.escape(identifier) + r'"[^>]*>(.*?)</article>'
    matches = re.findall(pattern, document, re.S)
    if len(matches) != 1:
        return ()
    content = matches[0]
    figures = [json.loads(payload)["sentence"] for payload in SENTENCE_PAYLOAD.findall(content)]
    visible = re.sub(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", " ", content, flags=re.S)
    visible = unescape(re.sub(r"<[^>]*>", " ", visible))
    return words_in(" ".join([visible, *figures]))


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
        if self.path == "/health":
            body = json.dumps(self.server.identity).encode()
            mime = "application/json"
        elif self.path in FREQUENCY_ASSETS:
            body = (UI / self.path.removeprefix("/")).read_bytes()
            mime = FREQUENCY_ASSETS[self.path]
        elif self.path in self.server.pages:
            try:
                body = self.server.pages[self.path].read_bytes()
            except OSError:
                self.send_error(404)
                return
            assets = FREQUENCY_LINKS
            if self.path == "/overview":
                assets += OVERVIEW_LOOKUP_LINKS
            body = body.replace(b"</head>", assets + b"</head>", 1) if b"</head>" in body else body + assets
            mime = "text/html"
        else:
            self.send_error(404)
            return
        self.reply(200, body, mime)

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
            self.reply(404, {"error": "unknown_route"})
            return
        if (self.headers.get("Host") != f"{HOST}:{PORT}" or self.headers.get("Origin") != ORIGIN
                or self.headers.get("Sec-Fetch-Site") not in (None, "same-origin")
                or self.headers.get("Content-Type") != "application/json"):
            self.reply(403, {"error": "origin_rejected"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 512:
                raise ValueError("invalid action size")
            request = json.loads(self.rfile.read(length))
            word = request["word"]
            if not isinstance(word, str) or not STUDY_WORD.fullmatch(word):
                raise ValueError("invalid word lookup")
            allowed = published_review_words(self.server.pages["/overview"].read_text(), request)
        except (KeyError, TypeError, ValueError):
            self.reply(400, {"error": "invalid_lookup"})
            return
        except OSError:
            self.reply(409, {"error": "correction_unavailable"})
            return
        if word not in allowed:
            self.reply(409, {"error": "word_outside_correction"})
            return
        if not open_study_word(word):
            self.reply(503, {"error": "word_card_unavailable"})
            return
        self.reply(200, {"opened": True})


def health():
    try:
        with urlopen(ORIGIN + "/health", timeout=1) as response:
            return json.load(response)
    except (URLError, TimeoutError, ConnectionResetError):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("start", "serve"))
    parser.add_argument("overview", type=Path)
    parser.add_argument("detail", type=Path)
    args = parser.parse_args()
    pages = {route: path.resolve(strict=True) for route, path in (
        ("/overview", args.overview), ("/detail", args.detail)
    )}
    if any(not p.is_file() or p.suffix.lower() != ".html" for p in pages.values()):
        parser.error("both pages must be existing HTML files")
    identity = {"service": "english-writing-review", "pages": {k: str(v) for k, v in pages.items()}}
    if args.operation == "serve":
        with ThreadingHTTPServer((HOST, PORT), ReviewHandler) as server:
            server.pages = pages
            server.identity = identity
            server.serve_forever()
        return

    observed = health()
    if observed is None:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "serve", *(str(p) for p in pages.values())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and observed is None:
            time.sleep(0.08)
            observed = health()
    if observed != identity:
        parser.error("the local review origin is unavailable or is serving a different pair")
    print(json.dumps({"overview": ORIGIN + "/overview", "detail": ORIGIN + "/detail"}))


if __name__ == "__main__":
    main()
