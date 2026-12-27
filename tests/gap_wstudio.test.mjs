// Exercise the real writing reader offline. No browser, network or device actions.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import vm from "node:vm";

const script = new vm.Script(readFileSync(new URL("../english_pipeline/article_web/writing.js", import.meta.url), "utf8"));

function reader() {
  const listeners = {}, elements = {}, frames = [], posts = [], requests = [], layout = new Map();
  const line = top => ({top,bottom:top+16,left:10,right:120,width:110,height:16});
  let next;
  const listen = (event, fn) => (listeners[event] ||= []).push(fn);
  const emit = (event, data) => (listeners[event] || []).forEach(fn => fn(data));
  class Element {
    constructor(tag) {
      this.tag = tag;
      this.dataset = {}; this.style = {}; this.attributes = {}; this.handlers = {};
      this.nodeType = 1; this.childNodes = [];
      if (tag === "iframe") this.contentWindow = {};
    }
    set textContent(value) {this.replaceChildren(String(value))}
    get textContent() {return this.childNodes.map(n=>n.textContent).join("")}
    get children() {return this.childNodes.filter(n=>n.nodeType===1)}
    get isConnected() {return elements.lesson?.contains(this) || false}
    contains(node) {return node===this || this.children.some(child=>child.contains(node))}
    get firstChild() {return this.childNodes[0]}
    get nextElementSibling() {
      const a = this.parentElement?.children || [];
      return a[a.indexOf(this)+1] || null;
    }
    append(...values) {
      for (const v of values) {
        const n = typeof v === "string" ? {nodeType:3,textContent:v} : v;
        n.remove?.(); n.parentElement=this; this.childNodes.push(n);
      }
    }
    insertBefore(node, target) {
      if (!target) return this.append(node);
      node.remove(); node.parentElement=this; this.childNodes.splice(this.childNodes.indexOf(target),0,node);
    }
    remove() {
      if (this.parentElement) this.parentElement.childNodes = this.parentElement.childNodes.filter(n=>n!==this);
      this.parentElement = null;
    }
    replaceChildren(...values) {for (const n of this.childNodes) n.parentElement=null; this.childNodes=[]; this.append(...values)}
    before(node) {this.parentElement.insertBefore(node,this)}
    after(node) {this.parentElement.insertBefore(node,this.nextElementSibling)}
    set src(value) {this.setAttribute("src",value)}
    getAttribute(k) {return this.attributes[k] ?? null}
    setAttribute(k,v) {this.attributes[k]=v}
    removeAttribute(k) {delete this.attributes[k]}
    addEventListener(k,fn) {this.handlers[k]=fn}
    getClientRects() {
      for (let n=this;n;n=n.parentElement) if (n.hidden) return [];
      if (this.tag==="p") return layout.get(this.textContent) ||
        [line(20+20*el("lesson").querySelectorAll("p").indexOf(this))];
      return [line(0)];
    }
    descendants() {return this.children.flatMap(c=>[c,...c.descendants()])}
    querySelectorAll(css) {
      if (css.startsWith(":scope > ")) {
        return css.slice(9).split(" > ").reduce((parents,tag)=>parents.flatMap(p=>p.children.filter(c=>c.tag===tag)),[this]);
      }
      const match=css.match(/^\[data-id="(.+?)"\]( iframe)?$/);
      if (match) {
        const item=this.children.find(c=>c.dataset.id===match[1]);
        return item ? match[2] ? item.querySelectorAll("iframe") : [item] : [];
      }
      return this.descendants().filter(n=>css[0] === "." ? n.className===css.slice(1) : n.tag===css);
    }
    querySelector(css) {return this.querySelectorAll(css)[0] || null}
  }
  const el = id=>elements[id] ||= new Element(id);
  el("source").append(new Element("summary"));
  el("footer").append(el("help"));
  el("lesson").append(el("practice"), el("coaching-material"));
  el("coaching-material").append(el("cards"));
  const document = {documentElement:el("html"), title:"Fixture", visibilityState:"visible", addEventListener:listen,
    getElementById:el, createElement:tag=>new Element(tag), createTextNode:textContent=>({nodeType:3,textContent}),
    createRange:()=>({selectNodeContents(n){this.node=n}, getClientRects(){return this.node.getClientRects()}}),
    elementFromPoint(x,y) {
      if (this.occluded) return el("overlay");
      return el("lesson").querySelectorAll("p").find(n=>n.getClientRects().some(
        rect=>rect.left<=x && x<rect.right && rect.top<=y && y<rect.bottom)) || null;
    },
    querySelector:()=>({content:"local"})};
  const response = value=>({ok:true,json:async()=>value});
  const context=vm.createContext({document, location:{pathname:"/lesson",hash:""}, addEventListener:listen,
    innerWidth:800, innerHeight:500, clearTimeout(){},
    getComputedStyle:node=>({visibility:"visible",display:"block",opacity:"1",...node.style}),
    Node:{ELEMENT_NODE:1}, requestAnimationFrame:fn=>frames.push(fn), crypto:{randomUUID:()=>"fixture-"+posts.length},
    fetch:(url,options)=>{
      if (url.endsWith("/projection")) return Promise.resolve(response(next));
      posts.push(JSON.parse(options.body));
      return new Promise((resolve,reject)=>requests.push({resolve,reject}));
    }});
  context.window=context;
  script.runInContext(context);
  function state(fields) {
    return {lesson_id:"lesson", attempt_id:"attempt", access_epoch:"epoch", revision:1, cards:[],
      stage:"guided", course:"Mock", section:"Section", goal:"", stage_label:"guided", ...fields};
  }
  return {show:fields=>context.draw(state(fields)), document, el, emit, posts, flush:()=>frames.splice(0).forEach(fn=>fn()),
          place:(text,...tops)=>layout.set(text,tops.map(line)),
          line:text=>el("practice").querySelectorAll("p").find(n=>n.textContent===text),
          async reply(fields) {
            next=state(fields);
            requests.shift().resolve(response({status:"saved"}));
            await new Promise(resolve=>setImmediate(resolve));
          },
          async reject() {
            requests.shift().reject(Error("receipt lost"));
            await new Promise(resolve=>setImmediate(resolve));
          },
          card:id=>el("cards").children.find(c=>c.dataset.id===id),
          click:label=>el("practice").querySelectorAll("button").find(b=>b.textContent===label).onclick()};
}

