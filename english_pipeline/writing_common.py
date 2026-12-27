"""Hot, source-versioned English I vocabulary table used by writing exercises."""
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from pathlib import Path
import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile

from .errors import ValidationError
from .exam_lexicon import LEXICON_DB, WORD, connect, key
from .util import exclusive_lock, object_sha256

TABLE = LEXICON_DB.parent / "writing-common-i.sqlite3"
MIN_HITS = 3
VERSION = "writing-common-i/2"
SCOPE = "2010–2026 英语一正式题面，main，累计至少3次"
READING_SCOPE = "2010–2026 英语一阅读 A 正文，68 篇。按词形和语料中可归并的原形计数，各义项合计。"
READING_PARAGRAPH = re.compile(r"(\d{4})-I:p-section2-part-a-(?:([1-4])-)?(\d+)")


def _reading_paragraphs(source):
    passages = set()
    for year, uid, surface, lemma in source.execute("""
        SELECT p.year,u.id,u.surface_text,u.lemma_text FROM units u JOIN papers p ON p.id=u.paper_id
        WHERE p.series='I' AND p.year BETWEEN 2010 AND 2026 AND u.kind='passage' AND u.scope='main'
          AND u.id LIKE '%:p-section2-part-a-%' ORDER BY p.year,u.id
    """):
        # In the source edition the first 2026 text has paragraph-only identifiers.
        match = READING_PARAGRAPH.fullmatch(uid)
        if not match or int(match[1]) != year or int(match[3]) < 1 or (not match[2] and year != 2026):
            raise ValidationError("未能绑定阅读正文的篇号：" + uid)
        passage = (year, int(match[2] or 1))
        passages.add(passage)
        yield passage, uid, surface, lemma
    if passages != {(y, t) for y in range(2010, 2027) for t in range(1, 5)}:
        raise ValidationError("阅读 A 正文未覆盖 17 年的全部 68 篇")


def _reading_index(paragraphs, *, exact):
    runs, lemmas = [], defaultdict(set)
    for passage, uid, surface, lemma in paragraphs:
        for literal, roots in zip(surface.split("|"), lemma.split("|"), strict=True):
            tokens = literal.split()
            pairs = list(zip(tokens, tokens if exact else roots.split(), strict=True))
            for word, root in pairs:
                lemmas[word].add(root)
            if pairs:
                runs.append((passage, uid, pairs))
    return runs, lemmas


def _count_matches(runs, lemmas, forms, *, exact, all_contexts, by_year=False, witnesses=None, positions=None):
    starts = defaultdict(set)
    patterns, evidence = {}, {}
    for form in sorted(set(forms)):
        pattern = []
        for word in form.split():
            roots = () if exact else lemmas.get(word, ())
            pattern.append({word} | roots if len(roots) == 1 else {word})
        if not pattern:
            continue
        patterns[form] = pattern
        for first in pattern[0]:
            starts[first].add(form)
        evidence[form] = [0, set(), [], Counter() if by_year else None]
    offsets = defaultdict(int) if positions is not None else None
    for passage, uid, pairs in runs:
        if offsets is not None:
            start = offsets[uid]
            offsets[uid] += len(pairs)
        for i, (word, root) in enumerate(pairs):
            for form in (starts[word] if exact else starts[word] | starts[root]):
                pattern = patterns[form]
                if i + len(pattern) > len(pairs):
                    continue
                if all(s in allowed or (not exact and l in allowed)
                       for allowed, (s, l) in zip(pattern, pairs[i:i+len(pattern)])):
                    row = evidence[form]
                    row[0] += 1
                    if positions is not None and form in positions:
                        positions[form].append((uid, start + i))
                    if by_year:
                        row[3][passage[0]] += 1
                    # Runs from one paragraph are contiguous. An audit needs every
                    # matching paragraph, including multiple paragraphs in one text.
                    include_paragraph = (not row[2] or row[2][-1] != uid) if all_contexts else (passage not in row[1] and len(row[2]) < 2)
                    if include_paragraph:
                        row[2].append(uid)
                        if witnesses is not None:
                            witnesses[form, uid] = " ".join(s for s, _ in pairs[i:i+len(pattern)])
                    row[1].add(passage)
    result = {}
    for form, (hits, texts, locators, years) in evidence.items():
        entry = {"hits": hits, "texts": len(texts), "examples": locators}
        if by_year:
            entry["years"] = dict(sorted(years.items()))
        result[form] = entry
    return result


