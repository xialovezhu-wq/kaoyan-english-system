"""Only an affirmative reading completion can be cited as evidence of finishing."""
from contextlib import nullcontext
import copy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from english_pipeline import article_workspace as workspace
from english_pipeline import reading_writing_tasks as writing, writing_sources as sources
from english_pipeline.errors import ValidationError
from english_pipeline.util import object_sha256


class CompletionTests(unittest.TestCase):
    def check_statement(self, text, quote, accepted):
        row = dict(role="user", message_id="u", content=text, metadata={"rollout_line": 3},
                   created_at="2026-01-02T03:04:05Z")
        digest = sources.digest_message(row)
        ident = object_sha256(["attempt", digest])
        ref = dict(source_id="SYN", completion_id=ident,
                   completion_message=dict(link="synthetic", message_id="u", quote=quote, sha256=digest))
        original = copy.deepcopy((row, ref))
        transcript = SimpleNamespace(native="session", messages=[row])
        db = Mock()
        db.execute.return_value.fetchone.return_value = (0,)
        with patch.object(sources, "read_source", return_value=transcript), \
             patch.object(workspace, "database", return_value=nullcontext(db)), \
             patch.object(workspace, "head", return_value=dict(session="session", attempt_id="attempt")):
            if accepted:
                self.assertEqual(writing.completion(None, ref), ident)
            else:
                with self.assertRaises(ValidationError):
                    writing.completion(None, ref)
        self.assertEqual((row, ref), original)

    def test_excerpts_cannot_turn_other_speech_into_completion(self):
        for verb in ("读完", "学完", "精读结束", "阅读完成"):
            for template in ("没{}", "如果{}了再说。", "你{}了吗？", "他说“{}”。", "> {}", "上一篇{}了，这篇还没有。"):
                with self.subTest(verb=verb, template=template):
                    self.check_statement(template.format(verb), verb, False)

    def test_affirmative_message_still_requires_a_valid_verbatim_excerpt(self):
        for verb in ("读完", "学完", "精读结束", "阅读完成"):
            with self.subTest(verb=verb):
                self.check_statement(verb, verb, True)
                self.check_statement(" 这篇我已经" + verb + "了。 ", verb, True)
                self.check_statement("本篇阅读我已" + verb + "！！", verb, True)
                self.check_statement("我" + verb + "了。", "这篇" + verb, False)
                self.check_statement("这篇我" + verb + "了。", "我", False)

    def test_current_article_can_be_a_topic_or_object(self):
        for article in ("这篇", "本篇文章", "这篇阅读", "本文"):
            for verb in ("读完", "学完"):
                for statement in (f"{article}，我刚刚{verb}了", f"我已经{verb}{article}了",
                                  f"我{verb}了{article}", f"我把{article}{verb}了"):
                    with self.subTest(statement=statement):
                        self.check_statement(f"好的，{statement}，谢谢。", verb, True)
                        self.check_statement(statement.replace(article, "上一篇"), verb, False)
                        self.check_statement(f"他说“{statement}”。", verb, False)

    def test_a_short_follow_up_does_not_admit_arbitrary_surrounding_text(self):
        for ending in (" 。", "，可以开始写作练习。", "，下一篇吧。", "。谢谢！"):
            with self.subTest(ending=ending):
                self.check_statement("这篇我刚读完了" + ending, "读完了", True)
                self.check_statement("这篇我还没读完" + ending, "读完", False)
                self.check_statement("这篇我刚读完了" + ending + "说错了。", "读完了", False)
        for text in ("如果我读完了，下一篇吧。", "把这篇读完。", "我刚读完了吗？", "我读完了，才怪。"):
            with self.subTest(text=text):
                self.check_statement(text, "读完", False)

    def test_follow_up_question_does_not_turn_the_completed_action_into_a_question(self):
        for verb in ("读完", "学完"):
            for tail in ("，可以继续吗？", "。下一步呢？", "，谢谢老师，接下来做什么？", "，可以开始练习了。"):
                with self.subTest(verb=verb, tail=tail):
                    self.check_statement(f"这篇我已经全部{verb}了{tail}", verb, True)
                    for prefix in ("我还没{}", "我{}了吗", "我{}", "他说我{}了"):
                        self.check_statement(prefix.format(verb) + tail, verb, False)

    def test_only_a_short_courtesy_and_next_step_can_follow(self):
        for text in ("这篇文章我自己读完了。\n谢谢。", "我刚读完啦，谢谢您，继续下一篇吧。", "这篇的内容我读完了。"):
            with self.subTest(text=text):
                self.check_statement(text, "读完", True)
                self.check_statement(text + "不对，还差一段。", "读完", False)
        for text in ("我读完了吗？", "我读完了，下一篇吧？", "他读完了，可以继续吗？", "如果我读完了，可以继续吗？"):
            with self.subTest(text=text):
                self.check_statement(text, "读完", False)
