"""A first-attempt locator and a reviewed later performance have separate roles."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from english_pipeline.errors import ValidationError
from english_pipeline.reading_followups import validate_review


class ReviewedFollowupTests(unittest.TestCase):
    def test_first_attempt_cannot_replace_the_review_of_another_attempt(self):
        source, first, later = "The lamp is amber.", "I read it as metal.", "I now read it as a color."
        article = "EXAM-READING-2098-T1"
        identity = dict(source_id="lamp", source_hash="version", reference_id=article, unit_id=article,
                        source_sentence=source)
        cases = (("independent", "before_help", "none"), ("prompted", "after_hint", "hint"),
                 ("self_corrected", "self_correction", "none"))
        for status, stage, hint in cases:
            messages = [{"role": "user", "content": source + "\n" + first}]
            if status == "prompted":
                messages.append({"role": "assistant", "content": "Think about colors."})
            if status == "self_corrected":
                messages[0]["content"] += " " + later
            else:
                messages.append({"role": "user", "content": later})
            data = SimpleNamespace(identities={"p": identity}, conversations={"p": messages},
                                   units={"p": {"S01": source}})
            refs = [dict(package_id="p", package_sha256="hash", member="conversation.json", locator=f"/messages/{i}")
                    for i in range(len(messages))]
            turns = [dict(turn=str(i), source_id="lamp", created_at=None, candidates=[], spans=[msg["content"]],
                          occurrences=[dict(package_id="p", package_sha256="hash", message=i)])
                     for i, msg in enumerate(messages) if msg["role"] == "user"]
            inventory = dict(source_sha256="snapshot", packages={"p": "hash"}, turns=turns)
            episode = dict(episode_id="one", source_id="lamp", source_hash="version", unit_id="S01", evidence=refs,
                           first_attempt=first, first_attempt_quote=dict(quote=first, offset=len(source)+1, evidence_index=0))
            observation = dict(key="word:amber", episode_id="one", unit_id="S01", quote=later, source_form="amber",
                               stage=stage, result="corrected")
            decisions = [dict(turn=t["turn"], disposition="first_reading", reason="No follow-up credited.") for t in turns]
            doc = dict(records=[dict(key="word:amber", episodes=[episode])],
                       reading_turn_review=dict(source_sha256="snapshot", turns=decisions))
            with self.subTest(status=status), patch("english_pipeline.reading_followups.inventory",
                                                   return_value=(inventory, data)):
                initial = validate_review(None, None, None, doc)
                self.assertEqual(initial["bindings"]["word:amber", "one"]["unit_id"], "S01")
                self.assertEqual(initial["links"], [])

                episode.update(followup_status=status, followup_evidence_index=len(refs)-1, hint_dependence=hint,
                               reading_stage=stage, reading_outcome="corrected", later_observation=later)
                with self.assertRaises(ValidationError):
                    validate_review(None, None, None, doc)

                decisions[-1] = {"turn": turns[-1]["turn"], "observations": [observation]}
                link, = validate_review(None, None, None, doc)["links"]
                self.assertEqual((link["stage"], link["quote"], link["episode_id"]), (stage, later, "one"))
