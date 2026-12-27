"""Source-first reading review and exact, receipt-bound teaching readback."""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .errors import ValidationError
from .exam_lexicon import contains_form
from .formal_review_evidence import frozen_messages
from .reading_review_evidence import (
    ASSET_LINK,
    learner_request_start,
    ReadingEvidence,
    _parse_asset,
    _chapter_lookup,
    checked_asset,
    reading_source,
)
from .util import atomic_write_json, file_sha256, learner_message_spans, learner_quote_at, load_json, normalize_sentence, object_sha256

CONTRACT = "english-reading-original-turns/1"
RESULTS = {"corrected", "still_unclear", "partial"}
STAGES = {"before_help", "self_correction", "after_hint", "after_explanation", "after_answer"}
OTHER = {"first_reading", "request", "interface", "no_later_reading", "quoted_material", "uncertain"}
GENERIC = {"什么东西", "不知道", "没读懂", "什么", "一个", "这个", "东西", "什么东西啊", "something"}


def _authored(msg, source):
    if msg["content"].lstrip().startswith(("<environment_context>", "# AGENTS.md instructions")):
        return []
    content = msg["content"]
    content = content[learner_request_start(content):]
    content = ASSET_LINK.sub("", content)
    spans = list(learner_message_spans({**msg, "content": content}, source))
    for original in source.split("\n\n"):
        if len(original.strip()) < 10:
            continue
        spans = [piece for span in spans for piece in span.split(original) if piece.strip()]
    return spans


def _matched(needle, text):
    needle = needle.strip()
    if len(needle) < 2 or needle in GENERIC:
        return False
    if re.search("[a-zA-Z]", needle):
        return bool(re.search(r"(?<![a-zA-Z])" + re.escape(needle) + r"(?![a-zA-Z])", text, re.I))
    return needle in text


def _time(value):
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc).timestamp() if stamp.tzinfo else None
    except (ValueError, TypeError, AttributeError):
        return None


def _earlier(locations, stamp, package, index, other_stamp):
    local = [loc["message"] for loc in locations if loc["package_id"] == package]
    if local:
        return min(local) < index
    a, b = _time(stamp), _time(other_stamp)
    return a is not None and b is not None and a < b


