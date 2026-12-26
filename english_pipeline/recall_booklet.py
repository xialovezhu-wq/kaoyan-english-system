"""Lay out bilingual recall exercises and their keyed sentence diagrams on A4."""
import io
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile

W, H = 210 * 72 / 25.4, 297 * 72 / 25.4
LEFT, RIGHT, BOTTOM = 39, W-39, H-40
WIDTH = RIGHT-LEFT
WORDS = re.compile(r"[A-Za-z]+(?:[-’'][A-Za-z]+)*")
EXAMPLE = re.compile(
    r"(?<![A-Za-z])(?:[A-Z][A-Za-z'’-]*)(?:[,;:]?\s+[A-Za-z0-9][A-Za-z0-9'’%/-]*)+[.?!]"
)


LABELLED_EXAMPLE = re.compile(r"(?:例句|example)\s*[:：]\s*[a-z][a-z'’-]*(?:\s+[a-z0-9'’%/-]+)+[.?!]", re.I)
DIRECTION = re.compile(
    r"(?i)^(?:write|rewrite|fill|choose|complete|use|translate|answer|read|explain|compare|describe|"
    r"identify|match|check|underline|circle|summari[sz]e|give|list|what|which|where|when|who|how|why)\b"
)
PROMPT_KEYS = {"question": "written_key", "term_quiz": "term_key", "sentence_quiz": "diagrams"}
BLOCK_TYPES = set(PROMPT_KEYS) | set(PROMPT_KEYS.values()) | {"tree", "chart", "figure", "table", "label", "note"}
ANSWER_LABEL = re.compile(
    r"(?i)(?:^|[\s，。；,;：:])(?:Q[0-9]+\s*[:：=]|(?:the\s+)?(?:correct\s+)?answer\s*(?:is|[:：=])"
    r"|(?:正确|标准)?答案\s*(?:是|为|[:：=]))\s*(?:选项\s*)?[A-DＡ-Ｄ](?![A-Za-z0-9Ａ-Ｚａ-ｚ０-９_]|\s*(?:[?？]|吗|么|还是))"
)


def required(value, description):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("缺少" + description)
    return value.strip()


def sentence_text(ident, sentence, glossary):
    """The same ordered chunks supply the full line, word glosses and edge anchors."""
    for field in ("name", "zh", "relation", "why"):
        required(sentence.get(field), ident + " " + field)
    chunks = []
    if not isinstance(sentence.get("rows"), list) or not isinstance(glossary, dict):
        raise ValueError(ident + " 句图缺少词块或词义表")
    for row in sentence["rows"]:
        if not isinstance(row, list) or not row:
            raise ValueError(ident + " 句图缺少词块")
        for node in row:
            if not isinstance(node, list) or len(node) not in (3, 4):
                raise ValueError(ident + " 词块需要英文、本句义和语法作用")
            for field in node[:3]:
                required(field, ident + " 词块内容")
            local = node[3] if len(node) == 4 else {}
            if not isinstance(local, dict):
                raise ValueError(ident + " 词义须逐词对应")
            for word in WORDS.findall(node[0].lower()):
                required(local.get(word, glossary.get(word)), ident + " 词义 " + word)
            chunks.append(node[0])
    full = " ".join(chunks)
    if not full or full != sentence.get("en", full):
        raise ValueError(ident + " 词块未覆盖完整句")
    edges = sentence.get("edges", [])
    if not isinstance(edges, list) or (len(chunks) > 1 and not edges):
        raise ValueError(ident + " 缺少关系箭头")
    for edge in edges:
        if (not isinstance(edge, list) or len(edge) != 2 or edge[0] == edge[1]
                or any(type(i) is not int or not 1 <= i <= len(chunks) for i in edge)):
            raise ValueError(ident + " 关系箭头没有对应的两个词块")
    return full


