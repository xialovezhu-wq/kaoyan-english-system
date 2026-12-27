"""Place the writing review beside its overview using the registered browser owner."""

import hashlib
import http.client
import json
import re
import time
import unicodedata
from urllib.parse import urlsplit

from browser import connection, create_reading_tab, normal_page, observe_html, page_eval, pages, select_tab, window
from protocol import DisplayError, atomic, digest, endpoint, get, home, load, lock, path_for
from screen import inventory, restore_front, target


ORIGIN = "http://127.0.0.1:65213"
OVERVIEW = ORIGIN + "/overview"
DETAIL = ORIGIN + "/detail"
OVERVIEW_STATE = """const analysis=document.querySelector('#review-analysis');
    const draft=document.querySelector('#review-draft-pane');
    const active=draft.querySelector('.review-draft:not([hidden])');
    const a=analysis.getBoundingClientRect(), d=draft.getBoundingClientRect();
    return {url:location.href, visible:!document.hidden, pageScroll:[scrollX,scrollY], analysisScroll:analysis.scrollTop,
      draft:{scroll:draft.scrollTop,x:d.x,y:d.y,width:d.width,height:d.height,
        version:active.dataset.draft,text:active.textContent},
      columns:a.right<=d.left && d.right<=innerWidth && Math.abs(a.top-d.top)<=1};"""
RIGHT_STATE = """const details=document.querySelector('#details');
    const fields=['original','corrected','reason'].map(id=>document.getElementById(id));
    return {url:location.href,visible:!document.hidden,
    active:!!details && !details.hidden && fields.every(e=>e?.getClientRects().length && getComputedStyle(e).visibility==='visible'),
    interaction:details?.dataset.interaction || null,
    recordedMark:details?.dataset.correction || details?.dataset.correctionId || null,
    mark:details?.dataset.correction || details?.dataset.correctionId ||
      (/^#(?:rewrite-)?reason-/.test(location.hash) ? location.hash.slice(1) : null),
    original:document.querySelector('#original')?.textContent,
    corrected:document.querySelector('#corrected')?.textContent,
    reason:document.querySelector('#reason')?.textContent,
    evidence:document.querySelector('#review-evidence:not([hidden])')?.textContent || '',
    fits:document.documentElement.scrollWidth<=innerWidth}"""


CAPTURE = "return window.WritingReview?.capture() || null"
READY = "return !document.hidden && !!window.WritingReview && !!document.querySelector('#reason, #review-analysis')"


def restore_view(rpc, page, previous, *, required=True):
    current = page_eval(rpc, page, CAPTURE)
    if not previous or not current or previous["session"] != current["session"]:
        if required:
            raise DisplayError("scope_expired")
        return
    script = "return window.WritingReview.restore(" + json.dumps(previous) + ")"
    if not page_eval(rpc, page, script):
        raise DisplayError("focus_unavailable", "The writing review could not restore its reading position")
    restored = page_eval(rpc, page, CAPTURE)
    if restored != previous:
        raise DisplayError("focus_unavailable", "The reading position, correction or input focus changed")


def current_document(rpc, page, url, *, verify_only=False, preserve=False):
    parts=urlsplit(url)
    conn=http.client.HTTPConnection(parts.hostname,parts.port,timeout=3)
    try:
        conn.request('GET', parts.path, headers={'Cache-Control':'no-cache'})
        response=conn.getresponse()
        if response.status!=200 or response.getheader('Content-Type','').split(';')[0]!='text/html':
            raise DisplayError('service_unavailable','The bound writing review is unavailable')
        wanted=hashlib.file_digest(response,'sha256').hexdigest()
    finally:conn.close()
    if verify_only:
        if not hasattr(rpc, 'document_digest') or rpc.document_digest(page) != wanted:
            raise DisplayError('render_pending','The writing pane did not load the latest document')
        return wanted
    if hasattr(rpc,'document_digest'):
        receipt=home()/'writing-layout/document-views'/(digest(url)+'.json')
        loader=rpc.loader(rpc.session(rpc.resolve(page)))
        stamp={'instance':rpc.instance_key,'page':page,'loader':loader,'sha256':wanted}
        if not receipt.is_file() or load(receipt)!=stamp:
            try:actual=rpc.document_digest(page)
            except DisplayError:actual=None
            previous = None
            if actual!=wanted:
                previous = page_eval(rpc, page, CAPTURE) if preserve else None
                loader,actual=rpc.refresh_document_digest(page)
                stamp['loader']=loader
            if actual!=wanted:
                raise DisplayError('render_pending','The writing pane did not load the latest document')
            observe_html(rpc,page,url)
            if previous:
                restore_view(rpc, page, previous, required=False)
            atomic(receipt,stamp)
    else:
        rpc.call('navigate',{'page':page,'action':'reload'})
    observe_html(rpc,page,url)
    return wanted