def inventory(repo, state, manifest):
    from .packages import frozen_package_overrides

    overrides = frozen_package_overrides(state, repo, manifest)
    docs = [
        {**r, "path": str(overrides.get(r["package_id"], r["path"]))}
        for r in manifest["package_documents"]
        if reading_source(manifest["source_snapshot"][r["package_id"]])
    ]
    evidence = ReadingEvidence(repo, state, {**manifest, "package_documents": docs})
    all_turns = {}
    teachings = []
    for doc in docs:
        pid = doc["package_id"]
        identity = manifest["source_snapshot"][pid]
        sid = identity["source_id"]
        conv = frozen_messages(doc)
        att = evidence.assets[pid]
        for i, msg in enumerate(conv):
            if msg["role"] == "user":
                spans = _authored(msg, identity.get("source_sentence", ""))
                if not spans:
                    continue
                identity_token = msg.get("message_id") or [pid, i]
                token = object_sha256([sid, identity_token, msg.get("created_at"), msg["content"]])
                row = all_turns.setdefault(
                    token,
                    dict(
                        turn=token,
                        source_id=sid,
                        created_at=msg.get("created_at"),
                        message_id=msg.get("message_id"),
                        spans=spans,
                        occurrences=[],
                        candidates=[],
                    ),
                )
                row["occurrences"].append(
                    {"package_id": pid, "package_sha256": doc["package_sha256"], "message": i}
                )
                continue
            for aid in msg.get("attachment_refs", []):
                pair = next(((j, a) for j, a in enumerate(att) if a["attachment_id"] == aid), None)
                if not pair:
                    continue
                j, a = pair
                if a.get("mime_type") != "text/html":
                    continue
                f = checked_asset(doc, a, figures_only=True)
                if f is None:
                    continue
                try:
                    figures, _ = _parse_asset(f, a["sha256"])
                except (ValueError, TypeError, AttributeError, RecursionError):
                    continue
                for fig, _ in figures:
                    units = [u for u, s in evidence.units[pid].items() if s == fig["sentence"]]
                    if len(units) != 1:
                        continue
                    for fb in fig.get("reading_feedback", []):
                        if not isinstance(fb, dict):
                            continue
                        form, quote, meaning = (fb.get(k, "") for k in ("span", "quote", "correction"))
                        if not all(isinstance(s, str) and s for s in (form, quote, meaning)):
                            continue
                        related = []
                        if fb.get("kind") == "structure":
                            adjacent = {
                                v
                                for edge in fig.get("edges", [])
                                for v in (edge.get("from"), edge.get("to"))
                                if fb.get("node") in (edge.get("from"), edge.get("to"))
                                and v != fb.get("node")
                            }
                            related = [
                                peer["correction"]
                                for peer in fig.get("reading_feedback", [])
                                if peer.get("node") in adjacent
                                and isinstance(peer.get("correction"), str)
                                and len(peer["correction"]) <= 12
                            ]
                        teachings.append(
                            (msg.get("created_at"), sid, units[0], form, quote, meaning, pid, j, i, related)
                        )
    turns = sorted(
        all_turns.values(),
        key=lambda x: (
            _time(x["created_at"]) or 0,
            x["occurrences"][0]["package_id"],
            x["occurrences"][0]["message"],
        ),
    )
    by_source = {}
    for row in turns:
        by_source.setdefault(row["source_id"], []).append(row)
        loc = row["occurrences"][0]
        pid = loc["package_id"]
        i = loc["message"]
        msg = evidence.conversations[pid][i]
        tid = msg.get("metadata", {}).get("turn_id")
        row["teaching_messages"] = [
            j
            for j, n in enumerate(evidence.conversations[pid])
            if n["role"] == "assistant" and n.get("metadata", {}).get("turn_id") == tid
        ] if tid else []
        questions = list(dict.fromkeys(k.split("-")[0] for k in evidence.units[pid] if k.startswith("Q")))
        row["sections"] = {}
        text = msg["content"]
        chapter = _chapter_lookup(text, questions, inline=True)
        for u in [*questions, *[k for k in evidence.units[pid] if k.startswith("S")]]:
            ranges = chapter(u)
            if ranges and ranges != [(0, len(text))]:
                row["sections"][u] = [
                    {"utf8_range": [len(text[:a].encode()), len(text[:b].encode())], "text": text[a:b]}
                    for a, b in ranges
                ]
    for when, sid, unit, form, quote, meaning, pid, j, i, related in teachings:
        source_turns = by_source.get(sid, ())
        # An extreme UTC offset can overflow on the first cross-package comparison.
        # Keep the original error order in that case, including local-only matches.
        if len(source_turns) != len(turns):
            try:
                _time(when)
            except OverflowError:
                source_turns = turns
        # A label in teacher HTML alone is not evidence of the learner's earlier reading.
        if not any(
            _earlier(r["occurrences"], r["created_at"], pid, i, when)
            and r["source_id"] == sid
            and any(quote in t for t in r["spans"])
            for r in source_turns
        ):
            continue
        cid = object_sha256([sid, unit, form, quote, meaning])[:20]
        needles = [
            form,
            quote,
            *related,
            *[s for s in re.split("[，。；、（(）)/＝或]", meaning) if len(s) <= 20],
        ]
        for row in source_turns:
            if row["source_id"] != sid or not any(
                _earlier(
                    [{"package_id": pid, "message": i}],
                    when,
                    loc["package_id"],
                    loc["message"],
                    row["created_at"],
                )
                for loc in row["occurrences"]
            ):
                continue
            if not any(_matched(v, t) for v in needles for t in row["spans"]):
                continue
            if any(c["id"] == cid for c in row["candidates"]):
                continue
            row["candidates"].append(
                dict(
                    id=cid,
                    unit_id=unit,
                    form=form,
                    earlier_reading=quote,
                    meaning=meaning,
                    teaching_package=pid,
                    teaching_message=i,
                    attachment=j,
                )
            )
    body = {
        "contract": CONTRACT,
        "batch_id": manifest["batch_id"],
        "packages": {d["package_id"]: d["package_sha256"] for d in docs},
        "turns": turns,
    }
    return {**body, "source_sha256": object_sha256(body)}, evidence


def _scope_for(state, authority):
    if not authority or not authority.get("batch_id") or not authority.get("writer_receipt_path"):
        return None
    wp = Path(authority["writer_receipt_path"])
    path = state / "nightly" / wp.parent.name / (authority["batch_id"] + ".manifest.json")
    if not path.is_file():
        return None
    m = load_json(path)
    if m.get("reading_followup_contract") != CONTRACT:
        return None
    w = load_json(wp)
    if (
        w.get("mode") != "apply"
        or w.get("receipt_id") != authority["receipt_id"]
        or file_sha256(wp) != authority.get("writer_receipt_sha256")
        or w["manifest_sha256"] != file_sha256(path)
    ):
        raise ValidationError("reading review requires its canonical writer and manifest")
    subset = {p for p, v in w["package_dispositions"].items() if v == "completed"}
    return {**m, "package_documents": [r for r in m["package_documents"] if r["package_id"] in subset]}


