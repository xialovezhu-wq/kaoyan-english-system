"""Build both review documents from one native, already released lesson snapshot."""

from html import escape
import json
import re

from english_pipeline import writing_card_evidence, writing_common
from english_pipeline.article_figures import SENTENCE_PAYLOAD
from english_pipeline.errors import ValidationError
from english_pipeline.util import bytes_sha256, canonical_bytes, object_sha256


SCOPE = ("entity_key", "source_version", "attempt_id", "access_epoch", "revision", "content_hash",
         "presentation_profile", "lesson_id", "stage")
LABELS = {"first": "First draft", "rewrite": "Rewrite", "handout": "Handout",
          "practice": "Practice material", "lesson": "Lesson notes"}
MARK = re.compile(r"(?:rewrite-)?reason-[0-9a-z-]+")
ROOT = re.compile(r'<script type="application/json" id="(sentence-[0-9a-f]{12})-data">')


def require(ok, reason):
    if not ok:
        raise ValidationError(reason)


def text(value):
    return isinstance(value, str) and bool(value.strip())


def note_cards(projection):
    return [c for c in projection["cards"] if c["id"] != "training-chart" and
            (c.get("figure") or c.get("original_text") or c.get("corrections") or
             c["id"] == "current-feedback" or c["id"].startswith("note-"))]


def diagram(card, read_figure, used_roots):
    figure = card.get("figure")
    if not figure:
        require(not card.get("original_text") and not card.get("kind") and
                all(writing_card_evidence.phrase_only(r) for r in card.get("corrections", [])),
                "A sentence review needs its released bilingual diagram")
        return None, ""
    raw = read_figure(figure)
    require(bytes_sha256(raw) == figure, "The released diagram has changed")
    fragment = raw.decode()
    roots, payloads = ROOT.findall(fragment), SENTENCE_PAYLOAD.findall(fragment)
    require(len(roots) == len(payloads) == 1, "Expected one native sentence diagram per card")
    root = roots[0]
    require(fragment.count(f'id="{root}"') == 1, "Missing or duplicate diagram root")
    if root in used_roots:
        fresh = "sentence-" + object_sha256([root, card["id"]])[:12]
        fragment = fragment.replace(root, fresh)
        root = fresh
    require(root not in used_roots, "Duplicate diagram identity")
    used_roots.add(root)
    model = json.loads(payloads[0])
    require(not model.get("translation_protected") and text(model.get("sentence")) and
            text(model.get("translation")) and model.get("nodes"), "Missing bilingual sentence")
    nodes = [{k: n.get(k) for k in ("id", "text", "translation", "role")} for n in model["nodes"]]
    ids = {n["id"] for n in nodes}
    require(len(ids) == len(nodes) and all(text(v) for n in nodes for v in n.values()) and
            not any(n.get("translation_protected") for n in model["nodes"]), "Missing bilingual word block")
    aligned = {key: quote for key, quote in model.get("aligned_text", {}).get("sentence", []) if key}
    cursor = 0
    for node in nodes:
        chunk = aligned.get(node["id"], node["text"])
        position = model["sentence"].find(chunk, cursor)
        require(position >= 0, "A word block is outside this sentence or out of order")
        cursor = position + len(chunk)
    edges = [{k: e.get(k) for k in ("from", "to", "kind", "label")} for e in model["edges"]]
    require((len(nodes) == 1 or edges) and all(e["from"] in ids and e["to"] in ids and
            e["from"] != e["to"] and text(e["kind"]) and text(e["label"]) for e in edges),
            "Missing sentence relationships")
    return dict(root=root, sentence=model["sentence"], translation=model["translation"],
                nodes=nodes, edges=edges), fragment


