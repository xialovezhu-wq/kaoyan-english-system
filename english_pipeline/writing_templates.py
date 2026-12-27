"""Coach-side writing choices, syllabus and reading evidence. Learner events stay with their native writer."""
from collections import defaultdict
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
import re

from .errors import ValidationError
from .exam_lexicon import LEXICON_DB, WORD, connect, key
from .util import atomic_write_json, bytes_sha256, exclusive_lock, file_sha256, load_json, object_sha256
from .writing_common import (MIN_HITS, READING_PARAGRAPH, READING_SCOPE, _count_matches, _reading_index,
                             _reading_paragraphs, reading_counts, source_version)
from .writing_habits import EVIDENCE, KINDS, SUMMARY, current_projection, state_events
from .writing_themes import BOOK, COURSE, FORECASTS, image_by_number
from . import writing_theme_vocab as vocabulary
from . import writing_forecast

GUIDE = COURSE / "预测作文取词.json"
ARGUMENTS = COURSE / "第二段六大方面.json"
FIRST_PASS = COURSE / "考前逐日计划.json"
BANK = Path("writing-sessions/templates-current.json")
READER = Path("wiki/writing/个人作文模板.md")
RECITATION = COURSE / "小作文考试背诵版.md"
SLOT = re.compile(r"\[[^\]]*\]|\b(?:sb|sth|X|B)\b|\bA(?= (?:to B|and B|rising))")
VERSION = "writing-template-bank/8"
MIN_TEXTS = 2
FUNCTION_WORDS = set("""a an the am is are was were be been being i he she it we you they them
    me him her us my our your their its his one's that this those these who which when how what
    to of for as at in on with by and or than from into over during above about toward towards so can could will
    would should may might do does did have has had s""".split())


def enabled(repo, state):
    return (repo / GUIDE).is_file() or (state / BANK).is_file()


def language(text):
    """Keep alternatives, punctuation and open slots apart when checking contiguous English."""
    text = SLOT.sub(" … ", text)
    parts, last = [], None
    for match in WORD.finditer(text):
        if last is None or not text[last:match.start()].isspace():
            parts.append([])
        parts[-1].append(key(match.group()))
        last = match.end()
    return {"forms": list(dict.fromkeys(" ".join(p) for p in parts)),
            "words": list(dict.fromkeys(w for p in parts for w in p if w not in FUNCTION_WORDS))}


def _enough(row):
    return row["hits"] >= MIN_HITS and row["texts"] >= MIN_TEXTS


def frequent(row):
    """All-sense corpus totals cannot establish frequency in the intended use."""
    usage = row.get("same_use")
    return bool(usage and usage.get("sense") and usage.get("position") and _enough(usage))


def _same_use(runs, lemmas, review):
    """Review flags follow observed occurrences in paragraph order, including rejected senses."""
    form, contexts = review["form"], review.get("contexts")
    if not isinstance(contexts, dict):
        raise ValidationError("逐段核对候选的义项与位置")
    tokens = form.split()
    patterns = [{w} | lemmas[w] if len(lemmas.get(w, ())) == 1 else {w} for w in tokens]
    offsets, accepted, texts, exact = defaultdict(int), [], set(), 0
    for passage, uid, pairs in runs:
        for i in range(len(pairs) - len(tokens) + 1):
            window = pairs[i:i + len(tokens)]
            if not all(w in allowed or root in allowed for (w, root), allowed in zip(window, patterns)):
                continue
            rows, index = contexts.get(uid), offsets[uid]
            if (not isinstance(rows, list) or index >= len(rows) or not isinstance(rows[index], list)
                    or len(rows[index]) != 2 or any(type(b) is not bool for b in rows[index])):
                raise ValidationError("同功能核定缺少本段的逐次义项或位置：" + uid)
            offsets[uid] += 1
            if all(rows[index]):
                exact += [w for w, _ in window] == tokens
                accepted.append({"unit_id": uid, "occurrence": index})
                texts.add(passage)
    if offsets.keys() != contexts.keys() or any(len(contexts[k]) != n for k, n in offsets.items()):
        raise ValidationError("同功能核定与正文实际命中未逐项对齐")
    return {"sense": review["sense"], "position": review["position"], "exact_hits": exact,
            "hits": len(accepted), "texts": len(texts), "examples": accepted}


@contextmanager
def _bank_corpus(repo, version):
    """Keep freshly counted forms in the same edition as the supplied template bank."""
    with closing(connect(repo / LEXICON_DB)) as source:
        if version is not None and source_version(source) != version:
            raise ValidationError("本题与模板所用阅读语料版次不同")
        yield source


def compare_candidates(repo, reviews, *, corpus_version=None):
    """Rank one coach-verified function. Read raw, merged and same-use counts independently."""
    if (not isinstance(reviews, list) or not reviews or
            any(not isinstance(row, dict) or any(not isinstance(row.get(k), str) or not row[k].strip()
                for k in ("form", "sense", "position")) for row in reviews) or
            len({(r["sense"], r["position"]) for r in reviews}) != 1):
        raise ValidationError("候选须对应同一义项与句法位置")
    normalized = [{**row, "form": key(row["form"])} for row in reviews]
    if any(" ".join(WORD.findall(r["form"])) != r["form"] for r in normalized):
        raise ValidationError("候选须是可以连续核对的英文词块")
    forms = {w for r in normalized for w in [r["form"], *r["form"].split()]}
    with _bank_corpus(repo, corpus_version) as source:
        version = source_version(source)
        if any(r.get("corpus_version", version) != version for r in normalized):
            raise ValidationError("候选核定所用正文版本已变化")
        runs, lemmas = _reading_index(_reading_paragraphs(source), exact=False)
        bank = {"terms": _count_matches(runs, lemmas, forms, exact=False, all_contexts=False),
                "exact_terms": _count_matches(runs, lemmas, forms, exact=True, all_contexts=False)}
        rows = [{**proof(bank, r["form"], same_use=_same_use(runs, lemmas, r)), "corpus_version": version}
                for r in normalized]
    return sorted(rows, key=lambda r: tuple(-r["same_use"][k] for k in ("exact_hits", "hits", "texts")))


def proof(bank, form, *, cores=(), same_use=None):
    counts = bank.get("terms", {})
    literal = bank.get("exact_terms", {})
    if form not in counts or form not in literal:
        return {"form": form, "basis": "未核实", "exact": None, "hits": None, "texts": None,
                "same_use": None, "content_words": {}, "cores": []}
    whole = counts[form]
    components = {w: {**counts[w], "exact": literal[w]}
                  for w in dict.fromkeys(form.split()) if w in counts and w in literal}
    words = {w: r for w, r in components.items() if w not in FUNCTION_WORDS}
    if same_use is not None:
        basis = ("真题常见" if frequent({"same_use": same_use}) else
                 "真题有原例" if same_use["hits"] else "未见同功能用例")
    elif literal[form]["hits"]:
        basis = "阅读正文原样命中，义项与位置待核"
    elif whole["hits"]:
        basis = "阅读正文归并命中，义项与位置待核"
    elif words and all(_enough(r) for r in words.values()):
        basis = "由阅读正文实词组写"
    else:
        basis = "保留原写法，按具体用词核频"
    core_rows = [proof(bank, f) for f in dict.fromkeys(cores) if f != form and " " in f
                 and f" {f} " in f" {form} " and counts.get(f, {}).get("hits")]
    return {"form": form, "basis": basis, **whole, "content_words": words, "cores": core_rows,
            "exact": literal[form], "components": components, "same_use": same_use}


