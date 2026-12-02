"""Render coach-authored, original practice data in verified exam chart structures."""
import argparse
import base64
from html import escape
from io import BytesIO, StringIO
import json
import math
import re

from .article_figures import store_asset
from .errors import ValidationError
from .util import bytes_sha256, file_sha256, load_json, object_sha256
from .writing_materials import COURSE

# Physical originals verified in the course question directory. Only the structure is reused.
PROTOTYPES = {
    "EII-2023-B": ("英语二 2023 · 单指标时间折线", ("line",)),
    "EII-2022-B": ("英语二 2022 · 两组跨期柱状图", ("grouped",)),
    "EI-2025-B": ("英语一 2025 · 多年份多指标表格", ("table",)),
    "EII-2020-B": ("英语二 2020 · 构成占比饼图", ("pie",)),
    "EI-2026-B": ("英语一 2026 · 构成占比饼图与分类柱状图", ("pie","bar")),
}
PURPOSES = {"sentence":"词句练习","p1":"首段 · 描述图表","p2":"第二段 · 解释或论证","p3":"第三段 · 结论或建议",
            "essay":"整篇 · 图表作文"}


def require(ok, detail):
    if not ok:
        raise ValidationError(detail)


def label(value):
    return isinstance(value,str) and bool(value.strip()) and len(value)<=100


def validate(panel, kind):
    require(isinstance(panel,dict) and {"title","unit","labels","series"}<=panel.keys()
            and not panel.keys()-{"title","unit","labels","series","denominator"}, "图表需有标题、单位、分类和数据")
    labels,series=panel["labels"],panel["series"]
    require(label(panel["title"]) and label(panel["unit"]), "标题或单位无效")
    require(isinstance(labels,list) and 2<=len(labels)<=16 and all(label(x) for x in labels)
            and len(labels)==len(set(labels)), "横轴或分类标签有误")
    require(isinstance(series,list) and 1<=len(series)<=6, "数据系列有误")
    for row in series:
        require(isinstance(row,dict) and set(row)=={"name","values"} and label(row["name"])
                and isinstance(row["values"],list) and len(row["values"])==len(labels), "标签与数据数目不符")
        require(all(type(v) in (int,float) and math.isfinite(v) and v>=0 for v in row["values"]), "数据须为非负有限值")
    require(len({r["name"] for r in series})==len(series),"系列名称重复")
    if kind in ("line","table","grouped"):
        require(all(re.fullmatch(r"\d{4}年?",v) for v in labels),"原型为年份序列")
        years=[int(v[:4]) for v in labels]
        require(all(a<b for a,b in zip(years,years[1:])),"年份须递增")
    if kind in ("line","pie","bar"):
        require(len(series)==1,"该真题原型使用单系列")
    if kind=="grouped":
        require(len(series)==2,"分组柱状原型需两个比较对象")
    if kind=="table":
        require(len(series)>=2,"此表格原型需多个指标")
    if "%" in panel["unit"] or "％" in panel["unit"] or "百分" in panel["unit"] or kind=="pie":
        require(label(panel.get("denominator")), "占比数据需说明分母")
        require(all(v<=100 for r in series for v in r["values"]), "占比须在0至100之间")
    if kind=="pie":
        require(panel["unit"] in ("%","％","百分比") and math.isclose(sum(series[0]["values"]),100,abs_tol=.05),
                "饼图应为同一总体的互斥类别，占比合计100%")


def history(root,key):
    pattern = "SYN-WRITING-*" if key.startswith("SYN-") else "WRITING-*"
    seen={}
    for path in (root/"writing").glob(pattern+"/revisions/*.json"):
        state=load_json(path)
        chart=state.get("training_chart")
        if chart and (chart["id"] not in seen or state["issued_at"]<seen[chart["id"]]["at"]):
            seen[chart["id"]]={"at":state["issued_at"],"id":chart["id"],"theme":chart["theme"],
                               "prototype":chart["prototype"],"values_id":chart["values_id"]}
    return sorted(seen.values(),key=lambda r:r["at"],reverse=True)


def original(repo, prototype):
    require(prototype in PROTOTYPES,"请选择已核真题图式")
    desc, kinds = PROTOTYPES[prototype]
    expected = load_json(repo / COURSE / "chart-prototype-hashes.json").get(prototype)
    require(isinstance(expected, str) and re.fullmatch(r"[a-f0-9]{64}", expected), "图式缺少已核验的原件指纹")
    catalogue=json.loads((repo/COURSE/"questions.json").read_text())
    row=next((q for q in catalogue if q["id"]==prototype),None)
    require(row and file_sha256(repo/COURSE/row["image"])==expected,"真题图式来源版本已变化")
    return desc,kinds


