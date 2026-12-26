"""Scope a quoted language request without ever issuing an answer grant."""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from unicodedata import normalize

_NUMBER = re.compile(r"(?<![0-9])([0-9]+)\s*小?题|(?<![a-z0-9])Q(?:uestion)?\s*([0-9]+)(?![0-9])", re.I)
_LABEL = re.compile(
    r"选项\s*([a-d])(?![a-z0-9])|(?<![a-z0-9])([a-d])\s*(?:选项|项)"
    r"|(?:\[\s*([a-d])\s*\]|\(\s*([a-d])\s*\))|(?:^|[\s,:;，。])([a-d])\s*\\?[.、:)）](?![a-z])"
    r"|^\s*([a-d])\s+(?=[\u3400-\u9fff])"
    r"|(?<![a-z0-9])([a-d])\s*(?=是|指|说|怎么|我没|的意思|的词义|什么意思)"
    r"|(?:和|或|与|、|及)\s*([a-d])(?![a-z0-9])"
    r"|(?:翻译|解释|只讲|讲解)\s*([a-d])(?![a-z0-9])"
    r"|\boption[s]?\s+([a-d])\b",
    re.I | re.M,
)
_BAD_ID = re.compile(r"(?:选项\s*|[\[(])[a-d][0-9]+|选项\s*[e-z](?![a-z])|[\[(]\s*[e-z]\s*[\])]", re.I)
_ANSWER_HOLD = re.compile(
    r"(?:不要|不用|不必|无需|别|先不|暂不)(?:告诉我|把|给我|公布|揭晓|讲解|解释|说)?"
    r"(?:这(?:道)?题的?)?(?:正确答案|标准答案|答案|对错)(?:告诉我)?"
    r"|\b(?:do not|don['’]t|never)\s+(?:give|show|tell|reveal)\s+(?:me\s+)?(?:the\s+)?(?:correct\s+)?answer\b",
    re.I,
)
_NEGATIVE = re.compile(
    r"(?:不要|不用|不必|别|先不|暂不|不需要|不想|无需|请勿|禁止)[^,;。!?\n]{0,22}"
    r"(?:翻译|解释|纠正|讲(?!提示))"
)
_RECORD = re.compile(r"(?:只|仅)(?:需|需要|要|用|帮我)?(?:先)?(?:记录|记下|记一下|保存)")
_SEPARATE = re.compile(r"(?:请|帮我|只|我想知道)(?!记录|记下|保存).{0,8}(?:翻译|词义|怎么译|意思|讲解|解释)")
_CHOICE = re.compile(
    r"(?:我选(?:择)?|答案是|应该选)\s*[A-D](?![A-Za-z])"
    r"|\b(?:I (?:chose|choose|picked|selected)|my (?:answer|choice) is)\s+(?:option\s+)?[a-d]\b", re.I,
)
_NAMED_TAB = r"(?:题干|选项\s*[a-d]|[a-d]\s*(?:选项|项))"
_EN_TAB = r"(?:(?:the\s+)?(?:question\s+)?stem|(?:option\s+)?[a-d])"
_ALL_OPTIONS = re.compile(
    r"(?:四个|所有|全部)(?:的)?选项|\b(?:all\s+(?:the\s+)?(?:four\s+)?|(?:the\s+)?four\s+)options\b", re.I,
)
_WHOLE_QUESTION = re.compile(
    r"(?:翻译|讲解|解释)(?:一下)?(?:整道题|整题|全部题干和选项)"
    r"|\b(?:translate|explain)\s+(?:the\s+)?(?:whole|entire)\s+question\b", re.I,
)
_DIRECT = re.compile(
    rf"(?:请|帮我|只)?(?:翻译|解释|讲解)\s*{_NAMED_TAB}"
    rf"|{_NAMED_TAB}\s*(?:是什么意思|什么意思|我没读懂)"
    rf"|(?:please\s+)?(?:(?:only|just)\s+)?(?:translate|explain)\s+{_EN_TAB}"
    rf"(?:\s+(?:in|for|of)\s+Q(?:uestion)?\s*[0-9]+)?", re.I,
)
_VETO = re.compile(rf"(?:不要|不用|别|先不|暂不)(?:翻译|解释|讲解|讲)\s*({_NAMED_TAB}|选项)", re.I)
_EN_VETO = re.compile(
    rf"\b(?:but\s+)?(?:not|except(?:\s+for)?|(?:please\s+)?(?:do not|don['’]t|never)\s+(?:translate|explain))"
    rf"\s+({_EN_TAB}|(?:all\s+(?:four\s+)?)?options)\b", re.I,
)
_CHECK = re.compile(
    r"选对了?吗|对不对|是对的吗|正确吗|(?:选项|项|选\s*[A-D])\s*对吗|"
    r"(?:正确|标准)?答案(?:是什么|是哪个|选什么)|(?:哪个|哪项)(?:是)?对[的吗?]"
    r"|\b(?:[a-d]\s+(?:is|was)|(?:is|was)\s+(?:option\s+)?[a-d]|am I|which option is)\s+"
    r"(?:correct|right|wrong|incorrect|the answer)\b"
    r"|\b(?:tell|give|show|reveal|explain)\s+(?:me\s+)?(?:the\s+)?(?:correct\s+)?answer\b",
    re.I,
)
_VERDICT = re.compile(
    r"\s*(?:\[[a-d]\]|\([a-d]\)|[a-d]\s*(?:选项|项|\\?[.:、)]))\s*[“「『(]*"
    r"(?:对|错|正确|错误|有误|不选|排除|(?:我)?(?:就|不)?选(?:这项|这个))(?:吗|吧)?[”」』)\s。.!?\\]*",
    re.I,
)