def _block_proof(bank, block):
    raw = block.get("reading_review", {}).get("source", {}).get("form")
    return proof(bank, block["form"], cores=language(raw)["forms"] if raw else [])


def argument_forms(item):
    originals = item.get("variants", [])
    if "/" not in item["en"]:
        originals = [item["en"], *originals]
    return list(dict.fromkeys(originals)), item.get("alternatives", [])


def _comparison_bindings(aspect, aspects):
    if "comparison" not in aspect:
        return []
    comparison = aspect["comparison"]
    if not isinstance(comparison, dict) or set(comparison) != {"small", "large"}:
        raise ValidationError("方案六须同时绑定小方面与大方面")
    bindings = []
    for role in ("small", "large"):
        part = comparison[role]
        if not isinstance(part, dict) or any(not isinstance(part.get(k), str) or not part[k].strip()
                                             for k in ("item", "en", "zh")):
            raise ValidationError("对比论证须标出两处词条与实际用法")
        aid = part.get("aspect", aspect["id"])
        row = next((r for r in aspects.get(aid, {}).get("items", []) if r["id"] == part["item"]), None)
        if row is None or any(b["item"] == row["id"] for b in bindings):
            raise ValidationError("对比论证的两个方面须绑定不同的六大方面原词条：" + aspect["id"])
        bindings.append({"role": role, "aspect": aid, "item": row["id"], "page": row["page"],
                         "stars": row["stars"], "source_term": row.get("printed_zh", row["zh"]),
                         "source_en": row.get("printed_form", row["en"])})
    return bindings


def argument_profile(argument, angles):
    aspects = {a["id"]: a for a in argument["aspects"]}
    if len(aspects) != 6 or set(argument["predictions"]) != set(angles):
        raise ValidationError("第二段六大方面和预测方向未对齐")
    ids, phrases = set(), [a["en"] for a in aspects.values()]
    for aspect in aspects.values():
        if _comparison_bindings(aspect, aspects):
            phrases.extend(part["en"] for part in aspect["comparison"].values())
        for row in aspect["items"]:
            originals, alternatives = argument_forms(row)
            allowed_stars = (0, 1, 2, 3) if "reading_review" in row else (1, 2, 3)
            if (row["id"] in ids or row["stars"] not in allowed_stars or not originals
                    or row["page"] not in argument["source"]["printed_pages"]):
                raise ValidationError("第二段讲义星标词条待核：" + row["id"])
            ids.add(row["id"])
            phrases.extend(originals + alternatives)
            phrases.extend(row.get("printed_forms", []))
            core = row.get("reading_review", {}).get("source", {}).get("form")
            if core:
                phrases.extend(language(core)["forms"])
    for suggestions in argument["predictions"].values():
        for s in suggestions:
            if s["aspect"] not in aspects or not set(s["items"]) <= {
                r["id"] for r in aspects[s["aspect"]]["items"]
            }:
                raise ValidationError("第二段预测方面的词条待核：" + s["aspect"])
    forms = set()
    for phrase in phrases:
        profile = language(phrase)
        if len(profile["forms"]) != 1:
            raise ValidationError("第二段词条需要逐个列出连续写法：" + phrase)
        forms.update(profile["forms"] + profile["words"])
    return forms


def argument_item(bank, row):
    originals, alternatives = argument_forms(row)
    source = row.get("reading_review", {}).get("source", {})
    cores = language(source["form"])["forms"] if source else []
    return {**row,
            "current_evidence": [proof(bank, language(f)["forms"][0], cores=cores) for f in originals],
            "original_evidence": [proof(bank, language(f)["forms"][0]) for f in row.get("printed_forms", originals)],
            "alternative_evidence": [proof(bank, language(f)["forms"][0]) for f in alternatives]}


def argument_aspect(bank, aspect, items):
    aspects = {a["id"]: a for a in bank.get("argument", {}).get("aspects", [])}
    aspects[aspect["id"]] = aspect
    bindings = _comparison_bindings(aspect, aspects)
    result = {**({"comparison_bindings": bindings} if bindings else {}),
              **aspect, "reading_evidence": proof(bank, language(aspect["en"])["forms"][0]),
              "items": [argument_item(bank, r) for r in sorted(items, key=lambda row: -row["stars"])]}
    if bindings:
        result["comparison"] = {}
        for binding in bindings:
            role = binding["role"]
            part = aspect["comparison"][role]
            result["comparison"][role] = {**part, **binding,
                "reading_evidence": proof(bank, language(part["en"])["forms"][0])}
        # JSON object keys may be sorted by a caller. Preserve the teaching order in an array.
        result["comparison_steps"] = [
            {"kind": "bindings", "items": bindings},
            {"kind": "example", "items": [{k: part[k] for k in ("role", "item", "en", "zh")}
                                          for part in result["comparison"].values()]}]
    return result