const material = {form:"make progress", scope:"2010–2026 · Reading A", exact:{hits:2,texts:1},
  with_word_forms:{hits:70,texts:68}, source:{year:2010,text_number:1,paragraph_number:2,quote:"Teams make progress."}};
const chart = {id:"training-chart", body:"Chart", title:"Data", figure:"figure-A"};
const task = {id:"task", body:"Write the first paragraph.", title:"Task"};
const micro = {prompt:"Question",drafts:[],exposed:[],reviews:[]};
const height = source=>({origin:"null",source,data:{type:"english-figure-height",height:240}});

test("repeatedMaterialAndCorrectionCounts", () => {
  const r=reader();
  const cards = [{id:"term",title:"Term",body:"make progress",reading_evidence:[material,material]},
    {id:"second",title:"Next",body:"make progress",reading_evidence:[material]},
    {id:"repair",title:"Review",body:"Change",original_text:"They move ahead.",corrections:[
      {id:"reason-fixed",offset:5,original:"move ahead",replacement:"make progress",reason:"Reason",label:"Label",
       reading_evidence:material,reading_example:{reference_id:"2010-1",paragraph_id:"P2",
         quote:"Teams make progress.",meaning_zh:"团队取得进步",writing_offset:5,writing_quote:"move ahead"}}]}];
  r.show({cards}); r.show({cards,revision:2});
  const text=r.el("cards").textContent;
  assert.equal(text.match(/Exact form 2 hits in 1 text/g).length,4);
  assert.equal(text.match(/Including inflections 70 hits in 68 texts/g).length,4);
  assert.equal(text.match(/2010–2026 · Reading A/g).length,4);
  assert.match(text,/2010 · Text 1 · ¶2/);
  assert.match(text,/团队取得进步 · 5 → move ahead/);
  assert.equal(r.card("repair").querySelector("details").id,"reason-fixed");
  assert.equal(r.card("repair").querySelector(".correction-mark").querySelector("button").getAttribute("aria-controls"),"reason-fixed");
});

