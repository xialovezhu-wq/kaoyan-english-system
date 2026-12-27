// Exercise both native review pages in real, same-origin frames on the isolated Linux CI runner.
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';
import {linuxCI, runOfflineChrome} from './offline_chrome.mjs';

const fixture=JSON.parse(execFileSync(process.env.PYTHON || 'python3',
  ['-B','-m','tests.english_pipeline.writing_browser_fixture'],
  {cwd:new URL('..',import.meta.url),encoding:'utf8'}));
const views=[[1240,'stacked'],[1880,'grid']];

// Only the transport is synthetic. The native scripts, SVG renderer, channel and event handlers run unchanged.
function transport(){
  const state=window.fixture={allowed:true,lookups:[],errors:[]};
  for(const event of ['error','unhandledrejection','securitypolicyviolation']){
    addEventListener(event,()=>state.errors.push(event));
  }
  window.fetch=async (url,options)=>{
    if(url==='/health'){
      const scope=JSON.parse(document.getElementById('review-data')?.textContent || '{}').scope;
      const binding={...scope,token:document.documentElement.dataset.reviewBinding};
      return {ok:state.allowed,json:async()=>({binding})};
    }
    if(url==='/lookup-word' && state.allowed){
      state.lookups.push(JSON.parse(options.body));
      return {ok:true};
    }
    if(url.startsWith('/reading-frequency?') && state.allowed){
      return {ok:true,json:async()=>({hits:0,years:{}})};
    }
    state.errors.push('unexpected request');
    return {ok:false};
  };
}

function frameDocument(name){
  const scripts=[];
  const source=fixture[name].replace(/<script defer src="\/([^"]+)"><\/script>/g,(_,asset)=>{
    assert.ok(['reading-frequency.js','writing-review-word.js'].includes(asset));
    scripts.push(readFileSync(new URL('../english_pipeline/article_web/'+asset,import.meta.url),'utf8'));
    return '';
  });
  assert.equal(scripts.length,2);
  const inspector='window.inspectReview=function(){'+fixture.inspect+'};'+
    'window.inspectDetail=function(){'+fixture.right+'};';
  return source.replace('<head>',()=>'<head><script>('+transport.toString()+')()</script>')
    .replace('</body>',()=>[...scripts,inspector].map(code=>'<script>'+code+'</script>').join('')+'</body>');
}

