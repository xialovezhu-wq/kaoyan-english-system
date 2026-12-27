"use strict";
const el = id => document.getElementById(id);
const base = location.pathname;
const data = document.documentElement.dataset;
const originalPageTitle = document.title;
const sidebarView = location.hash.startsWith("#sd?");
function markSidebarVersion(state) {
  if (sidebarView && !document.hidden) document.title = originalPageTitle + " · v" + state.revision + " · " + state.content_hash.slice(0,16);
}
addEventListener("hashchange", () => { if (location.hash.startsWith("#sd?")) location.reload(); });
let active = null, timer = 0, generation = 0, failures = 0, scale = 1, live = true;
let observeFeedback = null, delivery = null;
const pinned = new Set();
function clearLesson() {
  observeFeedback = null;
  delivery = null;
  active = null; el("lesson").hidden = true;
  el("page").hidden = true; el("material").removeAttribute("src");
  for (const id of ["course","section","goal","location","cite","delivery"]) el(id).textContent = "";
  el("practice").replaceChildren(); el("practice").hidden=true;
  el("cards").replaceChildren(); el("source").open = false; pinned.clear();
  for (const key of Object.keys(data)) delete data[key];
  if (sidebarView) document.title = originalPageTitle;
}
async function read(path, options) {
  const r = await fetch(base + "/" + path, {cache:"no-store", ...options});
  if (!r.ok) throw Error(String(r.status));
  return r.json();
}
function wordNodes(text, unit, onClick) {
  return (text.match(/[A-Za-z]+(?:['’-][A-Za-z]+)*|[^A-Za-z]+/g) || []).map(piece => {
    if (!/^[A-Za-z]/.test(piece)) return document.createTextNode(piece);
    const button = document.createElement("button");
    button.type = "button";
    button.className = "word-lookup";
    button.textContent = piece;
    button.onclick = () => {
      onClick?.();
      lookupWord(unit, piece, null);
    };
    return button;
  });
}
function readingEvidence(parent, unit, entry, isCore=false) {
  if (!entry || entry.status==="not_applicable") return;
  const line = document.createElement("p");
  const counts = value => value && Number.isInteger(value.hits) && Number.isInteger(value.texts)
    ? value.hits + (value.hits===1 ? " hit in " : " hits in ") + value.texts + (value.texts===1 ? " text" : " texts")
    : "unverified";
  const form = entry.form || "";
  const scope = entry.scope || "Reading A · English I (2010–2026)";
  if (isCore) line.append("Core phrase · ");
  line.append(...wordNodes(form, unit), " · " + scope + " · Exact form " + counts(entry.exact));
  if (entry.with_word_forms) line.append(" · Including inflections " + counts(entry.with_word_forms));
  if (entry.source) {
    const src = entry.source;
    line.append("\n" + src.year + " · Text " + src.text_number + " · ¶" + src.paragraph_number + " · ",
      ...wordNodes(src.quote, unit));
  }
  parent.append(line);
  if (entry.core) readingEvidence(parent, unit, entry.core, true);
}
function drawCorrections(flow, card) {
  const version = JSON.stringify([card.original_text, card.corrections, card.draft_id]);
  if (flow.dataset.version === version) return;
  flow.dataset.version = version;
  const list = document.createElement("ol");
  list.className = "correction-list";
  const corrections = card.corrections || [];
  const controls = corrections.map((row, index) => {
    const item = document.createElement("li"), label = document.createElement("summary");
    const details = document.createElement("details"), pair = document.createElement("div");
    const before = document.createElement("span"), arrow = document.createElement("span");
    const after = document.createElement("b"), reason = document.createElement("p");
    details.id = row.id || `correction-${card.id}-${index}`;
    pair.className = "correction-pair";
    before.className = "correction-original";
    after.className = "correction-replacement";
    reason.className = "correction-reason";
    label.textContent = row.label;
    before.append(...wordNodes(row.original, card.id));
    arrow.textContent = "→";
    arrow.setAttribute("aria-label", "改为");
    after.append(...wordNodes(row.replacement, card.id));
    reason.append(...wordNodes(row.reason, card.id));
    pair.append(before, arrow, after);
    details.append(label, reason);
    item.append(pair, details);
    readingEvidence(item, card.id, row.reading_evidence);
    if (row.reading_example) {
      const e = row.reading_example, context = document.createElement("p");
      context.append(e.reference_id + " · " + e.paragraph_id + " · ", ...wordNodes(e.quote, card.id),
        "\n" + e.meaning_zh + " · " + e.writing_offset + " → ", ...wordNodes(e.writing_quote, card.id));
      item.append(context);
    }
    list.append(item);
    return details;
  });
  flow.replaceChildren();
  if (card.original_text) {
    const label = document.createElement("strong"), draft = document.createElement("p");
    label.textContent = ({first:"First draft", rewrite:"Revision", handout:"Original handout",
      practice:"Practice material"})[card.draft_id] || "Original sentence";
    draft.className = "correction-draft";
    const chars = Array.from(card.original_text);
    const marks = corrections.map((row, index) => ({row, details: controls[index]}));
    marks.sort((a, b) => a.row.offset - b.row.offset);
    let cursor = 0;
    for (const {row, details} of marks) {
      const end = row.offset + Array.from(row.original).length;
      if (!Number.isInteger(row.offset) || row.offset < cursor || chars.slice(row.offset, end).join("") !== row.original) continue;
      const toggleReason = () => {
        details.open = !details.open;
        if (details.open) details.scrollIntoView({block:"nearest"});
      };
      const mark = document.createElement("span");
      mark.className = "correction-mark";
      const nodes = wordNodes(row.original, card.id, toggleReason);
      const buttons = nodes.filter(node => node.nodeType === Node.ELEMENT_NODE);
      if (buttons.length) {
        mark.append(...nodes);
        mark.onclick = event => {
          if (event.target === mark) toggleReason();
        };
      } else {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "correction-toggle";
        button.textContent = row.original;
        button.onclick = toggleReason;
        mark.append(button);
        buttons.push(button);
      }
      const reflect = () => {
        mark.dataset.expanded = String(details.open);
        buttons.forEach(button => button.setAttribute("aria-expanded", String(details.open)));
      };
      buttons.forEach(button => button.setAttribute("aria-controls", details.id));
      details.addEventListener("toggle", reflect);
      reflect();
      draft.append(...wordNodes(chars.slice(cursor, row.offset).join(""), card.id), mark);
      cursor = end;
    }
    draft.append(...wordNodes(chars.slice(cursor).join(""), card.id));
    flow.append(label, draft);
  }
  if (corrections.length) flow.append(list);
}
function revealChartTask() {
  if (!live || !active) return;
  const list = el("cards");
  const frame = list.querySelector('[data-id="training-chart"] iframe');
  if (!frame) return;
  const task = list.querySelector('[data-id="task"]');
  const planned = active.micro?.guided?.question?.status === "planned";
  if (!task && !planned) return;
  const ready = frame.dataset.rendered === frame.getAttribute("src") &&
    frame.dataset.loaded === frame.getAttribute("src") &&
    document.visibilityState === "visible" && frame.getClientRects().length > 0;
  if (!ready && data.taskReady === "true") return;
  data.taskReady = String(ready);
  if (task) task.hidden = !ready;
  if (planned) {
    const wasHidden = el("practice").hidden;
    el("practice").hidden = !ready;
    if (ready && wasHidden) drawPractice(active);
  }
}
// An item may wrap or extend beyond a single viewport. Count only its own rendered text lines.
function trackText(node) {
  return {node, text:node.textContent, geometry:null, lines:new Set()};
}
function displayed(item) {
  try {return measureText(item);}
  catch (_) {return false;} // Missing or detached layout cannot establish a display receipt.
}
function measureText(item) {
  const {node, text, lines} = item;
  if (!text.trim() || !node.isConnected || !el("practice").contains(node) || node.textContent !== text ||
      !document.createRange || !document.elementFromPoint || !window.getComputedStyle) return false;
  for (let parent=node; parent; parent=parent.parentElement) {
    const style=getComputedStyle(parent);
    if (parent.hidden || style.display==="none" || style.visibility!=="visible" ||
        !(Number(style.opacity)>0) || style.contentVisibility==="hidden") return false;
  }
  const range=document.createRange();
  range.selectNodeContents(node);
  const rects=Array.from(range.getClientRects()).filter(r=>r.width>0 && r.height>0);
  if (!rects.length) return false;
  const geometry=JSON.stringify(rects.map(r=>[r.width,r.height,r.left-rects[0].left,r.top-rects[0].top]));
  if (geometry!==item.geometry) {lines.clear();item.geometry=geometry;}
  const viewport=window.visualViewport;
  const left=viewport?.offsetLeft ?? 0, top=viewport?.offsetTop ?? 0;
  const right=left+(viewport?.width ?? window.innerWidth), bottom=top+(viewport?.height ?? window.innerHeight);
  rects.forEach((r,i)=>{
    if (lines.has(i) || !(r.left>=left && r.right<=right && r.top>=top && r.bottom<=bottom)) return;
    const dx=Math.min(1,r.width/4), dy=Math.min(1,r.height/4);
    const samples=[[r.left+dx,r.top+dy],[r.right-dx,r.top+dy],[(r.left+r.right)/2,(r.top+r.bottom)/2],
                   [r.left+dx,r.bottom-dy],[r.right-dx,r.bottom-dy]];
    if (samples.every(([x,y])=>node.contains(document.elementFromPoint(x,y)))) lines.add(i);
  });
  return lines.size===rects.length;
}
function queueVisibilityCheck() {
  const watch=observeFeedback;
  if (!watch || watch.queued || !live || document.visibilityState!=="visible") return;
  watch.queued=true;
  requestAnimationFrame(()=>{
    watch.queued=false;
    if (live && observeFeedback===watch && active===watch.state && document.visibilityState==="visible") watch.check();
  });
}
document.addEventListener("scroll",queueVisibilityCheck,{capture:true,passive:true});
window.addEventListener("resize",queueVisibilityCheck);
window.visualViewport?.addEventListener?.("scroll",queueVisibilityCheck);
window.visualViewport?.addEventListener?.("resize",queueVisibilityCheck);
document.addEventListener("visibilitychange", () => {
  revealChartTask();
  queueVisibilityCheck();
});
el("coaching-material").addEventListener("toggle", revealChartTask);
function draw(s) {
  const boundary = !active || s.lesson_id !== active.lesson_id || s.access_epoch !== active.access_epoch;
  if (boundary) clearLesson();
  if (active?.revision !== s.revision || active?.attempt_id !== s.attempt_id) delivery=null;
  active = s;
  el("course").textContent = s.course; el("section").textContent = s.section;
  el("goal").textContent = s.goal;
  drawPractice(s);
  const practicing = !!(s.micro || s.reference);
  el("source").hidden = practicing || (!s.source && s.stage!=="standby");
  el("coaching-material").hidden = practicing && !s.cards.some(card => card.id==="training-chart");
  const waiting = s.stage === "standby";
  el("help").parentElement.hidden = waiting || practicing;
  el("source").querySelector("summary").textContent = waiting ? "资料目录" : "查看资料出处";
  if (waiting) {
    el("location").textContent = s.inventory.length + " 份资料 · " + s.inventory.reduce((n,r)=>n+r.pages,0) + " 页 · PDF 模式";
    el("cite").textContent = s.inventory.map(i => i.name + " · " + i.pages + " 页").join("\n");
  } else if (s.source) {
    const pos = s.video ? (s.video.start_seconds == null ? "本节视频" : "视频 " + s.video.start_seconds + " 秒") : "PDF 跟课";
    el("location").textContent = pos + " · " + s.source.source_id + (s.source.pdf_page ? " · 物理第 "+s.source.pdf_page+" 页" : "");
    el("cite").textContent = s.source.filename + (s.source.pdf_page ? "\n物理第 "+s.source.pdf_page+" 页" : "")+"\nSHA-256 "+s.source.sha256;
  }
  el("page").hidden = !s.page_image;
  if (s.page_image) {
    const src = base + "/page/" + s.page_image + "?epoch=" + encodeURIComponent(s.access_epoch);
    el("material").alt = s.source.filename + "，物理第 " + s.source.pdf_page + " 页";
    if (el("material").getAttribute("src") !== src) el("material").src = src;
  } else el("material").removeAttribute("src");
  const list = el("cards");
  const old = new Map([...list.children].map(n => [n.dataset.id,n]));
  const chartTask = s.cards.some(c=>c.id==="training-chart") && s.cards.some(c=>c.id==="task");
  const ordered = chartTask ? s.cards : [...s.cards.filter(c=>pinned.has(c.id)), ...s.cards.filter(c=>!pinned.has(c.id))];
  ordered.forEach((card, index) => {
    let n = old.get(card.id);
    if (!n) {
      n = document.createElement("section"); n.dataset.id = card.id;
      const header = document.createElement("div"), h = document.createElement("h2"), b = document.createElement("button");
      b.type = "button";
      b.onclick = () => {
        if (pinned.has(card.id)) pinned.delete(card.id); else pinned.add(card.id);
        applyPin(n, b, card.id);
        if (active) draw(active);
      };
      header.append(h,b); n.append(header,document.createElement("p"));
    }
    const kind = ({handout:"Original handout", suggestion:"Writing suggestion",
      template:"Template", example:"Example", rewrite:"Revision"})[card.kind];
    n.querySelector("h2").textContent = kind ? kind + " · " + card.title : card.title;
    const p = n.querySelector(":scope > p");
    if (p.textContent !== card.body) p.replaceChildren(...wordNodes(card.body, card.id));
    let frame = n.querySelector("iframe");
    if (card.figure) {
      if (!frame) {
        frame = document.createElement("iframe");
        frame.setAttribute("sandbox","allow-scripts");
        frame.addEventListener("load", () => {
          frame.dataset.loaded = frame.getAttribute("src");
          revealChartTask();
        });
        p.before(frame);
      }
      frame.title = card.title;
      const src = base + "/figure/" + card.figure + "?epoch=" + encodeURIComponent(s.access_epoch);
      if (frame.getAttribute("src") !== src) {
        delete frame.dataset.rendered;
        delete frame.dataset.loaded;
        frame.src = src;
      }
    } else if (frame) frame.remove();
    let flow=n.querySelector(".correction-flow");
    if (card.corrections || card.original_text) {
      if (!flow) {
        flow=document.createElement("section");
        flow.className="correction-flow";
        flow.setAttribute("aria-label","本轮逐项纠错");
      }
      drawCorrections(flow, card);
      if (p.nextElementSibling !== flow) p.after(flow);
      if (frame && flow.nextElementSibling !== frame) flow.after(frame);
    } else if (flow) flow.remove();
    let proof = n.querySelector(".reading-evidence");
    if (card.reading_evidence?.length || card.template) {
      if (!proof) {
        proof = document.createElement("aside");
        proof.className = "reading-evidence";
        n.append(proof);
      }
      const version = JSON.stringify([card.reading_evidence, card.template]);
      if (proof.dataset.version !== version) {
        proof.replaceChildren();
        for (const entry of card.reading_evidence || []) readingEvidence(proof, card.id, entry);
        if (card.template) {
          const t = card.template;
          proof.append("Template v" + t.version + " · " + t.part + "/" + t.total + " · " + t.applies_when + " · " + t.avoid_when);
        }
        proof.dataset.version = version;
      }
    } else if (proof) proof.remove();
    let link=n.querySelector("a");
    if (card.href && /^https:\/\/www\.bilibili\.com\/video\/BV[a-zA-Z0-9]+\/(?:\?(?:p=\d+|t=\d+)(?:&t=\d+)?)?$/.test(card.href)) {
      if (!link) {link=document.createElement("a");link.target="_blank";link.rel="noopener noreferrer";n.append(link);}
      link.href=card.href;link.textContent=card.link_label;
    } else if (link) link.remove();
    const pinButton = n.querySelector(":scope > div > button");
    applyPin(n,pinButton,card.id);
    pinButton.hidden=ordered.length===1 || chartTask;
    if (list.children[index] !== n) list.insertBefore(n,list.children[index] || null);
    old.delete(card.id);
  });
  for (const [id,n] of old) { pinned.delete(id); n.remove(); }
  el("lesson").hidden = false; el("help").disabled = false;
  delete data.taskReady;
  revealChartTask();
  el("status").textContent = s.stage_label + " · 资料版本 " + s.revision;
  Object.assign(data,{revision:String(s.revision),entityKey:s.entity_key,sourceVersion:s.source_version,
    attemptId:s.attempt_id,accessEpoch:s.access_epoch,contentHash:s.content_hash,rendererVersion:s.micro||s.reference?"english-writing/2":"english-writing/1",readerTemplate:document.querySelector('meta[name="writing-release"]').content});
  markSidebarVersion(s);
}
function drawPractice(s) {
  observeFeedback = null;
  const panel = el("practice"), m = s.micro;
  function renderDraft(target, draft, anchor, fallback = "") {
    target.textContent = draft?.text || fallback;
    if (!draft || !anchor || anchor.draft_id !== draft.id || anchor.draft_sha256 !== draft.sha256) return;
    const chars = Array.from(draft.text);
    const end = anchor.offset + anchor.length;
    if (chars.slice(anchor.offset, end).join("") !== anchor.quote) return;
    const mark = document.createElement("mark");
    mark.textContent = anchor.quote;
    target.replaceChildren(chars.slice(0, anchor.offset).join(""), mark, chars.slice(end).join(""));
    return mark;
  }
  if (s.reference) {
    panel.hidden=false;panel.replaceChildren();
    const p=document.createElement("p");p.className="draft-reference";panel.append(p);
    const {draft, anchor} = s.reference;
    renderDraft(p, draft, anchor, "提交后在这里对照原稿。")?.scrollIntoView({block:"nearest"});
    return;
  }
  panel.hidden = !m;
  if (!m) { panel.replaceChildren(); return; }
  const previous = panel.querySelector("textarea");
  const retained = previous && panel.dataset.attempt === s.attempt_id &&
    previous.value !== previous.defaultValue ? previous.value : null;
  const hadFocus = previous === document.activeElement;
  panel.dataset.attempt = s.attempt_id;
  panel.replaceChildren();
  function append(parent, tag, value) {
    const node = document.createElement(tag);
    node.textContent = value;
    parent.append(node);
    return node;
  }
  const g=m.guided;
  const ids = g ? (g.feedback_seen ? [] : [g.outbound_id]) : m.pending_feedback_ids;
  const pending = new Set(Array.isArray(ids) ? ids.filter(id=>typeof id==="string" && id.trim()) : []);
  const items = new Map();
  function track(id, ...nodes) {
    // Never infer an event ID from the position or wording of a rendered message.
    if (pending.has(id)) items.set(id,items.has(id) ? null : nodes.map(trackText));
  }
  function watchItems(question) {
    if (!question && !items.size) return;
    const prompt=question && trackText(question);
    observeFeedback = {state:s,check(){
      if (busy || delivery?.sent || delivery?.sending) return;
      const visible=[];
      for (const id of pending) {
        const parts=items.get(id);
        // Inspect every part even when an earlier one is outside the current viewport.
        if (parts?.length && parts.map(displayed).every(Boolean)) visible.push(id);
      }
      if (prompt && displayed(prompt)) act("question_seen",null,visible);
      else if (visible.length) act("feedback_seen",null,visible);
    }};
    queueVisibilityCheck();
  }
  if (g) {
    append(panel,"p",({"needs_practice":"本点待练","ready_for_next":"本轮过关","paused":"已暂停","skipped_by_user":"已跳过"})[g.status]);
    if (g.feedback) track(g.outbound_id,append(panel,"p",g.feedback));
  }
  const message = append(panel,"p",m.prompt);
  message.className = "practice-prompt";
  if (m.goal) append(panel,"p",m.goal);
  if (m.source) {
    const link = append(panel,"a","回到原文 " + m.source.unit_id);
    link.href = m.source.href; link.target = "_blank"; link.rel = "noopener";
  } else if (m.source_status) append(panel,"p",m.source_status);
  if (m.phase === "skipped") { append(panel,"p","已跳过本次短写"); return; }
  const drafts = m.drafts, latest = drafts.at(-1), fb = m.feedback;
  const columns = append(panel,"div",""); columns.className = "practice-columns";
  const original = append(columns,"section",""), edit = append(columns,"section","");
  let select, excerpt;
  function showDraft(id, locate = false) {
    const d = drafts.find(row => row.id === id);
    if (!d) return;
    const mark = renderDraft(excerpt, d, fb?.anchor);
    if (!locate) return;
    if (mark) { mark.tabIndex=-1; mark.focus(); mark.scrollIntoView({block:"nearest"}); }
    else status.textContent="原句定位已失效";
  }
  if (latest) {
    const label=append(original,"label","稿件版本");
    select=append(label,"select","");
    drafts.forEach((d,i)=>{ const o=append(select,"option",i===0?"首稿":"修订 "+i);o.value=d.id; });
    select.value=m.selected_draft || fb?.anchor.draft_id || drafts[0].id;
    excerpt=append(original,"p",""); excerpt.className="draft-reference";
    select.onchange=()=>{showDraft(select.value);act("select_draft",select.value);};
    showDraft(select.value);
  }
  const status=append(edit,"p",""); status.setAttribute("role","status");
  function control(text,fn) { const b=append(edit,"button",text);b.type="button";b.onclick=fn;return b; }
  if (fb && !m.paused) {
    const direction=append(edit,"p",fb.direction);
    if (!g) track(fb.id,direction);
    control("定位原句",()=>{select.value=fb.anchor.draft_id;showDraft(select.value,true);act("locate",select.value);});
  }
  const label=append(edit,"label",latest?"我来改":"我的短写");
  const input=append(label,"textarea","");
  input.defaultValue=m.unsubmitted || latest?.text || "";input.value=retained ?? input.defaultValue;
  if (hadFocus) input.focus({preventScroll:true});
  let busy=false;
  async function act(kind, draftId, visible=[]) {
    if (busy || !live || active!==s) return;
    const automatic=kind==="question_seen" || kind==="feedback_seen";
    let receipt;
    if (automatic) {
      if (delivery?.sent || delivery?.sending || document.visibilityState!=="visible" ||
          (kind==="feedback_seen" && !visible.length)) return;
      // A lost response can hide a committed action. Never merge newly visible items into its retry.
      if (!delivery) delivery={kind, visible, action:crypto.randomUUID()};
      if ((delivery.kind==="question_seen" && kind!=="question_seen") ||
          !delivery.visible.every(id=>visible.includes(id))) return;
      receipt=delivery;
      kind=receipt.kind;
      visible=receipt.visible;
      receipt.sending=true;
    }
    busy=true;
    const payload={attempt_id:s.attempt_id,revision:s.revision,action_id:receipt?.action || crypto.randomUUID(),kind};
    if (draftId && kind!=="point_control") payload.draft_id=draftId;
    if (kind==="point_control") { payload.control=draftId; if(draftId==="explain")payload.text=input.value; }
    if (g && automatic && visible.includes(g.outbound_id)) payload.feedback_id=g.outbound_id;
    if (!g && kind==="feedback_seen") payload.feedback_ids=visible;
    if (g && ["question_seen","submit"].includes(kind)) {
      payload.question_id=g.question.id;payload.question_sha256=g.question.sha256;
    }
    if (["submit","accept"].includes(kind)) payload.base_draft=latest?.id??null;
    if (["save_draft","submit","help","pause","explain","request_example"].includes(kind)) payload.text=input.value;
    try {
      await read("micro-actions",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
      if (receipt) receipt.sent=true;
      if (!live || active!==s) return;
      if ("text" in payload) input.defaultValue=payload.text;
      if (!automatic) status.textContent="已保存";
      const next=await read("projection");
      if (live && active===s && next.attempt_id===s.attempt_id && next.revision>=s.revision) draw(next);
    } catch (_) {
      if (!automatic && live && active===s) status.textContent="未保存，请核对当前版本后重试";
    } finally {
      busy=false;
      if (receipt) receipt.sending=false;
    }
  }
  if (g) {
    label.firstChild.textContent="本题回答";
    input.defaultValue=m.unsubmitted || "";input.value=retained ?? input.defaultValue;
    const answering=g.enabled && g.status==="needs_practice" && !g.pending_response;
    input.disabled=!answering;
    if (!g.enabled) { append(edit,"p","逐点教学已关闭，原稿可回看。");return; }
    if (answering) {
      control("提交回答",()=>act("submit")).disabled=g.question.status!=="sent";
      control("请解释",()=>act("point_control","explain"));
      control("暂停",()=>act("point_control","pause"));control("跳过本点",()=>act("point_control","skip"));
    } else if (g.status==="paused" || g.status==="skipped_by_user") control("继续本点",()=>act("point_control","resume"));
    if (g.status!=="paused") watchItems(answering && g.question.status==="planned" ? message : null);
    if (g.pending_response) append(edit,"p","已提交，待本轮教练反馈");
    return;
  }
  if (m.paused) {
    input.disabled=true;
    if (select) select.disabled=true;
    control("继续",()=>act("resume"));
    return;
  }
  control(latest?"提交修订":"提交首稿",()=>act("submit"));control("保存草稿",()=>act("save_draft"));
  if (m.explanation_requested || m.example_requested) {
    status.textContent=m.example_requested ? "Example requested. Waiting for the tutor." : "Explanation requested. Waiting for the tutor.";
  } else if (m.hint_limit) {
    control("暂停",()=>act("pause"));
    control("直接讲解",()=>act("explain"));
    if (!fb?.has_example || fb.decision!=="pending") control("看一个例子",()=>act("request_example"));
  } else if (!fb) control("请给一个提示",()=>act("help"));
  if (!latest) control("跳过",()=>act("skip"));
  if (fb && fb.decision==="pending") {
    if (fb.has_example) control("看一个例子",()=>act("example"));
    if (fb.has_rewrite) control("查看建议",()=>act("rewrite"));
    if (m.exposed.some(e=>e.kind==="rewrite")) control("采纳这处建议",()=>act("accept"));
    control("暂不采用",()=>act("decline"));
  } else if (fb) append(edit,"p",({"accepted":"已采纳这处建议","declined":"已暂缓","self_revised":"已自行提交修订"})[fb.decision]);
  for (const e of m.exposed) track(e.id, append(edit,"p",e.text));
  const review=m.reviews.filter(r=>r.draft_id===latest?.id).at(-1);
  if (review) {
    const result=({met:"已达到",not_met:"仍需修改",unknown:"待核",not_applicable:"不适用"})[review.result];
    const title=append(edit,"p","本次目标 · "+result);
    const parts=[...review.findings.map(v=>append(edit,"p",v)),...review.language.map(v=>append(edit,"p","语言 · "+v))];
    if (result) track(review.id,title,...parts);
  }
  watchItems();
}
function applyPin(n,b,id) {
  const on = pinned.has(id); n.dataset.pinned = on ? "yes":"no";
  b.setAttribute("aria-pressed",String(on)); b.textContent = on ? "已固定":"固定";
}
async function lookupWord(unit, word, figure) {
  if (!active) return;
  try {
    await read("lookup-word",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({unit, word:word.replaceAll("’","'"),figure,epoch:active.access_epoch})});
  } catch (_) { el("status").textContent = "本次词卡未打开，请再点一次"; }
}
window.addEventListener("message", event => {
  const frequency = window.EnglishReadingFrequency?.isRequest(event.data);
  if (event.origin !== "null" || (!frequency && event.data?.type !== "english-lookup-word")) return;
  const frame = [...el("cards").querySelectorAll("iframe")].find(f =>
    f.contentWindow === event.source && f.getClientRects().length);
  const card = active?.cards.find(c => c.id === frame?.parentElement.dataset.id);
  if (!card?.figure) return;
  if (frequency) return window.EnglishReadingFrequency.reply(event);
  lookupWord(card.id,event.data.word,card.figure);
});
window.addEventListener("message", event => {
  const msg = event.data;
  if (event.origin !== "null" || msg?.type !== "english-figure-height" ||
      !Number.isSafeInteger(msg.height) || msg.height < 24 || msg.height > 24000) return;
  const frame = [...el("cards").querySelectorAll("iframe")].find(f=>f.contentWindow===event.source);
  if (frame) {
    frame.style.height = msg.height + "px";
    frame.dataset.rendered = frame.getAttribute("src");
    revealChartTask();
  }
});
async function refresh() {
  const g = generation;
  let previous = active;
  try {
    const r = await read("revision");
    if (generation !== g || previous !== active) return;
    if (!active || r.content_hash !== active.content_hash) {
      if (active && r.access_epoch !== active.access_epoch) clearLesson();
      previous=active;
      const s = await read("projection");
      if (generation !== g || previous !== active || s.revision<r.revision) return;
      draw(s);
      previous=active;
    }
    if (active.micro || active.reference || active.stage === "standby") { failures = 0; return; }
    const a = await read("actions");
    if (generation !== g || !active || a.access_epoch !== active.access_epoch || a.payload_revision !== active.revision) return;
    const last = a.actions.at(-1);
    el("delivery").textContent = last ? (last.status==="coach_read" ? "教练已读" : "已发送，待教练读取") : "";
    if (failures) el("status").textContent = active.stage_label + " · 资料版本 " + active.revision;
    failures = 0;
  } catch (_) {
    if (generation!==g || previous!==active) return;
    failures++; clearLesson(); el("status").textContent = "资料暂不可用，正在重新连接";
  } finally {
    if (live && generation === g) timer = setTimeout(refresh, failures ? 2500 : 800);
  }
}
el("help").onclick = async () => {
  const s = active; if (!s) return;
  const action = {session_id:s.session_id,lesson_id:s.lesson_id,payload_revision:s.revision,access_epoch:s.access_epoch,
    action_id:crypto.randomUUID(),kind:"request_explanation"};
  try {
    const r = await read("actions",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(action)});
    if (active === s) el("delivery").textContent = r.status === "coach_read" ? "教练已读" : "已发送，待教练读取";
  } catch (_) { if (active === s) el("delivery").textContent="本节已更新，请重试"; }
};
for (const [id, step] of [["smaller",-0.1],["larger",0.1]]) el(id).onclick = () => {
  scale = Math.min(1.65,Math.max(.85,scale+step)); document.documentElement.style.setProperty("--scale",scale);
  queueVisibilityCheck();
};
window.addEventListener("pagehide",() => {live=false;generation++;clearTimeout(timer);clearLesson();});
window.addEventListener("pageshow",() => {live=true;generation++;clearTimeout(timer);refresh();});
