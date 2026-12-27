"""An opt-in Reading A comparison. No template bank, learner state or query cache."""
from collections import defaultdict
from contextlib import closing
import json
import sqlite3

from .errors import ValidationError
from .exam_lexicon import LEXICON_DB, WORD, connect, key
from .util import object_sha256
from .writing_common import (MIN_HITS, READING_PARAGRAPH, READING_SCOPE, _core_form, _count_matches,
                             _reading_index, _reading_paragraphs, source_version)


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValidationError("Repeated candidate or paragraph field")
    return result


def _requests(raw):
    rows = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(rows, list) or not rows:
        raise ValidationError("Supply a list of candidate phrases")
    seen, modes = set(), set()
    for row in rows:
        if not isinstance(row, dict) or "form" not in row or set(row) - {
                "form", "core", "sense", "position", "contexts", "corpus_version", "review_sha256"}:
            raise ValidationError("Unexpected candidate fields")
        form = key(row["form"])
        if form in seen or " ".join(WORD.findall(form)) != form:
            raise ValidationError("Use distinct, contiguous English forms")
        row["form"] = form
        seen.add(form)
        if "core" in row:
            row["core"] = _core_form(form, row["core"])
            if row["core"] == form:
                raise ValidationError("The core must be a shorter phrase within the whole")
        if "sense" in row or "position" in row:
            for field in ("sense", "position"):
                value = row.get(field)
                if not isinstance(value, str) or not any(c.isalpha() for c in value) or value.strip().casefold() in (
                        "unknown", "unverified", "pending", "n/a", "unspecified", "未核实", "待核", "不确定", "未知"):
                    raise ValidationError("State the intended sense and grammatical position")
                row[field] = value.strip()
        if "contexts" in row or "review_sha256" in row:
            if (not isinstance(row.get("contexts"), dict) or not row.get("sense")
                    or not row.get("review_sha256") or not row.get("corpus_version")):
                raise ValidationError("Usage judgments require the complete source-bound review")
        modes.add((row.get("sense"), row.get("position"), "contexts" in row))
    if len(modes) != 1:
        raise ValidationError("Compare only candidates reviewed for the same sense and position")
    return rows


def _originals(source, paragraphs):
    """Align surface runs to original text before counting or accepting any annotation."""
    papers = list(source.execute("SELECT id,year FROM papers WHERE series='I' AND year BETWEEN 2010 AND 2026"))
    if (len(papers) != 17 or {year for _, year in papers} != set(range(2010, 2027))
            or len({ident for ident, _ in papers if ident is not None}) != 17):
        raise ValidationError("Incomplete or ambiguous Reading A edition")
    raw = {}
    for uid, text in source.execute("""
            SELECT u.id, u.text FROM units u JOIN papers p ON p.id=u.paper_id
            WHERE p.series='I' AND p.year BETWEEN 2010 AND 2026 AND u.kind='passage'
              AND u.scope='main' AND u.id LIKE '%:p-section2-part-a-%'"""):
        if uid in raw or not isinstance(text, str) or not text.strip():
            raise ValidationError("Missing or duplicate Reading A original")
        raw[uid] = text
    numbers, originals = defaultdict(set), {}
    for passage, uid, surface, lemma in paragraphs:
        if not all(isinstance(field, str) and field.strip() for field in (surface, lemma)):
            raise ValidationError("Missing surface or lemma index")
        number = int(READING_PARAGRAPH.fullmatch(uid)[3])
        if number in numbers[passage]:
            raise ValidationError("Ambiguous original paragraph")
        numbers[passage].add(number)
        text = raw[uid]
        spans = list(WORD.finditer(text))
        runs = [run.split() for run in surface.split("|") if run.strip()]
        if not spans or [key(m[0]) for m in spans] != [w for run in runs for w in run]:
            raise ValidationError("Surface index differs from original paragraph")
        boundaries = set()
        offset = 0
        for run in runs:
            offset += len(run)
            boundaries.add(offset)
        for i, (a, b) in enumerate(zip(spans, spans[1:]), 1):
            if text[a.end():b.start()].isspace() == (i in boundaries):
                raise ValidationError("Phrase boundaries differ from the original paragraph")
        originals[uid] = (passage, number, text, spans)
    if any(positions != set(range(1, len(positions) + 1)) for positions in numbers.values()):
        raise ValidationError("Missing original paragraph")
    return originals