// This runs in the outer offline document. It observes two distinct production JS realms.
async function exercise(pages){
  const receipt=document.getElementById('browser-receipt');
  const check=(ok,code)=>{if(!ok)throw Error(code)};
  const tick=delay=>new Promise(resolve=>setTimeout(resolve,delay));
  async function waitFor(predicate,reason,limit=80){
    for(let i=0;i<limit;i++){
      if(predicate())return;
      await tick(15);
    }
    throw Error(reason);
  }
  const rect=el=>el.getBoundingClientRect();
  const fit=el=>el && rect(el).width>0 && rect(el).height>0 &&
    el.scrollWidth<=el.clientWidth+1 && el.scrollHeight<=el.clientHeight+1;
  const apart=(a,b)=>a.bottom<=b.top+1 || b.bottom<=a.top+1 || a.right<=b.left+1 || b.right<=a.left+1;
  const equal=(a,b,keys)=>a && b && keys.every(key=>a[key]===b[key]);
  let step='load',index=-1;
  try{
    const frames=pages.map(source=>{
      const frame=document.createElement('iframe');
      frame.srcdoc=source;
      document.querySelector('main').append(frame);
      return frame;
    });
    await waitFor(()=>frames.every(f=>f.contentWindow?.WritingReview && f.contentWindow.inspectReview),'frame readiness');
    const [left,right]=frames.map(f=>f.contentWindow), doc=left.document;
    const one=s=>doc.querySelector(s), all=s=>[...doc.querySelectorAll(s)];
    const released=JSON.parse(one('#review-data').textContent);
    const main=one('#review-analysis'), draft=one('#review-draft-pane'), picker=one('#review-version');
    const expected=innerWidth<1500?'stacked':'grid';
    check(left!==right && apart(...frames.map(rect)) && left.innerWidth>720 && right.innerWidth<right.innerHeight,
      'paired viewports');
    const aligned=version=>released.cards.filter(c=>c.draft_id===version);
    function painted(version){
      const graphs=all('#review-analysis>article:not([hidden]) .sentence-edges');
      check(graphs.length>=aligned(version).length && graphs.every(svg=>svg.querySelector(':scope>path')),
        'SVG paint '+version);
      return aligned(version).map(card=>{
        const svg=doc.getElementById(card.model.root).querySelector('.sentence-edges');
        const paths=[...svg.querySelectorAll(':scope>path')];
        check(paths.length===card.model.edges.length && paths.every(p=>p.getTotalLength()>0) &&
          Math.abs(svg.viewBox.baseVal.width-rect(svg).width)<=1 &&
          Math.abs(svg.viewBox.baseVal.height-rect(svg).height)<=1,'SVG geometry '+version);
        return paths;
      });
    }
    function inspect(version){
      painted(version);
      const view=left.inspectReview(), detail=right.inspectReview(), cards=aligned(version);
      check(view?.visible && detail.visible && view.layout && detail.fits && view.token===detail.token,'visible paired layout');
      check(view.version===version && view.draft.id===version &&
        view.draft.text===released.drafts.find(d=>d.id===version).text,'verbatim draft');
      check(view.cards.length===cards.length,'sentence count');
      const marks=[];
      for(const [i,card] of cards.entries()){
        index=i;
        const actual=view.cards[i], target=card.model;
        check(equal(actual,card,['id','title','body','figure']) && equal(actual.model,target,['root','sentence','translation']),
          'sentence or translation');
        check(target.nodes.length===actual.model.nodes.length && target.nodes.every((n,j)=>
          equal(n,actual.model.nodes[j],['id','text','translation','role'])),'word blocks');
        check(target.edges.length===actual.model.edges.length && target.edges.every((e,j)=>
          equal(e,actual.model.edges[j],['from','to','kind','label'])),'visible directed edges');
        for(const row of card.corrections)marks.push({id:row.id,original:row.original,offset:card.draft_offset+row.offset});
      }
      check(view.marks.length===marks.length && marks.every((m,i)=>view.marks[i].valid &&
        equal(m,view.marks[i],['id','original','offset'])),'redline color, offset or coverage');
    }
    step='layout';
    inspect('first');
    const a=rect(main), b=rect(draft);
    check(Math.abs(a.width/(a.width+b.width)-.6)<.02 && a.right<=b.left+1 && Math.abs(a.top-b.top)<2,
      'column ratio');
    check(main.scrollHeight>main.clientHeight+100 && draft.scrollHeight>draft.clientHeight+100,'insufficient scroll fixture');
    const articles=all('#review-analysis>article:not([hidden])');
    for(const [i,article] of articles.entries()){
      index=i;
      const inside=s=>article.querySelector(s);
      const grid=inside('.sentence-nodes'), style=left.getComputedStyle(grid);
      check(style.display===(expected==='grid'?'grid':'flex') && parseFloat(style.rowGap)<=1.5*parseFloat(style.fontSize),
        'compact diagram layout');
      if(i)check(apart(rect(articles[i-1]),rect(article)) && rect(article).top-rect(articles[i-1]).bottom<=24,'card spacing');
      const en=inside('[data-sentence]'),zh=inside('[data-sentence-translation]'),map=inside('.sentence-map');
      check(rect(en).bottom<=rect(zh).top+1 && rect(zh).bottom<=rect(map).top+1,'sentence overlap');
      const cells=[...grid.querySelectorAll(':scope>.sentence-node')];
      for(const [j,cell] of cells.entries()){
        const tile=cell.querySelector('.viz-tile'), translation=cell.querySelector('.sentence-node-translation');
        const role=cell.querySelector('.sentence-role');
        check([tile,translation,role].every(fit) && rect(tile).bottom<=rect(translation).top+1 &&
          rect(translation).bottom<=rect(role).top+1,'clipped or overlapping bilingual labels');
        check(rect(cell).left>=a.left-1 && rect(cell).right<=a.right+1 &&
          cells.slice(0,j).every(other=>apart(rect(cell),rect(other))),'overlapping chunks');
      }
    }
    const long=articles[1].querySelector('.viz-tile'), range=doc.createRange();
    range.selectNodeContents(long);
    check(long.textContent.length>48 && [...range.getClientRects()].every(r=>
      r.left>=rect(long).left-1 && r.right<=rect(long).right+1 && r.top>=rect(long).top-1 && r.bottom<=rect(long).bottom+1),
      'long phrase outside button');

    step='independent-scroll';
    main.scrollTop=83;
    check(main.scrollTop===83 && draft.scrollTop===0,'analysis moved draft');
    draft.scrollTop=123;
    check(draft.scrollTop===123 && main.scrollTop===83 && !left.scrollY,'draft moved analysis');
    step='node-click';
    const verb=articles[1].querySelector('.viz-tile[data-node-id="verb"]');
    verb.scrollIntoView({block:'center',behavior:'instant'});
    check(verb.contains(doc.elementFromPoint(rect(verb).left+8,rect(verb).top+8)),'obscured node');
    verb.click();
    await waitFor(()=>verb.getAttribute('aria-pressed')==='true' && left.fixture.lookups.length===1,'clickable relation');
    const lookup=left.fixture.lookups[0];
    check(lookup.word==='encourages' && lookup.sentence===articles[1].id &&
      lookup.binding===doc.documentElement.dataset.reviewBinding,'lookup identity');
    doc.dispatchEvent(new left.KeyboardEvent('keydown',{key:'Escape',bubbles:true}));

    step='linked-corrections';
    const anchors=all('.review-draft:not([hidden]) .draft-mark');
    check(anchors.length===2,'two independent correction targets');
    for(const i of [1,0,0]){
      index=i;
      const link=anchors[i], mark=link.hash.slice(1);
      const card=released.cards.find(c=>c.corrections.some(r=>r.id===mark));
      const row=card.corrections.find(r=>r.id===mark);
      link.scrollIntoView({block:'center',behavior:'instant'});
      picker.focus({preventScroll:true});
      const hit=link.getClientRects()[0];
      check(link.contains(doc.elementFromPoint(hit.left+hit.width/2,hit.top+hit.height/2)),'obscured redline');
      const held=draft.scrollTop, before=right.inspectDetail().interaction;
      link.click();
      await waitFor(()=>link.dataset.interaction && right.inspectDetail().interaction===link.dataset.interaction &&
        right.inspectDetail().interaction!==before,'fresh cross-document acknowledgement');
      const shown=right.inspectDetail(), selected=one('#review-analysis>article[data-selected]');
      check(shown.active && shown.visible && shown.fits && shown.recordedMark===mark && shown.original===row.original &&
        shown.corrected===row.replacement && shown.reason===row.reason &&
        shown.evidence===(row.evidence_lines||[]).join('\n'),'wrong detail');
      check(selected?.id===card.id && selected.querySelector('[data-sentence]').textContent===card.model.sentence &&
        selected.querySelector('[data-sentence-translation]').textContent===card.model.translation &&
        rect(selected.querySelector('h3')).top>=a.top-1 && rect(selected.querySelector('.sentence-nodes')).top<a.bottom,
        'wrong visible analysis');
      check(draft.scrollTop===held && !left.scrollY && doc.activeElement===picker && left.fixture.lookups.length===1,
        'selection moved original or pronounced an extra word');
    }
    step='reveal-rewrite';
    const before=left.WritingReview.capture();
    const previousPaths=painted('first').flat();
    check(left.WritingReview.switchDraft('rewrite'),'rewrite control');
    // No timer, resize delivery or remote acknowledgement can run before this assertion.
    painted('rewrite');
    await waitFor(()=>right.inspectReview().noteVisible,'zero-error detail');
    inspect('rewrite');
    check(!right.inspectDetail().active && !right.inspectDetail().original && right.inspectReview().body===aligned('rewrite')[0].body,
      'stale correction on rewritten text');
    step='return-to-first';
    check(left.WritingReview.switchDraft('first'),'first draft control');
    painted('first');
    check(previousPaths.every(path=>!path.isConnected),'previous draft paths were not recomputed');
    await waitFor(()=>right.inspectDetail().recordedMark===before.mark,'selection not restored');
    inspect('first');
    check(equal(left.WritingReview.capture(),before,['analysis','draft','mark','sentence','focus']),'reading position changed');

    step='authorization';
    const stale=new left.BroadcastChannel('writing-review-unrelated-revision');
    stale.postMessage({version:'rewrite',sentence:aligned('rewrite')[0].id,mark:null});
    await tick(50);
    stale.close();
    check(right.inspectDetail().recordedMark===before.mark,'cross-revision selection');
    left.fixture.allowed=right.fixture.allowed=false;
    await waitFor(()=>[left,right].every(w=>!w.document.querySelector('#review-data, #review-analysis, #details') &&
      w.document.body.innerText.includes('no longer available')),'revoked lesson remained visible',140);
    check(!left.fixture.errors.length && !right.fixture.errors.length,'page error or attempted network request');
    receipt.textContent=expected;
    receipt.dataset.status='pass';
  }catch(error){
    receipt.textContent=JSON.stringify({step,index,reason:error.name==='Error'?error.message:error.name,width:innerWidth});
    receipt.dataset.status='fail';
  }
}

