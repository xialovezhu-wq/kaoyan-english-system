"""Scope a quoted language request without ever issuing an answer grant."""
from __future__ import annotations

import re
from unicodedata import normalize

_NUMBER = re.compile(r"(?<![0-9])([0-9]+)\s*小?题|(?<![a-z0-9])Q\s*([0-9]+)(?![0-9])", re.I)
_LABEL = re.compile(
    r"选项\s*([a-d])(?![a-z0-9])|(?<![a-z0-9])([a-d])\s*(?:选项|项)"
    r"|(?:\[\s*([a-d])\s*\]|\(\s*([a-d])\s*\))|(?:^|[\s,:;，。])([a-d])\s*\\?[.、:)）](?![a-z])"
    r"|^\s*([a-d])\s+(?=[\u3400-\u9fff])"
    r"|(?<![a-z0-9])([a-d])\s*(?=是|指|说|怎么|我没|的意思|的词义|什么意思)"
    r"|(?:和|或|与|、|及)\s*([a-d])(?![a-z0-9])"
    r"|(?:翻译|解释|只讲|讲解)\s*([a-d])(?![a-z0-9])",
    re.I | re.M,
)
_BAD_ID = re.compile(r"(?:选项\s*|[\[(])[a-d][0-9]+|选项\s*[e-z](?![a-z])|[\[(]\s*[e-z]\s*[\])]", re.I)
_ANSWER_HOLD = re.compile(
    r"(?:不要|不用|不必|无需|别|先不|暂不)(?:告诉我|把|给我|公布|揭晓|讲解|解释|说)?"
    r"(?:这(?:道)?题的?)?(?:正确答案|标准答案|答案|对错)(?:告诉我)?"
)
_NEGATIVE = re.compile(
    r"(?:不要|不用|不必|别|先不|暂不|不需要|不想|无需|请勿|禁止)[^,;。!?\n]{0,22}"
    r"(?:翻译|解释|纠正|讲(?!提示))"
)
_RECORD = re.compile(r"(?:只|仅)(?:需|需要|要|用|帮我)?(?:先)?(?:记录|记下|记一下|保存)")
_SEPARATE = re.compile(r"(?:请|帮我|只|我想知道)(?!记录|记下|保存).{0,8}(?:翻译|词义|怎么译|意思|讲解|解释)")
_CHOICE = re.compile(r"(?:我选(?:择)?|答案是|应该选)\s*[A-D](?![A-Za-z])", re.I)
_NAMED_TAB = r"(?:题干|选项\s*[a-d]|[a-d]\s*(?:选项|项))"
_DIRECT = re.compile(
    rf"(?:请|帮我|只)?(?:翻译|解释|讲解)\s*{_NAMED_TAB}"
    rf"|{_NAMED_TAB}\s*(?:是什么意思|什么意思|我没读懂)", re.I,
)
_VETO = re.compile(rf"(?:不要|不用|别|先不|暂不)(?:翻译|解释|讲解|讲)\s*({_NAMED_TAB}|选项)", re.I)
_CHECK = re.compile(
    r"选对了?吗|对不对|是对的吗|正确吗|(?:选项|项|选\s*[A-D])\s*对吗|"
    r"(?:正确|标准)?答案(?:是什么|是哪个|选什么)|(?:哪个|哪项)(?:是)?对[的吗?]",
    re.I,
)
_VERDICT = re.compile(
    r"\s*(?:\[[a-d]\]|[a-d]\s*(?:选项|项|\\?[.:、)]))\s*[“「『(]*"
    r"(?:对|错|正确|错误|有误|不选|排除|(?:我)?(?:就|不)?选(?:这项|这个))(?:吗|吧)?[”」』)\s。.!?\\]*",
    re.I,
)


def _targets(line: str, *, numbered: bool) -> set[str]:
    found = {"STEM"} if "题干" in line else set()
    for match in _LABEL.finditer(line):
        found.add(next(part for part in match.groups() if part).upper())
    if numbered:
        for index in re.findall(r"(?m)^\s*([1-4])\\?[.、]", line):
            found.add("ABCD"[int(index) - 1])
    return found


def feedback_withheld(text: str, quote: str) -> bool:
    body = _ANSWER_HOLD.sub("", normalize("NFKC", text))
    return bool(_NEGATIVE.search(body) or (_RECORD.search(body) and not _SEPARATE.search(quote)))


def _independent_tab(body: str, quote: str) -> str | None:
    """Recognize only a complete request paired with a choice or veto elsewhere."""
    clauses = [part.strip() for part in re.split(r"[,;。\n]", body) if part.strip()]
    if len(clauses) != 2:
        return None
    for request, other in (clauses, clauses[::-1]):
        request = request.removesuffix("?").strip()
        if not _DIRECT.fullmatch(request) or request not in quote:
            continue
        targets = _targets(request, numbered=False)
        if len(targets) != 1:
            return None
        tab, = targets
        if _CHOICE.fullmatch(other) and other[-1].upper() != tab:
            return tab
        veto = _VETO.fullmatch(other)
        if veto:
            denied = set("ABCD") if veto[1] == "选项" else _targets(veto[1], numbered=False)
            if denied and tab not in denied:
                return tab
    return None


def language_scope(text: str, quote: str, unit: str, tab: str) -> bool:
    if not all(isinstance(s, str) and s.strip() for s in (text, quote, unit, tab)):
        return False
    if tab not in {"STEM", "A", "B", "C", "D"} or not re.fullmatch(r"Q[0-9]+", unit):
        return False
    if quote not in text:
        return False
    body = normalize("NFKC", text)
    if any((a or b) != unit[1:] for a, b in _NUMBER.findall(body)):
        return False
    if _BAD_ID.search(body) or _CHECK.search(_ANSWER_HOLD.sub("", body)):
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
        return selected == {tab}
    all_targets = _targets(body, numbered=numbered)
    if not all_targets or all_targets == {tab}:
        return True
    # Reported question stems can precede separately labelled options.
    return tab == "STEM" and text.lstrip().startswith(quote) and bool(_NUMBER.search(normalize("NFKC", quote)))