def control(request):
    action = request.get("operation", "present")
    key = request.get("entity_key", "")
    if action not in ("present", "verify") or not re.fullmatch(r"WRITING-[a-f0-9]{24}", key):
        raise DisplayError("invalid_request")
    health = get(ORIGIN, "/health")
    if health.get("service") != "english-writing-review":
        raise DisplayError("service_unavailable", "The local writing review is unavailable")
    ep = endpoint("english")
    route = path_for(ep["entity_route_template"], key)
    lesson = ep["origin"] + route
    revision_path = path_for(ep["revision_path_template"], key)
    meta = get(ep["origin"], revision_path)
    if meta.get("entity_key") != key or meta.get("presentation_profile") != "english_writing":
        raise DisplayError("scope_expired")
    projection = get(ep["origin"], route + "/projection")
    scope = ("entity_key", "presentation_profile", "source_version", "attempt_id", "access_epoch", "revision", "content_hash")
    if (projection.get("session_id") != key or projection.get("stage") not in ("guided", "review")
            or not all(meta.get(k) and projection.get(k) == meta[k] for k in scope)):
        raise DisplayError("scope_expired")
    binding = health.get("binding")
    review = None
    if binding:
        review = get(ORIGIN, "/review")
        check_binding(binding, projection, review)
    elif (projection.get("schema") or projection.get("review_drafts") or projection.get("question_vocabulary") or
          any(c.get("figure") or c.get("draft_id") or any(r.get("id") for r in c.get("corrections", []))
              for c in projection.get("cards", []))):
        raise DisplayError("scope_expired", "The review server does not bind the released lesson")

    with lock(home() / "opener.lock"), connection() as (_, pid, rpc):
        desktop = inventory()
        left_display = target(load(home() / "display.json"), desktop["screens"])
        reference = load(home() / "writing-layout/displays.json")["reference"]
        right_display = target({"display_uuid": reference}, desktop["screens"])
        if left_display["uuid"] == reference or right_display["frame"]["h"] <= right_display["frame"]["w"]:
            raise DisplayError("display_ambiguous", "Expected a separate portrait display")
        restored = False
        try:
            rows = pages(rpc)
            left = normal_page(rows, OVERVIEW)
            right = normal_page(rows, DETAIL)
            if action == "present":
                left_frame=window(pid,rpc,left_display,page=left,place=True)
                if left is None:
                    left=create_reading_tab(pid,left_frame['native_id'],left_frame['window_id'],rpc,OVERVIEW)
                elif not left['isActive']:
                    select_tab(rpc,pid,left_frame['native_id'],left,rows)
                rows=pages(rpc)
            elif not left or not left["isActive"]:
                raise DisplayError("tab_gone", "The overview is not the selected document")
            left_frame = window(pid, rpc, left_display, page=left, bind=False)
            if action == "present" and right and right["windowId"] == left["windowId"]:
                if not request.get("discard_left_preview"):
                    raise DisplayError("display_ambiguous", "The detail preview is in the overview window")
                rpc.call("tabs", {"action": "close", "page": right["pageId"]})
                rows = pages(rpc)
                right = normal_page(rows, DETAIL)
                if right:
                    raise DisplayError("tab_gone", "The temporary detail preview did not close")
            if action == "present" and not right:
                anchor = normal_page(rows, lesson)
                if not anchor or anchor["windowId"] == left["windowId"]:
                    raise DisplayError("tab_gone", "The existing portrait writing window is unavailable")
                placement = window(pid, rpc, right_display, page=anchor, place=True, bind=False)
                right = create_reading_tab(pid, placement["native_id"], anchor["windowId"], rpc, DETAIL)
            if not right or right["windowId"] == left["windowId"]:
                raise DisplayError("tab_gone", "The paired detail tab is unavailable")
            right_frame = window(pid, rpc, right_display, page=right, place=action=="present", bind=False)
            if action == "present" and not right["isActive"]:
                select_tab(rpc,pid, right_frame["native_id"], right, pages(rpc))
            def document_pair():
                return {"overview": current_document(rpc, left["pageId"], OVERVIEW, verify_only=action == "verify", preserve=bool(binding)),
                        "detail": current_document(rpc, right["pageId"], DETAIL, verify_only=action == "verify", preserve=bool(binding))}
            digests = document_pair()
            if binding and digests != binding.get("documents"):
                raise DisplayError("scope_expired", "The writing pages belong to different revisions")
            restore_front(desktop['front'],pid,visible_windows=(left_frame['native_id'],right_frame['native_id']))
            restored = True
            left_frame=window(pid,rpc,left_display,page=left,place=action=='present',bind=False,owned_native=left_frame['native_id'])
            right_frame=window(pid,rpc,right_display,page=right,place=action=='present',bind=False,owned_native=right_frame['native_id'])
            if min(left_frame['visible_points'],right_frame['visible_points'])<3:
                raise DisplayError('display_unavailable','Both writing review pages must be visible on their bound displays')
            still={r['pageId'] for r in pages(rpc) if r['isActive']}
            if not {left['pageId'],right['pageId']}<=still:
                raise DisplayError('focus_unavailable','The paired writing tabs are not both selected')
            report = {"document_sha256":digests,"overview": {**left_frame, "page_id": left["pageId"]},
                      "detail": {**right_frame, "page_id": right["pageId"]}, "errors": []}
            end = time.monotonic() + 4
            while time.monotonic() < end:
                if binding:
                    if all(page_eval(rpc, page["pageId"], READY) for page in (left, right)):
                        break
                elif page_eval(rpc, right["pageId"], "return !document.hidden && !!document.querySelector('#reason')"):
                    break
                time.sleep(0.08)
            else:
                raise DisplayError("render_pending", "The right-hand review has not appeared")
            report["paired_verified"] = False
            if binding:
                report["binding"] = binding
                if action == "verify":
                    report.update(verify_pair(rpc, left["pageId"], right["pageId"], request.get("marks"), review, binding))
                    report["paired_verified"] = True
            elif action == "verify":
                # Pre-binding installations can still run their old diagnostic. It is never a paired receipt.
                report["verification"] = "legacy_spot_check"
                report["checks"] = verify(rpc, left["pageId"], right["pageId"], request.get("marks"),
                                          projection.get("cards", []))
            if ((action == "verify" and document_pair() != digests)
                    or get(ep["origin"], revision_path) != meta or get(ORIGIN, "/health") != health):
                raise DisplayError("scope_expired")
            return report
        finally:
            if not restored:restore_front(desktop["front"], pid)