def compose(book, forecasts, guide, schedule, choices, events, source, argument=None, reviewed=None):
    themes, groups, habits = {}, {}, {}
    book = vocabulary.apply_book(book, reviewed)
    reviewed = vocabulary.for_template_build(reviewed)
    if reviewed and argument:
        argument = vocabulary.apply_arguments(argument, reviewed)
    for group in book["groups"]:
        groups[group["id"]] = group["topic"]
        for item in group["items"]:
            themes[item["id"]] = {**item, "group": group["id"], **language(item["en"])}
    for choice in choices:
        original = events[choice["event_id"]]
        c = original["choice"]
        habits[choice["event_id"]] = {
            **choice, **language(choice["expression"]), "study_date": c["study_date"],
            "message_id": c["confirmation"]["message_id"], "session_id": c["session_id"],
            "receipt_id": original.get("receipt_id")}

    angles = {p["id"]: p for p in forecasts["predictions"]}
    if set(guide) != set(angles):
        raise ValidationError("预测取词与当前预测方向没有逐项对齐")
    scheduled = defaultdict(list)
    for lesson in schedule:
        for pid in lesson["predictions"]:
            scheduled[pid].extend(lesson["groups"])
    if set(scheduled) != set(angles) or {g for gs in scheduled.values() for g in gs} != set(groups):
        raise ValidationError("预测轮练与全书主题组没有对齐")
    for tid, row in themes.items():
        row["scheduled_predictions"] = [pid for pid, gs in scheduled.items() if row["group"] in gs]
        row["suggested_predictions"] = [pid for pid, a in guide.items() if tid in a["themes"]]
        row["habit_events"] = [eid for eid, h in habits.items() if tid in h.get("applies_to", ())]

    predictions = {}
    forms = set()
    dictionary = {r[0] for r in source.execute("SELECT item FROM phrase_cache")}
    max_length = max((len(f.split()) for f in dictionary), default=0)
    for row in [*habits.values(), *themes.values()]:
        chunks = []
        for f in row["forms"]:
            tokens = f.split()
            for start in range(len(tokens)):
                for size in range(2, min(max_length, len(tokens)-start) + 1):
                    part = " ".join(tokens[start:start+size])
                    if part != f and part in dictionary and any(t not in FUNCTION_WORDS for t in part.split()):
                        chunks.append(part)
        source_form = row.get("reading_review", {}).get("source", {}).get("form")
        if source_form:
            source_parts = language(source_form)
            chunks.extend(source_parts["forms"])
            forms.update(source_parts["words"])
        row["phrases"] = list(dict.fromkeys(chunks))
        forms.update(row["phrases"])
        forms.update(row["forms"] + row["words"])
    for pid, entry in guide.items():
        material = angles[pid]
        theme_ids = entry["themes"]
        if not theme_ids or not all(t in themes for t in theme_ids):
            raise ValidationError("预测所指的讲义词条待核：" + pid)
        blocks = []
        block_rows = (vocabulary.prediction_rows(reviewed, pid, "forecast-block") if reviewed
                      else [{"en": e, "zh": z} for e, z in entry["blocks"]])
        for block in block_rows:
            english = block["en"]
            profile = language(english)
            if len(profile["forms"]) != 1:
                raise ValidationError("预测取词需注明一个连续的词或搭配：" + english)
            forms.update(profile["words"] + profile["forms"])
            core = block.get("reading_review", {}).get("source", {}).get("form")
            if core:
                core_parts = language(core)
                forms.update(core_parts["words"] + core_parts["forms"])
            if "printed_form" in block:
                old = language(block["printed_form"])
                forms.update(old["words"] + old["forms"])
            blocks.append({**block, "form": profile["forms"][0]})
        reading_rows = vocabulary.prediction_rows(reviewed, pid, "reading-link") if reviewed else []
        scenes = vocabulary.prediction_rows(reviewed, pid, "scene") if reviewed else []
        practice_terms = vocabulary.prediction_rows(reviewed, pid, "practice-term") if reviewed else []
        reading = [r["en"] for r in reading_rows] if reviewed else entry["reading"]
        for form in [*reading, *(r["en"] for r in scenes + practice_terms)]:
            profile = language(form)
            forms.update(profile["words"] + profile["forms"])
        selected = {pid, *theme_ids}
        preferred = [eid for eid, r in habits.items() if selected.intersection(r.get("applies_to", ()))]
        preferred += [eid for slot in entry["slots"] for eid, row in habits.items() if row["slot"] == slot and eid not in preferred]
        # Newly reviewed choices can enter via either their stable slot or their actual English.
        target_forms = {f for t in theme_ids for f in themes[t]["forms"]} | {b["form"] for b in blocks}
        related = [eid for eid, row in habits.items() if eid not in preferred and
                   any(" " + t + " " in " " + h + " " for t in target_forms for h in row["forms"])]
        predictions[pid] = {"id": pid, "title": material["title"], "image_number": material.get("image_number"),
                            "scheduled_groups": list(dict.fromkeys(scheduled[pid])), "themes": theme_ids,
                            "habits": preferred, "related_habits": related, "blocks": blocks,
                            "reading": reading, "use": entry["use"]}
        if "images" in forecasts:
            image = image_by_number(forecasts["images"], material.get("image_number"))
            if not image or not image.get("image"):
                raise ValidationError("旧预测题图未绑定原截图：" + pid)
            predictions[pid]["image_source"] = {**image, "crop": material.get("illustration_crop")}
            predictions[pid]["handout_sha256"] = book.get("sha256")
        if reviewed:
            predictions[pid].update(reading_terms=reading_rows, reading_scenes=scenes, practice_terms=practice_terms)
    if argument:
        forms.update(argument_profile(argument, angles))
    forms.update({w for f in forms for w in f.split()})
    bank = {"groups": groups, "themes": themes, "habits": habits, "predictions": predictions,
            "schedule": [lesson["groups"] for lesson in schedule],
            "terms": reading_counts(source, forms), "exact_terms": reading_counts(source, forms, exact=True)}
    if argument:
        bank["argument"] = argument
        for aspect in argument["aspects"]:
            for item in aspect["items"]:
                for p in argument_item(bank, item)["alternative_evidence"]:
                    if p["basis"] == "保留原写法，按具体用词核频":
                        raise ValidationError("第二段推荐换词缺少阅读正文的依据：" + p["form"])
    for angle in predictions.values():
        for block in angle["blocks"]:
            p = proof(bank, block["form"])
            if not reviewed and not (_enough(p) or p["content_words"] and all(_enough(r) for r in p["content_words"].values())):
                raise ValidationError("预测配词缺少阅读正文的整组或实词依据：" + block["en"])
    return bank


def reading_frequency(p):
    if not p or not p.get("exact") or p.get("hits") is None:
        return ((p or {}).get("form", "") + "（未核实）").strip()
    literal = p["exact"]
    counts = f'{p["form"]}（原样 {literal["hits"]} 次／{literal["texts"]} 篇'
    counts += f'，含归并 {p["hits"]} 次／{p["texts"]} 篇'
    components = p.get("components", p.get("content_words", {}))
    if " " in p["form"] and components:
        counts += "，组成词原样／含归并 " + "、".join(
            f'{w} {r["exact"]["hits"]} 次／{r["hits"]} 次' for w, r in components.items())
    same = p.get("same_use")
    counts += f'，同功能 {same["hits"]} 次／{same["texts"]} 篇' if same is not None else "，同功能 未核实"
    for core in p.get("cores", []):
        examples = core["exact"].get("examples") or core.get("examples", [])
        match = READING_PARAGRAPH.fullmatch(examples[0]) if examples else None
        where = f'，{match[1]} 英一 T{match[2] or 1} 第 {match[3]} 段' if match else "，出处未核实"
        counts += f'，核心 {core["form"]} 原样 {core["exact"]["hits"]} 次／{core["exact"]["texts"]} 篇'
        counts += f'，含归并 {core["hits"]} 次／{core["texts"]} 篇{where}'
    return counts + "）"


def reviewed_source(review):
    source = review.get("source")
    if not source:
        return review["label"] + "。" + review["usage"]
    locator = f'{source["year"]} 英一 T{source["text"]} 第 {source["paragraph"]} 段'
    return (f'{review["label"]}。{review["usage"]} 正文片段 {source["form"]}'
            f'（原样 {source["exact_hits"]} 次／{source["exact_texts"]} 篇，{locator}）。')