def _user_ref(ref, occurrences):
    return any(
        ref.get("package_id") == loc["package_id"]
        and ref.get("package_sha256") == loc["package_sha256"]
        and ref.get("member") == "conversation.json"
        and ref.get("locator")
        in ("/messages/" + str(loc["message"]), "/messages/" + str(loc["message"]) + "/content")
        for loc in occurrences
    )


def _first_turn_unit(data, ep, anchor):
    """Narrow a sealed whole-article source only where that user turn locates the target."""
    idx = anchor.get("evidence_index")
    if type(idx) is not int or not 0 <= idx < len(ep.get("evidence", [])):
        return None
    ref = ep["evidence"][idx]
    pid = ref.get("package_id")
    source = data.identities.get(pid, {})
    article = source.get("reference_id")
    if (not article or source.get("unit_id") != article or source.get("source_id") != ep.get("source_id")
            or source.get("source_hash") != ep.get("source_hash") or ref.get("member") != "conversation.json"):
        return None
    pos = re.fullmatch(r"/?messages/(\d+)(?:/content)?", ref.get("locator", ""))
    rows = data.conversations[pid]
    quote, start = anchor.get("quote"), anchor.get("offset")
    if (not pos or int(pos[1]) >= len(rows) or not isinstance(quote,str) or not quote.strip() or type(start) is not int):
        return None
    message = rows[int(pos[1])]
    if not learner_quote_at(message, source.get("source_sentence") or "", quote, start):
        return None
    u = ep.get("unit_id", "")
    form = data.units[pid].get(u)
    text = message["content"]
    if u.startswith("S"):
        if not form or normalize_sentence(form) not in normalize_sentence(text[:start]):
            return None
    else:
        q = re.fullmatch(r"Q(\d+)(?:-(STEM|[ABCD]))?",u)
        if not q or (not form and not any(k.startswith("Q"+q[1]+"-") for k in data.units[pid])):
            return None
        # Older first-choice reports introduce separate sections with e.g. “26 题：我选 B”.
        heads = list(re.finditer(r"(?m)^[ \t]*(?:#{1,6}[ \t]*)?(?:第[ \t]*)?(\d{1,2})[ \t]*(?:题[ \t]*[:：]|[.．][ \t]*(?=$|我))",text))
        bounded = False
        for n, head in enumerate(heads):
            stop = heads[n+1].start() if n+1<len(heads) else len(text)
            if head[1]==q[1] and head.start()<=start and start+len(quote)<=stop:
                bounded = True
                break
        if heads and not bounded:
            return None
        if not bounded and not (form and normalize_sentence(form) in normalize_sentence(text[:start])):
            return None
        if q[2] in {"A","B","C","D"} and not (form and normalize_sentence(form) in normalize_sentence(text[:start])):
            line = text[text.rfind("\n",0,start)+1:start+len(quote)]
            if not re.search(r"(?<![A-Za-z])"+q[2]+r"\s*(?:项|选项|是)",line):
                return None
    return {"source_id":source["source_id"],"unit_id":u,"article":article}


