"""Current writing forms, kept separately from the printed syllabus and learner events."""
from collections import Counter
from contextlib import closing
from functools import cached_property

from .errors import ValidationError
from .exam_lexicon import LEXICON_DB, WORD, connect, key
from .util import file_sha256, load_json
from .writing_common import READING_PARAGRAPH, reading_counts, source_version
from .writing_materials import COURSE

VOCAB = COURSE / "作文词库·英一阅读换写.json"
PLAN = COURSE / "考前逐日计划.json"
STATUS = {
    "attested_original": "原写见于正文", "attested_replacement": "换用正文原词块",
    "adapted": "据正文改写", "original_with_core": "保留原写，复盘正文词块",
    "retained_with_context": "保留原义，另列相关原文", "retained": "保留原义",
}


def _review_inventory(repo, vocab, choices):
    """Check the actual course rows, not just the files a review chose to name."""
    from .writing_templates import ARGUMENTS, GUIDE
    from .writing_themes import BOOK
    entries = vocab["entries"]
    items, pending = {}, []
    originals = Counter()
    aspects = {}
    for ident, row in entries.items():
        if (not isinstance(row, dict) or row.get("id") != ident or row.get("status") not in STATUS or
                any(not isinstance(row.get(k), str) or not row[k].strip()
                    for k in ("usage", "source_en", "en", "group", "kind"))):
            raise ValidationError("作文换写条目缺少处置或使用依据：" + ident)
        if row["kind"] == "scene" and not row.get("source"):
            raise ValidationError("可迁用的场景词块缺少正文出处：" + ident)
        if row["kind"] == "aspect":
            parts = ident.split(":", 2)
            if len(parts) != 3 or parts[1] != row["group"] or tuple(parts[1:]) in aspects:
                raise ValidationError("六大方面的原词项标识不唯一：" + ident)
            aspects[tuple(parts[1:])] = ident
        originals[row["group"], row["kind"], row["source_en"].strip()] += 1
        status = row["status"]
        decision = row.get("decision", "retain" if status in {"retained", "retained_with_context", "original_with_core"}
                           else "conditional" if status == "adapted" else "adopt")
        if decision not in {"adopt", "retain", "conditional"}:
            raise ValidationError("作文复核处置无效：" + ident)
        items[ident] = {"decision": decision, "reason": row["usage"], "status": status}

    def check(ident, original):
        if ident not in entries or original.strip() != entries[ident]["source_en"].strip():
            raise ValidationError("现行课件词条缺少同版复核：" + ident)

    if (repo / BOOK).is_file():
        for group in load_json(repo / BOOK)["groups"]:
            for row in group["items"]:
                check(row["id"], row["en"])
    if (repo / ARGUMENTS).is_file():
        for aspect in load_json(repo / ARGUMENTS)["aspects"]:
            aid = aspect["id"]
            check("F:" + aid, aspect["frame_en"])
            for row in aspect["items"]:
                check(aspects.get((aid, row["id"]), aid + ":" + row["id"]), row["en"])
            for role, part in aspect.get("comparison", {}).items():
                check("D:" + aid + ":" + role, part["en"])
    if (repo / GUIDE).is_file():
        for pid, guide in load_json(repo / GUIDE).items():
            parts = [("forecast-block", en) for en, _ in guide.get("blocks", [])]
            parts.extend(("reading-link", en) for en in guide.get("reading", []))
            for kind, en in parts:
                original = (pid, kind, en.strip())
                originals[original] -= 1
                if originals[original] < 0:
                    raise ValidationError("预测取词的原条目缺少复核：" + pid + " " + en)

    active = repo / "intake/writing-view/current.json"
    modules = load_json(active)["modules"] if active.is_file() else []
    reviews = vocab.get("template_reviews", {})
    for row in [*modules, *(c for c in choices if c["kind"] == "template")]:
        ident = row["event_id"]
        review = reviews.get(ident)
        if review is None:
            pending.append(ident)
            continue
        if (not isinstance(review, dict) or review.get("expression") != row["expression"]
                or review.get("decision") not in {"adopt", "retain", "conditional"}
                or not isinstance(review.get("reason"), str) or not review["reason"].strip()):
            raise ValidationError("活动作文模板的版本、处置或依据待核：" + ident)
        items[ident] = {k: review[k] for k in ("decision", "reason")}
    return {"items": items, "pending": pending, "complete": not pending}


