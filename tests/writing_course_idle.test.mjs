// node tests/writing_course_idle.test.mjs — offline, manually dispatched timers.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const client = readFileSync(new URL('../english_pipeline/article_web/writing.js', import.meta.url), 'utf8');
const script = new vm.Script(client);
// A fresh invocation owns all state. Share only the empty VM realm across generated traces.
const bindings = ['window','document','location','addEventListener','setTimeout','clearTimeout',
  'requestAnimationFrame','crypto','fetch'];
const runClient = vm.compileFunction(client, bindings, {parsingContext:vm.createContext()});
const settle = () => new Promise(resolve => setImmediate(resolve));
const entity_key = 'WRITING-' + 'a'.repeat(24);
const lesson = (revision=1, more={}) => ({entity_key, revision, access_epoch:'scope', attempt_id:'a', source_version:'v',
  content_hash:String(revision).padStart(64,'0'), lesson_id:'course', stage:'course', cards:[], inventory:[], ...more});
const exercise = lesson(2, {stage:'micro', access_epoch:'new', attempt_id:'b', micro:{drafts:[], guided:{
  enabled:true, status:'needs_practice', question:{id:'q', status:'planned', sha256:'hash'}
}}});

function page(state=lesson(), {generated=false}={}) {
  const handlers={}, timers=new Map(), nodes={}, pending={}, calls=[], frames=[], posts=[];
  let id=0;
  const on = (type,fn) => (handlers[type]??=[]).push(fn);
  const fire = (type, event={}) => (handlers[type]||[]).forEach(fn=>fn(event));
  const frame = {contentWindow:{}, parentElement:{dataset:{id:'figure'}}, getClientRects:()=>[{}]};
  const descendants = (n,tag) => n.children.flatMap(c=>[...(c.tag===tag?[c]:[]),...descendants(c,tag)]);
  const node = tag => ({tag, style:{}, children:[], dataset:{}, parentElement:{}, firstChild:{}, hidden:false,
    getClientRects:()=>[{}], querySelector(tag){return tag==='textarea'?descendants(this,tag)[0]??null:node()},
    querySelectorAll:()=>[frame], replaceChildren(...xs){this.children=xs}, removeAttribute(){}, setAttribute(){},
    append(...xs){this.children.push(...xs)}, focus(){}});
  const el = key => nodes[key]??=node();
  const document = {hidden:false, visibilityState:'visible', title:'Course', documentElement:node(), addEventListener:on,
    getElementById:el, createElement:node, querySelector:()=>({content:'release'})};
  el('lesson').hidden=true;
  const ctx = {document, location:{pathname:'/english/a/'+entity_key, hash:'#sd?tab'}, addEventListener:on,
    setTimeout(fn,ms){timers.set(++id,{fn,ms});return id}, clearTimeout:key=>timers.delete(key),
    requestAnimationFrame:fn=>frames.push(fn), crypto:{randomUUID:()=>'00000000-0000-4000-8000-'+String(++id).padStart(12,'0')},
    async fetch(url, options) {
      const path=url.split('/').at(-1), call=(options.method||'GET')+' '+path; calls.push(call);
      if (options.body) posts.push(JSON.parse(options.body));
      if (pending[call]) { const p=pending[call]; delete pending[call]; return p; }
      return response(path==='actions'?{actions:[],access_epoch:state.access_epoch,payload_revision:state.revision}:state);
    }};
  const response = (body,status=200) => ({ok:status===200,status,json:async()=>JSON.parse(JSON.stringify(body))});
  ctx.window=ctx;
  if (generated) runClient(...bindings.map(key=>ctx[key]));
  else script.runInContext(vm.createContext(ctx));
  return {calls,posts,el,fire,ctx,frame, controls:tag=>descendants(el('practice'),tag),
    set:s=>{state=s}, paint:()=>frames.splice(0).forEach(fn=>fn()),
    async open(){fire('pageshow');await settle()},
    hide(value){document.hidden=value;document.visibilityState=value?'hidden':'visible';fire('visibilitychange')},
    masked:()=>el('lesson').hidden || el('lesson').style.visibility==='hidden',
    revision:()=>document.documentElement.dataset.revision, delays:()=>[...timers.values()].map(t=>t.ms),
    async tick(){assert.equal(timers.size,1);const [k,t]=timers.entries().next().value;timers.delete(k);t.fn();await settle()},
    hold(call){let send,fail;pending[call]=new Promise((y,n)=>{send=(...args)=>y(response(...args));fail=()=>n(Error('offline'))});
      return {send,fail}}
  };
}

