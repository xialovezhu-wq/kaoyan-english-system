"""Read dated first responses and project only scoped original-paper questions."""
from __future__ import annotations

import base64
from collections import defaultdict
from datetime import datetime
from html.parser import HTMLParser
import os
import re

from .answer_safety import contains_answer_signal
from .learning_state import learning_events_path, load_learning_events
from .util import LOCAL_ZONE, bytes_sha256, file_sha256, parse_iso_date
from .writing_materials import require

SECTIONS = {"C": ("section1", 1, 20), "N": ("section2-part-b", 41, 45), "T": ("section2-part-c", 46, 50)}


def answers_on(repo, day):
    """A correction, a page visit or a second response cannot fill in another question."""
    answers = defaultdict(dict)
    for row in load_learning_events(learning_events_path(repo)):
        event = row["event"]
        unit = re.fullmatch(r"Q([1-9][0-9]?)", event["unit_id"])
        if (not unit or event["kind"] != "answer" or event["origin"] != "daily"
                or not event["user_response"].strip() or parse_iso_date(event["observed_at"]) != day):
            continue
        stamp = datetime.fromisoformat(event["observed_at"].replace("Z", "+00:00")).timestamp()
        found = answers[event["source_id"]]
        n = int(unit[1])
        found[n] = min(found.get(n, stamp), stamp)
    return answers


def _article_progress(repo, reference, day, numbers, answers):
    """Include current, pre-Capture article responses. Grants stay with their individual questions."""
    from . import article_workspace as ws, reading_preparation as reading
    times = dict(answers.get(reference, {}))
    grants = {}
    if not (repo / reading.DEFAULT_OUTPUT / "index.json").is_file():
        return times, grants
    try:
        article = reading.query(repo / reading.DEFAULT_OUTPUT, source_id=reference, repo_root=repo)
    except reading.UnknownReadingSource:
        return times, grants
    require(article["reference_id"] == reference and
            {q["question_id"] for q in article["questions"]} == {f"Q{n}" for n in numbers},
            "daily reading does not match the prepared passage")
    source = article["source_id"]
    for n, stamp in answers.get(source, {}).items():
        times[n] = min(stamp, times.get(n, stamp))
    # A prepared fixture must never fall through to the installed article DB.
    from .constants import REPO_ROOT
    root = ws.RUNTIME
    if repo.resolve() == (root / "synthetic" / "repo").resolve():
        root = root / "synthetic"
    elif repo.resolve() not in (REPO_ROOT.resolve(), (root / "repo").resolve()):
        return times, grants
    if not ws.path_for(root, source).is_file():
        return times, grants
    with ws.database(root, source) as db:
        state = ws.head(db)
        if not state or state["entity_key"] != source:
            return times, grants
        binding = ws.verified(repo, root, state)["binding"]
        for n in numbers:
            unit = f"Q{n}"
            section = ws.saved_section(db, state, unit)
            attempt = next((b for b in section["blocks"] if b.get("role") == "question_attempt"
                            and b.get("actor") == "user" and b.get("message_id") and b.get("text", "").strip()), None)
            if not attempt:
                continue
            row = db.execute("SELECT written_at FROM revisions WHERE attempt=? AND session=? AND turn=?",
                             (state["attempt_id"], state["session"], attempt["turn"])).fetchone()
            if not row or datetime.fromtimestamp(row[0], LOCAL_ZONE).date().isoformat() != day:
                continue
            times[n] = min(times.get(n, row[0]), row[0])
            grant = section.get("grant") or {}
            if (state["session"] == os.getenv("CODEX_THREAD_ID") and grant.get("unit") == unit
                    and grant.get("source_binding") == binding and grant.get("message_id")
                    and grant.get("permission") in {"verdict","answer","review"}):
                grants[unit] = grant["permission"]
    return times, grants