def argument_handbook(bank):
    argument = bank["argument"]
    source = argument["source"]
    pages = source["printed_pages"]
    lines = ["## 第二段六大方面", "",
             f'来源为《{source["title"]}》印刷第 {pages[0]}–{pages[-1]} 页和本课标星截图。'
             + source["annotation_note"], "", source["uncertain_marks"], "",
             "词频按 2010–2026 年英一阅读 A 的 68 篇正文。先列本次练写使用的表达，括注讲义原词。正文词块和据其改写的完整表达分别计数。", ""]
    levels = [(3, "三星"), (2, "二星"), (1, "一星")]
    if bank.get("vocabulary"):
        levels.append((0, "其余讲义词条，星数未认定"))
    for stars, name in levels:
        count = sum(r["stars"] == stars for a in argument["aspects"] for r in a["items"])
        lines.extend([f"### {name}（{count} 条）", ""])
        if not count:
            lines.extend(["本批截图暂未核到清楚的两颗星。", ""])
        for aspect in argument["aspects"]:
            items = [r for r in aspect["items"] if r["stars"] == stars]
            if not items:
                continue
            lines.extend(["**" + aspect["zh"] + "**", ""])
            for r in items:
                row = argument_item(bank, r)
                preferred = "、".join(map(reading_frequency, row["current_evidence"]))
                entry = f'- **{r["zh"]}**｜{preferred}。第 {r["page"]} 页。'
                if r.get("reading_review"):
                    if r["printed_form"] != r["en"]:
                        entry += " 讲义原写 " + r["printed_form"] + "。"
                    lines.append(entry + " " + reviewed_source(r["reading_review"]))
                    continue
                if row["alternative_evidence"]:
                    alternatives = "、".join(map(reading_frequency, row["alternative_evidence"]))
                    entry += f" 可换写为 {alternatives}。"
                if r.get("usage"):
                    entry += " " + r["usage"]
                lines.append(entry)
            lines.append("")
    lines.extend(["### 六个方面的英文名称与关键句", "",
                  "第二段先挑能解释现象的一两个方面，再写清楚具体行动怎样带来那项影响。", ""])
    for aspect in argument["aspects"]:
        label = reading_frequency(proof(bank, language(aspect["en"])["forms"][0]))
        heading = "，标题本身标了三星" if aspect.get("heading_stars") == 3 else ""
        lines.extend([f'**{aspect["zh"]}**｜{label}{heading}', "", aspect["use"], "",
                      aspect["frame_en"], "", aspect["frame_zh"], ""])
    comparisons = [argument_aspect(bank, a, []) for a in argument["aspects"] if a.get("comparison")]
    if comparisons:
        lines.extend(["### 方案六的小方面与大方面", "",
                      "先从六大方面选一个具体作用，再找它能带到的更上层目的或作用。", "",
                      "| 方面 | 小方面 | 大方面 |", "| --- | --- | --- |"])
        for a in comparisons:
            cells = []
            for role in ("small", "large"):
                part = a["comparison"][role]
                cells.append(f'{part["zh"]} · {reading_frequency(part["reading_evidence"])}'
                             f' · 据「{part["source_term"]}」第 {part["page"]} 页')
            lines.append(f'| {a["zh"]} | ' + " | ".join(cells) + " |")
        lines.extend(["", "讲义印刷第 52 页的继续深造示例把「开阔视野」接到「促进全面发展」。", ""])
    lines.extend(["### 当前例子 · 大学生短途出行", ""])
    for s in argument["predictions"].get("P08", []):
        aspect = next(a for a in argument["aspects"] if a["id"] == s["aspect"])
        lines.append(f'- **{aspect["zh"]}**。{s["focus"]}')
    return lines + [""]


def handbook(bank):
    lines = ["# 个人作文模板", "",
             "改句时先保留自己已经写准的骨架，按题目换入对象、动作或数据。熟悉的表达能解释预测主题，就继续用。",
             "", "## 已选的段落写法", ""]
    for h in sorted(bank["habits"].values(), key=lambda row: row["slot"]):
        if h["kind"] == "template":
            lines.extend([f'**{h["slot"]}**　{h["expression"]}', "", h["usage"], ""])
    if bank.get("argument"):
        lines.extend(argument_handbook(bank))
    lines += ["## 按预测方向取词", "",
              "下面的配词是备课材料。每个方向都列出自己已有的写法及其来源类别。完整场景和实际订正见[[个人作文习惯]]。", ""]
    for a in bank["predictions"].values():
        lines.extend(["### " + a["title"], "", a["use"], ""])
        lines.append("按讲义主题取用的现行表达　" + "、".join(f'{bank["themes"][t]["en"]}（{bank["themes"][t]["zh"]}，讲义第 {bank["themes"][t]["page"]} 页）' for t in a["themes"]))
        lines.append("")
        for eid in a["habits"]:
            h = bank["habits"][eid]
            lines.append(f'- {KINDS[h["kind"]]}　{h["expression"]}（{h["slot"]}）')
        lines.append("")
        for block in a["blocks"]:
            p = _block_proof(bank, block)
            lines.append(f'- {block["zh"]}｜{reading_frequency(p)}。{p["basis"]}。')
            if "reading_review" in block:
                lines.append("  " + reviewed_source(block["reading_review"]))
        if a.get("reading_scenes"):
            lines.extend(["", "本题可复用的正文原词块", ""])
        for row in a.get("reading_scenes", []):
            source = row["reading_review"]["source"]
            lines.append(f'- {row["en"]}（{row["zh"]}）　{source["year"]} 英一 T{source["text"]} 第 {source["paragraph"]} 段，'
                         f'原样 {source["exact_hits"]} 次／{source["exact_texts"]} 篇。')
        lines.append("")
    lines.extend(["## 词频口径", "", READING_SCOPE,
                  f"本表将累计至少 {MIN_HITS} 次、分布在至少 {MIN_TEXTS} 篇的词或连续搭配用于配词。每个连续搭配单独计数。"])
    return "\n".join(lines)


