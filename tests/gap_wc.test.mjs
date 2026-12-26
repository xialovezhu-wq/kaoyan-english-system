// Synthetic DOM and synchronous channel. No browser, network, audio or application is used.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = new vm.Script(readFileSync(new URL("../english_pipeline/article_web/writing-review-word.js", import.meta.url), "utf8"));
const data = {
  scope:{entity_key:"synthetic", lesson_id:"course", source_version:"source", attempt_id:"attempt", access_epoch:"epoch"},
  drafts:[{id:"first",label:"First draft",text:"They leads."},{id:"rewrite",label:"Rewrite",text:"They lead."}],
  cards:[
    {id:"note-0",draft_id:"first",title:"Line 1",body:"An expanded teacher’s note.",corrections:[
      {id:"reason-1",original:"leads",replacement:"lead",reason:"Use a time-sensitive example."},
      {id:"reason-2",original:"leads",replacement:"led",reason:"Use the past tense."}]},
    {id:"note-1",draft_id:"rewrite",title:"Line 2",body:"Already correct.",corrections:[]}]
};
function setup(lesson = data) {
  const clients = new Map(), requests = [];
  class Channel {
    constructor(id) {
      this.id = id;
      if (!clients.has(id)) clients.set(id, new Set());
      clients.get(id).add(this);
    }
    postMessage(message) {
      for (const client of clients.get(this.id)) if (client !== this) client.onmessage?.({data:message});
    }
    close(){ clients.get(this.id).delete(this); }
  }
  function page(side, binding = "lesson-1", storage = new Map()) {
    const ids = {}, callbacks = {}, timers = [], recorded = [];
    let current = {binding:{...data.scope,token:binding}};
    class Element {
      constructor(id, text = "") {
        this.id=id;
        this.textContent=text;
        this.dataset={};
        this.handlers={};
        this.attributes={};
        this.children=[];
        this.scrollTop=0;
        this.hidden=false;
        this.routes={};
        if (id) ids[id] = this;
      }
      append(child){this.children.push(child);}
      addEventListener(name, fn){this.handlers[name] = fn;}
      dispatchEvent(event){this.handlers[event.type]?.(event);}
      setAttribute(key, value){this.attributes[key] = value;}
      removeAttribute(key){delete this.attributes[key];}
      toggleAttribute(key, on){if (on) this.setAttribute(key,""); else this.removeAttribute(key);}
      getBoundingClientRect(){return {top:this.id==="note-0" ? 180 : 0};}
      querySelectorAll(selector){return this.routes[selector] || [];}
      querySelector(selector){return this.routes[selector];}
      closest(selector){return this.routes[selector] || null;}
      focus(){document.activeElement=this;}
    }
    const document = {
      documentElement:{dataset:{reviewBinding:binding}}, body:new Element("body"),
      getElementById:id=>ids[id] || null, createElement:()=>new Element(""),
      addEventListener:(key,fn)=>{callbacks[key]=fn;},querySelector:()=>ids.main,
      querySelectorAll:selector=>selector.includes("[open]") ? recorded.filter(x=>x.open) : recorded,
      createTreeWalker(el) {
        let next=el.containsText;
        return {nextNode(){if (!next) return false; next=false; this.currentNode={data:el.textContent}; return true;}};
      },
      createRange(){
        let left,right;
        return {setStart(_,i){left=i;},setEnd(_,i){right=i;},getClientRects:()=>[{left,right,top:0,bottom:1}]};
      }
    };
    new Element("main");
    new Element("review-data",JSON.stringify(lesson));
    if (side==="overview") {
      const pane=new Element("review-analysis"),drafts=new Element("review-draft-pane");
      new Element("review-version");
      pane.routes.article=lesson.cards.map(c=>{
        const el=new Element(c.id);
        el.dataset.version=c.draft_id;
        const map=new Element("map-"+c.id);
        map.getClientRects=()=>el.hidden?[]:[{}];
        map.draws=0;
        map.addEventListener("writing-review-layout",()=>map.draws++);
        el.routes[".sentence-map"]=[map];
        return el;
      });
      drafts.routes[".review-draft"]=lesson.drafts.map(d=>{const e=new Element(d.id,d.text);e.dataset.draft=d.id;return e;});
      const anchor=lesson.cards[0].draft_id;
      drafts.routes[".draft-mark"]=[];
      pane.routes[".phrase-mark"]=[];
      for (const r of lesson.cards[0].corrections) {
        const a=new Element("link-"+r.id,r.original);
        if (anchor) {
          a.hash="#"+r.id;a.routes[".draft-mark"]=a;a.routes[".review-draft"]=ids.first;
          drafts.routes[".draft-mark"].push(a);
        } else {
          a.dataset.correction=r.id;a.routes[".phrase-mark"]=a;
          pane.routes[".phrase-mark"].push(a);
        }
        recorded.push(new Element(r.id));
      }
    } else {
      new Element("details");
      const proof=new Element("review-evidence");
      proof.containsText=true;proof.routes["#review-evidence"]=proof;
      for(const id of ["original","corrected","reason"]) {
        const e=new Element(id);e.containsText=true;e.routes["#original, #corrected, #reason"]=e;
      }
      const note=new Element("review-explanation");
      note.routes.h2=new Element("title");
      note.routes.p=new Element("bodyCopy");
      note.routes.p.containsText=true;
      note.routes.p.routes["#review-explanation"]=note;
    }
    const ctx=vm.createContext({
      document, BroadcastChannel:Channel, NodeFilter:{SHOW_TEXT:4}, Event:class{constructor(type){this.type=type;}},
      fetch:async(url,options)=>{
        if(url==="/health")return {ok:!!current,json:async()=>current};
        assert.equal(url,"/lookup-word");
        requests.push(JSON.parse(options.body));return {ok:true};
      },
      setTimeout:fn=>timers.push(fn),
      sessionStorage:{getItem:key=>storage.get(key)??null,setItem:(key,value)=>storage.set(key,value),removeItem:key=>storage.delete(key)},
      location:{pathname:"/"+side,reload(){callbacks.pagehide();this.reloaded=true;}},
      scrollX:0,scrollY:0,scrollTo:(x,y)=>{ctx.scrollX=x;ctx.scrollY=y;},
      addEventListener:(type,fn)=>{callbacks[type]=fn;}
    });
    ctx.window=ctx;
    source.runInContext(ctx);
    function click(id, word, element = ids[id]) {
      const e={target:element,detail:word?1:0,clientX:word?element.textContent.indexOf(word)+.2:0,clientY:.5,preventDefault(){}};
      if(element.routes[".draft-mark"])ids["review-draft-pane"].handlers.click(e);
      if(element.routes[".phrase-mark"])ids["review-analysis"].handlers.click(e);
      callbacks.click(e);
    }
    return {ids,ctx,click,storage,Element,
      refresh:async next=>{current=next;await timers.shift()();},
      view:()=>ctx.WritingReview.capture()};
  }
  return {page,requests};
}