test("chartTaskFollowsCurrentVisibleFigure", () => {
  const r=reader();
  r.show({cards:[chart,task]});
  const f = r.card("training-chart").querySelector("iframe");
  assert.equal(r.card("task").hidden,true);
  r.emit("message",height({}));
  f.handlers.load();
  assert.equal(r.card("task").hidden,true);
  r.document.visibilityState="hidden";
  r.emit("message",height(f.contentWindow));
  assert.equal(r.card("task").hidden,true);
  r.document.visibilityState="visible";r.emit("visibilitychange");
  assert.equal(r.card("task").hidden,false);
  assert.equal(r.el("html").dataset.taskReady,"true");
  r.show({access_epoch:"second",cards:[{...chart,figure:"figure-B"},task]});
  r.emit("message",height(f.contentWindow));
  assert.equal(r.card("task").hidden,true);
  const next=r.card("training-chart").querySelector("iframe");
  r.emit("message",height(next.contentWindow));
  assert.equal(r.card("task").hidden,true);
  next.handlers.load();
  assert.equal(r.card("task").hidden,false);
});

test("feedbackAcknowledgesOnlyVisibleIdsAndKeepsTyping", () => {
  const r=reader();
  r.show({micro});r.el("practice").querySelector("textarea").value="My unsaved text";
  const seen = {...micro, pending_feedback_ids:["feedback-1","example-2"],
    feedback:{id:"feedback-1",direction:"Feedback",decision:"pending"},
    exposed:[{id:"example-2",kind:"example",text:"Example"}]};
  r.document.visibilityState="hidden";
  r.show({revision:2,micro:seen}); r.flush();
  assert.equal(r.posts.length,0);
  r.show({revision:3,micro:seen});r.flush();
  r.document.visibilityState="visible";r.emit("visibilitychange");r.flush();
  assert.equal(r.el("practice").querySelector("textarea").value,"My unsaved text");
  assert.equal(r.posts.length,1);
  assert.deepEqual(r.posts[0].feedback_ids,seen.pending_feedback_ids);
  assert.equal(r.posts[0].kind,"feedback_seen");
  assert.equal("text" in r.posts[0],false);
});

test("only explicitly bound feedback on screen is acknowledged, including after scroll", async () => {
  const r=reader();
  const seen={...micro, pending_feedback_ids:["feedback-1","example-2","unknown","feedback-1"],
    feedback:{id:"feedback-1",direction:"Feedback",decision:"pending"},
    exposed:[{id:"example-2",kind:"example",text:"Example"},{kind:"help",text:"No event ID"}]};
  r.place("Example",720);
  r.show({micro:seen});r.flush();
  assert.deepEqual(r.posts.map(p=>p.feedback_ids),[["feedback-1"]]);
  r.emit("scroll");r.emit("resize");r.flush();
  assert.equal(r.posts.length,1);
  await r.reply({revision:2,micro:{...seen,pending_feedback_ids:["example-2","unknown"]}});
  r.flush();
  assert.equal(r.posts.length,1);
  r.place("Example",340);r.emit("scroll");r.flush();
  assert.deepEqual(r.posts.map(p=>p.feedback_ids),[["feedback-1"],["example-2"]]);
  assert.equal(r.posts[1].revision,2);
});

test("an assessment needs all its rendered lines, even when the user reads them in stages", () => {
  const r=reader();
  const review={id:"assessment",draft_id:"draft",result:"met",findings:["Strength","Next point"],language:["Tense"]};
  r.place("Next point",540);r.place("语言 · Tense",560);
  r.show({micro:{...micro,drafts:[{id:"draft",text:"Draft",sha256:"hash"}],
    reviews:[{...review,id:"older"},review],pending_feedback_ids:["assessment","older"]}});
  r.flush();assert.equal(r.posts.length,0);
  r.place("Strength",-200);r.place("Next point",300);r.emit("scroll");r.flush();
  assert.equal(r.posts.length,0);
  r.place("Next point",-20);r.place("语言 · Tense",300);r.emit("scroll");r.flush();
  assert.deepEqual(r.posts.map(p=>p.feedback_ids),[["assessment"]]);
});