def chart_details(block):
    """One shared denominator or explicit per-series bases, always printed with the data."""
    shape, data = block.get("shape"), block.get("data")
    pie = shape == "pie"
    if shape not in ("bar", "bars", "grouped", "pie") or not isinstance(data, list) or not data:
        raise ValueError("缺少图表类型或数据")
    required(block.get("title"), "图表标题")
    # Older booklets could spell out the unit in the basis alone. Never
    # infer percentages from a total of 100 or from a chart's shape.
    unit = block.get("unit")
    basis = block.get("basis")
    if "unit" not in block and isinstance(basis, str):
        explicit = re.search(r"(?:单位|\bunits?)\s*[:：]\s*([^，,；;。\n]+)", basis, re.I)
        if explicit:
            unit = explicit[1]
        elif re.search(r"[（(]\s*[%％]\s*[）)]|百分比|\bpercent(?:age)?s?\b(?!\s+points?)", basis, re.I):
            unit = "%"
    unit = required(unit, "图表单位")
    percentage = "%" in unit or "％" in unit or unit.casefold() in {"百分比", "百分数", "percent", "percentage", "per cent"}
    names, values = [], []
    labels = block.get("labels")
    if not pie and (not isinstance(labels, list) or not labels
                    or any(type(v) not in (str, int) or not str(v).strip() for v in labels)
                    or len({str(v).strip() for v in labels}) != len(labels)):
        raise ValueError("柱状图缺少横轴标签")
    for entry in data:
        if not isinstance(entry, list) or len(entry) != 2:
            raise ValueError("每组图表数据须有类别名称和数值")
        name, row = entry
        names.append(required(name, "类别名称"))
        if pie:
            values.append(row)
        elif isinstance(row, list) and len(row) == len(labels):
            values.extend(row)
        else:
            raise ValueError("标签与数据数目不符")
    if len(set(names)) != len(names) or any(type(v) not in (float, int) or (type(v) is float and not math.isfinite(v))
                                            or v < 0 or (percentage and v > 100) for v in values):
        raise ValueError("图表名称重复或数值无效")
    if pie and (not percentage or not math.isclose(sum(values), 100, abs_tol=.05)):
        raise ValueError("饼图须为同一总体，合计 100%")
    def describe(basis):
        if not isinstance(basis, dict):
            return required(basis, "图表口径")
        if set(basis) != set(names):
            raise ValueError("必须逐系列说明基数")
        bases = {name: required(basis[name], "系列基数") for name in names}
        if pie and len(set(bases.values())) != 1:
            raise ValueError("饼图只用一个分母")
        return "；".join(name + "：" + bases[name] for name in names)

    denominator = block.get("denominator", block.get("basis"))
    caption = "单位：" + unit + "　" + ("分母：" if percentage else "口径：") + describe(denominator)
    if "basis" in block and block["basis"] != denominator:
        caption += "　口径：" + describe(block["basis"])
    limits = block.get("constraints", [])
    if isinstance(limits, str):
        limits = [limits]
    if not isinstance(limits, list):
        raise ValueError("请列明题面限制，无限制时填空列表")
    if limits:
        caption += "\n限制：" + "；".join(required(v, "题面限制") for v in limits)
    return caption, ("%" if percentage else ""), (100 if percentage else max(values) or 1)


def _check_pairs(prompts, keys, spec):
    """A supplementary diagram may stand alone, but never substitute for another kind of key."""
    if not prompts or any(keys.get(ident) != expected for ident, expected in prompts.items()):
        raise ValueError("必须有手写题和逐号、逐类型对应的答案")
    if any(kind != "diagrams" and ident not in prompts for ident, kind in keys.items()):
        raise ValueError("题解没有对应的手写题")
    if "coverage" not in spec:  # In-memory layout drafts need not be assigned to packages yet.
        return
    coverage = spec["coverage"]
    if not isinstance(coverage, dict) or not coverage:
        raise ValueError("正式单元与题号须逐项对应")
    covered = set()
    for pid, ids in coverage.items():
        required(pid, "正式单元编号")
        if (not isinstance(ids, list) or not ids or any(not isinstance(i, str) or i not in keys for i in ids)
                or not prompts.keys() & set(ids)):
            raise ValueError("正式单元没有对应的纸上题解和手写题 " + pid)
        covered.update(ids)
    if prompts.keys() - covered:
        raise ValueError("手写题没有对应的正式单元")


def _check_visible_answers(front, answers):
    """Check complete keys in their own prompts and in shared pre-answer text."""
    common = front.get(None, set())
    visible = set().union(*front.values())
    visible.update(ident.casefold().replace("-", " ").replace("_", " ") for ident in answers)
    for ident, raw in answers.items():
        answer = " ".join(raw.split()).casefold()
        own = front.get(ident, set())
        if answer in own:
            raise ValueError("手写区不能预先给出答案")
        # A single shared word, number or option label may be a legitimate hint.
        # For longer keys, allow surrounding punctuation but not a partial word.
        if len(WORDS.findall(answer)) < 2:
            continue
        phrase = re.escape(answer.rstrip(".?!。！？"))
        pattern = re.compile(r"(?<![a-z0-9_-])(?<![a-z0-9]['’])" + phrase + r"(?![a-z0-9_-]|['’][a-z0-9])")
        if answer in visible or any(pattern.search(text) for text in own | common):
            raise ValueError("手写区不能预先给出答案")