def expected_correction(cards, label):
    """Match the redline's Unicode position against the approved sentence and offset."""
    fields = ("original", "replacement", "reason")
    matches = []
    for card in cards:
        source = card.get("original_text")
        if not isinstance(source, str) or not source.strip():
            continue
        for row in card.get("corrections", []):
            offset = row.get("offset")
            if type(offset) is not int or offset < 0 or row.get("original") != label["original"]:
                continue
            start = label["offset"] - offset
            if (start >= 0 and label["text"].startswith(source, start) and source.startswith(label["original"], offset)
                    and all(isinstance(row.get(k), str) and row[k].strip() for k in fields)):
                matches.append(row)
    if len(matches) != 1:
        raise DisplayError("scope_expired", "The redline is not in the current draft")
    expected = matches[0]
    # Older detail pages expose only the three fields, which must then identify one redline.
    unique = sum(all(row.get(k) == expected[k] for k in fields)
                 for card in cards for row in card.get("corrections", [])) == 1
    return expected, unique


def verify(rpc, left, right, marks, cards=(), *, bound=None):
    if not isinstance(marks, list) or not marks or not all(
        isinstance(mark, str) and re.fullmatch(r"(?:rewrite-)?reason-[0-9a-z-]+", mark) for mark in marks
    ):
        raise DisplayError("invalid_request")
    if bound is None and not any(card.get("original_text") and card.get("corrections") for card in cards):
        raise DisplayError("scope_expired")
    checks = []
    initial_draft = None
    for mark in marks:
        before = page_eval(rpc, left, OVERVIEW_STATE)
        if not before["visible"] or before["url"].partition("#")[0] != OVERVIEW:
            raise DisplayError("scope_expired")
        if initial_draft is None:
            initial_draft = before["draft"]
        elif before["draft"] != initial_draft:
            raise DisplayError("scope_expired")
        label = page_eval(rpc, left, """const id=""" + json.dumps(mark) + """;
            const draft=document.querySelector('#review-draft-pane .review-draft:not([hidden])');
            const links=[...draft.querySelectorAll('.draft-mark')].filter(e=>e.hash==='#'+id);
            const entry=document.getElementById(id), card=entry?.closest('#review-analysis article[id]');
            const phrase=entry?.querySelector('button.phrase-mark');
            if(links.length+Number(!!phrase)!==1 || !card || !entry.matches('details.draft-reason'))return null;
            const a=links[0] || phrase, prefix=document.createRange();
            if(phrase && (a.disabled || a.dataset.correction!==id))return null;
            if(!phrase){prefix.selectNodeContents(draft);prefix.setEndBefore(a);}
            const task={original:a.textContent,text:draft.textContent,phrase:!!phrase,
              offset:phrase?null:Array.from(prefix.toString()).length,sentence:card.id,open:entry.open};
            const previous=a.dataset.interaction;
            a.click();
            task.interaction=a.dataset.interaction!==previous?a.dataset.interaction:null;
            return task;""")
        if not label or label["text"] != initial_draft["text"]:
            raise DisplayError("scope_expired", "The redline is not in the current draft")
        if bound is None:
            expected, unique = expected_correction(cards, label)
            if expected.get("id"):
                require_match(expected["id"] == mark, "The correction identity changed")
                unique = False
        else:
            card, expected, draft = bound[mark]
            unique = False
            phrase = "offset" not in expected
            expected_offset = None if phrase else card["draft_offset"] + expected["offset"]
            if (not label.get("interaction") or label["sentence"] != card["id"] or label["original"] != expected["original"]
                    or label.get("phrase", False) != phrase or label["offset"] != expected_offset
                    or initial_draft["version"] != draft["id"] or label["text"] != draft["text"]):
                raise DisplayError("scope_expired", "The redline points to a different sentence")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            shown = page_eval(rpc, right, RIGHT_STATE)
            if (shown["visible"] and shown["active"] and shown["url"].partition("#")[0] == DETAIL
                    and (shown.get("mark") == mark or unique and shown.get("mark") is None)
                    and (bound is None or shown.get("recordedMark") == mark and
                         shown.get("interaction") == label["interaction"] and
                         shown.get("evidence", "") == "\n".join(expected.get("evidence_lines", [])))
                    and shown.get("original") == expected["original"]
                    and shown.get("corrected") == expected["replacement"] and shown.get("reason") == expected["reason"]):
                break
            time.sleep(0.08)
        else:
            raise DisplayError("render_pending", "The right-hand correction did not follow the redline")
        after = page_eval(rpc, left, OVERVIEW_STATE)
        visible = page_eval(rpc, left, """const entry=document.getElementById(""" + json.dumps(mark) + """);
            const pane=document.querySelector('#review-analysis'), card=entry.closest('article[id]');
            const phrase=entry.querySelector('button.phrase-mark');
            const diagram=phrase || card.querySelector('.sentence-nodes'), title=phrase || card.querySelector('h3');
            const p=pane.getBoundingClientRect(), h=title.getBoundingClientRect();
            const area=card.querySelector(':scope>div[id^="sentence-"]>.lesson-columns>.sentence-analysis');
            return {open:entry.open, selected:card.hasAttribute('data-selected'),
              sentence:area?.querySelector(':scope>[data-sentence]')?.textContent,
              translation:area?.querySelector(':scope>[data-sentence-translation]')?.textContent,
              figure:card.dataset.figure, selectedLink:document.getElementById('link-'+entry.id)?.getAttribute('aria-current'),
              titleVisible:h.top>=p.top && h.bottom<=p.bottom,
              diagramVisible:diagram.getBoundingClientRect().top<p.bottom && diagram.getBoundingClientRect().bottom>p.top,
              rowGap:getComputedStyle(diagram).rowGap};""")
        if not after["visible"] or not after["columns"] or any(before[k] != after[k] for k in ("url", "pageScroll", "draft")):
            raise DisplayError("focus_unavailable", "The original draft pane moved during correction selection")
        if visible["open"] != label["open"] or not all(visible[k] for k in ("selected", "titleVisible", "diagramVisible")):
            raise DisplayError("focus_unavailable", "The analysis did not locate the selected sentence diagram")
        if bound is not None:
            require_match((visible.get("figure") or None) == card["figure"] and visible.get("selectedLink") == "true" and
                          (not card["model"] and phrase or card["model"] and
                           all(visible.get(k) == card["model"][k] for k in ("sentence", "translation"))),
                          "The selected redline did not reach its own bilingual diagram")
        if not all(shown[k] for k in ("corrected", "reason", "fits")):
            raise DisplayError("render_pending", "The right-hand correction is incomplete")
        checks.append({"mark": mark, "sentence": label["sentence"], "analysis_scroll": after["analysisScroll"],
                       "source": "phrase" if label.get("phrase") else "draft", "offset": label["offset"],
                       "draft_unchanged": True, "draft_version": after["draft"]["version"], "diagram_row_gap": visible["rowGap"],
                       "right_original": shown["original"], "right_correction": shown["corrected"], "right_reason": shown["reason"]})
    return checks


