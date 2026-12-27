"""Scope a quoted language request without ever issuing an answer grant."""
from __future__ import annotations

import re
import sqlite3
from contextvars import ContextVar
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
_EN_HOLD = re.compile(
    r"\b(?:(?:don['’]t|do not|never)(?:\s+(?:yet|want|need|you|to|anyone|please|ever)){0,5}"
    r"|no(?:\s+need)?(?:\s+(?:to|for))?|without|not\s+asking\s+(?:you\s+to|for))\s+"
    r"(?:(?:give|show|tell|reveal|provide|offer|send)\s+(?:me\s+)?)?"
    r"(?:(?:a|an|the|any)\s+)?(?:(?:full|whole|complete)\s+)?"
    r"(?:translations?|explanations?|translate|explain|help|assist|correct(?!\s+answers?\b)|corrections?|rewrite|rephrase|paraphrase)\b",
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


_DECLINED_HINT = re.compile(
    r"(?:别|不要|不用|不必|不想要|无需)(?:再|只|给我|给出|给|提供|一个|一点){0,4}(?:提示|线索)"
    r"|\b(?:no|do not|don['’]t|never|without)(?:\s+(?:want|need|only|just|give|show|offer|provide|me|a|any|more)){0,6}"
    r"\s+(?:hints?|clues?)\b", re.I)
_HINT_WORD = re.compile(r"提示|线索|\b(?:hints?|clues?)\b", re.I)
_HINT_ONLY = re.compile(
    r"(?:只|仅|先)(?:要|需(?:要)?|想要|给(?:我|出)?|提供|看|来|提)?(?:一?[个条点]|一点点)?(?:小|简短的?)?(?:提示|线索)"
    r"|(?:提示|线索)(?:就[够好行]|即可)"
    r"|\b(?:(?:only|just)\s+(?:(?:give|offer|show|provide)\s+(?:me\s+)?)?"
    r"|(?:give|offer|show|provide)\s+(?:me\s+)?(?:(?:only|just)\s+)?)"
    r"(?:(?:a|one)\s+)?(?:(?:small|single|brief|little|tiny)\s+)?(?:hints?|clues?)\b"
    r"|\b(?:hints?|clues?)\s+(?:only|first)\b", re.I)
_INDEPENDENT = re.compile(
    _HINT_ONLY.pattern
    + r"|\b(?:can|could|may|might) I (?:please )?(?:have|get) (?:just |only )?(?:a |one )?(?:\w+ )?(?:hint|clue)\b"
    r"|\bI (?:only |just )?(?:want|need|would like) (?:only |just )?(?:a |one )?(?:\w+ )?(?:hint|clue)\b"
    r"|\bno spoilers?\b|别剧透|不要剧透"
    + r"|(?:我(?:只)?(?:想|要)?先|(?:先)?让我|我(?:只)?(?:想|要)?(?:自己|独立)|自己先|独立)"
    r"(?:先|自己|独立|来|试着|完成){0,4}(?:翻译|译|作答|做|答|试|尝试|来)(?![好了过])"
    r"|(?:只|仅)(?:要|需|给|看|显示|展示)?(?:我)?(?:原文|题目|记录|保存)|测验|自测"
    r"|先(?:不|别)(?:讲|译|翻译|解释)"
    r"|(?:不要|不用|别|暂不|无需|请勿)(?:先|直接|给我|给出|提供|告诉我|展示|整句|完整的?){0,4}译文"
    r"|\b(?:let me|I(?:['’]ll| will| want to|['’]d like to| would like to|['’]m going to| am going to))\s+"
    r"(?:first\s+)?(?:try|attempt|practice|translate|answer|solve|do|work out|have a go|give it a try)\b"
    r"(?:[^.,;!?\n]{0,64}\b(?:first|myself|independently|alone|on my own)\b"
    r"|(?:\s+(?:it|this|that|the sentence))?(?=\s*(?:[.!?]|$)))"
    r"|(?:^|[.;,!?\n])\s*(?:please\s+)?(?:(?:only|just)\s+(?:(?:show|give|display)\s+(?:me\s+)?)?"
    r"(?:the\s+)?(?:original(?:\s+text)?|question|source text)|(?:show|give|display)\s+(?:me\s+)?"
    r"(?:the\s+)?(?:original(?:\s+text)?|question|source text)\s+only)(?=\s*(?:[.!?,;]|$))"
    r"|\b(?:wait for|let me (?:finish|submit)) (?:my|the) (?:own )?(?:attempt|answer|translation)\b"
    + "|" + _EN_HOLD.pattern,
    re.I)

_TOKEN = re.compile(r"[A-Za-z]+(?:['’-][A-Za-z]+)*")


def request_text(message):
    """Keep a quoted file or application snapshot outside the learner's instruction."""
    text = message["content"]
    context, found, request = text.partition("\n## My request:")
    if found and context.lstrip().startswith(("# Applications mentioned by the user:", "# Files mentioned by the user:")):
        return request
    return text


_EN_LANGUAGE_REQUEST = re.compile(
    r"(?:^|[.!?;:,。！？；：，\n])\s*(?:(?:please|could you|would you|can you|will you|help me|"
    r"I want you to|I'd like you to|just|only|now|directly|briefly)\s+){0,4}(?:translate|explain)\b"
    r"|\b(?:what|how)\b[^.!?\n]{0,90}\b(?:means?|meaning|translate|explain)\b", re.I,
)


_NEGATED_REQUEST = re.compile(
    r"\b(?:not|never|haven['’]t|hadn['’]t|didn['’]t|don['’]t|wasn['’]t|isn['’]t)"
    r"(?:\s+\w+){0,3}\s+(?:ask(?:ed|ing)?|request(?:ed|ing)?|want(?:ed|ing)?)\b"
    r"|(?:没有|并没|并非|不是|没)(?:想|在|要|让|请|要求|请求|叫|说要){0,4}(?:你|您)?(?:解释|讲解|翻译|改写|润色)", re.I)
_LANGUAGE_ACTION = re.compile(
    r"(?:^|[.?!。？！;；\n])\s*(?:"
    r"(?:(?:please|now|directly|just|only|briefly|can you|could you|would you|will you|help me|"
    r"I want you to|I['’]d like you to)\s*[,，]?\s+){0,4}"
    r"(?P<english>explain|translate|rewrite|rephrase|paraphrase|compare|help me understand|"
    r"what (?:does|do|is)|how (?:would|do|can|should) (?:I|you)|"
    r"(?:give|show|offer|provide)(?: me)?(?: a| the)?(?: full| complete)? "
    r"(?:translation|explanation|rewrite|alternatives?)|"
    r"I (?:want|need|would like)(?: a| the)?(?: full| complete)? (?:translation|explanation|rewrite|alternatives?))\b"
    r"|(?:请|现在|接下来|帮我|给我|直接|继续|逐句|能否|能不能|可以|麻烦|我想|我需要|我想要|这句话|这句|整句|全句){0,6}"
    r"(?P<chinese>讲解|讲一下|讲讲|解释|解析|翻译|怎么译|怎么翻|怎么理解|是什么意思|改写|对比|比较|润色))", re.I)


def authored_language_request(body, quote):
    """A citation must identify a positive request in the learner's own instruction."""
    if _NEGATED_REQUEST.search(body):
        return False
    # Keep the verb outside speech, examples and code. Quoting the target
    # word in an otherwise direct request remains valid.
    prose = re.sub(r'''\x60{3}.*?\x60{3}|\x60[^\x60]*\x60|“[^”]*”|‘[^’]*’|"[^"]*"|(?<!\w)'[^']*'(?!\w)''',
                   " ", body, flags=re.S)
    for match in _LANGUAGE_ACTION.finditer(prose):
        action = match["english"] or match["chinese"]
        if action.lower().startswith(("what ", "how ")):
            clause = re.split(r"[.!?。！？;；\n]", prose[match.end():], maxsplit=1)[0]
            if not re.search(r"\b(?:means?|meaning|translation|translate|explain|rewrite|rephrase|"
                             r"paraphrase|say|express|wording)\b", clause, re.I):
                continue
        if action.casefold() in quote.casefold():
            return True
    return False


def _named_point(request, original):
    """Return a named source span, excluding the surrounding language of the question."""
    # A contextual qualifier such as “in this sentence” does not request its translation.
    patterns = (
        r"\b(?:what (?:does|do|is)|meaning of|(?:translate|explain|define))\s+"
        r"(?:(?:just|only|the|word|phrase|meaning|of|term)\s+)*[‘’“\"'`]?([a-z]+(?:[’'-][a-z]+)*"
        r"(?: [a-z]+(?:[’'-][a-z]+)*){0,7}?)[’”\"'`]?"
        r"(?=\s+(?:means?|in|here|for|from|on|please|as|but|without)\b|\s*[.,;?!\n]|\s*$)",
        r"[‘“\"'`]([a-z]+(?:[’'-][a-z]+)*(?: [a-z]+(?:[’'-][a-z]+)*){0,7})[’”\"'`]",
        r"(?:讲解|只讲|解释|翻译|只问|只看|词义)\s*([a-z]+(?:[’'-][a-z]+)*(?: [a-z]+(?:[’'-][a-z]+)*){0,7})",
        r"([a-z]+(?:[’'-][a-z]+)*(?: [a-z]+(?:[’'-][a-z]+)*){0,7})\s*(?:这个词|这个短语|是什么意思|什么意思|怎么理解|的词义)",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, request, re.I):
            phrase = match[1]
            if (phrase.lower() not in {"it", "this", "that", "sentence", "this sentence", "the sentence"}
                    and re.search(r"(?<![A-Za-z])" + re.escape(phrase) + r"(?![A-Za-z])", original, re.I)):
                return phrase
    return None


def _asks_only_point(request, original):
    if _named_point(request, original) or re.search(
            r"只(?:看|问|讲|解释).{0,16}(?:词|短语|时态)"
            r"|\b(?:only|just)\b.{0,24}\b(?:word|phrase|tense|meaning)\b"
            r"|\b(?:the|this|one) (?:word|phrase|term)\b|这个词|这个短语", request, re.I):
        return True
    if re.search(r"\bwhat (?:does|do) (?!it\b|this\b|that\b|the sentence\b)[^.!?\n]{1,64} mean\b", request, re.I):
        return True
    if re.search(r"整句|全句|这句话|这句|whole sentence|this sentence", request, re.I):
        return False
    words = set(_TOKEN.findall(original.lower()))
    named = words.intersection(_TOKEN.findall(request.lower()))
    return bool(named and named != words and re.search(
        r"什么意思|怎么理解|词义|时态|这个词|短语|\b(?:means?|meaning|tense|word|phrase)\b", request, re.I))


# A review requested and rendered in one article transaction is not yet
# visible to a second SQLite reader. Only the trusted article writer binds
# this exact source and question, and only while publishing its diagram.
_publishing_review = ContextVar("publishing_article_review", default=None)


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
    record_only = re.search(r"\b(?:only|just)\s+(?:record|save)\b", body, re.I)
    return bool(record_only or _EN_HOLD.search(body) or _EN_VETO.search(body) or _NEGATIVE.search(body)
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


_NOT_ATTEMPTED = re.compile(
    r"(?:^|[。！？,，;；\s])(?:我|本人)?(?:还|尚|暂时|暂|并)?(?:没(?:有)?|未|不曾)(?:开始|做出|给出|完成|尝试|想好|决定)?"
    r"(?:选择?|作答|答题|回答|翻译|译|动笔|做题|试过)"
    r"|(?:^|[。！？,，;；\s])(?:我)?(?:先|暂时|还)?不(?:想|打算|要)?(?:选择?|作答|回答|翻译|译)"
    r"|\b(?:I|we)(?:(?:\s+(?:have|has|had|did|do|am|will)\s+not)|(?:['’]ve|['’]d)\s+not"
    r"|\s+(?:haven|hadn|didn|don|won)['’]t)\s+(?:(?:yet|even|actually|started|finished)\s+)*"
    r"(?:chosen|choose|chose|picked|pick|selected|select|decided|decide|answered|answer|attempted|attempt|"
    r"tried|try|translated|translat(?:e|ing)|made a choice)\b"
    r"|\b(?:no (?:choice|answer|attempt|translation)(?: yet)?|not (?:chosen|answered|translated) yet)\b", re.I,
)
_QUESTION_REASON = re.compile(
    r"因为|根据|所以|文中|原文|第.{1,5}[段句]|我(?:认为|觉得|推断|倾向|猜)|理由是"
    r"|\b(?:because|since|based on|I (?:think|believe|infer|suspect|guess|lean)|"
    r"the (?:first|second|third|last|next|previous) (?:paragraph|sentence|line)|the (?:author|passage|text) says)\b",
    re.I,
)


_UNFINISHED = re.compile(
    r"\b(?:I (?:still )?(?:need (?:more )?time|(?:do not|don['’]t|cannot|can['’]t) (?:know|understand|translate|decide)"
    r"|(?:have not|haven['’]t) (?:made up my mind|finished)|(?:am |['’]m )?(?:unsure|not (?:sure|ready|done)))"
    r"|(?:my |the )?(?:translation|answer|attempt) (?:is |remains )?(?:incomplete|unfinished|not ready))\b"
    r"|(?:我|本人)?(?:还|尚|暂时)?(?:不会翻|不懂|没懂|不明白|没明白|没看懂|没读懂|没想好|没弄懂|没想明白|"
    r"没写完|没译完|没翻完|翻不出来|不知道怎么|不确定怎么)"
    r"|(?:这句|这句话|这个词|这个短语|[a-z]+)\s*(?:是?什么意思|怎么翻译|怎么译|怎么理解)"
    r"|(?:我(?:觉得|认为|猜)|根据|因为)?第.{1,5}[段句](?:提到|说的|出现|讲的|写的)"
    r"|\b(?:the (?:first|second|third|last) (?:sentence|paragraph)|the passage) (?:mentions?|says?|states?)\b", re.I)


def require_translation_attempt(message, quote, original):
    """An instruction, refusal or statement of non-performance supplies no first translation."""
    from .errors import ValidationError

    body = request_text(message).replace(original, "")
    if quote not in body:
        raise ValidationError("learner_translation_required")
    # Inspect the sentence containing a clipped excerpt as well as the excerpt
    # itself. A separate line may hold an actual translation after a preface.
    lines = [line for line in body.splitlines() if quote in line] or [body]
    for span in (quote, *lines):
        text = normalize("NFKC", span).strip()
        if (_NOT_ATTEMPTED.search(text) or _INDEPENDENT.search(text) or _UNFINISHED.search(text)
                or _NEGATED_REQUEST.search(text)
                or _HINT_WORD.search(text) or _asks_only_point(text, original)
                or feedback_withheld(text, quote) or _EN_LANGUAGE_REQUEST.search(text)
                or re.search(r"^(?:请|帮我|能否|可以|能不能|麻烦|给我|只)(?:先|直接|帮我|给我|一下)*"
                             r"(?:翻译|解释|讲解|给.{0,5}提示|提示|线索)", text)
                or re.fullmatch(r"(?:a |one )?(?:hint|clue)(?:,? please)?[.!?]*|(?:提示|线索)[。！？]*", text, re.I)):
            raise ValidationError("learner_translation_required")


def stated_choice(text, quote, unit):
    """Only an actual choice can authorize a verdict. Keep a substantive reason as evidence."""
    from .answer_safety import contains_answer_signal
    from .errors import ValidationError

    heading = rf"(?:(?:第?\s*{unit[1:]}\s*题|Q(?:uestion)?\s*{unit[1:]})[，,：: .]*)?"
    claim = (r"(?:(?:我?选(?:择)?|我的答案[是为：:]?|答案是|应该选)\s*"
             r"|(?:I (?:chose|choose|picked|selected)|my (?:answer|choice) is)\s+(?:option\s+)?)")
    reason = (r"\s*[,，:：。.;；—-]?\s*(?:because\b|since\b|as\b|因为|理由是|根据"
              r"|the (?:first|second|third|last|next|previous) (?:sentence|line|paragraph)\b"
              r"|the (?:author|passage|text) (?:says|mentions|states)\b|第.{1,5}[段句]|文中|原文)\s*\S.+")
    excerpt = normalize("NFKC", quote).strip()
    statement = re.fullmatch(rf"{heading}{claim}?([A-D])(?:[。.!！]?|({reason}))", excerpt, re.I | re.S)
    if not statement:
        if (_NOT_ATTEMPTED.search(excerpt) or _INDEPENDENT.search(excerpt) or _ASK.search(excerpt)
                or labelled_glosses(quote) or not _QUESTION_REASON.search(excerpt)):
            raise ValidationError("learner_question_attempt_required")
        return None  # A reason alone is not a verified choice.
    if statement[2] and contains_answer_signal(statement[2]):
        raise ValidationError("question_answer_outside_review")
    letter = statement[1].upper()
    # A bare answer can stand on its own or introduce a reason. Otherwise the
    # full line must identify a choice, even when the excerpt is just a letter.
    declared = re.compile(rf"\s*{heading}(?:{letter}(?:[。.!！]?\s*$|{reason})"
                          rf"|{claim}{letter}(?=\s*(?:$|[，,。.!！;；]|because\b|since\b|因为|根据)))", re.I)
    lines = [normalize("NFKC", line) for line in text.splitlines() if quote in line]
    if not lines or not all(declared.match(line) for line in lines):
        raise ValidationError("verified_choice_required")
    return letter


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
