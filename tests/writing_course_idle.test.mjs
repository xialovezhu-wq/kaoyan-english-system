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

const practice = (revision, unsubmitted, extra={}) => lesson(revision, {
  stage:'micro', lesson_id:'a', session_id:entity_key, ...extra,
  micro:{phase:'writing', prompt:'Draft', drafts:[], unsubmitted, exposed:[], reviews:[], feedback:null}
});

async function editing(initial=practice(1,'')) {
  const p=page(initial), panel=p.el('practice'), posts=[];
  const {document,fetch}=p.ctx, create=document.createElement;
  // Only connected controls can receive clicks. Replacing an ancestor drops focus.
  const all=n=>n.children.flatMap(child=>[child,...all(child)]);
  function track(node,tag) {
    node.tag=tag;
    node.append=(...children)=>node.children.push(...children);
    node.replaceChildren=()=>{
      for (const child of all(node)) {
        child.detached=true;
        if (document.activeElement===child) document.activeElement=null;
      }
      node.children=[];
    };
    if (tag==='textarea') {
      let text='';
      node.focus=()=>{document.activeElement=node};
      node.setSelectionRange=(start,end,direction='none')=>{node.selection=[start,end,direction]};
      Object.defineProperty(node,'value',{get:()=>text,set(value) {
        text=value;
        node.setSelectionRange(text.length,text.length);
      }});
    }
    return node;
  }
  track(panel,'section');
  document.createElement=tag=>track(create(tag),tag);
  panel.querySelector=tag=>all(panel).find(node=>node.tag===tag) ?? null;
  p.ctx.fetch=(url,options)=>{
    if (options.body) posts.push(JSON.parse(options.body));
    return fetch(url,options);
  };
  await p.open();
  return {...p, posts, input:()=>panel.querySelector('textarea'),
    save:()=>all(panel).find(node=>node.textContent==='保存草稿').onclick()};
}

test('a save only confirms the text sent, including when later edits erase the draft', async()=>{
  for (const reply of ['post','projection','poll-first']) for (const edit of ['alpha beta','']) {
    const p=await editing(), ack=p.hold('POST micro-actions');
    p.input().value='alpha'; p.save();
    const saved=practice(2,'alpha'), receipt={status:'saved',id:p.posts[0].action_id,revision:2};
    p.set(saved);
    const read=reply==='projection' && p.hold('GET projection');
    if (read) { ack.send(receipt); await settle(); }
    p.input().value=edit;
    if (reply==='poll-first') {
      await p.tick();
      p.save();
      assert.equal(p.posts.length,1,'redrawing a busy editor must not allow a duplicate save');
    }
    if (read) read.send(saved); else ack.send(receipt);
    await settle();
    assert.equal(p.revision(),'2');
    assert.equal(p.input().value,edit,reply+' after save');
    p.set(practice(3,'alpha')); await p.tick();
    assert.equal(p.input().value,edit,reply+' after another refresh');
    const retry=p.hold('POST micro-actions');
    p.save();
    assert.deepEqual(p.posts.map(b=>[b.revision,b.text]),[[1,'alpha'],[3,edit]]);
    p.set(practice(4,edit)); retry.send({status:'saved',id:p.posts[1].action_id,revision:4}); await settle();
    p.set(practice(5,'external revision')); await p.tick();
    assert.equal(p.input().value,'external revision','confirmed local text must not mask later revisions');
  }
});

test('redraws leave the focused editor, selection and composition attached to the same target', async()=>{
  for (const [text,selection,composing] of [
    ['abcdef',[2,2,'none'],false], ['abcdef',[1,4,'backward'],false], ['a😀bcd',[1,3,'forward'],true]
  ]) {
    const p=await editing(), input=p.input(), ack=p.hold('POST micro-actions');
    input.value='abc'; p.save();
    input.focus();
    if (composing) p.fire('compositionstart',{target:input});
    input.value=text; input.setSelectionRange(...selection);
    p.set(practice(2,'abc'));
    ack.send({status:'saved',id:p.posts[0].action_id,revision:2}); await settle();
    p.set(practice(3,'abc')); await p.tick();
    assert.equal(p.input(),input);
    assert.ok(!input.detached);
    assert.equal(p.ctx.document.activeElement,input);
    assert.deepEqual(input.selection,selection);
    assert.equal(input.defaultValue,'abc');
    assert.equal(input.value,text);
    if (composing) p.fire('compositionend',{target:input});
    assert.deepEqual(p.delays(),[800]);
  }
});