def evidence_lines(item):
    """Render only the public excerpts and counts that the native projection released."""
    lines = []
    def counts(value):
        if value is None:
            return "unverified"
        require(all(type(value.get(k)) is int and value[k] >= 0 for k in ("hits", "texts")),
                "Invalid Reading A counts")
        hits, texts = value["hits"], value["texts"]
        return f'{hits} {"hit" if hits == 1 else "hits"} in {texts} {"text" if texts == 1 else "texts"}'

    def emit(entry, prefix=""):
        if entry.get("status") in ("not_applicable", "unavailable"):
            require(all(entry.get(k) is None for k in ("exact", "with_word_forms", "source")),
                    "Missing evidence cannot assert corpus counts or an example")
            if entry["status"] == "not_applicable":
                return
        require(text(entry.get("form")) and text(entry.get("scope")), "Missing Reading A evidence scope")
        line = f'{prefix}{entry["form"]} · {entry["scope"]} · Exact form {counts(entry.get("exact"))}'
        if entry.get("with_word_forms") is not None:
            line += " · Including inflections " + counts(entry["with_word_forms"])
        lines.append(line)
        if src := entry.get("source"):
            lines.append(f'{src["year"]} · Text {src["text_number"]} · ¶{src["paragraph_number"]} · {src["quote"]}')
        if entry.get("core"):
            emit(entry["core"], "Core phrase · ")

    entries = item.get("reading_evidence") or []
    for entry in entries if isinstance(entries, list) else [entries]:
        emit(entry)
    if e := item.get("reading_example"):
        lines.extend([f'{e["reference_id"]} · {e["paragraph_id"]} · {e["quote"]}',
                      f'{e["meaning_zh"]} · {e["writing_offset"]} → {e["writing_quote"]}'])
    if t := item.get("template"):
        lines.extend([f'Template {t["version"]} · {t["part"]}/{t["total"]}',
                      f'Use when · {t["applies_when"]}', f'Avoid when · {t["avoid_when"]}'])
    return lines


def with_evidence(item):
    lines = evidence_lines(item)
    if lines:
        item["evidence_lines"] = lines
    return item


def corrections(card, source, draft_id, start, attempt, seen):
    result = []
    for row in card.get("corrections", []):
        offset = row.get("offset")
        require(all(text(row.get(k)) for k in ("original", "replacement", "reason")), "Invalid correction")
        if source is None:
            require(writing_card_evidence.phrase_only(row) and not row.get("reading_example")
                    and row.get("id"), "An unanchored phrase cannot assert a draft position")
        else:
            require(type(offset) is int and offset >= 0 and source.startswith(row["original"], offset),
                    "Correction does not match the released sentence")
        if proof := row.get("reading_evidence"):
            require(proof.get("form") == writing_common._continuous_form(row["replacement"]),
                    "The reading evidence belongs to another replacement")
        if example := row.get("reading_example"):
            require(example.get("writing_quote") == row["original"] and
                    type(example.get("writing_offset")) is int and example["writing_offset"] == start + offset,
                    "The Reading A example points to a different draft span")
        ident = row.get("id")
        if ident is None:
            prefix = "rewrite-" if draft_id == "rewrite" else ""
            ident = prefix + "reason-" + object_sha256([attempt, draft_id, start, source, offset, row["original"]])[:16]
        require(isinstance(ident, str) and MARK.fullmatch(ident) and ident not in seen,
                "Ambiguous correction identity")
        seen.add(ident)
        fields = ("label", "offset", "original", "replacement", "reason", "reading_evidence", "reading_example")
        result.append(with_evidence({"id": ident, **{k: row[k] for k in fields if k in row}}))
    if source is not None:
        result.sort(key=lambda x: x["offset"])
        require(all(a["offset"] + len(a["original"]) <= b["offset"] for a, b in zip(result, result[1:])),
                "Overlapping correction spans")
    return result


def chart_fragment(chart, read_figure):
    if not chart:
        return ""
    raw = read_figure(chart["figure"])
    require(bytes_sha256(raw) == chart["figure"], "The chart asset has changed")
    body = re.search(r"<body[^>]*>(.*?)</body>", raw.decode(), re.S | re.I)
    require(body and not SENTENCE_PAYLOAD.search(raw.decode()), "The chart belongs to a different view")
    # Keep the published visual, without the native iframe's sizing script.
    visual = re.sub(r"<script\b[^>]*>.*?</script>", "", body.group(1), flags=re.I | re.S)
    require(re.search(r"<(?:svg|table|img)\b", visual, re.I), "The released chart is unavailable")
    return (f'<figure id="training-chart" data-figure="{escape(chart["figure"])}">'
            f'<figcaption>{escape(chart["title"])} · {escape(chart["body"])}</figcaption>{visual}</figure>')