def validate_spec(spec):
    """Check visible content only. Source evidence and publication permissions belong to the caller."""
    if not isinstance(spec, dict) or not isinstance(spec.get("pages"), list):
        raise ValueError("缺少纸页")
    body, diagrams, front, answers = [], set(), {}, {}
    prompts, keys = {}, {}

    def collect(value, *, before_answers=False, instruction=False, prompt=None):
        if isinstance(value, str):
            text = " ".join(value.split())
            body.append((text, instruction))
            if before_answers:
                if ANSWER_LABEL.search(text):
                    raise ValueError("手写区不能预先给出答案")
                front.setdefault(prompt, set()).add(text.casefold())
        elif isinstance(value, (list, dict)):
            for item in value if isinstance(value, list) else value.values():
                collect(item, before_answers=before_answers, instruction=instruction, prompt=prompt)

    def lookup(group, ident):
        records = spec.get(group)
        if not isinstance(records, dict) or not isinstance(records.get(ident), dict):
            raise ValueError("未找到题号对应的内容 " + ident)
        return records[ident]

    collect(spec.get("title"), before_answers=True)
    collect(spec.get("series"), before_answers=True)
    for page in spec["pages"]:
        if not isinstance(page, dict) or not isinstance(page.get("blocks"), list):
            raise ValueError("纸页缺少内容")
        blocks = page["blocks"]
        # A cover can have no questions. The first answer page may start
        # with a heading or a note before its first numbered key.
        kinds = [b.get("type") for b in blocks if isinstance(b, dict)]
        exercise_page = not keys and (any(k in tuple(PROMPT_KEYS) for k in kinds)
                                      or not any(k in PROMPT_KEYS.values() for k in kinds))
        for field in ("part", "title", "note"):
            collect(page.get(field), before_answers=exercise_page, instruction=True)
        for block in blocks:
            kind = block.get("type") if isinstance(block, dict) else None
            if not isinstance(kind, str) or kind not in BLOCK_TYPES:
                raise ValueError("未知纸页内容 " + str(kind))
            if kind in PROMPT_KEYS and keys:
                raise ValueError("全部手写题须排在答案之前")
            if kind in ("note", "label", "question", "written_key"):
                required(block.get("text"), "题目或详解")
                if kind != "question":
                    collect(block["text"], before_answers=exercise_page and kind != "written_key",
                            instruction=kind in ("note", "label"))
            if kind == "written_key":
                for field in ("usage", "variants", "difference"):
                    if field in block:
                        values = block[field] if isinstance(block[field], list) else [block[field]]
                        if not values:
                            raise ValueError("详解内容不能为空")
                        for value in values:
                            collect(required(value, "详解内容"))
            if kind == "chart":
                chart_details(block)
                for field in ("title", "unit", "basis", "denominator", "constraints", "data", "labels"):
                    collect(block.get(field), before_answers=exercise_page, instruction=field == "constraints")
            if kind in ("tree", "table"):
                for field in (("root", "branches") if kind == "tree" else ("rows",)):
                    collect(block.get(field), before_answers=exercise_page)
            if kind not in PROMPT_KEYS and kind not in PROMPT_KEYS.values():
                continue
            ids = [block.get("id")] if kind in ("question", "written_key") else block.get("ids")
            if not isinstance(ids, list) or not ids:
                raise ValueError("题组缺少编号")
            found = prompts if kind in PROMPT_KEYS else keys
            if kind in ("term_quiz", "term_key"):
                columns = block.get("columns", 2)
                if type(columns) is not int or columns < 1 or 49 * columns >= WIDTH + 19:
                    raise ValueError("词组栏数没有可用的书写空间")
            for ident in ids:
                if (not re.fullmatch(r"[\w.-]+", required(ident, "题号")) or ident != ident.strip()
                        or ANSWER_LABEL.search(ident)):
                    raise ValueError("题号不能含正文或答案")
                if ident in found:
                    raise ValueError("重复的题目或答案编号")
                found[ident] = PROMPT_KEYS.get(kind, kind)
                if kind in ("question", "sentence_quiz"):
                    if kind == "sentence_quiz":
                        sentence = lookup("sentences", ident)
                        collect(sentence.get("zh"), before_answers=True, prompt=ident)
                        collect(sentence.get("cue"), before_answers=True, instruction=True, prompt=ident)
                        count = sentence.get("lines", 2)
                    else:
                        collect(block["text"], before_answers=True, instruction=True, prompt=ident)
                        collect(block.get("guide"), before_answers=True, instruction=True, prompt=ident)
                        count = block.get("lines")
                    if type(count) is not int or count < 1:
                        raise ValueError("每道手写题至少保留一行")
                elif kind == "written_key":
                    answers[ident] = block["text"]
                elif kind == "diagrams":
                    sentence = lookup("sentences", ident)
                    glossary = spec.get("glossary")
                    full = sentence_text(ident, sentence, glossary)
                    diagrams.add(" ".join(full.split()))
                    if ident in prompts:
                        answers[ident] = full
                    for field in ("name", "why", "relation", "focus", "zh"):
                        collect(sentence.get(field))
                    for row in sentence["rows"]:
                        for node in row:
                            collect(node[1:3])
                            local = node[3] if len(node) == 4 else {}
                            for word in WORDS.findall(node[0].lower()):
                                collect(local.get(word, glossary.get(word)))
                elif kind in ("term_quiz", "term_key"):
                    term = lookup("terms", ident)
                    for field in (("zh", "en", "help") if kind == "term_key" else ("zh",)):
                        collect(required(term.get(field), ident + " " + field), before_answers=kind == "term_quiz",
                                prompt=ident)
                    if kind == "term_key":
                        answers[ident] = term["en"]
    _check_pairs(prompts, keys, spec)
    _check_visible_answers(front, answers)
    for text, instruction in body:
        for full in diagrams:
            text = text.replace(full, " ")
        if LABELLED_EXAMPLE.search(text) or any(
                not (instruction and DIRECTION.match(match[0])) for match in EXAMPLE.finditer(text)):
            raise ValueError("正文英文例句没有对应的纸上句图")


