"""Prepare and publish a day of local English feedback from committed learning units."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

from . import reading_preparation
from .answer_safety import contains_answer_signal
from .errors import PipelineError, ValidationError
from .exam_lexicon import LEXICON_DB, WORD, connect, key, paper_counts
from .memory_lifecycle import read_lifecycle
from .packages import frozen_package_overrides, validate_canonical_writer_closeout
from .publication import local_quality_pending
from .sentence_evidence import DIGEST, PACKAGE_ID, package_root, withdrawn_packages
from .util import (
    atomic_write_bytes,
    atomic_write_json,
    exclusive_lock,
    file_sha256,
    learner_message_spans,
    load_json,
    object_sha256,
    parse_iso_date,
    text_sha256,
)

SCHEMA = "english_evening_feedback_v1"
MAIL = re.compile(
    r"(?:第\s*\d+\s*题|(?:正确|标准)答案|正确选项|选项\s*[A-D]|\bQ[1-9]\d\b|^\s*\[[A-D]\])", re.M | re.I
)
FUNCTION_WORDS = frozenset(
    "the a an be being been am is are was were have has had do does did of to at for on in from by with as and or if but so than that which what who whose how when this these those it its we you he she they i us our their them there here his her will would should may might can could shall must not very more most much many some such any other all both each one two also out about".split()
)


def valid_date(day):
    if date.fromisoformat(day).isoformat() != day:
        raise ValidationError("expected an ISO study date")
    return day


def public_text(value, *, maximum=2500):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValidationError("feedback requires bounded, nonempty text")
    if contains_answer_signal(value) or MAIL.search(value):
        raise ValidationError("protected question content in public feedback")
    return value.strip()


def chinese_text(value):
    """Translations and senses need a Chinese gloss, even beside an English label."""
    text = public_text(value)
    body = re.sub(r"^(?:中文)?(?:释义|译文|翻译|解释|含义|词义|解析)?\s*[:：]", "", text)
    han = "".join(re.findall(r"[\u3400-\u9fff\U00020000-\U0002fa1f]", body))
    if not han or re.fullmatch(
        r"(?:(?:中文|释义|译文|翻译|解释|含义|词义|解析)?"
        r"(?:(?:请|详|具体)?(?:见|参见|参考|查看)(?:下方|下文|上方|上文|下面|上面)?(?:的)?"
        r"(?:上文|下文|原文|解析|详解|说明|答案|译文)|"
        r"同上|同前|待补(?:充)?|略|暂无|省略|待定))+", han
    ):
        raise ValidationError("feedback requires a concrete Chinese translation or meaning")
    return text


def _writer_batch(repo, state, day, path, receipt):
    batch = str(receipt.get("batch_id", ""))
    if not re.fullmatch(r"EN-BATCH-\d{8}-[0-9A-F]{12}", batch):
        raise ValidationError("invalid writer batch")
    mp = state / "nightly" / day / (batch + ".manifest.json")
    overrides = frozen_package_overrides(state, repo, load_json(mp))
    r, m = validate_canonical_writer_closeout(
        state, path, expected_manifest_path=mp, package_root_overrides=overrides
    )
    if m["study_date"] != day:
        raise ValidationError("writer receipt study date mismatch")
    if not isinstance(r.get("package_dispositions", {}), dict):
        raise ValidationError("writer package dispositions must be an object")
    return r, m, local_quality_pending(state, path)


def _applied(receipt):
    return receipt.get("mode") == "apply" and receipt.get("status") in {"APPLIED", "PARTIAL", "NO_ACTION"}


def collect_day(repo, state, day):
    """Resolve every successful batch of the original day. Dry runs never contribute."""
    valid_date(day)
    packages, receipts, pending = {}, [], {}
    for path in sorted((state / "receipts/nightly" / day).glob("*.json")):
        r = load_json(path)
        if not _applied(r):
            continue
        r, m, quality = _writer_batch(repo, state, day, path, r)
        receipts.append(r["receipt_id"])
        for pid, digest in zip(r["package_ids"], r["package_sha256s"], strict=True):
            disposition = r.get("package_dispositions", {}).get(pid, "incomplete")
            if quality or disposition != "completed":
                pending[pid] = quality or disposition
                continue
            row = m["source_snapshot"][pid]
            unit = row.get("unit_id") or row.get("sentence_id") or row.get("reference_id") or pid
            record = dict(
                package_id=pid,
                sha256=digest,
                source_id=row.get("source_id") or row.get("reference_id") or pid,
                source_hash=row.get("source_hash"),
                unit_id=unit,
                sentence_id=row.get("sentence_id"),
                paragraph_id=row.get("paragraph_id"),
                question_id=row.get("question_id"),
                source_kind=row.get("source_kind"),
                answer_exposure=row.get("answer_exposure"),
            )
            if pid in packages and packages[pid] != record:
                raise ValidationError("conflicting frozen package identity")
            packages[pid] = record
    for manifest in sorted((state / "packages" / day).glob("*/manifest.json")):
        pending.setdefault(manifest.parent.name, "awaiting_formal_intake")
    lifecycle = read_lifecycle(state)
    withdrawn = withdrawn_packages(lifecycle)
    for pid in set(packages) & withdrawn:
        packages[pid]["withdrawn_episodes"] = sorted(
            eid for eid in lifecycle["invalidated_episode_ids"] if eid.split(":",1)[0] == pid
        )
    if lifecycle.get("global_pending"):
        raise ValidationError("teaching memory is under revision")
    eligible = list(packages.values())
    payload = dict(
        study_date=day,
        receipts=sorted(set(receipts)),
        packages=sorted(eligible, key=lambda x: x["package_id"]),
        pending={k: v for k, v in sorted(pending.items()) if k not in packages},
    )
    payload["scope_sha256"] = object_sha256(payload)
    return payload


def sources_for_day(repo, state, scope):
    groups = {}
    records = {}
    for p in scope["packages"]:
        sid = p["source_id"]
        if sid not in records:
            prepared = state / "reading-preparation" / "articles" / (sid + ".json")
            if prepared.parent != state / "reading-preparation/articles":
                raise ValidationError("invalid source identity")
            records[sid] = (
                reading_preparation.query(state / "reading-preparation", source_id=sid, repo_root=repo)
                if prepared.exists() or re.fullmatch(r"EXAM-READING-\d{4}-T\d+", sid)
                else None
            )
        r = records[sid]
        if r:
            if p["source_hash"] and r["source_hash"] != p["source_hash"]:
                raise ValidationError("reading source has changed")
            name = r.get("reference_id") or sid
            identity = (r["source_id"], r["source_hash"], "article")
            whole = p["unit_id"] == r.get("reference_id")
            units = {
                u["unit_id"]: u["text"]
                for u in r["units"]
                if u.get("kind") == "article"
                and u.get("answer_exposure") == "answer_free"
                and not p.get("question_id")
                and (
                    whole
                    or p["unit_id"] in (u["unit_id"], u.get("paragraph_id"))
                    or p["sentence_id"] == u["unit_id"]
                )
            }
        else:
            name, units = sid, {}
            identity = (sid, p["source_hash"], p["unit_id"])
        gid = object_sha256(identity)[:24]
        group = groups.setdefault(
            gid, dict(id=gid, source_id=sid, name=name, units={}, packages=[], prepared_article=bool(r))
        )
        group["units"].update(units)
        group["packages"].append(p)
    return groups


def counts_for(conn, item):
    rows = paper_counts(conn, key(item))
    result = {}
    for series in ("I", "II"):
        modern = [r for r in rows if r["series"] == series and 2010 <= r["year"] <= 2026 and r["n"]]
        result[series] = {"papers": len({r["year"] for r in modern}), "hits": sum(r["n"] for r in modern)}
    return result


def writing_expressions(repo, *, items, theme=None, function=None, limit=8):
    """Rank relevant candidates from the user's reviewed writing materials and exact requested terms."""
    if not 1 <= limit <= 30 or len(items) > 30 or not (items or theme or function):
        raise ValidationError(
            "provide a writing theme, paragraph function or up to 30 candidate expressions"
        )
    root = repo / "raw/writing_reference/reviewed"

    def approved(name):
        with (root / name).open(encoding="utf-8") as handle:
            return [
                r
                for line in handle
                if line.strip() and (r := json.loads(line)).get("status") in {"approved", "corrected"}
            ]

    def origin(row):
        return {k: row[k] for k in ("approved_id", "source_id", "source_page", "usage_constraints")}

    requested = {key(item): [] for item in items}
    for row in approved("approved_vocabulary.jsonl"):
        item = key(row["normalized"])
        if item in requested or (theme and theme in row["theme"]):
            requested.setdefault(item, []).append(origin(row))
    patterns = [
        dict(template=row["template"], category=row["category"], **origin(row))
        for row in approved("approved_patterns.jsonl")
        if function and function in row["category"]
    ]
    with closing(connect(repo / LEXICON_DB)) as conn:
        words = [
            dict(item=k, counts=counts_for(conn, k), sources=sources) for k, sources in requested.items()
        ]
    words.sort(key=lambda v: (-v["counts"]["I"]["papers"], -v["counts"]["I"]["hits"], v["item"]))
    return dict(
        scope="2010–2026 英语一、二正式卷，各 17 套；词条全部语境",
        expressions=words[:limit],
        patterns=patterns[:limit],
        formal_write_count=0,
    )