def released_review(projection, read_figure):
    """No text, correction or executable markup comes from a previous review document."""
    scope = {k: projection.get(k) for k in SCOPE}
    require(all(scope.values()) and scope["entity_key"] == projection.get("session_id") and
            scope["presentation_profile"] == "english_writing" and scope["stage"] in ("guided", "review"),
            "The writing review is outside the current lesson")
    drafts = {}
    for d in projection.get("review_drafts", []):
        ident = d["id"]
        require(ident in LABELS and ident != "lesson" and ident not in drafts and text(d.get("text")),
                "Invalid released draft")
        drafts[ident] = dict(id=ident, label=LABELS[ident], text=d["text"])
    native = bool(drafts)
    cards, fragments, ends, roots, marks = [], {}, {}, set(), set()
    for card in note_cards(projection):
        ident = card["id"]
        require(ident not in fragments and re.fullmatch(r"[a-z][a-z0-9-]{0,79}", ident) and
                text(card.get("title")) and text(card.get("body")), "Invalid review note")
        model, fragments[ident] = diagram(card, read_figure, roots)
        source = card.get("original_text")
        version, start = card.get("draft_id"), card.get("draft_offset")
        require(source is None or text(source), "A source sentence must not be blank")
        if not native and source:
            # Legacy originals are excerpts. Suggestions and templates are never treated as originals.
            require(version is None and start is None, "The declared draft is missing")
            version, start = f"excerpt-{len(drafts) + 1}", 0
            label = "Handout" if card.get("kind") == "handout" else "Submitted excerpt"
            drafts[version] = dict(id=version, label=f"{label} {len(drafts) + 1}", text=source)
        if source:
            if version is None and len(drafts) == 1:
                version = next(iter(drafts))
            require(version in drafts, "The reviewed sentence needs a draft version")
            if card.get("kind") == "handout" or version == "handout":
                require((not native or version == "handout") and card.get("kind", "handout") == "handout"
                        and not card.get("corrections"), "Handout and learner material cannot be interchanged")
            full = drafts[version]["text"]
            if start is None and full.count(source) == 1:
                start = full.index(source)
            require(type(start) is int and start >= ends.get(version, 0) and full.startswith(source, start),
                    "Sentence order or draft position changed")
            ends[version] = start + len(source)
        else:
            require(version is None and start is None and not card.get("diagram_source"),
                    "An example cannot claim a draft position")
        rows = corrections(card, source, version, start, scope["attempt_id"], marks)
        extra = {k: card[k] for k in ("kind", "original_text", "reading_evidence", "template") if k in card}
        if source:
            basis = writing_card_evidence.diagram_source(source, rows, model["sentence"])
            require(basis and card.get("diagram_source", basis) == basis,
                    "Diagram belongs to a different sentence or correction")
            extra["diagram_source"] = basis
        cards.append(with_evidence(dict(id=ident, title=card["title"], body=card["body"], draft_id=version,
                          draft_offset=start, figure=card.get("figure"), model=model, corrections=rows, **extra)))
    require(cards, "No released writing explanation")
    if not drafts:
        drafts["lesson"] = dict(id="lesson", label=LABELS["lesson"], text=cards[-1]["body"])
    vocabulary = projection.get("question_vocabulary")
    if vocabulary is not None:
        require(vocabulary["revision"] == object_sha256(vocabulary["items"]), "Changed question vocabulary")
    charts = [c for c in projection["cards"] if c["id"] == "training-chart"]
    require(len(charts) <= 1, "Ambiguous training chart")
    chart = charts[0] if charts else None
    fragments["training-chart"] = chart_fragment(chart, read_figure)
    materials = [{k: c[k] for k in ("id", "title", "body", "reading_evidence")}
                 for c in projection["cards"] if c["id"].startswith("RW-") and c.get("reading_evidence")]
    material_lines = [[m["id"], m["title"], m["body"], *([[m["id"], *lines]] if (lines := evidence_lines(m)) else [])]
                      for m in materials]
    return dict(scope=scope, drafts=list(drafts.values()), cards=cards, materials=materials,
                material_lines=material_lines, training_chart=chart, question_vocabulary=vocabulary), fragments


def original_markup(draft, cards):
    cursor, pieces = 0, []
    for c in cards:
        if c["draft_id"] != draft["id"]:
            continue
        for row in c["corrections"]:
            start = c["draft_offset"] + row["offset"]
            pieces.extend((escape(draft["text"][cursor:start]),
                           f'<a class="draft-mark" id="link-{row["id"]}" href="#{row["id"]}">'
                           f'{escape(row["original"])}</a>'))
            cursor = start + len(row["original"])
    pieces.append(escape(draft["text"][cursor:]))
    return "".join(pieces).replace("\r", "&#13;")


