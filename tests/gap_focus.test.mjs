import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

test('review_figure follows only its assigned question tab on every switch', () => {
  const listen = () => {};
  const element = () => ({addEventListener:listen});
  const context = vm.createContext({
    location:{pathname:'/english/a/SYNTHETIC', hash:''}, history:{}, URLSearchParams,
    addEventListener:listen, matchMedia:element, window:{},
    document:{addEventListener:listen, getElementById:element}
  });
  const script = readFileSync(new URL('../english_pipeline/article_web/reader.js', import.meta.url), 'utf8');
  new vm.Script(script).runInContext(context);
  const tabs = {STEM:'Which detail?', A:'A chair.', B:'A train.', C:'A cloud.', D:'A bird.'};
  for (const assigned of Object.keys(tabs)) {
    const review = {id:'review', role:'review_figure', actor:'assistant', tab:assigned, figure:'review-asset'};
    const language = {id:'language', role:'question_language', actor:'assistant', tab:'B', figure:'other-asset'};
    const item = {id:'Q21', tabs, blocks:[review, language]};
    const row = {tabs:{children:[]}, noteTabs:{children:[]}, original:{}, contextLine:{}, empty:{},
      blocks:new Map(item.blocks.map(b => [b.id, {node:{}}]))};
    for (const selected of [assigned, ...Object.keys(tabs), assigned]) {
      context.switchTab(row, item, selected, false);
      assert.equal(row.original.textContent, tabs[selected]);
      assert.equal(row.blocks.get('review').node.hidden, selected !== assigned);
      assert.equal(row.blocks.get('language').node.hidden, selected !== 'B');
    }
  }
});