def validate_review(repo, state, manifest, document):
    """Verify source-turn dispositions, concrete anchors and actual later learner quotes."""
    inv, data = inventory(repo, state, manifest)
    review = document.get("reading_turn_review", {})
    if not inv["packages"]:
        return None
    if review.get("source_sha256") != inv["source_sha256"] or not isinstance(review.get("turns"), list):
        raise ValidationError(
            "reading source review missing or changed; use the frozen learner-turn inventory"
        )
    decisions = {r["turn"]: r for r in review["turns"]}
    if len(decisions) != len(review["turns"]) or set(decisions) != {r["turn"] for r in inv["turns"]}:
        raise ValidationError("reading review must cover every distinct original learner turn")
    from .personal_summary import normalize_key

    eps = {
        (normalize_key(r["key"]), e["episode_id"]): e
        for r in document["records"]
        for e in r.get("episodes", [])
    }
    bindings = {}
    links = []
    outcomes = {}
    for row in inv["turns"]:
        dec = decisions[row["turn"]]
        observations = dec.get("observations", [])
        if not isinstance(observations, list):
            raise ValidationError("invalid reading observations")
        if not observations and (
            dec.get("disposition") not in OTHER or not str(dec.get("reason") or "").strip()
        ):
            raise ValidationError("unlinked learner turn needs its observed disposition and reason")
        candidates = {c["id"]: c for c in row["candidates"]}
        accounted = []
        for ex in dec.get("excluded_candidates", []):
            if not str(ex.get("reason") or "").strip():
                raise ValidationError("candidate exclusion needs its source reason")
            accounted.append(ex["id"])
        for o in observations:
            key, eid, quote, unit, result, stage = (
                o.get(k) for k in ("key", "episode_id", "quote", "unit_id", "result", "stage")
            )
            if not isinstance(key, str):
                raise ValidationError("reading outcome needs a point key")
            key = normalize_key(key)
            ep = eps.get((key, eid))
            if not (
                isinstance(quote, str)
                and quote.strip()
                and any(quote in s for s in row["spans"])
                and ep
                and ep.get("source_id") == row["source_id"]
                and ep.get("unit_id") == unit
                and result in RESULTS
                and stage in STAGES
                and ep.get("reading_outcome") == result
                and ep.get("reading_stage") == stage
                and quote in ep.get("later_observation", "")
            ):
                raise ValidationError("reading outcome lacks matching source words, point, stage or episode")
            idx = ep.get("followup_evidence_index")
            expected = {"self_correction": "self_corrected", "before_help": "independent"}.get(
                stage, "prompted"
            )
            if (
                ep.get("followup_status") != expected
                or type(idx) is not int
                or not 0 <= idx < len(ep["evidence"])
                or not _user_ref(ep["evidence"][idx], row["occurrences"])
            ):
                raise ValidationError("reading outcome must bind the original learner follow-up")
            p = ep["evidence"][idx]["package_id"]
            cat = data.units[p]
            source_forms = [
                s for u, s in cat.items() if u == unit or (u.startswith(unit + "-") and "-" not in unit)
            ]
            form = o.get("source_form")
            if not isinstance(form, str) or not form.strip() or not any(contains_form(s, form) for s in source_forms):
                raise ValidationError("reading point lacks a form in the named source unit")
            if unit.startswith("Q"):
                question = unit.split("-")[0]
                if ep.get("question_id") != question:
                    raise ValidationError("a question observation requires its exact question scope")

                def mentions(value):
                    return {"Q" + (a or b) for a, b in re.findall(r"第\s*(\d+)\s*题|\bQ(\d+)\b", value, re.I)}

                if any(
                    mentions(str(ep.get(field, ""))) - {question}
                    for field in ("first_attempt", "correction", "later_observation", "next_action")
                ):
                    raise ValidationError("split observations that refer to several numbered questions")
                section = row["sections"].get(question)
                if section and not any(quote in part["text"] for part in section):
                    raise ValidationError("learner quote is outside the reviewed question section")
            def same_article(package):
                if package == p:
                    return True
                identity = data.identities.get(package, {})
                expected_hash = data.identities[p].get("source_hash")
                return bool(expected_hash and identity.get("source_hash") == expected_hash
                            and identity.get("source_id") == row["source_id"])
            first_evidence = []
            first_anchor = ep.get("first_attempt_quote")
            first_text = first_anchor.get("quote") if isinstance(first_anchor,dict) else ep.get("first_attempt")
            for ref in ep["evidence"]:
                n = re.fullmatch(r"/messages/(\d+)(?:/content)?", ref.get("locator", ""))
                pp = ref.get("package_id")
                messages = data.conversations.get(pp, [])
                if not n or int(n[1]) >= len(messages) or not same_article(pp):
                    continue
                j = int(n[1])
                original = messages[j]
                if original["role"] != "user" or not any(
                    isinstance(first_text,str) and first_text and first_text in part
                    for part in _authored(original, data.identities[pp].get("source_sentence", ""))
                ):
                    continue
                if any(
                    _earlier(
                        [{"package_id": pp, "message": j}],
                        original.get("created_at"),
                        loc["package_id"],
                        loc["message"],
                        row["created_at"],
                    )
                    for loc in row["occurrences"]
                ):
                    first_evidence.append(ref)
                elif stage == "self_correction" and _user_ref(ref, row["occurrences"]):
                    if original["content"].find(first_text) < original["content"].rfind(quote):
                        first_evidence.append(ref)
            if not first_evidence:
                raise ValidationError(
                    "reading follow-up needs an earlier original first attempt, or an ordered same-turn repair"
                )
            if isinstance(first_anchor,dict):
                i = first_anchor.get("evidence_index")
                if type(i) is not int or not 0<=i<len(ep["evidence"]) or ep["evidence"][i] not in first_evidence:
                    raise ValidationError("the quoted first attempt must be the earlier learner evidence for this follow-up")
            hints = []
            for ref in ep["evidence"]:
                n = re.fullmatch(r"/messages/(\d+)(?:/content)?", ref.get("locator", ""))
                msgs = data.conversations.get(ref.get("package_id"), [])
                if not n or int(n[1]) >= len(msgs) or not same_article(ref.get("package_id")):
                    continue
                msg = msgs[int(n[1])]
                if msg["role"] == "assistant" and any(
                    _earlier(
                        [{"package_id": ref.get("package_id"), "message": int(n[1])}],
                        msg.get("created_at"),
                        loc["package_id"],
                        loc["message"],
                        row["created_at"],
                    )
                    for loc in row["occurrences"]
                ):
                    hints.append((ref, msg))
            expected_hint = {
                "self_correction": "none",
                "before_help": "none",
                "after_answer": "explanation",
                "after_hint": "hint",
                "after_explanation": "explanation",
            }[stage]
            if ep.get("hint_dependence") != expected_hint:
                raise ValidationError("reading stage disagrees with the help actually recorded")
            if result == "corrected" and re.search(
                r"(?:还(?:是|没)|仍然?没)(?:没)?(?:弄清|分清|搞懂|明白)|到底是.{1,35}还是.{1,35}[？?]$", quote
            ):
                raise ValidationError(
                    "a remaining question cannot prove a corrected reading; cite the actual correction"
                )
            if stage in ("before_help", "self_correction"):
                # An earlier occurrence in this same utterance can still be self-corrected.
                same_turn = any(_user_ref(ref, row["occurrences"]) for ref in first_evidence)
                for cid in o.get("candidates", []):
                    c = candidates.get(cid, {})
                    pp = c.get("teaching_package")
                    j = c.get("teaching_message")
                    if same_turn or pp not in data.conversations or type(j) is not int:
                        continue
                    when = data.conversations[pp][j].get("created_at")
                    for ref in first_evidence:
                        fp = ref["package_id"]
                        fi = int(ref["locator"].split("/")[2])
                        if _earlier(
                            [{"package_id": fp, "message": fi}],
                            data.conversations[fp][fi].get("created_at"),
                            pp,
                            j,
                            when,
                        ):
                            raise ValidationError(
                                "the original teaching on this point precedes the claimed independent repair"
                            )
            if expected == "prompted" and not hints:
                raise ValidationError("prompted follow-up needs the earlier teaching message")
            if stage == "after_answer":
                supplied = o.get("answer_evidence")
                if (
                    not isinstance(supplied, dict)
                    or not isinstance(supplied.get("quote"), str)
                    or not supplied["quote"].strip()
                    or not any(
                        supplied.get("package_id") == h["package_id"]
                        and supplied.get("locator") == h["locator"]
                        and supplied["quote"] in msg["content"]
                        for h, msg in hints
                    )
                ):
                    raise ValidationError(
                        "answer-informed understanding must identify the prior answer disclosure"
                    )
            for cid in o.get("candidates", []):
                if (
                    cid not in candidates
                    or candidates[cid]["unit_id"] != unit
                    or not contains_form(candidates[cid]["form"], form)
                ):
                    raise ValidationError("reading candidate must link to its original word or sentence")
                accounted.append(cid)
            binding = {
                "source_id": row["source_id"],
                "unit_id": unit,
                "article": data.identities[p].get("reference_id") or unit,
            }
            identity = (key, eid)
            if identity in bindings and bindings[identity] != binding:
                raise ValidationError("ambiguous reading observation scope")
            bindings[identity] = binding
            links.append(dict(key=key, episode_id=eid, quote=quote, **binding, result=result, stage=stage))
            outcomes[result] = outcomes.get(result, 0) + 1
        if len(accounted) != len(set(accounted)) or set(accounted) != set(candidates):
            raise ValidationError("each suggested later use needs a point link or a specific exclusion")
    for (key, eid), ep in eps.items():
        # A first-attempt quote can locate the unit without proving a later performance.
        reviewed_followup = (key, eid) in bindings
        first = ep.get("first_attempt_quote")
        if isinstance(first, dict) and not reviewed_followup:
            unit = _first_turn_unit(data,ep,first)
            if unit:
                bindings[key,eid] = unit
        idx = ep.get("followup_evidence_index")
        if not isinstance(idx, int) or idx < 0 or idx >= len(ep.get("evidence", [])):
            continue
        p = ep["evidence"][idx].get("package_id")
        if (
            p in inv["packages"]
            and ep.get("followup_status") in ("prompted", "independent", "self_corrected")
            and not reviewed_followup
        ):
            raise ValidationError("published reading follow-up absent from original-turn review: " + key)
    return {
        "source_sha256": inv["source_sha256"],
        "turn_count": len(inv["turns"]),
        "links": links,
        "outcomes": outcomes,
        "bindings": bindings,
        "packages": inv["packages"],
    }