def reading_counts(source, forms, *, exact=False, all_contexts=False, by_year=False):
    """Count contiguous reading occurrences. Exact mode compares only observed surface forms."""
    runs, lemmas = _reading_index(_reading_paragraphs(source), exact=exact)
    return _count_matches(runs, lemmas, forms, exact=exact, all_contexts=all_contexts, by_year=by_year)


def _evidence_counts(source, forms, all_contexts, witnesses=None):
    # The original exact pass checked every paragraph and run boundary before aligning lemma tokens.
    paragraphs = []
    for row in _reading_paragraphs(source):
        for _ in zip(row[2].split("|"), row[3].split("|"), strict=True):
            pass
        paragraphs.append(row)
    runs, lemmas = _reading_index(paragraphs, exact=False)
    return (_count_matches(runs, lemmas, forms, exact=True, all_contexts=all_contexts,
                           witnesses=witnesses["exact"] if witnesses is not None else None),
            _count_matches(runs, lemmas, forms, exact=False, all_contexts=all_contexts,
                           witnesses=witnesses["with_word_forms"] if witnesses is not None else None))


def source_version(source):
    return json.loads(source.execute("SELECT value FROM meta WHERE name='manifest'").fetchone()[0])["corpus_version"]


def reading_surface_frequency(repo, value):
    """Report the original form's frequency and distribution, without passage text."""
    form = key(value)
    if len(form.split()) > 16 or " ".join(WORD.findall(form)) != form:
        raise ValueError("expected an English word or contiguous phrase")
    with closing(connect(repo / LEXICON_DB)) as source:
        row = reading_counts(source, [form], exact=True, by_year=True)[form]
    return {"form": form, "hits": row["hits"], "texts": row["texts"], "years": row["years"]}


def _quote(text, matched):
    """Return a short, intact window from the original. Never reconstruct it from lemmas."""
    if not isinstance(text, str):
        return None
    spans = list(WORD.finditer(text))
    words = matched.split()
    for i in range(len(spans) - len(words) + 1):
        end = i + len(words)
        window = text[spans[i].start():spans[end - 1].end()]
        if len(window) <= 200 and key(window) == matched:
            return text[spans[max(0, i - 5)].start():spans[min(len(spans), end + 5) - 1].end()]
    return None


def _core_form(whole, core):
    form = key(core)
    if " ".join(WORD.findall(form)) != form or f" {form} " not in f" {whole} ":
        raise ValidationError("核心搭配须是整组中的连续词块")
    return form


def reading_evidence(repo, items, *, all_contexts=False, core=None):
    """Return body-only counts and the original paragraphs that support them."""
    forms = list(dict.fromkeys(key(item) for item in items))
    if not forms or any(" ".join(WORD.findall(form)) != form for form in forms):
        raise ValidationError("用 --item 逐项提交要核对的英文单词或连续词组")
    if core is not None:
        if len(forms) != 1:
            raise ValidationError("请逐组指定要核对的整组和核心搭配")
        core = _core_form(forms[0], core)
    witnesses = {"exact": {}, "with_word_forms": {}}
    with closing(connect(repo / LEXICON_DB)) as source:
        exact, with_word_forms = _evidence_counts(source, [*forms, *([core] if core else [])], all_contexts, witnesses)
        locators = sorted({uid for counts in (exact, with_word_forms)
                           for row in counts.values() for uid in row["examples"]})
        paragraphs = {}
        if locators:
            placeholders = ",".join("?" for _ in locators)
            for uid, text in source.execute(f"SELECT id,text FROM units WHERE id IN ({placeholders})", locators):
                year, text_number, paragraph = READING_PARAGRAPH.fullmatch(uid).groups()
                paragraphs[uid] = {"year": int(year), "text_number": int(text_number or 1),
                                   "paragraph_number": int(paragraph), "text": text}
        def evidence(form):
            row = {"form": form, "exact": exact[form], "with_word_forms": with_word_forms[form],
                   "source": None, "status": "not_found"}
            basis = "exact" if row["exact"]["hits"] else "with_word_forms"
            for uid in row[basis]["examples"]:
                paragraph = paragraphs[uid]
                matched = witnesses[basis][form, uid]
                quote = _quote(paragraph["text"], matched)
                if not quote:
                    row["status"] = "unverified_source"
                    continue
                row["source"] = {k: v for k, v in paragraph.items() if k != "text"} | {
                    "locator": uid, "quote": quote, "basis": basis, "matched_form": matched}
                row["status"] = "exact" if basis == "exact" else "word_forms_only"
                break
            return row
        rows = [evidence(form) for form in forms]
        if core:
            rows[0]["core"] = evidence(core)
        return {"scope": READING_SCOPE, "corpus_version": source_version(source),
                "items": rows, "source_paragraphs": paragraphs}