def table_html(p):
    head=["年份",*[r["name"] for r in p["series"]]]
    tr="<tr>"+"".join("<th>"+escape(v)+"</th>" for v in head)+"</tr>"
    for i,name in enumerate(p["labels"]):
        cells=[name,*[format(r["values"][i],"g") for r in p["series"]]]
        tr+="<tr>"+"".join("<td>"+escape(v)+"</td>" for v in cells)+"</tr>"
    return "<table>"+tr+"</table>"


def graphic(p,kind):
    from matplotlib import rc_context
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_svg import FigureCanvasSVG
    from matplotlib.ticker import MaxNLocator
    with rc_context({"font.family":["Hiragino Sans GB","Arial Unicode MS","DejaVu Sans"],
                     "svg.fonttype":"none","svg.hashsalt":"exam-chart","text.parse_math":False}):
        fig=Figure(figsize=(7.4,3.7),layout="constrained")
        ax=fig.subplots()
        series=p["series"]; names=p["labels"]
        if kind=="pie":
            ax.pie(series[0]["values"],labels=names,autopct=lambda v:f"{v:g}%",startangle=90,
                   colors=["#497d93","#9c6d44","#759386","#ba9492","#96a6c7","#bea864"])
        else:
            x=[int(v[:4]) for v in names] if kind=="line" else list(range(len(names)))
            for j,row in enumerate(series):
                color=["#286d84","#a26433"][j%2]; vals=row["values"]
                if kind=="line":
                    ax.plot(x,vals,marker="o",color=color)
                    for xv,v in zip(x,vals):
                        ax.annotate(f"{v:g}",(xv,v),xytext=(0,6),textcoords="offset points",ha="center",fontsize=9)
                else:
                    width=.72/len(series)
                    bars=ax.bar([v+(j-(len(series)-1)/2)*width for v in x],vals,width=width,color=color,label=row["name"])
                    ax.bar_label(bars,padding=3,fontsize=10,fmt="%g")
            ax.set_xticks(x,names,rotation=25 if len(names)>7 or max(map(len,names))>8 else 0)
            ax.set_ylabel(p["unit"]); ax.yaxis.set_major_locator(MaxNLocator(nbins=5))
            ax.set_ylim(0,max(1,max(max(s["values"]) for s in series)*1.25))
            ax.spines[["top","right"]].set_visible(False);ax.grid(axis="y",alpha=.2);ax.set_axisbelow(True)
            if len(series)>1:
                ax.legend(loc="upper center",bbox_to_anchor=(.5,1.17),ncol=len(series),frameon=False)
        buf=StringIO();FigureCanvasSVG(fig).print_svg(buf,metadata={"Date":None})
        svg=buf.getvalue()
        return svg[svg.index("<svg"):]


def picture_asset(root, raw, mime, label):
    page = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><style>'
            'body{margin:4px;font:15px system-ui}img{display:block;width:100%;height:auto}</style>'
            '<body><img alt="' + escape(label, quote=True) + '" src="data:' + mime + ';base64,' +
            base64.b64encode(raw).decode() + '"><small>' + escape(label) + '</small>'
            '<script>new ResizeObserver(()=>parent.postMessage({type:"english-figure-height",'
            'height:Math.ceil(document.body.getBoundingClientRect().height)+20},"*")).observe(document.body)</script></body></html>')
    return store_asset(root / "figures", page.encode())


def source_figure(repo, root, source_id, purpose):
    from .writing_themes import FORECASTS
    materials = load_json(repo / FORECASTS)
    crop = None
    if source_id in materials["exam_models"]:
        record = materials["exam_models"][source_id]
        label = "真题原图 · " + source_id + " · " + record["form"]
    elif source_id.startswith("case:"):
        record = materials["cases"].get(source_id[5:])
        require(record and record.get("image"), "此案例的原件见图源目录所列来源页")
        label = "现场照片 · " + record["credit"]
    else:
        prediction = next((p for p in materials["predictions"] if p["id"] == source_id), None)
        require(prediction and prediction.get("illustration_crop"), "该预测截图没有完整可单独出题的配图，请选真实图源")
        crop = prediction["illustration_crop"]
        record = materials["images"][prediction["image_number"] - 1]
        label = "预测资料配图 · 截图 " + str(record["number"])
    path = repo / COURSE / record["image"]
    require(file_sha256(path) == record["sha256"], "作文图源与登记的原图版本不符")
    if crop:
        from PIL import Image
        with Image.open(path) as im:
            buffer = BytesIO()
            im.crop(tuple(crop)).convert("RGB").save(buffer, "JPEG", quality=90)
            raw = buffer.getvalue()
        mime = "image/jpeg"
    else:
        raw = path.read_bytes()
        mime = "image/png" if path.suffix == ".png" else "image/jpeg"
    sha = record["sha256"]
    return {"source_id":source_id, "purpose":purpose, "id":object_sha256([source_id, sha, crop]),
            "prototype":source_id, "values_id":sha, "theme":label, "source_label":label, "source_sha256":sha,
            "figure":picture_asset(root, raw, mime, label)}