def review_for_publication(repo, state, authority, document):
    manifest = _scope_for(state, authority)
    if not manifest:
        return None
    result = validate_review(repo, state, manifest, document)
    if result:
        result.update(
            writer_sha256=authority["writer_receipt_sha256"],
            receipt_id=authority["receipt_id"],
            input_sha256=object_sha256(document),
        )
    return result


def proof_path(state, receipt_id, digest):
    return state / "local-review" / "reading-followups" / receipt_id / (digest + ".json")


def store_proof(state, check):
    proof = {k: v for k, v in check.items() if k != "bindings"}
    proof["proof_sha256"] = object_sha256(proof)
    path = proof_path(state, check["receipt_id"], check["input_sha256"])
    if path.exists():
        if load_json(path) != proof:
            raise ValidationError("reading source-review proof changed")
        return
    atomic_write_json(path, proof)


def original_exchange_binding(material, pid, episode):
    """Locate a quoted response in its sealed article or question and its adjacent teaching turn."""
    identity = material.identities[pid]
    article, container = identity.get("reference_id"), identity.get("unit_id")
    source, unit = episode.get("source_id"), episode.get("unit_id")
    forms = material.units.get(pid, {})
    question = re.fullmatch(r"(Q\d+)(?:-(STEM|[A-D]))?", unit or "")
    if (not forms or not re.fullmatch(r"EXAM-READING-\d{4}-T\d+", article or "")
            or identity.get("source_id") != source or identity.get("source_hash") != episode.get("source_hash")
            or container not in (article, question[1] if question else article)):
        return None
    first = episode.get("first_attempt_quote", {})
    index = first.get("evidence_index", 0)
    quote = first.get("quote") or episode.get("first_attempt")
    refs = episode["evidence"]
    if type(index) is not int or not 0 <= index < len(refs) or not isinstance(quote, str) or not quote.strip():
        return None
    loc = re.fullmatch(r"/?messages/(\d+)(?:/content)?", refs[index].get("locator", ""))
    rows = material.conversations[pid]
    if not loc or int(loc[1]) >= len(rows):
        return None
    i = int(loc[1])
    msg = rows[i]
    pos = first.get("offset")
    if pos is None and msg["content"].count(quote) == 1:
        pos = msg["content"].index(quote)
    if type(pos) is not int or not learner_quote_at(msg, identity.get("source_sentence", ""), quote, pos):
        return None
    prefix = msg["content"][learner_request_start(msg["content"]):pos + len(quote)]
    earlier = []
    for m in reversed(rows[:i]):
        if m["role"] != "assistant":
            break
        earlier.append(m["content"])
    later = []
    for m in rows[i+1:]:
        if m["role"] != "assistant":
            break
        later.append(m["content"])
    if question:
        q, part = question.groups()
        if episode.get("question_id") != q or q+"-STEM" not in forms:
            return None
        def question_labels(text):
            numbered = {"Q"+(a or b) for a,b in re.findall(r"\bQ\s*(\d{2})\b|(?:第\s*)?(\d{2})\s*题", text, re.I)}
            normalized = normalize_sentence(text).casefold()
            quoted = {u.split("-")[0] for u, value in forms.items() if u.startswith("Q")
                      and len(value.split()) >= 3 and normalize_sentence(value).casefold() in normalized}
            return numbered | quoted
        labels = question_labels(prefix)
        if labels and labels != {q}:
            return None
        if not labels and container != q:
            reply = "\n".join(later)
            reply_labels = question_labels(reply)
            if reply_labels != {q}:
                # A tutor sometimes explains the words of an option separately.
                # Require all its content words, including two unique to that
                # option on this paper, as well as the learner's option letter.
                if reply_labels or part not in {"A","B","C","D"} or unit not in forms:
                    return None
                common = set("a an the of by at for to in from on their they are is be been have has may that".split())
                def words(text):
                    return set(re.findall(r"[a-z]{3,}", text.lower())) - common
                terms = {u: words(v) for u, v in forms.items() if u.startswith("Q")}
                present = words(reply)
                frequency = Counter(word for values in terms.values() for word in values)
                identified = {u for u, values in terms.items() if values <= present
                              and sum(frequency[w] == 1 for w in values) >= 2}
                if unit not in identified or {u.split("-")[0] for u in identified} != {q}:
                    return None
        line = msg["content"][msg["content"].rfind("\n", 0, pos)+1:pos+len(quote)]
        letters = re.findall(r"(?i)(?<![a-z])([a-d])\s*(?:选项|项|[.．：:]\s)|(?:然后|接着)\s*([a-d])\s*[，,]", line)
        if part in {"A","B","C","D"} and { (a or b).upper() for a,b in letters } != {part}:
            return None
        if part == "STEM" and (letters or not re.search(r"题干|题.{0,8}问|以下哪", line)):
            return None
    else:
        if not re.fullmatch(r"S\d+", unit or "") or unit not in forms or episode.get("question_id"):
            return None
        visible = normalize_sentence(prefix)
        candidates = {u for u, value in forms.items() if u.startswith("S") and normalize_sentence(value) in visible}
        if not candidates:
            visible = normalize_sentence("\n".join(earlier))
            candidates = {u for u, value in forms.items() if u.startswith("S") and normalize_sentence(value) in visible}
        if candidates != {unit}:
            return None
    return {"source_id":source, "unit_id":unit, "article":article, "container":container}


