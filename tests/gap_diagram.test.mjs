// Exercise the actual template and its click handlers in an offline, in-memory DOM.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../codex-skill-sources/kaoyan-english-intensive-reading/assets/sentence-diagram.html', import.meta.url), 'utf8');
const code = new vm.Script(source.split('<script>')[1].split('</script>')[0]);

class Element {
  constructor(tag, cls = '') {
    this.tagName = tag.toUpperCase();
    this.className = cls;
    this.dataset = {};
    this.attrs = {};
    this.children = [];
    this.listeners = {};
    this.style = {setProperty(){}};
    this.classList = {
      add: name => { this.className += ' ' + name; },
      contains: name => this.className.split(' ').includes(name)
    };
  }
  set textContent(text) { this.replaceChildren(String(text)); }
  get textContent() { return this.children.map(x => x.textContent ?? x).join(''); }
  get visible() {
    if (this.hidden) return '';
    return this.children.map(x =>
      this.tagName === 'DETAILS' && !this.open && x.tagName !== 'SUMMARY' ? '' : x.visible ?? x).join('');
  }
  get childElementCount() { return this.children.filter(x => x instanceof Element).length; }
  hasChildNodes() { return Boolean(this.children.length); }
  append(...items) {
    for (const item of items) {
      if (item instanceof Element) item.parentElement = this;
      this.children.push(item);
    }
  }
  prepend(...items) { this.replaceChildren(...items, ...this.children); }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  after(item) {
    const siblings = this.parentElement.children;
    siblings.splice(siblings.indexOf(this) + 1, 0, item);
    item.parentElement = this.parentElement;
  }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  addEventListener(name, handler) { (this.listeners[name] ??= []).push(handler); }
  click() {
    for (const handler of this.listeners.click ?? []) handler();
    if (this.tagName === 'SUMMARY') this.parentElement.open = !this.parentElement.open;
  }
  closest(selector) {
    for (let node = this; node; node = node.parentElement) {
      if (node.matches(selector)) return node;
    }
    return null;
  }
  matches(selector) {
    if (selector.startsWith('#')) return (this.id || this.attrs.id) === selector.slice(1);
    if (selector.startsWith('.')) return this.classList.contains(selector.slice(1));
    if (selector.startsWith('[')) return selector.slice(1, -1) in this.attrs;
    return this.tagName === selector.toUpperCase();
  }
  querySelectorAll(selector) {
    return this.children.filter(x => x instanceof Element).flatMap(x =>
      [...(x.matches(selector) ? [x] : []), ...x.querySelectorAll(selector)]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
  contains(target) { return target === this || this.children.some(x => x instanceof Element && x.contains(target)); }
  getClientRects() { return []; }
  focus() { this.focused = true; }
  scrollIntoView() {}
  cloneNode() {
    const copy = new Element(this.tagName, this.className);
    copy.attrs = {...this.attrs};
    copy.hidden = this.hidden;
    copy.append(...this.children.map(x => x.cloneNode?.(true) ?? x));
    return copy;
  }
}

function shell() {
  const stack = [new Element('main')];
  for (const [token] of source.split('<style>')[0].matchAll(/<[^>]+>/g)) {
    if (token.startsWith('</')) { stack.pop(); continue; }
    const el = new Element(token.match(/^<(\w+)/)[1], token.match(/class="([^"]+)"/)?.[1]);
    for (const [attr] of token.matchAll(/data-[\w-]+/g)) el.setAttribute(attr, '');
    el.hidden = token.includes(' hidden');
    stack.at(-1).append(el);
    stack.push(el);
  }
  const root = stack[0].children[0];
  root.id = 'synthetic';
  return root;
}

function mount(node, extra = {}) {
  const root = shell();
  const data = {sentence:node.text, translation:node.translation, nodes:[node], edges:[], ...extra};
  const document = {
    createElement: tag => new Element(tag), createTextNode: text => text,
    getElementById: id => id.endsWith('-data') ? {textContent: JSON.stringify(data)} : root
  };
  const context = vm.createContext({document, addEventListener(){}, ResizeObserver:class { observe(){} disconnect(){} }});
  context.window = context;
  context.parent = context;
  code.runInContext(context);
  return root;
}

test('regular reading diagrams never acquire a writing review layout listener', () => {
  const root = mount(block('Reading sample', '阅读例句'));
  const tile = root.querySelector('.viz-tile');
  assert.equal(tile.closest('#synthetic'), root);
  assert.equal(tile.closest('#review-analysis'), null);
  assert.equal(root.listeners['writing-review-layout'], undefined);
  for (const diagram of root.querySelectorAll('.sentence-map')) {
    assert.equal(diagram.listeners['writing-review-layout'], undefined);
  }
});

function block(text, translation, extra = {}) {
  return {id:'n', text, translation, role:'phrase', row:0, column:0, span:6,
          parts:[{text, translation, role:'phrase'}], ...extra};
}
const part = (text, translation) => ({text, translation, role:'word'});
const word = (form, meaning, extra = {}) => ({
  item:form, source_form:form, context_meaning:meaning, evidence_kind:'language_reference',
  sense_cue:'Clue for ' + form, reference:{status:'unavailable', counts:null}, ...extra
});
const clickBlock = root => {
  root.querySelector('.viz-tile').click();
  const detail = root.querySelector('.sentence-detail');
  assert.equal(detail.hidden, false);
  return detail;
};
const usage = (meaning, example, translation, locator) => ({
  meaning, example, translation, locator, diagram:{sentence:example, translation, edges:[], nodes:[block(example, translation)]}
});
const comparison = (extra = {}) => ({
  label:'补充对照', target_text:'wait', target_translation:'等候', text:'weight', translation:'重量',
  distinction:'Use the final consonant.', status:'candidate', highlight:['ai', 'ei'], ...extra
});
const info = {status:'ready', item:'wait', counts:{I:4, II:8, I_legacy:2}, coverage:{I:'Era I',II:'Era II',legacy:'Legacy'}};

test('mixed details follow whole English occurrences, including overlapping repeated phrases', () => {
  const root = mount(block('take off then take it', '起飞后拿走它', {
    parts:[part('it','它'), part('then','然后')],
    vocabulary:[word('take','拿走'), word('take off','起飞')]
  }));
  const detail = clickBlock(root);
  const ordered = detail.querySelector('.sentence-vocabulary').visible;
  const positions = ['起飞', '然后', '拿走', '它'].map(s => ordered.indexOf(s));
  assert.ok(positions.every((x, i) => x >= 0 && (!i || x > positions[i-1])), ordered);
  const boundary = clickBlock(mount(block('their plan for he and I', '一项计划', {
    parts:[part('plan','计划')], vocabulary:[word('he','他'), word('I','我')]
  }))).querySelector('.sentence-vocabulary').visible;
  assert.ok(boundary.indexOf('计划') >= 0 && boundary.indexOf('计划') < boundary.indexOf('他'), boundary);
});

test('legacy part arrows follow unique source spans and reject ambiguous or overlapping guesses', () => {
  const detail = clickBlock(mount(block('stay very still', '别动', {
    parts:[part('still','静止'), part('stay','保持'), part('very','非常')]
  })));
  const tiles = detail.querySelectorAll('.viz-tile');
  assert.deepEqual(tiles.map(t=>t.textContent), ['stay', 'very', 'still']);
  tiles[1].click();
  assert.equal(tiles[1].attrs['aria-pressed'], 'true');
  for (const [phrase, parts] of [
    ['go then go', ['go','then']], ['go go go now', ['go go','now']], ['stay very still', ['very still','still']],
    ['we wait', ['we','we']], ['the rain', ['he','rain']], ['stay still', ['stay','gone','still']]
  ]) {
    const detail = clickBlock(mount(block(phrase, '短语', {parts:parts.map(t => part(t, '释义'))})));
    assert.equal(detail.querySelector('.sentence-breakdown'), null, phrase);
  }
});

test('opening a feedback contrast shows both cited bilingual examples and counts in that row', () => {
  const root = mount(block('wait', '等候', {
    comparisons:[comparison()],
    vocabulary:[word('wait', '等候', {reference:info, exam_usages:[usage('等候','We wait.','我们等待。','2090 I')]} )],
    comparison_vocabulary:[word('weight', '重量', {exam_usages:[usage('重量','Its weight fell.','重量下降。','2088 II')]})]
  }), {reading_feedback:[{node:'n', span:'wait', quote:'重量', correction:'等候', cue:'Check the verb.'}]});
  const row = root.querySelector('.reading-point');
  assert.ok(row.visible.includes('Check the verb.'));
  assert.ok(!row.visible.includes('2090 I'));
  row.querySelector('summary').click();
  for (const text of ['Use the final consonant.', '英一 4 次', '词频暂不可用', 'We wait.', '我们等待。',
                      '2090 I', 'Its weight fell.', '重量下降。', '2088 II']) {
    assert.ok(row.visible.includes(text), text + ' / ' + row.visible);
  }
  assert.equal(root.querySelector('.sentence-detail').hidden, true);
  row.querySelector('summary').click();
  assert.ok(!row.visible.includes('2090 I'));
});

test('confirmed distinction stays on the correction row and candidates are never confirmed', () => {
  for (const status of ['confirmed', 'candidate']) {
    const root = mount(block('wait','等候',{comparisons:[comparison({status})]}), {
      reading_feedback:[{node:'n',span:'wait',quote:'重量',correction:'等候'}]
    });
    const row = root.querySelector('.reading-point');
    assert.equal(row.visible.includes('已确认'), status === 'confirmed');
    assert.equal(row.visible.includes('Use the final consonant.'), status === 'confirmed');
  }
});

test('normal word click shows examples immediately and still toggles the example structure', () => {
  const root = mount(block('wait', '等候', {vocabulary:[word('wait','等候', {
    exam_usages:[usage('等候','They wait.','他们等待。','2089 Paper I, Text 2')]
  })]}));
  const detail = clickBlock(root);
  assert.ok(detail.visible.includes('They wait.') && detail.visible.includes('他们等待。'));
  assert.ok(detail.visible.includes('2089 Paper I, Text 2'));
  const trigger = detail.querySelector('.exam-toggle');
  const map = detail.querySelector('.exam-map');
  assert.equal(map.hidden,true);
  trigger.click();
  assert.equal(trigger.attrs['aria-expanded'],'true');
  assert.equal(map.hidden,false);
  assert.equal(map.querySelector('.viz-tile').textContent,'They wait.');
  trigger.click();
  assert.equal(map.hidden,true);
  assert.ok(detail.visible.includes('他们等待。'));
  detail.querySelector('.btn').click();
  assert.equal(detail.hidden,true);
  assert.equal(root.querySelector('.viz-tile').focused,true);
});

test('unavailable frequency is explicit, with verified zero kept distinct', () => {
  for (const ready of [false, true]) {
    const reference = ready ? {...info,counts:{I:0,II:0,I_legacy:0}} : undefined;
    const detail = clickBlock(mount(block('wait', '等候', {vocabulary:[word('wait','等候',{reference})]})));
    assert.equal(detail.visible.includes('词频暂不可用'), !ready);
    assert.equal(detail.visible.includes('英一 0 次'), ready);
    assert.ok(detail.visible.includes('Clue for wait'));
  }
  for (const reference of [{status:'ready',counts:{}}, {status:'unavailable', counts:{I:0,II:0}}]) {
    const detail = clickBlock(mount(block('wait','等候',{vocabulary:[word('wait','等候',{reference})]})));
    assert.ok(detail.visible.includes('词频暂不可用') && !detail.visible.includes('英一 0 次'));
  }
});

test('one sense is shown once across the heading, parts, vocabulary and dictionary gloss', () => {
  const detail = clickBlock(mount(block('wait','等候',{parts:[part('wait','等候')], vocabulary:[
    word('wait','等候',{meanings:[{pos:'v.',meaning:'等候',example:'Wait here.',translation:'在这儿等。'},
                                  {pos:'n.',meaning:'等待的时间',example:'A long wait.',translation:'很久。'}]})
  ]})));
  assert.equal(detail.visible.split('等候').length - 1, 1, detail.visible);
  assert.ok(detail.visible.includes('等待的时间') && detail.visible.includes('Wait here.'));
});

test('cross-article history has provenance and exact duplicates preserve separate new information', () => {
  const observation = {key:'word:wait', scope_match:'other_article', study_date:'2090-05-06',
    source_article:'SYN-OLD', first_attempt:'重量', correction:'等候',
    later_observation:'A later independent use.',followup_status:'independent'};
  const entry = word('wait','等候',{user_translation:'重量',issue:'sense',evidence_kind:'current_translation'});
  const detail = clickBlock(mount(block('wait','等候',{personal_observation:observation,vocabulary:[entry]})));
  assert.ok(detail.visible.includes('SYN-OLD') && detail.visible.includes('2090-05-06'), detail.visible);
  assert.ok(detail.visible.includes('A later independent use.'));
  for (const text of ['重量','等候']) assert.equal(detail.visible.split(text).length - 1,1,detail.visible);
  const changed = {...observation, first_attempt:'守候', correction:'侍候'};
  const different = clickBlock(mount(block('wait','等候',{personal_observation:changed,vocabulary:[entry]})));
  assert.ok(different.visible.includes('守候') && different.visible.includes('侍候'));
  const incomplete = {...observation, source_article:undefined, first_attempt:'UNKNOWN-ORIGIN'};
  const unknown = clickBlock(mount(block('wait','等候',{personal_observation:incomplete,vocabulary:[entry]})));
  assert.ok(!unknown.visible.includes('UNKNOWN-ORIGIN') && unknown.visible.includes('Clue for wait'));
});

test('old corrections with no new evidence do not repeat the current explanation', () => {
  const observation = {key:'word:wait',scope_match:'exact_unit',first_attempt:'重量',correction:'等候'};
  const entry = word('wait','等候',{user_translation:'重量', issue:'sense', evidence_kind:'current_translation'});
  const root = mount(block('wait','等候',{personal_observation:observation,vocabulary:[entry]}));
  const detail = clickBlock(root);
  for (const text of ['重量','等候']) assert.equal(detail.visible.split(text).length - 1,1);
  assert.ok(!detail.visible.includes('上次读法'));
});

test('switching a word clears the prior examples and restores the current click target', () => {
  const first = block('wait', '等候', {vocabulary:[word('wait','等候', {
    exam_usages:[usage('等候','They wait.','他们等待。','2089 I')]
  })]});
  const second = {...block('here', '这里', {vocabulary:[word('here','这里')]}), id:'m', row:1};
  const root = mount(first, {sentence:'Wait here.', translation:'在这里等候。', nodes:[first,second]});
  const [a,b] = root.querySelectorAll('.viz-tile');
  const detail = clickBlock(root);
  detail.querySelector('.exam-toggle').click();
  b.click();
  assert.ok(detail.visible.includes('Clue for here') && !detail.visible.includes('2089 I'));
  assert.equal(a.attrs['aria-expanded'],'false');
  assert.equal(b.attrs['aria-expanded'],'true');
  detail.querySelector('.btn').click();
  assert.equal(b.focused, true);
});

test('historical cards stay historical and label concrete sense errors in plain and highlighted cards', () => {
  const sense = comparison({text:'wait', translation:'重量', status:'sense', label:'你的原译', highlight:['等','重']});
  for (const marked of [true,false]) {
    const card = {...sense};
    if (!marked) delete card.highlight;
    const root = mount(block('wait','等候',{comparisons:[card]}));
    const detail = clickBlock(root);
    assert.ok(detail.visible.includes('你当时的误译'),detail.visible);
  }
  const historical = {...sense, status:'candidate', text:'weight', label:'补充对照'};
  delete historical.highlight;
  const root = mount(block('wait','等候',{personal_observation:{key:'word:wait', scope_match:'other_article',
    source_article:'SYN-OTHER',study_date:'2091-01-02',contrasts:[historical]}}));
  assert.equal(root.querySelector('.contrast-overview'),null);
  const text = clickBlock(root).visible;
  for (const value of ['weight','重量','Use the final consonant.','可能混淆']) assert.ok(text.includes(value),text);
});

test('historical lookup cards show only complete public pairs with the right word and provenance', () => {
  const history = {key:'word:wait', scope_match:'other_article', study_date:'2090-05-06', source_article:'SYN-EX',
    contrasts:[{target:'wait', target_meaning:'等候', other:'weight', other_meaning:'重量', distinction:'mass',
                applies_when:'privatecondition', status:'candidate'},
               {target:'wait', target_meaning:'等候', other:'incomplete', distinction:'unshown'}]};
  const visible = (observation, extra = {}) =>
    clickBlock(mount(block('wait', '等候', {personal_observation:observation, ...extra}))).visible;
  const shown = visible(history);
  for (const value of ['weight', 'mass']) assert.ok(shown.includes(value), shown);
  for (const value of ['privatecondition', 'incomplete', 'unshown']) assert.ok(!shown.includes(value), shown);
  for (const suppressed of [
    visible({...history, source_article:undefined}), visible({...history, study_date:undefined}),
    visible({...history, key:'syntax:wait'}), visible(history, {translation_protected:true}),
    visible(history, {parts:[{...part('wait','等候'),translation_protected:true}]}),
    visible(history, {vocabulary:[word('blue','蓝'), word('green','绿')]})
  ]) assert.ok(!suppressed.includes('weight'), suppressed);
});

test('legacy frequency records keep actual counts separate from missing coverage and counting mode', () => {
  for (const coverage of [{}, undefined, null, {I:'Recorded years', II:' ', legacy:null}]) {
    for (const legacy of [0, undefined, -1]) {
      const reference = {status:'ready', item:'wait', counts:{I:3, II:0, I_legacy:legacy}, coverage};
      const result = clickBlock(mount(block('wait','等候',{vocabulary:[word('wait','等候',{reference})]}))).visible;
      assert.match(result, /英一 3 次 · 英二 0 次/);
      assert.match(result, /英语二 统计范围未记录/);
      assert.ok(result.includes(coverage?.I || '英语一 统计范围未记录'));
      assert.ok(result.includes(legacy === 0 ? '旧统考参考 0 次' : '旧统考次数未记录'));
      assert.doesNotMatch(result, /undefined|null|NaN|按原词形统计|含词形变化|词频暂不可用/);
    }
  }
  const reference = {...info, count_mode:'lemma', source_form_counts:{I:2}};
  const result = clickBlock(mount(block('waited','等过',{vocabulary:[word('waited','等过',{reference})]}))).visible;
  assert.match(result, /英一 4 次 · 英二 8 次/);
  assert.match(result, /含词形变化/);
  assert.doesNotMatch(result, /undefined|null|NaN/);
});