def new_canvas(stream):
    from reportlab.pdfgen import canvas
    return canvas.Canvas(stream, pagesize=(W, H), invariant=1)


def text_width(value, font, size):
    from reportlab.pdfbase.pdfmetrics import stringWidth
    return stringWidth(value, font, size)


def fonts():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    base = Path("/System/Library/Fonts")
    for name, file, face in [
        ("body", "STHeiti Light.ttc", 1), ("bold", "STHeiti Medium.ttc", 1),
        ("title", "Supplemental/Songti.ttc", 1), ("english", "Supplemental/Georgia.ttf", 0),
        ("chunk", "Supplemental/Arial Bold.ttf", 0),
    ]:
        pdfmetrics.registerFont(TTFont(name, str(base/file), subfontIndex=face))


def lines(text, font, size, width):
    out = []
    for para in str(text).split("\n"):
        tokens = re.findall(r"[A-Za-z0-9]+(?:[-’'./][A-Za-z0-9]+)*|\s+|.", para)
        row = ""
        for token in tokens:
            if token.strip() and text_width(token, font, size) > width:
                raise ValueError("单个词超过列宽，请减少栏数或重新分块")
            if row and text_width(row+token, font, size) > width:
                out.append(row.rstrip())
                row = token.lstrip()
            else:
                row += token if row else token.lstrip()
        out.append(row.rstrip())
    return out


def bits(node, glossary):
    en, zh, role, *details = node
    local = details[0] if details else {}
    words = list(dict.fromkeys(w.lower() for w in WORDS.findall(en)))
    gloss = " · ".join(w+" "+(local[w] if w in local else glossary[w]) for w in words)
    return en, zh, role, gloss