test("paired redlines update the exact detail, preserve the draft and never voice synthetic verification clicks",()=>{
  const {page,requests}=setup();
  const overview=page("overview"),detail=page("detail"),other=page("detail","different-lesson");
  overview.ids["review-draft-pane"].scrollTop=117;
  overview.ids["review-version"].focus();
  overview.click("link-reason-2");
  assert.equal(overview.ids["review-draft-pane"].scrollTop,117);
  assert.equal(overview.ids["review-analysis"].scrollTop,180);
  assert.equal(overview.view().focus,"review-version");
  assert.equal(detail.ids.details.dataset.correction,"reason-2");
  assert.equal(detail.ids.original.textContent,"leads");
  assert.equal(detail.ids.corrected.textContent,"led");
  assert.equal(detail.ids.reason.textContent,"Use the past tense.");
  assert.equal(other.ids.details.dataset.correction,"reason-1");
  assert.deepEqual(requests,[]);
});

test("all three right-hand fields and the no-error explanation route the exact word to the same lesson",()=>{
  const {page,requests}=setup();
  const detail=page("detail"),overview=page("overview");
  detail.click("original","leads");
  detail.click("corrected","lead");
  detail.click("reason","time-sensitive");
  assert.deepEqual(requests,["leads","lead","time-sensitive"].map(word=>({binding:"lesson-1",correction:"reason-1",word})));
  overview.ctx.WritingReview.switchDraft("rewrite");
  assert.ok(detail.ids.details.hidden);
  assert.equal(detail.ids.bodyCopy.textContent,"Already correct.");
  assert.equal(detail.ids.reason.textContent,"");
  detail.click("bodyCopy","correct");
  assert.deepEqual(requests.at(-1),{binding:"lesson-1",sentence:"note-1",word:"correct"});
});