def narrow_bindings(scope, episode, witness=None):
    """A verified unit locator refines only same-source article-container bindings."""
    witness = witness or episode.get("reading_unit_binding")
    if not isinstance(witness, dict):
        return
    sid, unit, article = (witness.get(k) for k in ("source_id", "unit_id", "article"))
    if (
        sid != episode.get("source_id")
        or unit != episode.get("unit_id")
        or not re.fullmatch(r"EXAM-READING-\d{4}-T\d+", article or "")
    ):
        return
    for sources, units, questions in list(scope["bindings"]):
        article_binding = units == (article,) and not questions
        q = unit.split("-")[0]
        question_binding = (witness.get("container") == q and unit.startswith(q + "-")
                            and units == (q,) and set(questions) <= {q})
        if sid in sources and (article_binding or question_binding):
            scope["bindings"].remove((sources, units, questions))


def _withheld_sentence_observation(state, item, writer, manifest, roots):
    """Verify a private sentence follow-up when the point also has protected history."""
    from .memory_store import read_lifecycle
    from .personal_summary import _read_record, key_hash

    key, eid = item["key"], item["episode_id"]
    lifecycle = read_lifecycle(state)
    root = state / "personal-summary"
    route = load_json(root / "current.json")["routes"].get(key_hash(key))
    if (not route or lifecycle.get("global_pending") or key in lifecycle.get("pending_keys", {})
            or eid in lifecycle.get("invalidated_episode_ids", [])
            or (key in lifecycle.get("invalidated_summary_keys", [])
                and lifecycle.get("accepted_summary_hashes", {}).get(key) != route["sha256"])):
        return {}
    record = _read_record(root, route)
    episode = next((e for e in record["episodes"] if e["episode_id"] == eid), {})
    binding = {field: item[field] for field in ("source_id", "unit_id", "article")}
    if (episode.get("reading_unit_binding") != binding or episode.get("source_id") != item["source_id"]
            or episode.get("unit_id") != item["unit_id"] or episode.get("question_id")):
        return {}
    refs = episode.get("evidence", [])
    i = episode.get("followup_evidence_index")
    if type(i) is not int or not 0 <= i < len(refs):
        return {}
    ref = refs[i]
    pid = ref.get("package_id")
    doc = next((d for d in manifest["package_documents"] if d["package_id"] == pid), None)
    pos = re.fullmatch(r"/messages/(\d+)(?:/content)?", ref.get("locator", ""))
    if (not doc or writer["package_dispositions"].get(pid) != "completed" or not pos
            or ref.get("package_sha256") != doc["package_sha256"] or ref.get("member") != "conversation.json"):
        return {}
    source = manifest["source_snapshot"][pid]
    path = Path(roots.get(pid, doc["path"])) / "conversation.json"
    if source["source_id"] != item["source_id"] or file_sha256(path) != ref["sha256"]:
        return {}
    messages = load_json(path)["messages"]
    j = int(pos[1])
    if j < len(messages) and any(item["quote"] in text for text in _authored(messages[j], source.get("source_sentence", ""))):
        return episode
    return {}