def paragraphs(source, ids):
    """Read only the original paragraphs located by a verified body count."""
    result = {}
    locators = list(dict.fromkeys(ids))
    # Counts-only legacy indexes cannot attest an original quotation. Callers
    # can keep verified counts, while mandatory source checks still fail closed.
    if locators and not any(row[1] == "text" for row in source.execute("PRAGMA table_info(units)")):
        return result
    for start in range(0, len(locators), 500):
        batch = locators[start:start + 500]
        placeholders = ",".join("?" for _ in batch)
        for uid, text in source.execute(f"SELECT id,text FROM units WHERE id IN ({placeholders})", batch):
            match = READING_PARAGRAPH.fullmatch(uid)
            if not match:
                raise ValidationError("阅读原段定位无效：" + uid)
            if isinstance(text, str) and text.strip():
                result[uid] = {"year": int(match[1]), "text": int(match[2] or 1),
                               "paragraph": int(match[3]), "paragraph_text": text, "unit_id": uid}
    return result


def literal_source(paragraph, form, *, expected=None):
    """Bind the exact surface phrase to original Unicode offsets, without joining punctuation."""
    if not paragraph:
        return None
    text = paragraph["paragraph_text"]
    target = list(WORD.finditer(form))
    if not target or any(not form[a.end():b.start()].isspace() for a, b in zip(target, target[1:])):
        return None
    tokens = [key(m.group()) for m in target]
    words = list(WORD.finditer(text))
    for i in range(len(words) - len(tokens) + 1):
        window = words[i:i + len(tokens)]
        if ([key(m.group()) for m in window] != tokens
                or any(not text[a.end():b.start()].isspace() for a, b in zip(window, window[1:]))):
            continue
        start, end = window[0].start(), window[-1].end()
        span = {"offset": start, "length": end - start, "quote": text[start:end]}
        if expected is None or expected == span:
            return {**paragraph, "matched_span": span}
    return None


def _verify_sources(source, vocab):
    references = [r["source"] for r in vocab["entries"].values() if "source" in r]
    if any(not isinstance(s, dict) or not isinstance(s.get("form"), str) or not s["form"].strip()
           or not all(str(s.get(k, "")).isdigit() for k in ("year", "text", "paragraph")) for s in references):
        raise ValidationError("作文阅读出处须包含原词、年份、篇号和段号")
    forms = {_frequency_key(s["form"]) for s in references}
    forms.update(_frequency_key(row["en"]) for row in vocab["entries"].values()
                 if "/" not in row["en"] and "[" not in row["en"])
    if not forms:
        return
    # Use the public counter on the same corpus snapshot. Only the exact pass
    # needs every paragraph to verify the cited source, not just two examples.
    exact = reading_counts(source, forms, exact=True, all_contexts=True)
    merged = reading_counts(source, forms)
    for f in forms:
        if not f or vocab["frequencies"].get(f) != [r[k] for r in (exact[f], merged[f]) for k in ("hits", "texts")]:
            raise ValidationError("作文词频与正文不符：" + f)
    locators = {uid for row in exact.values() for uid in row["examples"]}
    by_position = {}
    for uid in locators:
        match = READING_PARAGRAPH.fullmatch(uid)
        by_position[int(match[1]), int(match[2] or 1), int(match[3])] = uid
    located = []
    for row in vocab["entries"].values():
        if "source" not in row:
            continue
        ref = row["source"]
        f = _frequency_key(ref["form"])
        uid = by_position.get(tuple(int(ref[k]) for k in ("year", "text", "paragraph")))
        if uid not in exact[f]["examples"]:
            raise ValidationError("作文阅读出处或词频与正文不符：" + f)
        located.append((row, uid))
    texts = paragraphs(source, [uid for _, uid in located])
    for row, uid in located:
        ref = row["source"]
        match = literal_source(texts.get(uid), ref["form"], expected=ref.get("matched_span"))
        if not match or any(k in ref and ref[k] != match[k] for k in ("unit_id", "paragraph_text")):
            raise ValidationError("作文阅读原段与所引词块或原位置不符：" + uid)
        if row.get("kind") == "scene" and not literal_source(texts[uid], row["en"]):
            raise ValidationError("场景中的原样词块未见于引用的正文：" + uid)
        ref.update(match)