def _continuous_form(text):
    if not isinstance(text, str) or not 0 < len(text.strip()) <= 200:
        return None
    form = key(text.strip())
    if " ".join(WORD.findall(form)) == form:
        return form
    # Preserve the submitted string on the receipt, but allow terminal sentence punctuation.
    literal = text.strip().rstrip(".,?!;:")
    if literal:
        form = key(literal)
        if " ".join(WORD.findall(form)) == form:
            return form
    return None


def correction_evidence(repo, corrections, *, turn):
    """Re-read all candidates in one corpus snapshot before committing this revision."""
    if not turn:
        raise ValidationError("作文改句需绑定本轮修订")
    requests, forms = [], {}
    for change in corrections:
        original, replacement = change["original"], change["replacement"]
        form = _continuous_form(replacement)
        core = change.get("core")
        if core is not None:
            core = _continuous_form(core)
            if not form or not core:
                raise ValidationError("请为连续替换词块标出其中的核心搭配")
            core = _core_form(form, core)
        candidates = change.get("candidates", [])
        if not isinstance(candidates, list) or not all(_continuous_form(c) for c in candidates):
            raise ValidationError("同义候选需要逐项填写连续英文词块")
        candidates = list(dict.fromkeys(_continuous_form(c) for c in candidates))
        prior = _continuous_form(original)
        requests.append((original, replacement, prior, form, core, candidates))
        forms.update(dict.fromkeys(f for f in (prior, form, core, *candidates) if f))
    result = {"turn": turn, "scope": READING_SCOPE, "corpus_version": None, "items": [],
              "status": "not_applicable"}
    if forms:
        try:
            evidence = reading_evidence(repo, forms, all_contexts=True)
        except (OSError, sqlite3.Error, ValueError, ValidationError, KeyError, TypeError):
            result.update(status="unavailable")
        else:
            result.update(status="ready", corpus_version=evidence["corpus_version"])
            # The private read covers every hit. Keep the revision receipt compact.
            for row in evidence["items"]:
                for basis in ("exact", "with_word_forms"):
                    row[basis]["examples"] = row[basis]["examples"][:2]
            forms.update({row["form"]:row for row in evidence["items"]})
    def item(form):
        row = forms.get(form)
        if row:
            return row
        return {"form": form, "exact": None, "with_word_forms": None, "source": None,
                "status": "unavailable" if form else "not_applicable"}
    for original, replacement, prior, form, core, candidates in requests:
        result["items"].append({**item(form), "original":original, "replacement":replacement,
                                "original_evidence":item(prior), "core":item(core) if core else None,
                                "candidates":[item(c) for c in candidates]})
    result["receipt_sha256"] = object_sha256(result)
    return result


@contextmanager
def table(repo):
    path = (repo / TABLE).resolve()
    if not path.is_file():
        raise ValidationError("先用 english_writing.py common prepare 生成作文常考表")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        with closing(connect(repo / LEXICON_DB)) as source:
            meta = dict(db.execute("SELECT name,value FROM meta"))
            if meta != {"version": VERSION, "source_version": source_version(source)}:
                raise ValidationError("真题语料已更新，请重建作文常考表")
        yield db


def inventory(db):
    counts = {r[0]: r[1] for r in db.execute("SELECT kind,count(*) FROM terms WHERE mode='lemma' GROUP BY kind")}
    return {"scope": SCOPE, "threshold": MIN_HITS, "source_version": dict(db.execute("SELECT * FROM meta"))["source_version"],
            "lemma_rows": counts, "surface_rows": db.execute("SELECT count(*) FROM terms WHERE mode='surface'").fetchone()[0]}


def repeated_sequences(runs):
    """Exhaust repeated contiguous sequences. An infrequent prefix cannot have a frequent extension."""
    previous = None
    length = 2
    while True:
        observed = defaultdict(Counter)
        for year, tokens in runs:
            for start in range(len(tokens) - length + 1):
                gram = tokens[start:start + length]
                if previous is None or gram[:-1] in previous:
                    observed[gram][year] += 1
        previous = {gram for gram, years in observed.items() if sum(years.values()) >= MIN_HITS}
        if not previous:
            return
        for gram in sorted(previous):
            yield " ".join(gram), observed[gram]
        length += 1

def phrase_forms(units, accepted):
    """Index only inflections actually observed together in a source unit."""
    trie = {}
    for item in accepted:
        node = trie
        for token in item.split():
            node = node.setdefault(token,{})
        node[None] = item
    aliases = set()
    for _,surface,lemma in units:
        literal,roots = surface.split(),lemma.split()
        for start in range(len(roots)):
            node = trie
            for i in range(start,len(roots)):
                node = node.get(roots[i])
                if node is None:
                    break
                if None in node:
                    aliases.add((" ".join(literal[start:i+1]),node[None]))
    return aliases