test("wrapped text is credited only after every line is visible, and reflow resets partial coverage", () => {
  const r=reader();
  const pending={...micro,pending_feedback_ids:["long"],exposed:[{id:"long",kind:"help",text:"Long feedback"}]};
  r.place("Long feedback",420,450,480,510);
  r.show({micro:pending});r.flush();
  assert.equal(r.posts.length,0);
  r.place("Long feedback",-30,0,30);r.emit("resize");r.flush();
  assert.equal(r.posts.length,0);
  r.document.visibilityState="hidden";
  r.place("Long feedback",400,430,460);r.emit("scroll");r.flush();
  assert.equal(r.posts.length,0);
  r.document.visibilityState="visible";r.emit("visibilitychange");r.flush();
  assert.deepEqual(r.posts.map(p=>p.feedback_ids),[["long"]]);
});

test("a lost reply retries under the original action ID and a confirmed event is never resent", async () => {
  const r=reader();
  const seen={...micro,pending_feedback_ids:["one","two"],exposed:[
    {id:"one",kind:"help",text:"A hint"},{id:"two",kind:"example",text:"An example"}]};
  r.place("An example",650);
  r.show({micro:seen});r.flush();
  await r.reject();
  r.place("An example",340);
  r.emit("scroll");r.emit("scroll");r.flush();
  assert.equal(r.posts.length,2);
  assert.deepEqual(r.posts[1],r.posts[0]);
  await r.reply({revision:2,micro:{...seen,pending_feedback_ids:["two"]}});
  r.flush();
  assert.equal(r.posts.length,3);
  assert.deepEqual(r.posts[2].feedback_ids,["two"]);
  await r.reply({revision:3,micro:{...seen,pending_feedback_ids:[]}});
  r.emit("scroll");r.emit("visibilitychange");r.flush();
  assert.equal(r.posts.length,3);
});

test("an unknown, clipped, altered, hidden, or covered item produces no receipt", () => {
  for (const reason of ["missing","duplicate","clipped","text","opacity","visibility","overlay","gone",
                        "no-range","no-hit-test","no-rects","unmeasurable","pagehide"]) {
    const r=reader(), row={id:"help-1",kind:"help",text:"Hint"};
    const exposed=reason==="duplicate" ? [row,{...row,text:"Different"}] : [row];
    r.show({micro:{...micro,exposed,pending_feedback_ids:[reason==="missing" ? "other" : "help-1"]}});
    const n=r.line("Hint");
    if (reason==="clipped") r.place("Hint",490);
    if (reason==="text") n.textContent="Changed";
    if (reason==="opacity") n.parentElement.style.opacity="0";
    if (reason==="visibility") n.style.visibility="hidden";
    if (reason==="overlay") r.document.occluded=true;
    if (reason==="gone") n.remove();
    if (reason==="no-range") delete r.document.createRange;
    if (reason==="no-hit-test") delete r.document.elementFromPoint;
    if (reason==="no-rects") r.place("Hint");
    if (reason==="unmeasurable") r.document.createRange=()=>{throw Error("layout unavailable")};
    if (reason==="pagehide") r.emit("pagehide");
    r.flush();assert.equal(r.posts.length,0,reason);
  }
});

test("withdrawing a lesson cancels pending checks and late responses cannot restore it", async () => {
  const r=reader();
  const before = {...micro,exposed:[{id:"old",kind:"help",text:"Old hint"}],pending_feedback_ids:["old"]};
  r.show({micro:before});
  r.show({revision:2,access_epoch:"changed",micro});r.flush();
  assert.equal(r.posts.length,0);
  r.show({revision:3,access_epoch:"changed",micro:before});r.flush();
  assert.equal(r.posts.length,1);
  r.show({revision:5,access_epoch:"revoked",micro});
  await r.reply({revision:4,access_epoch:"changed",micro:before});
  r.emit("scroll");r.flush();
  assert.equal(r.posts.length,1);
  assert.equal(r.line("Old hint"),undefined);
});