def _review_key(repo, source):
    """Resolve the same article identity used when the learner opened the lesson."""
    from .reading_preparation import DEFAULT_OUTPUT, query
    from .sources import resolve_article_source
    if "/" in source:
        path = Path(source)
        if path.is_absolute():
            path = path.resolve().relative_to(repo.resolve())
        if path.parts[:1] == ("articles",) and path.suffix == ".md":
            return resolve_article_source(repo, path.as_posix())["source_id"]
        match = re.fullmatch(r"raw/articles/exam-reading-corpus/(20[0-9]{2})/text-([1-4])\.json", path.as_posix())
        if match:
            source = f"EXAM-READING-{match[1]}-T{match[2]}"
    if source.startswith("EXAM-READING-"):
        return query(repo / DEFAULT_OUTPUT, source_id=source, repo_root=repo)["source_id"]
    return source


def review_withdrawn(source_id, question_id, *, repo, root=None):
    """Read the last local protection boundary without creating or updating a lesson.

    A standalone review can predate the article workspace. Once a question has
    been closed, only a new full review for that question can open it again.
    """
    from .article_source import KEY
    from .article_workspace import RUNTIME, database, head, path_for, saved_section
    from .constants import REPO_ROOT
    from .errors import PipelineError

    if not (isinstance(source_id, str) and source_id and
            isinstance(question_id, str) and re.fullmatch(r"Q[1-9][0-9]*", question_id)):
        return False  # Other memory scopes are outside the article reader.
    if root is None:
        root = RUNTIME if repo.resolve() == REPO_ROOT.resolve() else repo.parent
    if not (root / "articles").is_dir():
        return False
    try:
        source_id = _review_key(repo, source_id)
        if not KEY.fullmatch(source_id) or not path_for(root, source_id).is_file():
            return False
        with database(root, source_id) as db:
            state = head(db)
            if not state or state["binding"]["source_id"] != source_id:
                return True
            section = saved_section(db, state, question_id)
            grant = section.get("grant")
            if grant:
                return not (grant.get("permission") == "review" and grant.get("unit") == question_id
                            and grant.get("source_binding") == state["binding"])
            if "since_line" in section:
                return True
            # A new independent attempt also invalidates grants from a previous one.
            return db.execute("SELECT 1 FROM sections JOIN revisions USING (revision)"
                              " WHERE unit=? AND attempt <> ? LIMIT 1",
                              (question_id, state["attempt_id"])).fetchone() is not None
    except (sqlite3.Error, PipelineError, OSError, ValueError, TypeError, KeyError, AttributeError):
        return True