def pending_readings(repo, readings, day, answers):
    pending, seen = [], set()
    previous_end = None
    for item in readings:
        year, text = item["year"], item["text"]
        require(type(year) is int and type(text) is int and 1 <= text <= 4 and item["questions"] == 5
                and type(item["questions"]) is int, "expected five questions for a single Reading A passage")
        reference = f"EXAM-READING-{year}-T{text}"
        require(reference not in seen, "a passage cannot fill two slots in today's plan")
        seen.add(reference)
        numbers = range(16 + text*5, 21 + text*5)
        times, grants = _article_progress(repo, reference, day, numbers, answers)
        early = [n for n in numbers if n in times and (pending or previous_end is not None and times[n] <= previous_end)]
        missing = [n for n in numbers if n not in times or n in early]
        if missing:
            pending.append(dict(kind="reading", entry="article", reference_id=reference, year=year, text=text,
                                questions=missing, order_conflict=early, question_permissions=grants))
        else:
            previous_end = max(times[n] for n in numbers)
    return pending


def minor_scope(minor):
    if minor.get("year") is None:
        return None
    year, code, numbers = minor["year"], minor["section"], minor["questions"]
    require(type(year) is int and 2023 <= year <= 2026 and code in SECTIONS, "unsupported daily paper or section")
    section, low, high = SECTIONS[code]
    if isinstance(numbers, str):
        span = re.fullmatch(r"(\d{1,2})\s*[-–—]\s*(\d{1,2})", numbers)
        if span:
            numbers = list(range(int(span[1]), int(span[2])+1))
    require(isinstance(numbers, list) and numbers and all(type(q) is int and low <= q <= high for q in numbers)
            and numbers == sorted(set(numbers)), "invalid or repeated daily question numbers")
    return dict(paper_id=f"{year}-I", section=section, questions=numbers)