class Book:
    def __init__(self, spec, stream, answers, total=0):
        validate_spec(spec)
        self.s, self.answers, self.total = spec, answers, total
        self.c = new_canvas(stream)
        self.c.setTitle(spec["title"])
        self.c.setAuthor("英语一 · 当日学习复习")
        self.page = 0
        self.keys, self.asked = {}, {}

    def text(self, x, y, value, font="body", size=10, width=WIDTH, leading=None):
        leading = leading or size*1.35
        self.c.setFont(font, size)
        for row in lines(value, font, size, width):
            self.c.drawString(x,H-y-size,row)
            y += leading
        return y

    def line(self, x, y, xx, yy, weight=.6):
        self.c.setLineWidth(weight)
        self.c.line(x,H-y,xx,H-yy)

    def arrow(self, x, y, xx, yy):
        self.line(x,y,xx,yy)
        self.tip(x,y,xx,yy)

    def tip(self, x, y, xx, yy):
        angle = math.atan2(yy-y, xx-x)
        for shift in (-.52,.52):
            self.line(xx,yy,xx-4.6*math.cos(angle+shift),yy-4.6*math.sin(angle+shift))

    def begin(self, page, continued=False):
        if self.page:
            self.c.showPage()
        self.page += 1
        self.section = page
        self.text(LEFT,25,self.s["study_date"].replace("-",".")+"    /    "+self.s["series"],"bold",9.2)
        badge = page["part"]
        self.c.setFillGray(0)
        self.c.roundRect(RIGHT-67,H-43,67,20,3,fill=1,stroke=0)
        self.c.setFillGray(1)
        self.text(RIGHT-57,26,badge,"bold",10.4,66)
        self.c.setFillGray(0)
        self.line(LEFT,50,RIGHT,50,1.1)
        y = self.text(LEFT,61,page["title"]+("（续）" if continued else ""),"title",23.5)
        self.y = self.text(LEFT,y+3,page["note"],size=10.4)+12
        self.line(LEFT,H-31,RIGHT,H-31)
        self.text(LEFT,H-25,self.s["title"],size=8.8)
        self.c.setFont("chunk",9)
        self.c.drawRightString(RIGHT,16,str(self.page)+(f" / {self.total}" if self.total else ""))

    def need(self, h):
        if self.y+h > BOTTOM:
            self.begin(self.section,True)
        if self.y+h > BOTTOM:
            raise ValueError(f"内容超过单页：{self.section['title']}")

    def label(self, text):
        self.need(32)
        self.y = self.text(LEFT,self.y,text,"bold",12)+7

    def answer(self, ident):
        if ident in self.keys:
            raise ValueError("重复的答案编号 "+ident)
        self.keys[ident] = self.page

    def cue(self, ident):
        self.asked[ident] = self.page
        return "答案 "+str(self.answers[ident])+" 页" if ident in self.answers else ""

    def prompt(self, ident, description, count, guide=""):
        height = len(lines(description,"body",11.1,WIDTH-112))*15+count*19+14
        if guide:
            height += len(lines(guide,"body",9.3,WIDTH-40))*13+2
        self.need(height)
        ref = self.cue(ident)
        self.text(LEFT,self.y,ident,"chunk",10.5)
        self.c.setFont("body",8.6)
        self.c.drawRightString(RIGHT,H-self.y-10,ref)
        self.y = self.text(LEFT+35,self.y,description,size=11.1,width=WIDTH-112,leading=15)
        if guide:
            self.y = self.text(LEFT+35,self.y+2,guide,size=9.3,width=WIDTH-40,leading=13)
        for _ in range(count):
            self.y += 19
            self.line(LEFT+35,self.y-2,RIGHT,self.y-2,.43)
        self.y += 11

    def terms(self, ids, show, columns):
        if not show:
            pages=sorted({self.answers[i] for i in ids if i in self.answers})
            lookup="、".join(map(str,pages)) if pages else "…"
            self.need(44)
            self.y=self.text(LEFT,self.y,"写出英文，按编号核对。答案见第 "+lookup+" 页。",size=9.3)+5
        w = (WIDTH-19*(columns-1))/columns
        for start in range(0,len(ids),columns):
            cells = []
            for ident in ids[start:start+columns]:
                item=self.s["terms"][ident]
                fields=[(item["zh"],"bold",10.8)]
                if show:
                    fields += [(item["en"],"chunk",10.7),(item["help"],"body",9.3)]
                h=sum(len(lines(t,f,s,w-30))*s*1.35+2 for t,f,s in fields)
                cells.append((ident,fields,h+(9 if show else 21)))
            height=max(h for _,_,h in cells)
            self.need(height+2)
            for col,(ident,fields,_) in enumerate(cells):
                x=LEFT+col*(w+19)
                self.text(x,self.y+1,ident,"chunk",8.6)
                y=self.y
                if show:
                    self.answer(ident)
                for txt,font,size in fields:
                    y=self.text(x+27,y,txt,font,size,w-30)+2
                if not show:
                    self.cue(ident)
                    self.line(x+27,y+13,x+w-1,y+13,.6)
                else:
                    self.line(x,self.y+height-4,x+w,self.y+height-4,.32)
            self.y += height+2

    def tree(self, block):
        branches=block["branches"]
        h=39*len(branches)
        self.need(h+20)
        middle=self.y+h/2
        self.c.roundRect(LEFT,H-middle-18,106,36,4,stroke=1,fill=0)
        self.text(LEFT+10,middle-9,block["root"],"bold",12.2,92)
        self.line(LEFT+106,middle,LEFT+124,middle)
        self.line(LEFT+124,self.y+16,LEFT+124,self.y+h-23)
        for i,(head,detail) in enumerate(branches):
            y=self.y+i*39
            self.arrow(LEFT+124,y+16,LEFT+145,y+16)
            self.text(LEFT+152,y,head,"bold",11.2,WIDTH-153)
            self.text(LEFT+152,y+16,detail,size=9.6,width=WIDTH-153)
        self.y+=h+11

    def chart(self, b):
        caption, suffix, scale = chart_details(b)
        pie, data = b["shape"] == "pie", b["data"]
        legend = [name + (f"   {value}{suffix}" if pie else "") for name, value in data]
        legend_width = (WIDTH-111 if pie else WIDTH)/2
        legend_height = sum(max(len(lines(t, "body", 9.5, legend_width-19))
                                for t in legend[i:i+2])*13+4 for i in range(0, len(data), 2))
        title_height = len(lines(b["title"], "bold", 11.5, WIDTH))*16 + 3
        caption_height = len(lines(caption, "body", 9.3, WIDTH))*13 + 8
        plot_height = max(80, legend_height) if pie else 92 + legend_height
        self.need(title_height + plot_height + caption_height)
        top = self.text(LEFT, self.y, b["title"], "bold", 11.5, leading=16) + 3

        def gray(i):
            self.c.setFillGray(.15 + .75*i/max(1, len(data)-1))

        if pie:
            angle = 90
            for i, (_, value) in enumerate(data):
                gray(i)
                self.c.wedge(LEFT+9, H-top-76, LEFT+83, H-top-2, angle, 3.6*value, stroke=1, fill=1)
                angle += 3.6*value
        else:
            baseline = top + 72
            group = WIDTH / len(b["labels"])
            step = group / (len(data) + .65)
            self.line(LEFT, baseline, RIGHT, baseline)
            for i, label in enumerate(b["labels"]):
                x = LEFT + group*(i+.5)
                label = required(str(label), "横轴标签")
                if text_width(label, "body", 9) > group-3:
                    raise ValueError("横轴标签超出分组宽度")
                self.c.setFont("body", 9)
                self.c.drawCentredString(x, H-baseline-11, label)
                for j, (_, values) in enumerate(data):
                    value = values[i]
                    height = value/scale*56
                    center = x + (j-(len(data)-1)/2)*step
                    display = f"{value}{suffix}"
                    if text_width(display, "chunk", 9) > step-2:
                        raise ValueError("数据标签超出柱宽，请拆分图表")
                    gray(j)
                    self.c.rect(center-step*.4, H-baseline, step*.8, height, stroke=1, fill=1)
                    self.c.setFillGray(0)
                    self.c.setFont("chunk", 9)
                    self.c.drawCentredString(center, H-baseline+height+3, display)
        y = top if pie else top+92
        for i in range(0, len(legend), 2):
            bottom = y
            for k, name in enumerate(legend[i:i+2]):
                x = LEFT + (111 if pie else 0) + k*legend_width
                gray(i+k)
                self.c.rect(x, H-y-10, 9, 9, stroke=1, fill=1)
                self.c.setFillGray(0)
                bottom = max(bottom, self.text(x+14, y, name, size=9.5, width=legend_width-19, leading=13))
            y = bottom + 4
        self.y = self.text(LEFT, top+plot_height, caption, size=9.3, leading=13) + 8

    def figure(self, block):
        from reportlab.lib.utils import ImageReader
        img = ImageReader(block["path"])
        w, h = img.getSize()
        scale = min(WIDTH/w, block.get("height", 150)/h)
        w, h = w*scale, h*scale
        self.need(h+10)
        self.c.drawImage(img, LEFT+(WIDTH-w)/2, H-self.y-h, w, h,
                         preserveAspectRatio=True, mask="auto")
        self.y += h+10

    def table(self, block):
        rows = block["rows"]
        width = WIDTH/len(rows[0])
        self.need(23*len(rows)+10)
        for i, row in enumerate(rows):
            font = "bold" if i == 0 else "body"
            if len(row) != len(rows[0]):
                raise ValueError("表格列数不同")
            for j, cell in enumerate(row):
                if text_width(cell, font, 10) > width-12:
                    raise ValueError("表格单元格超宽："+cell)
                self.text(LEFT+j*width+6,self.y+3,cell,font,10,width-12)
            self.y += 23
            self.line(LEFT,self.y,RIGHT,self.y,.8 if i == 0 else .35)
        self.y += 10

    def diagram(self, ident):
        s=self.s["sentences"][ident]
        material=[]
        full=" ".join(n[0] for row in s["rows"] for n in row)
        intro=[(ident+"   "+s["name"],"bold",13.1),(full,"english",12.2),(s["zh"],"body",10.7)]
        heads=sum(len(lines(t,f,z,WIDTH))*z*1.35+3 for t,f,z in intro)
        edges=s.get("edges",[])
        focus=s.get("focus","")
        rail=10 if edges else 0
        for row in s["rows"]:
            gap=15
            data=[bits(n,self.s["glossary"]) for n in row]
            fields=[("chunk",10.6),("body",10.1),("bold",9.1),("body",8.9)]
            weights=[max(64,text_width(en,"chunk",10.6)+15,
                         text_width(zh,"body",10.1)+15,
                         .42*text_width(gl,"body",8.9)+15) for en,zh,_,gl in data]
            widths=[(WIDTH-gap*(len(row)-1))*v/sum(weights) for v in weights]
            heights=[max(len(lines(("8 · " if i==2 else "")+v[i],f,z,w-16))*z*1.35 for v,w in zip(data,widths))+2.2
                     for i,(f,z) in enumerate(fields)]
            material.append((widths,data,fields,heights))
        tail="关系  "+s["relation"]+"\n"+s["why"]
        below=len(lines(tail,"body",9.8,WIDTH))*13.3+8
        height=heads+sum(sum(t[3])+13+rail for t in material)+below+9
        self.need(height)
        self.answer(ident)
        for idx,(txt,font,z) in enumerate(intro):
            if idx==0 and focus:
                fw=text_width(focus,"bold",9.6)
                if fw+text_width(txt,font,z)+12>WIDTH:
                    raise ValueError(ident+" 重点与句图标题重叠")
                self.text(RIGHT-fw,self.y+2,focus,"bold",9.6,fw+1)
                self.line(RIGHT-fw,self.y+14,RIGHT,self.y+14,.82)
            self.y=self.text(LEFT,self.y,txt,font,z)+3
        number=0
        anchors={}
        for widths,data,fields,heights in material:
            y=self.y+2+rail
            x=LEFT
            for i,(values,w) in enumerate(zip(data,widths)):
                number+=1
                anchors[number]=(x+w/2,y)
                self.c.setLineWidth(.7)
                box=sum(heights[:3])+6
                self.c.roundRect(x,H-y-box,w,box,4,stroke=1,fill=0)
                t=y+4
                for j,(v,(font,z),h) in enumerate(zip(values,fields,heights)):
                    if j==2: v=str(number)+" · "+v
                    if j==3: t=y+box+2
                    self.text(x+7,t,v,font,z,w-14)
                    t+=h
                if i<len(data)-1:
                    self.arrow(x+w+2,y+box/2,x+w+13,y+box/2)
                x+=w+15
            self.y+=sum(heights)+13+rail
        for source,target in edges:
            x,y=anchors[source]
            xx,yy=anchors[target]
            p=self.c.beginPath()
            p.moveTo(x,H-y)
            if y==yy:
                p.curveTo(x,H-y+12,xx,H-yy+12,xx,H-yy)
            else:
                side=RIGHT+5
                for px,py in [(x,y-7),(side,y-7),(side,yy-9),(xx,yy-9),(xx,yy)]:
                    p.lineTo(px,H-py)
            self.c.setLineWidth(.65)
            self.c.drawPath(p)
            self.tip(xx,yy-6,xx,yy)
        self.y=self.text(LEFT,self.y,tail,size=9.8,leading=13.3)+5
        self.line(LEFT,self.y,RIGHT,self.y,.65)
        self.y+=13

    def render(self):
        for page in self.s["pages"]:
            if page.get("flow") and self.page and BOTTOM-self.y>245 and self.section["part"]==page["part"]:
                self.section=page
                self.line(LEFT,self.y+4,RIGHT,self.y+4,1.1)
                self.y=self.text(LEFT,self.y+12,page["title"],"title",17.5)+3
                self.y=self.text(LEFT,self.y,page["note"],size=10.4)+12
            else:
                self.begin(page)
            blocks=page["blocks"]
            for i,b in enumerate(blocks):
                kind=b["type"]
                if kind=="tree": self.tree(b)
                elif kind=="chart": self.chart(b)
                elif kind=="figure": self.figure(b)
                elif kind=="table": self.table(b)
                elif kind=="label": self.label(b["text"])
                elif kind=="note":
                    n=len(lines(b["text"],"body",10.4,WIDTH))
                    self.need(n*14.1+9)
                    self.y=self.text(LEFT,self.y,b["text"],size=10.4)+9
                elif kind in ("term_quiz","term_key"):
                    self.terms(b["ids"],kind=="term_key",b.get("columns",2))
                elif kind=="question":
                    self.prompt(b["id"],b["text"],b["lines"],b.get("guide",""))
                elif kind=="written_key":
                    following=blocks[i+1] if i+1<len(blocks) else {}
                    extra=0
                    if following.get("type")=="note":
                        extra=len(lines(following["text"],"body",10.4,WIDTH))*14.1+9
                    title = b["id"]+"   "+b["text"]
                    detail = []
                    for field, name in (("usage", "用法"), ("variants", "可接受变体"), ("difference", "与原写的区别")):
                        if field in b:
                            values = b[field] if isinstance(b[field], list) else [b[field]]
                            detail.append(name + "：" + required("；".join(values), name))
                    height = max(32, len(lines(title, "bold", 12, WIDTH))*16.2 + 7)
                    self.need(height + extra + sum(len(lines(t, "body", 10, WIDTH))*13.5+4 for t in detail))
                    self.answer(b["id"])
                    self.label(title)
                    for text in detail:
                        self.y = self.text(LEFT, self.y, text, size=10) + 4
                elif kind=="sentence_quiz":
                    for ident in b["ids"]:
                        s=self.s["sentences"][ident]
                        self.prompt(ident,s["zh"],s.get("lines",2),s.get("cue",""))
                elif kind=="diagrams":
                    for ident in b["ids"]: self.diagram(ident)
                else: raise ValueError("未知纸页内容 "+kind)
        missing=self.asked.keys()-self.keys.keys()
        if missing: raise ValueError(f"有题无答案：{sorted(missing)}")
        if not self.asked or not self.keys or max(self.asked.values()) >= min(self.keys.values()):
            raise ValueError("答案必须在全部手写练习之后另页排版")
        self.c.save()
        return self.page,self.keys


