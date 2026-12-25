import copy
import importlib.util
import tempfile
import unittest
from pathlib import Path

if __package__:
    from .reader_fixture import install_reader_fixture
else:
    from reader_fixture import install_reader_fixture


BASE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('diagram', BASE / 'scripts/render_sentence_diagram.py')
diagram = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagram)


class CompactDiagramTests(unittest.TestCase):
    def setUp(self):
        self.repo = install_reader_fixture(self)
        self.data = {'sentence': 'The report challenged the assumption.',
                     'translation': '那份报告质疑了这一假设。',
                     'rows': [[{'id': 's', 'text': 'The report', 'translation': '那份报告', 'role': '主语'},
                               {'id': 'v', 'text': 'challenged', 'translation': '质疑了', 'role': '谓语'},
                               {'id': 'o', 'text': 'the assumption', 'translation': '这一假设', 'role': '宾语'}]],
                     'edges': [{'from': 's', 'to': 'v', 'kind': 'backbone', 'label': '主语 → 谓语'}]}

    def test_compact_and_explicit_layout_render_identically(self):
        full = {'schema': 'english-sentence-diagram-v1', 'sentence': self.data['sentence'],
                'translation': self.data['translation'], 'nodes': [], 'edges': self.data['edges']}
        for i, source in enumerate(self.data['rows'][0]):
            full['nodes'].append({**source, 'row': 0, 'column': i * 2, 'span': 2,
                                  'note': '', 'parts': [dict(source, **{})]})
            full['nodes'][-1]['parts'][0].pop('id')
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / 'same.html'
            diagram.render(self.data, path)
            compact_html = path.read_bytes()
            diagram.render(full, path)
            self.assertEqual(compact_html, path.read_bytes())

    def test_no_auto_translation_or_grammar_inference(self):
        d = copy.deepcopy(self.data)
        d['rows'][0][1].pop('translation')
        with self.assertRaises(ValueError):
            diagram.validate(diagram.normalize(d))
        normalized = diagram.normalize(self.data)
        self.assertEqual(normalized['edges'], self.data['edges'])
        self.assertEqual(len(normalized['edges']), 1)
        self.assertNotIn('column', self.data['rows'][0][0])

    def test_breakdowns_keep_ordered_source_and_project_recursive_relations(self):
        data = {"sentence": "Many more people came.", "translation": "许多其他人来了。",
                "rows": [[["people", "Many more people", "许多其他人", "主语", {"breakdown": {
                    "rows": [[["amount", "Many more", "许多其他", "数量", {"breakdown": {
                        "rows": [[["many", "Many", "许多", "数量",
                                   {"parts": [["Many", "许多", "数量", {"sense_cue": "修饰可数名词。"}]]}],
                                  ["more", "more", "额外的", "限定"]]],
                        "edges": [["many", "more", "modifier", "数量"]]
                    }}], ["noun", "people", "人", "名词"]]],
                    "edges": [["amount", "noun", "modifier", "多少人"]]
                }}], ["came", "came", "来了", "谓语"]]],
                "edges": [["people", "came", "backbone", "谁来了"]]}
        figure = diagram.prepare_sentence(data)
        amount = figure["nodes"][0]["breakdown"]["nodes"][0]
        self.assertEqual(amount["breakdown"]["nodes"][0]["parts"][0]["sense_cue"], "修饰可数名词。")
        chat = diagram.relation_projection(figure)
        leaves = chat["nodes"][0]["breakdown"]["nodes"][0]["breakdown"]["nodes"]
        self.assertEqual([item["text"] for item in leaves], ["Many", "more"])
        self.assertNotIn("parts", leaves[0])

        children = data["rows"][0][0][4]["breakdown"]["rows"][0]
        children[1][1] = "peop"
        with self.assertRaisesRegex(ValueError, "breakdown must cover its parent words in order"):
            diagram.prepare_sentence(data)

    def test_protected_translation_inherited_by_default_parts(self):
        d = copy.deepcopy(self.data)
        node = d['rows'][0][1]
        node.pop('translation')
        node['translation_protected'] = True
        normalized = diagram.normalize(d)
        diagram.validate(normalized)
        part = normalized['nodes'][1]['parts'][0]
        self.assertTrue(part['translation_protected'])
        self.assertNotIn('translation', part)
        node['comparisons'] = [{'label': '补充对照', 'text': 'x', 'translation': '不能泄漏'}]
        with self.assertRaises(ValueError):
            diagram.validate(diagram.normalize(d))

    def test_too_many_nodes_or_mixed_layout_fails_instead_of_overlapping(self):
        d = copy.deepcopy(self.data)
        d['rows'][0] *= 3
        with self.assertRaises(ValueError):
            diagram.normalize(d)
        d = copy.deepcopy(self.data)
        d['rows'][0][0]['column'] = 4
        with self.assertRaises(ValueError):
            diagram.normalize(d)

    def test_wrong_translation_label_is_explicit_and_candidate_cannot_claim_confirmation(self):
        d = {'sentence': 'modest', 'translation': '幅度不大的',
             'rows': [[{'id': 'm', 'text': 'modest', 'translation': '幅度不大的', 'role': '宾语补足语',
                        'comparisons': [{'label': '你当时的误译', 'text': 'modest', 'translation': '稳定的',
                                         'status': 'sense', 'distinction': '幅度小不同于变化稳定。'}]}]]}
        diagram.validate(diagram.normalize(d))
        d['rows'][0][0]['comparisons'][0].update(status='candidate', label='你读成的词')
        with self.assertRaises(ValueError):
            diagram.validate(diagram.normalize(d))

    def test_tuple_nodes_parts_edges_keep_identical_clickable_output(self):
        original = copy.deepcopy(self.data)
        original['rows'][0][0].update(
            note='主语是报告。',
            parts=[{'text': 'The report', 'translation': '那份报告', 'role': '名词短语'}],
            comparisons=[{'label': '补充对照', 'target_text': 'report',
                          'target_translation': '报告', 'text': 'review', 'translation': '评论',
                          'status': 'candidate', 'distinction': '补充对照，未确认误认。'}])
        compact = copy.deepcopy(original)
        compact['rows'] = [[
            ['s', 'The report', '那份报告', '主语', {
                'note': '主语是报告。',
                'parts': [['The report', '那份报告', '名词短语']],
                'comparisons': original['rows'][0][0]['comparisons']}],
            ['v', 'challenged', '质疑了', '谓语'],
            ['o', 'the assumption', '这一假设', '宾语']]]
        compact['edges'] = [['s', 'v', 'backbone', '主语 → 谓语']]
        before = copy.deepcopy(compact)
        path = Path('/unused/same.html')
        self.assertEqual(diagram.sentence_fragment(original, path),
                         diagram.sentence_fragment(compact, path))
        self.assertEqual(compact, before)
        self.assertFalse(diagram.uses_object_rows(compact))
        self.assertTrue(diagram.uses_object_rows(original))

    def test_tuple_null_requires_explicit_translation_protection(self):
        d = copy.deepcopy(self.data)
        d['rows'][0][1] = ['v', 'challenged', None, '谓语']
        with self.assertRaises(ValueError):
            diagram.validate(diagram.normalize(d))
        d['rows'][0][1].append({'translation_protected': True})
        normalized = diagram.normalize(d)
        diagram.validate(normalized)
        self.assertNotIn('translation', normalized['nodes'][1])
        self.assertTrue(normalized['nodes'][1]['parts'][0]['translation_protected'])
        d['rows'][0][1][2] = '不能藏入的译文'
        with self.assertRaises(ValueError):
            diagram.validate(diagram.normalize(d))

    def test_tuple_protection_validates_parts_and_comparisons(self):
        for extra in [
            {'parts': [['challenged', None, '谓语']]},
            {'translation_protected': True,
             'comparisons': [{'label': '补充对照', 'text': 'x', 'translation': '不能泄漏'}]},
            {'comparisons': [{'label': '你读成的词', 'text': 'x', 'translation': 'x',
                              'status': 'candidate', 'distinction': '尚未确认'}]},
        ]:
            with self.subTest(extra=extra):
                d = copy.deepcopy(self.data)
                translation = None if extra.get('translation_protected') else '质疑了'
                d['rows'][0][1] = ['v', 'challenged', translation, '谓语', extra]
                with self.assertRaises(ValueError):
                    diagram.validate(diagram.normalize(d))

    def test_tuple_metadata_cannot_override_identity_or_include_answers(self):
        for extra in [{'id': 'other'}, {'column': 4}, {'correct_answer': 'B'}, 'not an object']:
            with self.subTest(extra=extra):
                d = copy.deepcopy(self.data)
                d['rows'][0][1] = ['v', 'challenged', '质疑了', '谓语', extra]
                with self.assertRaises(ValueError):
                    diagram.normalize(d)

    def test_invalid_tuple_relations_and_arity_fail(self):
        for edge in [['s', 'missing', 'backbone', '主干'],
                     ['s', 's', 'backbone', '主干'],
                     ['s', 'v', 'invented', '主干'], ['s', 'v']]:
            with self.subTest(edge=edge):
                d = copy.deepcopy(self.data)
                d['edges'] = [edge]
                with self.assertRaises(ValueError):
                    diagram.validate(diagram.normalize(d))
        d = copy.deepcopy(self.data)
        d['rows'][0][1] = ['v', 'challenged', '质疑了']
        with self.assertRaises(ValueError):
            diagram.normalize(d)

    def test_tuple_question_tabs_keep_identical_output_and_inactive_protection(self):
        path = Path('/unused/question.html')
        old = {'schema': 'english-question-diagram-v1', 'active': 'A', 'stem': None,
               'options': [{'label': 'A', 'diagram': self.data}, {'label': 'B', 'diagram': None}]}
        compact = copy.deepcopy(old)
        compact['options'][0]['diagram']['rows'] = [[
            [n['id'], n['text'], n['translation'], n['role']] for n in self.data['rows'][0]]]
        self.assertEqual(diagram.question_fragment(old, path), diagram.question_fragment(compact, path))
        self.assertFalse(diagram.uses_object_rows(compact))
        compact['active'] = 'stem'
        compact['options'][0]['diagram']['rows'][0][0].append({'translation_protected': True})
        with self.assertRaises(ValueError):
            diagram.question_fragment(compact, path)

    def test_alignment_preserves_natural_order_and_repeated_occurrences(self):
        data = {"sentence": "They called it progress, but it felt different.",
                "translation": "但这感觉不同，尽管他们说这算进步。",
                "rows": [[["it", "it", "这", "指代"]]],
                "initial_node": "it",
                "alignment": {"sentence": {"it": ["it", 1]}, "translation": {"it": ["这", 0]}}}
        aligned = diagram.compile_alignment(diagram.normalize(data))["aligned_text"]
        for field in ("sentence", "translation"):
            self.assertEqual("".join(text for _, text in aligned[field]), data[field])
        self.assertEqual(aligned["sentence"], [[None, "They called it progress, but "],
                                                ["it", "it"], [None, " felt different."]])
        self.assertEqual(aligned["translation"][0], [None, "但"])
        data["alignment"]["sentence"]["it"] = "it"
        with self.assertRaisesRegex(ValueError, "one exact span"):
            diagram.sentence_fragment(data, Path("/unused/alignment.html"))

    def test_protected_translation_cannot_be_in_alignment(self):
        data = copy.deepcopy(self.data)
        data.pop("translation")
        data["translation_protected"] = True
        data["alignment"] = {"translation": {"s": "保护的片段"}}
        with self.assertRaisesRegex(ValueError, "cannot contain alignment"):
            diagram.sentence_fragment(data, Path("/unused/alignment.html"))


if __name__ == '__main__':
    unittest.main()