def vocabulary_markup(vocab):
    if not vocab:
        return ""
    parts = [f'<section id="review-vocabulary" data-revision="{escape(vocab["revision"])}"><h2>Topic vocabulary</h2>']
    for item in vocab["items"]:
        hits, texts = item["exact_hits"], item["exact_texts"]
        count = "Unverified" if hits is None or texts is None else f"{hits} occurrences in {texts} texts"
        parts.append(f'<p data-vocabulary-id="{escape(item["id"])}"><strong>{escape(item["en"])}</strong> '
                     f'<span>{escape(item["zh"])}</span> <small>{escape(item["label"])}</small> '
                     f'<small>{count}</small></p>')
    return "".join(parts) + "</section>"


def evidence_markup(item):
    lines = item.get("evidence_lines") or evidence_lines(item)
    if not lines:
        return ""
    return (f'<div data-reading-evidence="{escape(item["id"])}">' +
            "".join(f"<p>{escape(line)}</p>" for line in lines) + "</div>")


def overview_markup(review, fragments):
    active = review["drafts"][0]["id"]
    parts = ['<header><label>Source <select id="review-version">']
    for d in review["drafts"]:
        parts.append(f'<option value="{d["id"]}">{escape(d["label"])}</option>')
    has_changes = any(c["corrections"] for c in review["cards"])
    help_text = "Select a marked phrase to see its correction." if has_changes else "Select a word to look it up."
    parts.append(f'</select></label><span id="review-help">{help_text}</span>'
                 '</header><main id="review-panes"><section id="review-analysis" aria-label="Sentence analysis">')
    for c in review["cards"]:
        version = c["draft_id"] or ""
        hidden = " hidden" if version and version != active else ""
        parts.append(f'<article id="{c["id"]}" data-version="{version}" data-figure="{c["figure"] or ""}"{hidden}>'
                     f'<h3>{escape(c["title"])}</h3>{fragments[c["id"]]}<p data-review-body>{escape(c["body"])}</p>')
        if c.get("kind"):
            parts.append(f'<small data-review-kind>{escape(c["kind"].capitalize())}</small>')
        parts.append(evidence_markup(c))
        for row in c["corrections"]:
            original = escape(row["original"])
            if "offset" not in row:
                original = (f'<button class="phrase-mark" type="button" id="link-{row["id"]}" '
                            f'data-correction="{row["id"]}">{original}</button>')
            parts.append(f'<details class="draft-reason" id="{row["id"]}"><summary id="summary-{row["id"]}">'
                         f'<span>{original}</span> → <span>{escape(row["replacement"])}</span>'
                         f'</summary><p>{escape(row["reason"])}</p></details>')
            parts.append(evidence_markup(row))
        parts.append("</article>")
    for m in review["materials"]:
        parts.append(f'<section data-material="{escape(m["id"])}"><h3>{escape(m["title"])}</h3>'
                     f'<p>{escape(m["body"])}</p>{evidence_markup(m)}</section>')
    parts.append(vocabulary_markup(review["question_vocabulary"]))
    parts.append('</section><section id="review-draft-pane" aria-label="Original text">')
    parts.append(fragments["training-chart"])
    for d in review["drafts"]:
        hidden = " hidden" if d["id"] != active else ""
        parts.append(f'<p class="review-draft" data-draft="{d["id"]}"{hidden}>'
                     f'{original_markup(d, review["cards"])}</p>')
    return "".join(parts) + "</section></main>"


def detail_markup(review):
    return ('<main><section id="details" hidden><h2>Original</h2><p id="original"></p>'
            '<h2>Correction</h2><p id="corrected"></p><h2>Why</h2><p id="reason"></p></section>'
            '<section id="review-explanation" hidden><h2></h2><p></p></section>'
            '<section id="review-evidence" hidden></section>'
            + vocabulary_markup(review["question_vocabulary"]) + '</main>')


def template_styles(document, route):
    """Legacy HTML supplies its page styling only. Old lessons and old event handlers must not leak."""
    ids = ("review-analysis", "review-draft-pane") if route == "/overview" else ("details", "original", "corrected", "reason")
    require(all(re.search(r'\bid\s*=\s*["\']' + re.escape(i) + r'["\']', document) for i in ids),
            "The supplied HTML belongs to a different review pane")
    document = re.split(r"</head\s*>", document, maxsplit=1, flags=re.I)[0]
    return "".join(re.findall(r"<style\b[^>]*>.*?</style\s*>", document, re.I | re.S))