class _QuestionText(HTMLParser):
    """Only a numbered block or an explicit shared direction is public. Never copy markup."""
    VOID = {"area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"}
    HIDDEN = {"script","style","template","noscript","details","aside","iframe","object","svg"}

    def __init__(self, section, numbers, folder, paper_id):
        super().__init__()
        self.section, self.numbers, self.folder = section, numbers, folder
        self.paper_id = paper_id
        self.stack = [(None, False, None, False, False)]
        self.blocks = defaultdict(list)
        self.underlined = defaultdict(list)
        self.images = defaultdict(list)
        self.seen = set()
        self.valid = True
        self.section_count = 0

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        _, inside, number, hidden, underline = self.stack[-1]
        ident = data.get("id") or ""
        role = data.get("data-role") or ""
        if ident == self.section:
            self.section_count += 1
            inside = True
        if data.get("data-paper-id", self.paper_id) != self.paper_id:
            self.valid = False
        marker = " ".join([ident, data.get("class") or "", role])
        underline |= tag == "u" or role == "underlined" or "underline" in (data.get("class") or "").split()
        hidden |= (tag in self.HIDDEN or "hidden" in data or (data.get("aria-hidden") or "").strip().lower() == "true" or
                   any(k in data for k in ("data-answer","data-analysis","data-solution","data-feedback",
                                           "data-hint","data-key","data-translation","data-correct")) or
                   bool(re.search(r"(display\s*:\s*none|visibility\s*:\s*hidden)", data.get("style") or "", re.I)) or
                   bool(re.search(r"(?:^|[\s_-])(?:answers?|solutions?|analysis|explanation|hint|key|feedback|translation)(?:$|[\s_-])", marker, re.I)))
        raw = data.get("data-question") or data.get("data-question-id") or ""
        match = re.fullmatch(r"(?:q(?:uestion)?[-_]?)?(\d{1,2})", raw, re.I) if raw else re.fullmatch(
            r"q(?:uestion)?[-_]?(\d{1,2})", ident, re.I)
        if inside and not hidden:
            if match:
                number = int(match[1])
                if number in self.seen:
                    self.valid = False
                self.seen.add(number)
                hidden = number not in self.numbers
            elif raw:
                hidden = True
            elif number is None and (role == "directions" or role == "passage" and self.section != "section2-part-c"):
                number = 0
            if tag == "img" and number is not None and not hidden:
                self._picture(number, data)
        if tag not in self.VOID:
            self.stack.append((tag, inside, number, hidden, underline))

    def _picture(self, number, data):
        src = data.get("src") or ""
        inline = re.fullmatch(r"data:image/(png|jpeg);base64,([A-Za-z0-9+/=]+)", src)
        if inline:
            try:
                raw = base64.b64decode(inline[2], validate=True)
            except ValueError:
                self.valid = False
                return
        else:
            path = (self.folder / src).resolve()
            if not path.is_relative_to(self.folder) or not path.is_file() or not data.get("data-sha256"):
                self.valid = False
                return
            raw = path.read_bytes()
            if bytes_sha256(raw) != data["data-sha256"]:
                self.valid = False
                return
        mime = "png" if raw.startswith(b"\x89PNG\r\n\x1a\n") else "jpeg" if raw.startswith(b"\xff\xd8\xff") else None
        if mime is None:
            self.valid = False
            return
        self.images[number].append(f"data:image/{mime};base64," + base64.b64encode(raw).decode("ascii"))

    def handle_endtag(self, tag):
        if tag not in self.VOID:
            if self.stack[-1][0] != tag:
                self.valid = False
                return
            self.stack.pop()

    def handle_data(self, data):
        _, inside, number, hidden, underline = self.stack[-1]
        if inside and not hidden and number is not None and data.strip():
            self.blocks[number].append(data.strip())
            if underline:
                self.underlined[number].append(data.strip())

    def projection(self):
        if not self.valid or self.section_count != 1 or len(self.stack) != 1:
            return None
        if not all(self.blocks[n] or self.images[n] for n in self.numbers):
            return None
        result = [dict(number=n, text=" ".join(self.blocks[n]), images=self.images[n])
                  for n in [0, *self.numbers] if self.blocks[n] or self.images[n]]
        if self.section == "section2-part-c":
            for item in result:
                if item["number"]:
                    item["underlined"] = " ".join(self.underlined[item["number"]])
                    if not item["underlined"]:
                        return None
        if contains_answer_signal(result) or any(
                re.search(r"(?i)(?:\banswer(?: key)?|答案|解析|参考译文|正确选项)\s*[:：=]", item["text"])
                for item in result):
            return None
        return result


def exercise_source(repo, original, scope, *, release):
    """Verify the byte identities before selecting a question. No whole-paper path is public."""
    if not scope:
        return {}
    page = original.get("verified_heading_pages", {}).get(scope["section"])
    result = {**scope, "physical_page": page, "projection_status": "unavailable"}
    if not release or not scope["questions"]:
        return {**result, "projection_status":"withheld"}
    if original.get("paper_id", scope["paper_id"]) != scope["paper_id"]:
        return result
    files = {}
    for field, digest in (("pdf", "sha256"), ("native_html", "native_html_sha256")):
        if not original.get(field):
            continue
        path = (repo / original[field]).resolve()
        require(path.is_file() and file_sha256(path) == original.get(digest), "daily paper source hash mismatch")
        files[field] = path
        result[digest] = original[digest]
    if scope["paper_id"] == "2026-I" and ("pdf" not in files or type(page) is not int or page < 1):
        return result
    if "native_html" not in files:
        return result
    path = files["native_html"]
    raw = path.read_bytes()
    require(bytes_sha256(raw) == result["native_html_sha256"], "daily HTML changed during extraction")
    reader = _QuestionText(scope["section"], scope["questions"], path.parent, scope["paper_id"])
    reader.feed(raw.decode("utf-8"))
    reader.close()
    view = reader.projection()
    return {**result, "projection_status":"ready", "question_view":view} if view else result