def readback(repo, state, writer):
    from .memory_query import query_memory_context
    from .memory_store import read_lifecycle

    day = (writer.get("authorization") or {}).get("study_date")
    if not day or not writer.get("batch_id"):
        return None
    path = state / "nightly" / day / (writer["batch_id"] + ".manifest.json")
    if not path.is_file() or load_json(path).get("reading_followup_contract") != CONTRACT:
        return None
    m = load_json(path)
    if file_sha256(path) != writer.get("manifest_sha256"):
        raise ValidationError("reading follow-up manifest hash changed")
    if not any(
        reading_source(m["source_snapshot"][p])
        for p, v in writer["package_dispositions"].items()
        if v == "completed"
    ):
        return None
    rid = writer["receipt_id"]
    state_row = read_lifecycle(state)["pending_receipts"].get(rid, {})
    # A staged, failed or unrelated publication is not evidence of completion.
    pubs = state_row.get("publications", [])
    if not pubs:
        raise ValidationError("reading source review awaits a bound summary publication")
    pub = load_json(state / "memory/publications" / (pubs[-1] + ".json"))
    proof = load_json(proof_path(state, rid, pub["input_sha256"]))
    if (
        pub.get("status") != "ready"
        or proof["writer_sha256"] != pub["writer_receipt_sha256"]
        or proof["proof_sha256"] != object_sha256({k: v for k, v in proof.items() if k != "proof_sha256"})
    ):
        raise ValidationError("reading follow-up proof is not bound to the ready publication")
    roots = None
    protected_sentences = 0
    for item in proof["links"]:
        key = item["key"]
        u = item["unit_id"]
        q = u.split("-")[0] if u.startswith("Q") else None
        result = query_memory_context(
            repo,
            state,
            keys=[key],
            ids=[item["episode_id"]],
            source_id=item["source_id"],
            unit_id=u,
            question_id=q,
            unlocked_question_ids=[q] if q else None,
            max_bytes=16384,
        )
        obs = next((v.get("latest_observation", {}) for v in result["matched"] if v["key"] == key), {})
        if (not obs and re.fullmatch(r"S\d+", u)
                and any(v.get("key") == key and v.get("reason") == "protected" for v in result["unavailable"])):
            from .packages import frozen_package_overrides
            if roots is None:
                roots = frozen_package_overrides(state, repo, m)
            obs = _withheld_sentence_observation(state, item, writer, m, roots)
            protected_sentences += bool(obs)
        if (
            obs.get("episode_id") != item["episode_id"]
            or item["quote"] not in obs.get("later_observation", "")
            or obs.get("reading_outcome") != item["result"]
            or obs.get("reading_stage") != item["stage"]
        ):
            raise ValidationError(
                "reading follow-up unavailable at its exact word and unit: " + key + " / " + u
            )
    return {
        "status": "verified",
        "source_sha256": proof["source_sha256"],
        "turn_count": proof["turn_count"],
        "links_checked": len(proof["links"]),
        "withheld_sentence_links_checked": protected_sentences,
        "outcomes": proof["outcomes"],
        "proof_sha256": proof["proof_sha256"],
    }