def practice_picture(repo, root, request):
    from PIL import Image
    from .writing_themes import FORECASTS

    require(set(request) == {"prototype", "theme", "purpose", "image_png"}
            and label(request["theme"]) and isinstance(request["prototype"], str), "原创图画须给出原型和主题")
    prototype = request["prototype"]
    record = load_json(repo / FORECASTS)["exam_models"].get(prototype)
    require(record and "图画" in record["form"] and file_sha256(repo / COURSE / record["image"]) == record["sha256"],
            "请选择已核真题图画原型")
    encoded = request["image_png"]
    require(isinstance(encoded, str) and 0 < len(encoded) <= 8_000_000, "原创图画须为可读取的 PNG")
    try:
        raw = base64.b64decode(encoded, validate=True)
        with Image.open(BytesIO(raw)) as picture:
            require(picture.format == "PNG" and picture.width * picture.height <= 16_777_216,
                    "原创图画须使用合适尺寸的 PNG")
            picture.verify()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ValidationError("原创图画须为可读取的 PNG") from exc
    digest = bytes_sha256(raw)
    caption = f"原创仿题图 · {request['theme']} · 图式参照 {prototype}"
    return {"purpose":request["purpose"], "id":object_sha256([prototype, request["theme"], digest]),
            "prototype":prototype, "values_id":digest, "theme":request["theme"], "source_label":caption,
            "source_sha256":record["sha256"], "figure":picture_asset(root, raw, "image/png", caption)}


def prepare(repo,root,key,request,current):
    require(isinstance(request,dict) and request.get("purpose") in PURPOSES,"请选择词句、分段或整篇练习")
    if "reuse" in request:
        require(set(request)=={"reuse","purpose"} and current and current["id"]==request["reuse"],"续写须绑定当前原图")
        return {**current,"purpose":request["purpose"]}
    if set(request) == {"source_id", "purpose"} and isinstance(request["source_id"], str):
        return source_figure(repo, root, request["source_id"], request["purpose"])
    if "image_png" in request:
        return practice_picture(repo, root, request)
    require(set(request)=={"prototype","theme","purpose","panels"} and label(request["theme"]), "新图需给出真题图式、新主题和面板数据")
    desc,kinds=original(repo,request["prototype"]); panels=request["panels"]
    require(isinstance(panels,list) and len(kinds)==len(panels),"面板数须符合来源图式")
    for p,kind in zip(panels,kinds):
        validate(p,kind)
    values_id=object_sha256([[[float(v) for v in s["values"]] for s in p["series"]] for p in panels])
    past=history(root,key)
    require(not past or past[0]["theme"].strip()!=request["theme"].strip(),"新题请更换上次练习的具体主题")
    require(not any(r["values_id"]==values_id for r in past),"新图的数据已经用过；同图续写请用 reuse")
    parts=['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><style>body{margin:8px;font:16px system-ui;color:#182b34}h3{font-size:20px;margin:8px 0}p{margin:6px 0}svg{width:100%;height:auto;display:block}table{border-collapse:collapse;width:100%}th,td{padding:.65em;border:1px solid #aaa;text-align:center}small{color:#52606a}</style><body>']
    for p,kind in zip(panels,kinds):
        parts.append("<h3>"+escape(p["title"])+"</h3><p>单位　"+escape(p["unit"])+"</p>")
        parts.append(table_html(p) if kind=="table" else graphic(p,kind))
        if p.get("denominator"):
            parts.append("<p>分母　"+escape(p["denominator"])+"</p>")
    parts.append("<small>自拟练习数据 · 图式参照"+escape(desc)+"</small>")
    parts.append('<script>new ResizeObserver(()=>parent.postMessage({type:"english-figure-height",height:Math.ceil(document.body.getBoundingClientRect().height)+20},"*")).observe(document.body)</script></body></html>')
    asset=store_asset(root/"figures","".join(parts).encode())
    return {**request,"id":object_sha256([request["prototype"],request["theme"],panels]),
            "values_id":values_id,"figure":asset,"prototype_label":desc}

def chart_card(chart):
    return {"id":"training-chart","title":PURPOSES[chart["purpose"]],"body":chart.get("source_label") or "自拟练习图 · "+chart["theme"],
            "figure":chart["figure"]}


def main(repo,root,key,argv):
    p=argparse.ArgumentParser()
    p.add_argument("command",choices=["forms","history"])
    command=p.parse_args(argv).command
    if command=="forms":
        return {qid:original(repo,qid)[0] for qid in PROTOTYPES}
    return history(root,key)