def _bank(repo, state, projection, *, persist):
    """Build the same source-bound bank for the writer and the read-only daily view."""
    path = state / BANK
    reviewed = vocabulary.load_review(repo, choices=projection["items"])
    with closing(connect(repo / LEXICON_DB)) as source:
        sources = {p.name: file_sha256(repo / p) for p in (BOOK, FORECASTS, GUIDE)}
        argument_path = repo / ARGUMENTS
        if argument_path.is_file():
            sources[ARGUMENTS.name] = file_sha256(argument_path)
        if reviewed:
            sources[vocabulary.VOCAB.name] = file_sha256(repo / vocabulary.VOCAB)
            sources["review_inventory"] = object_sha256(reviewed["review_inventory"])
            sources["review_sources"] = object_sha256({ident: r["source"]
                for ident, r in reviewed["entries"].items() if "source" in r})
        rotation = load_json(repo / FIRST_PASS)["large_essay_themes"]
        schedule = rotation["first_pass"]
        sources.update(corpus=source_version(source), schedule=object_sha256(schedule), schedule_start=rotation.get("from"),
                       habits=projection["items_sha256"],
                       evidence=file_sha256(state / EVIDENCE) if (state / EVIDENCE).is_file() else None)
        if reviewed and reviewed["corpus_version"] != sources["corpus"]:
            raise ValidationError("作文换写与模板所用阅读语料版次不同")
        if path.is_file():
            try:
                bank = load_json(path)
                revision = bank.pop("revision")
                if bank["version"] == VERSION and bank["sources"] == sources and revision == object_sha256(bank):
                    bank["revision"] = revision
                    if persist and not (repo / READER).is_file():
                        from .writing_coach import managed
                        managed(repo / READER, handbook(bank))
                    return bank
            except (KeyError, TypeError, ValueError, AttributeError):
                pass
        argument = load_json(argument_path) if ARGUMENTS.name in sources else None
        bank = compose(load_json(repo / BOOK), load_json(repo / FORECASTS), load_json(repo / GUIDE), schedule,
                       projection["items"], state_events(state), source, argument, reviewed)
        if reviewed:
            bank["vocabulary"] = {"path": str(repo / vocabulary.VOCAB), "version": reviewed["version"],
                                  "sha256": sources[vocabulary.VOCAB.name], "entries": len(reviewed["entries"])}
            bank["review_inventory"] = reviewed["review_inventory"]
    bank.update(version=VERSION, sources=sources, scope=READING_SCOPE,
                minimum_hits=MIN_HITS, minimum_texts=MIN_TEXTS)
    bank["revision"] = object_sha256(bank)
    if persist:
        from .writing_coach import managed
        managed(repo / READER, handbook(bank))
        atomic_write_json(path, bank)
    return bank


def refresh_locked(repo, state, projection):
    """The caller holds the writer's habit lock while publishing both views."""
    return _bank(repo, state, projection, persist=True)


def preview(repo, state):
    """Read a consistent day projection without creating a lock, bank or handbook."""
    from .writing_habits import CURRENT, source_stamp

    sources = [repo / name for name in (BOOK, FORECASTS, GUIDE, ARGUMENTS, FIRST_PASS, LEXICON_DB, vocabulary.VOCAB)]
    sources.extend(state / name for name in (CURRENT, EVIDENCE, BANK))
    before = [source_stamp(p) for p in sources]
    projection = current_projection(state)
    if projection is None:
        if (state / EVIDENCE).exists() or (repo / SUMMARY).exists():
            raise ValidationError("个人作文习惯摘要待同步，请沿原入库回执验回")
        projection = {"items": [], "items_sha256": object_sha256([])}
    bank = _bank(repo, state, projection, persist=False)
    if [source_stamp(p) for p in sources] != before:
        raise ValidationError("本次读取期间模板材料有更新，请重读")
    return bank


def prepare(repo, state):
    with exclusive_lock((state / EVIDENCE).with_suffix(".lock")):
        projection = current_projection(state)
        if projection is None:
            if (state / EVIDENCE).exists() or (repo / SUMMARY).exists():
                raise ValidationError("个人作文习惯摘要待同步，请沿原入库回执验回")
            projection = {"items": [], "items_sha256": object_sha256([])}
        return refresh_locked(repo, state, projection)


def overview(repo, state, bank, *, include_forecast=True):
    summary = {"revision": bank["revision"], "path": str(state / BANK), "reader": str(repo / READER),
               "habits": len(bank["habits"]), "theme_groups": len(bank["groups"]), "theme_items": len(bank["themes"]),
               "angles": len(bank["predictions"]), "blocks": sum(len(a["blocks"]) for a in bank["predictions"].values()),
               "coach_entry": "themes day 或 themes bank --query 原词或场景"}
    catalog = writing_forecast.load(repo) if include_forecast else None
    if catalog:
        summary.update(legacy_angles=summary["angles"], angles=len(catalog["directions"]),
                       forecast_edition=catalog["edition"], forecast_counts=catalog["counts"])
    if bank.get("argument"):
        aspects = bank["argument"]["aspects"]
        summary["argument_catalog"] = {"aspects": len(aspects),
            "star_counts": {str(n): sum(r["stars"] == n for a in aspects for r in a["items"]) for n in (3, 2, 1)}}
    if bank.get("vocabulary"):
        summary["vocabulary"] = bank["vocabulary"]
        if "argument_catalog" in summary:
            summary["argument_catalog"]["total"] = sum(len(a["items"]) for a in aspects)
        summary["review_inventory"] = {k: bank["review_inventory"][k] for k in ("complete", "pending")}
    return summary


def projected_item(bank, row):
    result = {**{k: v for k, v in row.items() if k not in {"forms", "words"}},
              "reading_evidence": [proof(bank, f, cores=row["phrases"]) for f in row["forms"]],
              "reading_phrases": [proof(bank, f) for f in row["phrases"] if bank["terms"][f]["hits"]]}
    if row.get("kind") == "template":
        result["word_counts"] = _word_counts(row["expression"])
    return result


def _word_counts(expression, fills=None):
    slots = list(SLOT.finditer(expression))
    fixed = len(WORD.findall(SLOT.sub(" ", expression)))
    if slots and fills is None:
        return {"fixed": fixed, "filled": None, "completed": None}
    if fills is None:
        fills = []
    if (not isinstance(fills, list) or len(fills) != len(slots) or
            any(not isinstance(s, str) or not WORD.search(s) or SLOT.search(s) for s in fills)):
        raise ValidationError("每个题意空须对应一个实际填入的英文片段")
    parts = iter(fills)
    completed = SLOT.sub(lambda _: next(parts), expression)
    return {"fixed": fixed, "filled": sum(len(WORD.findall(s)) for s in fills),
            "completed": len(WORD.findall(completed))}


def _recitation_readback(repo, expression, evidence, incoming_letter):
    path = repo / RECITATION
    if not path.is_file():
        if incoming_letter is not None:
            raise ValidationError("当前小作文背诵版不可读，来信出处未核实")
        return {"status": "unverified"}
    source = path.read_bytes()
    lines = source.decode("utf-8").splitlines()
    headings = [i for i, line in enumerate(lines) if re.match(r"^#{1,6}\s", line)]
    breaks = sorted({0, *headings, len(lines)})
    sections = [(start, end) for start, end in zip(breaks, breaks[1:])
                if expression in "\n".join(lines[start:end])]
    result = {"path": str(RECITATION), "sha256": bytes_sha256(source)}
    if incoming_letter is not None:
        index = incoming_letter.get("line") if isinstance(incoming_letter, dict) else None
        quote = incoming_letter.get("quote") if isinstance(incoming_letter, dict) else None
        if (type(index) is not int or not 1 <= index <= len(lines) or not isinstance(quote, str)
                or not quote.strip() or quote not in lines[index - 1] or index - 1 in headings
                or expression in lines[index - 1]):
            raise ValidationError("来信出处须能在现行小作文背诵版逐字定位")
        sections = [(start, end) for start, end in sections if start <= index - 1 < end]
        if not sections:
            raise ValidationError("来信与试套模板不在同一背诵段落")
        result["incoming_letter"] = {**result, "line": index, "quote": quote}
    if len(sections) != 1:
        return {**result, "status": "unverified"}
    start, end = sections[0]
    counts = {}
    for proof_row in evidence:
        form = proof_row["form"]
        # Bind the count to this literal phrase, never to another number on the same line.
        pattern = re.compile(r"(?<![\w'-])" + re.escape(form) +
                             r"(?![\w'-])[\s*｜|（(，,：:·-]*原样\s*(\d+)\s*次", re.I)
        for i in range(start, end):
            if match := pattern.search(lines[i]):
                hits = int(match[1])
                if hits != proof_row["exact"]["hits"]:
                    raise ValidationError("背诵版原样次数与现行阅读正文不符：" + form)
                counts[form] = {"line": i + 1, "exact_hits": hits}
    return {**result, "status": "verified" if counts else "unverified", "counts": counts}


