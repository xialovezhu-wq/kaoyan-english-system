const focusLayout = document.createElement("style");
focusLayout.textContent = `
html:not([data-view="detail"]) .fragment-context{display:none}
html[data-view="lesson"] .lesson-columns:not(.sentence-breakdown .lesson-columns) > .sentence-analysis > [data-structure],
html[data-view="detail"] .lesson-columns:not(.sentence-breakdown .lesson-columns) > .reading-feedback,
html[data-view="detail"] .lesson-columns:not(.sentence-breakdown .lesson-columns) > .sentence-analysis > :not(.sentence-detail),
html[data-view="detail"] .sentence-analysis > .sentence-detail > .sentence-detail-header > button{display:none!important}
html[data-view="detail"] .sentence-breakdown .sentence-detail-header > button{display:inline-block!important}
html[data-view="detail"] .lesson-columns.with-feedback{grid-template-columns:minmax(0,1fr)!important}
`;
document.head.append(focusLayout);
document.documentElement.dataset.view = "lesson";
window.addEventListener("message", event => {
  const msg = event.data;
  if (event.source !== window.parent) return;
  if (msg?.type === "english-reading-view" && ["lesson","detail","review"].includes(msg.view)) {
    document.documentElement.dataset.view = msg.view;
    return;
  }
  if (msg?.type !== "english-expand-node") return;
  const button = [...document.querySelectorAll(".sentence-node .viz-tile")]
    .find(el => el.dataset.nodeId === msg.node && !el.closest(".sentence-breakdown"));
  const detail = button && document.getElementById(button.getAttribute("aria-controls"));
  if (!detail) return;
  document.documentElement.dataset.view = "detail";
  const changed = button.getAttribute("aria-expanded") !== "true" || detail.hidden;
  if (changed) {
    button.click();
    if (!matchMedia("(prefers-reduced-motion: reduce)").matches)
      detail.animate([{opacity:0.78,transform:"translateY(3px)"},{opacity:1,transform:"none"}],
                     {duration:160,easing:"ease-out"});
  }
  let context = detail.querySelector(":scope > .fragment-context");
  if (!context) {
    context = document.createElement("p");
    context.className = "fragment-context";
    detail.firstElementChild.after(context);
  }
  const source = document.querySelector('script[type="application/json"][id$="-data"]');
  if (source && context.dataset.node !== msg.node) {
    const model = JSON.parse(source.textContent);
    const node = model.nodes.find(n => n.id === msg.node);
    const point = model.reading_feedback?.find(p => p.node === msg.node && p.kind === "structure");
    context.textContent = point?.correction || node?.note || node?.role || "";
    context.dataset.node = msg.node;
  }
  requestAnimationFrame(() => requestAnimationFrame(() => {
    if (detail.hidden || button.getAttribute("aria-expanded") !== "true") return;
    window.parent.postMessage({type:"english-node-expanded",request:msg.request,
      text:button.textContent,detailOnly:detail.getClientRects().length > 0 && !button.getClientRects().length},"*");
  }));
});

const wordStyle = document.createElement("style");
wordStyle.textContent = `
.lookup-word {appearance:none;font:inherit;color:inherit;border:0;background:transparent;
  margin:0;padding:0;cursor:pointer}
.lookup-word:hover,.lookup-word:focus-visible {text-decoration:underline;text-decoration-color:#438373}
`;
document.head.append(wordStyle);
const lookupScopes = 'p[data-sentence], .sentence-detail-title > [lang="en"], .sentence-vocabulary, .sentence-detail > .word-columns, .sentence-part, .point-comparison > p';
const inlineWordControls = 'p[data-sentence] [data-node-id], .sentence-node .viz-tile';
const protectedControls = 'button, a, summary, [role="button"]';
const wordPattern = /\/[^\s/]+\/|(?<![\p{Script=Latin}\p{Mark}\d])[A-Za-z]+(?:['’-][A-Za-z]+)*(?![\p{Script=Latin}\p{Mark}\d])/gu;

function lookupTextNodes(root, owner = null) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      const parent = node.parentElement;
      const control = parent.closest(protectedControls);
      return parent.closest('.lookup-word,.exam-reading-frequency') || (control && control !== owner)
        ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
    }
  });
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  return nodes;
}

function wrapLookupWords(nodes, inline = false) {
  let text = '';
  const segments = nodes.map(node => {
    const offset = text.length;
    text += node.data;
    return {node, offset, end: text.length};
  });
  for (const match of [...text.matchAll(wordPattern)].reverse()) {
    const [word] = match;
    if (word.startsWith('/') || word.length > 80) continue;
    const start = match.index;
    const end = start + word.length;
    const first = segments.find(segment => segment.end > start);
    const last = segments.find(segment => segment.end >= end);
    const range = document.createRange();
    range.setStart(first.node, start - first.offset);
    range.setEnd(last.node, end - last.offset);
    const target = document.createElement(inline ? 'span' : 'button');
    if (!inline) target.type = 'button';
    target.className = 'lookup-word';
    target.dataset.word = word.replaceAll('’', "'");
    target.append(range.extractContents());
    range.insertNode(target);
  }
}

function enableWordLookup() {
  for (const control of document.querySelectorAll(inlineWordControls)) {
    for (const node of lookupTextNodes(control, control)) wrapLookupWords([node], true);
  }
  for (const scope of document.querySelectorAll(lookupScopes)) {
    // A highlighted spelling may split one word across text and <strong>.
    for (const spelling of scope.querySelectorAll('.contrast-side > [lang="en"]')) {
      if (!spelling.querySelector('.lookup-word')) wrapLookupWords(lookupTextNodes(spelling));
    }
    for (const node of lookupTextNodes(scope)) wrapLookupWords([node]);
  }
}
document.body.addEventListener('click', event => {
  let word = event.target.closest('.lookup-word')?.dataset.word;
  if (!word && event.isTrusted && event.detail === 0 && event.target.matches(inlineWordControls)) {
    const words = event.target.querySelectorAll('.lookup-word');
    if (words.length === 1) word = words[0].dataset.word;
  }
  if (word) window.parent.postMessage({type:'english-lookup-word', word}, '*');
});
new MutationObserver(enableWordLookup).observe(document.body,{childList:true,subtree:true});
enableWordLookup();
