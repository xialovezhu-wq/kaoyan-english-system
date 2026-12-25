"""Synthetic reading evidence, authorship and scope checks. No live lessons or services."""
import json
from itertools import permutations, product
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from english_pipeline import article_figures, article_sections, article_source
from english_pipeline.errors import ValidationError
from english_pipeline.expression_comparison import render_comparison
from english_pipeline.learning_state import validate_learning_event
from english_pipeline.memory_query import _scoped
from english_pipeline.personal_summary import select_observations
from english_pipeline.reading_followups import original_exchange_binding
from english_pipeline.reading_review_evidence import _chapter, _parse_asset
from english_pipeline.util import file_sha256, learner_quote_at, object_sha256, text_sha256


# The three languages use different scripts, including a combining accent.
TRANSLATIONS = (
    ("The clocks floated.", "钟在游泳。", "钟漂了起来。", "时钟漂浮着。"),
    ("Two lamps blinked.", "Dos luces brillaron.", "Dos luces parpadearon.", "Parpadearon dos lámparas."),
    ("The café moved.", "喫茶店が動いた。", "カフェが移転した。", "Cafe\u0301 は場所を変えた。"),
)


def message(name, role, text, line):
    return dict(message_id=name, role=role, content=text, metadata={"rollout_line": line})


def citation(row):
    return dict(message_id=row["message_id"], quote=row["content"])


def comparison(topic):
    source, first, revision, rewrite = topic
    conversation = [
        message("source", "user", source, 1),
        message("attempt", "user", first, 2),
        message("hint", "assistant", "Check the verb.", 3),
        message("revision", "user", revision, 4),
    ]
    request = dict(
        stage="after_translation",
        source=dict(source_id="synthetic", source_kind="user_provided", unit_id="S01",
                    original_message=citation(conversation[0])),
        first_attempt=citation(conversation[1]),
        followup=dict(citation(conversation[3]), status="prompted", hint=citation(conversation[2])),
        suggestions=[dict(style="简洁", text=rewrite, meaning_relation="preserved", basis="Same event.")],
    )
    return request, conversation