def _targets(line: str, *, numbered: bool) -> set[str]:
    if _WHOLE_QUESTION.search(line):
        return {"STEM", "A", "B", "C", "D"}
    found = set("ABCD") if _ALL_OPTIONS.search(line) else set()
    if "题干" in line or re.search(r"\b(?:the|question|translate|explain)\s+stem\b", line, re.I):
        found.add("STEM")
    for match in _LABEL.finditer(line):
        found.add(next(part for part in match.groups() if part).upper())
    for match in re.finditer(r"\b(?:options?|translate|explain)\s+([A-D]\b(?:\s*(?:,|and|or|&)"
                             r"\s*(?:option\s+)?[A-D]\b)+|[A-D](?=\s*[.?!]?\s*$))", line, re.I):
        found.update(label.upper() for label in re.findall(r"\b[A-D]\b", match[1], re.I))
    if numbered:
        for index in re.findall(r"(?m)^\s*([1-4])\\?[.、]", line):
            found.add("ABCD"[int(index) - 1])
    return found


def feedback_withheld(text: str, quote: str) -> bool:
    body = _ANSWER_HOLD.sub("", normalize("NFKC", text))
    held = re.search(r"\b(?:don['’]t|do not|never|no need to)\s+(?:yet\s+)?(?:explain|translate|correct)\b"
                     r"|\b(?:only|just)\s+(?:record|save)\b", body, re.I)
    return bool(held or _EN_VETO.search(body) or _NEGATIVE.search(body)
                or (_RECORD.search(body) and not _SEPARATE.search(quote)))


_GLOSS = re.compile(
    r"^\s*(?:\[([a-d])\]|\(([a-d])\)|([a-d])\s*(?:选项|项|\\?[.、:)]))"
    r"\s*[“「『(]*[\u3400-\u9fff]", re.I,
)
_ASK = re.compile(r"翻译|讲解|解释|怎么译|意思|词义|没[看读]懂|只讲|请讲|不理解"
                  r"|\b(?:explain|translate|meaning|tense|grammar)\b", re.I)


def labelled_glosses(text):
    """Return original learner lines, including their labels and punctuation."""
    result = {}
    for line in text.splitlines():
        normalized = normalize("NFKC", line)
        match = _GLOSS.match(normalized)
        if match and not _VERDICT.fullmatch(normalized):
            tab = next(group for group in match.groups() if group).upper()
            result.setdefault(tab, []).append(line.strip())
    return result


def requested_tabs(text):
    """Only an explicit list requests a batch. Prior readings may be quoted separately."""
    body = _ANSWER_HOLD.sub("", normalize("NFKC", text))
    independent = _independent_tab(body, body)
    if independent:
        return {independent}
    if feedback_withheld(body, body):
        return set()
    glosses = labelled_glosses(text)
    numbered = bool(re.search(r"选项有\s*:", body))
    selected = set()
    for line in body.splitlines():
        if not _ASK.search(line):
            continue
        named = _targets(line, numbered=numbered)
        selected.update(named)
        asks_list = (re.search(r"以下|下面|这些|各|逐[一项条]|所有|全部|都", line)
                     or line.rstrip().endswith(":"))
        if not (named - {"STEM"}) and asks_list:
            selected.update(glosses)
            if numbered:
                selected.update(_targets(body, numbered=True))
    if (re.match(r"\s*(?:我看到)?第\s*[0-9]+\s*题(?:说)?[,: ]", body)
            and re.search(r"\?\s*(?:选项有\s*:\s*)?\n", body) and (numbered or glosses)):
        selected.add("STEM")
        selected.update(_targets(body, numbered=numbered))
    return selected