test('composition starts before the first edit, but does not survive a change of correction target', async()=>{
  const p=await editing(practice(1,'abc')), input=p.input();
  input.focus(); p.fire('compositionstart',{target:input});
  p.set(practice(2,'remote')); await p.tick();
  assert.equal(p.input(),input);
  assert.equal(input.value,'abc');
  input.value='a新bc';
  const next=practice(3,'');
  next.micro.drafts=[{id:'submission',text:'new base',sha256:'hash'}];
  p.set(next); await p.tick();
  assert.equal(input.detached,true);
  p.fire('compositionend',{target:input});
  assert.equal(p.input().value,'new base');
  assert.equal(p.posts.length,0);
});

test('a question receipt cannot save local edits or move them to the next question', async()=>{
  function question(revision,id,status) {
    const view=practice(revision,'');
    view.micro.guided={enabled:true,status:'needs_practice',question:{id,status,sha256:'hash-'+id}};
    return view;
  }
  const p=await editing(question(1,'A','planned'));
  const seen=p.hold('POST micro-actions'); p.paint();
  assert.equal(p.posts[0].kind,'question_seen');
  assert.ok(!('text' in p.posts[0]));
  p.input().value='in progress';
  p.set(question(2,'A','sent'));
  seen.send({status:'saved',id:p.posts[0].action_id,revision:2}); await settle();
  assert.equal(p.input().value,'in progress');
  p.set(question(5,'B','planned')); await p.tick();
  assert.equal(p.input().value,'');
  assert.equal(p.posts.length,1);
});

test('an earlier projection cannot replace a newer revision of the same exercise', async()=>{
  for (const early of ['save','poll','revision']) for (const resumed of [false,true]) {
    const p=await editing(), ack=p.hold('POST micro-actions');
    p.input().value='alpha'; p.save();
    const route=early==='revision'?'GET revision':'GET projection';
    const slow=p.hold(route), saved=practice(2,'alpha');
    const confirm=()=>ack.send({status:'saved',id:p.posts[0].action_id,revision:2});
    p.set(saved);
    if (early==='save') { confirm(); await settle(); } else await p.tick();
    assert.equal(p.calls.at(-1),route);
    // A pause and resume keep the attempt but rotate access and advance two revisions.
    const latest=resumed ? practice(4,'alpha',{access_epoch:'fresh'}) : practice(3,'newer');
    if (resumed) p.input().value='before pause';
    p.set(latest);
    if (early==='save') await p.tick(); else { confirm(); await settle(); }
    assert.equal(p.revision(),String(latest.revision));
    assert.equal(p.input().value,latest.micro.unsubmitted);
    p.input().value='still editing';
    if (early==='revision') p.hold('GET projection');
    slow.send(saved); await settle();
    assert.equal(p.revision(),String(latest.revision),early);
    assert.equal(p.input().value,'still editing');
    assert.deepEqual(p.delays(),[800]);
    assert.equal(p.posts.length,1);
  }
});

test('older delivery checks cannot overwrite a help receipt, but later checks still update it', async()=>{
  for (const old of [[],[{status:'coach_read'}]]) {
    const p=page(); await p.open();
    const earlier=p.hold('GET actions'); await p.tick();
    const ack=p.hold('POST actions'); p.el('help').onclick();
    ack.send({status:'queued'}); await settle();
    const receipt=p.el('delivery').textContent;
    assert.ok(receipt);
    const delivery=actions=>({access_epoch:'scope',payload_revision:1,actions});
    earlier.send(delivery(old)); await settle();
    assert.equal(p.el('delivery').textContent,receipt);
    const later=p.hold('GET actions'); await p.tick();
    later.send(delivery([{status:'coach_read'}])); await settle();
    assert.ok(p.el('delivery').textContent);
    assert.notEqual(p.el('delivery').textContent,receipt);
    assert.equal(p.calls.filter(c=>c==='POST actions').length,1);
    assert.deepEqual(p.delays(),[800]);
  }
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
