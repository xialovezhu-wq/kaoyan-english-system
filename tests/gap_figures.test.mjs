// Run the shipped click and tab handlers on synthetic controls, without a browser, network or lesson.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import vm from "node:vm";

const script = name => new vm.Script(readFileSync(new URL("../english_pipeline/article_web/" + name, import.meta.url), "utf8"));
const frequency = script("reading-frequency.js"), reader = script("reader.js");

class Element {
  constructor(tag, parent, ...selectors) {
    this.tag = tag; this.parentElement = parent; this.selectors = [tag, ...selectors];
    this.children = []; this.dataset = {}; this.attrs = {}; this.listeners = {};
    this.isConnected = true; this.textContent = "";
    this.classList = {add(){}, toggle(){}};
    this.contentWindow = {postMessage: msg => {this.sent = msg;}};
  }
  append(...items) { for (const item of items) {item.parentElement = this; this.children.push(item);} }
  get childElementCount() {return this.children.length;}
  replaceChildren(...items) {this.children = []; this.append(...items);}
  setAttribute(name, value) {this.attrs[name] = value;}
  getClientRects() {return this.isConnected ? [{}] : [];}
  addEventListener(type, fn) {this.listeners[type] = fn;}
  matches(selector) {return selector.split(",").some(part => this.selectors.includes(part.trim()));}
  closest(selector) {return this.matches(selector) ? this : this.parentElement?.closest(selector) ?? null;}
  querySelector() {return null;}
  querySelectorAll() {return [];}
  after(panel) {this.next = panel; panel.previous = this;}
  remove() {this.isConnected = false; if (this.previous) this.previous.next = null;}
}

function fixture() {
  const events = {}, messages = [], nodes = new Map();
  const parent = {postMessage: msg => messages.push(msg)};
  const on = (kind, fn) => {events[kind] = fn;};
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, new Element("div"));
    return nodes.get(id);
  };
  const context = vm.createContext({
    Element, URLSearchParams, location:{pathname:"/english/a/SYN-READ",hash:""}, history:{},
    document:{addEventListener:on, createElement:t => new Element(t), getElementById:get, querySelectorAll:()=>[]},
    addEventListener:on, setTimeout:()=>1, clearTimeout(){}, parent,
    matchMedia:()=>({addEventListener(){}}),
  });
  context.window = context;
  return {context, events, messages, get, answer(entries) {
    events.message({source:parent, data:{id:messages.at(-1).id, type:"english-reading-frequency-result",entries}});
  }};
}
const chunkSelector = '[data-node-id][lang="en"]';
const hit = (form, hits, years) => ({form, hits, years});
const label = node => [node.textContent, ...node.children.map(label)].join(" ");

test("counts remain next to each clicked word or phrase across different diagram cells", () => {
  const {context, events, messages, answer} = fixture();
  frequency.runInContext(context);
  const column = new Element("section", null, ".lesson-columns");
  const unrelated = new Element("div", column, "[data-structure]");
  column.querySelector = () => unrelated;
  let prior;
  for (const selector of [".viz-tile", ".sentence-inline", ".sentence-part", ".sentence-detail-header",
                          ".point-header", ".contrast-card", "h4", "p"]) {
    const cell = new Element("div", column, selector);
    const chunk = new Element("span", cell, chunkSelector);
    chunk.textContent = "silver cranes";
    const word = new Element("span", chunk, ".lookup-word");
    word.dataset.word = "cranes";
    events.click({target:word});
    assert.deepEqual([...messages.at(-1).forms], ["cranes", "silver cranes"]);
    answer([hit("cranes",4,{2010:1,2026:3}),hit("silver cranes",1,{2026:1})]);
    assert.equal(unrelated.next, undefined);
    assert.ok(cell.next, "counts should follow " + selector);
    assert.match(label(cell.next), /2010–2026.*cranes · 原样 4 次.*2010 年 1 次、2026 年 3 次.*silver cranes · 原样 1 次/);
    if (prior) assert.equal(prior.isConnected,false);
    prior = cell.next;
  }
  events.keydown({key:"Escape"});
  assert.equal(prior.isConnected,false);
});

