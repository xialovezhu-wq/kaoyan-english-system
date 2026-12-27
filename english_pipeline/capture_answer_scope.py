"""Check explicit question identities and answer disclosures before sealing a new unit."""
from __future__ import annotations

import re
import unicodedata

from .errors import ValidationError


_PART = re.compile(r"(Q[1-9][0-9]*)(?:-(STEM|[A-D]))?", re.I)
_LEAD_IN = re.compile(
    r"^(?:(?:(?:yes|therefore|thus|so|是的|没错|因此|所以|由此可知)\s*,"
    r"|(?:Q[1-9]\d*|第\s*[1-9]\d*\s*题)\s*:)\s*){1,2}", re.I,
)
_ANSWER_NOTE = re.compile(r"([^()—–]{1,96}?)(?:\(([^()]{1,128})\)|(?:[–—]{1,2}| - )([^()]{1,128}))")
_QUALIFIED_NOTE = re.compile(
    r'["“”‘’「」『』\x60]'
    r"|\b(?:no|not|never|wrong|incorrect|false|guess\w*|maybe|perhaps|might|possibly|if|whether|"
    r"quot\w*|example|hypothetical|unconfirmed|withheld|unsure|uncertain|reported)\b|n't\b"
    r"|不|并非|未必|没|猜|可能|假设|引文|引用|举例|待定|暂缓|对吗|对吧|是否", re.I,
)
_ANSWER = re.compile(
    r"(?:the\s+)?(?:(?:correct|best|official|standard)\s+)?(?:answer|option)\s*(?:is|was|[:=])\s*(?:option\s+)?[A-D]"
    r"|(?:option\s+)?[A-D]\s+(?:is|was)\s+(?:correct|the\s+(?:correct\s+)?answer)"
    r"|(?:本题的?|这道题的?)?(?:正确答案|正确选项|标准答案|答案)\s*(?:是|为|[:=])\s*(?:选项\s*)?[A-D]"
    r"|(?:选项\s*)?[A-D]\s*(?:项|选项)?(?:是正确答案|是正确的|正确)"
    r"|Q[1-9][0-9]*\s*[:=]\s*[A-D]",
    re.I,
)


def _declares_answer(text):
    # A reported guess, a question, a quotation and a promise to withhold the
    # answer are not affirmative declarations. Leave ambiguous prose to review.
    text = unicodedata.normalize("NFKC", text).replace("**", "")
    for sentence in re.split(r"[.!。！\n]+", text):
        if "?" in sentence:
            continue
        # Only a complete declaration can take an explanatory note. A note
        # reporting, questioning or qualifying it is not a new verdict.
        statement = sentence.strip()
        for candidate in (statement, _LEAD_IN.sub("", statement)):
            note = _ANSWER_NOTE.fullmatch(candidate)
            if note and _ANSWER.fullmatch(note[1].strip()) and not _QUALIFIED_NOTE.search(note[2] or note[3]):
                return True
            claim = re.split(r"[,;]|\s+because\b|因为", candidate, maxsplit=1, flags=re.I)[0]
            if _ANSWER.fullmatch(claim.strip()):
                return True
    return False


def validate_answer_scope(source, selected, attachments, *, normalize_protected=False):
    """Require one question and protect an entire segment containing an explicit answer."""
    kind = source.get("source_kind")
    question = source.get("question_id")
    parts = [match for key in ("unit_id", "sentence_id")
             if isinstance(value := source.get(key), str) and (match := _PART.fullmatch(value.strip()))]
    if parts:
        if not isinstance(question, str) or any(p[1].upper() != question.upper() for p in parts):
            raise ValidationError("question unit requires its matching question_id")
        tabs = {p[2].upper() for p in parts if p[2]}
        if len(tabs) > 1 or kind not in {"question", "option", "explanation"}:
            raise ValidationError("question unit requires its matching source_kind and tab")
        if tabs and kind != "explanation" and kind != ("question" if "STEM" in tabs else "option"):
            raise ValidationError("source_kind differs from the question tab")
    context = source.get("question_context")
    if isinstance(context, dict) and context.get("question_id") not in (None, question):
        raise ValidationError("question context differs from question_id")
    messages = selected.get("messages") if isinstance(selected, dict) else selected
    answer = isinstance(messages, list) and any(
        isinstance(row, dict) and row.get("role") == "assistant" and isinstance(row.get("content"), str)
        and _declares_answer(row["content"]) for row in messages)
    image = isinstance(attachments, list) and any(
        isinstance(item, dict) and item.get("role") in ("solution_image", "explanation_image")
        for item in attachments)
    if not answer and not (image and (question or kind in ("question", "option"))):
        return
    if source.get("answer_exposure") != "protected" or (kind != "explanation" and not normalize_protected):
        raise ValidationError("answer-bearing capture requires source_kind explanation and answer_exposure protected")
    if kind != "explanation":
        source["source_kind"] = "explanation"
