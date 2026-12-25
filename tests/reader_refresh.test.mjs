// Run the actual reader offline. Network deliveries, stream events and frames are independently ordered.
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const script = new vm.Script(readFileSync(new URL('../english_pipeline/article_web/reader.js', import.meta.url),'utf8'));
const settle = () => new Promise(resolve=>setImmediate(resolve));
const sha = text => createHash('sha256').update(text).digest('hex');
const article = revision => ({
  entity_key:'SYN-READER', source_version:sha('source '+revision), content_hash:sha('content '+revision),
  attempt_id:'attempt-'+revision, access_epoch:'epoch-'+revision, revision, active_unit_id:'S02',
  page_version:'release', full:true, synthetic:true,
  sections:['S01','S02'].map(id=>({id,text:'Source '+revision+' '+id,blocks:[],paragraph_id:'P01'}))
});
const first=article(1), second=article(2);
const anchor='#S01~'+first.source_version+'~'+sha(first.sections[0].text);

function reader(hash='') {
  const handlers={}, requests=[], timers=new Map(), frames=[], digests=[], nodes={};
  let serial=0, source;
  const on=(type,fn)=>(handlers[type]??=[]).push(fn);
  const fire=type=>handlers[type].forEach(fn=>fn());
  const node=()=>({
    dataset:{}, children:[], classList:{toggle(){}}, hidden:false, value:'', scrollTop:0, isConnected:true,
    append(...items){this.children.push(...items)}, replaceChildren(){this.children=[];this.textContent=''},
    get childElementCount(){return this.children.length},
    addEventListener(){}, setAttribute(){}, querySelectorAll:()=>[], closest:()=>null, focus(){}, scrollIntoView(){}
  });
  const by=id=>nodes[id]??=node();
  const document={hidden:false,documentElement:node(),activeElement:node(),getElementById:by,
    createElement:node,addEventListener:on,querySelectorAll:()=>[]};
  document.documentElement.dataset.pageVersion='release';
  class Events {
    static OPEN=1;
    constructor(){source=this;this.readyState=1;this.listeners={}}
    addEventListener(type,fn){this.listeners[type]=fn}
    send(type,value={}){this.listeners[type]({data:JSON.stringify(value)})}
    close(){this.readyState=2}
  }
  const ctx=vm.createContext({
    document,history:{},location:{pathname:'/english/a/'+first.entity_key,hash},navigator:{onLine:true},
    URLSearchParams,TextEncoder,AbortController,EventSource:Events,performance:{mark(){},clearMarks(){}},
    addEventListener:on,matchMedia:()=>({addEventListener(){}}),getSelection:()=>null,scrollY:0,scrollTo(){},
    setTimeout(fn,ms){timers.set(++serial,{fn,ms});return serial},clearTimeout:id=>timers.delete(id),
    requestAnimationFrame:fn=>frames.push(fn),
    crypto:{subtle:{digest:async(_,data)=>new Promise(resolve=>digests.push(()=>resolve(createHash('sha256').update(data).digest())))}},
    // Model already-produced responses which can complete even after cancellation.
    fetch:(url,{signal})=>new Promise((resolve,reject)=>requests.push({
      url, signal, fail:()=>reject(Error('offline')), deliver:body=>resolve({ok:true,json:async()=>body})
    }))
  });
  ctx.window=ctx;
  script.runInContext(ctx);
  fire('pageshow');
  return {
    by, requests, digests, data:document.documentElement.dataset,
    signal:(name,value)=>source.send(name,value),
    hide(value){document.hidden=value;fire('visibilitychange')},
    selected:()=>by('focus').children.filter(n=>!n.hidden).map(n=>n.id),
    async send(index,part,body){
      assert.equal(requests[index]?.url,'/english/a/SYN-READER/'+part);
      requests[index].deliver(body);await settle();
    },
    async paint(){for(let i=0;i<2;i++){frames.splice(0).forEach(fn=>fn());await settle()}},
    async retry(){
      const pending=[...timers].filter(([,t])=>t.ms===0);
      assert.equal(pending.length,1,'one immediate retry');
      const [id,t]=pending[0];timers.delete(id);t.fn();await settle();
    }
  };
}

async function render(p,index,page){
  await p.send(index,'projection',page);await p.send(index+1,'revision',page);await p.paint();
  assert.equal(p.data.contentHash,page.content_hash);
  assert.equal(p.data.accessEpoch,page.access_epoch);
  assert.equal(p.by('reader').hidden,false);
}

for (const late of ['projection','revision','rejection']) {
  test('source invalidation discards a delayed '+late+' and still retries',async()=>{
    const p=reader();
    if (late!=='projection') await p.send(0,'projection',first);
    const pending=p.requests.at(-1);
    const count=p.requests.length;
    p.signal('invalidated');
    if (late==='rejection') pending.fail(); else pending.deliver(first);
    await settle();await p.paint();
    assert.equal(p.by('reader').hidden,true);
    assert.equal(p.data.renderedRevision,undefined);
    assert.equal(p.requests.length,count,'an invalidated response must not start another read');
    await p.retry();await render(p,count,second);
    assert.deepEqual(p.selected(),['notes-S02']);
  });
}

test('a superseded pair of frames cannot publish a cleared revision',async()=>{
  const p=reader();
  await p.send(0,'projection',first);await p.send(1,'revision',first);
  p.signal('revision',second);
  await p.paint();
  assert.equal(p.by('reader').hidden,true);
  assert.equal(p.data.renderedRevision,undefined);
  assert.equal(p.data.contentHash,undefined);
  await p.retry();await render(p,2,second);
});

test('a delayed link check cannot redirect a verified replacement source',async()=>{
  const p=reader(anchor);
  await p.send(0,'projection',first);await p.send(1,'revision',first);
  p.hide(true);p.hide(false);
  await p.send(2,'projection',second);await p.send(3,'revision',second);
  p.digests[1]();await settle();await p.paint();
  assert.equal(p.data.contentHash,second.content_hash);
  assert.deepEqual(p.selected(),['notes-S02']);
  p.digests[0]();await settle();await p.paint();
  assert.deepEqual(p.selected(),['notes-S02']);
  assert.equal(p.data.contentHash,second.content_hash);
});

test('a matching link still selects its sentence after verification',async()=>{
  const p=reader(anchor);
  await p.send(0,'projection',first);await p.send(1,'revision',first);
  p.digests[0]();await settle();await p.paint();
  assert.deepEqual(p.selected(),['notes-S01']);
  assert.equal(p.data.renderedRevision,'1');
});

test('a manual sentence choice made during link verification takes precedence',async()=>{
  const p=reader(anchor), initial={...first,active_unit_id:'S01'};
  await p.send(0,'projection',initial);await p.send(1,'revision',initial);
  p.by('toc').children.find(row=>row.textContent==='S02').onclick();
  assert.deepEqual(p.selected(),['notes-S02']);
  p.digests[0]();await settle();await p.paint();
  assert.deepEqual(p.selected(),['notes-S02']);
  assert.equal(p.data.renderedRevision,'1');
});

test('a changed source still requires matching projection and revision metadata',async()=>{
  const p=reader();
  await p.send(0,'projection',first);await p.send(1,'revision',second);
  await p.paint();
  assert.equal(p.by('reader').hidden,true);
  assert.equal(p.data.contentHash,undefined);
  assert.deepEqual(p.selected(),[]);
});