def template_trial(repo, bank, event_id, fills=None, *, incoming_letter=None):
    """Count an actual trial separately from the memorized skeleton. Never record a learner result."""
    item = bank["habits"].get(event_id) if isinstance(event_id, str) else None
    if not item or item["kind"] != "template":
        raise ValidationError("试套须取当前已选的模板")
    projected = projected_item(bank, item)
    result = {"event_id": event_id, "word_counts": _word_counts(item["expression"], fills),
              "fixed_evidence": projected["reading_evidence"], "core_evidence": projected["reading_phrases"]}
    if fills:
        parts = iter(fills)
        complete = SLOT.sub(lambda _: next(parts), item["expression"])
        expressions = language(complete)["forms"]
        forms = {w for f in expressions for w in [f, *f.split()]}
        with _bank_corpus(repo, bank.get("sources", {}).get("corpus")) as source:
            counts = {"terms": {**bank["terms"], **reading_counts(source, forms)},
                      "exact_terms": {**bank["exact_terms"], **reading_counts(source, forms, exact=True)}}
        result["completed_evidence"] = [proof(counts, f, cores=item["phrases"]) for f in expressions]
    recital = _recitation_readback(repo, item["expression"], result["fixed_evidence"] + result["core_evidence"],
                                    incoming_letter)
    if "incoming_letter" in recital:
        result["incoming_letter"] = recital.pop("incoming_letter")
    result["recitation"] = recital
    return result


def reference_blocks(repo, db, reference, prediction, phrases):
    """Bind actual English spans to prepared material. This is prep evidence, never a learner result."""
    from .writing_themes import same_form
    bank = preview(repo, repo / "intake")
    requested = {key(p) for p in phrases if isinstance(p, str) and p.strip()}
    forecast = bank["predictions"].get(prediction, {"blocks": []})
    candidates = {b["form"]: {"prediction": prediction} for b in forecast["blocks"]}
    for b in forecast["blocks"]:
        if b.get("printed_form") and key(b["printed_form"]) in requested:
            candidates.setdefault(key(b["printed_form"]), {"prediction": prediction, "printed_form": b["printed_form"]})
    for row in forecast.get("reading_scenes", []) + forecast.get("reading_terms", []) + forecast.get("practice_terms", []):
        if key(row["en"]) in requested:
            candidates.setdefault(key(row["en"]), {}).update(prediction=prediction, vocabulary_id=row["id"])
    for a in bank.get("argument", {}).get("aspects", []):
        for row in a["items"]:
            originals, alternatives = argument_forms(row)
            for f in requested.intersection(language(p)["forms"][0] for p in originals + alternatives + row.get("printed_forms", [])):
                candidates.setdefault(f, {}).setdefault("argument_items", []).append(row["id"])
        for part in a.get("comparison", {}).values():
            form = language(part["en"])["forms"][0]
            if form in requested:
                ids = candidates.setdefault(form, {}).setdefault("argument_items", [])
                if part["item"] not in ids:
                    ids.append(part["item"])
    for eid, row in bank["habits"].items():
        for f in requested.intersection(row["forms"] + row["phrases"]):
            if row["kind"] != "usage" and any(w not in FUNCTION_WORDS for w in f.split()):
                candidates.setdefault(f, {}).setdefault("habit_events", []).append(eid)
    matches = list(WORD.finditer(reference))
    used = [key(m.group()) for m in matches]
    spans, bound = [], []
    for f, origin in candidates.items():
        expected = f.split()
        for i in range(len(used) - len(expected) + 1):
            window = matches[i:i+len(expected)]
            if not all(reference[a.end():b.start()].isspace() for a,b in zip(window, window[1:])):
                continue
            if all(same_form(db, e, u) for e,u in zip(expected, used[i:])):
                start, end = window[0].start(), window[-1].end()
                spans.append((start, end))
                actual = " ".join(used[i:i+len(expected)])
                bound.append({**origin, "form": f, "span": reference[start:end], "actual_form": actual})
    missing = {b["actual_form"] for b in bound if b["actual_form"] not in bank["exact_terms"]}
    if missing:
        forms = missing | {w for f in missing for w in f.split()}
        with _bank_corpus(repo, bank.get("sources", {}).get("corpus")) as source:
            actual_counts = {"terms": reading_counts(source, forms),
                             "exact_terms": reading_counts(source, forms, exact=True)}
    for row in bound:
        actual = row["actual_form"]
        row["reading_evidence"] = proof(actual_counts if actual in missing else bank, actual)
        if actual != row["form"]:
            row["source_evidence"] = proof(bank, row["form"])
    return spans, bound


def question_vocabulary(selection, *, handout=()):
    """Compute an ordered coach list from the selected words, never from an entire textbook."""
    rows = {}
    def add(row, prediction=False):
        en = row.get("en")
        if (row.get("kind") == "S" or not isinstance(en, str) or len(en) > 200 or not en.strip()
                or not isinstance(row.get("zh"), str) or not row["zh"].strip()):
            return
        form = key(en)
        ident = row.get("id") or selection["id"] + ":" + form
        exact = next((v for k, v in row.get("reading_exact", {}).items() if key(k) == form), None)
        evidence = row.get("current_evidence", row.get("reading_evidence", []))
        if isinstance(evidence, dict):
            evidence = [evidence]
        if exact is None:
            exact = next((p["exact"] for p in evidence if p["form"] == form), None)
        entry = rows.setdefault(form, {"id": ident, "en": en, "zh": row["zh"], "stars": 0,
                                      "forecast_ids": [], "handout_ids": [], "exact_hits": None, "exact_texts": None})
        if exact:
            entry.update(exact_hits=exact["hits"], exact_texts=exact["texts"])
        if not prediction:
            stars = row.get("stars", 0)
            if type(stars) is int and 1 <= stars <= 3:
                entry["stars"] = max(entry["stars"], stars)
        ids = entry["forecast_ids" if prediction else "handout_ids"]
        if ident not in ids:
            ids.append(ident)
        if row["zh"] not in entry["zh"].split("／"):
            entry["zh"] += "／" + row["zh"]

    for aspect in selection.get("argument_aspects", []):
        for row in aspect["items"]:
            add(row)
    for row in selection.get("theme_words", selection.get("blocks", [])):
        add(row, prediction=True)
    for row in selection.get("handout_themes", selection.get("themes", []) if "theme_words" not in selection else []):
        add(row)
    for row in handout:
        en = row.get("en")
        entry = rows.get(key(en)) if isinstance(en, str) and en.strip() and len(en) <= 200 else None
        if entry and (row.get("id") in selection.get("theme_ids", []) or row.get("zh") in entry["zh"].split("／")):
            add(row)
    for row in rows.values():
        star = ("", "讲义一星", "讲义二星", "讲义三星")[row["stars"]]
        label = "预测配词" if row["forecast_ids"] else ""
        row["label"] = " · ".join(filter(None, [star, label])) or "讲义星级未认定"
    items = sorted(rows.values(), key=lambda r: (r["stars"] != 3, not r["forecast_ids"], -r["stars"]))
    return {"items": items, "revision": object_sha256(items)}