def prepare_turn_inventory(repo, state, manifest, work):
    from .cold_storage import guard_write
    from .util import canonical_bytes

    inv, _ = inventory(repo, state, manifest)
    path = work / (inv["source_sha256"] + ".reading-turns.json")
    if path.is_file():
        if load_json(path) != inv:
            raise ValidationError("frozen reading-turn inventory changed")
    else:
        guard_write(path, canonical_bytes(inv))
        atomic_write_json(path, inv)
    return {
        "path": str(path),
        "source_sha256": inv["source_sha256"],
        "turns": len(inv["turns"]),
        "candidate_count": sum(len(r["candidates"]) for r in inv["turns"]),
        "formal_write_count": 0,
    }


def prepare_completed_turns(repo, state, writer_path):
    from .cold_storage import cold_artifacts, cold_directory
    from .packages import validate_canonical_writer_closeout, frozen_package_overrides

    writer = load_json(writer_path)
    batch = writer["batch_id"]
    day = writer_path.parent.name
    if not re.fullmatch(r"EN-BATCH-\d{8}-[A-F0-9]{12}", batch) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise ValidationError("invalid reading writer locator")
    mf = state / "nightly" / day / (batch + ".manifest.json")
    m = load_json(mf)
    writer, m = validate_canonical_writer_closeout(
        state,
        writer_path,
        expected_manifest_path=mf,
        package_root_overrides=frozen_package_overrides(state, repo, m),
    )
    docs = [
        r
        for r in m["package_documents"]
        if writer["package_dispositions"].get(r["package_id"]) == "completed"
    ]

    @cold_artifacts("reading-followup-review")
    def prepare():
        work = cold_directory(state / "local-authoring" / batch, "local-authoring", batch)
        return prepare_turn_inventory(repo, state, {**m, "package_documents": docs}, work)

    return prepare()