for (const stage of ['course','standby']) test(stage + ' stops, then requires a matched scope before reveal', async () => {
  const p=page(lesson(1,{stage})); await p.open();
  p.el('source').open=true;
  const count=p.calls.length;
  p.hide(true); p.hide(true);
  assert.equal(p.masked(),true); assert.equal(p.revision(),undefined); assert.deepEqual(p.delays(),[]);
  const content=p.hold('GET projection');
  p.hide(false); p.hide(false); await settle();
  assert.equal(p.masked(),true); assert.deepEqual(p.calls.slice(count),['GET revision','GET projection']);
  content.send(lesson(1,{stage})); await settle();
  assert.equal(p.revision(),'1'); assert.equal(p.masked(),false);
  assert.equal(p.el('source').open,true); assert.deepEqual(p.delays(),[800]);
});

for (const late of ['fail','send']) test('a superseded request cannot disturb a resumed lesson: '+late, async () => {
  const p=page(); await p.open();
  const first=p.hold('GET revision'); await p.tick(); p.hide(true);
  const second=p.hold('GET projection'); p.hide(false); await settle(); p.hide(true);
  p.set(lesson(3)); p.hide(false); await settle();
  first[late](lesson()); second[late](lesson()); await settle();
  assert.equal(p.revision(),'3'); assert.equal(p.masked(),false); assert.deepEqual(p.delays(),[800]);
});

test('an interrupted course cannot expose mismatched or revoked material', async () => {
  const p=page(); await p.open(); p.hide(true);
  const first=p.hold('GET projection'); p.hide(false); await settle();
  first.send(lesson(1,{access_epoch:'changed'})); await settle();
  assert.equal(p.masked(),true); assert.equal(p.revision(),undefined);
  const denied=p.hold('GET revision'); await p.tick(); denied.send({},409); await settle();
  assert.equal(p.masked(),true); assert.deepEqual(p.delays(),[2500]);
  p.hide(true); assert.deepEqual(p.delays(),[]);
  p.set(lesson(4)); p.hide(false); await settle(); assert.equal(p.revision(),'4');
});

test('parked frames cannot post, and an in-flight help request is not replayed', async () => {
  const p=page(); await p.open();
  vm.runInContext("active.cards.push({id:'figure',figure:'f'})",p.ctx);
  const help=p.hold('POST actions'); p.el('help').onclick();
  const event={origin:'null',source:p.frame.contentWindow,data:{type:'english-lookup-word',word:'test'}};
  p.hide(true); p.fire('message',event);
  const check=p.hold('GET revision'); p.hide(false); p.fire('message',event);
  help.send({status:'queued'}); check.send(lesson()); await settle();
  assert.deepEqual(p.calls.filter(c=>c.startsWith('POST')),['POST actions']);
});

test('transition to a question waits for verification and the existing visible acknowledgement', async () => {
  const p=page(); await p.open(); p.hide(true); p.set(exercise);
  const content=p.hold('GET projection'); p.hide(false); await settle(); p.paint();
  assert.equal(p.masked(),true); assert.ok(!p.calls.includes('POST micro-actions'));
  content.send(exercise); await settle(); assert.equal(p.revision(),'2');
  p.hold('POST micro-actions'); p.paint(); p.paint();
  assert.equal(p.calls.filter(c=>c==='POST micro-actions').length,1);
});