def _rewrite_source(selection):
    terms = [{k: row[k] for k in ("id", "en", "printed_form", "page", "source_sha256") if k in row}
             for row in selection["themes"]]
    payload = {"prediction_id": selection["id"], "image": deepcopy(selection["image_source"]), "terms": terms,
               "handout_sha256": selection.get("handout_sha256")}
    return {**payload, "revision": object_sha256(payload)}


def verify_rewrite(repo, selection, snapshot):
    if ("image_source" not in selection or not selection["image_source"].get("sha256")
            or not selection["themes"] or _rewrite_source(selection) != snapshot):
        raise ValidationError("复写的原题图、预测方向或有序练写词项已变化")
    image = snapshot["image"]
    path = repo / COURSE / image["image"]
    if not path.is_file() or file_sha256(path) != image["sha256"]:
        raise ValidationError("复写题图与原图内容不符")
    return snapshot


def _forecast_scenes(repo, selections, corpus_version):
    candidates, reviewed = [], []
    for item in selections:
        if item.get("reading_scenes"):
            for row in item["reading_scenes"]:
                ref = row.get("reading_review", {}).get("source", {})
                if not all(ref.get(k) for k in ("form", "unit_id", "paragraph_text", "matched_span")):
                    raise ValidationError("已审场景缺少可核的原段和词块位置")
                reviewed.append(ref)
            continue
        item["reading_scenes"] = []
        if "scene_words" not in item:
            available = {s.casefold() for s in item["reading"]}
            for word in item["blocks"]:
                exact = word["reading_evidence"]["exact"]
                if word["form"].casefold() in available and exact and exact["hits"] and exact["examples"]:
                    candidates.append((item, word, word["en"], exact))
            continue
        for word in item["scene_words"]:
            for form, exact in word["reading_exact"].items():
                if exact["hits"] and exact["examples"]:
                    candidates.append((item, word, form, exact))
    # A core-only selection still combines fresh frequencies and cached evidence.
    # Unversioned legacy banks may omit the corpus if no scene needs a readback.
    if not selections or (corpus_version is None and not candidates and not reviewed):
        return
    with _bank_corpus(repo, corpus_version) as source:
        ids = [uid for _, _, _, e in candidates for uid in e["examples"]]
        passages = vocabulary.paragraphs(source, [*ids, *(ref["unit_id"] for ref in reviewed)])
        # An index can be replaced between forecast selection and source retrieval.
        forms = {key(form) for _, _, form, _ in candidates}
        current = reading_counts(source, forms, exact=True, by_year=True) if forms else {}
    for ref in reviewed:
        actual = vocabulary.literal_source(passages.get(ref["unit_id"]), ref["form"], expected=ref.get("matched_span"))
        if not actual or actual["paragraph_text"] != ref["paragraph_text"]:
            raise ValidationError("已审场景与当前正文引用不符：" + ref["unit_id"])
    for item, word, form, exact in candidates:
        fresh = current[key(form)]
        if any(fresh[k] != exact[k] for k in ("hits", "texts", "examples")) or (
                "years" in exact and fresh["years"] != exact["years"]):
            raise ValidationError("预测取词和所引原段的语料命中已变化：" + form)
        paragraph = next((matched for uid in exact["examples"]
                          if (matched := vocabulary.literal_source(passages.get(uid), form))), None)
        word.setdefault("reading_source_status", {})[form] = "exact" if paragraph else "unverified_source"
        if not paragraph or any(key(s["en"]) == key(form) for s in item["reading_scenes"]):
            continue
        source = {**paragraph, "form": form, "exact_hits": exact["hits"], "exact_texts": exact["texts"]}
        review = {"source": source, "usage": word.get("usage") or "原样命中，迁用前核对本段义项和位置"}
        item["reading_scenes"].append({"id": word.get("id") or item["id"] + ":" + key(form),
                                       "en": form, "zh": word["zh"], "reading_review": review})


def _forecast_context(bank, forecast, item):
    words = item["theme_words"] + item["scene_words"]
    expressions = {(key(f), w["zh"]) for w in words for f in [w["en"], *w.get("production_forms", [])]}
    forms = {form for form, _ in expressions}
    handout = [r for r in bank["themes"].values() if r["id"] in item.get("theme_ids", [])
               or len(r["en"]) <= 200 and (key(r["en"]), r["zh"]) in expressions]
    item["handout_themes"] = [projected_item(bank, row) for row in handout]
    ids = {item["id"], *(r["id"] for r in handout + words)}
    item["habits"], item["related_habits"] = [], []
    for row in bank["habits"].values():
        if ids.intersection(row.get("applies_to", ())) or row["slot"] in item.get("slots", []):
            item["habits"].append(projected_item(bank, row))
        elif any(f" {form} " in f" {phrase} " for phrase in row["forms"] for form in forms):
            item["related_habits"].append(row["slot"])
    if "scheduled_groups" not in item:
        start = bank.get("sources", {}).get("schedule_start")
        schedule = bank.get("schedule", [])
        # A dated rotation is the only authority for assigning a particular book group to a forecast.
        item["scheduled_groups"] = list(dict.fromkeys(g for i, groups in enumerate(schedule)
            if not start or writing_forecast.assigned(forecast, date.fromisoformat(start) + timedelta(days=i)) == item["id"]
            for g in groups))
        item["schedule_scope"] = "forecast" if start else "book"
    return {f.casefold() for f in forms}