def writing_prompt(repo, year, part, paper):
    """Open a single requested task. Illustrated Part B uses the original question image."""
    course = repo / "learning/writing-course-2027"
    if part == "B":
        matches = [
            row
            for row in json.loads((course / "questions.json").read_text(encoding="utf-8"))
            if row.get("year") == year and row.get("exam") == paper and row.get("part") == "B"
        ]
        if len(matches) != 1:
            raise ValidationError("no unique original essay image at that year and paper")
        image = (course / matches[0]["image"]).resolve(strict=True)
        if not image.is_relative_to((course / "questions").resolve()):
            raise ValidationError("essay question image must belong to the course")
        return dict(
            question_id=matches[0]["id"],
            mode="original_image",
            image=str(image),
            source_page=matches[0]["source_pdf_page"],
            formal_write_count=0,
        )
    with closing(connect(repo / LEXICON_DB)) as conn:
        rows = conn.execute(
            "SELECT id,text FROM units WHERE paper_id=? AND kind='writing_prompt' AND id LIKE '%-part-a-%' ORDER BY id",
            (f"{year}-{paper}",),
        ).fetchall()
    if len(rows) != 1 or not rows[0]["text"].strip():
        raise ValidationError(
            "no unique printed Part A prompt at that year and paper; use the named original page"
        )
    return dict(
        question_id=f"E{paper}-{year}-A",
        mode="printed_directions",
        locator=rows[0]["id"],
        directions=rows[0]["text"],
        formal_write_count=0,
    )


def grammar_for(repo, conn, sentences):
    """Only the audited surface forms in the checked Reading A corpus get paper totals."""
    path = repo / "assets/english/review-grammar.json"
    if not path.is_file():
        return {}
    catalog = load_json(path)
    fingerprint = catalog.pop("sha256")
    version = json.loads(conn.execute("SELECT value FROM meta WHERE name='manifest'").fetchone()[0])[
        "corpus_version"
    ]
    if object_sha256(catalog) != fingerprint or catalog["corpus_version"] != version:
        return {}
    normalize = lambda s: " ".join(WORD.findall(s.casefold().replace("’", "'")))
    indexed = {normalize(s): u for u, s in sentences.items()}
    matches = {}
    for key_name, pattern in catalog["patterns"].items():
        hits = pattern["hits"]
        unit_ids = sorted(
            {indexed[normalize(row["sentence"])] for row in hits if normalize(row["sentence"]) in indexed}
        )
        if not unit_ids:
            continue
        counts = {}
        for series in ("I", "II"):
            papers = [
                row["locator"].split(":")[0]
                for row in hits
                if row["locator"].split(":")[0].endswith("-" + series)
            ]
            counts[series] = dict(papers=len(set(papers)), hits=len(papers))
        matches[key_name] = dict(
            title=pattern["title"], scope=catalog["scope"], units=unit_ids, counts=counts
        )
    return matches