def main():
    spec=json.loads(Path(sys.argv[1]).read_text())
    if not isinstance(spec, dict) or not spec.get("coverage"):
        raise ValueError("正式单元与题号须逐项对应")
    fonts()
    total,answers=Book(spec,io.BytesIO(),{}).render()
    for pid,ids in spec["coverage"].items():
        if not ids or set(ids)-answers.keys():
            raise ValueError("正式单元没有对应的纸上题解 "+pid)
    dest=Path(sys.argv[2])
    with tempfile.NamedTemporaryFile(dir=dest.parent,suffix=".pdf",delete=False) as out:
        try:
            actual,keys=Book(spec,out,answers,total).render()
            if (actual,keys)!=(total,answers): raise ValueError("答案页码失配")
            out.flush()
            os.replace(out.name,dest)
        finally:
            Path(out.name).unlink(missing_ok=True)
    result = {"pages": total, "answer_pages": answers}
    if "--manual-duplex" in sys.argv[3:]:
        from pypdf import PdfReader, PdfWriter
        pages = PdfReader(dest).pages
        for side, indices in (("front", range(0,total,2)), ("back", reversed(range(1,total,2)))):
            writer = PdfWriter()
            if side == "back" and total % 2:
                writer.add_blank_page(width=W, height=H)
            for i in indices:
                writer.add_page(pages[i])
            path = dest.with_name(dest.stem+("-正面.pdf" if side=="front" else "-反面倒序.pdf"))
            with path.open("wb") as stream:
                writer.write(stream)
            result[side] = str(path)
    print(json.dumps(result,ensure_ascii=False))


if __name__=="__main__":
    main()