for (const state of [exercise,lesson(2,{reference:{}}),lesson(2,{stage:'guided'})]) {
  test('other views retain their existing timer: '+(state.reference?'reference':state.stage),async()=>{
    const p=page(state); await p.open(); p.hide(true);
    assert.equal(p.masked(),false); assert.deepEqual(p.delays(),[800]);
    const count=p.calls.length; await p.tick();
    assert.equal(p.calls[count],'GET revision'); p.hide(false); await settle();
    assert.equal(p.calls.filter(c=>c==='GET revision').length,2);
  });
}

test('a course identified during a hidden initial load stops before polling delivery', async () => {
  const p=page(); p.hide(true); await p.open();
  assert.deepEqual(p.calls,['GET revision','GET projection']);
  assert.equal(p.masked(),true); assert.deepEqual(p.delays(),[]);
  p.fire('pagehide'); p.hide(false); await settle();
  assert.equal(p.calls.length,2);
  await p.open(); assert.equal(p.masked(),false); assert.equal(p.revision(),'1');
});

test('a delayed delivery check neither masks a visible course nor clears its replacement', async () => {
  const p=page(), action=p.hold('GET actions'); await p.open();
  assert.equal(p.masked(),false); assert.deepEqual(p.delays(),[]);
  p.hide(true); p.set(lesson(2)); p.hide(false); await settle();
  action.fail(); await settle();
  assert.equal(p.revision(),'2'); assert.deepEqual(p.delays(),[800]);
});

for (const phase of ['hidden','checking','resumed','replaced']) for (const ok of [true,false]) {
  test('late help feedback '+phase+' '+(ok?'success':'failure'),async()=>{
    const p=page(); await p.open();
    const help=p.hold('POST actions'); p.el('help').onclick(); p.hide(true);
    const resolveHelp = () => ok ? help.send({status:'queued'}) : help.fail();
    if (phase==='hidden') { resolveHelp(); await settle(); }
    if (phase==='replaced') p.set(lesson(2));
    const projection=p.hold('GET projection'); p.hide(false); await settle();
    if (phase==='checking') { resolveHelp(); await settle(); }
    projection.send(lesson(phase==='replaced'?2:1)); await settle();
    if (phase==='resumed'||phase==='replaced') { resolveHelp(); await settle(); }
    const status=ok?'已发送，待教练读取':'本节已更新，请重试';
    assert.equal(p.el('delivery').textContent,phase==='replaced'?'':status);
    assert.equal(p.calls.filter(c=>c==='POST actions').length,1);
  });
}

// Preserve each actor's causal order and enumerate all possible delivery orders.
function* interleave(...actors) {
  if (actors.every(a=>!a.length)) { yield []; return; }
  for (const [i,actor] of actors.entries()) {
    if (!actor.length) continue;
    const rest = actors.map((a,j)=>i===j ? a.slice(1) : a);
    for (const suffix of interleave(...rest)) yield [actor[0], ...suffix];
  }
}

// Only shrink a failing trace. Keep the setup fixed and replay the shortest
// legal subsequence failing the same observation, in a fresh client each time.
async function checkTrace(setup, events, replay) {
  try { await replay(events); }
  catch (failure) {
    const candidates = Array.from({length:2**events.length-1}, (_,bits)=>
      events.filter((_,i)=>bits & (1<<i))).sort((a,b)=>a.length-b.length);
    let witness=events;
    for (const shorter of candidates) {
      try { await replay(shorter); }
      catch (error) {
        if (error.name===failure.name && error.message.split('\n')[0]===failure.message.split('\n')[0]) {
          witness=shorter; break;
        }
      }
    }
    throw new Error('Replay '+JSON.stringify({setup, events:witness}), {cause:failure});
  }
}

const course = (revision, extra={}) => lesson(revision, {session_id:entity_key, course:'A', ...extra});
const replacement = {course:'B',lesson_id:'B',source_version:'v2',attempt_id:'b',access_epoch:'next'};