def require_match(condition, message):
    if not condition:
        raise DisplayError("scope_expired", message)


def matching_diagram(native, card):
    """The separately installed display owner derives the corrected sentence from native spans."""
    source = native.get("original_text")
    if not source:
        return not any(card.get(k) is not None for k in ("draft_id", "draft_offset", "diagram_source"))
    shown = (card.get("model") or {}).get("sentence")
    if not isinstance(shown, str):
        return False
    pieces, cursor = [], 0
    for row in native.get("corrections", []):
        offset, quote, replacement = row.get("offset"), row.get("original"), row.get("replacement")
        if (type(offset) is not int or offset < cursor or not isinstance(quote, str) or not quote.strip()
                or not isinstance(replacement, str) or not replacement.strip() or not source.startswith(quote, offset)):
            return False
        pieces.extend((source[cursor:offset], replacement))
        cursor = offset + len(quote)
    def normalized(value):
        return " ".join(unicodedata.normalize("NFC", value).split())
    if normalized(shown) == normalized(source):
        basis = "original"
    elif pieces and normalized(shown) == normalized("".join(pieces) + source[cursor:]):
        basis = "corrected"
    else:
        return False
    return card.get("diagram_source") == basis == native.get("diagram_source", basis)


def check_binding(binding, projection, review):
    """Compare the service snapshot with the native current projection before any tab can move."""
    scope = ("entity_key", "lesson_id", "stage", "source_version", "attempt_id", "access_epoch",
             "revision", "content_hash", "presentation_profile")
    token = hashlib.sha256(json.dumps(review, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":")).encode()).hexdigest()
    require_match(binding.get("token") == token and
                  all(projection.get(k) and projection[k] == binding.get(k) == review.get("scope", {}).get(k)
                      for k in scope), "The review service is showing an earlier lesson")
    require_match(review.get("question_vocabulary") == projection.get("question_vocabulary"),
                  "The approved vocabulary changed")
    if projection.get("review_drafts"):
        require_match([{"id": d["id"], "text": d["text"]} for d in review["drafts"]] == projection["review_drafts"],
                      "The authorized draft versions changed")
    charts = [c for c in projection["cards"] if c["id"] == "training-chart"]
    materials = [{k: c[k] for k in ("id", "title", "body", "reading_evidence")}
                 for c in projection["cards"] if c["id"].startswith("RW-") and c.get("reading_evidence")]
    require_match(len(charts) <= 1 and review.get("training_chart") == (charts[0] if charts else None) and
                  review.get("materials", []) == materials, "The chart or reading evidence changed")
    cards = [c for c in projection["cards"] if c["id"] != "training-chart" and
             (c.get("figure") or c.get("original_text") or c.get("corrections")
              or c.get("id") == "current-feedback" or c.get("id", "").startswith("note-"))]
    require_match(cards and len(cards) == len(review["cards"]), "Incomplete sentence coverage")
    if not projection.get("review_drafts"):
        excerpts = [c["original_text"] for c in cards if c.get("original_text")]
        expected = [(f"excerpt-{i}", value) for i, value in enumerate(excerpts, 1)] or [("lesson", cards[-1]["body"])]
        require_match([(d["id"], d["text"]) for d in review["drafts"]] == expected,
                      "An excerpt or lesson note was misrepresented as an original draft")
    card_keys = ("id", "title", "body", "figure", "original_text", "kind", "reading_evidence", "template")
    row_keys = ("original", "replacement", "reason", "offset", "label", "reading_evidence", "reading_example")
    for native, c in zip(cards, review["cards"]):
        require_match(all(native.get(k) == c.get(k) for k in card_keys) and
                      all(native[k] == c.get(k) for k in ("draft_id", "draft_offset") if k in native) and
                      matching_diagram(native, c), "A diagram or explanation belongs to a different draft")
        if source := native.get("original_text"):
            version = next((d for d in review["drafts"] if d["id"] == c["draft_id"]), None)
            offset = c.get("draft_offset")
            require_match(version and type(offset) is int and offset >= 0 and version["text"].startswith(source, offset),
                          "Original sentence is not at the declared position in the released draft")
        rows = native.get("corrections", [])
        require_match(len(rows) == len(c["corrections"]) and
                      all(row.get("id", shown["id"]) == shown["id"] and
                          all(row.get(k) == shown.get(k) for k in row_keys)
                          for row, shown in zip(rows, c["corrections"])), "The correction set changed")


