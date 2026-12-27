"""Render coach-authored, original practice data in verified exam chart structures."""
import argparse
import base64
from datetime import date, datetime, timezone
from html import escape
from io import BytesIO, StringIO
import json
import math
import re

from .article_figures import store_asset
from .errors import ValidationError
from .util import bytes_sha256, file_sha256, load_json, object_sha256, text_sha256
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


def _period(panel):
    # Keep dates already printed in the title. Never substitute the day the graphic was rendered.
    value = panel.get("date")
    if "date" not in panel:
        match = re.search(r"(?<!\d)(\d{4}年(?:\d{1,2}月(?:\d{1,2}日)?)?|\d{4}-\d{2}-\d{2})(?!\d)", panel["title"])
        value = match[1] if match else None
    require(label(value), "静态图须注明数据日期")
    value = value.strip()
    match = re.fullmatch(r"(\d{4})(?:年(?:(\d{1,2})月(?:(\d{1,2})日)?)?|-(\d\d)(?:-(\d\d))?)?", value)
    require(match, "无效的图表日期")
    try:
        date(int(match[1]), int(match[2] or match[4] or 1), int(match[3] or match[5] or 1))
    except ValueError as exc:
        raise ValidationError("无效的图表日期") from exc
    return value


def validate(panel, kind):
    require(isinstance(panel,dict) and {"title","unit","labels","series"}<=panel.keys()
            and not panel.keys()-{"title","unit","labels","series","denominator","date"}, "图表需有标题、单位、分类和数据")
    labels,series=panel["labels"],panel["series"]
    require(label(panel["title"]) and label(panel["unit"]), "标题或单位无效")
    if kind in ("pie", "bar") or "date" in panel:
        _period(panel)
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
        require(years[0] > 0 and all(a<b for a,b in zip(years,years[1:])),"年份须递增")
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


SINGLE = ("single_static", "single_dynamic")
DOUBLE = ("double_static_static", "double_dynamic_static", "double_dynamic_dynamic")


def _chart_type(prototype, record):
    if not isinstance(record, dict):
        return None
    if record.get("chart_type") in SINGLE + DOUBLE:
        return record["chart_type"]
    form = record.get("form")
    form = re.sub(r"[态与和、，+＋\s]", "", form if isinstance(form, str) else "")
    for marker, kind in zip(("静静", "动静", "静动", "动动"), (DOUBLE[0], DOUBLE[1], DOUBLE[1], DOUBLE[2])):
        if marker in form:
            return kind
    if prototype in PROTOTYPES:
        kinds = PROTOTYPES[prototype][1]
        dynamic = sum(k in {"line", "table", "grouped"} for k in kinds)
        return (SINGLE if len(kinds) == 1 else DOUBLE)[dynamic]
    return None


def _instant(stamp):
    # Native messages can carry a local offset while workspace submissions use UTC.
    try:
        instant = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return instant.astimezone(timezone.utc) if instant.tzinfo else None


def _practice(state):
    micro = state.get("micro") or {}
    guided = micro.get("guided") or {}
    for draft in reversed(micro.get("drafts", [])):
        if draft.get("conditions", {}).get("production_origin") not in {"human_initial", "human_revision"}:
            continue
        text = draft.get("text")
        submitted = _instant(draft.get("at"))
        if not (isinstance(text, str) and text.strip() and text_sha256(text) == draft.get("sha256")
                and draft.get("id") and submitted):
            continue
        if "questions" in guided:
            matches = [q for q in guided["questions"] if q.get("id") == draft.get("question_id")]
            delivered = _instant(matches[0].get("delivered_at")) if len(matches) == 1 else None
            if not delivered or submitted < delivered:
                continue
        medium = draft.get("medium")
        if medium in {"copied", "mixed"} or (medium in {"ocr", "handwritten", "unknown"}
                                               and draft.get("verification") != "checked_original"):
            continue
        review = next((r for r in reversed(micro.get("reviews", [])) if r.get("draft_id") == draft["id"]), {})
        ready = guided.get("status") == "ready_for_next" and review.get("target_result") == "met"
        # Older review records only carry the draft ID. Respect every binding on native decisions.
        if "lesson_decision" in review:
            decision = review["lesson_decision"]
            binding = decision.get("binding") or {}
            ready = (ready and decision.get("action") == "advance" and decision.get("response_result") == "met"
                     and binding.get("attempt_id") == state.get("attempt_id")
                     and binding.get("question_id") == draft.get("question_id")
                     and binding.get("response_id") == draft["id"] and binding.get("response_sha256") == draft["sha256"])
        return draft["at"], ready
    return None, False