def selected_angles(repo, state, bank, ids, day=None, *, forecast=None, observed=None):
    from .reading_to_writing import reading_targets
    argument = bank.get("argument", {})
    aspects = {a["id"]: a for a in argument.get("aspects", [])}
    active = [i for i in ids if forecast and (i in forecast["directions"] or i not in bank.get("predictions", {}))]
    selections = writing_forecast.selections(repo, forecast, active, observed) if active else []
    for item in selections:
        item["themes"] = item["theme_words"]
        item["argument_aspects"] = []
        for aid in dict.fromkeys(ref.split(":")[0] for ref in item["argument_items"]):
            if aid in aspects:
                aspect = aspects[aid]
                relevant = [r for r in aspect["items"] if aid+":"+r["id"] in item["argument_items"]]
                item["argument_aspects"].append(argument_aspect(bank, aspect, relevant))
    if not bank:
        return selections
    current = iter(selections)
    output, matching = [], []
    for ident in ids:
        if ident in active:
            item = next(current)
            matching.append(_forecast_context(bank, forecast, item))
            output.append(item)
            continue
        a = bank["predictions"][ident]
        matching.append({s.casefold() for s in [*a["reading"], *(w for b in a["blocks"] for w in language(b["en"])["words"]),
              *(r["en"] for r in a.get("reading_scenes", [])), *(bank["themes"][t]["en"] for t in a["themes"])]})
        projected = {**a, "themes": [{**bank["themes"][t], **projected_item(bank, bank["themes"][t])}
                                     for t in a["themes"]],
                     "habits": [projected_item(bank, bank["habits"][eid]) for eid in a["habits"]],
                     "related_habits": [bank["habits"][eid]["slot"] for eid in a["related_habits"]],
                     "blocks": [{**b, "reading_evidence": _block_proof(bank, b)} for b in a["blocks"]]}
        if "image_source" in a:
            projected["rewrite_source"] = _rewrite_source(projected)
        if aspects:
            suggestions = []
            for s in argument["predictions"][a["id"]]:
                aspect = aspects[s["aspect"]]
                selected = {r["id"]: r for r in aspect["items"]}
                suggestions.append({**argument_aspect(bank, aspect, [selected[r] for r in s["items"]]),
                                    "focus": s["focus"]})
            projected["argument_aspects"] = suggestions
        output.append(projected)
    _forecast_scenes(repo, output, bank.get("sources", {}).get("corpus"))
    forms = set().union(*matching)
    pool = reading_targets(repo, state, day=day, earlier_forms=forms) if forms else {"status":"ready","targets":[]}
    for item, matches in zip(output, matching):
        studied = [{k: r[k] for k in ("form", "sense", "basis", "source_id", "unit_id", "study_date", "episode_id")}
                   for r in pool["targets"] if r["form"].casefold() in matches]
        item["reading_status"] = pool["status"]
        item["studied_reading"] = sorted(studied, key=lambda r:r["study_date"], reverse=True)
        if observed:
            item["themes"] = [t for t in item["themes"] if not observed.get(t["id"], {}).get("used_today")]
            if "theme_words" in item:
                item["theme_words"] = item["themes"]
        item["question_vocabulary"] = question_vocabulary(item)
    return output


def lookup(repo, state, *, prediction=None, query=None, trial=None, candidates=None, rewrite=None):
    if rewrite is not None and not prediction:
        raise ValidationError("复写须指定原题方向")
    if not (repo / LEXICON_DB).is_file():
        if rewrite is not None or trial is not None:
            raise ValidationError("阅读正文未核实，暂不能验证模板试套或复写来源")
        return {"scope": READING_SCOPE, "reading_status": "unverified", "reading_frequency": "未核实"}
    bank = prepare(repo, state)
    forecast = writing_forecast.load(repo)
    result = {**overview(repo, state, bank), "scope": bank["scope"],
              "minimum_hits": MIN_HITS, "minimum_texts": MIN_TEXTS}
    if trial is not None:
        if not isinstance(trial, dict) or not {"event_id"} <= trial.keys() <= {"event_id", "fills", "incoming_letter"}:
            raise ValidationError("试套须指定已选模板和对应的实填片段")
        result["trial"] = template_trial(repo, bank, **trial)
    if candidates is not None:
        result["ranked_candidates"] = compare_candidates(repo, candidates,
                                                         corpus_version=bank.get("sources", {}).get("corpus"))
    if forecast:
        result["active_forecast"] = {"edition": forecast["edition"], "source": forecast["source"],
                                     "counts": forecast["counts"], "directions": len(forecast["directions"])}
        result["coach_entry"] = "themes day 或 themes bank --prediction " + forecast["rotation"][0]
    if prediction:
        if forecast and prediction in forecast["directions"]:
            if rewrite is not None:
                raise ValidationError("当前预测不能替代旧题复写")
            result["selection"] = selected_angles(repo, state, bank, [prediction], forecast=forecast)[0]
            return result
        if prediction not in bank["predictions"]:
            raise ValidationError("未知预测方向：" + prediction)
        result["selection"] = selected_angles(repo, state, bank, [prediction])[0]
        if rewrite is not None:
            verify_rewrite(repo, result["selection"], rewrite)
        if forecast:
            result["selection"]["source_role"] = "旧题复写与原课接续"
    elif query:
        needle = query.strip().casefold()
        comparison = needle in ("方案六", "对比论证")
        if comparison and not bank.get("argument"):
            raise ValidationError("方案六示范须先绑定小方面与大方面")
        if forecast:
            result["forecast_terms_matched"] = writing_forecast.search(forecast, query)
        for name, fields in (("habits", ("event_id", "slot", "expression", "usage")),
                             ("themes", ("id", "zh", "en", "group", "printed_form", "printed_zh"))):
            result[name + "_matched"] = [projected_item(bank, r) for r in bank[name].values()
                                         if any(needle in r.get(k, "").casefold() for k in fields)]
        result["blocks_matched"] = [{"prediction": pid, **b, "reading_evidence": _block_proof(bank, b)}
                                    for pid, a in bank["predictions"].items() for b in a["blocks"]
                                    if any(needle in s.casefold() for s in (b["en"], b["zh"], a["title"], b.get("printed_form", ""), b.get("printed_zh", "")))]
        if bank.get("vocabulary"):
            result["prediction_vocabulary_matched"] = [
                {"prediction": pid, **r} for pid, a in bank["predictions"].items()
                for r in a["reading_terms"] + a["reading_scenes"] + a.get("practice_terms", [])
                if any(needle in v.casefold() for v in (r["en"], r["zh"], r["printed_form"], r["printed_zh"], a["title"]))]
        if bank.get("argument"):
            argument = bank["argument"]
            matches = []
            for a in argument["aspects"]:
                if comparison and "comparison" not in a:
                    continue
                if needle in ("六大方面", "第二段六大方面", "方案六", "对比论证") or any(
                    needle in a[k].casefold() for k in ("id", "zh", "en")
                ):
                    items = a["items"]
                else:
                    items = []
                    for row in a["items"]:
                        originals, alternatives = argument_forms(row)
                        if any(needle in s.casefold() for s in (row["id"], row["zh"], row["en"], row.get("printed_form", ""), row.get("printed_zh", ""),
                                                               *originals, *alternatives)):
                            items.append(row)
                if items:
                    matches.append(argument_aspect(bank, a, items))
            if comparison and not matches:
                raise ValidationError("方案六示范须先绑定小方面与大方面")
            result["argument_aspects"] = matches
            if matches:
                result["argument_source"] = argument["source"]
    else:
        current = forecast["directions"] if forecast else bank["predictions"]
        result["predictions"] = {k:a["title"] for k,a in current.items()}
        if forecast:
            result["legacy_predictions"] = {k:a["title"] for k,a in bank["predictions"].items()}
    return result