# Use real DOM text and computed geometry, independently from the JSON that drove rendering.
INSPECT = r"""
const one=(el,s)=>el?.querySelector(s), all=(el,s)=>el?[...el.querySelectorAll(s)]:[];
const shown=el=>!!el?.getClientRects().length && getComputedStyle(el).visibility==='visible' &&
  getComputedStyle(el).opacity!=='0' && !el.closest('[hidden]');
const fits=el=>shown(el) && el.scrollWidth<=el.clientWidth+1 && el.scrollHeight<=el.clientHeight+1;
const byId=id=>document.getElementById(id);
const result={url:location.href,visible:!document.hidden,token:document.documentElement.dataset.reviewBinding};
const vocab=byId('review-vocabulary');
result.vocab=vocab ? {revision:vocab.dataset.revision,rows:all(vocab,'[data-vocabulary-id]').map(p=>
  [p.dataset.vocabularyId,...[...p.children].map(e=>shown(e)?e.textContent:null)])} : null;
const pane=byId('review-analysis'), draftPane=byId('review-draft-pane');
if(!pane){
  const item=byId('details'), note=byId('review-explanation');
  return {...result,mark:item?.dataset.correction || null,active:shown(item),noteVisible:shown(note),
    sentence:note?.dataset.sentence || null,title:one(note,'h2')?.textContent,body:one(note,'p')?.textContent,
    evidence:one(document,'#review-evidence:not([hidden])')?.textContent || '',
    fits:document.documentElement.scrollWidth<=innerWidth};
}
const chart=byId('training-chart'), visual=one(chart,'svg,table,img');
if(chart)result.chart={figure:chart.dataset.figure,caption:one(chart,'figcaption')?.textContent,
  visible:shown(visual) && (visual.tagName!=='IMG' || visual.complete && visual.naturalWidth>0)};
const readEvidence=container=>all(container,':scope>[data-reading-evidence]').map(box=>
  [box.dataset.readingEvidence,...all(box,':scope>p').map(p=>shown(p)?p.textContent:null)]);
result.materials=all(pane,':scope>[data-material]').map(m=>[m.dataset.material,one(m,'h3')?.textContent,one(m,'p')?.textContent,
  ...readEvidence(m)]);
const a=pane.getBoundingClientRect(), d=draftPane.getBoundingClientRect();
const scrollable=el=>['auto','scroll'].includes(getComputedStyle(el).overflowY) &&
   el.scrollWidth<=el.clientWidth+1 && el.clientHeight>0;
const picker=byId('review-version'), drafts=all(draftPane,'.review-draft').filter(shown);
const draft=drafts[0];
if(!draft || drafts.length!==1 || !shown(picker) || picker.disabled)return null;
result.layout=scrollable(pane) && scrollable(draftPane) && a.right<=d.left+1 && d.right<=innerWidth+1 &&
  Math.abs(a.top-d.top)<=1 && Math.abs(a.width/(a.width+d.width)-.6)<=.075 &&
  ['pre-wrap','pre','break-spaces'].includes(getComputedStyle(draft).whiteSpace);
result.versions=[...picker.options].map(o=>[o.value,o.textContent]);
result.version=picker.value;
result.draft={id:draft.dataset.draft,text:draft.textContent};
result.marks=all(draft,'a, .draft-mark, u').map(link=>{
  const prefix=document.createRange();prefix.selectNodeContents(draft);prefix.setEndBefore(link);
  const s=getComputedStyle(link), [r,g,b]=(s.textDecorationColor.match(/[\d.]+/g)||[]).map(Number);
  return {id:link.hash?.slice(1),original:link.textContent,offset:Array.from(prefix.toString()).length,
    valid:shown(link) && link.matches('a.draft-mark[href]') && s.pointerEvents!=='none' &&
      s.textDecorationLine.includes('underline') && r>g*1.5 && r>b*1.5 && r>=100};
});
result.cards=all(pane,':scope>article').filter(shown).map(article=>{
  const roots=all(article,':scope>div[id^="sentence-"]');
  const root=roots[0], area=one(root,':scope>.lesson-columns>.sentence-analysis');
  const rec={id:article.id,title:one(article,':scope>h3')?.textContent,body:one(article,':scope>[data-review-body]')?.textContent,
    figure:article.dataset.figure || null,model:null,
    corrections:all(article,':scope>details.draft-reason').map(entry=>[entry.id,
      ...all(entry,'summary>span').map(s=>s.textContent),one(entry,'p')?.textContent])};
  const kind=one(article,':scope>[data-review-kind]');
  if(kind)rec.kind=shown(kind)?kind.textContent:null;
  const evidence=readEvidence(article);
  if(evidence.length)rec.evidence=evidence;
  const phrases=all(article,'button.phrase-mark');
  if(phrases.length)rec.phrases=phrases.map(b=>shown(b) && !b.disabled && getComputedStyle(b).pointerEvents!=='none'?
     [b.dataset.correction,b.textContent]:null);
  if(!root)return rec;
  const lines=all(area,':scope>[data-sentence]'), translations=all(area,':scope>[data-sentence-translation]');
  const grid=one(area,':scope>[data-structure]>.sentence-map>.sentence-nodes');
  const svg=one(area,':scope>[data-structure]>.sentence-map>.sentence-edges');
  const payload=byId(root.id+'-data');
  if(roots.length!==1 || !area || !grid || !svg || lines.length!==1 || translations.length!==1 ||
     !fits(lines[0]) || !fits(translations[0]) || !shown(grid) || !shown(svg) || !article.contains(payload) ||
     document.querySelectorAll('#'+root.id).length!==1 || document.querySelectorAll('#'+root.id+'-data').length!==1)
    return null;
  const nodes=all(grid,':scope>.sentence-node').map(cell=>{
    const tile=one(cell,':scope>.viz-tile'),zh=one(cell,':scope>.sentence-node-translation'),role=one(cell,':scope>.sentence-role');
    if(![tile,zh,role].every(fits) || !tile.matches('button:not(:disabled),a[href]') ||
       getComputedStyle(tile).pointerEvents==='none' || !tile.hasAttribute('aria-pressed'))return null;
    return {id:tile.dataset.nodeId,text:tile.textContent,translation:zh.textContent,role:role.textContent};
  });
  const data=JSON.parse(payload.textContent);
  const paths=all(svg,':scope>path');
  const edges=data.edges.map(({from,to,kind,label},i)=>{
    const path=paths[i];
    if(!path || !path.getTotalLength() || !shown(path) ||
       path.getAttribute('marker-end')!=='url(#'+root.id+'-arrow-'+kind+')' || !byId(root.id+'-arrow-'+kind))return null;
    return {from,to,kind,label};
  });
  const nodesById=new Map(nodes.filter(Boolean).map(n=>[n.id,n.text]));
  const labels=all(grid,':scope>.sentence-node>.sentence-relations>div').map(el=>shown(el)?el.textContent:null);
  const expected=nodes.flatMap(n=>data.edges.filter(e=>e.from===n?.id && e.kind!=='backbone')
    .map(e=>e.label+' → '+nodesById.get(e.to)));
  const g=getComputedStyle(grid), cardStyle=getComputedStyle(article);
  if(paths.length!==edges.length || JSON.stringify(labels)!==JSON.stringify(expected) ||
     parseFloat(g.rowGap)>1.5*parseFloat(g.fontSize) ||
     parseFloat(cardStyle.marginBottom)>parseFloat(cardStyle.fontSize)) return null;
  rec.model={root:root.id,sentence:lines[0].textContent,translation:translations[0].textContent,nodes,edges};
  return rec;
});
return result;
"""