def build(repo):
    path = repo / TABLE
    with exclusive_lock(path.with_suffix(".lock")), closing(connect(repo / LEXICON_DB)) as source:
        version = source_version(source)
        if path.is_file():
            try:
                with table(repo) as old:
                    return inventory(old)
            except (sqlite3.DatabaseError, ValidationError):
                pass
        dictionaries = {r[0]: json.loads(r[1]).get("translations", []) for r in source.execute("SELECT item,data FROM entries")}
        known = {r[0] for r in source.execute("SELECT item FROM phrase_cache")}
        units = list(source.execute("""SELECT p.year,u.surface_text,u.lemma_text FROM units u JOIN papers p ON p.id=u.paper_id
             WHERE p.series='I' AND p.year BETWEEN 2010 AND 2026 AND u.scope='main'"""))
        if {u[0] for u in units} != set(range(2010, 2027)):
            raise ValidationError("英语一正式题面年份不完整")
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            staged = Path(tmp) / path.name
            with closing(sqlite3.connect(staged)) as out:
                out.executescript("""
                    CREATE TABLE meta(name TEXT PRIMARY KEY,value TEXT NOT NULL);
                    CREATE TABLE terms(item TEXT,mode TEXT,kind TEXT,hits INTEGER,papers INTEGER,years TEXT,gloss TEXT,
                        PRIMARY KEY(item,mode)) WITHOUT ROWID;
                    CREATE INDEX ranked_terms ON terms(kind,mode,hits DESC);
                    CREATE TABLE forms(surface TEXT, lemma TEXT, PRIMARY KEY(surface,lemma)) WITHOUT ROWID;
                """)
                out.executemany("INSERT INTO meta VALUES(?,?)", [("version", VERSION), ("source_version",version)])
                def save(item, mode, kind, years):
                    out.execute("INSERT INTO terms VALUES(?,?,?,?,?,?,?)",
                                (item,mode,kind,sum(years.values()),len(years),json.dumps(years,sort_keys=True),
                                 json.dumps(dictionaries.get(item, []),ensure_ascii=False)))
                core = defaultdict(dict)
                for item, mode, year, n in source.execute("""SELECT item,mode,year,n FROM counts WHERE series='I'
                         AND year BETWEEN 2010 AND 2026 AND scope='main'"""):
                    core[item,mode][year] = n
                for (item,mode),years in core.items():
                    if sum(years.values()) >= MIN_HITS:
                        save(item,mode,"phrase" if " " in item else "word",years)
                for column,mode in [(1,"surface"),(2,"lemma")]:
                    runs = [(u[0],tuple(run.split())) for u in units for run in u[column].split("|") if run.strip()]
                    for item,years in repeated_sequences(runs):
                        if item not in known and (item,mode) not in core:
                            save(item,mode,"sequence",years)
                out.executemany("INSERT INTO forms VALUES(?,?)", source.execute(
                    "SELECT DISTINCT surface,lemma FROM occurrences WHERE lemma_status!='ambiguous_literal'"))
                phrases = [r[0] for r in out.execute("SELECT item FROM terms WHERE mode='lemma' AND kind!='word'")]
                out.executemany("INSERT OR IGNORE INTO forms VALUES(?,?)", phrase_forms(units,phrases))
                out.commit()
                if out.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValidationError("作文常考表校验失败")
                summary = inventory(out)
            os.replace(staged,path)
        return summary


def lookup(db, form, mode="lemma"):
    row = db.execute("SELECT * FROM terms WHERE item=? AND mode=?", (key(form),mode)).fetchone()
    if row is None:
        return None
    result = dict(row)
    for field in ("years","gloss"):
        result[field] = json.loads(result[field])
    return result


def candidates(db, form):
    norm = key(form)
    options = {r[0] for r in db.execute("SELECT lemma FROM forms WHERE surface=?", (norm,))}
    return options or {norm}

def resolved_entry(db, form):
    entry = lookup(db,form)
    if entry:
        return entry
    options = candidates(db,form)
    canonical = lookup(db,next(iter(options))) if len(options)==1 else None
    return canonical or lookup(db,form,"surface")