test("inline notes, expanded reasons, diagrams, draft and vocabulary keep one scoped dictionary request per click",()=>{
  const {page,requests}=setup(),overview=page("overview");
  const mock=(text,word,route,target)=>{
    const el=new overview.Element("",text);
    el.containsText=true;
    el.routes[route]=target;
    overview.click("",word,el);
  };
  mock("An expanded teacher’s note.","teacher’s","article[id]",overview.ids["note-0"]);
  mock("Use a time-sensitive example.","time-sensitive",".draft-reason",overview.ids["reason-1"]);
  mock("They lead","lead","article[id]",overview.ids["note-0"]);
  const picked=new overview.Element("","leads");
  picked.dataset.reviewWord="leads";picked.routes["[data-review-word]"]=picked;
  picked.routes[".review-draft"]=overview.ids.first;
  overview.click("","leads",picked);
  mock("bring about","about","[data-vocabulary-id]",{dataset:{vocabularyId:"forecast-a"}});
  assert.deepEqual(requests,[
    {binding:"lesson-1",sentence:"note-0",word:"teacher's"},
    {binding:"lesson-1",correction:"reason-1",word:"time-sensitive"},
    {binding:"lesson-1",sentence:"note-0",word:"lead"},
    {binding:"lesson-1",draft:"first",word:"leads"},
    {binding:"lesson-1",vocabulary:"forecast-a",word:"about"}]);
});

test("follow-up revision reloads both stable views and keeps selection, open note, focus and scroll",async()=>{
  const {page}=setup(),overview=page("overview"),detail=page("detail");
  overview.click("link-reason-2");
  overview.ids["review-version"].focus();
  overview.ids["reason-2"].open=true;
  overview.ids["review-draft-pane"].scrollTop=93;
  detail.ctx.scrollTo(0,48);
  const before=[overview,detail].map(p=>JSON.stringify(p.view()));
  for(const p of [overview,detail]) {
    await p.refresh({binding:{...data.scope,token:"lesson-2"}});
    assert.ok(p.ctx.location.reloaded);
    assert.doesNotMatch([...p.storage.values()].join(""),/teacher|sensitive|tense/i);
  }
  const newer=page("overview","lesson-2",overview.storage),reference=page("detail","lesson-2",detail.storage);
  assert.deepEqual([newer,reference].map(p=>JSON.stringify(p.view())),before);
  assert.equal(reference.ids.corrected.textContent,"led");
  await newer.refresh({binding:{...data.scope,lesson_id:"other",token:"lesson-3"}});
  assert.match(newer.ctx.document.body.textContent,/no longer available/);
  assert.equal(newer.ctx.location.reloaded,undefined);
});

test("first draft and rewrite remember their own positions and restore the selected occurrence",()=>{
  const {page}=setup(),overview=page("overview"),detail=page("detail");
  overview.click("link-reason-2");
  overview.ids["review-draft-pane"].scrollTop=78;
  overview.ids["review-analysis"].scrollTop=156;
  overview.ctx.WritingReview.switchDraft("rewrite");
  assert.equal(overview.ids.first.hidden,true);
  assert.equal(overview.ids.rewrite.hidden,false);
  assert.equal(detail.ids.details.hidden,true);
  overview.ids["review-draft-pane"].scrollTop=26;
  overview.ctx.WritingReview.switchDraft("first");
  assert.equal(overview.view().draft,78);
  assert.equal(overview.view().analysis,156);
  assert.equal(detail.ids.details.dataset.correction,"reason-2");
  overview.ctx.WritingReview.switchDraft("rewrite");
  assert.equal(overview.view().draft,26);
  assert.equal(detail.ids.bodyCopy.textContent,"Already correct.");
});

// Execute the owner's real computed-style/DOM readback against a tiny, in-memory rendered tree.
const inspectBody = readFileSync(new URL("../scripts/english_writing_review_display.py", import.meta.url), "utf8")
  .match(/^INSPECT = r"""([\s\S]*?)^"""$/m)[1];