async function courseTrace({request, destination, failedRead, failedHelp}, events) {
  const p=page(course(1),{generated:true}); await p.open();
  const help=p.hold('POST actions'); p.el('help').onclick();
  const old=p.hold('GET '+request);
  if (request==='projection') p.set(course(2));
  await p.tick();
  assert.equal(p.calls.at(-1),'GET '+request,'the delayed read must actually be in flight');
  assert.equal(p.posts.length,1,'one request before leaving the course');
  p.hide(true);
  const start=p.calls.length;
  const next=destination==='same' ? course(1) : destination==='updated' ? course(3) :
    course(3,{...replacement,stage:destination==='standby'?'standby':'course'});
  p.set(next);
  // The public view is determined by the *confirmed* lesson and by the
  // owner of the help request. Neither an obsolete read nor its error owns it.
  let view=null, ready=false, answered=false, pending, denied=false;
  const expectedRequests=[];
  function observe() {
    assert.equal(p.masked(),!view,'unconfirmed material must stay hidden');
    assert.equal(p.revision(),view ? String(view.revision) : undefined,'published revision');
    if (view) assert.equal(p.el('course').textContent,view.course,'published course');
    assert.deepEqual(p.calls.slice(start),expectedRequests,'no background work or replay');
    assert.deepEqual(p.delays(),ready ? [denied?2500:800] : [],'one timer after verification');
    assert.equal(!!p.el('delivery').textContent,!!view && destination==='same' && answered,
      'only the confirmed owner may display a help receipt');
  }
  observe();
  for (const event of events) {
    if (event==='return') {
      pending=p.hold('GET projection'); p.hide(false);
      expectedRequests.push('GET revision','GET projection');
    } else if (event==='confirm') {
      if (!pending) return; // A subsequence without its initiating request is not a legal delivery.
      ready=true;
      denied=destination==='revoked' || destination==='advanced';
      if (destination==='revoked') pending.send({},409);
      else pending.send(destination==='advanced'?course(4,replacement):next);
      if (!denied) {
        view=next;
        if (view.stage==='course') expectedRequests.push('GET actions');
      }
    } else if (event==='help') {
      answered=true;
      if (failedHelp) help.fail(); else help.send({status:'queued'});
    } else {
      if (failedRead) old.fail();
      else old.send(request==='actions' ? {access_epoch:'scope',payload_revision:1,actions:[]} :
        course(request==='projection'?2:1));
    }
    await settle();
    observe();
  }
}

test('only a verified return may expose a course or its help receipt across reordered replies', async()=>{
  let count=0;
  for (const request of ['revision','projection','actions']) {
    // A newer revision has already been announced before a pending projection.
    const destinations=['updated','replaced','standby','revoked','advanced'];
    if (request!=='projection') destinations.push('same');
    for (const destination of destinations) for (const failedRead of [false,true]) for (const failedHelp of [false,true]) {
      const setup={request,destination,failedRead,failedHelp};
      for (const events of interleave(['return','confirm'],['old'],['help'])) {
        await checkTrace(setup,events,trace=>courseTrace(setup,trace));
        count++;
      }
    }
  }
  assert.equal(count,816);
});

const editor = (revision,attempt,unsubmitted) => lesson(revision,{
  stage:'micro',lesson_id:attempt,attempt_id:attempt,access_epoch:attempt,source_version:attempt,
  micro:{phase:'writing',prompt:'Draft',drafts:[],unsubmitted,exposed:[],reviews:[],feedback:null}
});

