"""Compile one authorized block from the foreground lesson and native evidence."""
from __future__ import annotations

import re
from uuid import uuid4

from .answer_safety import contains_answer_signal
from .article_source import offered_article
from .errors import ValidationError
from .question_scope import (
    _DECLINED_HINT, _EN_LANGUAGE_REQUEST, _HINT_ONLY, _HINT_WORD, _INDEPENDENT, _TOKEN, _asks_only_point, _named_point,
    attempt_in_scope, authored_language_request, feedback_withheld, labelled_glosses, language_scope,
    named_questions, request_text, requested_tabs,
    require_translation_attempt, stated_choice, _publishing_review,
)
from .expression_comparison import _excerpt, render_comparison
from .personal_summary import _validate_followup_text
from .reading_preparation import DEFAULT_OUTPUT, query_review
from .util import learner_message_spans, object_sha256

USER_ROLES = {"first_attempt", "transcript_note", "revision", "acknowledgment", "direct_request",
              "question_attempt", "question_request"}
TEACHING = {"explanation", "translation", "hint", "vocabulary", "structure", "comparison", "figure"}
LABELS = {"first_attempt":"用户首译", "transcript_note":"语音转录文本，未核对音频",
          "revision":"用户实际修订", "acknowledgment":"用户确认", "hint":"提示",
          "explanation":"本句讲解", "translation":"参考译文", "vocabulary":"词义与搭配",
          "structure":"句子结构", "comparison":"模型建议", "figure":"句图",
          "review_figure":"题目证据图", "question_attempt":"用户首答", "question_language":"语言讲解", "answer":"答案反馈"}