def history(root,key):
    pattern = "SYN-WRITING-*" if key.startswith("SYN-") else "WRITING-*"
    seen={}
    for path in (root/"writing").glob(pattern+"/revisions/*.json"):
        state=load_json(path)
        chart=state.get("training_chart")
        if not chart:
            continue
        row = seen.setdefault(chart["id"], dict(at=state["issued_at"], id=chart["id"], theme=chart["theme"],
                              prototype=chart["prototype"], values_id=chart["values_id"],
                              chart_type=_chart_type(chart["prototype"], chart), practiced=False,
                              practiced_at=None, completed=False))
        row["at"] = min(row["at"], state["issued_at"])
        stamp, complete = _practice(state)
        if stamp and (not row["practiced_at"] or _instant(stamp) > _instant(row["practiced_at"])):
            row.update(practiced=True, practiced_at=stamp, completed=complete)
        elif stamp and _instant(stamp) == _instant(row["practiced_at"]) and complete:
            row["completed"] = True
    return sorted(seen.values(),key=lambda r:r["at"],reverse=True)


def next_chart(rows):
    """The recommendation concerns a form, never an automatic switch to another question."""
    practiced = sorted((r for r in rows if r["practiced"] and r["chart_type"] in SINGLE + DOUBLE),
                       key=lambda r:_instant(r["practiced_at"]), reverse=True)
    if practiced and not practiced[0]["completed"]:
        return dict(action="continue", chart_id=practiced[0]["id"], chart_type=practiced[0]["chart_type"])
    cycle = DOUBLE if practiced and practiced[0]["chart_type"] in SINGLE else SINGLE
    last = next((r["chart_type"] for r in practiced if r["chart_type"] in cycle), None)
    kind = cycle[(cycle.index(last)+1) % len(cycle)] if last else cycle[0]
    return dict(action="next", chart_type=kind)


def _has_source_fields(record):
    return isinstance(record, dict) and all(isinstance(record.get(k), str) and record[k].strip()
                                            for k in ("image", "form", "sha256"))


def _recommend(repo, rows):
    from .writing_themes import FORECASTS
    step = next_chart(rows)
    if step["action"] == "continue":
        return step
    used = {r["values_id"] for r in rows if r["practiced"]}
    candidates = []
    for ident, record in load_json(repo / FORECASTS)["exam_models"].items():
        if (not _has_source_fields(record) or _chart_type(ident, record) != step["chart_type"]
                or record["sha256"] in used):
            continue
        try:
            question = _exam_model(repo, ident, record, daily=True)
        except (ValidationError, OSError):
            continue  # Never substitute an unchecked or older original for an unavailable form.
        candidates.append((question["year"], ident))
    return {**step, "candidates":[ident for _, ident in sorted(candidates, reverse=True)]}


def _exam_model(repo, ident, record, *, daily=False):
    require(isinstance(record, dict) and isinstance(ident, str), "真题图源记录无效")
    match = re.fullmatch(r"E(I|II)-([0-9]{4})-B", ident)
    require(match and int(match[2]) > 0 and (not daily or 2020 <= int(match[2]) <= 2026), "无效的真题卷别或日常练习年份")
    catalogue = json.loads((repo/COURSE/"questions.json").read_text(encoding="utf-8"))
    require(isinstance(catalogue, list), "真题目录格式无效")
    rows = [q for q in catalogue if isinstance(q, dict) and q.get("id") == ident]
    require(len(rows) == 1, "真题目录须唯一定位本题")
    row = rows[0]
    page = row.get("source_pdf_page")
    require(row.get("exam") == match[1] and type(row.get("year")) is int and row["year"] == int(match[2])
            and row.get("part") == "B" and isinstance(row.get("image"), str) and row["image"].strip()
            and type(page) is int and page > 0, "题目目录的卷别、题号或物理页码有误")
    require(all(type(record[k]) is type(row[k]) and record[k] == row[k]
                for k in ("id", "exam", "year", "part", "image", "source_pdf_page") if k in record)
            and type(record.get("pdf_page", page)) is int and record.get("pdf_page", page) == page,
            "图源与同题原图、卷别或页码不符")
    original = (repo / COURSE / row["image"]).resolve()
    digest = record.get("sha256")
    require(original.is_relative_to((repo / COURSE / "questions").resolve()) and original.is_file()
            and file_sha256(original) == digest == row.get("image_sha256", digest), "真题图式来源版本已变化")
    return row


def original(repo, prototype):
    require(prototype in PROTOTYPES,"请选择已核真题图式")
    desc, kinds = PROTOTYPES[prototype]
    expected = load_json(repo / COURSE / "chart-prototype-hashes.json").get(prototype)
    require(isinstance(expected, str) and re.fullmatch(r"[a-f0-9]{64}", expected), "图式缺少已核验的原件指纹")
    from .writing_themes import FORECASTS
    catalog = repo / FORECASTS
    record = load_json(catalog)["exam_models"].get(prototype) if catalog.is_file() else {"sha256":expected}
    require(isinstance(record, dict) and record.get("sha256") == expected, "真题原图与已核图式版本不符")
    _exam_model(repo, prototype, record, daily=True)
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