def rank_candidates(conn, sentences):
    # Recover the contextual lemma in known paper paragraphs where spelling alone is ambiguous.
    phrases = {r[0] for r in conn.execute("SELECT item FROM phrase_cache")}
    candidates = {}
    word_lemmas = {}
    longest_phrase = max((len(s.split()) for s in phrases), default=0)
    for unit, sentence in sentences.items():
        tokens = [key(t) for t in WORD.findall(sentence)]
        for form in set(tokens):
            if len(form) < 3 or form in FUNCTION_WORDS:
                continue
            if form not in word_lemmas:
                lemmas = [
                    r[0]
                    for r in conn.execute(
                        "SELECT DISTINCT lemma FROM occurrences WHERE surface=? AND lemma_status!='ambiguous_literal'",
                        (form,),
                    )
                ]
                word_lemmas[form] = lemmas[0] if len(lemmas) == 1 else form
            item = word_lemmas[form]
            if item not in FUNCTION_WORDS:
                candidates.setdefault(item, (unit, form, "word"))
        for start in range(len(tokens)):
            for length in range(2, min(longest_phrase, len(tokens) - start) + 1):
                phrase = " ".join(tokens[start : start + length])
                if phrase in phrases and phrase.casefold() in sentence.casefold():
                    candidates.setdefault(phrase, (unit, phrase, "phrase"))
    ranked = []
    for item, (unit, form, kind) in candidates.items():
        counts = counts_for(conn, item)
        if counts["I"]["hits"] or counts["II"]["hits"]:
            ranked.append(dict(item=item, form=form, unit=unit, kind=kind, counts=counts))
    ranked.sort(key=lambda x: (-x["counts"]["I"]["papers"], -x["counts"]["I"]["hits"], x["item"]))
    return {kind: [r for r in ranked if r["kind"] == kind][:14] for kind in ("word", "phrase")}


def _read_capture(state, path):
    """Follow the native v1 receipt contract without opening other days' captures."""
    from .events import LEGACY_EVENT_SCHEMA_VERSION, validate_event
    from .migrations import migration_receipt_identity, validate_migration_receipt

    event = load_json(path)
    try:
        validate_event(event)
    except ValidationError:
        candidates = event.get("candidates")
        signals = event.get("observed_signals", [])
        if (event.get("schema_version") != LEGACY_EVENT_SCHEMA_VERSION
                or not isinstance(event.get("source"), dict)
                or not isinstance(event.get("learning"), dict)
                or not isinstance(signals, list) or not all(isinstance(s, dict) for s in signals)
                or not isinstance(candidates, list) or not all(isinstance(c, dict) for c in candidates)):
            raise
        identity = migration_receipt_identity(event, file_sha256(path))
        sealed = state / "migrations/event-v2" / (identity["migration_id"] + ".json")
        if not sealed.is_file():
            raise
        receipt = load_json(sealed)
        if receipt.get("migration_id") != sealed.stem:
            raise ValidationError("daily capture migration identity changed")
        return validate_migration_receipt(receipt, source_event=event, source_path=path)
    return event


def _day_card_readback(repo, state, day):
    """Read effective captures and current, answer-free observations for this study date.

    This is a delivery prerequisite. It grants no package, print or publication rights.
    Retain only counts and a digest, never a duplicate of personal text.
    """
    from .events import effective_sentence_events
    from .review_history import history_page
    from .views import quick_capture_projection_binding

    events = []
    for path in sorted((state / "events" / day).glob("*.json")):
        event = _read_capture(state, path)
        occurred_at = event.get("occurred_at")
        if not isinstance(occurred_at, str):
            raise ValidationError("daily capture requires a timestamp")
        try:
            event_day = parse_iso_date(occurred_at)
        except (ValueError, OverflowError) as exc:
            raise ValidationError("invalid local capture date") from exc
        if event["event_id"] != path.stem or event_day != day:
            raise ValidationError("daily capture identity or date changed")
        events.append(event)
    captures = quick_capture_projection_binding(
        effective_sentence_events(events, study_date=day), article_id=None, study_date=day
    )
    observations = {}
    withheld = 0
    if (state / "memory/current.json").is_file():
        # The native history reader has its own answer and withdrawal checks.
        # When an entire point is too large, follow its exact episode pages.
        generation = None
        pending = [None]
        while pending:
            point_key = pending.pop()
            offset = 0
            while offset is not None:
                page = history_page(repo, state, day=day, generation=generation,
                                    point_key=point_key, offset=offset, limit=50)
                generation = page["generation"]
                offset = page["next_offset"]
                withheld += page["withheld"]
                for gap in page["incomplete"]:
                    if point_key is not None or not gap.get("continuation"):
                        raise ValidationError("daily observation exceeds the native readback budget")
                    pending.append(gap["continuation"]["point_key"])
                for point in page["points"]:
                    for episode in point["episodes"]:
                        if episode.get("study_date") != day:
                            raise ValidationError("observation from a different study date")
                        identity = (point["key"], episode["episode_id"])
                        observations[identity] = object_sha256([point["summary_sha256"], episode])
    elif (state / "personal-summary/current.json").is_file():
        # Older installations can have summaries without a dated projection.
        # Do not unseal the whole archive to manufacture a day index.
        return dict(captures=captures["effective_event_count"], observations=None,
                    status="summary_index_unavailable", sha256=object_sha256(captures))
    return dict(captures=captures["effective_event_count"], observations=len(observations),
                withheld=withheld, status="partial" if withheld else "read", sha256=object_sha256(
                    [captures, sorted(observations.items()), withheld]))


def article_groups(repo, state, day, *, candidates=False):
    scope = collect_day(repo, state, day)
    scope = {**scope, "card_readback": _day_card_readback(repo, state, day)}
    groups = sources_for_day(repo, state, scope)
    if candidates and groups:
        with closing(connect(repo / LEXICON_DB)) as conn:
            for group in groups.values():
                if group["units"]:
                    group["candidates"] = rank_candidates(conn, group["units"])
                    group["grammar"] = grammar_for(repo, conn, group["units"])
    return scope, groups


def _quote(messages, ref, sentence, *, writing=False, bound_sentence=False, followup=False):
    from .archive import _protected_message_content

    pos = ref.get("message")
    if type(pos) is not int or not 0 <= pos < len(messages):
        raise ValidationError("feedback quote has no exact message")
    msg = messages[pos]
    quote = public_text(ref.get("quote"), maximum=8000 if writing or followup else 650)
    body = msg.get("content", "")
    if msg.get("role") != "user" or not isinstance(body, str):
        raise ValidationError("feedback observation must cite the learner")
    if _protected_message_content(msg):
        raise ValidationError("a protected turn cannot become a public observation")
    if not writing and not bound_sentence and sentence and sentence.casefold() not in body.casefold():
        prompt = ref.get("prompt_message")
        if (
            type(prompt) is not int
            or not 0 <= prompt < pos
            or _protected_message_content(messages[prompt])
            or sentence.casefold() not in str(messages[prompt].get("content", "")).casefold()
        ):
            raise ValidationError("bind the exact source prompt or a frozen single-sentence unit")
        if any(m.get("role") == "user" for m in messages[prompt + 1 : pos]):
            raise ValidationError("ambiguous answer after an intervening user turn")
    if not any(quote in part for part in learner_message_spans(msg, sentence or "")):
        raise ValidationError("the cited words are not a learner-authored span")
    return quote