def render_pair(projection, read_figure, assets, styles=None):
    review, fragments = released_review(projection, read_figure)
    payload = canonical_bytes(review).decode().replace("<", r"\u003c")
    token = object_sha256(review)
    pages = {}
    for path, content in (("/overview", overview_markup(review, fragments)), ("/detail", detail_markup(review))):
        pages[path] = (f'<!doctype html><html lang="en" data-review-binding="{token}"><head><meta charset="utf-8">'
                       '<meta name="viewport" content="width=device-width, initial-scale=1"><title>Writing review</title>'
                       f'{(styles or {}).get(path, "")}{assets}</head><body>{content}'
                       f'<script type="application/json" id="review-data">{payload}</script></body></html>').encode()
    binding = {**review["scope"], "token": token,
               "documents": {k[1:]: bytes_sha256(v) for k, v in pages.items()}}
    return {"review": review, "binding": binding, "pages": pages}


# Keep the native diagram typography and controls. Only the outer panes own scrolling.
REVIEW_STYLE = """<style>
body{margin:0;color:#202d2a;background:#fffdf8;font:19px/1.6 system-ui,sans-serif;overflow-wrap:anywhere}
[hidden]{display:none!important}
body:has(#review-panes){height:100dvh;display:grid;grid-template-rows:auto minmax(0,1fr)}
body>header{display:flex;flex-wrap:wrap;align-items:center;gap:1em;padding:.55em 1em;border-bottom:1px solid #a6b6ae}
#review-version{font:inherit} #review-help,small{font-size:.86em;color:#435950}
#review-panes{display:grid;grid-template-columns:minmax(0,3fr) minmax(0,2fr);min-height:0}
#review-analysis,#review-draft-pane{overflow:auto;min-width:0;padding:0 1em;overflow-anchor:none}
#review-draft-pane{background:#f6f5ef;border-left:1px solid #a6b6ae}
.review-draft,[data-review-body],#details p,#review-explanation p{white-space:pre-wrap}
.review-draft{font:1.15em/1.85 Georgia,serif}
.draft-mark{color:inherit;text-decoration:underline #bd2525 .12em;text-underline-offset:.19em}
.draft-mark[aria-current=true]{background:#f9e5d9}
#review-analysis>article{margin:0;padding:.5em 0 .7em;border-bottom:1px solid #bbc6bf}
#review-analysis>article>h3{margin:.1em 0 .25em;font-size:1.03em}
#review-analysis>article[data-selected]>h3{color:#215e51}
#review-analysis>article .sentence-nodes{row-gap:1.05em}
#review-analysis>article .sentence-node .viz-tile{max-width:100%;overflow-wrap:anywhere;white-space:normal}
#review-analysis summary{cursor:pointer}
.phrase-mark{font:inherit;color:#165e50;border:0;background:transparent;padding:0;text-decoration:underline;cursor:pointer}
.phrase-mark[aria-current=true]{background:#e2eee8}
[data-reading-evidence],#review-evidence{font-size:.89em;color:#435950;white-space:pre-wrap}
[data-reading-evidence] p{margin:.25em 0}
#training-chart{margin:1em 0}#training-chart img,#training-chart svg{display:block;width:100%;height:auto}
#training-chart table{max-width:100%;border-collapse:collapse}#training-chart :is(th,td){border:1px solid #a6b6ae;padding:.3em}
body>main:not(#review-panes){max-width:38em;margin:auto;padding:clamp(16px,5vw,48px)}
#details h2,#review-explanation h2,#review-vocabulary h2{font-size:1em;color:#365f58;margin:.8em 0 .2em}
#details p,#review-explanation p{margin:.2em 0 1em}
#original,#corrected{font:1.35em/1.45 Georgia,serif}
#review-vocabulary{border-top:1px solid #a6b6ae}
#review-vocabulary p{margin:.45em 0}
:focus-visible{outline:2px solid #086bc1;outline-offset:3px}
@media(max-width:720px){#review-panes{grid-template-columns:minmax(0,1fr);grid-template-rows:3fr 2fr}
#review-draft-pane{border:0;border-top:1px solid #a6b6ae}}
</style>"""