def named_questions(text):
    return {"Q" + (first or second) for first, second in _NUMBER.findall(normalize("NFKC", text))}


def matches_question(text, unit):
    return not (named_questions(text) - {unit})


def attempt_in_scope(text, quote, unit):
    """A choice on its own line inherits the heading that introduced it."""
    if matches_question(text, unit):
        return True
    if "\n" in quote:
        return named_questions(quote) == {unit}
    current, matches = set(), []
    for line in text.splitlines():
        current = named_questions(line) or current
        if quote in line:
            matches.append(current == {unit})
    return bool(matches) and all(matches)


def _independent_tab(body: str, quote: str) -> str | None:
    """Recognize only a complete request paired with a choice or veto elsewhere."""
    clauses = [part.strip() for part in re.split(
        r"[,;。\n]|\.(?=\s+[A-Za-z])|\s+but\s+(?=(?:not|do not|don['’]t)\b)", body, flags=re.I) if part.strip()]
    if len(clauses) != 2:
        return None
    for request, other in (clauses, clauses[::-1]):
        request = request.rstrip(".?").strip()
        other = other.removesuffix(".").strip()
        if not _DIRECT.fullmatch(request) or request not in quote:
            continue
        targets = _targets(request, numbered=False)
        if len(targets) != 1:
            return None
        tab, = targets
        if _CHOICE.fullmatch(other) and other[-1].upper() != tab:
            return tab
        veto = _VETO.fullmatch(other) or _EN_VETO.fullmatch(other)
        if veto:
            label = veto[1].lower()
            if label == "选项" or label.endswith("options"):
                denied = set("ABCD")
            elif label == "stem":
                denied = {"STEM"}
            elif len(label) == 1 and label in "abcd":
                denied = {label.upper()}
            else:
                denied = _targets(label, numbered=False)
            if denied and tab not in denied:
                return tab
    return None


def language_scope(text: str, quote: str, unit: str, tab: str, *, batch=False) -> bool:
    if not all(isinstance(s, str) and s.strip() for s in (text, quote, unit, tab)):
        return False
    if tab not in {"STEM", "A", "B", "C", "D"} or not re.fullmatch(r"Q[0-9]+", unit):
        return False
    if quote not in text:
        return False
    body = normalize("NFKC", text)
    if not matches_question(body, unit):
        return False
    if (_BAD_ID.search(body) or _CHECK.search(_ANSWER_HOLD.sub("", body))
            or re.search(r"\boption\s+(?:[e-z]\b|[a-d][0-9]+)", body, re.I)):
        return False
    excerpt = normalize("NFKC", quote)
    if _VERDICT.fullmatch(excerpt):
        return False
    independent = _independent_tab(body, excerpt)
    if independent:
        return independent == tab
    if feedback_withheld(text, quote):
        return False
    if _CHOICE.search(body) and not _SEPARATE.search(quote):
        return False

    # A short quote inherits its entire line, including labels left outside the quote.
    # The same excerpt on different lines cannot silently choose the intended item.
    lines = [normalize("NFKC", s) for s in text.splitlines() if quote in s]
    numbered = bool(re.search(r"选项有\s*:", body))
    selected = set().union(*(_targets(line, numbered=numbered) for line in lines or [body]))
    if selected:
        return selected == {tab} or (batch and tab in selected and selected == requested_tabs(text))
    all_targets = _targets(body, numbered=numbered)
    if not all_targets or all_targets == {tab}:
        return True
    # Reported question stems can precede separately labelled options.
    return tab == "STEM" and text.lstrip().startswith(quote) and bool(_NUMBER.search(normalize("NFKC", quote)))