def plain(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 24000:
        raise ValidationError("nonempty_bounded_text_required")
    if contains_answer_signal(value):
        raise ValidationError("question_answer_outside_review")
    return value


def new_section():
    return dict(stage="before_translation", blocks=[], grant=None)


def first(sec, role):
    return next((b for b in sec["blocks"] if b["role"] == role), None)


def first_choice(section):
    """An earlier observation without a choice must not consume the first answer."""
    return next((b for b in section["blocks"] if b["role"] == "question_attempt" and b.get("choice")), None)


def evidence(convo, change, original, *, min_line):
    ref = change.get("evidence", {})
    quote, line = _excerpt(convo.messages, ref, "user", original=original)
    current = convo.current_user()
    if not min_line <= line <= current["metadata"]["rollout_line"]:
        raise ValidationError("evidence_outside_attempt")
    return dict(text=quote, message_id=ref["message_id"], line=line, actor="user")


def question_language_text(message):
    return request_text(message)


_RESUME_EXPLANATION = re.compile(
    r"(?:^|[.!?。！？;；,，\n])\s*(?:"
    r"(?:接下来|现在|请|直接|继续|逐句|给我|帮我){1,4}(?:讲解|讲|解释|翻译)(?:整句|全句|这句(?:话)?|我贴的原文|原文)?"
    r"|(?:(?:please|now|could you|can you)\s+){0,2}"
    r"(?:(?:explain|translate)\s+(?:it|this|directly|(?:this|the|each|every)\s+(?:(?:whole|entire|next|full)\s+)?sentence)"
    r"|(?:give|show)\s+me\s+(?:the\s+)?full\s+(?:translation|explanation))"
    r"(?:\s+(?:now|directly|in full|please))?)(?=\s*(?:[.?!。！？]|$))", re.I)


def _original_request(ctx, state, section, change, original):
    """The pasted source can identify a request, never the learner's own work."""
    current = ctx.current_user()
    ref = change.get("evidence")
    if (not isinstance(ref, dict) or not original or change["unit"] not in (state.get("originals") or ())
            or ref.get("message_id") != current["message_id"] or ref.get("quote") != original
            or question_language_text(current).strip() != original or not re.search(r"[A-Za-z]", original)):
        return False
    # Respect the most recent explicit lesson instruction, including one made
    # on the previous turn. A fresh request can still override a prior hold.
    for row in reversed(ctx.messages):
        if row["role"] != "user" or row["metadata"]["rollout_line"] >= current["metadata"]["rollout_line"]:
            continue
        if (row["metadata"]["rollout_line"] < state["start_line"]
                or row["metadata"]["rollout_line"] <= section.get("since_line", -1)):
            break
        body = question_language_text(row).strip()
        if body.startswith(("<environment_context>", "# AGENTS.md instructions")):
            continue
        addressed = named_questions(body)
        if addressed and change["unit"] not in addressed:
            continue
        directive = _DECLINED_HINT.sub("", body)
        # A paste supplies context. Only an explicit lesson instruction in
        # this attempt may authorize using it as a request for a full diagram.
        if (_INDEPENDENT.search(directive) or _HINT_WORD.search(directive)
                or feedback_withheld(body, body) or _asks_only_point(body, original)):
            return False
        return bool(_RESUME_EXPLANATION.fullmatch(directive.strip(" .,，。!?！？")))
    return False


def question_language_request(ctx, change, original, min_line, tab, active_unit, *, allow_original=False,
                              batch=False):
    request = evidence(ctx, change, "" if allow_original else original, min_line=min_line)
    current = ctx.current_user()
    source = current
    if request["message_id"] != current["message_id"]:
        repair = change.get("display_repair")
        if change["unit"] != active_unit:
            raise ValidationError("current_language_request_required")
        current_text = question_language_text(current).strip()
        earlier = [row for row in reversed(ctx.messages) if row["role"] == "user"
                   and row["metadata"]["rollout_line"] < current["metadata"]["rollout_line"]
                   and not row["content"].lstrip().startswith("<environment_context>")][:2]
        answer_hold = r"(?:先)?(?:不要|不用|别|暂不|不必)(?:把(?:正确)?答案告诉我|告诉我(?:正确)?答案|公布(?:正确)?答案)[。！!]?"
        unit_clarified = re.fullmatch(rf"我说的是第\s*{active_unit[1:]}\s*题(?:[，,]\s*我问的是)?[。！!]?", current_text)
        if unit_clarified and earlier and re.fullmatch(answer_hold, question_language_text(earlier[0]).strip()):
            earlier = earlier[1:]
        elif not re.fullmatch(answer_hold, current_text):
            if not isinstance(repair, dict):
                raise ValidationError("current_language_request_required")
            if (repair.get("message_id") != current["message_id"] or repair.get("quote") != current_text
                    or not re.search(r"HTML.{0,16}(?:没|未|不).{0,5}显示", current_text, re.I)
                    or re.search(r"(?:不要|不用|别|先不).{0,5}(?:补|显示|讲解|解释|翻译)", current_text)):
                raise ValidationError("current_display_repair_required")
        source = earlier[0] if earlier else None
        if not source or source["message_id"] != request["message_id"]:
            raise ValidationError("previous_language_request_required")
    full = question_language_text(source)
    quote = request["text"]
    if quote not in full:
        raise ValidationError("language_request_outside_user_text")
    if allow_original and quote == original == full.strip() and source is current:
        return request
    if _INDEPENDENT.search(_DECLINED_HINT.sub("", full)) and not feedback_withheld(full, quote):
        raise ValidationError("language_feedback_withheld")
    if not language_scope(full, quote, change["unit"], tab, batch=batch):
        if feedback_withheld(full, quote):
            raise ValidationError("language_feedback_withheld")
        raise ValidationError("language_request_required")
    glosses = labelled_glosses(full).get(tab, ())
    if glosses and quote.strip() not in glosses:
        raise ValidationError("exact_labelled_language_gloss_required")
    explicit = re.search(r"翻译|解释|意思|词义|语言|结构|讲解|怎么(?:看懂|读|译|翻|理解)|讲.{0,5}(?:句|词|选项)"
                         r"|\b(?:explain|translate|means?|meaning|tense|grammar)\b", quote, re.I)
    states_choice = re.search(r"(?:我选(?:择)?|答案是|应该选)\s*[A-D]", full, re.I)
    doubt = (re.search(r"(?:没|不)(?:太|大|怎么)?(?:读懂|看懂|理解|翻(?:译)?出来)", quote)
             or (not states_choice and re.search(r"是.{1,45}(?:对吧|吗|么)[？?]?", quote)))
    paraphrase = tab != "STEM" and re.search(re.escape(tab) + r"\s*(?:选项|项)\s*(?:是说|说的是|是指)", quote, re.I)
    numbered_glosses = (re.match(rf"\s*第\s*{change['unit'][1:]}\s*题[，,：: ]", full)
                        and re.search(r"选项有\s*[:：]", full)
                        and re.search(r"(?m)^\s*1\\?[.．、]\s*[\u3400-\u9fff]", full))
    if tab == "STEM" and not states_choice and full.lstrip().startswith(quote):
        reported_stem = (re.match(rf"(?:我看到)?第\s*{change['unit'][1:]}\s*题说[，,：:]", quote)
                         and re.search(r"[？?]$", quote)
                         and re.search(r"(?m)^\s*A\\?[.．、]\s*[\u3400-\u9fff]", full))
        paraphrase = bool(reported_stem or (numbered_glosses and re.search(r"[？?]\s*选项有\s*[:：]$", quote)))
    if tab in {"A", "B", "C", "D"} and not states_choice:
        # A separately labelled Chinese gloss is a language attempt, even without “翻译” in the message.
        marker = rf"(?:\[{tab}\]|{tab}\s*(?:选项|项|[\\]?[.．、:：)）]))"
        if numbered_glosses:
            marker = rf"(?:{marker}|{'ABCD'.index(tab) + 1}\\?[.．、])"
        labelled = re.fullmatch(rf"{marker}[ \t]*[“「『（(]*([\u3400-\u9fff][^\n]*)", quote, re.I)
        if labelled and not re.fullmatch(
            r"(?:对|错|正确|错误|有误|不选|排除|(?:我)?(?:就|不)?选(?:这项|这个))[”」』）)\s。.!！?？\\]*",
            labelled[1],
        ):
            paraphrase = True
    if not (explicit or doubt or (not states_choice and (paraphrase or quote.strip() in glosses))):
        raise ValidationError("language_request_required")
    return request


_TEXT_ONLY = re.compile(
    r"(?:^|[,.;!?，。；！？\n])\s*(?:"
    r"(?:请)?(?:只|仅)(?:要|用|需|给我|给)?(?:纯)?文字|纯文字(?:就行|就好|即可|就可以)"
    r"|(?:不(?:要|用|必|需要)?|别)(?:制|画|出|生成|给我)?(?:句)?图"
    r"|(?:please\s+)?(?:plain text only|text[- ]only|no (?:diagram|figure)s?)"
    r"|(?:(?:please|now|can you|could you|would you)\s+){0,3}(?:translate|explain)\s+"
    r"(?:(?:it|this|that|(?:(?:the|this|that)\s+)?(?:(?:whole|entire|full)\s+)?sentence)\s+)?"
    r"(?:in (?:plain )?text only|without (?:a )?(?:diagram|figure)s?))"
    r"(?=\s*(?:[,.;!?，。；！？\n]|$))", re.I)


def text_only_lesson(ctx, unit, changes):
    """Only an explicit instruction accompanied by actual prose waives this diagram."""
    local = [c for c in changes if c["unit"] == unit]
    if not any(c["role"] in {"translation", "explanation"} for c in local):
        return False
    user = ctx.current_user()
    body = "\n".join(learner_message_spans({**user, "content": question_language_text(user)}))
    body = re.sub(r'\x60{3}.*?\x60{3}|“[^”]*”|"[^"]*"|‘[^’]*’', " ", body, flags=re.S)
    if not _TEXT_ONLY.search(body):
        return False
    if any(c["role"] in {"figure", "refresh_figure"} or c.get("diagram") for c in local):
        raise ValidationError("text_only_lesson_cannot_publish_figure")
    return True


def validate_patch(ctx, state, article, changes, changed):
    """Check one quoted request against all its panels before committing the revision."""
    submitted = {}
    for change in changes:
        unit = change["unit"]
        if (change["role"] == "direct_request" and changed[unit].get("extent") == "sentence"
                and not text_only_lesson(ctx, unit, changes)):
            # A full explanation is published with its current bilingual
            # diagram in the same revision, including an authorized paste.
            _validate_sentence_lesson(ctx, unit, article["sections"][unit]["text"], changes, changed[unit])
        if change["role"] == "question_language":
            pair = (change["unit"], change["evidence"]["message_id"])
            submitted.setdefault(pair, set()).add(change["tab"])
    for (unit, message_id), tabs in submitted.items():
        message = next(m for m in ctx.messages if m["role"] == "user" and m["message_id"] == message_id)
        body = question_language_text(message)
        original = article["sections"][unit]["tabs"]
        requested = {tab for tab in tabs if original[tab] == body.strip()} or requested_tabs(body)
        if requested and tabs != requested:
            raise ValidationError("requested_language_tabs_must_match_patch")
        delivered = {b["tab"] for b in changed[unit]["blocks"]
                     if b["role"] == "question_language" and b.get("figure")}
        if not tabs <= delivered:
            raise ValidationError("question_language_diagram_required")


def _validate_sentence_lesson(ctx, unit, original, changes, section):
    import json
    from .article_figures import read_figure, SENTENCE_PAYLOAD

    submitted = {c.get("block_id", "figure") for c in changes if c["unit"] == unit
                 and c["role"] == "figure" and c.get("kind", "diagram") == "diagram"}
    for block in section["blocks"]:
        if block["role"] != "figure" or block["id"] not in submitted or not visible_block(section, block):
            continue
        models = SENTENCE_PAYLOAD.findall(read_figure(ctx.root, block["figure"]).decode())
        if len(models) != 1:
            continue
        model = json.loads(models[0])
        if model.get("sentence") == original and _complete_panel(model):
            return
    raise ValidationError("complete_sentence_diagram_required")


def _bilingual_panel(ctx, diagram):
    from .article_figures import native_renderer
    if not isinstance(diagram, dict):
        raise ValidationError("question_language_diagram_required")
    model = native_renderer(ctx.repo).normalize(diagram)
    if not _complete_panel(model):
        raise ValidationError("bilingual_question_diagram_required")


def _complete_panel(model):
    nodes = model.get("nodes")
    if not model.get("translation") or not isinstance(nodes, list) or not nodes:
        return False
    if len(nodes) > 1 and not model.get("edges"):
        return False
    for node in nodes:
        if not isinstance(node, dict) or not node.get("translation"):
            return False
        parts = node.get("parts")
        if (not isinstance(parts, list) or not parts
                or any(not isinstance(part, dict) or not part.get("translation") for part in parts)):
            return False
    return True


def visible_block(section, block, *, root=None):
    """Old, unrestricted content cannot be reused when the current view is local."""
    if block["role"] == "review_figure":
        return block.get("tab") in {"STEM", "A", "B", "C", "D"}
    if block["role"] == "question_language":
        local = section.get("local_tabs", {}).get(block["tab"])
        if local or block.get("point_request"):
            return bool(local and block.get("request") == local and block.get("point_request") == local)
    if section.get("stage") == "direct_explanation" and section.get("extent") == "point":
        witness = (section.get("direct_request") or {}).get("message_id")
        if not witness:
            return False
        if "point_request" in block:
            return block["point_request"] == witness
        return _safe_legacy_point(section, block, root)
    return True


_CUE = re.compile(
    r"(?:先|请|试着|注意|看看|看|找|想想|留意|观察|回看|判断|检查|对照|比较|圈出|找出|抓住|"
    r"look at\b|notice\b|check\b|find\b|watch\b|focus on\b|try\b|consider\b)", re.I)


def _local_phrase(phrase, original, request):
    words = _TOKEN.findall(phrase)
    if (not words or phrase not in original or words == _TOKEN.findall(original)
            or not re.search(r"(?<![A-Za-z])" + re.escape(phrase) + r"(?![A-Za-z])", original)):
        raise ValidationError("exact_language_point_required")
    target = _named_point(request, original)
    if target and target.casefold() != phrase.casefold():
        raise ValidationError("point_outside_requested_phrase")
    named = set(_TOKEN.findall(original.lower())) & set(_TOKEN.findall(request.lower()))
    named_phrase = re.search(r"(?<![A-Za-z])" + re.escape(phrase) + r"(?![A-Za-z])", request, re.I)
    if not named_phrase and (named or len(words) * 2 > len(_TOKEN.findall(original))):
        raise ValidationError("point_outside_requested_phrase")


def _short_gloss(text, phrase):
    # Free prose, sentence boundaries and embedded explanations are not a gloss.
    if not isinstance(text, str):
        return False
    text = text.strip().rstrip("。.")
    size = max(1, len(_TOKEN.findall(phrase)))
    return (0 < len(text) <= 16 * size and not re.search(r"[\r\n。？！；，：:;,.!?]", text)
            and len(re.findall(r"[\u3400-\u9fff]", text)) <= 6 * size
            and len(_TOKEN.findall(text)) <= 3 * size)


def _check_point(ctx, section, change, original):
    """Keep an unanswered sentence to a single cue or a bounded source phrase.

    The learner's authorization limits every embedded field. A short gloss still
    needs the tutor to judge whether it would reveal the intended answer.
    """
    request = section["direct_request"]
    role, text = change["role"], plain(change.get("text")).strip()
    message = next((m for m in ctx.messages
                    if m["role"] == "user" and m["message_id"] == request["message_id"]), None)
    if message is None or request["message_id"] != ctx.current_user()["message_id"]:
        raise ValidationError("current_direct_request_required")
    quote = question_language_text(message)
    if any(b.get("point_request") == request["message_id"] and b["id"] != change.get("block_id", role)
           for b in section["blocks"]):
        raise ValidationError("one_local_point_required")
    if any(k in change for k in ("context", "exam_usages", "reading_points", "reading_evidence")):
        raise ValidationError("point_only_diagram_required")
    model = None
    if role == "vocabulary" and isinstance(change.get("diagram"), dict):
        from .article_figures import native_renderer
        model = native_renderer(ctx.repo).normalize(change["diagram"])
    _validate_point(quote, role, text, original, model)


def _validate_point(quote, role, text, original, model):
    """Use the same limits for an authored point and an older saved point."""
    if role == "hint":
        anchors = set(_TOKEN.findall(original.lower())) & set(_TOKEN.findall(text.lower()))
        # The article in “a hint” is not a named source word.
        named = set(_TOKEN.findall(original.lower())) & set(_TOKEN.findall(_HINT_ONLY.sub("", quote).lower()))
        named -= {"the", "a", "an", "i", "me", "it", "this", "that", "can", "could", "may", "have", "get", "on", "in", "for"}
        grammar = re.search(r"主语|谓语|宾语|从句|指代|时态|语态|主干|修饰|连接词|转折"
                            r"|\b(?:clause|subject|verb|object|tense|modifier|pronoun|connector)\b", text, re.I)
        if (not _HINT_WORD.search(quote) or _DECLINED_HINT.search(quote)
                or not _CUE.match(text) or not (anchors or grammar)
                or len(_TOKEN.findall(text)) > 14 or len(re.findall(r"[\u3400-\u9fff]", text)) > 18
                or re.search(r"[。.!?！？；;:：\r\n]", text[:-1])
                or original.rstrip(".!?") in text or (named and not named.intersection(anchors))):
            raise ValidationError("one_local_hint_required")
        return
    # Reserving the full sentence for oneself can coexist with a named
    # word request. A refusal of help on that word still takes precedence.
    directive = _DECLINED_HINT.sub("", quote)
    if (role != "vocabulary" or _HINT_WORD.search(directive)
            or (_INDEPENDENT.search(directive) and not _named_point(quote, original))
            or feedback_withheld(re.sub(
                r"\bno (?:full |whole |complete )?translation\b|(?:不要|别|不用)(?:给我|给出)?(?:整句|全句)(?:译文|翻译)",
                "", quote, flags=re.I), quote)):
        raise ValidationError("only_requested_language_point_is_open")
    if not isinstance(model, dict) or not isinstance(model.get("sentence"), str):
        raise ValidationError("exact_language_point_required")
    phrase = model["sentence"]
    _local_phrase(phrase, original, quote)
    gloss = model.get("translation")
    if not _short_gloss(gloss, phrase) or not model.get("nodes"):
        raise ValidationError("point_only_diagram_required")
    # A local diagram should not carry a second explanation in the ordinary
    # block text or in optional notes, comparisons, lookup entries or examples.
    detail = text.replace(phrase, "").strip(" =＝:：、.。")
    if detail and not _short_gloss(detail, phrase):
        raise ValidationError("point_only_diagram_required")
    for node in model["nodes"]:
        if (not isinstance(node, dict) or any(node.get(k) for k in
                ("note", "breakdown", "comparisons", "vocabulary", "memory_ref", "personal_observation",
                 "comparison_vocabulary"))):
            raise ValidationError("point_only_diagram_required")
        for part in [node, *node.get("parts", [])]:
            if (not isinstance(part, dict) or not isinstance(part.get("text"), str)
                    or part["text"] not in phrase or part.get("sense_cue")
                    or not _short_gloss(part.get("translation"), part["text"])
                    or not _short_gloss(part.get("role"), part["text"])):
                raise ValidationError("point_only_diagram_required")
    if any(not isinstance(edge, dict) or not _short_gloss(edge.get("label"), phrase)
           for edge in model.get("edges", [])):
        raise ValidationError("point_only_diagram_required")


def _safe_legacy_point(section, block, root):
    """Read a pre-witness hint or gloss only when its exact turn can be revalidated."""
    import json
    from .article_figures import read_figure, SENTENCE_PAYLOAD

    request = section["direct_request"]
    original = (section.get("bound_original") or {}).get("text")
    if (not original or not request.get("turn") or request.get("actor") != "user"
            or block.get("actor") != "assistant" or block.get("turn") != request["turn"]
            or section.get("grant") or block.get("role") not in ("hint", "vocabulary")
            or sum(b.get("turn") == request["turn"] for b in section["blocks"]) != 1):
        return False
    try:
        model = None
        if block["role"] == "vocabulary":
            if root is None or not _named_point(request["text"], original):
                return False
            payload, = SENTENCE_PAYLOAD.findall(read_figure(root, block["figure"]).decode())
            model = json.loads(payload)
            if (contains_answer_signal(model) or set(model) - {
                    "schema", "sentence", "translation", "nodes", "edges", "aligned_text", "initial_node"}):
                return False
            for field, spans in model.get("aligned_text", {}).items():
                if field not in ("sentence", "translation") or "".join(s[1] for s in spans) != model[field]:
                    return False
        elif block.get("figure"):
            return False
        _validate_point(request["text"], block["role"], plain(block["text"]).strip(), original, model)
        return True
    except (ValidationError, OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        return False


def add_figure(ctx, state, section, change, block, *, src, config, reading):
    from .article_figures import compile_figure
    unit = change["unit"] + ("-" + block["tab"] if "tab" in block else "")
    if "confirmed_mistakes" in change:
        config = {**config, "confirmed_mistakes": change["confirmed_mistakes"]}
    if "reading_evidence" in change:
        reading = evidence(ctx, {"evidence": change["reading_evidence"]}, src["text"],
                           min_line=max(state["start_line"], section.get("since_line", 0)))
        if "tab" in block:
            cited = next(m for m in ctx.messages if m["role"] == "user" and m["message_id"] == reading["message_id"])
            if not language_scope(question_language_text(cited), reading["text"], change["unit"], block["tab"]):
                raise ValidationError("reading_evidence_outside_question_tab")
    block["figure"], words = compile_figure(ctx, state["binding"], unit, src, config, reading=reading,
                                            reading_points=change.get("reading_points", []),
                                            exam_usages=change.get("exam_usages"))
    if words:
        # New diagrams can refine a phrase without replacing other observations in this unit.
        saved = {(w.get("tab"), w["source_form"]): w for w in section.get("words", [])}
        for word in words:
            saved[block.get("tab"), word["source_form"]] = {
                **word, "tab": block.get("tab"), "message_id": reading["message_id"]}
        section["words"] = list(saved.values())


def exact_choice_and_location(body, unit, request, permission, followup=False):
    permitted_fields = ({"choice", "location"}, {"choice", "reason"}) if permission == "review" and not followup else ({"choice"},)
    if not isinstance(request, dict) or set(request) not in permitted_fields:
        raise ValidationError("exact_choice_and_location_required")
    withheld = r"(?:答案|选项|定位|解析)" if permission == "review" else r"(?:判定|判断|核对|讲评)"
    if re.search(r"(?:不要|不用|别|先不|暂不|不必).{0,10}" + withheld, body):
        raise ValidationError("question_permission_not_confirmed")
    for quote in request.values():
        if not isinstance(quote, str) or not quote or not re.search(r"(?:^|[\s，。？！,!?])" + re.escape(quote), body):
            raise ValidationError("exact_choice_and_location_required")
    number = unit[1:]
    location_check = r"定位(?:也)?(?:定)?准了[，,]\s*对[吗吧]"
    location = (rf"(?:第\s*{number}\s*题|{unit})的?定位句(?:找到了吗|是(?:哪一句|什么))\s*[？?]"
                rf"|{location_check}\s*[？?]"
                r"|第[一二三四五六七八九十\d]+段的?第[一二三四五六七八九十\d]+句"
                r"|(?:因为|根据|这篇文章)第\s*[一二三四五六七八九十\d]+\s*段")
    addressed = rf"(?:这道题|这题|(?:第\s*)?{number}\s*题|{unit})"
    if followup:
        addressed += "?"
    confirmation = r"对[吗吧]|没错吧"
    if "location" in request:
        confirmation += rf"|我(?:一开始|当时|最初)?选对了[，,]\s*{location_check}"
    choice = (rf"(?:所以\s*)?{addressed}"
              rf"(?:应该|应当|可以|就是?)?选(?:择)?\s*([A-D])(?:\s*选项)?\s*(?:吗|吧|[，,]\s*(?:{confirmation}))\s*[？?]")
    selected = re.fullmatch(choice, request["choice"], re.I)
    reason = r"我(?:当时|一开始|最初)?为什么(?:会)?选错(?:来着)?\s*[？?]"
    if (not selected
            or ("location" in request and not re.fullmatch(location, request["location"], re.I))
            or ("reason" in request and not re.fullmatch(reason, request["reason"]))):
        raise ValidationError("question_permission_not_confirmed")
    return selected[1].upper()


def explicit_question(convo, ref, scope, unit, permission, state, section, choice_and_location=None):
    """Interpret a whole current request, after checking the article/question context.
    The tutor determines intended scope. An ambiguous or negative request never
    becomes a full-answer grant on the display channel.
    """
    row = convo.current_user(ref["message_id"])
    body = row["content"].strip()
    if ref["text"] != body or unit != state["active_unit_id"]:
        raise ValidationError("exact_current_question_request_required")
    body = body.rstrip("。？！?! .").strip()
    key = scope["source_id"]
    number = unit[1:]
    if any(q != number for q in re.findall(r"(?:\bQ\s*|第\s*)(\d+)", body, re.I)):
        raise ValidationError("different_question_named")
    if choice_and_location is not None:
        if permission not in {"review", "verdict"} or not first(section, "question_language"):
            raise ValidationError("article_and_question_context_required")
        grant = section.get("grant") or {}
        followup = (permission == "review" and grant.get("permission") == "verdict"
                    and grant.get("unit") == unit and grant.get("source_binding") == scope
                    and isinstance(choice_and_location, dict) and set(choice_and_location) == {"choice"})
        selected = exact_choice_and_location(ref["text"], unit, choice_and_location, permission, followup)
        if permission == "verdict" and (first_choice(section) or {}).get("choice") != selected:
            raise ValidationError("verified_choice_required")
        return selected if followup else None
    explicit = key in body and re.search(rf"(?<!\w){unit}(?!\d)", body, re.I)
    if not explicit:
        # Taking the same question number to another article cannot reuse this request.
        previous = next((r for r in reversed(convo.messages)
                         if r["metadata"]["rollout_line"] < ref["line"] and r["role"] == "assistant"), {})
        text = previous.get("content", "")
        if (not offered_article(text,convo.root,key)
                or not re.search(r"(?<![A-Za-z0-9])" + unit + r"(?!\d)", text)):
            raise ValidationError("article_and_question_context_required")
    text = body.replace(key, "").strip(" /，,：:")
    # Normalize only the addressed question and a polite prefix.
    text = re.sub(rf"^(?:请问|请)?\s*(?:{unit}|第\s*{number}\s*题|这道题|这一题|这题)?[ ，,：:/]*",
                  "", text, count=1, flags=re.I)
    patterns = {
        "answer": r"(?:请)?(?:正确答案是什么|[选答]什么|选哪[一个项]+|答案是什么|(?:告诉我|给我|公布|揭晓|看)[一下]*(?:这题的?)?(?:正确)?答案)",
        "review": r"(?:请)?(?:(?:给我|讲解|公布|给出|看一下)?(?:正确)?答案[和与及、](?:解析|解释)|(?:告诉我)?选什么[，, ]*(?:为什么|并解释原因))",
        "verdict": r"(?:请)?(?:只)?(?:告诉我)?(?:我选[的得]?|我的选择|我选\s*[A-D])?(?:对不对|选对了吗|正确吗|对吗)(?:[，, ]*(?:不(?:要|用)(?:告诉我|公布|说)?(?:正确)?答案))?"
    }
    if permission not in patterns or not re.fullmatch(patterns[permission], text, re.I):
        raise ValidationError("question_permission_not_confirmed")


def prepare_block(ctx, state, section, change, article):
    binding = article["binding"]
    if not isinstance(change, dict):
        raise ValidationError("invalid_section_patch")
    unit, role = change["unit"], change["role"]
    src = article["sections"][unit]
    question = "tabs" in src
    if role == "protect":
        section.clear()
        section.update(new_section())
        section["since_line"] = ctx.current_user()["metadata"]["rollout_line"]
        state["access_epoch"] = uuid4().hex
        return
    if role == "focus":
        return
    if role == "refresh_figure":
        from .article_figures import refresh_sentence_figure
        refresh_sentence_figure(ctx, section, src, change, binding["source_id"])
        return
    first_try = first(section, "first_attempt")
    original = src.get("text", "")
    pasted = role == "direct_request" and not question and _original_request(ctx, state, section, change, original)
    block = dict(role=role, actor="assistant", turn=ctx.turn_id)
    if role in USER_ROLES:
        block.update(evidence(ctx, change, "" if pasted else original,
                              min_line=max(state["start_line"], section.get("since_line", 0))))
    if question:
        if role == "question_attempt":
            if first_choice(section):
                raise ValidationError("first_answer_is_immutable")
            row = next(m for m in ctx.messages if m["role"] == "user" and m["message_id"] == block["message_id"])
            authored = question_language_text(row).strip()
            if (block["text"] not in authored or block["text"].strip() in src["tabs"].values()
                    or authored in src["tabs"].values()):
                raise ValidationError("original_is_not_a_question_attempt")
            if not attempt_in_scope(authored, block["text"], unit):
                raise ValidationError("different_question_named")
            # Only a verified stated choice can be used for verdict-only feedback.
            block["choice"] = stated_choice(authored, block["text"], unit)
            prior = first(section, role)
            if prior and (not block["choice"] or block["line"] <= prior["line"]):
                raise ValidationError("later_verified_choice_required")
        elif role == "question_request":
            if block["line"] <= section.get("since_line", -1):
                raise ValidationError("new_question_request_after_protection_required")
            if change.get("unlocked_question") != binding["source_id"] + "/" + unit:
                raise ValidationError("exact_question_binding_required")
            permission = change.get("permission")
            choice_and_location = change.get("choice_and_location")
            confirmed = explicit_question(ctx, block, binding, unit, permission, state, section, choice_and_location)
            result = query_review(ctx.repo / DEFAULT_OUTPUT, repo_root=ctx.repo, source_id=binding["source_id"],
                                  question_id=unit, unlocked_question=change["unlocked_question"],
                                  source_hash=binding["source_hash"], record_sha256=binding["record_sha256"])
            answer = result["correct_answer"]
            if confirmed is not None and confirmed != answer:
                raise ValidationError("choice_confirmation_does_not_match")
            if permission == "verdict":
                attempted = first_choice(section) or {}
                if not attempted.get("choice"):
                    raise ValidationError("verified_choice_required")
                answer = "你的选择正确。" if attempted["choice"] == answer else "你的选择有误。"
            elif permission == "review" and choice_and_location is None:
                answer += "\n" + result["analysis_text"]
            section["grant"] = {"source_binding": binding, "unit": unit, "permission": permission,
                                "message_id": block["message_id"], "analysis_hash": result["analysis_record_sha256"]}
            state["access_epoch"] = uuid4().hex
            section["blocks"] = [b for b in section["blocks"] if b["role"] != "answer"]
            block = dict(role="answer", actor="source", turn=ctx.turn_id, text=answer, grant=object_sha256(section["grant"]))
        elif role == "review_figure":
            grant = section.get("grant") or {}
            if grant.get("permission") != "review" or grant.get("source_binding") != binding or grant.get("unit") != unit:
                raise ValidationError("exact_review_grant_required")
            review = change.get("review")
            tab = review.get("tab") if isinstance(review, dict) else None
            tab = "STEM" if tab == "stem" else tab
            if not isinstance(tab, str) or tab not in src["tabs"]:
                raise ValidationError("exact_review_tab_required")
            from .article_figures import review_figure
            identity = (ctx.repo.resolve(), binding["source_id"], unit, binding["source_hash"], binding["record_sha256"])
            current = grant.get("message_id") == ctx.current_user()["message_id"]
            token = _publishing_review.set(identity if current else None)
            try:
                figure = review_figure(ctx, binding, unit, review)
            finally:
                _publishing_review.reset(token)
            block.update(tab=tab, figure=figure, grant=object_sha256(grant))
        elif role == "question_language":
            tab = change.get("tab")
            if not isinstance(tab, str) or tab not in src["tabs"]:
                raise ValidationError("exact_question_tab_required")
            original = src["tabs"][tab]
            pasted = (list(src["tabs"].values()).count(original) == 1
                      and _original_request(ctx, state, section, change, original))
            request = question_language_request(ctx, change, src["tabs"][tab],
                        max(state["start_line"], section.get("since_line", 0)), tab, state["active_unit_id"],
                        allow_original=pasted, batch=True)
            block.update(tab=tab, text=plain(change.get("text")), request=request["message_id"])
            body = question_language_text(next(m for m in ctx.messages if m["role"] == "user"
                                               and m["message_id"] == request["message_id"]))
            point = not pasted and (_named_point(body, original) or re.search(
                r"\b(?:the|this|one|only|just) (?:word|phrase|term)\b|只(?:讲|查|问|看|解释)(?:这|一)个词", body, re.I))
            if point:
                if any(k in change for k in ("context", "exam_usages", "reading_points", "reading_evidence")):
                    raise ValidationError("point_only_diagram_required")
                from .article_figures import native_renderer
                model = native_renderer(ctx.repo).normalize(change.get("diagram"))
                _validate_point(body, "vocabulary", block["text"], original, model)
                original = model["sentence"]
                block["point_request"] = request["message_id"]
                section.setdefault("local_tabs", {})[tab] = request["message_id"]
            elif tab in section.get("local_tabs", {}):
                if "diagram" not in change:
                    raise ValidationError("question_language_diagram_required")
                section["local_tabs"].pop(tab)
            if "diagram" in change:
                _bilingual_panel(ctx, change["diagram"])
                figure_input = {"kind":"diagram","data":change["diagram"]}
                if "context" in change:
                    figure_input["context"] = change["context"]
                add_figure(ctx, state, section, change, block, src={"text": original},
                           config=figure_input, reading=None if pasted else request)
            # The complete patch, including any later block of this tab, must
            # supply a current diagram. validate_patch enforces that at commit.
        else:
            raise ValidationError("question_role_requires_exact_scope")
    elif role == "first_attempt":
        if first_try:
            raise ValidationError("first_translation_is_immutable")
        row = next(m for m in ctx.messages if m["role"] == "user" and m["message_id"] == block["message_id"])
        require_translation_attempt(row, block["text"], original)
        attempted = re.sub(r"^(?:第[一二三四五六七八九十0-9]+句|这句|这一句)[，,：: ]*", "", block["text"])
        _validate_followup_text({"followup_status":"prompted"}, attempted)
        dependence = change.get("hint_dependence", "not_observed")
        if dependence not in ("none", "hint", "explanation", "not_observed"):
            raise ValidationError("invalid_hint_dependence")
        if change.get("transcribed") is True:
            block["transcribed"] = True
        block["hint_dependence"] = dependence
        section["stage"] = "after_translation"
    elif role == "direct_request":
        if block["message_id"] != ctx.current_user()["message_id"]:
            raise ValidationError("current_direct_request_required")
        request = question_language_text(ctx.current_user())
        whole = pasted or _RESUME_EXPLANATION.fullmatch(request.strip(" .,，。!?！？"))
        extent = change.get("extent", "sentence" if whole else "point")
        quote = block["text"]
        directive = _DECLINED_HINT.sub("", request)
        limited = (_INDEPENDENT.search(directive) or _HINT_WORD.search(directive)
                   or feedback_withheld(request, quote) or _asks_only_point(request, original))
        asks_hint = extent == "point" and _HINT_WORD.search(quote) and _HINT_WORD.search(directive)
        words = set(re.findall(r"[a-z]+", original.lower()))
        named_point = (extent == "point" and words.intersection(re.findall(r"[a-z]+", quote.lower()))
                       and re.search(r"没读懂|看不懂|什么意思|是不是|是.{1,45}(?:对吧|吗)|只讲|只问", quote))
        explicit_english = _EN_LANGUAGE_REQUEST.search(request) and _EN_LANGUAGE_REQUEST.search(quote)
        if (quote not in request or not (pasted or named_point or asks_hint or explicit_english or re.search(
                r"翻译|译文|怎么译|怎么翻|讲[一解讲下]|解[释析]|意思|词义|结构|时态|比较|怎么理解", quote))
                or (extent == "point" and limited and not (asks_hint or _asks_only_point(request, original)))
                or (extent == "sentence" and not pasted and (
                    limited or not authored_language_request(request, quote) or
                    re.search(r"别翻译|不(?:要|用|必)(?:给|说|讲|翻|译)|先让我|先自己", request)))):
            raise ValidationError("explicit_language_request_required")
        if extent not in {"point", "sentence"}:
            raise ValidationError("invalid_request_extent")
        if extent == "point" and section.get("extent") == "sentence" and not limited:
            # A local follow-up does not withdraw an earlier full-sentence explanation.
            return
        section["stage"] = "after_translation" if first_try and extent == "sentence" else "direct_explanation"
        section["extent"] = extent
        section["direct_request"] = block
        return
    elif role in {"acknowledgment", "transcript_note", "revision"}:
        if not first_try or block["line"] < first_try["line"]:
            raise ValidationError("first_translation_required")
        if role != "transcript_note" and block["line"] <= first_try["line"]:
            raise ValidationError("later_user_message_required")
        if role == "revision":
            _validate_followup_text({"followup_status":"prompted"}, block["text"])
            if change.get("hint"):
                _, hint_line = _excerpt(ctx.messages, change["hint"], "assistant")
                if not first_try["line"] < hint_line < block["line"]:
                    raise ValidationError("invalid_hint_chronology")
                block["hint_message_id"] = change["hint"]["message_id"]
            block["reason"] = change.get("reason", "not_observed")
            if block["reason"] not in {"transcription_correction", "prompted", "not_observed"} or (
                    block["reason"] == "prompted" and "hint_message_id" not in block):
                raise ValidationError("invalid_revision_basis")
    elif role in TEACHING:
        if section["stage"] == "before_translation":
            raise ValidationError("sentence_is_protected")
        if section["stage"] == "direct_explanation" and section.get("extent") == "point":
            _check_point(ctx, section, change, original)
            block["point_request"] = section["direct_request"]["message_id"]
        if role == "comparison":
            source = {**binding, "unit_id": unit}
            if binding["source_id"].startswith("TEMP-"):
                from .util import load_json, text_sha256
                doc = load_json(ctx.root / "materials" / (binding["source_id"] + ".json"))
                source = dict(source_kind="user_provided", source_id=binding["source_id"], unit_id=unit,
                              source_hash=text_sha256(original),
                              original_message=dict(message_id=doc["origin"]["message_id"], quote=original))
            data = dict(source=source, stage=section["stage"], suggestions=change["suggestions"])
            witness = first_try or section["direct_request"]
            data["first_attempt" if first_try else "direct_request"] = dict(
                message_id=witness["message_id"], quote=witness["text"])
            reviewed = render_comparison(ctx.repo, data, lambda: ctx.messages)
            block["suggestions"] = reviewed["suggestions"]
        elif role == "figure":
            add_figure(ctx, state, section, change, block, src=src, config=change, reading=first_try)
        elif role == "vocabulary" and "diagram" in change:
            # A word-only request can display the requested phrase without an entire sentence translation.
            diagram = change["diagram"]
            phrase = diagram.get("sentence") if isinstance(diagram, dict) else None
            if not isinstance(phrase, str) or not phrase.strip() or phrase not in original or phrase == original:
                raise ValidationError("exact_language_point_required")
            block["text"] = plain(change.get("text"))
            add_figure(ctx, state, section, change, block, src={"text": phrase},
                       config={"kind":"diagram","data":diagram},
                       reading=first_try or section.get("direct_request"))
        else:
            block["text"] = plain(change.get("text"))
    else:
        raise ValidationError("unknown_sentence_role")

    if role in USER_ROLES and role != "question_request" and not (role == "question_attempt" and block.get("choice")):
        plain(block["text"])
    block_id = change.get("block_id", role)
    if not isinstance(block_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", block_id):
        raise ValidationError("invalid_block_id")
    if block["actor"] == "user":
        block_id = role + "-" + object_sha256([block["message_id"], block["text"]])[:16]
    if role == "question_language":
        block_id = block["tab"] + "-" + block_id
    block["id"] = block_id
    for i, before in enumerate(section["blocks"]):
        if before["id"] == block_id:
            if before["role"] != block["role"] or (before["actor"] == "user" and block != before):
                raise ValidationError("block_identity_conflict")
            if role == "question_language" and "figure" not in block and before.get("figure"):
                block["figure"] = before["figure"]
            section["blocks"][i] = block
            break
    else:
        section["blocks"].append(block)