const inspect = new vm.Script("(function(){" + inspectBody + "})()");
function measured() {
  const ids = {};
  function element(id, textContent = "", dataset = {}) {
    const x = {id,textContent,dataset,children:[],routes:{},style:{visibility:"visible",opacity:"1",overflowY:"auto",
      whiteSpace:"pre-wrap",pointerEvents:"auto",fontSize:"18px",rowGap:"16px",marginBottom:"0",
      textDecorationLine:"underline",textDecorationColor:"rgb(180, 30, 25)"},
      scrollHeight:24,clientHeight:24,scrollWidth:120,clientWidth:120,
      querySelectorAll(s){return this.routes[s] || [];},querySelector(s){return this.querySelectorAll(s)[0];},
      getBoundingClientRect(){return this.rect;},getClientRects(){return this.hidden?[]:[{}];},
      matches(){return !this.disabled;},hasAttribute(){return true;},closest(){return null;},contains(){return true;}};
    if(id)ids[id]=x;
    return x;
  }
  const left=element("review-analysis"),right=element("review-draft-pane");
  left.rect={left:0,top:24,right:600,width:600};right.rect={left:600,top:24,right:1000,width:400};
  const picker=element("review-version");
  picker.options=[{value:"first",textContent:"First draft"}];picker.value="first";
  const draft=element("draft","📖 We lead.",{draft:"first"}),mark=element("mark","lead");
  mark.hash="#reason-1";draft.routes["a, .draft-mark, u"]=[mark];right.routes[".review-draft"]=[draft];
  const article=element("note-0","",{figure:"figure"}),root=element("sentence-123456789abc");
  left.routes[":scope>article"]=[article];
  article.routes[":scope>h3"]=[element("title","Line 1")];
  article.routes[":scope>[data-review-body]"]=[element("note","Explanation")];
  article.routes[':scope>div[id^="sentence-"]']=[root];
  const area=element("area");
  root.routes[":scope>.lesson-columns>.sentence-analysis"]=[area];
  area.routes[":scope>[data-sentence]"]=[element("sentence",draft.textContent)];
  area.routes[":scope>[data-sentence-translation]"]=[element("translation","我们带头。")];
  const grid=element("grid"),svg=element("svg");
  area.routes[":scope>[data-structure]>.sentence-map>.sentence-nodes"]=[grid];
  area.routes[":scope>[data-structure]>.sentence-map>.sentence-edges"]=[svg];
  grid.routes[":scope>.sentence-node"]=["We","lead"].map((t,i)=>{
    const cell=element("cell-"+i);
    cell.routes[":scope>.viz-tile"]=[element("tile-"+i,t,{nodeId:"n"+i})];
    cell.routes[":scope>.sentence-node-translation"]=[element("zh-"+i,i?"带头":"我们")];
    cell.routes[":scope>.sentence-role"]=[element("role-"+i,i?"谓语":"主语")];
    return cell;
  });
  const path=element("path");
  svg.routes[":scope>path"]=[path];
  path.getTotalLength=()=>22;path.getAttribute=()=>"url(#"+root.id+"-arrow-backbone)";
  element(root.id+"-arrow-backbone");
  element(root.id+"-data",JSON.stringify({edges:[{from:"n0",to:"n1",kind:"backbone",label:"阅读顺序"}]}));
  const doc=element("doc");
  doc.documentElement={dataset:{reviewBinding:"current"}};
  for(const [id,el] of Object.entries(ids))doc.routes["#"+id]=[el];
  doc.getElementById=id=>ids[id];
  doc.createRange=()=>({selectNodeContents(){},setEndBefore(){},toString:()=>"📖 We "});
  const context=vm.createContext({document:doc,getComputedStyle:el=>el.style,innerWidth:1000,location:{href:"/overview"}});
  return {ids,read:()=>inspect.runInContext(context)};
}

