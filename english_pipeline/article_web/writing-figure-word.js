document.addEventListener("click", event => {
  const range = document.caretRangeFromPoint(event.clientX, event.clientY);
  if (!range || range.startContainer.nodeType !== Node.TEXT_NODE ||
      !event.target.contains(range.startContainer)) return;
  for (const match of range.startContainer.textContent.matchAll(/[A-Za-z]+(?:['’-][A-Za-z]+)*/g)) {
    if (range.startOffset >= match.index && range.startOffset <= match.index + match[0].length) {
      window.parent.postMessage({type:"english-lookup-word",word:match[0]},"*");
      break;
    }
  }
}, true);