function browserDocument(){
  const pages=['overview','detail'].map(frameDocument);
  const data=JSON.stringify(pages).replaceAll('<','\\u003c');
  return '<!doctype html><html><head><meta charset="utf-8">'+
    '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; frame-src \'self\' about:; '+
    'script-src \'unsafe-inline\'; style-src \'unsafe-inline\'; connect-src \'none\'; base-uri \'none\'; form-action \'none\'">'+
    '<style>body{margin:0}main{display:grid;grid-template-columns:minmax(0,7fr) minmax(0,3fr);height:100vh}'+
    'iframe{display:block;width:100%;height:100%;min-width:0;border:none}output{position:fixed;inset:0 auto auto 0}</style>'+
    '</head><body><output id="browser-receipt"></output><main></main><script>document.currentScript.remove();('+
    exercise.toString()+')('+data+')</script></body></html>';
}

test('pairedReviewFixture: native drafts, bilingual cards and exact offline harness, no private candidates',()=>{
  const snapshots=[];
  for(const name of ['overview','detail']){
    const page=frameDocument(name);
    assert.doesNotMatch(page,/advance quietly|Private lesson goal|<script[^>]+\bsrc\s*=|<(?:iframe|object|embed|base|form|img)\b/i);
    for(const [,attrs,code] of page.matchAll(/<script([^>]*)>([\s\S]*?)<\/script>/g)){
      if(attrs.includes('application/json')){
        const value=JSON.parse(code);
        if(attrs.includes('review-data'))snapshots.push(value);
      }else new vm.Script(code);
    }
  }
  assert.equal(snapshots.length,2);
  assert.deepEqual(snapshots[0],snapshots[1]);
  assert.equal(snapshots[0].cards.length,4);
  assert.equal(snapshots[0].cards[1].model.nodes.length,4);
  assert.equal(snapshots[0].cards[0].diagram_source,'corrected');
  assert.deepEqual(fixture.protected.cards.map(c=>c.id),['task']);
  assert.equal(fixture.protected.stage,'attempt');
  assert.doesNotMatch(JSON.stringify(fixture.protected),/make progress|corrections|review_drafts|advance quietly/);
  const outer=[...browserDocument().matchAll(/<script>([\s\S]*?)<\/script>/g)];
  assert.equal(outer.length,1);
  new vm.Script(outer[0][1]);
});

test('linuxWritingReview: actual paired layout, long bilingual nodes, cross-page clicks and revocation',
  {skip:!linuxCI},()=>runOfflineChrome(browserDocument(),views));