test("a selected tile survives replacement of its inner word and rejects mismatched totals", () => {
  const {context, events, messages, answer} = fixture();
  frequency.runInContext(context);
  const tile = new Element("button", null, ".viz-tile", chunkSelector);
  tile.textContent = "silver cranes";
  const removed = new Element("span", null, ".lookup-word");
  removed.dataset.word = "cranes"; removed.isConnected = false;
  events.click({target:removed, composedPath:()=>[removed,tile]});
  assert.deepEqual([...messages.at(-1).forms], ["cranes","silver cranes"]);
  answer([hit("cranes",9,{2010:1,2012:1}),hit("silver cranes",0,{})]);
  assert.match(label(tile.next), /cranes · 词频暂不可用.*silver cranes · 原样 0 次.*暂无命中年份/);
  events.click({target:tile,detail:0});
  assert.deepEqual([...messages.at(-1).forms],["silver cranes"]);
  answer([hit("silver cranes",2,{2009:1,2011:1})]);
  assert.match(label(tile.next), /词频暂不可用/);
});

test("question tabs open in source order and the selected figure receives the full graph view", () => {
  const {context} = fixture();
  reader.runInContext(context);
  const item = {id:"Q21", tabs:{D:"four",A:"one",STEM:"question",C:"three",B:"two"}, active_tab:"B", tab_revision:8,
    blocks:["A","B"].map(tab=>({id:tab,tab,figure:"figure-"+tab,role:"question_language",actor:"assistant",label:"language"}))};
  context.item = item;
  const row = vm.runInContext('meta={revision:8,access_epoch:"fixture"}; ui={tabs:{},tabRevisions:{}}; paintRow(item); rows.get(item.id)',context);
  for (const bar of [row.tabs,row.noteTabs]) {
    assert.deepEqual(bar.children.map(b=>b.dataset.tab), ["STEM","A","B","C","D"]);
    assert.deepEqual(bar.children.filter(b=>b.attrs["aria-pressed"]==="true").map(b=>b.dataset.tab), ["B"]);
  }
  assert.equal(row.original.textContent,"two");
  assert.equal(row.blocks.get("A").node.hidden,true);
  const frame = row.blocks.get("B").node.children[0];
  frame.listeners.load();
  assert.equal(frame.sent.type,"english-reading-view");
  assert.equal(frame.sent.view,"review");
  vm.runInContext('switchTab(rows.get(item.id), item, "A", false)',context);
  assert.equal(row.blocks.get("B").node.hidden,true);
  assert.equal(row.blocks.get("A").node.hidden,false);
  assert.equal(row.original.textContent,"one");
  vm.runInContext('switchTab(rows.get(item.id), item, "C", false)',context);
  assert.equal(row.contextLine.hidden,false);
  assert.equal(row.contextLine.textContent,"three");
  assert.ok([...row.blocks.values()].every(b=>b.node.hidden));
});

test("frequency output is not treated as a new lookup word by the diagram observer", () => {
  const {context} = fixture();
  const {document} = context;
  document.head = new Element("head");
  document.body = new Element("body");
  document.documentElement = new Element("html");
  context.NodeFilter = {SHOW_TEXT:4, FILTER_ACCEPT:1, FILTER_REJECT:2};
  context.MutationObserver = class {observe(){}};
  document.createTreeWalker = (root, mask, filter) => {
    const candidates = root.children.filter(n => filter.acceptNode(n) === context.NodeFilter.FILTER_ACCEPT);
    return {nextNode(){this.currentNode = candidates.shift(); return this.currentNode;}};
  };
  script("figure-focus.js").runInContext(context);
  const words = new Element("div");
  words.append(new Element("text"),new Element("text"));
  const panel = new Element("div",words,".exam-reading-frequency");
  words.children[1].parentElement = panel;
  const visible = context.lookupTextNodes(words);
  assert.equal(visible.length,1);
  assert.equal(visible[0],words.children[0]);
});

test("a word outside an aligned phrase gets its own panel and cannot display another form's counts", () => {
  const {context, events, answer} = fixture();
  frequency.runInContext(context);
  const sentence = new Element("p", null, "p[data-sentence]");
  const word = new Element("button", sentence, ".lookup-word");
  word.dataset.word = "Cranes";
  events.click({target:word});
  answer([hit("cranes", 2, {2016:2})]);
  assert.match(label(word.next), /Cranes · 原样 2 次/);
  assert.equal(sentence.next, undefined);
  events.click({target:word});
  answer([hit("planes", 7, {2016:7})]);
  assert.match(label(word.next), /词频暂不可用/);
});