def expected_vocabulary(vocab):
    if not vocab:
        return None
    def row(item):
        hits, texts = item["exact_hits"], item["exact_texts"]
        count = "Unverified" if hits is None or texts is None else f"{hits} occurrences in {texts} texts"
        return [item[k] for k in ("id", "en", "zh", "label")] + [count]
    return {"revision": vocab["revision"], "rows": [row(item) for item in vocab["items"]]}


def check_panes(left, right, review, binding, draft):
    for actual, url in ((left, OVERVIEW), (right, DETAIL)):
        require_match(actual and actual.get("visible") and actual["url"].partition("#")[0] == url
                      and actual.get("token") == binding["token"] and
                      actual.get("vocab") == expected_vocabulary(review.get("question_vocabulary")),
                      "A writing pane, vocabulary list or revision is stale")
    require_match(left.get("layout") and right.get("fits") and
                  left["versions"] == [[v["id"], v["label"]] for v in review["drafts"]] and
                  left["version"] == draft["id"] and left["draft"] == {"id": draft["id"], "text": draft["text"]},
                  "Draft layout, source label, version, punctuation or paragraphs changed")
    chart = review.get("training_chart")
    expected_chart = dict(figure=chart["figure"], caption=chart["title"] + " · " + chart["body"], visible=True) if chart else None
    require_match(left.get("chart") == expected_chart, "The current training chart is missing or stale")
    require_match(left.get("materials", []) == review.get("material_lines", []), "The released reading material changed")
    cards = [c for c in review["cards"] if not c["draft_id"] or c["draft_id"] == draft["id"]]
    expected_cards, marks, bound = [], [], {}
    for c in cards:
        item = {k: c[k] for k in ("id", "title", "body", "figure", "model")}
        item["corrections"] = []
        if c.get("kind"):
            item["kind"] = c["kind"].capitalize()
        for owner in [c, *c["corrections"]]:
            if owner.get("evidence_lines"):
                item.setdefault("evidence", []).append([owner["id"], *owner["evidence_lines"]])
        for r in c["corrections"]:
            item["corrections"].append([r[k] for k in ("id", "original", "replacement", "reason")])
            if "offset" in r:
                marks.append(dict(id=r["id"], original=r["original"], offset=c["draft_offset"] + r["offset"], valid=True))
            else:
                item.setdefault("phrases", []).append([r["id"], r["original"]])
            bound[r["id"]] = (c, r, draft)
        expected_cards.append(item)
    require_match(left.get("cards") == expected_cards, "A sentence, translation, node, arrow or explanation is missing")
    require_match(left.get("marks") == marks, "The visible redlines do not cover every approved correction exactly once")
    if not bound:
        card = next((c for c in cards if c["id"] == right.get("sentence")), None)
        require_match(not right.get("active") and not right.get("mark") and right.get("noteVisible")
                      and ((card and right.get("title") == card["title"] and right.get("body") == card["body"] and
                            right.get("evidence", "") == "\n".join(card.get("evidence_lines", [])))
                           or (not cards and right.get("title") == draft["label"] and right.get("body") == draft["text"])),
                      "The current explanation did not reach the detail pane")
    return bound