def _review_plan(plan):
    if plan is None:
        return None
    if (not isinstance(plan, dict) or type(plan.get("minutes")) is not int
            or not isinstance(plan.get("tasks"), list) or not plan["tasks"]):
        raise ValidationError("a timed review requires a total and explicit tasks")
    tasks = []
    for task in plan["tasks"]:
        if not isinstance(task, dict) or type(task.get("minutes")) is not int or task["minutes"] <= 0:
            raise ValidationError("review task minutes must be positive whole numbers")
        tasks.append(dict(label=public_text(task.get("label"), maximum=120), minutes=task["minutes"]))
    if sum(t["minutes"] for t in tasks) != plan["minutes"]:
        raise ValidationError("review minutes do not add up to the requested total")
    return dict(minutes=plan["minutes"], tasks=tasks)


def _structure(sentence, raw_nodes):
    """Resolve local references, with conservative textual nesting for legacy cards."""
    if not isinstance(raw_nodes, list):
        raise ValidationError("sentence nodes must be a list")
    nodes = {}
    for index, raw in enumerate(raw_nodes):
        if not isinstance(raw, dict):
            raise ValidationError("invalid sentence node")
        ident, parent = raw.get("id", f"n{index}"), raw.get("parent")
        if (not isinstance(ident, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", ident)
                or ident in nodes or (parent is not None and not isinstance(parent, str))):
            raise ValidationError("invalid or duplicate sentence node identity")
        span = public_text(raw.get("en"))
        if span not in sentence:
            raise ValidationError("structure span missing from source")
        parts = []
        if "parts" in raw:
            if not isinstance(raw["parts"], list) or not raw["parts"]:
                raise ValidationError("a node breakdown must have parts")
            cursor = 0
            for part in raw["parts"]:
                if not isinstance(part, dict):
                    raise ValidationError("invalid node part")
                en = public_text(part.get("en"))
                start = span.find(en, cursor)
                if start < 0 or WORD.search(span[cursor:start]):
                    raise ValidationError("node parts must cover the exact words in order")
                cursor = start + len(en)
                parts.append(dict(en=en, zh=chinese_text(part.get("zh")), role=public_text(part.get("role"))))
            if WORD.findall(span) != [word for p in parts for word in WORD.findall(p["en"])]:
                raise ValidationError("node parts must preserve the complete words")
        nodes[ident] = dict(id=ident, parent=parent, en=span, zh=chinese_text(raw.get("zh")),
                            role=public_text(raw.get("role")), relation=public_text(raw.get("relation")),
                            parts=parts)
    legacy = not any("parent" in raw for raw in raw_nodes)
    for node in nodes.values():
        # For old cards, show only unambiguous textual containment. A new
        # explicit parent can also represent a non-contiguous attachment.
        span = node["en"]
        if legacy and sentence.count(span) == 1:
            containers = [other for other in nodes.values()
                          if len(other["en"]) > len(span) and span in other["en"]]
            closest = min(containers, key=lambda other: len(other["en"]), default=None)
            if closest and all(other is closest or (
                closest["en"] != other["en"] and closest["en"] in other["en"]
            ) for other in containers):
                node["parent"] = closest["id"]
    for node in nodes.values():
        parent = node["parent"]
        seen = {node["id"]}
        while parent is not None:
            if parent not in nodes or parent in seen:
                raise ValidationError("missing or cyclic sentence parent")
            seen.add(parent)
            parent = nodes[parent]["parent"]
        node["depth"] = len(seen) - 1
    return list(nodes.values())


class _UnreadableOriginal(ValidationError):
    """A source verification failure cannot be fixed by editing the author draft."""


def _dictionary_translations(data):
    """An absent gloss is ordinary. Malformed data must not replace a verified page."""
    if not isinstance(data, (str, bytes)):
        raise _UnreadableOriginal("invalid dictionary entry")
    try:
        entry = json.loads(data)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise _UnreadableOriginal("unreadable dictionary entry") from exc
    if not isinstance(entry, dict):
        raise _UnreadableOriginal("dictionary entry must be an object")
    translations = entry.get("translations", [])
    if not isinstance(translations, list) or any(not isinstance(item, str) for item in translations):
        raise _UnreadableOriginal("dictionary translations must be a list of strings")
    return translations


def _glosses(conn, sentence, supplied=None):
    """Bind optional context glosses by token offset, filling gaps with labelled dictionary glosses."""
    tokens = {m.start(): m.group() for m in WORD.finditer(sentence)}
    glosses = {}
    if supplied is not None:
        if not isinstance(supplied, list):
            raise ValidationError("example glosses must be a list")
        for part in supplied:
            if not isinstance(part, dict):
                raise ValidationError("invalid example gloss")
            form = public_text(part.get("form"), maximum=100)
            positions = [i for i, word in tokens.items() if word == form]
            start = part.get("offset", positions[0] if len(positions) == 1 else None)
            if type(start) is not int or start not in positions or start in glosses:
                raise ValidationError("word gloss needs one exact, unambiguous example token")
            glosses[start] = dict(form=form, offset=start, meaning=chinese_text(part.get("meaning")),
                                  source="context")
    # Older frequency-only databases need no schema upgrade to open a prior draft.
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name IN ('entries','occurrences')")}
    if "entries" in tables:
        for start, form in tokens.items():
            if start in glosses or len(form) > 100:
                continue
            spelling = key(form)
            row = conn.execute("SELECT data FROM entries WHERE item=?", (spelling,)).fetchone()
            if not row and "occurrences" in tables:
                lemmas = conn.execute(
                    "SELECT DISTINCT lemma FROM occurrences WHERE surface=? AND scope='main' "
                    "AND lemma_status!='ambiguous_literal' LIMIT 2", (spelling,)
                ).fetchall()
                if len(lemmas) == 1:
                    row = conn.execute("SELECT data FROM entries WHERE item=?", (lemmas[0][0],)).fetchone()
            if not row:
                continue
            for value in _dictionary_translations(row[0]):
                try:
                    meaning = chinese_text(value)
                except ValidationError:
                    continue
                glosses[start] = dict(form=form, offset=start, meaning=meaning, source="dictionary")
                break
    return [glosses[i] for i in sorted(glosses)]


def _check_semantics(repo, state, group, entry, conn, roots, *, restoring=False):
    if not isinstance(entry, dict):
        raise ValidationError("each feedback group must be an object")
    parts = group["packages"]
    by_pid = {p["package_id"]: p for p in parts}

    def require_public_source(source):
        from .current_unit import capture_identity_issue

        if (source.get("source_kind") not in {"article", "user_provided"}
                or source.get("answer_exposure") != "answer_free"
                or source.get("question_id") is not None or capture_identity_issue(source)):
            raise ValidationError("a public reading card requires answer-free evidence")

    def original(ref, *, reading=False):
        if not isinstance(ref, dict):
            raise ValidationError("evidence must identify a learning package")
        p = by_pid.get(ref.get("package_id"))
        if not p:
            raise ValidationError("source from a different learning unit")
        if reading:
            require_public_source(p)
        if p.get("withdrawn_episodes"):
            raise ValidationError("personal evidence for this package needs renewed scope review")
        pid = p["package_id"]
        if pid not in roots:
            from .archive import _protected_message_sequences
            try:
                root = package_root(repo, state, pid, p["sha256"])
                messages = load_json(root / "conversation.json")["messages"]
                attachments = load_json(root / "manifest.json").get("attachments", [])
                origin = load_json(root / "source.json")["identity"]
            except _READ_ERRORS as exc:
                raise _UnreadableOriginal("missing or mismatched feedback original") from exc
            withheld = _protected_message_sequences(messages, attachments)
            messages = [dict(m, content="") if m.get("sequence") in withheld else m for m in messages]
            roots[pid] = (messages, origin)
        if reading:
            require_public_source(roots[pid][1])
        return roots[pid]

    for field in ("cards", "terms", "patterns", "writing"):
        rows = entry.get(field, [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValidationError("each feedback collection must list objects")
    title = public_text(entry.get("title"), maximum=90)
    mode = entry.get("mode")
    if mode not in {"reading", "writing", "language", "protected"}:
        raise ValidationError("unknown daily learning unit type")
    protected = {p["question_id"] for p in parts if p.get("question_id")}
    if mode != "protected" and protected:
        title += f" · 已学习受保护题目 {len(protected)} 道"
    result = dict(id=group["id"], title=title, mode=mode, cards=[], terms=[], patterns=[], writing=[])
    if mode == "protected":
        if group["units"]:
            raise ValidationError("public studied article language must be covered")
        if any(entry.get(k) for k in ("cards", "terms", "patterns", "writing")):
            raise ValidationError("protected unit can only display its coverage")
        count = len({p.get("question_id") or p["unit_id"] for p in parts})
        result["title"] = f"已学习受保护题目 {count} 道"
        return result
    source_units = group["units"].copy()
    if group["prepared_article"] and mode == "writing":
        raise ValidationError("reading evidence cannot become an essay draft")
    if group["prepared_article"] and not source_units:
        raise ValidationError("question-only groups use protected coverage")
    if not source_units and mode != "writing":
        for p in parts:
            if (
                p["source_kind"] not in {"article", "user_provided"}
                or p["answer_exposure"] != "answer_free"
            ):
                continue
            _, src = original(p, reading=True)
            if not src.get("question_id"):
                source_units[p["unit_id"]] = public_text(src["source_sentence"], maximum=18000)
    cards = entry.get("cards", [])
    if mode == "writing":
        if cards or not entry.get("writing"):
            raise ValidationError("writing feedback requires a real draft")
        for item in entry["writing"]:
            msgs, src = original(item)
            if any(row.get("question_id") is not None or row.get("source_kind") in {"question", "option"}
                   for row in (src, by_pid[item["package_id"]])):
                raise ValidationError("a reading question cannot become a writing draft")
            # A protected writing critique can yield a short author-reviewed draft span only.
            identity = " ".join(
                str(src.get(k, "")) for k in ("unit_id", "source_id", "reference_id", "title")
            )
            writing = src.get("writing_session", {})
            task = writing.get("task", {})
            native_writing = (writing.get("schema") == "english-writing-session/2"
                              and not src.get("question_id") and bool(task.get("task_id"))
                              and src.get("unit_id") == task["task_id"]
                              and src.get("source_hash") == object_sha256(task)
                              and src.get("source_id") == "WRUNIT-" + src["source_hash"][:32])
            if not native_writing and not re.search(r"(?:essay|writing|作文|E(?:I|II)-\d{4}-[AB])", identity, re.I) and (
                src.get("question_id")
                or src.get("source_kind") not in {"user_provided", "article"}
                or src.get("answer_exposure") != "answer_free"
            ):
                raise ValidationError("reading-question evidence cannot become a writing draft")
            if not re.search(r"[A-Za-z]{2,}", item.get("quote", "")):
                raise ValidationError("English writing feedback requires the original English draft")
            draft = _quote(msgs, item, src.get("source_sentence") or "", writing=True)
            stage = item.get("stage")
            if stage not in {"原稿", "提示后改稿", "改稿", "自述独立完成", "帮助程度未记录"}:
                raise ValidationError("writing stage is required")
            if stage == "自述独立完成":
                if not item.get("independence_quote"):
                    raise ValidationError(
                        "independence self-report needs the learner's original statement"
                    )
                _quote(
                    msgs,
                    {**item, "quote": item["independence_quote"]},
                    src.get("source_sentence") or "",
                    writing=True,
                )
            result["writing"].append(
                dict(
                    stage=stage,
                    quote=draft,
                    feedback=public_text(item.get("feedback")),
                    source=f"{item['package_id']} · 消息 {item['message']}",
                )
            )
        if entry.get("terms") or entry.get("patterns"):
            source_units.update({f"D{i + 1}": v["quote"] for i, v in enumerate(result["writing"])})
    if mode != "writing" and not cards:
        raise ValidationError("public feedback requires sentence cards")
    for card in cards:
        unit = card.get("unit")
        if unit not in source_units:
            raise ValidationError("card must bind a known public source sentence")
        sentence = public_text(source_units[unit])
        row = dict(
            unit=unit,
            en=sentence,
            zh=chinese_text(card.get("zh")),
            action=public_text(card["action"]) if card.get("action") else "",
            nodes=_structure(sentence, card.get("nodes", [])),
        )
        if "translation_focus" in card:
            phrase = public_text(card["translation_focus"], maximum=40)
            if row["zh"].count(phrase) != 1:
                raise ValidationError("translation focus must occur exactly once in the complete translation")
            row["translation_focus"] = phrase
        if "focus" in card:
            focus = card["focus"]
            if not isinstance(focus, list) or not focus:
                raise ValidationError("focus must list the decisive spans from this sentence")
            spans = [public_text(span) for span in focus]
            if any(sentence.count(span) != 1 for span in spans):
                raise ValidationError("each focus span must occur exactly once in the original sentence")
            offsets = sorted((sentence.index(span), sentence.index(span) + len(span)) for span in spans)
            if any(current[0] < previous[1] for previous, current in zip(offsets, offsets[1:])):
                raise ValidationError("focus spans cannot overlap")
            row["focus"] = spans
        if card.get("observation"):
            ref = card["observation"]
            msgs, origin = original(ref, reading=True)
            later = None
            if ref.get("followup"):
                followup = ref["followup"]
                if (
                    not isinstance(followup, dict)
                    or type(ref.get("message")) is not int
                    or followup.get("package_id") != ref.get("package_id")
                    or type(followup.get("message")) is not int
                    or followup["message"] <= ref["message"]
                ):
                    raise ValidationError("follow-up requires a later learner message in this attempt")
                status = followup.get("stage")
                if status not in {"提示后复述", "同次自改", "自述理解"}:
                    raise ValidationError(
                        "unsupported follow-up evidence; use native history for independent transfer"
                    )
                later = f"{status} · " + _quote(msgs, followup, sentence, bound_sentence=True, followup=True)
            exact = origin.get("source_sentence", "").strip() == sentence and not origin.get(
                "question_id"
            )
            row["observation"] = dict(
                quote=_quote(msgs, ref, sentence, bound_sentence=exact),
                feedback=public_text(ref.get("feedback")),
                source=f"{ref['package_id']} · 消息 {ref['message']}",
                later=later,
            )
        result["cards"].append(row)
    if mode != "writing":
        # A paragraph or article reference alone does not attest that every sentence was studied.
        studied = {p.get("sentence_id") or p.get("unit_id") for p in parts if not p.get("question_id")}
        if studied.intersection(source_units) - {row["unit"] for row in result["cards"]}:
            raise ValidationError("feedback omitted an explicitly studied sentence")
    for term in entry.get("terms", []):
        unit = term.get("unit")
        form = public_text(term.get("form"), maximum=100)
        item = key(public_text(term.get("item"), maximum=200))
        if unit not in source_units or not re.search(
            r"(?<!\w)" + re.escape(form) + r"(?!\w)", source_units[unit], re.I
        ):
            raise ValidationError("expression missing from its sentence")
        checked_reference(conn, item, form)
        row = dict(item=item, form=form, unit=unit, en=source_units[unit], counts=counts_for(conn, item))
        row.update(pos=public_text(term.get("pos")), collocation=public_text(term.get("collocation")),
                   meaning=chinese_text(term.get("meaning")), translation=chinese_text(term.get("translation")))
        if "user_translation" in term:
            quote = public_text(term["user_translation"], maximum=650)
            matches = [card["observation"] for card in result["cards"]
                       if card["unit"] == unit and card.get("observation")
                       and quote in card["observation"]["quote"]]
            if len(matches) != 1 or matches[0]["quote"].count(quote) != 1:
                raise ValidationError("term comparison must cite one verified translation of its own sentence")
            row["user_translation"] = quote
            row["comparison_context"] = matches[0]["quote"]
        if " " in item:
            row["parts"] = _glosses(conn, form, term.get("parts"))
            if "parts" in term and not term["parts"]:
                raise ValidationError("phrase parts cannot be empty")
            if len(row["parts"]) != len(WORD.findall(form)) and ("parts" in term or not restoring):
                raise ValidationError("phrase parts must account for each word")
        elif "parts" in term:
            raise ValidationError("only a phrase has component meanings")
        if term.get("writing"):
            row.update(
                writing=public_text(term["writing"]),
                example=public_text(term.get("example")),
                example_zh=chinese_text(term.get("example_zh")),
            )
            row["glosses"] = _glosses(conn, row["example"], term.get("glosses"))
        if term.get("exam_example"):
            row["exam_example"] = check_example(conn, term["exam_example"], item=item)
        if term.get("other_uses"):
            row["other_uses"] = []
            for sense in term["other_uses"]:
                if not isinstance(sense, dict):
                    raise ValidationError("each alternate sense must describe its own example")
                kind = sense.get("kind", "exam" if "locator" in sense else "teaching_variant")
                if kind == "exam":
                    checked = check_example(conn, {**sense, "quote": sense.get("example")}, item=item)
                elif kind == "teaching_variant" and "locator" not in sense:
                    quote = public_text(sense.get("example"))
                    checked = dict(quote=quote, translation=chinese_text(sense.get("translation")),
                                   glosses=_glosses(conn, quote, sense.get("glosses")))
                else:
                    raise ValidationError("alternate example needs a verified locator or a teaching label")
                row["other_uses"].append(dict(kind=kind, meaning=chinese_text(sense.get("meaning")), **checked))
        result["terms"].append(row)
    result["terms"].sort(
        key=lambda v: (-v["counts"]["I"]["papers"], -v["counts"]["I"]["hits"], v["item"])
    )
    reviewed_grammar = grammar_for(repo, conn, source_units)
    for pattern in entry.get("patterns", []):
        unit = pattern.get("unit")
        if unit not in source_units:
            raise ValidationError("grammar example has no source sentence")
        examples = [check_example(conn, e) for e in pattern.get("examples", [])]
        locs = [(e["locator"], e["quote"]) for e in examples]
        if len(locs) != len(set(locs)) or not examples:
            raise ValidationError("unique cross-paper grammar evidence required")
        row = dict(
            unit=unit,
            title=public_text(pattern.get("title")),
            relation=public_text(pattern.get("relation")),
            en=source_units[unit],
            examples=examples,
            papers=len({e["paper"] for e in examples}),
        )
        if pattern.get("grammar_id"):
            match = reviewed_grammar.get(pattern["grammar_id"])
            if not match or unit not in match["units"]:
                raise ValidationError("the audited structure does not match this source sentence")
            row.update(counts=match["counts"], scope=match["scope"])
        result["patterns"].append(row)
    result["patterns"].sort(
        key=lambda v: (
            -v.get("counts", {}).get("I", {}).get("papers", 0),
            -v.get("counts", {}).get("I", {}).get("hits", 0),
            -v["papers"],
        )
    )
    return result


def checked_reference(conn, item, form):
    normalize = lambda s: re.sub(r"[^a-z0-9' -]", "", key(s).lower())
    if normalize(item) == normalize(form):
        return
    a, b = normalize(item).split(), normalize(form).split()
    if len(a) != len(b) or any(
        x != y
        and not conn.execute(
            "SELECT 1 FROM occurrences WHERE surface=? AND lemma=? AND lemma_status!='ambiguous_literal' LIMIT 1",
            (y, x),
        ).fetchone()
        for x, y in zip(a, b)
    ):
        raise ValidationError("unverified form/lemma pair")


def check_example(conn, e, item=None):
    if not isinstance(e, dict):
        raise ValidationError("each exam example requires a source object")
    loc = public_text(e.get("locator"), maximum=250)
    quote = public_text(e.get("quote"))
    row = conn.execute(
        "SELECT u.text,u.paper_id,p.year FROM units u JOIN papers p ON p.id=u.paper_id WHERE u.id=? AND u.kind='passage' AND u.scope='main'",
        (loc,),
    ).fetchone()
    if not row or not 2010 <= row["year"] <= 2026 or quote not in row["text"]:
        raise ValidationError("exam example must match the named main-corpus passage")
    if item:
        form = public_text(e.get("form", item), maximum=100)
        if not re.search(r"(?<!\w)" + re.escape(form) + r"(?!\w)", quote, re.I):
            raise ValidationError("exam example lacks the expression")
        checked_reference(conn, item, form)
    return dict(
        locator=loc, paper=row["paper_id"], quote=quote, translation=chinese_text(e.get("translation")),
        glosses=_glosses(conn, quote, e.get("glosses"))
    )


def reference_basis(repo):
    grammar = repo / "assets/english/review-grammar.json"
    with closing(connect(repo / LEXICON_DB)) as conn:
        manifest = conn.execute("SELECT value FROM meta WHERE name='manifest'").fetchone()[0]
    return object_sha256([manifest, file_sha256(grammar) if grammar.is_file() else None,
                          file_sha256(Path(__file__)), file_sha256(Path(__file__).with_name("evening_render.py"))])


def _compile_feedback(repo, state, day, document, scope, groups, *, restoring=False):
    if (
        not groups or not isinstance(document, dict)
        or document.get("schema_version") != SCHEMA
        or document.get("study_date") != day
        or document.get("scope_sha256") != scope["scope_sha256"]
    ):
        raise ValidationError("refresh the exact daily study scope before publishing feedback")
    entries = document.get("groups", [])
    if (not isinstance(entries, list) or len(entries) != len(groups)
            or any(not isinstance(v, dict) or not isinstance(v.get("id"), str) for v in entries)
            or {v["id"] for v in entries} != set(groups)):
        raise ValidationError("feedback must cover each completed learning group exactly once")
    if document.get("reviewed_visibility") != "answer_free":
        raise ValidationError("an answer-free semantic review is required")
    roots = {}
    with closing(connect(repo / LEXICON_DB)) as conn:
        content = [_check_semantics(repo, state, groups[v["id"]], v, conn, roots, restoring=restoring)
                   for v in entries]
    return content, _review_plan(document.get("review_plan"))


def _delivery_receipt(repo, day, document, scope, content, path, digest):
    return dict(
        status="READY",
        study_date=day,
        scope_sha256=scope["scope_sha256"],
        writer_receipts=scope["receipts"],
        card_readback=scope["card_readback"],
        groups=len(content),
        completed_packages=len(scope["packages"]),
        pending=scope["pending"],
        page=str(path),
        page_sha256=digest,
        author_sha256=object_sha256(document),
        reference_basis=reference_basis(repo),
        brief=[
            {
                "title": v["title"],
                "units": len(v["cards"]),
                "first_action": next((c["action"] for c in v["cards"] if c["action"]), None),
                "expressions": [t["item"] for t in v["terms"][:3]],
                "writing_transfer": next(({"item":t["item"], "use":t["writing"]} for t in v["terms"] if t.get("writing")), None),
            }
            for v in content
        ],
        formal_write_count=0,
    )


def _render_feedback(repo, day, scope, compiled):
    from .evening_render import render

    content, plan = compiled
    return render(day, content, {**scope, "review_plan": plan,
                                 "history_available": (repo / "review/personalized/history/index.html").is_file()})


def _verify_current_day(repo, state, day, scope):
    if (collect_day(repo, state, day)["scope_sha256"] != scope["scope_sha256"]
            or _day_card_readback(repo, state, day) != scope["card_readback"]):
        raise ValidationError("day scope changed during rendering")


def _publish(repo, state, day, document, scope, compiled, *, rendered=None):
    day_state = state / "evening-feedback" / day
    path = repo / "review/personalized" / day / "index.html"
    # A validated draft survives a renderer/interrupted-write failure. No writer is replayed.
    atomic_write_json(day_state / "author.json", document)
    page = _render_feedback(repo, day, scope, compiled) if rendered is None else rendered
    _verify_current_day(repo, state, day, scope)
    atomic_write_bytes(path, page.encode())
    result = _delivery_receipt(repo, day, document, scope, compiled[0], path, text_sha256(page))
    atomic_write_json(day_state / "current.json", result)
    return result


def publish_day(repo, state, day, document):
    valid_date(day)
    with exclusive_lock(state / "locks" / f"evening-{day}.lock"):
        scope, groups = article_groups(repo, state, day)
        compiled = _compile_feedback(repo, state, day, document, scope, groups)
        return with_paper_entry(_publish(repo, state, day, document, scope, compiled))


def with_paper_entry(result):
    if result.get("status") != "READY":
        return result
    return {**result, "paper_recall": {
        "study_date": result["study_date"], "scope_sha256": result["scope_sha256"],
        "plan_argv": ["scripts/english_recall_paper.py", "plan", "--day", result["study_date"]],
    }}


def resume_day(repo, state, day):
    valid_date(day)
    try:
        return _resume_day(repo, state, day)
    except _READ_ERRORS as exc:
        return _pending_feedback(repo, state, day, exc)


def _resume_day(repo, state, day):
    """Return a verified page, rebuild just that page, or request the missing author coverage."""
    with exclusive_lock(state / "locks" / f"evening-{day}.lock"):
        scope, groups = article_groups(repo, state, day)
        base = dict(study_date=day, scope_sha256=scope["scope_sha256"], pending=scope["pending"],
                    card_readback=scope["card_readback"],
                    formal_write_count=0)
        if not groups:
            return {**base, "status": "NO_COMPLETED_UNITS"}
        day_state = state / "evening-feedback" / day
        author_path, receipt_path = day_state / "author.json", day_state / "current.json"
        required = {
            **base,
            "status": "AUTHORING_REQUIRED",
            "next_action": "prepare-evening-feedback",
            "groups": list(groups),
            "prior_draft": str(author_path) if author_path.is_file() else None,
        }
        try:
            draft = load_json(author_path) if author_path.is_file() else {}
        except ValueError:
            return {**required, "reason": "invalid_author_document"}
        if draft.get("scope_sha256") != scope["scope_sha256"]:
            return required
        try:
            receipt = load_json(receipt_path) if receipt_path.is_file() else {}
        except ValueError:
            receipt = {}
        # Older, already published v1 cards did not carry phrase component
        # meanings. Only the exact recorded draft qualifies for that fallback.
        restoring = (receipt.get("status") == "READY" and receipt.get("study_date") == day
                     and receipt.get("scope_sha256") == scope["scope_sha256"]
                     and receipt.get("author_sha256") == object_sha256(draft))
        try:
            compiled = _compile_feedback(repo, state, day, draft, scope, groups, restoring=restoring)
        except _UnreadableOriginal:
            raise
        except (ValidationError, TypeError, KeyError):
            return {**required, "reason": "review_author_content"}
        page = repo / "review/personalized" / day / "index.html"
        rendered = None
        if restoring and page.is_file():
            # Rebuild the public summary from the checked author document.
            # Never echo unverified receipt fields. Pending reasons are live.
            rendered = _render_feedback(repo, day, scope, compiled)
            expected = _delivery_receipt(repo, day, draft, scope, compiled[0], page, text_sha256(rendered))
            cached = {k: receipt.get(k) for k in expected}
            cached["pending"] = scope["pending"]
            if object_sha256(cached) == object_sha256(expected) and file_sha256(page) == expected["page_sha256"]:
                _verify_current_day(repo, state, day, scope)
                return with_paper_entry(expected)
        return with_paper_entry(_publish(repo, state, day, draft, scope, compiled, rendered=rendered))


_READ_ERRORS = (OSError, ValueError, KeyError, TypeError, sqlite3.Error, PipelineError)


def _pending_readback(repo, state, day):
    """Diagnose each original independently. Never promote a partial batch to completed."""
    completed, readable, missing, receipts = set(), set(), set(), set()
    unverified = 0
    for path in sorted((state / "receipts/nightly" / day).glob("*.json")):
        try:
            receipt = load_json(path)
            if not _applied(receipt):
                continue
        except _READ_ERRORS:
            unverified += 1
            continue
        try:
            receipt, _, quality = _writer_batch(repo, state, day, path, receipt)
            receipts.add(receipt["receipt_id"])
        except _READ_ERRORS:
            quality = "unverified"
            unverified += 1
        ids, hashes = receipt.get("package_ids"), receipt.get("package_sha256s")
        if not isinstance(ids, list) or not isinstance(hashes, list) or len(ids) != len(hashes):
            continue
        for pid, digest in zip(ids, hashes, strict=True):
            match = isinstance(pid, str) and PACKAGE_ID.fullmatch(pid)
            if (not match or "-".join(match.groups()) != day
                    or not isinstance(digest, str) or not DIGEST.fullmatch(digest)):
                continue
            try:
                package_root(repo, state, pid, digest)
            except _READ_ERRORS:
                missing.add((pid, digest))
                continue
            readable.add((pid, digest))
            dispositions = receipt.get("package_dispositions")
            if not quality and isinstance(dispositions, dict) and dispositions.get(pid) == "completed":
                completed.add((pid, digest))

    def identities(rows):
        return [dict(package_id=pid, sha256=digest) for pid, digest in sorted(rows)]

    return dict(verified_receipts=sorted(receipts), unverified_receipt_count=unverified,
                verified_completed=identities(completed), readable_originals=identities(readable),
                unavailable_originals=identities(missing))


def _pending_feedback(repo, state, day, exc):
    try:
        progress = _pending_readback(repo, state, valid_date(day))
    except _READ_ERRORS as diagnostic:
        progress = {"readback_error": type(diagnostic).__name__}
    return {
        "status": "FEEDBACK_PENDING",
        "study_date": day,
        "reason": type(exc).__name__,
        **progress,
        "next_action": "resume-evening-feedback",
        "formal_write_count": 0,
    }


def after_formal(repo, state, receipt, local):
    """A teaching delivery failure cannot alter a committed receipt or a learning event."""
    if not isinstance(receipt, dict):
        return {"status": "NO_STUDY_DATE", "formal_write_count": 0}
    authorization = receipt.get("authorization")
    day = authorization.get("study_date") if isinstance(authorization, dict) else None
    if not isinstance(day, str) or not day:
        match = re.fullmatch(
            r"EN-BATCH-(\d{4})(\d{2})(\d{2})-[A-F0-9]{12}", str(receipt.get("batch_id", ""))
        )
        if not match:
            return {"status": "NO_STUDY_DATE", "formal_write_count": 0}
        day = "-".join(match.groups())
    if not isinstance(local, dict) or local.get("status") != "VERIFIED_CURRENT":
        return {"status": "WAITING_FOR_NATIVE_READBACK", "study_date": day, "formal_write_count": 0}
    try:
        return resume_day(repo, state, day)
    except _READ_ERRORS as exc:
        return _pending_feedback(repo, state, day, exc)