async function saveTrace({wait,failed,hidden}, events) {
  const p=page(editor(1,'A',''),{generated:true}); await p.open();
  const input=()=>p.controls('textarea')[0];
  const save=p.controls('button').find(b=>b.textContent==='保存草稿');
  const sent='My first draft.';
  input().value=sent;
  const ack=p.hold('POST micro-actions');
  save.onclick(); save.onclick();
  assert.equal(p.posts.length,1,'one outstanding write per editor');
  const {action_id,...body}=p.posts[0];
  assert.deepEqual(body,{attempt_id:'A',revision:1,kind:'save_draft',text:sent},'save the clicked draft and version');
  const saved=editor(2,'A',sent);
  const receipt={status:'saved',id:action_id,revision:2};
  let reply=ack;
  if (wait==='projection') {
    reply=p.hold('GET projection'); ack.send(receipt); await settle();
    assert.equal(p.calls.at(-1),'GET projection','refresh follows a successful save');
  }
  if (hidden) p.hide(true);
  // The editor owns its unsent text until a switch. Once B is selected,
  // no result from A may change B's version, input, or pending write count.
  let current=1, text=sent;
  for (const event of events) {
    if (event==='switch') {
      current=3; text='New assignment.';
      p.set(editor(current,'B',text)); await p.tick();
    } else if (event==='type') {
      if (current!==3) return;
      if (hidden) p.hide(false);
      text='My new unsaved answer.'; input().value=text;
    } else {
      if (failed) reply.fail();
      else {
        if (current===1) { current=2; p.set(saved); }
        reply.send(wait==='projection'?saved:receipt);
      }
    }
    await settle();
    assert.equal(p.revision(),String(current),'save must not change the current assignment');
    assert.equal(input().value,text,'draft belongs to its current editor');
    assert.equal(p.posts.length,1,'stale replies must not replay saves');
    assert.deepEqual(p.delays(),[800],'editing retains one refresh timer');
  }
}

test('save and refresh replies cannot replace text from a different assignment', async()=>{
  let count=0;
  for (const wait of ['write','projection']) for (const failed of [false,true]) for (const hidden of [false,true]) {
    const setup={wait,failed,hidden};
    for (const events of interleave(['switch','type'],['reply'])) {
      await checkTrace(setup,events,trace=>saveTrace(setup,trace));
      count++;
    }
  }
  assert.equal(count,24);
});

function guided(revision,kind) {
  const id=String(revision);
  const view=editor(revision,'attempt-'+id,'');
  view.micro.guided={enabled:true,status:'needs_practice',feedback_seen:false,
    question:{id:'q'+id,sha256:'digest'+id,status:kind==='question_seen'?'planned':'sent'}};
  if (kind==='feedback_seen') view.micro.guided.outbound_id='message'+id;
  return view;
}

async function frameTrace({first,second},events) {
  const p=page(guided(1,first),{generated:true});
  await p.open();
  let visible=true, scheduled=true, revision=1;
  const expected=[];
  for (const event of events) {
    if (event==='hide') { visible=false; p.hide(true); }
    if (event==='return') {
      if (visible) return;
      visible=true; p.hide(false);
    }
    if (event==='switch') {
      revision=2; scheduled=true;
      p.set(guided(2,second)); await p.tick();
    }
    if (event==='paint') {
      // Only the latest still-visible view can acknowledge its own paint.
      // Reject the write afterwards so the server has not published a new view.
      let ack;
      if (visible && scheduled) {
        ack=p.hold('POST micro-actions');
        const kind=revision===1?first:second;
        expected.push({attempt_id:'attempt-'+revision,revision,kind,...(kind==='question_seen'?
          {question_id:'q'+revision,question_sha256:'digest'+revision}:{feedback_id:'message'+revision})});
      }
      scheduled=false;
      p.paint();
      assert.deepEqual(p.posts.map(({action_id,...body})=>body),expected,'acknowledge only current visible content');
      ack?.fail();
      await settle();
    }
    assert.equal(p.posts.length,expected.length,'a frame failure is not a new acknowledgement');
  }
}

test('pending paints only acknowledge the visible question or feedback that owns them',async()=>{
  let count=0;
  const kinds=['question_seen','feedback_seen'];
  for (const first of kinds) for (const second of kinds) {
    const setup={first,second};
    for (const events of interleave(['hide','return'],['switch'],['paint','paint'])) {
      await checkTrace(setup,events,trace=>frameTrace(setup,trace));
      count++;
    }
  }
  assert.equal(count,120);
});