def inspect_version(rpc, left, right, review, binding, draft):
    deadline = time.monotonic() + 4
    while True:
        overview, detail = (page_eval(rpc, page, INSPECT) for page in (left, right))
        try:
            return check_panes(overview, detail, review, binding, draft)
        except DisplayError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.08)  # Native SVG ResizeObserver and the paired selection may still be settling.


def verify_pair(rpc, left, right, marks, review, binding):
    allowed = {row["id"] for c in review["cards"] for row in c["corrections"]}
    if marks is not None and (not isinstance(marks, list) or
                              any(not isinstance(m, str) or m not in allowed for m in marks)):
        raise DisplayError("invalid_request")
    deadline = time.monotonic() + 4
    while True:
        before, reference = (page_eval(rpc, page, CAPTURE) for page in (left, right))
        if (before and reference and before["session"] == reference["session"] and
                all(before[k] == reference[k] for k in ("version", "mark", "sentence"))):
            break
        if time.monotonic() >= deadline:
            raise DisplayError("focus_unavailable", "The two pages did not retain the same original selection")
        time.sleep(.08)
    versions = {d["id"]: d for d in review["drafts"]}
    require_match(before["version"] in versions, "The selected draft is no longer current")
    original = versions[before["version"]]
    checks = []
    try:
        for draft in [original, *(d for d in versions.values() if d != original)]:
            if draft != original:
                switch = "return window.WritingReview.switchDraft(" + json.dumps(draft["id"]) + ")"
                require_match(page_eval(rpc, left, switch), "The released version cannot be selected")
            bound = inspect_version(rpc, left, right, review, binding, draft)
            remaining = [m for m in bound if m not in {item["mark"] for item in checks}]
            if remaining:
                checks.extend(verify(rpc, left, right, remaining, bound=bound))
        if len(versions) > 1:
            switch = "return window.WritingReview.switchDraft(" + json.dumps(original["id"]) + ")"
            require_match(page_eval(rpc, left, switch), "The original version cannot be reselected")
            inspect_version(rpc, left, right, review, binding, original)
    finally:
        restore_view(rpc, left, before)
        restore_view(rpc, right, reference)
    require_match({item["mark"] for item in checks} == allowed, "Incomplete correction readback")
    if before["mark"]:
        original_row = next((item for item in checks if item["mark"] == before["mark"]), None)
        shown = page_eval(rpc, right, RIGHT_STATE)
        require_match(original_row and shown.get("active") and shown.get("recordedMark") == before["mark"] and
                      shown.get("original") == original_row["right_original"] and
                      shown.get("corrected") == original_row["right_correction"] and
                      shown.get("reason") == original_row["right_reason"],
                      "The selected correction did not survive verification")
    return {"checks": checks, "sentences": [{"id": c["id"], "draft_version": c["draft_id"],
                                             "figure": c["figure"], "diagram_source": c.get("diagram_source"),
                                             "draft_offset": c["draft_offset"]} for c in review["cards"]],
            "selected": before["mark"], "draft_versions": list(versions), "position_restored": True,
            "vocabulary_revision": (review.get("question_vocabulary") or {}).get("revision")}
