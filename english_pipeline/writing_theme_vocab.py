"""Current writing forms, kept separately from the printed syllabus and learner events."""
from contextlib import closing
from functools import cached_property

from .errors import ValidationError
from .exam_lexicon import LEXICON_DB, WORD, connect, key
from .util import file_sha256, load_json
from .writing_common import source_version
from .writing_materials import COURSE

VOCAB = COURSE / "作文词库·英一阅读换写.json"
PLAN = COURSE / "考前逐日计划.json"
STATUS = {
    "attested_original": "原写见于正文", "attested_replacement": "换用正文原词块",
    "adapted": "据正文改写", "original_with_core": "保留原写，复盘正文词块",
    "retained_with_context": "保留原义，另列相关原文", "retained": "保留原义",
}


def load_review(repo):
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
    with closing(connect(repo / LEXICON_DB)) as source:
        if source_version(source) != vocab["corpus_version"]:
            raise ValidationError("阅读语料版次已变化，需复核作文词库的原文与词频")
    return vocab


def frequency(vocab, text):
    form = " ".join(key(w) for w in WORD.findall(text))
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