test("seeing a guided question does not mark an offscreen explanation seen", async () => {
  const r=reader();
  const guided = {enabled:true,status:"needs_practice",question:{id:"question",sha256:"version",status:"planned"},
    feedback:"Earlier explanation",outbound_id:"feedback-id",feedback_seen:false};
  r.place("Earlier explanation",-100);r.show({micro:{...micro,guided}});r.flush();
  assert.equal(r.posts[0].kind,"question_seen");
  assert.equal("feedback_id" in r.posts[0],false);
  await r.reply({revision:2,micro:{...micro,guided:{...guided,question:{...guided.question,status:"sent"}}}});
  r.flush();assert.equal(r.posts.length,1);
  r.place("Earlier explanation",310);r.emit("scroll");r.flush();
  assert.equal(r.posts[1].kind,"feedback_seen");
  assert.equal(r.posts[1].feedback_id,"feedback-id");
});

test("visible guided feedback can precede the question without delivering it", async () => {
  const r=reader();
  const guided={enabled:true,status:"needs_practice",question:{id:"current",sha256:"version",status:"planned"},
    feedback:"Visible explanation",outbound_id:"explanation",feedback_seen:false};
  r.place("Question",600);r.show({micro:{...micro,guided}});r.flush();
  assert.equal(r.posts.length,1);
  assert.equal(r.posts[0].kind,"feedback_seen");
  assert.equal(r.posts[0].feedback_id,"explanation");
  assert.equal("question_id" in r.posts[0],false);
  await r.reply({revision:2,micro:{...micro,guided:{...guided,feedback_seen:true}}});r.flush();
  assert.equal(r.posts.length,1);
  r.place("Question",310);r.emit("scroll");r.flush();
  assert.equal(r.posts[1].kind,"question_seen");
  assert.equal("feedback_id" in r.posts[1],false);
});

test("guidedQuestionRequiresRenderedChartBeforeReceipt", () => {
  const r=reader();
  const guided = {enabled:true,status:"needs_practice",question:{id:"question",sha256:"version",status:"planned"}};
  r.show({micro:{...micro, guided},cards:[chart]});
  const iframe=r.card("training-chart").querySelector("iframe");
  assert.equal(r.el("practice").hidden,true);
  r.flush();
  assert.equal(r.posts.length,0);
  iframe.handlers.load();r.emit("message",height(iframe.contentWindow));r.flush();
  assert.equal(r.el("practice").hidden,false);
  assert.equal(r.posts.length,1);
  assert.equal(r.posts[0].kind,"question_seen");
  assert.equal(r.posts[0].question_id,"question");
});

test("deferredHelpIsARequestAndDoesNotPretendAReplyWasDelivered", () => {
  for (const key of ["explanation_requested","example_requested"]) {
    const r=reader();
    r.show({micro:{...micro,[key]:true}});
    r.flush();
    assert.equal(r.posts.length,0);
    assert.match(r.el("practice").textContent,/Waiting for the tutor/);
    assert.ok(!r.el("practice").textContent.includes("请给一个提示"));
  }
});

test("hintLimitAndPauseUseExplicitControls", () => {
  for (const [label,kind] of [["暂停","pause"],["直接讲解","explain"],["看一个例子","request_example"]]) {
    const r=reader();
    r.show({micro:{...micro,hint_limit:true}});
    const panel=r.el("practice");
    assert.ok(!panel.textContent.includes("请给一个提示"));
    panel.querySelector("textarea").value="Unsubmitted";
    r.click(label);
    assert.equal(r.posts[0].kind,kind);
    assert.equal(r.posts[0].text,"Unsubmitted");
  }
  const r=reader();
  r.show({micro:{...micro,paused:true,pending_feedback_ids:["not-visible"]}});r.flush();
  assert.deepEqual(r.el("practice").querySelectorAll("button").map(b=>b.textContent),["继续"]);
  assert.equal(r.posts.length,0);
  r.click("继续");assert.equal(r.posts[0].kind,"resume");
});
