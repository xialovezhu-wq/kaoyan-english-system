"""Place the writing review beside its overview using the registered browser owner."""

import hashlib
import http.client
import json
import re
import time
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
    mark:details?.dataset.correction || details?.dataset.correctionId ||
      (/^#(?:rewrite-)?reason-/.test(location.hash) ? location.hash.slice(1) : null),
    original:document.querySelector('#original')?.textContent,
    corrected:document.querySelector('#corrected')?.textContent,
    reason:document.querySelector('#reason')?.textContent,
    fits:document.documentElement.scrollWidth<=innerWidth}"""


def current_document(rpc, page, url, *, verify_only=False):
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
            if actual!=wanted:
                loader,actual=rpc.refresh_document_digest(page)
                stamp['loader']=loader
            if actual!=wanted:
                raise DisplayError('render_pending','The writing pane did not load the latest document')
            observe_html(rpc,page,url)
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
    if get(ORIGIN, "/health").get("service") != "english-writing-review":
        raise DisplayError("service_unavailable", "The local writing review is unavailable")
    ep = endpoint("english")
    route = path_for(ep["entity_route_template"], key)
    lesson = ep["origin"] + route
    revision_path = path_for(ep["revision_path_template"], key)
    meta = get(ep["origin"], revision_path)
    if meta.get("entity_key") != key or meta.get("presentation_profile") != "english_writing":
        raise DisplayError("scope_expired")
    if action == "verify":
        projection = get(ep["origin"], route + "/projection")
        scope = ("entity_key", "presentation_profile", "source_version", "attempt_id", "access_epoch", "revision", "content_hash")
        if (projection.get("session_id") != key or projection.get("stage") != "guided"
                or not all(meta.get(k) and projection.get(k) == meta[k] for k in scope)):
            raise DisplayError("scope_expired")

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
                return {"overview": current_document(rpc, left["pageId"], OVERVIEW, verify_only=action == "verify"),
                        "detail": current_document(rpc, right["pageId"], DETAIL, verify_only=action == "verify")}
            digests = document_pair()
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
                if page_eval(rpc, right["pageId"], "return !document.hidden && !!document.querySelector('#reason')"):
                    break
                time.sleep(0.08)
            else:
                raise DisplayError("render_pending", "The right-hand review has not appeared")
            if action == "verify":
                report["checks"] = verify(rpc, left["pageId"], right["pageId"], request.get("marks"),
                                          projection.get("cards", []))
                if document_pair() != digests or get(ep["origin"], revision_path) != meta:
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


def verify(rpc, left, right, marks, cards=()):
    if not isinstance(marks, list) or not marks or len(marks) > 3 or not all(
        isinstance(mark, str) and re.fullmatch(r"(?:rewrite-)?reason-[0-9a-z-]+", mark) for mark in marks
    ):
        raise DisplayError("invalid_request")
    if not any(card.get("original_text") and card.get("corrections") for card in cards):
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
            if(links.length!==1 || !card || !entry.matches('details.draft-reason'))return null;
            const a=links[0], prefix=document.createRange();
            prefix.selectNodeContents(draft); prefix.setEndBefore(a);
            const task={original:a.textContent,text:draft.textContent,offset:Array.from(prefix.toString()).length,
              sentence:card.id,open:entry.open};
            a.click();return task;""")
        if not label or label["text"] != initial_draft["text"]:
            raise DisplayError("scope_expired", "The redline is not in the current draft")
        expected, unique = expected_correction(cards, label)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            shown = page_eval(rpc, right, RIGHT_STATE)
            if (shown["visible"] and shown["active"] and shown["url"].partition("#")[0] == DETAIL
                    and (shown.get("mark") == mark or unique and shown.get("mark") is None)
                    and shown.get("original") == expected["original"]
                    and shown.get("corrected") == expected["replacement"] and shown.get("reason") == expected["reason"]):
                break
            time.sleep(0.08)
        else:
            raise DisplayError("render_pending", "The right-hand correction did not follow the redline")
        after = page_eval(rpc, left, OVERVIEW_STATE)
        visible = page_eval(rpc, left, """const entry=document.getElementById(""" + json.dumps(mark) + """);
            const pane=document.querySelector('#review-analysis'), card=entry.closest('article[id]');
            const diagram=card.querySelector('.sentence-nodes'), title=card.querySelector('h3');
            const p=pane.getBoundingClientRect(), h=title.getBoundingClientRect();
            return {open:entry.open, selected:card.hasAttribute('data-selected'),
              titleVisible:h.top>=p.top && h.bottom<=p.bottom,
              diagramVisible:diagram.getBoundingClientRect().top<p.bottom,
              rowGap:getComputedStyle(diagram).rowGap};""")
        if not after["visible"] or not after["columns"] or any(before[k] != after[k] for k in ("url", "pageScroll", "draft")):
            raise DisplayError("focus_unavailable", "The original draft pane moved during correction selection")
        if visible["open"] != label["open"] or not all(visible[k] for k in ("selected", "titleVisible", "diagramVisible")):
            raise DisplayError("focus_unavailable", "The analysis did not locate the selected sentence diagram")
        if not all(shown[k] for k in ("corrected", "reason", "fits")):
            raise DisplayError("render_pending", "The right-hand correction is incomplete")
        checks.append({"mark": mark, "sentence": label["sentence"], "analysis_scroll": after["analysisScroll"],
                       "draft_unchanged": True, "draft_version": after["draft"]["version"], "diagram_row_gap": visible["rowGap"],
                       "right_original": shown["original"], "right_correction": shown["corrected"], "right_reason": shown["reason"]})
    return checks
