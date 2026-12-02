"""Lay out bilingual recall exercises and their keyed sentence diagrams on A4."""
import io
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile

from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

W, H = A4
LEFT, RIGHT, BOTTOM = 39, W-39, H-40
WIDTH = RIGHT-LEFT
WORDS = re.compile(r"[A-Za-z]+(?:[-’'][A-Za-z]+)*")


def fonts():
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
            if row and pdfmetrics.stringWidth(row+token, font, size) > width:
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
        self.s, self.answers, self.total = spec, answers, total
        self.c = canvas.Canvas(stream, pagesize=A4, invariant=1)
        self.c.setTitle(spec["title"])
        self.c.setAuthor("英语一 · 当日学习复习")
        self.page = 0
        self.keys, self.asked = {}, set()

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
        self.asked.add(ident)
        return "答案 "+str(self.answers[ident])+" 页" if ident in self.answers else ""

    def prompt(self, ident, description, count, guide=""):
        ref = self.cue(ident)
        height = len(lines(description,"body",11.1,WIDTH-112))*15+count*19+14
        if guide:
            height += len(lines(guide,"body",9.3,WIDTH-40))*13+2
        self.need(height)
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
                else:
                    self.cue(ident)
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
        self.need(119 if b["shape"]=="pie" else 144)
        self.y=self.text(LEFT,self.y,b["title"],"bold",11.5)+3
        top=self.y
        if b["shape"]=="pie":
            start=90
            for i,(label,v) in enumerate(b["data"]):
                gray=[.15,.47,.71,.93][i]
                self.c.setFillGray(gray)
                self.c.wedge(LEFT+9,H-top-76,LEFT+83,H-top-2,start,3.6*v,stroke=1,fill=1)
                start+=3.6*v
                x=LEFT+108+(i%2)*143
                y=top+7+(i//2)*28
                self.c.rect(x,H-y-9,9,9,stroke=1,fill=1)
                self.c.setFillGray(0)
                self.text(x+16,y-3,f"{label}   {v}%","bold",10.5)
            self.y=top+80
        else:
            baseline=top+70
            self.line(LEFT+18,baseline,RIGHT-9,baseline)
            for i,year in enumerate(b["labels"]):
                x=LEFT+48+i*103
                for j,(_,vals) in enumerate(b["data"]):
                    v=vals[i];bar=v*.70
                    self.c.setFillGray(.18 if j==0 else .84)
                    self.c.rect(x+j*29,H-baseline,23,bar,stroke=1,fill=1)
                    self.c.setFillGray(0)
                    self.text(x+j*29,baseline-bar-15,f"{v}%","chunk",9)
                self.text(x+9,baseline+2,year,"chunk",9)
            for j,(name,_) in enumerate(b["data"]):
                x=RIGHT-145;y=top+10+j*25
                self.c.setFillGray(.18 if j==0 else .84)
                self.c.rect(x,H-y-9,10,10,stroke=1,fill=1)
                self.c.setFillGray(0)
                self.text(x+15,y-3,name,size=9.1,width=128)
            self.y=baseline+18
        self.y=self.text(LEFT,self.y,b["basis"],size=9.3)+8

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
                if pdfmetrics.stringWidth(cell, font, 10) > width-12:
                    raise ValueError("表格单元格超宽："+cell)
                self.text(LEFT+j*width+6,self.y+3,cell,font,10,width-12)
            self.y += 23
            self.line(LEFT,self.y,RIGHT,self.y,.8 if i == 0 else .35)
        self.y += 10

    def diagram(self, ident):
        s=self.s["sentences"][ident]
        material=[]
        full=" ".join(n[0] for row in s["rows"] for n in row)
        if "en" in s and full!=s["en"]:
            raise ValueError(ident+" 词块未覆盖完整句")
        intro=[(ident+"   "+s["name"],"bold",13.1),(full,"english",12.2),(s["zh"],"body",10.7)]
        heads=sum(len(lines(t,f,z,WIDTH))*z*1.35+3 for t,f,z in intro)
        edges=s.get("edges",[])
        focus=s.get("focus","")
        rail=10 if edges else 0
        for row in s["rows"]:
            gap=15
            data=[bits(n,self.s["glossary"]) for n in row]
            fields=[("chunk",10.6),("body",10.1),("bold",9.1),("body",8.9)]
            weights=[max(64,pdfmetrics.stringWidth(en,"chunk",10.6)+15,
                         pdfmetrics.stringWidth(zh,"body",10.1)+15,
                         .42*pdfmetrics.stringWidth(gl,"body",8.9)+15) for en,zh,_,gl in data]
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
                fw=pdfmetrics.stringWidth(focus,"bold",9.6)
                if fw+pdfmetrics.stringWidth(txt,font,z)+12>WIDTH:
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
                    self.need(32+extra)
                    self.answer(b["id"])
                    self.label(b["id"]+"   "+b["text"])
                elif kind=="sentence_quiz":
                    for ident in b["ids"]:
                        s=self.s["sentences"][ident]
                        self.prompt(ident,s["zh"],s.get("lines",2),s.get("cue",""))
                elif kind=="diagrams":
                    for ident in b["ids"]: self.diagram(ident)
                else: raise ValueError("未知纸页内容 "+kind)
        self.c.save()
        missing=self.asked-self.keys.keys()
        if missing: raise ValueError(f"有题无答案：{sorted(missing)}")
        return self.page,self.keys


def main():
    spec=json.loads(Path(sys.argv[1]).read_text())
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
