// Offline postMessage schedules for the real frequency client. No browser or HTTP service.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const code = new vm.Script(readFileSync(new URL('../english_pipeline/article_web/reading-frequency.js', import.meta.url),'utf8'));
const settle = () => new Promise(resolve=>setImmediate(resolve));
const result = (form,hits) => ({form,hits,texts:1,years:{2024:hits}});

function client({parent,seed=0,request,pathname='/english/a/SYN-TEST',withCrypto=true,randomValues}={}) {
  const listeners={},timers=new Map();
  const on=(name,fn)=>{listeners[name]=fn};
  let serial=0, panel;
  class Element {
    constructor(tag){this.tag=tag;this.children=[];this.dataset={};this.textContent=''}
    append(...nodes){this.children.push(...nodes)}
    replaceChildren(...nodes){this.children=nodes}
    setAttribute(){}
    getClientRects(){return [{}]}
    after(child){panel=child;child.isConnected=true}
    remove(){this.isConnected=false;if(panel===this)panel=null}
    closest(selector){
      if(this.tag==='button' && selector.includes('.word-form'))return this;
      if(selector.startsWith('p,'))return this.parentElement;
      return null;
    }
  }
  const ctx=vm.createContext({
    Element,URLSearchParams,location:{pathname},addEventListener:on,
    document:{addEventListener:on,createElement:tag=>new Element(tag)},
    setTimeout(fn){timers.set(++serial,fn);return serial},clearTimeout:id=>timers.delete(id),
    crypto:withCrypto ? {getRandomValues:randomValues??(buffer=>buffer.fill(Math.floor(seed*2**32)))} : undefined,
    Math:Object.assign(Object.create(Math),{random:()=>seed}),
    fetch:request
  });
  ctx.window=ctx;ctx.parent=parent||ctx;
  code.runInContext(ctx);
  return {
    bridge:ctx.EnglishReadingFrequency,
    click(form){
      const target=new Element('button');
      target.textContent=form;target.parentElement=new Element('p');
      listeners.click({target});
    },
    close(){listeners.keydown({key:'Escape'})},
    receive(data){listeners.message({source:parent,data})},
    timeout(){
      assert.equal(timers.size,1);
      const [id,fn]=timers.entries().next().value;
      timers.delete(id);fn();
    },
    get text(){return panel?.children[1]?.children[0]?.textContent??null},
    get open(){return !!panel},
    get waiting(){return timers.size}
  };
}

function controlledFetch(){
  const pending=[];
  return {
    pending,
    request(url){
      return new Promise(resolve=>{
        const form=new URLSearchParams(url.split('?')[1]).get('form');
        pending.push({url,form,send:hits=>resolve({ok:true,json:async()=>result(form,hits)})});
      });
    }
  };
}

test('a delayed reply cannot reach a replacement document through the same frame address',async()=>{
  let traces=0;
  for(const withCrypto of [true,false]) for(const sameForm of [false,true]) for(const close of [false,true]) {
    for(const order of ['before-dispatch','old-first','new-first']){
      const network=controlledFetch(), host=client({request:network.request});
      const incoming=[];
      const parent={postMessage:data=>incoming.push(data)};
      // Navigation changes the receiving document while the address held by the parent stays the same.
      let doc=client({parent,seed:0,withCrypto});
      const frame={postMessage:data=>doc.receive(data)};
      const dispatch=()=>host.bridge.reply({source:frame,data:incoming.shift()});
      doc.click('orchard');dispatch();
      if(close)doc.close();
      doc=client({parent,seed:0.75,withCrypto});
      const current=sameForm?'orchard':'harbor';
      doc.click(current);
      if(order!=='before-dispatch')dispatch();
      if(order==='new-first'){
        network.pending[1].send(27);await settle();
        assert.ok(doc.text.includes(current)&&doc.text.includes('27'));
      }
      const visible=doc.text,waiting=doc.waiting;
      network.pending[0].send(11);await settle();
      assert.equal(doc.text,visible,'old counts cannot update the replacement panel');
      assert.equal(doc.waiting,waiting,'an old message cannot cancel the current timeout');
      if(order==='before-dispatch')dispatch();
      if(order!=='new-first'){network.pending[1].send(27);await settle()}
      assert.equal(network.pending.length,2);
      assert.ok(doc.text.includes(current)&&doc.text.includes('27'));
      assert.equal(doc.waiting,0);
      traces++;
    }
  }
  assert.equal(traces,24);
});

test('a throwing random provider leaves frame clicks and reply matching usable',()=>{
  const messages=[],parent={postMessage:data=>messages.push(data)};
  const randomValues=()=>{throw new Error('unavailable in this environment')};
  client({parent,seed:0.25,randomValues}).click('orchard');
  const replacement=client({parent,seed:0.75,randomValues});
  replacement.click('harbor');
  assert.equal(messages.length,2);
  const [old,fresh]=messages;
  assert.ok(Number.isSafeInteger(fresh.id));
  replacement.receive({type:'english-reading-frequency-result',id:old.id,entries:[result('orchard',11)]});
  assert.equal(replacement.text,null);
  assert.equal(replacement.waiting,1);
  replacement.receive({type:'english-reading-frequency-result',id:fresh.id,entries:[result('harbor',27)]});
  assert.ok(replacement.text.includes('harbor')&&replacement.text.includes('27'));
  assert.equal(replacement.waiting,0);
});

test('numeric messages remain compatible in both directions and Escape still cancels the panel',async()=>{
  const messages=[],parent={postMessage:data=>messages.push(data)};
  const child=client({parent,seed:1-Number.EPSILON});
  child.click('orchard');child.click('harbor');
  assert.ok(messages.every(m=>m.type==='english-reading-frequency'&&Number.isSafeInteger(m.id)));
  assert.notEqual(messages[0].id,messages[1].id);
  const reply=(request,hits)=>child.receive({type:'english-reading-frequency-result',id:request.id,
    entries:[result(request.forms[0],hits)]});
  reply(messages[0],11);assert.equal(child.text,null);
  child.timeout();reply(messages[1],27);
  assert.ok(child.text.includes('harbor')&&child.text.includes('27'));
  child.click('willow');child.close();reply(messages[2],35);assert.equal(child.open,false);
  const network=controlledFetch(),host=client({request:network.request});
  let legacy;
  host.bridge.reply({data:{type:'english-reading-frequency',id:1,forms:['tree','tree cover']},
    source:{postMessage:r=>{legacy=r}}});
  network.pending[1].send(9);network.pending[0].send(17);await settle();
  assert.equal(legacy.id,1);assert.equal(legacy.type,'english-reading-frequency-result');
  assert.deepEqual(Array.from(legacy.entries,e=>[e.form,e.hits]),[['tree',17],['tree cover',9]]);
});

for(const [pathname,endpoint] of [['/english/a/SYN-TEST','/english/reading-frequency'],['/review','/reading-frequency']]){
  test('native word clicks keep the latest panel on '+endpoint,async()=>{
    const network=controlledFetch(),doc=client({pathname,request:network.request});
    doc.click('orchard');doc.click('harbor');
    assert.deepEqual(network.pending.map(q=>q.url),[endpoint+'?form=orchard',endpoint+'?form=harbor']);
    network.pending[1].send(27);await settle();
    const latest=doc.text;
    assert.ok(latest.includes('harbor')&&latest.includes('27'));
    network.pending[0].send(11);await settle();assert.equal(doc.text,latest);
    doc.close();assert.equal(doc.open,false);
  });
}