def _illustration_bytes(path, crop):
    from PIL import Image
    with Image.open(path) as im:
        require(isinstance(crop, list) and len(crop) == 4 and all(type(n) is int for n in crop)
                and 0 <= crop[0] < crop[2] <= im.width and 0 <= crop[1] < crop[3] <= im.height,
                "配图裁片超出原图")
        buffer = BytesIO()
        im.crop(tuple(crop)).convert("RGB").save(buffer, "JPEG", quality=90)
        return buffer.getvalue()


def source_figure(repo, root, source_id, purpose):
    from .writing_themes import FORECASTS
    materials = load_json(repo / FORECASTS)
    crop = None
    provenance = {}
    if source_id in materials["exam_models"]:
        record = materials["exam_models"][source_id]
        question = _exam_model(repo, source_id, record)
        require(_has_source_fields(record), "真题图源缺少原图或图式")
        provenance.update(source_pdf_page=question["source_pdf_page"], chart_type=_chart_type(source_id, record))
        label = "真题原图 · " + source_id + " · " + record["form"]
    elif source_id.startswith("case:"):
        record = materials["cases"].get(source_id[5:])
        require(record and record.get("image"), "此案例的原件见图源目录所列来源页")
        label = "现场照片 · " + record["credit"]
    else:
        from .writing_themes import image_by_number
        matches = [p for p in materials["predictions"] if isinstance(p, dict) and p.get("id") == source_id]
        require(len(matches) == 1 and matches[0].get("illustration_crop"), "该预测截图没有唯一可单独出题的配图")
        prediction = matches[0]
        crop = prediction["illustration_crop"]
        number = prediction.get("image_number")
        record = image_by_number(materials.get("images"), number)
        require(record and record.get("image") and record.get("sha256"), "预测配图未能唯一定位原图")
        label = "预测资料配图 · 截图 " + str(number)
    path = repo / COURSE / record["image"]
    require(file_sha256(path) == record["sha256"], "作文图源与登记的原图版本不符")
    if crop:
        raw = _illustration_bytes(path, crop)
        mime = "image/jpeg"
    else:
        raw = path.read_bytes()
        mime = "image/png" if path.suffix == ".png" else "image/jpeg"
    sha = record["sha256"]
    return {**provenance, "source_id":source_id, "purpose":purpose, "id":object_sha256([source_id, sha, crop]),
            "prototype":source_id, "values_id":sha, "theme":label, "source_label":label, "source_sha256":sha,
            "figure":picture_asset(root, raw, mime, label)}


def practice_picture(repo, root, request):
    from .writing_themes import FORECASTS

    require(set(request) == {"prototype", "theme", "purpose", "image_png"}
            and label(request["theme"]) and isinstance(request["prototype"], str), "原创图画须给出原型和主题")
    prototype = request["prototype"]
    record = load_json(repo / FORECASTS)["exam_models"].get(prototype)
    require(isinstance(record, dict) and isinstance(record.get("form"), str) and "图画" in record["form"], "请选择已核真题图画原型")
    _exam_model(repo, prototype, record, daily=True)
    encoded = request["image_png"]
    require(isinstance(encoded, str) and 0 < len(encoded) <= 8_000_000, "原创图画须为可读取的 PNG")
    from PIL import Image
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


def _lesson_binding(repo, target):
    from . import writing_forecast
    from .writing_themes import FORECASTS
    if target is None:
        return {}
    items = target.get("theme_items") or []
    prediction = target.get("prediction_id")
    require(items and label(prediction), "仿题须绑定本轮已核讲义词条和预测方向")
    fields = ("id", "span", "source_sha256", "printed_form")
    require(all(all(isinstance(i.get(k), str) and i[k].strip() for k in fields) for i in items),
            "讲义词条缺少原版绑定")
    forecast = writing_forecast.load(repo)
    direction = (forecast or {}).get("directions", {}).get(prediction)
    if not direction:
        direction = next((r for r in load_json(repo / FORECASTS)["predictions"] if r["id"] == prediction), None)
    require(direction and label(direction.get("title")), "预测方向无法回查")
    return dict(theme_item_ids=[i["id"] for i in items], prediction_id=prediction,
                prediction_title=direction["title"], lesson_sha256=_term_hash(items, prediction))


def _term_hash(items, prediction):
    # Bound forms stay on the tutor side. Only stable item IDs reach the chart card.
    fields = ("id","span","source_sha256","printed_form","pdf_page")
    return object_sha256([prediction, [[i.get(k) for k in fields] for i in items]])


def _binding_hash(chart):
    return object_sha256([chart[k] for k in ("id", "prototype", "figure", "lesson_sha256", "prediction_id",
                                            "prediction_title", "theme_item_ids")])


