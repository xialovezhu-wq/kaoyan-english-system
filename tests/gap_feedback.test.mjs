// Run the generated script against its own parsed, synthetic page without a network or browser.
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {existsSync, mkdtempSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
import test from 'node:test';
import vm from 'node:vm';

const {root,html} = JSON.parse(execFileSync(process.env.PYTHON || 'python3', ['-B', '-c',
  'import json; from tests.english_pipeline.test_gap_feedback import offline_page; print(json.dumps(offline_page()))'
], {cwd:new URL('..', import.meta.url), encoding:'utf8'}));

function page(height=320) {
  const listeners = {}, frames = [], scrolls = [];
  let active;
  class Element {
    constructor({tag, attrs, children}, parentElement=null) {
      this.tag=tag;
      this.attrs=attrs;
      this.parentElement=parentElement;
      this.open='open' in attrs;
      this.hash=attrs.href;
      this.children=children.map(c => typeof c==='string' ? c : new Element(c,this));
      this.nodes=this.children.filter(c => c instanceof Element);
      this.rect={top:210,bottom:380,height:170};
    }
    get all() {return this.nodes.flatMap(c=>[c,...c.all])}
    get text() {return this.children.map(c=>typeof c==='string'? c : c.text).join('')}
    get visible() {
      if(this.matches('details') && !this.open) return this.nodes[0].text;
      return this.children.map(c=>typeof c==='string'? c : c.visible).join('');
    }
    hasAttribute(name){return name in this.attrs}
    matches(selector){
      if(selector==='a[href^="#"]') return this.tag==='a' && this.hash.startsWith('#');
      if(selector==='details[data-focus][open]') return this.tag==='details' && this.hasAttribute('data-focus') && this.open;
      if(selector.startsWith('[')) return this.hasAttribute(selector.slice(1,-1));
      if(selector.startsWith('.')) return this.attrs.class===selector.slice(1);
      return this.tag===selector;
    }
    contains(child) {return this===child || this.all.includes(child)}
    closest(s) {return this.matches(s) ? this : this.parentElement?.closest(s)}
    querySelectorAll(s) {return this.all.filter(node=>node.matches(s))}
    querySelector(s) {return this.querySelectorAll(s)[0]}
    addEventListener(type,fn) {listeners[type]=fn}
    focus() {active=this}
    getBoundingClientRect() {return this.rect}
    scrollIntoView({block}) {scrolls.push([this,block])}
  }
  const tree=new Element(root);
  const document={
    get activeElement(){return active},
    querySelector:s=>tree.querySelector(s),
    getElementById:id=>tree.all.find(c=>c.attrs.id===id)
  };
  const code=tree.querySelector('script').text;
  vm.runInNewContext(code,{document,innerHeight:height,requestAnimationFrame:fn=>frames.push(fn)});
  const flush=()=>{while(frames.length)frames.shift()()};
  function click(target, settle=true) {
    const before=tree.querySelectorAll('details').filter(t=>t.open);
    listeners.click({target,preventDefault(){}});
    // Native summary activation is the browser's shared keyboard / touch default.
    const summary=target.closest('summary');
    if(summary) summary.parentElement.open=!summary.parentElement.open;
    for(const detail of tree.querySelectorAll('details')){
      if(detail.open!==before.includes(detail)) listeners.toggle({target:detail});
    }
    if(settle) flush();
  }
  const open=(panel,settle)=>click(panel.nodes[0],settle);
  return {tree,open,click,flush,get active(){return active},scrolls,
    one:s=>tree.querySelector(s), all:s=>tree.querySelectorAll(s)};
}

test('coreWordAndExamples: inline choices resolve to the right sentence and source',()=>{
  const ui=page(), [word,phrase]=ui.all('[data-term]');
  ui.open(ui.one('[data-terms]'));
  ui.open(word);
  assert.match(word.visible,/rare.*稀有的.*Rare.*rare birds/);
  ui.open(phrase);
  assert.equal(word.open,false);
  assert.match(phrase.visible,/脱下.*起飞.*组内义.*离开地面/);
  const [exam,teaching]=phrase.querySelectorAll('details').filter(d=>d.querySelector('[data-origin]'));
  ui.open(exam);
  assert.match(exam.visible,/2022-I:p-section2-part-a-2-3.*A flock will take off\./);
  const first=exam.querySelector('[data-gloss]');
  assert.equal(first.nodes[0].text,'flock');
  ui.open(first);
  assert.match(exam.visible,/flock此处 · 鸟群/);
  ui.open(teaching);
  const [second,third]=teaching.querySelectorAll('[data-gloss]');
  ui.open(second);
  assert.equal(first.open,false);
  assert.equal(phrase.open,true);
  assert.match(teaching.visible,/教学变式.*flock此处 · 一群鸟/);
  ui.open(third);
  assert.equal(second.open,false);
  assert.match(teaching.visible,/真题.*flock词典义 · 一群/);
  assert.equal(ui.active,third.nodes[0]);
});

test('viewportAndFocus: open one node, resolve ancestors and avoid late scrolling',()=>{
  const ui=page(260);
  const [outer,inner]=ui.all('[data-node]');
  const tr=ui.one('[data-translation-toggle]');
  assert.ok(tr.open);
  assert.match(tr.visible,/珍稀鸟类起飞了/);
  ui.open(tr);
  assert.doesNotMatch(tr.visible,/珍稀鸟类/);
  ui.open(tr);
  assert.match(tr.visible,/珍稀鸟类/);
  ui.open(ui.one('[data-observation]'));
  assert.match(ui.one('[data-observation]').visible,/稀有的鸟被脱下.*鸟起飞/);
  ui.open(ui.one('[data-structure]'));
  inner.rect={top:91,bottom:400,height:309};
  const before=ui.scrolls.length;
  ui.open(outer,false);
  ui.open(inner);
  assert.equal(ui.scrolls.length,before+1);
  assert.deepEqual(ui.scrolls.at(-1),[inner,'start']);
  assert.equal(outer.open,false);
  assert.match(inner.visible,/定语从句.*飞到此地的.*上层.*pilots.*主语.*飞到这里/);
  ui.click(inner.querySelector('[data-parent]').querySelector('a'));
  assert.equal(inner.open,false);
  assert.equal(outer.open,true);
  assert.equal(ui.active,outer.nodes[0]);
  assert.deepEqual(ui.scrolls.at(-1),[outer,'nearest']);
  ui.click(outer.querySelector('[data-children]').querySelector('a'));
  assert.equal(ui.active,inner.nodes[0]);
  assert.equal(outer.open,false);
});

test('nonemptyDetailsAndTiming: every panel has content and tasks total the published duration',()=>{
  const ui=page(900);
  for(const panel of ui.all('details')){
    assert.equal(panel.nodes[0].tag,'summary');
    assert.ok(panel.nodes[0].text.trim().length);
    assert.ok(panel.text.slice(panel.nodes[0].text.length).trim().length);
  }
  const plan=ui.one('[data-review-plan]');
  const total=plan.querySelectorAll('li').reduce((sum,t)=>sum+Number(t.text.match(/\d+/)[0]),0);
  assert.equal(total,30);
  assert.equal(total,parseInt(plan.querySelector('h2').text,10));
  ui.open(ui.one('[data-terms]'));
  assert.equal(ui.scrolls.length,0);
});

function assertOfflineFixture(){
  assert.match(html,/Rare birds/);
  assert.match(html,/2022-I:p-section2-part-a-2-3/);
  assert.equal(root.children.length,1);
  assert.doesNotMatch(html,/<(?:iframe|object|embed|form|base|link|img|video|audio)\b|\b(?:src|srcset|action)\s*=|https?:\/\//i);
  assert.doesNotMatch(html,/\b(?:fetch|XMLHttpRequest|WebSocket|importScripts)\s*\(|@import|url\s*\(/i);
  assert.equal(html.split('<script>').length,2);
  for(const [,href] of html.matchAll(/href="([^"]+)"/g)){
    assert.ok(href.startsWith('#') || href.startsWith('../../../learning/writing-course-2027/'));
  }
}

test('offlineFixture: only generated content and local study links are present',assertOfflineFixture);

// This function runs inside the synthetic page, after the production script.
async function browserChecks(){
  const result=document.getElementById('browser-receipt');
  const check=(ok,reason)=>{if(!ok)throw new Error(reason)};
  const one=selector=>document.querySelector(selector);
  const panels=[...document.querySelectorAll('details')];
  const tick=(ms=75)=>new Promise(resolve=>setTimeout(resolve,ms));
  const box=node=>{
    if(!node)return null;
    const rect=node.getBoundingClientRect();
    return [getComputedStyle(node).display,node.getClientRects().length,Math.round(rect.top),Math.round(rect.bottom)];
  };
  const visible=node=>node && node.getClientRects().length && node.getBoundingClientRect().height>0;
  let current, step=0, toggle;
  async function activate(panel,link) {
    current=panel;
    step++;
    toggle=null;
    const summary=panel.querySelector(':scope > summary');
    check(visible(summary) && summary.parentElement===panel && summary.tabIndex>=0,'inaccessible control');
    const trigger=link || summary;
    check(visible(trigger),'hidden activation target');
    trigger.scrollIntoView({block:'center',behavior:'instant'});
    const previous=panel.open;
    const onToggle=event=>{
      if(event.target===panel)toggle=[event.oldState,event.newState];
    };
    panel.addEventListener('toggle',onToggle);
    try {
      trigger.click();
      for(let i=0;i<20 && !toggle;i++)await tick(15);
    } finally {
      panel.removeEventListener('toggle',onToggle);
    }
    check(toggle && toggle[1]===(previous?'closed':'open'),'missing or incorrect native toggle');
    await tick();
    check(previous!==panel.open,'native summary activation failed');
    check(document.activeElement===summary,'lost focus');
    const r=summary.getBoundingClientRect();
    check(r.top>=-1 && r.bottom<=innerHeight+1,'summary moved outside the viewport');
  }
  try {
    await tick();
    for(const panel of panels){
      check(panel.firstElementChild.tagName==='SUMMARY' && panel.firstElementChild.textContent.trim(),'missing label');
      check(panel.textContent.slice(panel.firstElementChild.textContent.length).trim(),'empty detail');
    }
    const tr=one('article[data-card] > details[data-translation-toggle]');
    const translation=tr.querySelector(':scope > p[data-translation]');
    check(tr.open && visible(translation) && translation.closest('details')===tr,'initial translation binding');
    await activate(tr);
    check(!tr.open && !translation.getClientRects().length && getComputedStyle(translation).display==='none'
      && !tr.innerText.includes('珍稀鸟类起飞了'),'translation did not close');
    await activate(tr);
    check(tr.open && visible(translation) && translation.innerText.includes('珍稀鸟类起飞了'),'wrong translation');
    await activate(one('[data-observation]'));
    check(one('[data-observation]').innerText.includes('这里在说鸟起飞'),'wrong explanation');
    await activate(one('[data-structure]'));
    const [outer,inner]=document.querySelectorAll('[data-node]');
    await activate(outer);
    await activate(inner);
    check(!outer.open && !outer.querySelector('[data-parent]').getClientRects().length
      && inner.innerText.includes('修饰 pilots') && inner.innerText.includes('飞到这里'),'node binding');
    await activate(outer,inner.querySelector('[data-parent] a'));
    check(outer.open && !inner.open && document.activeElement===outer.querySelector('summary'),'parent focus');
    await activate(one('[data-terms]'));
    const [word,phrase]=document.querySelectorAll('[data-term]');
    await activate(word);
    check(word.innerText.includes('稀有的') && word.innerText.includes('rare birds'),'core word');
    await activate(phrase);
    check(!word.open && !word.querySelector(':scope > p').getClientRects().length
      && phrase.innerText.includes('脱下') && phrase.innerText.includes('离开地面'),'phrase breakdown');
    const exam=one('[data-exam-example]');
    await activate(exam);
    check(exam.innerText.includes('2022-I:p-section2-part-a-2-3'),'exam locator');
    const gloss=exam.querySelector('[data-gloss]');
    await activate(gloss);
    check(gloss.querySelector('summary').innerText==='flock' && gloss.innerText.includes('鸟群'),'ordinary word');
    const alternate=one('[data-other-uses]');
    await activate(alternate);
    const other=alternate.querySelector('[data-gloss]');
    await activate(other);
    check(!gloss.open && !gloss.querySelector('span').getClientRects().length
      && other.innerText.includes('一群鸟') && alternate.innerText.includes('教学变式'),'other sense');
    const total=[...document.querySelectorAll('[data-review-plan] li')].reduce(
      (sum,t)=>sum+Number(t.innerText.match(/\d+/)[0]),0);
    check(total===30 && parseInt(one('[data-review-plan] h2').innerText,10)===total,'minute sum');
    check(document.documentElement.scrollWidth<=innerWidth+1,'horizontal overflow');
    check(!window.fixtureErrors.length,'uncaught page error');
    result.textContent=innerWidth<=540?'narrow':'wide';
    result.dataset.status='pass';
  }catch(error){
    // Keep diagnostics structural: no learning content or page dump in CI logs.
    result.textContent=JSON.stringify({failure:error.message,step,index:panels.indexOf(current),
      open:current?.open,toggle,focus:panels.indexOf(document.activeElement?.closest('details')),
      summary:box(current?.firstElementChild),content:box(current?.firstElementChild?.nextElementSibling),
      panel:box(current),viewport:[innerWidth,innerHeight,Math.round(scrollY)],errors:window.fixtureErrors.length});
    result.dataset.status='fail';
  }
}

function browserDocument(){
  assertOfflineFixture();
  const guard='<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
    +'script-src \'unsafe-inline\'; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'">'
    +'<script>window.fixtureErrors=[];for(const t of ["error","unhandledrejection"])'
    +'addEventListener(t,e=>window.fixtureErrors.push(String(e.message||e.reason)))</script>';
  const checks='<output id="browser-receipt"></output><script>('+browserChecks.toString()+')()</script>';
  return html.replace('<title>',guard+'<title>').replace('</html>',checks+'</html>');
}

test('browserDocument: preflight the exact offline test harness without opening a browser',()=>{
  const scripts=[...browserDocument().matchAll(/<script>([\s\S]*?)<\/script>/g)];
  assert.equal(scripts.length,3);
  for(const [,script] of scripts)new vm.Script(script);
});

const linuxCI=process.env.GITHUB_ACTIONS==='true' && process.platform==='linux';
test('linuxBrowser: native disclosures, source bindings, focus and layout at two widths',
  {skip:!linuxCI},()=>{
    const source=browserDocument();
    const chrome=['/usr/bin/google-chrome','/usr/bin/google-chrome-stable','/usr/bin/chromium',
      '/usr/bin/chromium-browser','/snap/bin/chromium'].find(existsSync);
    assert.ok(chrome,'Preinstalled Chrome or Chromium is required on the Linux Actions runner');
    const dir=mkdtempSync(join(tmpdir(),'synthetic-evening-'));
    try {
      const file=join(dir,'review.html');
      writeFileSync(file,source);
      for(const [width,layout] of [[420,'narrow'],[1120,'wide']]){
        const output=execFileSync(chrome,['--headless','--no-first-run','--no-default-browser-check',
          '--disable-background-networking','--disable-component-update','--disable-extensions','--disable-sync',
          '--host-resolver-rules=MAP * ~NOTFOUND','--disable-default-apps','--disable-gpu',
          '--user-data-dir='+join(dir,'profile-'+width),'--window-size='+width+',800',
          '--virtual-time-budget=6000','--dump-dom',pathToFileURL(file).href],
          {encoding:'utf8',timeout:30000,stdio:['ignore','pipe','pipe']});
        const receipt=output.match(/<output id="browser-receipt"[^>]*>[^<]*<\/output>/)?.[0];
        assert.equal(receipt,'<output id="browser-receipt" data-status="pass">'+layout+'</output>');
      }
    } finally {
      rmSync(dir,{recursive:true,force:true});
    }
  });
