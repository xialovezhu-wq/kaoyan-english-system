(() => {
  "use strict";

  const drafts = document.getElementById("review-draft-pane");
  const analysis = document.getElementById("review-analysis");
  if (!drafts || !analysis) return;

  const token = /[A-Za-z]+(?:['’-][A-Za-z]+)*/g;
  const wordOnly = /^[A-Za-z]+(?:['’-][A-Za-z]+)*$/;
  const status = document.createElement("p");
  status.className = "review-lookup-status";
  status.setAttribute("role", "status");
  const heading = document.getElementById("review-help");
  if (heading) heading.after(status);
  else drafts.prepend(status);

  for (const draft of drafts.querySelectorAll(".review-draft")) {
    const walker = document.createTreeWalker(draft, NodeFilter.SHOW_TEXT);
    const textNodes = [];
    while (walker.nextNode()) textNodes.push(walker.currentNode);
    for (const text of textNodes) {
      const value = text.data;
      const result = document.createDocumentFragment();
      let offset = 0;
      for (const word of value.matchAll(token)) {
        result.append(value.slice(offset, word.index));
        const control = document.createElement("span");
        control.className = "word-lookup review-pick";
        control.dataset.reviewWord = word[0];
        control.dataset.word = word[0];
        control.lang = "en";
        control.title = "查义并朗读";
        control.textContent = word[0];
        if (!text.parentElement.closest(".draft-mark")) {
          control.tabIndex = 0;
          control.setAttribute("role", "button");
        }
        result.append(control);
        offset = word.index + word[0].length;
      }
      if (offset) {
        result.append(value.slice(offset));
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
      const result = await fetch("/lookup-word", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({[scope]: unit, word: word.replaceAll("’", "'")})
      });
      if (!result.ok) throw new Error("lookup rejected");
    } catch {
      if (current === requestCount) status.textContent = "词卡或朗读暂不可用，请再点一次。";
    }
  }

  drafts.addEventListener("click", event => {
    const mark = event.target.closest(".draft-mark");
    const draft = event.target.closest(".review-draft:not([hidden])");
    const control = event.target.closest("[data-review-word]");
    const word = control?.dataset.reviewWord || mark?.textContent.trim();
    if (draft && word && wordOnly.test(word)) lookup("draft", draft.dataset.draft, word);
  });

  drafts.addEventListener("keydown", event => {
    const control = event.target.closest("[data-review-word][role=button]");
    if (control && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      control.click();
    }
  });

  analysis.addEventListener("click", event => {
    const card = event.target.closest("article[id]");
    if (!card || event.target.closest(".exam-reading-frequency")) return;
    const visual = event.target.closest('[data-node-id][lang="en"], .sentence-detail-title [lang="en"]');
    const label = visual?.textContent.trim();
    const word = event.detail ? wordAt(visual || event.target, event) : wordOnly.test(label || "") ? label : null;
    if (word) lookup("sentence", card.id, word);
  });
})();