def check_language(db, reference, phrases=(), lemmas=None, *, source_spans=()):
    """Check every lexical token, plus the explicitly taught multiword expressions as units."""
    if not isinstance(reference,str) or not reference.strip() or re.search(r"[\u3400-\u9fff]", reference):
        raise ValidationError("教练侧需提交完整英文备课句")
    matches = list(WORD.finditer(reference))
    words = [key(m.group()) for m in matches]
    outside_source = {key(m.group()) for m in matches
                      if not any(start <= m.start() and m.end() <= end for start, end in source_spans)}
    if not words:
        raise ValidationError("备课句缺少英文词")
    remainder = WORD.sub(" ",reference)
    remainder = re.sub(r"\b\d+(?:st|nd|rd|th|s)\b"," ",remainder,flags=re.I)
    if re.search("[A-Za-z]",remainder):
        raise ValidationError("备课句有未识别的字母，请核对数字、单位与单词边界")
    if (not isinstance(phrases,(list,tuple)) or any(not isinstance(p,str) or not p.strip() for p in phrases)
            or lemmas is not None and not isinstance(lemmas,dict)):
        raise ValidationError("词组或词形绑定格式有误")
    overrides = {key(k):key(v) for k,v in (lemmas or {}).items()}
    if set(overrides)-set(words):
        raise ValidationError("词形绑定未出现在备课句中")
    chosen, rejected = {}, []
    for word in dict.fromkeys(words):
        options = candidates(db,word)
        lemma = overrides.get(word)
        if lemma is not None and lemma not in options:
            raise ValidationError("未经词库核验的词形绑定："+word)
        if lemma is None:
            if len(options)>1:
                if word in outside_source:
                    rejected.append({"word":word,"possible_lemmas":sorted(options)})
                continue
            lemma = next(iter(options))
        term = lookup(db,lemma)
        if term is None:
            if word in outside_source:
                rejected.append({"word":word,"lemma":lemma})
        else:
            chosen[word] = {"lemma":lemma,"hits":term["hits"]}
    # Break on punctuation, numerals and sentence boundaries just as the source sequences do.
    runs = []
    end = None
    for match in WORD.finditer(reference):
        if end is None or not reference[end:match.start()].isspace():
            runs.append([])
        w = key(match.group())
        runs[-1].append((w,chosen.get(w,{}).get("lemma",w)))
        end = match.end()
    for phrase in phrases:
        tokens = key(phrase).split()
        present = any(all(t in pair for t,pair in zip(tokens,run[i:i+len(tokens)]))
                      for run in runs for i in range(len(run)-len(tokens)+1))
        printed = any(key(reference[start:end].rstrip(".!?")) == key(phrase) for start,end in source_spans)
        if not present or not (printed or resolved_entry(db,phrase)):
            rejected.append({"phrase":phrase,"in_reference":present})
    return {"ok":not rejected,"words":chosen,"rejected":rejected,
            "phrases":list(dict.fromkeys(p for p in phrases if " " in key(p) and
                                         (not source_spans or resolved_entry(db,p))))}


def main(repo, argv):
    p=argparse.ArgumentParser(description=SCOPE)
    p.add_argument("action",choices=("prepare","status","lookup","check","personal","reading"))
    p.add_argument("--item",action="append",default=[])
    p.add_argument("--core",help="另核本次 reading 整组中的一处核心搭配")
    p.add_argument("--candidates", metavar="JSON", help=(
        'Read-only comparison of [{"form":"clean air","core":"air"}]. For a usage review include '
        'sense and position, then return the reported review_sha256, corpus_version and contexts '
        'with [same sense, same position] booleans for each occurrence in order.'))
    p.add_argument("--all-contexts", action="store_true", help="在 reading 查询中读回全部命中段落，以便核对具体义项和句法位置")
    p.add_argument("--mode",choices=("surface","lemma"),default="lemma")
    args=p.parse_args(argv)
    if args.candidates is not None:
        if args.action != "reading" or args.item or args.core is not None:
            raise ValidationError("--candidates requires reading and provides its own forms and optional cores")
        from .writing_candidate_evidence import compare
        return compare(repo, args.candidates, all_contexts=args.all_contexts)
    if args.action=="prepare":
        return build(repo)
    if args.action=="reading":
        return reading_evidence(repo,args.item,all_contexts=args.all_contexts,core=args.core)
    if args.action=="personal":
        from .reading_to_writing import reading_targets
        return reading_targets(repo,repo/"intake",common_only=True,include_article_counts=True)
    with table(repo) as db:
        if args.action=="status":
            return inventory(db)
        if args.action=="check":
            request=json.load(sys.stdin)
            return check_language(db,request["reference_en"],request.get("phrases",[]),request.get("lemmas"))
        return [{"query":item,"entry":resolved_entry(db,item) if args.mode=="lemma" else lookup(db,item,"surface"),
                 "lemma_candidates":sorted(candidates(db,item))}
                for item in args.item]
