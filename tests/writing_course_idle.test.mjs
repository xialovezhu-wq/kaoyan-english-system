// node tests/writing_course_idle.test.mjs — offline, manually dispatched timers.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const script = new vm.Script(readFileSync(new URL('../english_pipeline/article_web/writing.js', import.meta.url), 'utf8'));
const settle = () => new Promise(resolve => setImmediate(resolve));
const entity_key = 'WRITING-' + 'a'.repeat(24);
const lesson = (revision=1, more={}) => ({entity_key, revision, access_epoch:'scope', attempt_id:'a', source_version:'v',
  content_hash:String(revision).padStart(64,'0'), lesson_id:'course', stage:'course', cards:[], inventory:[], ...more});
const exercise = lesson(2, {stage:'micro', access_epoch:'new', attempt_id:'b', micro:{drafts:[], guided:{
  enabled:true, status:'needs_practice', question:{id:'q', status:'planned', sha256:'hash'}
}}});

function page(state=lesson()) {
  const handlers={}, timers=new Map(), nodes={}, pending={}, calls=[], frames=[];
  let id=0;
  const on = (type,fn) => (handlers[type]??=[]).push(fn);
  const fire = (type, event={}) => (handlers[type]||[]).forEach(fn=>fn(event));
  const frame = {contentWindow:{}, parentElement:{dataset:{id:'figure'}}, getClientRects:()=>[{}]};
  const node = () => ({style:{}, children:[], dataset:{}, parentElement:{}, firstChild:{}, hidden:false,
    getClientRects:()=>[{}], querySelector:tag=>tag==='textarea'?null:node(), querySelectorAll:()=>[frame],
    replaceChildren(){}, removeAttribute(){}, setAttribute(){}, append(){}, focus(){}});
  const el = key => nodes[key]??=node();
  const document = {hidden:false, visibilityState:'visible', title:'Course', documentElement:node(), addEventListener:on,
    getElementById:el, createElement:node, querySelector:()=>({content:'release'})};
  el('lesson').hidden=true;
  const ctx = vm.createContext({document, location:{pathname:'/english/a/'+entity_key, hash:'#sd?tab'}, addEventListener:on,
    setTimeout(fn,ms){timers.set(++id,{fn,ms});return id}, clearTimeout:key=>timers.delete(key),
    requestAnimationFrame:fn=>frames.push(fn), crypto:{randomUUID:()=>String(++id)},
    async fetch(url, options) {
      const path=url.split('/').at(-1), call=(options.method||'GET')+' '+path; calls.push(call);
      if (pending[call]) { const p=pending[call]; delete pending[call]; return p; }
      return response(path==='actions'?{actions:[],access_epoch:state.access_epoch,payload_revision:state.revision}:state);
    }});
  const response = (body,status=200) => ({ok:status===200,status,json:async()=>JSON.parse(JSON.stringify(body))});
  ctx.window=ctx; script.runInContext(ctx);
  return {calls,el,fire,ctx,frame, set:s=>{state=s}, paint:()=>frames.splice(0).forEach(fn=>fn()),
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
