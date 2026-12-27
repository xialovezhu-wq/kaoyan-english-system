(() => {
  "use strict";
  const byId = id => document.getElementById(id);
  const source = byId("review-data");
  if (!source) return;
  const review = JSON.parse(source.textContent);
  const binding = document.documentElement.dataset.reviewBinding;
  const analysis = byId("review-analysis"), drafts = byId("review-draft-pane");
  const picker = byId("review-version"), details = byId("details"), explanation = byId("review-explanation");
  const channel = new BroadcastChannel("writing-review-" + binding);
  const session = JSON.stringify(["entity_key", "lesson_id", "source_version", "attempt_id", "access_epoch"]
    .map(key => review.scope[key]));
  const storageKey = "writing-review-view-" + location.pathname;
  const status = document.createElement("p");
  status.className = "review-lookup-status";
  status.setAttribute("role", "status");
  (byId("review-help")?.parentElement || document.querySelector("main")).append(status);

  let selected, expired = false, clickSequence = 0;
  function show(version, mark = null, sentence = null, locate = false) {
    if (!review.drafts.some(d => d.id === version)) return false;
    const cards = review.cards.filter(c => !c.draft_id || c.draft_id === version);
    const card = mark ? cards.find(c => c.corrections.some(r => r.id === mark)) :
      cards.find(c => c.id === sentence) || cards.find(c => c.corrections.length) || cards.at(-1);
    if (mark && !card) return false;
    const row = card?.corrections.find(r => r.id === mark) || card?.corrections[0];
    const versionChanged = selected?.version !== version;
    selected = {version, mark: row?.id || null, sentence: card?.id || null};
    if (analysis) {
      picker.value = version;
      for (const el of drafts.querySelectorAll(".review-draft")) el.hidden = el.dataset.draft !== version;
      const articles = analysis.querySelectorAll("article");
      for (const el of articles) {
        el.hidden = !!el.dataset.version && el.dataset.version !== version;
        el.toggleAttribute("data-selected", el.id === selected.sentence);
      }
      // A newly revealed map may not have received a ResizeObserver delivery yet.
      // Finish all visibility changes before measuring any of the new draft's diagrams.
      if (versionChanged) {
        for (const el of articles) {
          if (el.hidden) continue;
          for (const map of el.querySelectorAll(".sentence-map")) {
            if (map.getClientRects().length) map.dispatchEvent(new Event("writing-review-layout"));
          }
        }
      }
      for (const a of drafts.querySelectorAll(".draft-mark")) {
        if (a.hash === "#" + selected.mark) a.setAttribute("aria-current", "true");
        else a.removeAttribute("aria-current");
      }
      for (const button of analysis.querySelectorAll(".phrase-mark")) {
        if (button.dataset.correction === selected.mark) button.setAttribute("aria-current", "true");
        else button.removeAttribute("aria-current");
      }
      if (locate && card) {
        const anchor = row && !card.draft_id && !("offset" in row) ? byId("link-" + row.id) : byId(card.id);
        const top = anchor.getBoundingClientRect().top - analysis.getBoundingClientRect().top;
        analysis.scrollTop += top;
      }
      if (locate && mark) {
        // A repeated click must reach the detail pane even if the same row was already displayed.
        const interaction = Date.now() + "-" + ++clickSequence;
        byId("link-" + mark).dataset.interaction = interaction;
        channel.postMessage({...selected, interaction});
      } else channel.postMessage(selected);
    } else {
      details.hidden = !row;
      explanation.hidden = !!row;
      details.dataset.correction = selected.mark || "";
      byId("original").textContent = row?.original || "";
      byId("corrected").textContent = row?.replacement || "";
      byId("reason").textContent = row?.reason || "";
      explanation.dataset.sentence = selected.sentence || "";
      explanation.querySelector("h2").textContent = card?.title || pickerLabel(version);
      explanation.querySelector("p").textContent = card?.body || review.drafts.find(d => d.id === version).text;
      const evidence = byId("review-evidence");
      if (evidence) {
        evidence.textContent = (row || card)?.evidence_lines?.join("\n") || "";
        evidence.hidden = !evidence.textContent;
      }
      if (locate) scrollTo(0, 0);
    }
    return true;
  }
  function pickerLabel(version) {
    return review.drafts.find(d => d.id === version).label;
  }
  channel.onmessage = ({data}) => {
    if (expired) return;
    if (analysis && data.ready) channel.postMessage(selected);
    if (details && data.version && (data.interaction || data.mark !== selected.mark ||
        data.version !== selected.version || data.sentence !== selected.sentence)) {
      if (show(data.version, data.mark, data.sentence, true)) details.dataset.interaction = data.interaction || "";
    }
  };

  // Persist view coordinates and stable IDs only. Never save text, answers or a learning action.
  function capture() {
    const focus = document.activeElement;
    return {session, ...selected, page: [scrollX, scrollY], analysis: analysis?.scrollTop || 0,
      draft: drafts?.scrollTop || 0, focus: focus?.id || null,
      open: [...document.querySelectorAll("details.draft-reason[open]")].map(d => d.id)};
  }
  function restore(view) {
    if (!view || view.session !== session || !review.drafts.some(d => d.id === view.version)) return false;
    if (!show(view.version, view.mark, view.sentence)) show(view.version);
    for (const el of document.querySelectorAll("details.draft-reason")) el.open = view.open.includes(el.id);
    if (view.focus) byId(view.focus)?.focus({preventScroll: true});
    if (analysis) analysis.scrollTop = view.analysis;
    if (drafts) drafts.scrollTop = view.draft;
    scrollTo(...view.page);
    return true;
  }
  function switchDraft(version) {
    if (!picker || !review.drafts.some(d => d.id === version)) return false;
    picker.value = version;
    picker.dispatchEvent(new Event("change"));
    return picker.value === version;
  }
  const positions = new Map();
  picker?.addEventListener("change", () => {
    if (picker.value === selected.version) return;
    positions.set(selected.version, capture());
    const prior = positions.get(picker.value);
    if (!restore(prior)) {
      show(picker.value);
      analysis.scrollTop = drafts.scrollTop = 0;
    }
  });
  drafts?.addEventListener("click", event => {
    const anchor = event.target.closest(".draft-mark");
    if (anchor) {
      event.preventDefault();
      if (!event.isTrusted && !event.detail) event.stopPropagation?.();
      show(picker.value, anchor.hash.slice(1), null, true);
    }
  });

  analysis?.addEventListener("click", event => {
    const button = event.target.closest(".phrase-mark");
    if (!button) return;
    event.preventDefault();
    if (!event.isTrusted && !event.detail) event.stopPropagation?.();
    show(picker.value, button.dataset.correction, null, true);
  });

  const token = /[A-Za-z]+(?:['’-][A-Za-z]+)*/g;
  const wordOnly = /^[A-Za-z]+(?:['’-][A-Za-z]+)*$/;
  for (const draft of drafts?.querySelectorAll(".review-draft") || []) {
    const walker = document.createTreeWalker(draft, NodeFilter.SHOW_TEXT);
    const textNodes = [];
    let wordIndex = 0;
    while (walker.nextNode()) textNodes.push(walker.currentNode);
    for (const text of textNodes) {
      const result = document.createDocumentFragment();
      let offset = 0;
      for (const match of text.data.matchAll(token)) {
        result.append(text.data.slice(offset, match.index));
        const control = document.createElement("span");
        control.className = "word-lookup review-pick";
        control.id = "word-" + draft.dataset.draft + "-" + wordIndex++;
        control.dataset.reviewWord = control.dataset.word = control.textContent = match[0];
        control.lang = "en";
        control.title = "Look up and pronounce";
        if (!text.parentElement.closest(".draft-mark")) {
          control.tabIndex = 0;
          control.setAttribute("role", "button");
        }
        result.append(control);
        offset = match.index + match[0].length;
      }
      if (offset) {
        result.append(text.data.slice(offset));
        text.replaceWith(result);
      }
    }
  }
  function wordAt(control, event) {
    const walker = document.createTreeWalker(control, NodeFilter.SHOW_TEXT);
    const bounds = document.createRange();
    while (walker.nextNode()) {
      const text = walker.currentNode;
      for (const word of text.data.matchAll(token)) {
        bounds.setStart(text, word.index);
        bounds.setEnd(text, word.index + word[0].length);
        if ([...bounds.getClientRects()].some(({left, top, right, bottom}) =>
          event.clientX >= left && event.clientX < right && event.clientY >= top && event.clientY < bottom)) {
          return word[0];
        }
      }
    }
    return null;
  }
  let requestCount = 0;
  async function lookup(scope, unit, word) {
    const current = ++requestCount;
    status.textContent = "";
    try {
      const result = await fetch("/lookup-word", {method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({binding, [scope]: unit, word: word.replaceAll("’", "'")})});
      if (!result.ok) throw new Error("lookup rejected");
    } catch {
      if (current === requestCount) status.textContent = "Word lookup is unavailable. Try again.";
    }
  }
  document.addEventListener("click", event => {
    const target = event.target;
    if (expired || target.closest(".exam-reading-frequency, [hidden]")) return;
    const draft = target.closest(".review-draft");
    const vocab = target.closest("[data-vocabulary-id]");
    const material = target.closest("[data-material]");
    const evidence = target.closest("[data-reading-evidence]");
    const owner = evidence && byId(evidence.dataset.readingEvidence);
    const item = target.closest(".draft-reason") || (owner?.classList?.contains("draft-reason") ? owner : null);
    const card = target.closest("article[id]");
    const proof = target.closest("#review-evidence");
    const detail = target.closest("#original, #corrected, #reason") || (proof && selected.mark);
    const note = target.closest("#review-explanation") || (proof && selected.sentence);
    if (!draft && !vocab && !item && !card && !detail && !note && !material) return;
    const picked = target.closest("[data-review-word]")?.dataset.reviewWord;
    const visual = target.closest('[data-node-id][lang="en"], .sentence-detail-title [lang="en"]');
    const label = visual?.textContent.trim();
    const word = picked || (event.detail ? wordAt(visual || target, event) : wordOnly.test(label || "") ? label : null);
    if (!word) return; // Programmatic redline checks must never pronounce a word.
    if (draft) lookup("draft", draft.dataset.draft, word);
    else if (vocab) lookup("vocabulary", vocab.dataset.vocabularyId, word);
    else if (item || detail) lookup("correction", item?.id || details.dataset.correction, word);
    else lookup("sentence", card?.id || material?.dataset.material || explanation.dataset.sentence, word);
  });
  drafts?.addEventListener("keydown", event => {
    const control = event.target.closest("[data-review-word][role=button]");
    if (control && !event.repeat && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      control.click();
    }
  });

  let saved;
  try {
    saved = JSON.parse(sessionStorage.getItem(storageKey));
    sessionStorage.removeItem(storageKey);
  } catch { /* Storage is optional. The display owner can still restore this view. */ }
  if (!restore(saved)) show(review.drafts[0].id);
  if (details) channel.postMessage({ready: true});
  window.WritingReview = Object.freeze({capture, restore, switchDraft});
  addEventListener("pagehide", () => {
    if (!expired) {
      try { sessionStorage.setItem(storageKey, JSON.stringify(capture())); } catch { /* optional */ }
    }
    channel.close();
  });
  async function refresh() {
    try {
      const response = await fetch("/health", {cache: "no-store"});
      const next = response.ok && (await response.json()).binding;
      if (!next || ["entity_key", "lesson_id", "source_version", "attempt_id"].some(k => next[k] !== review.scope[k])) {
        throw new Error("lesson expired");
      }
      if (expired || next.token !== binding) return location.reload();
      setTimeout(refresh, 1500);
    } catch {
      expired = true;
      channel.close();
      document.body.textContent = "This review is no longer available. Return to the current lesson.";
      setTimeout(refresh, 2500);
    }
  }
  setTimeout(refresh, 1500);
})();