test("owner reads column geometry, independently scrollable panes, physical redlines, roles and drawn arrows",()=>{
  const {ids,read}=measured();
  const rendered=read();
  assert.equal(rendered.layout,true);
  assert.equal(rendered.draft.text,"📖 We lead.");
  assert.equal(rendered.marks[0].offset,5);
  assert.equal(rendered.marks[0].valid,true);
  assert.equal(rendered.cards[0].model.nodes[1].role,"谓语");
  assert.equal(rendered.cards[0].model.edges[0].to,"n1");
  ids["review-analysis"].rect.width=300;
  assert.equal(read().layout,false);
  ids["review-analysis"].rect.width=600;
  ids["review-draft-pane"].style.overflowY="hidden";
  assert.equal(read().layout,false);
  ids.mark.style.textDecorationColor="rgb(10, 10, 140)";
  assert.equal(read().marks[0].valid,false);
  ids.mark.style.textDecorationColor="rgb(180, 20, 20)";
  ids.mark.style.textDecorationLine="none";
  assert.equal(read().marks[0].valid,false);
  ids["tile-1"].scrollWidth=200;
  assert.equal(read().cards[0].model.nodes[1],null);
  ids["tile-1"].scrollWidth=120;ids["tile-1"].disabled=true;
  assert.equal(read().cards[0].model.nodes[1],null);
  ids.path.getTotalLength=()=>0;
  assert.equal(read().cards[0].model.edges[0],null);
  ids.area.routes[":scope>[data-sentence]"].push(ids.sentence);
  assert.equal(read().cards[0],null);
});

test("standalone phrase controls acknowledge each click and show only the current correction evidence",()=>{
  const lesson={scope:data.scope,drafts:[{id:"lesson",label:"Lesson notes",text:"Approved note."}],cards:[
    {id:"current-feedback",draft_id:null,body:"Approved note.",title:"Phrases",corrections:[
      {id:"reason-one",original:"move ahead",replacement:"make progress",reason:"Usage",
        evidence_lines:["Exact form 2 hits in 1 texts","Teams make progress."]},
      {id:"reason-two",original:"go on",replacement:"continue",reason:"Shorter",evidence_lines:["Exact form unverified"]}
    ]}]};
  const {page,requests}=setup(lesson),overview=page("overview"),detail=page("detail");
  assert.equal(overview.ids["review-draft-pane"].routes[".draft-mark"].length,0);
  assert.equal(detail.ids["review-evidence"].textContent,"Exact form 2 hits in 1 texts\nTeams make progress.");
  overview.click("link-reason-one");
  const first=detail.ids.details.dataset.interaction;
  assert.ok(first);
  assert.equal(first,overview.ids["link-reason-one"].dataset.interaction);
  overview.click("link-reason-one");
  assert.notEqual(first,detail.ids.details.dataset.interaction);
  assert.deepEqual(requests,[]);
  detail.click("review-evidence","Teams");
  assert.deepEqual(requests,[{binding:"lesson-1",correction:"reason-one",word:"Teams"}]);
  overview.click("link-reason-two");
  assert.equal(detail.ids.details.dataset.correction,"reason-two");
  assert.equal(detail.ids["review-evidence"].textContent,"Exact form unverified");
  assert.equal(overview.ids["link-reason-two"].attributes["aria-current"],"true");
  assert.equal(overview.ids["link-reason-one"].attributes["aria-current"],undefined);
});


test("switching drafts notifies only the visible diagram before returning, without relying on a resize tick",()=>{
  const {page}=setup(),overview=page("overview");
  const first=overview.ids["map-note-0"],rewrite=overview.ids["map-note-1"];
  const draws=()=>[first.draws,rewrite.draws];
  assert.deepEqual(draws(),[1,0]);
  overview.ids["review-version"].focus();
  overview.ids["review-draft-pane"].scrollTop=82;
  overview.click("link-reason-2");
  assert.deepEqual(draws(),[1,0]);
  assert.equal(overview.ctx.WritingReview.switchDraft("missing"),false);
  assert.deepEqual(draws(),[1,0]);
  overview.ctx.WritingReview.switchDraft("rewrite");
  assert.deepEqual(draws(),[1,1]);
  overview.ctx.WritingReview.switchDraft("rewrite");
  assert.deepEqual(draws(),[1,1]);
  overview.ctx.WritingReview.switchDraft("first");
  assert.deepEqual(draws(),[2,1]);
  assert.equal(overview.view().focus,"review-version");
  assert.equal(overview.view().draft,82);
});