def _stamp(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _read(repo, forms):
    path = repo / LEXICON_DB
    before = _stamp(path)
    with closing(connect(path)) as source:
        version = source_version(source)
        if not isinstance(version, str) or not version.strip():
            raise ValidationError("Missing Reading A edition")
        paragraphs = list(_reading_paragraphs(source))
        originals = _originals(source, paragraphs)
        runs, lemmas = _reading_index(paragraphs, exact=False)
        positions = {form: [] for form in forms}
        exact = _count_matches(runs, lemmas, forms, exact=True, all_contexts=True)
        merged = _count_matches(runs, lemmas, forms, exact=False, all_contexts=True, positions=positions)
        edition = object_sha256([(uid, surface, lemma, originals[uid][2])
                                 for _, uid, surface, lemma in paragraphs])
    if _stamp(path) != before:
        raise ValidationError("Reading A edition changed during the comparison")
    return version, edition, originals, exact, merged, positions


def _occurrences(form, positions, originals):
    size = len(form.split())
    contexts = defaultdict(list)
    for uid, start in positions:
        (year, article), paragraph, text, spans = originals[uid]
        end = start + size
        offset, stop = spans[start].start(), spans[end-1].end()
        matched = text[offset:stop]
        contexts[uid].append({
            "unit_id":uid, "year":year, "text_number":article, "paragraph_number":paragraph,
            "occurrence":len(contexts[uid]), "offset":offset, "matched_form":matched,
            "exact":" ".join(key(m[0]) for m in spans[start:end]) == form,
            "quote":text[spans[max(0,start-5)].start():spans[min(len(spans),end+5)-1].end()]})
    return dict(contexts)


def _same_use(request, contexts):
    flags = request["contexts"]
    if flags.keys() != contexts.keys():
        raise ValidationError("Every matching paragraph needs its own review")
    accepted, passages, exact = [], set(), 0
    for uid, matches in contexts.items():
        rows = flags[uid]
        if not isinstance(rows, list) or len(rows) != len(matches):
            raise ValidationError("Review each occurrence, including rejected uses")
        for match, pair in zip(matches, rows):
            if not isinstance(pair, list) or len(pair) != 2 or not all(type(flag) is bool for flag in pair):
                raise ValidationError("Expected two boolean judgments for each occurrence")
            if all(pair):
                accepted.append({"unit_id":uid, "occurrence":match["occurrence"]})
                passages.add((match["year"], match["text_number"]))
                exact += match["exact"]
    return {"sense":request["sense"], "position":request["position"], "basis":"coach_supplied",
            "exact_hits":exact, "hits":len(accepted), "texts":len(passages), "examples":accepted}


def compare(repo, raw, *, all_contexts=False):
    requests = _requests(raw)
    forms = {term for row in requests for term in (row["form"], *row["form"].split(), row.get("core")) if term}
    try:
        version, edition, originals, exact, merged, positions = _read(repo, forms)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, ValidationError):
        return {"status":"unverified", "scope":READING_SCOPE, "reading_frequency":"未核实", "ranked":False,
                "items":[{"form":r["form"], "exact":None, "with_word_forms":None, "same_use":None,
                          "source":None, "basis":"未核实"} for r in requests], "formal_write_count":0}

    def evidence(form):
        contexts = _occurrences(form, positions[form], originals)
        first = next((m for group in contexts.values() for m in group if m["exact"]), None)
        if first is None and contexts:
            first = next(iter(contexts.values()))[0]
        return {"form":form, "exact":exact[form], "with_word_forms":merged[form], "source":first}, contexts

    reviewed = "contexts" in requests[0]
    items = []
    for request in requests:
        if request.get("corpus_version", version) != version:
            raise ValidationError("Candidate review belongs to a different corpus version")
        form = request["form"]
        row, contexts = evidence(form)
        row["components"] = {word:evidence(word)[0] for word in dict.fromkeys(form.split())}
        if "core" in request:
            row["core"] = evidence(request["core"])[0]
        row.update(same_use=None, basis="同功能未核实")
        if all_contexts or "sense" in request:
            row["contexts"] = contexts
        if "sense" in request:
            row["review_sha256"] = object_sha256(
                [version, edition, form, request.get("core"), request["sense"], request["position"]])
        if reviewed:
            if request["review_sha256"] != row["review_sha256"]:
                raise ValidationError("The reviewed form, original text or meaning has changed")
            usage = row["same_use"] = _same_use(request, contexts)
            row["basis"] = ("真题常见" if usage["hits"] >= MIN_HITS and usage["texts"] >= 2 else
                            "真题有原例" if usage["hits"] else "未见同功能用例")
        items.append(row)
    if reviewed:
        items.sort(key=lambda row: tuple(-row["same_use"][k] for k in ("exact_hits", "hits", "texts")))
    return {"status":"reviewed" if reviewed else "counts_only", "scope":READING_SCOPE, "corpus_version":version,
            "ranked":reviewed, "items":items, "formal_write_count":0}