def _with_lesson(chart, binding):
    if binding:
        chart.update(binding)
        chart["binding_sha256"] = _binding_hash(chart)
    return chart


def prepare(repo,root,key,request,current, *, reading_target=None):
    require(isinstance(request,dict) and request.get("purpose") in PURPOSES,"请选择词句、分段或整篇练习")
    if "reuse" in request:
        require(set(request)=={"reuse","purpose"} and current and current["id"]==request["reuse"],"续写须绑定当前原图")
        if "binding_sha256" in current:
            require(_binding_hash(current) == current["binding_sha256"], "原题图或讲义绑定已变化")
            path = root / "figures" / (current["figure"] + ".html")
            require(path.is_file() and file_sha256(path) == current["figure"], "续写原图版本有误")
            if reading_target is not None:
                signature = _term_hash(reading_target.get("theme_items", []), reading_target.get("prediction_id"))
                require(signature == current["lesson_sha256"], "沿用原题时须保留原讲义词项与预测方向")
        return {**current,"purpose":request["purpose"]}
    if set(request) == {"source_id", "purpose"} and isinstance(request["source_id"], str):
        target = reading_target or {}
        binding = _lesson_binding(repo, target) if target.get("theme_items") and target.get("prediction_id") else {}
        return _with_lesson(source_figure(repo, root, request["source_id"], request["purpose"]), binding)
    binding = _lesson_binding(repo, reading_target)
    if "image_png" in request:
        return _with_lesson(practice_picture(repo, root, request), binding)
    require(set(request)=={"prototype","theme","purpose","panels"} and label(request["theme"]), "新图需给出真题图式、新主题和面板数据")
    desc,kinds=original(repo,request["prototype"]); panels=request["panels"]
    require(isinstance(panels,list) and len(kinds)==len(panels),"面板数须符合来源图式")
    for p,kind in zip(panels,kinds):
        validate(p,kind)
    values_id=object_sha256([[[float(v) for v in s["values"]] for s in p["series"]] for p in panels])
    past=history(root,key)
    practiced = [r for r in past if r["practiced"]]
    last = max(practiced, key=lambda r:_instant(r["practiced_at"]), default=None)
    require(not last or last["theme"].strip()!=request["theme"].strip(),"新题请更换上次练习的具体主题")
    require(not any(r["values_id"]==values_id for r in past),"新图的数据已经用过；同图续写请用 reuse")
    parts=['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><style>body{margin:8px;font:16px system-ui;color:#182b34}h3{font-size:20px;margin:8px 0}p{margin:6px 0}svg{width:100%;height:auto;display:block}table{border-collapse:collapse;width:100%}th,td{padding:.65em;border:1px solid #aaa;text-align:center}small{color:#52606a}</style><body>']
    for p,kind in zip(panels,kinds):
        parts.append("<h3>"+escape(p["title"])+"</h3><p>单位　"+escape(p["unit"])+"</p>")
        if p.get("date") and p["date"] not in p["title"]:
            parts.append("<p>数据日期　"+escape(_period(p))+"</p>")
        parts.append(table_html(p) if kind=="table" else graphic(p,kind))
        if p.get("denominator"):
            parts.append("<p>分母　"+escape(p["denominator"])+"</p>")
    parts.append("<small>自拟练习数据 · 图式参照"+escape(desc)+"</small>")
    parts.append('<script>new ResizeObserver(()=>parent.postMessage({type:"english-figure-height",height:Math.ceil(document.body.getBoundingClientRect().height)+20},"*")).observe(document.body)</script></body></html>')
    asset=store_asset(root/"figures","".join(parts).encode())
    return _with_lesson({**request,"id":object_sha256([request["prototype"],request["theme"],panels]),
                         "values_id":values_id,"figure":asset,"prototype_label":desc}, binding)

def chart_card(chart):
    body = chart.get("source_label") or "自拟练习图 · "+chart["theme"]
    if chart.get("binding_sha256"):
        require(_binding_hash(chart) == chart["binding_sha256"], "课页图题与原绑定不符")
    if chart.get("binding_sha256") and not chart.get("source_id"):
        body += ("\n讲义目标 " + "、".join(chart["theme_item_ids"]) + " · 预测方向 " + chart["prediction_id"]
                 + " " + chart["prediction_title"] + " · 真题原型 " + chart["prototype"])
    return {"id":"training-chart","title":PURPOSES[chart["purpose"]],"body":body,
            "figure":chart["figure"]}


def main(repo,root,key,argv):
    p=argparse.ArgumentParser()
    p.add_argument("command",choices=["forms","history","next"])
    command=p.parse_args(argv).command
    if command=="forms":
        return {qid:original(repo,qid)[0] for qid in PROTOTYPES}
    if command=="next":
        return _recommend(repo, history(root,key))
    return history(root,key)
