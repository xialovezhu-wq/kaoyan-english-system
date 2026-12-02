import copy
import json
import unittest
from unittest.mock import patch

from english_pipeline.errors import FormalModelReviewPending, ValidationError
from english_pipeline.formal_model_review import _action_units
from english_pipeline.memory_query import query_memory_context
from english_pipeline.nightly import freeze_nightly
from english_pipeline.packages import create_conversation_package, validate_evidence_refs
from english_pipeline.personal_summary import SCHEMA, publish_personal_summaries
from english_pipeline.reading_followups import CONTRACT, inventory, validate_review, readback, original_exchange_binding
from english_pipeline.reading_review_evidence import ReadingEvidence, _chapter, _split
from english_pipeline.util import atomic_write_json, file_sha256, load_json, utc_now


class ReadingReviewTests(unittest.TestCase):
    def test_scoped_original_requires_the_learners_option_and_the_matching_frozen_question(self):
        from types import SimpleNamespace

        pid, source, article = "package", "source", "EXAM-READING-2011-T4"
        user_text = "我把 A 选项译成受到什么影响。"
        messages = [{"role": "user", "content": user_text},
                    {"role": "assistant", "content": "A 项逐词讲。constantly 指不断地。exposed 与 criticism 搭配。"}]
        data = SimpleNamespace(
            identities={pid: {"unit_id": article, "reference_id": article, "source_id": source, "source_hash": "hash"}},
            units={pid: {"Q38-STEM": "The author suggests that", "Q38-A": "are constantly exposed to criticism.",
                         "Q39-STEM": "The writer considers the", "Q39-A": "do business overseas."}},
            conversations={pid: messages},
        )
        episode = {"source_id": source, "source_hash": "hash", "unit_id": "Q38-A", "question_id": "Q38",
                   "evidence": [{"locator": "/messages/0"}], "first_attempt": user_text}
        self.assertEqual(original_exchange_binding(data, pid, episode)["unit_id"], "Q38-A")
        self.assertIsNone(original_exchange_binding(data, pid, {**episode, "unit_id": "Q39-A", "question_id": "Q39"}))
        messages[1]["content"] = "提到了 criticism。"
        self.assertIsNone(original_exchange_binding(data, pid, episode))
        messages[1]["content"] = "Q39 可以对照 Q38。"
        self.assertIsNone(original_exchange_binding(data, pid, episode))
        messages[1]["content"] = "Q38 里用到了 constantly exposed to criticism。"
        messages[0]["content"] = "我把 B 选项译成受到什么影响。"
        self.assertIsNone(original_exchange_binding(data, pid, {**episode, "first_attempt": messages[0]["content"]}))

    def setUp(self):
        from tests.english_pipeline.test_direct_packages import DirectConversationPackageTests

        self.fixture = DirectConversationPackageTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.addCleanup(self.fixture.doCleanups)
        self.repo, self.state = self.fixture.repo, self.fixture.state
        self.source = "RAW-ARTICLE-20260827-001"
        self.ref = "EXAM-READING-2018-T4"
        self.forms = [
            ("S01", "They buy vehicles.", "vehicles", "地方", "车辆"),
            ("Q38-D", "the withdrawal of support.", "withdrawal", "广泛性", "撤回"),
        ]
        html = ""
        for unit, en, form, first, zh in self.forms:
            data = dict(
                schema="english-sentence-diagram-v1",
                sentence=en,
                translation=zh,
                nodes=[
                    dict(
                        id="n",
                        text=form,
                        translation=zh,
                        role="名词",
                        vocabulary=[
                            dict(
                                item=form,
                                source_form=form,
                                user_translation=first,
                                context_meaning=zh,
                                sense_cue="课上提示",
                            )
                        ],
                    )
                ],
                reading_feedback=[dict(node="n", span=form, quote=first, correction=zh)],
            )
            html += (
                '<script type="application/json" id="sentence-0123456789ab-data">'
                + json.dumps(data, ensure_ascii=False)
                + "</script>"
            )
        self.html = self.fixture.root / "figure.html"
        self.html.write_text(
            "<style>do-not-send-style</style>" + html + "<script>do-not-send-script</script>"
        )
        req = self.fixture._request("reading-source-review", resolved=True)
        cat = dict(
            units=[dict(unit_id=u, text=en) for u, en, *_ in self.forms],
            paragraphs=[],
            record_sha256="b" * 64,
            reference_id=self.ref,
        )
        self.catalog = patch("english_pipeline.reading_review_evidence.prepared_article", return_value=cat)
        self.catalog.start()
        self.addCleanup(self.catalog.stop)
        req["source"].update(
            source_kind="explanation",
            answer_exposure="protected",
            unit_id=self.ref,
            reference_id=self.ref,
            source_sentence="\n\n".join(f[1] for f in self.forms),
            record_sha256="b" * 64,
        )
        req["source"].pop("sentence_id")
        req["attachments"] = [dict(path=str(self.html), role="other_attachment", mime_type="text/html")]
        req["conversation"] = [
            dict(
                role="user",
                content="我以为这个词是地方。第二个我读成广泛性。",
                message_id="first",
                created_at="2026-08-27T01:00:00Z",
            ),
            dict(
                role="assistant",
                content="看这两处词义。",
                attachment_refs=["ATT-001"],
                message_id="hints",
                created_at="2026-08-27T01:01:00Z",
            ),
            dict(
                role="user",
                content="现在我读成车辆。另一个到底是广泛性还是撤回？",
                message_id="follow",
                created_at="2026-08-27T01:02:00Z",
            ),
        ]
        self.root, self.cap = create_conversation_package(self.state, req)
        self.pid = self.cap["package_id"]
        self.mf, self.m = freeze_nightly(self.state, self.repo, study_date="2026-08-27")
        assert self.m["reading_followup_contract"] == CONTRACT

    def typed(self, ptr, kind):
        return dict(package_id=self.pid, package_sha256=self.cap["package_sha256"], pointer=ptr, kind=kind)

    def test_original_diagram_and_byte_spans(self):
        refs = [
            self.typed("manifest.json#/attachments/0", "other_attachment"),
            self.typed("conversation.json#/messages/2", "user_message"),
        ]
        a = {
            "action_id": "comparison",
            "action_type": "master_bank_insert",
            "row": {"item": "withdrawal", "source_sentence": self.forms[1][1]},
            "_resolved_evidence": validate_evidence_refs(refs, self.m["package_documents"]),
        }
        ctx = ReadingEvidence(self.repo, self.state, self.m)
        (unit,) = _action_units(self.m, dict(actions=[a], unresolved=[]), reading=ctx)
        display = [e for e in unit["excerpts"] if e["role"] == "assistant_display"]
        self.assertTrue(
            any(
                "/reading_feedback/0/correction = 撤回" in e["text"] and "广泛性" in e["text"]
                for e in display
            )
        )
        self.assertTrue(all(e["offered_at"][0]["sequence"] == 2 for e in display))
        self.assertFalse(any("do-not-send" in e["text"] or "They buy" in e["text"] for e in display))
        attached = next(e for e in unit["evidence"] if e["binding"]["resolved_type"] == "attachment")
        self.assertEqual(attached["member_sha256"], file_sha256(self.html))
        self.assertTrue(attached["unread"])
        msg = self.forms[1][1]
        for e in unit["excerpts"]:
            if e["role"] == "user":
                a, b = e["utf8_range"]
                i = int(e["pointer"].split("/")[-1])
                raw = load_json(self.root / "conversation.json")["messages"][i]["content"]
                self.assertEqual(raw.encode()[a:b].decode(), e["text"])
        node = load_json(self.root / "manifest.json")["attachments"][0]
        old_ref = {"binding": attached["binding"], "value": node}
        (self.root / attached["member"]).write_text(msg)
        with self.assertRaises(FormalModelReviewPending):
            ctx.project({"_resolved_evidence": [old_ref]}, "withdrawal", 2200)

    def test_question_sentence_split_and_shared_condition(self):
        text = "公布答案之前。\n1\\. 第 36 题 选 C\n我在猜。\n2\\. 第 37 题 选 B\n因为不能付账。\n3\\. 标题题 选 D\n针对全文。"
        pieces = [text[a:b] for a, b in _chapter(text, "Q37", ["Q36", "Q37", "Q38"])]
        self.assertIn("公布答案之前。", "".join(pieces))
        self.assertIn("因为不能付账", "".join(pieces))
        self.assertNotIn("我在猜", "".join(pieces))
        self.assertNotIn("针对全文", "".join(pieces))
        raw = "同一篇。\n第一句：主语。\n第二句：此前我不懂，现在明白了。"
        out = "".join(raw[a:b] for a, b in _chapter(raw, "S02", []))
        self.assertIn("此前我不懂", out)
        self.assertNotIn("主语", out)
        spoken = "第36题我选C，因为提到费用。第37题我选B，因为付不起账单。"
        focused = "".join(spoken[a:b] for a, b in _chapter(spoken, "Q37", ["Q36", "Q37"], inline=True))
        self.assertIn("付不起账单", focused)
        self.assertNotIn("提到费用", focused)
        long = "同一条件。" * 100
        spans = _split(long, 0, len(long), 90)
        self.assertEqual("".join(long[a:b] for a, b in spans), long)
        self.assertTrue(all(len(long[a:b].encode()) <= 90 for a, b in spans))

    def document(self):
        inv, _ = inventory(self.repo, self.state, self.m)
        first, follow = inv["turns"]
        refs = [
            dict(
                package_id=self.pid,
                package_sha256=self.cap["package_sha256"],
                member="conversation.json",
                sha256=file_sha256(self.root / "conversation.json"),
                locator=f"/messages/{i}",
            )
            for i in range(3)
        ]
        records = []
        obs = []
        for (u, en, form, attempt, meaning), quote, result in zip(
            self.forms, ["现在我读成车辆。", "另一个到底是广泛性还是撤回？"], ["corrected", "still_unclear"]
        ):
            key = "word:" + ("vehicle" if form == "vehicles" else form)
            eid = "episode-" + form
            ep = dict(
                episode_id=eid,
                study_date="2026-08-27",
                observed_at="2026-08-27T01:02:00Z",
                source_id=self.source,
                unit_id=u,
                first_attempt=attempt,
                first_attempt_hint_dependence="none",
                hint_dependence="explanation",
                correction=meaning,
                later_observation=quote,
                next_action="结合句中用法解释。",
                followup_status="prompted",
                followup_evidence_index=2,
                reading_outcome=result,
                reading_stage="after_explanation",
                evidence=refs,
            )
            if u.startswith("Q"):
                ep["question_id"] = "Q38"
            records.append(
                dict(
                    key=key,
                    aliases=[],
                    teaching_hint=meaning,
                    visibility="protected" if u.startswith("Q") else "answer_free",
                    episodes=[ep],
                )
            )
            obs.append(
                dict(
                    key=key,
                    episode_id=eid,
                    unit_id=u,
                    source_form=form,
                    quote=quote,
                    result=result,
                    stage="after_explanation",
                    candidates=[c["id"] for c in follow["candidates"] if c["unit_id"] == u],
                )
            )
        return dict(
            schema_version=SCHEMA,
            records=records,
            coverage=[dict(package_id=self.pid, disposition="covered", keys=[r["key"] for r in records])],
            reading_turn_review=dict(
                source_sha256=inv["source_sha256"],
                turns=[
                    {"turn": first["turn"], "disposition": "first_reading", "reason": "原始首译"},
                    {"turn": follow["turn"], "observations": obs},
                ],
            ),
        )

    def test_source_first_requires_each_word_and_earlier_help(self):
        doc = self.document()
        rec = validate_review(self.repo, self.state, self.m, doc)
        self.assertEqual(rec["outcomes"], {"corrected": 1, "still_unclear": 1})
        for mode in (
            "dropped_turn",
            "dropped_word",
            "different_word",
            "inside_another_word",
            "teacher_instead",
            "false_success",
            "unseen_answer",
            "no_prior_help",
            "false_independence",
        ):
            d = copy.deepcopy(doc)
            turns = d["reading_turn_review"]["turns"]
            o = turns[1]["observations"][1]
            ep = d["records"][1]["episodes"][0]
            if mode == "dropped_turn":
                turns.pop(0)
            if mode == "dropped_word":
                turns[1]["observations"].pop()
            if mode == "different_word":
                o["source_form"] = "support"
            if mode == "inside_another_word":
                o["source_form"] = "draw"
            if mode == "teacher_instead":
                o["quote"] = "看这两处词义。"
            if mode == "false_success":
                o["result"] = ep["reading_outcome"] = "corrected"
            if mode == "false_independence":
                o["stage"] = ep["reading_stage"] = "self_correction"
                ep["followup_status"] = "self_corrected"
                ep["hint_dependence"] = "none"
            if mode == "unseen_answer":
                o["stage"] = ep["reading_stage"] = "after_answer"
            if mode == "no_prior_help":
                ep["evidence"] = [ep["evidence"][0], ep["evidence"][2]]
                ep["followup_evidence_index"] = 1
            with self.subTest(mode=mode), self.assertRaises(ValidationError):
                validate_review(self.repo, self.state, self.m, d)

    def test_verified_publication_and_normal_teaching_entry(self):
        doc = self.document()
        action = dict(
            action_id="source",
            action_type="skip_duplicate",
            target="reviewed-source",
            item="fixture",
            reason="fixture",
            evidence_refs=[self.typed("conversation.json#/messages/2", "user_message")],
        )
        actions = dict(
            schema_version="english_sol_actions_v2",
            action_set_id="test-reading",
            batch_id=self.m["batch_id"],
            batch_manifest_sha256=file_sha256(self.mf),
            created_at=utc_now(),
            producer={
                "role": "sol_nightly_reviewer",
                "model": "fixture",
                "prompt_version": "reading-review-fixture",
            },
            formal_write_count=0,
            formal_writeback="none",
            actions=[action],
            unresolved=[],
        )
        ap = self.fixture.root / "actions.json"
        atomic_write_json(ap, actions)
        atomic_write_json(self.state / "memory/enabled.json", {"enabled": True})
        from english_pipeline.sentence_support import (
            _source_identity_from_package,
            current_index_sha256,
            preflight_sentence_support,
        )
        from english_pipeline.writer import apply_nightly

        dry, _ = apply_nightly(self.state, self.repo, manifest_path=self.mf, actions_path=ap)
        identity = _source_identity_from_package(self.root)
        record = dict(
            package_id=self.pid,
            package_sha256=self.cap["package_sha256"],
            source_identity={k: v for k, v in identity.items() if k not in ("package_id", "package_sha256")},
            record_kind="protected_sidecar",
            evidence_refs=[self.typed("conversation.json#/messages/0", "user_message")],
            paragraph_context=dict(text=None, locator=None, evidence_ref_indexes=[]),
            history_episodes=[],
            teaching_cues={
                k: []
                for k in (
                    "correct_observations",
                    "first_breaks",
                    "structure_cues",
                    "meaning_constraints",
                    "effective_explanations",
                    "next_read_actions",
                )
            },
            vocabulary_candidates=[],
        )
        proposal = {
            k: actions[k]
            for k in (
                "batch_id",
                "batch_manifest_sha256",
                "action_set_id",
                "created_at",
                "producer",
                "formal_write_count",
            )
        }
        proposal.update(
            schema_version="english_sentence_support_proposal_v1",
            proposal_id="fixture-proposal",
            background_processing="none",
            expected_index_sha256=current_index_sha256(self.state),
            records=[record],
        )
        pp = self.fixture.root / "support.json"
        atomic_write_json(pp, proposal)
        pf, _ = preflight_sentence_support(
            self.state,
            manifest_path=self.mf,
            proposal_path=pp,
            dry_run_receipt_path=dry,
            expected_completed_ids={self.pid},
        )
        wr, w = apply_nightly(
            self.state,
            self.repo,
            manifest_path=self.mf,
            actions_path=ap,
            support_preflight_path=pf,
            apply=True,
            authorization=self.m["batch_id"],
        )
        from english_pipeline.cli import build_parser, run

        authority = run(
            build_parser().parse_args(
                [
                    "validate-formal-receipt",
                    "--repo-root",
                    str(self.repo),
                    "--state-dir",
                    str(self.state),
                    "--writer-receipt",
                    str(wr),
                ]
            )
        )
        broken = copy.deepcopy(doc)
        broken.pop("reading_turn_review")
        with self.assertRaisesRegex(ValidationError, "reading source review"):
            publish_personal_summaries(self.repo, self.state, broken, formal_receipt=authority)
        # The test volume supplies the same sealed bytes as a verified archive. All SHA, source,
        # learner, scope and memory checks still execute inside the production publisher.
        with patch("english_pipeline.archive.resolve_archived_package_from_pointer", return_value=self.root):
            receipt = publish_personal_summaries(self.repo, self.state, doc, formal_receipt=authority)
            self.assertEqual(receipt["status"], "published", receipt)
            checked = readback(self.repo, self.state, w)
            self.assertEqual(checked["links_checked"], 2)
            for q in ("Q37", "Q38"):
                out = query_memory_context(
                    self.repo,
                    self.state,
                    keys=["word:withdrawal"],
                    source_id=self.source,
                    unit_id="Q38-D",
                    question_id=q,
                    unlocked_question_ids=[q],
                    max_bytes=16384,
                )
                self.assertEqual(bool(out["matched"]), q == "Q38")
            denied = query_memory_context(
                self.repo,
                self.state,
                keys=["word:withdrawal"],
                source_id=self.source,
                unit_id="Q38-D",
                question_id="Q38",
            )
            self.assertFalse(denied["matched"])
            self.assertEqual(
                publish_personal_summaries(self.repo, self.state, doc, formal_receipt=authority)[
                    "formal_write_count"
                ],
                0,
            )
