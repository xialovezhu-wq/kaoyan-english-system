// Offline postMessage schedules for the real frequency client. No browser or HTTP service.
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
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
      if(selector.includes('[data-node-id]'))return this.chunk;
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
    click(form,chunk){
      const target=new Element('button');
      if(chunk)target.chunk={textContent:chunk};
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
    get rows(){return panel?.children.slice(1).map(row=>row.children.map(cell=>cell.textContent))??[]},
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

function frameResults(){
  const messages=[],doc=client({parent:{postMessage:data=>messages.push(data)}});
  return (word,entries,chunk)=>{
    doc.click(word,chunk);
    const request=messages.shift();
    assert.ok(request,'click must start a lookup');
    doc.receive({type:'english-reading-frequency-result',id:request.id,entries});
    return doc.rows;
  };
}

test('native and review clients preserve real zero results and count all 17 hit years',async()=>{
  const years=Object.fromEntries(Array.from({length:17},(_,i)=>[2010+i,4]));
  for(const pathname of ['/english/a/SYN-TEST','/review']){
    const output=[{form:'made progress',hits:68,texts:68,years},{form:'harbor',hits:0,texts:0,years:{}},
                  {form:'harbor',hits:0,texts:0,years:{2026:1}}];
    const doc=client({pathname,request:async()=>({ok:true,json:async()=>output.shift()})});
    doc.click('Made progress');await settle();
    assert.deepEqual(doc.rows,[['Made progress · 原样 68 次',
      Object.keys(years).map(year=>year+' 年 4 次').join('、')]]);
    doc.click('harbor');await settle();
    assert.deepEqual(doc.rows,[['harbor · 原样 0 次','暂无命中年份']]);
    doc.click('harbor');await settle();
    assert.deepEqual(doc.rows,[['harbor · 词频暂不可用']]);
  }
});

test('only the exact native lexicon key matches a requested surface, including acronyms',()=>{
  const show=frameResults();
  for(const [asked,key,wrong] of [
    ['US','US','us'],['us','us','US'],['Us','us','US'],['IT','IT','it'],['it','it','IT'],
    ['WHO','WHO','who'],['Who','who','WHO'],['U.S.','U.S.','US'],['U.S','U.S','U.S.'],
    ['US Study','US study','us study'],['Us Study','us study','US study'],
    ['W.T.O. Talks','W.T.O. talks','w.t.o. talks'],['FOLLOW','follow','FOLLOW'],
    ['Café','café','cafe'],['Straße','strasse','straße'],['ＡＩ','AI','ai'],
    ['Harbor','harbor','orchard']
  ]){
    assert.deepEqual(show(asked,[result(key,3)]),[[asked+' · 原样 3 次','2024 年 3 次']],asked);
    assert.deepEqual(show(asked,[result(wrong,3)]),[[asked+' · 词频暂不可用']],asked);
  }
});

test('the client accepts the Python lexicon echo for every native acronym and ordinary case variant',()=>{
  const probes=JSON.parse(execFileSync(process.env.PYTHON || 'python3',['-B','-c',`
import json
from english_pipeline.exam_lexicon import ACRONYMS, WORD, key
forms = {"Harbor", "harbor", "HARBOR", "Made progress", "Café", "Straße", "ＡＩ", "Don't", "Part-time"}
for term in ACRONYMS:
    forms.update([term, term.title(), term.lower(), ".".join(term) + ".", term + " Study", "The " + term])
def echo(value):
    normalized = key(value)
    return normalized if " ".join(WORD.findall(normalized)) == normalized else None
print(json.dumps([(value, echo(value)) for value in sorted(forms)]))
`],{cwd:new URL('../',import.meta.url),encoding:'utf8'}));
  const show=frameResults();
  for(const [asked,echo] of probes){
    // The native lexicon also has non-word entries such as R&D, outside both lookup grammars.
    if(echo===null){
      const doc=client({parent:{postMessage:()=>assert.fail('unexpected lookup: '+asked)}});
      doc.click(asked);
      assert.equal(doc.open,false);
      continue;
    }
    assert.deepEqual(show(asked,[result(echo,1)]),[[asked+' · 原样 1 次','2024 年 1 次']],asked);
    const wrong=echo===echo.toLowerCase()?echo.toUpperCase():echo.toLowerCase();
    if(wrong!==echo)assert.deepEqual(show(asked,[result(wrong,1)]),[[asked+' · 词频暂不可用']],asked);
  }
});

test('mismatched counts, invalid year maps and malformed reply types cannot become counts',()=>{
  const show=frameResults(),ok=result('harbor',2);
  const unavailable=[['harbor · 词频暂不可用']];
  for(const entries of [null,undefined,'wrong',{}, {0:ok}, [], [null],[{}],[false],['wrong']]){
    assert.deepEqual(show('harbor',entries),unavailable);
  }
  for(const value of [-1,0.5,true,false,'2',null,undefined,Infinity,NaN,Number.MAX_SAFE_INTEGER+1,[],{}]){
    for(const row of [{...ok,hits:value},{...ok,years:{2024:value}},{...ok,form:value}]){
      assert.deepEqual(show('harbor',[row]),unavailable);
    }
  }
  for(const years of [null,undefined,1,true,'2024',[],new Map(),new Date()]){
    assert.deepEqual(show('harbor',[{...ok,hits:0,years}]),unavailable);
  }
  for(const year of [2009,2027,'02010','2010 ','02025','2e3','2024.0','２０２４','year']){
    assert.deepEqual(show('harbor',[{...ok,years:{[year]:2}}]),unavailable);
  }
  for(const years of [{},{2010:1},{2010:2,2026:1},{2010:2,2026:0},{2010:3,2026:-1},
                      {2010:1.5,2026:0.5},{2010:1,2026:'1'}]){
    assert.deepEqual(show('harbor',[{...ok,years}]),unavailable);
  }
  assert.deepEqual(show('harbor',[{...ok,years:{2026:1,2010:1}}]),
                   [['harbor · 原样 2 次','2010 年 1 次、2026 年 1 次']]);
});

test('word and phrase slots validate independently without trusting reply size or order',()=>{
  const show=frameResults(),word=result('US',3),phrase=result('US policy',2);
  const wordOk=['单词 US · 原样 3 次','2024 年 3 次'],wordBad=['单词 US · 词频暂不可用'];
  const phraseOk=['整组 US policy · 原样 2 次','2024 年 2 次'],phraseBad=['整组 US policy · 词频暂不可用'];
  for(const [entries,expected] of [
    [[word,phrase],[wordOk,phraseOk]],[[phrase,word],[wordBad,phraseBad]],
    [[result('us',3),phrase],[wordBad,phraseOk]],[[word,result('us policy',2)],[wordOk,phraseBad]],
    [[word,word],[wordOk,phraseBad]],[[word],[wordOk,phraseBad]],
    [[undefined,phrase],[wordBad,phraseOk]],[[word,phrase,result('extra',99)],[wordOk,phraseOk]],
    [[{...word,hits:1},phrase],[wordBad,phraseOk]],[[word,{...phrase,years:{2027:2}}],[wordOk,phraseBad]],
    [null,[wordBad,phraseBad]]
  ])assert.deepEqual(show('US',entries,'US policy'),expected);
});
