(() => {
  "use strict";
  const requestType = "english-reading-frequency";
  const answerType = "english-reading-frequency-result";
  const nativePage = location.pathname.startsWith("/english/");
  const inFigure = nativePage && window.parent !== window;
  const endpoint = nativePage ? "/english/reading-frequency" : "/reading-frequency";
  const letter = "\\p{Script=Latin}";
  const wordPattern = "(?:[A-Z][a-z]?\\.)+[A-Z][a-z]?\\.?|" + letter + "+(?:['’\\-]" + letter + "+)*";
  const words = text => [...text.matchAll(new RegExp(wordPattern, "gu"))];
  let current = null;
  let sequence = 0;
  if (inFigure) {
    // A frame's message address survives navigation. Give each document a
    // fresh starting point, keeping integer IDs and ample room to increment.
    let seed;
    try {
      seed = window.crypto?.getRandomValues?.(new Uint32Array(2));
    } catch {
      // Some frames expose the API but reject the call. Use the same fallback as when absent.
    }
    sequence = seed ? (seed[0] & 0xfffff) * 2 ** 32 + seed[1] : Math.floor(Math.random() * 2 ** 52);
  }

  function form(text) {
    const value = text.trim().replace(/^[("'“‘]+/u, "");
    const tokens = words(value);
    if (!tokens.length || tokens[0].index !== 0 || tokens.length > 16) return null;
    let end = 0;
    for (const token of tokens) {
      if (value.slice(end, token.index).trim()) return null;
      end = token.index + token[0].length;
    }
    if (!/^[.,:;!?，。；！？、)"'”’]*$/u.test(value.slice(end))) return null;
    const result = tokens.map(token => token[0].replaceAll("’", "'")).join(" ");
    return result.length <= 200 ? result : null;
  }

  function pointWord(control, event) {
    if (!event.detail) return null;
    const range = document.createRange();
    const text = document.createTreeWalker(control, NodeFilter.SHOW_TEXT);
    for (let node = text.nextNode(); node; node = text.nextNode()) {
      for (const word of words(node.textContent)) {
        range.setStart(node, word.index);
        range.setEnd(node, word.index + word[0].length);
        if ([...range.getClientRects()].some(rect =>
          rect.left <= event.clientX && event.clientX < rect.right &&
          rect.top <= event.clientY && event.clientY < rect.bottom)) return word[0];
      }
    }
    return null;
  }

  function anchorFor(control) {
    // Stay in the clicked cell, including nested example maps. The detail panel can
    // belong to a different word or disappear when this same tile is toggled off.
    const cell = control.closest(".viz-tile,.sentence-inline,.sentence-part,.sentence-detail-header,.point-header,.contrast-card,.exam-toggle,.review-word");
    if (cell) return cell;
    if (control.closest("p[data-sentence]")) return control;
    return control.closest("p,h4,h5,li,.word-entry,.review-chip") || control;
  }

  function node(tag, text, cls) {
    const element = document.createElement(tag);
    if (text) element.textContent = text;
    if (cls) element.className = cls;
    return element;
  }

  // Both endpoints echo exam_lexicon.key(form). Keep acronym spelling, including
  // periods, distinct from ordinary words such as “us” and “it”.
  const acronyms = new Set(("US USA UK UN EU AI DNA RNA GDP IT CEO BBC NHS FBI NASA WHO OECD IMF WTO " +
    "IBM MIT MBA MPA GM GPS PC TV ID IQ SAT ACT FDA EPA FCC SEC PR HR R&D").split(" "));

  function frequencyKey(requested) {
    // form() already normalized whitespace and apostrophes before dispatch.
    return requested.normalize("NFKC").split(" ").map(part =>
      acronyms.has(part.replaceAll(".", "")) ? part : part.toLowerCase().replaceAll("ß", "ss")
    ).join(" ");
  }

  function verifiedCounts(row, requested) {
    if (row?.form !== frequencyKey(requested) || !Number.isSafeInteger(row.hits) || row.hits < 0 ||
        Object.prototype.toString.call(row.years) !== "[object Object]") return null;
    let total = 0;
    for (const [year, hits] of Object.entries(row.years)) {
      if (!/^20(?:1[0-9]|2[0-6])$/.test(year) || !Number.isSafeInteger(hits) || hits < 1) return null;
      total += hits;
    }
    return total === row.hits ? row : null;
  }

  function paint(job, entries) {
    if (job !== current || !job.panel.isConnected) return;
    job.panel.replaceChildren(node("div", "英一阅读 A 正文 · 2010–2026", "exam-frequency-scope"));
    job.forms.forEach((requested, i) => {
      const row = Array.isArray(entries) ? verifiedCounts(entries[i], requested) : null;
      const item = node("div", "", "exam-frequency-entry");
      const label = job.forms.length > 1 ? (i === 0 ? "单词 " : "整组 ") : "";
      item.append(node("strong", label + requested + " · " + (row ? "原样 " + row.hits + " 次" : "词频暂不可用")));
      if (row) {
        const years = Object.entries(row.years).map(([year, hits]) => year + " 年 " + hits + " 次");
        item.append(node("div", years.join("、") || "暂无命中年份"));
      }
      job.panel.append(item);
    });
  }

  async function counts(forms) {
    return Promise.all(forms.map(async value => {
      try {
        const params = new URLSearchParams({form: value});
        const response = await fetch(endpoint + "?" + params, {cache: "no-store"});
        return response.ok ? await response.json() : null;
      } catch (_) {
        return null;
      }
    }));
  }

  function clear() {
    if (!current) return;
    current.panel.remove();
    clearTimeout(current.timeout);
    current = null;
  }

  function show(control, values) {
    const forms = [...new Set(values.map(v => typeof v === "string" && form(v)).filter(Boolean))];
    const anchor = anchorFor(control);
    clear();
    if (!forms.length || !anchor?.getClientRects().length) return;
    const panel = node("div", "正在查真题词频", "exam-reading-frequency");
    panel.setAttribute("role", "status");
    anchor.after(panel);
    const job = current = {id: ++sequence, panel, forms};
    if (inFigure) {
      job.timeout = setTimeout(() => paint(job, forms.map(() => null)), 2500);
      window.parent.postMessage({type: requestType, id: job.id, forms}, "*");
    } else {
      counts(forms).then(entries => paint(job, entries));
    }
  }

  document.addEventListener("click", event => {
    if (!(event.target instanceof Element) || event.target.closest(".exam-reading-frequency")) return;
    const word = event.target.closest(".lookup-word,.word-lookup,.word-form");
    const selector = '[data-node-id][lang="en"],.sentence-detail-title [lang="en"],.sentence-part [lang="en"]';
    // Selecting a diagram node may redraw the spelling before the event bubbles.
    const chunk = event.target.closest(selector) ||
      event.composedPath?.().find(el => el instanceof Element && el.isConnected && el.matches(selector));
    if (!word && !chunk) {
      clear();
      return;
    }
    const control = word?.isConnected === false ? chunk : word || chunk;
    if (!control) return clear();
    const picked = word ? word.dataset.word || word.textContent : pointWord(control, event);
    show(control, [picked, chunk?.textContent]);
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape") clear();
  });

  if (inFigure) {
    addEventListener("message", event => {
      if (event.source !== window.parent) return;
      if (event.data?.type === answerType && current?.id === event.data.id) {
        clearTimeout(current.timeout);
        paint(current, event.data.entries);
      } else if (event.data?.type === "english-focus-word") {
        const title = document.querySelector('.sentence-detail:not([hidden]) .word-entry[data-focus="true"] h4') ||
          document.querySelector('.sentence-detail:not([hidden]) .sentence-detail-title [lang="en"]');
        if (title) show(title, [event.data.form]);
      }
    });
  } else {
    window.EnglishReadingFrequency = {
      isRequest: data => data?.type === requestType,
      reply(event) {
        const {id, forms} = event.data;
        if (!Number.isSafeInteger(id) || !Array.isArray(forms) || forms.length < 1 || forms.length > 2 ||
            !forms.every(value => typeof value === "string" && form(value) === value)) return;
        counts(forms).then(entries => event.source?.postMessage({type: answerType, id, entries}, "*"));
      }
    };
  }
})();
