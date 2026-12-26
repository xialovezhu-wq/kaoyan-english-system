"""Public diagram lookups on a synthetic lesson, with the dictionary and transport offline."""
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from english_pipeline import article_demo as demo, article_figures as figures
from english_pipeline import article_service as service, article_workspace as workspace, diagram_context


class DiagramHistoryLookup(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "synthetic"
        self.repo = self.root / "repo"
        demo.build_material(self.repo, ["We wait.", "The sun rose."])
        self.ctx = demo.conversation(self.root, 0, [("user", "now", "Please explain this sentence.")])
        self.current = workspace.apply(self.repo, self.root, self.ctx, dict(
            operation="open", operation_id="open", entity_key=demo.KEY, active_unit_id="S01"))
        self.point = dict(key="word:wait", scope_match="other_article", visibility="answer_free",
                          audit={"status": "verified"},
                          latest_observation=dict(episode_id="OLD", study_date="2090-05-05",
                                                  source_article="SYN-EX", first_attempt="earlier",
                                                  correction="等待"),
                          contrasts=[dict(status="candidate", target="wait", target_meaning="等候",
                                          other=term, other_meaning="对照", distinction=cue,
                                          applies_when="privatecondition", source_episode_ids=["OLD"])
                                     for term, cue in [("weight", "mass"), ("waist", "middle")]])
        self.diagram = dict(sentence="We wait.", translation="我们等着。", rows=[[[
            "v", "We wait", "我们等着", "predicate", {"memory_ref": dict(key="word:wait", episode_id="OLD")}]]])
        self.open_word = self.enterContext(patch.object(service, "open_study_word", return_value=True))

    def save(self, *changes):
        self.current = workspace.apply(self.repo, self.root, self.ctx, dict(
            operation="patch", operation_id="patch-" + str(self.current["revision"]), entity_key=demo.KEY,
            expected_revision=self.current["revision"], **workspace.scope(self.current), changes=list(changes)))

    def show(self):
        path = self.root / "selected.context.json"
        with patch.object(diagram_context, "query_memory_context", return_value={"matched": [self.point]}):
            diagram_context.prepare_diagram_context(self.repo, self.repo / "intake", path,
                                                   source_id=demo.KEY, unit_id="S01", keys=["word:wait"])
        self.save(dict(unit="S01", role="direct_request", extent="sentence",
                       evidence=dict(message_id="now", quote="Please explain this sentence.")),
                  dict(unit="S01", role="figure", context=str(path), data=self.diagram))
        page = workspace.project(self.repo, self.root, demo.KEY)
        self.digest = page["sections"][0]["blocks"][0]["figure"]
        self.epoch = page["access_epoch"]
        return figures.read_figure(self.root, self.digest)

    def lookup(self, word, *, unit="S01", epoch=None, figure=None):
        body = json.dumps(dict(word=word, unit=unit, epoch=epoch or self.epoch,
                               figure=figure or self.digest)).encode()
        reader = service.Reader.__new__(service.Reader)
        reader.server = SimpleNamespace(server_port=1024, repo=self.repo, root=self.root.parent)
        reader.path = f"/english/a/{demo.KEY}/lookup-word"
        reader.rfile = BytesIO(body)
        reader.headers = {"Host": "127.0.0.1:1024", "Origin": "http://127.0.0.1:1024",
                          "Content-Type": "application/json", "Content-Length": str(len(body))}
        responses = []
        reader.respond = lambda code, data: responses.append(code)
        reader.do_POST()
        status, = responses
        return status

    def test_only_current_public_contrast_words_reach_the_dictionary(self):
        figure = self.show()
        for word in ("wait", "weight", "mass", "waist", "middle"):
            with self.subTest(word=word):
                self.assertEqual(self.lookup(word), 200)
                self.open_word.assert_called_with(word)
        self.open_word.reset_mock()
        for word in ("privatecondition", "OLD", "other", "candidate"):
            self.assertEqual(self.lookup(word), 409)
        self.assertEqual(self.lookup("weight", unit="S02"), 409)
        self.assertEqual(self.lookup("weight", figure="b" * 64), 409)
        self.save(dict(unit="S01", role="protect"))
        self.assertEqual(self.lookup("weight"), 409)
        self.assertEqual(self.lookup("weight", epoch=self.current["access_epoch"]), 409)
        self.assertEqual(figure, figures.read_figure(self.root, self.digest))
        self.open_word.assert_not_called()

    def test_unverified_cross_article_history_cannot_supply_a_lookup(self):
        del self.point["latest_observation"]["source_article"]
        self.show()
        self.assertEqual(self.lookup("wait"), 200)
        self.open_word.reset_mock()
        for word in ("earlier", "weight", "mass", "waist"):
            self.assertEqual(self.lookup(word), 409)
        self.open_word.assert_not_called()

    def test_unmarked_assets_keep_only_the_old_first_hint_even_next_to_a_new_panel(self):
        episode = self.point["latest_observation"]
        del episode["correction"]
        del episode["first_attempt"]
        figure = self.show()
        old = figure.replace(b"<!--reading-history-contrasts-v1-->\n", b"")
        self.assertNotEqual(old, figure)
        unrelated = figure.replace(b"weight", b"feather").replace(b"waist", b"wrist").replace(b"middle", b"joint")
        for combined in (old, old + unrelated, unrelated + old):
            self.assertTrue(figures.reading_figure_has_word(combined, "mass"))
            for word in ("weight", "waist", "middle"):
                self.assertFalse(figures.reading_figure_has_word(combined, word))
        for word in ("weight", "waist", "middle"):
            self.assertEqual(self.lookup(word), 200)

    def test_rendered_fields_are_not_filled_from_an_unshown_alias_or_an_incomplete_pair(self):
        renderer = figures.native_renderer(self.repo)
        data = renderer.prepare_sentence(self.diagram, context=dict(
            sentence=self.diagram["sentence"], vocabulary=[], memory={"matched": [self.point]}))
        node = data["nodes"][0]
        observation = node["personal_observation"]
        observation["contrasts"] = [
            dict(target_text="wait", target_translation="delay", text="weight", translation="mass",
                 other="unused", other_meaning="alias", status="candidate", distinction="scale"),
            dict(target="wait", target_meaning="await", other="incomplete", distinction="unshown"),
        ]

        def rendered():
            return renderer.render_sentence(data, self.root / "test.html")[1].encode()

        figure = rendered()
        for word in ("wait", "weight", "delay", "mass", "scale"):
            self.assertTrue(figures.reading_figure_has_word(figure, word))
        for word in ("unused", "alias", "await", "incomplete", "unshown"):
            self.assertFalse(figures.reading_figure_has_word(figure, word))
        for field in ("translation_protected", "relation_only"):
            data[field] = True
            self.assertFalse(figures.reading_figure_has_word(rendered(), "weight"))
            del data[field]
        node["parts"][0]["translation_protected"] = True
        self.assertFalse(figures.reading_figure_has_word(rendered(), "weight"))
        del node["parts"][0]["translation_protected"]
        node["vocabulary"] = [dict(item=w, source_form=w) for w in ("blue", "green")]
        self.assertFalse(figures.reading_figure_has_word(rendered(), "weight"))
        del node["vocabulary"]
        observation["key"] = "syntax:wait"
        self.assertFalse(figures.reading_figure_has_word(rendered(), "weight"))

    def test_legacy_example_without_map_does_not_block_the_next_meaning(self):
        renderer = figures.native_renderer(self.repo)
        data = renderer.prepare_sentence(self.diagram, context=dict(
            sentence=self.diagram["sentence"], vocabulary=[], memory={"matched": [self.point]}))
        data["nodes"][0]["vocabulary"] = [
            dict(item="wait", source_form="wait", exam_usages=[dict(
                example="They pause here.", translation="他们在此停下。", private_note="unavailable")]),
            dict(item="We", source_form="We", sense_cue="subject"),
        ]
        figure = renderer.render_sentence(data, self.root / "test.html")[1].encode()
        self.assertTrue(figures.reading_figure_has_word(figure, "pause"))
        self.assertTrue(figures.reading_figure_has_word(figure, "subject"))
        self.assertFalse(figures.reading_figure_has_word(figure, "unavailable"))

    def test_missing_legacy_coverage_does_not_interrupt_lookup_of_later_public_words(self):
        renderer = figures.native_renderer(self.repo)
        data = renderer.prepare_sentence(self.diagram, context=dict(
            sentence=self.diagram["sentence"], vocabulary=[], memory={"matched": [self.point]}))
        data["nodes"][0]["vocabulary"] = [
            dict(item="wait", source_form="wait", reference=dict(
                status="ready", counts={"I": 3, "II": 0}, coverage=None)),
            dict(item="We", source_form="We", sense_cue="subject", reference=dict(
                status="ready", counts={"I": 3, "II": 0}, coverage={"I": "verified", "metadata": "unshown"})),
        ]
        figure = renderer.render_sentence(data, self.root / "test.html")[1].encode()
        self.assertTrue(figures.reading_figure_has_word(figure, "subject"))
        self.assertTrue(figures.reading_figure_has_word(figure, "verified"))
        self.assertFalse(figures.reading_figure_has_word(figure, "unshown"))