def load_review(repo, *, choices=None):
    path = repo / VOCAB
    if not path.exists():
        plan = repo / PLAN
        if plan.is_file() and load_json(plan).get("large_essay_themes", {}).get("active_vocabulary"):
            raise ValidationError("当前作文换写词库缺失：" + str(path))
        return None
    vocab = load_json(path)
    if vocab["version"] != "writing-reading-vocabulary/1":
        raise ValidationError("未知作文换写词库版本")
    for name, digest in vocab["source_hashes"].items():
        if file_sha256(repo / COURSE / name) != digest:
            raise ValidationError("原始作文材料有更新，需复核现用换写：" + name)
    if choices is None:
        from .writing_habits import current_projection
        choices = (current_projection(repo / "intake") or {}).get("items", [])
    vocab["review_inventory"] = _review_inventory(repo, vocab, choices)
    with closing(connect(repo / LEXICON_DB)) as source:
        if source_version(source) != vocab["corpus_version"]:
            raise ValidationError("阅读语料版次已变化，需复核作文词库的原文与词频")
        _verify_sources(source, vocab)
    return vocab


def _frequency_key(text):
    return " ".join(key(w) for w in WORD.findall(text))


def frequency(vocab, text):
    form = _frequency_key(text)
    n, t, m, u = vocab["frequencies"][form]
    return {"exact_hits": n, "exact_texts": t, "with_word_forms_hits": m, "with_word_forms_texts": u}


def evidence(vocab, row):
    result = {"status": row["status"], "label": STATUS[row["status"]], "usage": row["usage"]}
    if "/" not in row["en"] and "[" not in row["en"]:
        result["whole"] = frequency(vocab, row["en"])
    if "source" in row:
        item = row["source"]
        result["source"] = {**item, **frequency(vocab, item["form"])}
        words = list(dict.fromkeys(key(w) for w in WORD.findall(item["form"])))
        if len(words) > 1:
            result["source"]["component_counts"] = {w: frequency(vocab, w) for w in words
                                                    if w in vocab["frequencies"]}
    return result


def current(vocab, entry, ident):
    row = vocab["entries"][ident]
    return {**entry, "printed_form": row["source_en"], "en": row["en"],
            "printed_zh": row["zh"], "zh": row.get("current_zh", row["zh"]),
            "reading_review": evidence(vocab, row)}


def apply_book(book, vocab):
    if not vocab:
        return book
    for group in book["groups"]:
        group["items"] = [current(vocab, r, r["id"]) for r in group["items"]]
    return book


def _sort_entries(vocab):
    return sorted(vocab["entries"].values(), key=lambda row: row["order"])


class _TemplateReview(dict):
    @cached_property
    def ordered_entries(self):
        # Custom rows or comparators can change between reads. Only share plain
        # JSON ordering keys, and build each projection's evidence independently.
        for row in self["entries"].values():
            if type(row) is not dict or type(row.get("order")) not in (int, float, str, bool):
                return None
        return _sort_entries(self)


def for_template_build(vocab):
    """Keep this view local to one composition of the JSON review."""
    if type(vocab) in (dict, _TemplateReview) and type(vocab.get("entries")) is dict:
        return _TemplateReview(vocab)
    return vocab


def _ordered_entries(vocab):
    if isinstance(vocab, _TemplateReview) and vocab.ordered_entries is not None:
        return vocab.ordered_entries
    return _sort_entries(vocab)


def apply_arguments(argument, vocab):
    for aspect in argument["aspects"]:
        group = aspect["id"]
        printed = {r["id"]: r for r in aspect["items"]}
        items = []
        for row in _ordered_entries(vocab):
            if row["kind"] != "aspect" or row["group"] != group:
                continue
            ident = row["id"].split(":", 2)[2]
            old = printed.get(ident, {"id": ident, "zh": row["zh"], "page": row["page"], "stars": 0})
            item = current(vocab, old, row["id"])
            item["printed_forms"] = row["printed_forms"]
            item["variants"] = row["printed_forms"] if "/" in item["en"] else []
            item["alternatives"] = []
            item["usage"] = row["usage"]
            items.append(item)
        if not printed.keys() <= {r["id"] for r in items}:
            raise ValidationError("现用词库缺少讲义已标星的词条：" + group)
        aspect["items"] = items
        frame = vocab["entries"]["F:" + group]
        aspect["printed_frame_en"] = aspect["frame_en"]
        aspect["frame_en"] = frame["en"]
        aspect["frame_review"] = evidence(vocab, frame)
        for role, part in aspect.get("comparison", {}).items():
            aspect["comparison"][role] = current(vocab, part, "D:" + group + ":" + role)
    return argument


def prediction_rows(vocab, ident, kind):
    return [current(vocab, {k: r[k] for k in ("id", "zh", "lesson_group") if k in r}, r["id"])
            for r in _ordered_entries(vocab)
            if r["group"] == ident and r["kind"] == kind]
