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
const pinned = new Set();
const practiceEditors = new WeakMap();
for (const type of ["compositionstart","compositionend"]) {
  document.addEventListener(type, event => {
    const editor = practiceEditors.get(event.target);
    if (editor) editor.composing = type === "compositionstart";
  });
}
function olderPractice(snapshot) {
  // Pause and resume rotate access_epoch but keep incrementing the same attempt's revision.
  return active?.micro && snapshot.attempt_id === active.attempt_id && snapshot.revision < active.revision;
}
function clearLesson() {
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
function drawCorrections(flow, card) {
  const version = JSON.stringify([card.original_text, card.corrections]);
  if (flow.dataset.version === version) return;
  flow.dataset.version = version;
  const list = document.createElement("ol");
  list.className = "correction-list";
  const controls = card.corrections.map((row, index) => {
    const item = document.createElement("li"), label = document.createElement("summary");
    const details = document.createElement("details"), pair = document.createElement("div");
    const before = document.createElement("span"), arrow = document.createElement("span");
    const after = document.createElement("b"), reason = document.createElement("p");
    details.id = `correction-${card.id}-${index}`;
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
    list.append(item);
    return details;
  });
  flow.replaceChildren();
  if (card.original_text) {
    const label = document.createElement("strong"), draft = document.createElement("p");
    label.textContent = "原句 · 点英文查词并朗读，点下划线看原因";
    draft.className = "correction-draft";
    const chars = Array.from(card.original_text);
    const marks = card.corrections.map((row, index) => ({row, details: controls[index]}));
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
  flow.append(list);
}
function draw(s) {
  const boundary = !active || s.lesson_id !== active.lesson_id || s.access_epoch !== active.access_epoch;
  if (boundary) clearLesson();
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
  const unpinned = s.cards.filter(c=>!pinned.has(c.id));
  const ordered = [...s.cards.filter(c=>pinned.has(c.id)), ...unpinned.filter(c=>c.figure), ...unpinned.filter(c=>!c.figure)];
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
    n.querySelector("h2").textContent = card.title;
    const p = n.querySelector(":scope > p");
    if (p.textContent !== card.body) p.replaceChildren(...wordNodes(card.body, card.id));
    let frame = n.querySelector("iframe");
    if (card.figure) {
      if (!frame) {
        frame = document.createElement("iframe");
        frame.setAttribute("sandbox","allow-scripts");
        p.before(frame);
      }
      frame.title = card.title;
      const src = base + "/figure/" + card.figure + "?epoch=" + encodeURIComponent(s.access_epoch);
      if (frame.getAttribute("src") !== src) frame.src = src;
    } else if (frame) frame.remove();
    let flow=n.querySelector(".correction-flow");
    if (card.corrections) {
      if (!flow) {
        flow=document.createElement("section");
        flow.className="correction-flow";
        flow.setAttribute("aria-label","本轮逐项纠错");
      }
      drawCorrections(flow, card);
      if (p.nextElementSibling !== flow) p.after(flow);
      if (frame && flow.nextElementSibling !== frame) flow.after(frame);
    } else if (flow) flow.remove();
    let link=n.querySelector("a");
    if (card.href && /^https:\/\/www\.bilibili\.com\/video\/BV[a-zA-Z0-9]+\/(?:\?(?:p=\d+|t=\d+)(?:&t=\d+)?)?$/.test(card.href)) {
      if (!link) {link=document.createElement("a");link.target="_blank";link.rel="noopener noreferrer";n.append(link);}
      link.href=card.href;link.textContent=card.link_label;
    } else if (link) link.remove();
    const pinButton = n.querySelector(":scope > div > button");
    applyPin(n,pinButton,card.id);
    pinButton.hidden=ordered.length===1;
    if (list.children[index] !== n) list.insertBefore(n,list.children[index] || null);
    old.delete(card.id);
  });
  for (const [id,n] of old) { pinned.delete(id); n.remove(); }
  el("lesson").hidden = false; el("help").disabled = false;
  el("status").textContent = s.stage_label + " · 资料版本 " + s.revision;
  Object.assign(data,{revision:String(s.revision),entityKey:s.entity_key,sourceVersion:s.source_version,
    attemptId:s.attempt_id,accessEpoch:s.access_epoch,contentHash:s.content_hash,rendererVersion:s.micro||s.reference?"english-writing/2":"english-writing/1",readerTemplate:document.querySelector('meta[name="writing-release"]').content});
  markSidebarVersion(s);
}
function drawPractice(s) {
  const panel = el("practice"), m = s.micro;
  if (s.reference) {
    panel.hidden=false;panel.replaceChildren();
    const p=document.createElement("p");p.className="draft-reference";panel.append(p);
    const d=s.reference.draft, a=s.reference.anchor;
    p.textContent=d?.text || "提交后在这里对照原稿。";
    if (d && a?.draft_id===d.id && a.draft_sha256===d.sha256) {
      const chars=Array.from(d.text);
      if (chars.slice(a.offset,a.offset+a.length).join("")===a.quote) {
        const mark=document.createElement("mark");mark.textContent=a.quote;
        p.replaceChildren(document.createTextNode(chars.slice(0,a.offset).join("")),mark,document.createTextNode(chars.slice(a.offset+a.length).join("")));
        mark.scrollIntoView({block:"nearest"});
      }
    }
    return;
  }
  panel.hidden = !m;
  if (!m) { panel.replaceChildren(); return; }
  function append(parent, tag, value) {
    const node = document.createElement(tag);
    node.textContent = value;
    parent.append(node);
    return node;
  }
  // Refresh the text and controls around a live textarea without moving it or its ancestors.
  function slot(parent) {
    const node = append(parent,"div","");
    node.style.display = "contents";
    return node;
  }
  const g=m.guided, drafts=m.drafts, latest=drafts.at(-1), fb=m.feedback;
  const target=JSON.stringify([s.lesson_id,s.source_version,s.attempt_id,s.access_epoch,
    g?.question.id,g?.question.sha256,latest?.id,latest?.sha256,fb?.id]);
  let editor=practiceEditors.get(panel.querySelector("textarea"));
  if (editor?.target!==target || m.phase==="skipped") {
    panel.replaceChildren();
    editor={target, intro:slot(panel)};
  }
  const {intro}=editor;
  intro.replaceChildren();
  if (g) {
    append(intro,"p",({"needs_practice":"本点待练","ready_for_next":"本轮过关","paused":"已暂停","skipped_by_user":"已跳过"})[g.status]);
    if (g.feedback) append(intro,"p",g.feedback);
  }
  const message = append(intro,"p",m.prompt);
  message.className = "practice-prompt";
  if (m.goal) append(intro,"p",m.goal);
  if (m.source) {
    const link = append(intro,"a","回到原文 " + m.source.unit_id);
    link.href = m.source.href; link.target = "_blank"; link.rel = "noopener";
  } else if (m.source_status) append(intro,"p",m.source_status);
  if (m.phase === "skipped") { append(intro,"p","已跳过本次短写"); return; }
  const saved=m.unsubmitted || (g ? "" : latest?.text) || "";
  if (!editor.input) {
    const columns = append(panel,"div",""); columns.className = "practice-columns";
    editor.original=append(columns,"section","");
    const column=append(columns,"section","");
    editor.details=slot(column);
    const label=append(column,"label",g ? "本题回答" : latest ? "我来改" : "我的短写");
    editor.input=append(label,"textarea","");
    editor.input.value=saved;
    editor.edit=slot(column);
    practiceEditors.set(editor.input,editor);
  }
  const {original,details,edit,input}=editor;
  original.replaceChildren(); details.replaceChildren(); edit.replaceChildren();
  // Polling can overtake a save even when the user has erased the sent text.
  const sent=editor.request?.text;
  if (!editor.composing && input.value===input.defaultValue &&
      (sent===undefined || input.value===sent) && input.value!==saved) input.value=saved;
  if (input.defaultValue!==saved) input.defaultValue=saved;
  let select, excerpt;
  function showDraft(id, locate = false) {
    const d = drafts.find(row => row.id === id);
    if (!d) return;
    excerpt.replaceChildren();
    const a = fb?.anchor;
    if (a && a.draft_id === d.id && a.draft_sha256 === d.sha256) {
      const chars = Array.from(d.text);
      const quote = chars.slice(a.offset,a.offset+a.length).join("");
      if (quote === a.quote) {
        excerpt.append(document.createTextNode(chars.slice(0,a.offset).join("")));
        const mark = append(excerpt,"mark",quote);
        excerpt.append(document.createTextNode(chars.slice(a.offset+a.length).join("")));
        if (locate) { mark.tabIndex=-1; mark.focus(); mark.scrollIntoView({block:"nearest"}); }
        return;
      }
    }
    excerpt.textContent=d.text;
    if (locate) status.textContent="原句定位已失效";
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
  const status=append(details,"p",""); status.setAttribute("role","status");
  function control(text,fn,parent=edit) { const b=append(parent,"button",text);b.type="button";b.onclick=fn;return b; }
  if (fb) {
    append(details,"p",fb.direction);
    control("定位原句",()=>{select.value=fb.anchor.draft_id;showDraft(select.value,true);act("locate",select.value);},details);
  }
  async function act(kind, draftId) {
    if (editor.request) return;
    const payload={attempt_id:s.attempt_id,revision:s.revision,action_id:crypto.randomUUID(),kind};
    if (draftId && kind!=="point_control") payload.draft_id=draftId;
    if (kind==="point_control") { payload.control=draftId; if(draftId==="explain")payload.text=input.value; }
    if (g && ["question_seen","feedback_seen"].includes(kind) && g.outbound_id) payload.feedback_id=g.outbound_id;
    if (g && ["question_seen","submit"].includes(kind)) {
      payload.question_id=g.question.id;payload.question_sha256=g.question.sha256;
    }
    if (["submit","accept"].includes(kind)) payload.base_draft=latest?.id??null;
    if (["save_draft","submit","help"].includes(kind)) payload.text=input.value;
    editor.request=payload;
    const owner=generation;
    const current=()=>live && generation===owner && active?.attempt_id===s.attempt_id &&
      active.access_epoch===s.access_epoch && panel.querySelector("textarea")===input;
    try {
      await read("micro-actions",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
      if (!current()) return;
      if (payload.text !== undefined && active.revision===s.revision) input.defaultValue=payload.text;
      status.textContent=input.value===input.defaultValue ? "已保存" : "新修改尚未保存";
      const next=await read("projection");
      if (current() && next.attempt_id===s.attempt_id && next.revision>active.revision) draw(next);
    } catch (_) { status.textContent="未保存，请核对当前版本后重试"; }
    finally { editor.request=null; }
  }
  if (g) {
    const answering=g.enabled && g.status==="needs_practice" && !g.pending_response;
    input.disabled=!answering;
    if (!g.enabled) { append(edit,"p","逐点教学已关闭，原稿可回看。");return; }
    if (answering) {
      control("提交回答",()=>act("submit")).disabled=g.question.status!=="sent";
      if (g.question.status==="planned") requestAnimationFrame(()=>{
        if (live && active===s && document.visibilityState==="visible" && message.getClientRects().length) act("question_seen");
      });
      control("请解释",()=>act("point_control","explain"));
      control("暂停",()=>act("point_control","pause"));control("跳过本点",()=>act("point_control","skip"));
    } else if (g.status==="paused" || g.status==="skipped_by_user") control("继续本点",()=>act("point_control","resume"));
    if (g.outbound_id && !g.feedback_seen && (g.question.status!=="planned" || !answering)) requestAnimationFrame(()=>{
      if (live && active===s && document.visibilityState==="visible" && panel.getClientRects().length) act("feedback_seen");
    });
    if (g.pending_response) append(edit,"p","已提交，待本轮教练反馈");
    return;
  }
  control(latest?"提交修订":"提交首稿",()=>act("submit"));control("保存草稿",()=>act("save_draft"));
  if (!fb) control("请给一个提示",()=>act("help"));
  if (!latest) control("跳过",()=>act("skip"));
  if (fb && fb.decision==="pending") {
    if (fb.has_example) control("看一个例子",()=>act("example"));
    if (fb.has_rewrite) control("查看建议",()=>act("rewrite"));
    if (m.exposed.some(e=>e.kind==="rewrite")) control("采纳这处建议",()=>act("accept"));
    control("暂不采用",()=>act("decline"));
  } else if (fb) append(edit,"p",({"accepted":"已采纳这处建议","declined":"已暂缓","self_revised":"已自行提交修订"})[fb.decision]);
  for (const e of m.exposed) append(edit,"p",e.text);
  const review=m.reviews.filter(r=>r.draft_id===latest?.id).at(-1);
  if (review) {
    append(edit,"p","本次目标 · "+({met:"已达到",not_met:"仍需修改",unknown:"待核",not_applicable:"不适用"})[review.result]);
    review.findings.forEach(v=>append(edit,"p",v));review.language.forEach(v=>append(edit,"p","语言 · "+v));
  }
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
  if (frame) frame.style.height = msg.height + "px";
});
// Only park an identified course or standby page. Editors and draft mirrors keep their own lifecycle.
let parked = null, helpReceipts = 0;
const loadingStatus = el("status").textContent;
function followCourseVisibility() {
  if (!live) return;
  if (document.hidden) {
    if (!parked) {
      if (!active || active.micro || active.reference || !["course","standby"].includes(active.stage)) return;
      parked = {previous:active, waiting:false};
      active = null; // A parked iframe must not retain lookup or action authority.
      el("lesson").style.visibility = "hidden";
      el("lesson").inert = true;
      el("status").textContent = loadingStatus;
      for (const key of Object.keys(data)) delete data[key];
      if (sidebarView) document.title = originalPageTitle;
    }
    if (parked.waiting) return;
    parked.waiting = true;
    generation++;
    clearTimeout(timer);
  } else if (parked?.waiting) {
    parked.waiting = false;
    refresh();
  }
}
function finishCoursePause() {
  if (!parked) return;
  parked = null;
  el("lesson").style.visibility = "";
  el("lesson").inert = false;
}
async function refresh() {
  if (parked?.waiting) return;
  const g = generation;
  let resumed = false;
  try {
    const r = await read("revision");
    if (generation !== g || olderPractice(r)) return;
    if (!active || r.content_hash !== active.content_hash) {
      if (active && r.access_epoch !== active.access_epoch) clearLesson();
      let s = await read("projection");
      if (generation !== g || olderPractice(s)) return;
      if (parked) {
        if (document.hidden) return followCourseVisibility();
        const scope = ["entity_key","source_version","attempt_id","access_epoch"];
        if (s.entity_key !== base.split("/").at(-1) || !Number.isSafeInteger(s.revision) || s.revision < 1 ||
            s.revision !== r.revision || [...scope,"content_hash"].some(k =>
              typeof s[k] !== "string" || !s[k] || s[k] !== r[k])) throw Error("unverified course");
        // Reuse pins and scroll position only within the verified non-editing scope.
        if (!s.micro && !s.reference && scope.every(k => s[k] === parked.previous?.[k])) {
          active = parked.previous;
          // Preserve the identity checked by pending help receipts only for an identical lesson.
          resumed = s.content_hash === active.content_hash && JSON.stringify(s) === JSON.stringify(active);
          if (resumed) s = active;
        }
      }
      draw(s);
      if (resumed && parked.help) el("delivery").textContent = parked.help;
      finishCoursePause();
      if (document.hidden) followCourseVisibility();
      if (parked) return;
    }
    if (active.micro || active.reference || active.stage === "standby") { failures = 0; return; }
    const receipts = helpReceipts;
    const a = await read("actions");
    if (generation !== g || receipts !== helpReceipts || !active ||
        a.access_epoch !== active.access_epoch || a.payload_revision !== active.revision) return;
    const last = a.actions.at(-1);
    if (last || !resumed) el("delivery").textContent = last ? (last.status==="coach_read" ? "教练已读" : "已发送，待教练读取") : "";
    if (failures) el("status").textContent = active.stage_label + " · 资料版本 " + active.revision;
    failures = 0;
  } catch (_) {
    if (generation !== g) return;
    if (parked) parked.previous = null;
    failures++; clearLesson(); el("status").textContent = "资料暂不可用，正在重新连接";
  } finally {
    if (live && generation === g) timer = setTimeout(() => { if (generation === g) refresh(); }, failures ? 2500 : 800);
  }
}
function showHelpReceipt(s, message) {
  if (active === s) { helpReceipts++; el("delivery").textContent = message; }
  else if (parked?.previous === s) parked.help = message;
}
el("help").onclick = async () => {
  const s = active; if (!s) return;
  const action = {session_id:s.session_id,lesson_id:s.lesson_id,payload_revision:s.revision,access_epoch:s.access_epoch,
    action_id:crypto.randomUUID(),kind:"request_explanation"};
  try {
    const r = await read("actions",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(action)});
    showHelpReceipt(s, r.status === "coach_read" ? "教练已读" : "已发送，待教练读取");
  } catch (_) { showHelpReceipt(s, "本节已更新，请重试"); }
};
for (const [id, step] of [["smaller",-0.1],["larger",0.1]]) el(id).onclick = () => {
  scale = Math.min(1.65,Math.max(.85,scale+step)); document.documentElement.style.setProperty("--scale",scale);
};
window.addEventListener("pagehide",() => {live=false;generation++;clearTimeout(timer);clearLesson();finishCoursePause();});
window.addEventListener("pageshow",() => {
  live=true;
  if (parked) return followCourseVisibility();
  generation++;clearTimeout(timer);refresh();
});
document.addEventListener("visibilitychange", followCourseVisibility);