class ReadingProperties(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name).resolve()

    def test_prompted_revision_requires_correct_speakers_and_order(self):
        # Index by semantic role; changing the input order must change the actual turn numbers.
        for topic, order, flip in product(TRANSLATIONS, permutations(range(4)), (None, 0, 1, 2, 3)):
            with self.subTest(original=topic[0], order=order, flip=flip):
                request, rows = comparison(topic)
                if flip is not None:
                    rows[flip]["role"] = "user" if flip == 2 else "assistant"
                transcript = [dict(rows[i], metadata={"rollout_line": line})
                              for line, i in enumerate(order, 1)]
                if flip is not None or order != (0, 1, 2, 3):
                    with self.assertRaises(ValidationError):
                        render_comparison(self.repo, request, lambda: transcript)
                    continue
                result = render_comparison(self.repo, request, lambda: transcript)
                self.assertEqual((result["original"], result["first_attempt"], result["followup_text"]), topic[:3])
                self.assertEqual(result["followup_status"], "prompted")
                self.assertEqual([s["actor"] for s in result["suggestions"]], ["assistant"])
                self.assertEqual(result["suggestions"][0]["text"], topic[3])

    def test_copied_rewrite_state_cannot_replace_a_first_attempt(self):
        for topic, fenced in product(TRANSLATIONS, (False, True)):
            with self.subTest(original=topic[0], fenced=fenced):
                request, rows = comparison(topic)
                before = render_comparison(self.repo, dict(request, stage="before_translation"), lambda: rows)
                for content in topic[1:]:
                    self.assertNotIn(content, json.dumps(before, ensure_ascii=False))
                request.pop("followup")
                after = render_comparison(self.repo, request, lambda: rows)
                state, = after["copy_states"]
                self.assertIs(state["learning_evidence"], False)
                self.assertNotIn(topic[1], json.dumps(state, ensure_ascii=False))
                self.assertEqual(after["followup_status"], "not_observed")
                payload = json.dumps(state, ensure_ascii=False)
                if fenced:
                    payload = "```json\n" + payload + "\n```"
                rows.append(message("copy", "user", payload, 5))
                request["first_attempt"] = citation(rows[-1])
                with self.assertRaises(ValidationError):
                    render_comparison(self.repo, request, lambda: rows)

    def test_direct_requests_and_acknowledgments_do_not_establish_a_revision(self):
        for topic, acknowledgment in product(TRANSLATIONS, ("懂了。", "Got it!", "OK")):
            with self.subTest(original=topic[0], acknowledgment=acknowledgment):
                request, rows = comparison(topic)
                direct = message("direct", "user", "Please explain this sentence.", 2)
                explanation = dict(source=request["source"], stage="direct_explanation",
                                   direct_request=citation(direct), suggestions=request["suggestions"])
                shown = render_comparison(self.repo, explanation, lambda: [rows[0], direct])
                self.assertNotIn("first_attempt", shown)
                self.assertNotIn("followup_text", shown)
                self.assertEqual(shown["suggestions"][0]["actor"], "assistant")

                rows[-1] = message("acknowledgment", "user", acknowledgment, 4)
                followup = dict(citation(rows[-1]), status="acknowledgment_only")
                result = render_comparison(self.repo, dict(request, followup=followup), lambda: rows)
                self.assertEqual(result["first_attempt"], topic[1])
                self.assertEqual(result["followup_status"], "acknowledgment_only")
                followup.update(status="prompted", hint=citation(rows[2]))
                with self.assertRaises(ValidationError):
                    render_comparison(self.repo, dict(request, followup=followup), lambda: rows)

    def test_quoted_text_is_not_learner_response_or_reasoning(self):
        for topic, newline, source_first in product(TRANSLATIONS, ("\n", "\r\n"), (False, True)):
            source, own, quoted, tutor = topic
            identity = dict(source_id="synthetic", sentence_id="S01", source_sentence=source,
                            source_kind="article", answer_exposure="answer_free")
            (self.repo / "source.json").write_text(json.dumps({"identity": identity}), encoding="utf-8")
            paragraphs = [source, "  > " + quoted, own]
            if not source_first:
                paragraphs.reverse()
            user = message("attempt", "user", (newline * 2).join(paragraphs), 1)
            rows = [user, message("tutor", "assistant", tutor, 2)]
            refs = [dict(binding=dict(package_id="p", resolved_role=row["role"], kind=row["role"] + "_message"),
                         value=row) for row in rows]
            packages = [dict(package_id="p", path=str(self.repo))]
            for field, candidate in product(("user_response", "reasoning"), topic):
                with self.subTest(field=field, text=candidate, newline=newline, source_first=source_first):
                    event = dict(event_key="synthetic", kind="answer", origin="daily", task_id=None,
                                 source_commit=None, source_id="synthetic", unit_id="S01", bank_ids=[],
                                 sentence_pattern_ids=[], concept_ids=[], observed_at="2031-01-02T05:00:00Z",
                                 outcome="unresolved", hint_dependence="hint", reasoning_status="invalid",
                                 user_response=own, reasoning=own, correction="")
                    event[field] = candidate
                    if candidate == own:
                        self.assertEqual(validate_learning_event(event, refs, study_date="2031-01-02",
                                                                package_documents=packages), "answer_free")
                    else:
                        with self.assertRaises(ValidationError):
                            validate_learning_event(event, refs, study_date="2031-01-02", package_documents=packages)

    def test_same_text_is_attributed_by_position_not_first_matching_substring(self):
        for text, newline, indent in product(("青い灯", "e\u0301lan", "桥🪁", "blue sky"),
                                             ("\n", "\r\n"), ("", " ", "  ", "   ")):
            with self.subTest(text=text, newline=newline, indent=indent):
                source = "A paper sign says " + text + "."
                prefix = source + newline * 2 + indent + "> " + text + newline * 2 + "📖 "
                row = message("learner", "user", prefix + text, 1)
                for position in (prefix.index(text), prefix.rindex(text), len(prefix)):
                    self.assertEqual(learner_quote_at(row, source, text, position), position == len(prefix))
                self.assertFalse(learner_quote_at(dict(row, role="assistant"), source, text, len(prefix)))

    def test_latest_observation_does_not_depend_on_import_order(self):
        fixed = [
            dict(episode_id="earlier", observed_at="2031-01-01T23:59:59Z"),
            dict(episode_id="north", observed_at="2031-01-02T00:00:00Z"),
            dict(episode_id="south", observed_at="2031-01-02T08:00:00+08:00"),
        ]
        for stamp, expected in (
            ("2031-01-02T00:00:01Z", {"last"}),
            ("2031-01-02T00:00:00.500Z", {"north", "south", "last"}),
            ("2031-01-02", {"north", "south", "last"}),
            (None, {"north", "south", "last"}),
            ("2031-01-01T23:59:59Z", {"north", "south"}),
        ):
            for order in permutations([*fixed, dict(episode_id="last", observed_at=stamp)]):
                ids = [o["episode_id"] for o in order]
                with self.subTest(stamp=stamp, order=ids):
                    group, history = select_observations(list(order), {"latest_episode_id": ids[0]})
                    self.assertEqual({e["episode_id"] for e in group}, expected)
                    self.assertCountEqual([e["episode_id"] for e in history], ids)

    def test_every_misread_word_retains_its_own_meaning_in_structural_feedback(self):
        # Both words share a node and may share a correction row. Neither meaning may disappear.
        readings = (
            (("silver", "银子", "银色的"), ("cranes", "起重机", "鹤")),
            (("paper", "papel", "de papel"), ("boats", "botas", "barcos")),
            (("quiet", "やさしい", "静かな"), ("bells", "ベルガモット", "鐘")),
        )
        for pair, reverse, coverage in product(readings, (False, True), ("none", "first", "both")):
            with self.subTest(pair=pair, reverse=reverse, coverage=coverage):
                phrase = " ".join(w[0] for w in pair)
                quote = " / ".join(w[1] for w in pair)
                notes = [dict(evidence_kind="current_translation", issue="sense", source_form=en,
                              user_translation=attempt, context_meaning=meaning)
                         for en, attempt, meaning in pair]
                if reverse:
                    notes.reverse()
                node = dict(id="subject", text=phrase, vocabulary=notes, parts=[dict(text=phrase)])
                model = dict(sentence=phrase + " drifted.", nodes=[node])
                correction = dict(node="subject", span=phrase, kind="structure",
                                  quote=quote if coverage == "both" else pair[0][1],
                                  correction="The first word modifies the second.")
                points = [] if coverage == "none" else [correction]
                feedback, _ = article_figures.reading_feedback(model, {"text": quote}, points)
                for en, attempt, meaning in pair:
                    matching = [p for p in feedback if p["node"] == "subject" and en in p["span"]
                                and attempt in p["quote"] and meaning in p["correction"]]
                    self.assertEqual(len(matching), 1, (en, feedback))
                check = article_figures.reading_feedback_check
                self.assertEqual(check(dict(model, reading_feedback=feedback))["covered"], 2)
                # Remove one meaning only, even if its row also covers the other word.
                damaged = [dict(p, correction=p["correction"].replace(pair[0][2], "")) for p in feedback]
                self.assertEqual(check(dict(model, reading_feedback=damaged))["missing"],
                                 [{"node": "subject", "source_form": pair[0][0]}])

    def test_option_binding_needs_its_original_article_question_letter_and_offset(self):
        article = "EXAM-READING-2099-T1"
        questions = ("Q31", "Q32")
        labels = ("A", "B", "C", "D")
        units = {f"{q}-{letter}": f"Synthetic {q} panel {letter}." for q in questions for letter in (*labels, "STEM")}
        identity = dict(unit_id=article, reference_id=article, source_id="invented", source_hash="revision-one")
        for q, label, suffix, quote in product(questions, labels, ("", "/content"), ("一朵云", "e\u0301toile 🪁")):
            with self.subTest(q=q, label=label, suffix=suffix, quote=quote):
                prefix = f"🌥 第{q[1:]}题 {label} 选项，我读成"
                user = message("u", "user", prefix + quote, 1)
                material = SimpleNamespace(identities={"p": identity}, units={"p": units}, conversations={"p": [user]})
                anchor = dict(evidence_index=0, quote=quote, offset=len(prefix))
                ep = dict(source_id="invented", source_hash="revision-one", unit_id=q+"-"+label, question_id=q,
                          evidence=[{"locator": "/messages/0" + suffix}], first_attempt_quote=anchor)
                self.assertEqual(original_exchange_binding(material, "p", ep)["unit_id"], q+"-"+label)
                other = "Q32" if q == "Q31" else "Q31"
                for change in (
                    dict(source_id="another"), dict(source_hash="revision-two"),
                    dict(unit_id=other+"-"+label, question_id=other),
                    dict(unit_id=q+"-"+("B" if label == "A" else "A")),
                    dict(first_attempt_quote=dict(anchor, offset=len(prefix.encode()))),
                    dict(evidence=[{"locator": "/messages/1" + suffix}]),
                ):
                    self.assertIsNone(original_exchange_binding(material, "p", dict(ep, **change)), change)

    def test_legacy_review_range_is_an_article_witness_not_a_single_question(self):
        for first, size, explicit in product((21, 26, 31, 36), (2, 3, 5), (False, True)):
            with self.subTest(first=first, size=size, explicit=explicit):
                questions = [f"Q{n}" for n in range(first, first + size)]
                start, end = questions[0], questions[-1]
                # Legacy files can name only the first question even when the unit spans a range.
                ranged = dict(source_ids=["paper"], unit_ids=[f"{start}-{end}-FULL-REVIEW"],
                              question_ids=questions if explicit else [start])
                single = dict(source_ids=["paper"], unit_ids=[start + "-STEM"], question_ids=[start])
                self.assertTrue(_scoped({"bindings": [ranged]}, "paper", None))
                self.assertTrue(_scoped({"bindings": [single]}, "paper", None, start))
                for bindings in ([ranged], [single, ranged], [ranged, single]):
                    for question in questions:
                        self.assertFalse(_scoped({"bindings": bindings}, "paper", None, question))

    def test_chapter_selection_keeps_shared_conditions_and_only_its_question(self):
        questions = ("Q31", "Q32", "Q33")
        shared = "All attempts followed a hint. 已提示。🪁\n"
        for order, style, suffix, q in product(permutations(questions), ("id", "han", "list", "inline"),
                                               ("", "-STEM", "-D"), questions):
            with self.subTest(order=order, style=style, suffix=suffix, q=q):
                chunks = {}
                for n, key in enumerate(order, 1):
                    title = {"id": key, "han": f"第{key[1:]}题", "list": f"{n}. 第{key[1:]}题",
                             "inline": f"第{key[1:]}题"}[style]
                    chunks[key] = f"{title}：草稿 {key[1:]} 🛶。" + ("" if style == "inline" else "\n")
                text = shared + "".join(chunks.values())
                ranges = _chapter(text, q + suffix, questions, inline=(style == "inline"))
                self.assertEqual("".join(text[a:b] for a, b in ranges), shared + chunks[q])

    def test_card_locations_are_byte_ranges_in_the_original_markup(self):
        words = ("跳舞的钟", "cafe\u0301", "🎋 paper cranes", "Ελλάδα")
        for sequence, newline in product(permutations(words), ("\n", "\r\n")):
            with self.subTest(sequence=sequence, newline=newline):
                raw = f'<p data-unseen="{sequence[-1]}">unrelated 🦋</p><details>'.encode()
                offsets = []
                for word in sequence:
                    raw += (newline + "<template>maské</template><span>").encode()
                    start = len(raw)
                    raw += word.encode()
                    offsets.append((word, start, len(raw)))
                    raw += "</span><style>ignored 🦋</style>".encode()
                raw += b"</details>"
                path = self.repo / "synthetic-card.html"
                path.write_bytes(raw)
                _, card = _parse_asset(path, file_sha256(path))
                self.assertEqual([(t, a, b) for _, t, a, b in card], offsets)
                for _, word, a, b in card:
                    self.assertEqual(raw[a:b].decode(), word)

    def test_question_grants_do_not_transfer_or_expand_the_requested_feedback(self):
        papers = {"synthetic-ink": {"Q31": "A", "Q32": "B"}, "synthetic-fog": {"Q31": "C", "Q32": "D"}}
        requests = {"answer": "答案是什么", "review": "答案和解析", "verdict": "只告诉我对不对"}
        verdicts = {True: set(), False: set()}
        for sid, answers in papers.items():
            article = self._paper(sid, answers)
            for unit, mode, choice in product(answers, requests, "ABCD"):
                with self.subTest(source=sid, unit=unit, mode=mode, choice=choice):
                    ctx = SimpleNamespace(repo=self.repo, root=self.repo, turn_id="turn", messages=[])
                    ctx.current_user = lambda *_: ctx.messages[-1]
                    state = dict(active_unit_id=unit, start_line=1)
                    section = article_sections.new_section()
                    attempt = message("choice", "user", choice, 1)
                    ctx.messages.append(attempt)
                    article_sections.prepare_block(ctx, state, section,
                        dict(unit=unit, role="question_attempt", evidence=citation(attempt)), article)
                    ask = message("request", "user", f"{sid} {unit} {requests[mode]}", 2)
                    ctx.messages.append(ask)
                    request = dict(unit=unit, role="question_request", permission=mode,
                                   evidence=citation(ask), unlocked_question=f"{sid}/{unit}")
                    other_q = "Q32" if unit == "Q31" else "Q31"
                    other_sid = next(k for k in papers if k != sid)
                    for change in (
                        dict(unlocked_question=f"{sid}/{other_q}"),
                        dict(unlocked_question=f"{other_sid}/{unit}"),
                        dict(permission="answer" if mode != "answer" else "review"),
                    ):
                        with self.assertRaises(ValidationError):
                            article_sections.prepare_block(ctx, state, section, dict(request, **change), article)
                        self.assertIsNone(section["grant"])
                        self.assertEqual([b["role"] for b in section["blocks"]], ["question_attempt"])
                    # Matching request metadata cannot override a different article, question or denial in the message.
                    for body in (f"{other_sid} {unit} {requests[mode]}", f"{sid} {other_q} {requests[mode]}",
                                 f"{sid} {unit} 不要告诉我答案"):
                        ctx.messages[-1] = dict(ask, content=body)
                        changed = dict(request, evidence=citation(ctx.messages[-1]))
                        with self.assertRaises(ValidationError):
                            article_sections.prepare_block(ctx, state, section, changed, article)
                        self.assertIsNone(section["grant"])
                    ctx.messages[-1] = ask
                    article_sections.prepare_block(ctx, state, section, request, article)
                    grant = section["grant"]
                    self.assertEqual((grant["source_binding"], grant["unit"], grant["permission"]),
                                     (article["binding"], unit, mode))
                    result = section["blocks"][-1]["text"]
                    if mode == "verdict":
                        self.assertTrue(result.strip())
                        self.assertNotRegex(result, r"(?<![A-Za-z])[A-D](?![A-Za-z])|synthetic-(?:ink|fog)")
                        verdicts[choice == answers[unit]].add(result)
                    else:
                        explanation = f"\n{sid}/{unit}/analysis" if mode == "review" else ""
                        self.assertEqual(result, answers[unit] + explanation)
                    article_sections.prepare_block(ctx, state, section, dict(unit=unit, role="protect"), article)
                    self.assertIsNone(section["grant"])
                    self.assertEqual(section["blocks"], [])
        self.assertEqual([len(group) for group in verdicts.values()], [1, 1])
        self.assertTrue(verdicts[True].isdisjoint(verdicts[False]))

    def _paper(self, source, answers):
        """Supply the real reader with a tiny local paper and a separate, synthetic answer index."""
        def write(relative, obj):
            path = self.repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(obj), encoding="utf-8")

        questions = []
        explanation = []
        for unit, answer in answers.items():
            tabs = [dict(unit_id=f"{unit}-{tab}", text=f"Toy {source} {unit} {tab}") for tab in ("STEM", *"ABCD")]
            questions.append(dict(question_id=unit, units=tabs))
            explanation.append(dict(question_number=int(unit[1:]), correct_answer=answer,
                                    verification_status="source_verified_fixture", analysis_text=f"{source}/{unit}/analysis",
                                    analysis_source_pages=[1], answer_evidence_page=1))
        path = f"{source}.txt"
        (self.repo / path).write_text(source, encoding="utf-8")
        digest = text_sha256(source)
        record = dict(source_id=source, reference_id=source, source_article=path, canonical_path=path,
                      source_hash=digest, practice_source_sha256=digest, visibility="practice_safe",
                      answer_exposure="answer_free", units=[], questions=questions)
        write(f"intake/reading-preparation/articles/{source}.json", dict(record, record_sha256=object_sha256(record)))
        folder = Path("raw/protected/exam-reading-analysis")
        location = folder / f"{source}.json"
        write(folder / "index.json", dict(records=[dict(reference_id=source, status="preprocessed_complete",
                                                       analysis_id=source, json_path=location.as_posix())]))
        write(location, dict(reference_id=source, analysis_id=source, visibility="hidden_until_review",
                             extraction_status="preprocessed_complete", year=2099, source_sha256=digest,
                             questions=explanation, answer_key={q[1:]: a for q, a in answers.items()}))
        write("raw/reference_sources/exam_pdf_manifest.json",
              dict(sources=[dict(year=2099, role="answer_analysis_hidden_source", sha256=digest)]))
        return article_source.read_article(self.repo, self.repo, source)
