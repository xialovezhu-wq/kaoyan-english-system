"""Run from a checkout root: python3 -B tests/proofs/lesson.py [--prove].

Synthetic, isolated classroom and scoring checks. The optional Z3 proof uses
integer combinations of observed count vectors, not a model of Python or I/O.
No account, course materials, grading model or persistent learner data needed.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from itertools import count, product
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID


def require(condition, *witness):
    if not condition:
        raise AssertionError(witness)


def accepted(function, *args, **kwargs):
    try:
        function(*args, **kwargs)
    except ValidationError:
        return False
    return True


def task_spec(mode="training", cue="function", opportunity="not_applicable", relation="same_task"):
    prompt = "Invite your class to a meeting."
    surfaces = {name: dict(text=prompt if name == "prompt" else "", support="none",
                           cue=cue if name == "prompt" else "none")
                for name in ("prompt", "sidebar", "adjacent")}
    return dict(task_id="invite", task_version="v1", task_type="genre", task_genre="sentence",
                rubric_version="r1", target_skill_id="writing_skill:reader_action",
                target_description="State the request clearly.", prompt=prompt,
                context_id="meeting", context_basis="Class meeting", mode=mode, task_relation=relation,
                opportunity=opportunity, opportunity_reason="Synthetic exercise",
                observed_scope_complete=True, surfaces=surfaces,
                success_criteria={"meaning": "Invite a reader.", "form": "Use a full sentence."})


def guided_task():
    spec = task_spec()
    criteria = {key: dict(description=value, required=True,
                          evidence="written_form" if key == "form" else "meaning")
                for key, value in spec["success_criteria"].items()}
    point = dict(schema=gp.SCHEMA, lesson_id="lesson", lesson_point_id="invite", version="v1",
                 source={"kind": "synthetic"}, target_kind="function", criteria=criteria,
                 shared_keys=[], prerequisites=[], next_point="next")
    return tasks.task_contract(dict(spec, teaching_mode="guided_course_point", course_point=point))


def decision(ratings, advance, missing=()):
    rows = {key: dict(status=value, reason="Synthetic criterion rating.", quote="join")
            for key, value in zip(("meaning", "form"), ratings)}
    follow = dict(criteria=list(missing) or ["meaning"], question="Ask again in a full sentence.",
                  expected="A revised invitation.")
    return dict(kind="answer", criteria=rows, feedback="Check the invitation.", strategy="direct",
                reason="Synthetic review.", action="advance" if advance else "repair",
                next=None if advance else follow)


def classroom(root):
    """Exercise the real save and reload path starting at a prepared synthetic lesson."""
    key = "SYN-WRITING-" + "a" * 24
    start = dict(guided_practice_id="practice", initial_control={"kind": "native_start_request"})
    wp._start(root, root, key, start, guided_task(), None)
    serial = count(1)

    def current():
        return ws.current(root, key)

    def action(kind, **fields):
        s = current()
        return dict(attempt_id=s["attempt_id"], revision=s["revision"], action_id=str(UUID(int=next(serial))),
                    kind=kind, **fields)

    def send(posted, **options):
        return wp.operate(root, root, key, posted, **options)

    q = gp.current_question(current()["micro"]["guided"])
    cases = saved = 0
    for phase, control in (("planned", None), ("paused", "pause"), ("skipped_by_user", "skip"),
                           ("sent", None), ("queued", None)):
        if control:
            send(action("point_control", control=control))
        for same_attempt, same_revision, same_question, nonblank in product((False, True), repeat=4):
            before = current()
            post = action("submit", text="Please join us." if nonblank else " ",
                          question_id=q["id"] if same_question else "other")
            if not same_attempt:
                post["attempt_id"] = "b" * 32
            if not same_revision:
                post["revision"] += 1
            expected = phase == "sent" and same_attempt and same_revision and same_question and nonblank
            ok = accepted(send, post)
            cases += 1
            saved += int(ok)
            require(ok == expected, phase, post, ok)
            after = current()
            if not ok:
                require(after == before, "rejected submission changed current state", phase, post)
            else:
                queued = after["micro"]["guided"]["incoming"]
                require(queued["question_id"] == q["id"] and queued["text"] == post["text"]
                        and not after["micro"]["drafts"] and not after["micro"]["reviews"], "premature credit")
                send(post)
                require(not accepted(send, dict(post, text="A different answer.")) and
                        current() == after, "submission replay changed the lesson")
        if phase == "planned":
            send(action("question_seen", question_id=q["id"], question_sha256=text_sha256(q["text"])))
        if control:
            send(action("point_control", control="resume"))
    require((cases, saved) == (80, 1), "submission coverage", cases, saved)
    s = current()
    raw = s["micro"]["guided"]["incoming"]
    answer = decision(("met", "met"), True)
    packet = gp.unclassified(s, raw)
    send(action("point_turn", decision=answer, packet_sha256=packet["packet_sha256"]),
         coach=True, native={"_turn": raw})
    graded = current()["micro"]
    require(graded["guided"]["status"] == "ready_for_next" and len(graded["reviews"]) == 1
            and len(graded["drafts"]) == 1 and not graded["guided"].get("incoming"), "missing lesson result")
    report = wp.report(root, key)
    require(report["current"]["offered"] == report["before"]["offered"] == report["formal_write_count"] == 0,
            "guided work entered open report")
    return s, graded, {"submission_cases": cases, "accepted": saved, "replays_checked": 2}


def controls(ungraded, graded):
    """Visit each reachable (status, saved pre-suspension status) state once per seed."""
    pending = [(ungraded, "needs_practice"), (graded, "ready_for_next")]
    seen = set()
    edges = 0
    while pending:
        original, earned = pending.pop()
        g = original["guided"]
        state = (earned, g["status"], g.get("before_suspend"))
        if state in seen:
            continue
        seen.add(state)
        for kind in memory.CONTROLS:
            m = deepcopy(original)
            gp.control(m, {"control": kind}, {"id": f"control-{edges}", "at": "2026-10-21T10:00:00Z"})
            after = m["guided"]
            require(m["reviews"] == original["reviews"] and m["drafts"] == original["drafts"]
                    and after["decisions"] == g["decisions"], "control scored as work", state, kind)
            require(after["status"] in (earned, "paused", "skipped_by_user")
                    and (kind != "resume" or after["status"] == earned), "unearned progress", state, kind)
            pending.append((m, earned))
            edges += 1
    require((len(seen), edges) == (6, 54), "control coverage", seen, edges)
    return dict(projected_states=len(seen), transitions=edges)


def packet_binding(state):
    """Prepare packets on other exercise versions and offer them to one fixed pending answer."""
    cases = passed = 0
    for flags in product((False, True), repeat=8):
        point, practice, attempt, revision, question, rubric, response, text = flags
        donor = deepcopy(state)
        m = donor["micro"]
        g = m["guided"]
        raw = g["incoming"]
        if point:
            m["task"]["course_point"]["lesson_point_id"] = "other-point"
        if practice:
            g["practice_id"] = "other-practice"
        if attempt:
            donor["attempt_id"] = "b" * 32
        if revision:
            donor["revision"] += 1
        if question:
            gp.current_question(g)["id"] = g["current_question"] = raw["question_id"] = "other-question"
        if rubric:
            m["task"]["rubric_version"] = "r2"
        if response:
            raw["id"] = "other-response"
        if text:
            raw["text"] = "Please join our class."
            raw["sha256"] = text_sha256(raw["text"])
        donor["source_version"] = object_sha256(m["task"])
        token = gp.unclassified(donor, raw)["packet_sha256"]
        local = deepcopy(state)
        micro = local["micro"]
        request = dict(_turn=micro["guided"]["incoming"], packet_sha256=token,
                       decision=decision(("met", "met"), True))
        ok = accepted(gp.resolve_turn, micro, local, request, dict(id="review", at=raw["at"]))
        require(ok == (not any(flags)), "packet mismatch", flags, ok)
        if not ok:
            require(local == state, "rejected packet modified state", flags)
        cases += 1
        passed += int(ok)
    require((cases, passed) == (256, 1), cases, passed)
    return dict(packet_cases=cases, accepted=passed)


def guided_outcomes(state):
    """Teacher findings are inputs. Only their allowed transitions are checked."""
    cases = advances = 0
    media = ("typed", "submitted_text", "handwritten", "ocr", "speech_to_text", "copied", "mixed", "unknown")
    exposures = [(k, False) for k in ("none", "hint", "example", "ai_rewrite", "unknown")]
    exposures += [("example", True), ("ai_rewrite", True)]
    ratings = ("met", "not_met", "unknown")
    for medium, (support, copied), a, b, advance in product(media, exposures, ratings, ratings, (False, True)):
        s = deepcopy(state)
        m = s["micro"]
        raw = m["guided"]["incoming"]
        raw["medium"] = medium
        if support != "none":
            m["events"].insert(-1, dict(id="help", support=support,
                                        visible_text=raw["text"] if copied else "Write another invitation."))
        mixed = copied or medium in ("copied", "mixed")
        missing = {key for key, rating in (("meaning", a), ("form", b)) if rating != "met"}
        if mixed or medium in ("handwritten", "ocr", "unknown"):
            missing.update(("meaning", "form"))
        if medium == "speech_to_text":
            missing.add("form")
        post = dict(_turn=raw, packet_sha256=gp.unclassified(s, raw)["packet_sha256"],
                    decision=decision((a, b), advance, sorted(missing)))
        ok = accepted(gp.resolve_turn, m, s, post, dict(id="review", at=raw["at"]))
        witness = (medium, support, copied, a, b, advance)
        require(ok == (advance == (not missing)), "unexpected lesson gate", witness)
        cases += 1
        if not ok:
            continue
        advances += int(advance)
        draft, review = m["drafts"][0], m["reviews"][0]
        result = review["lesson_decision"]
        proof = memory.frozen_proof(m, draft, review)
        observed = wp.summarize(m)["first"]
        require(review["target_result"] == result["response_result"]
                and (result["production_evidence"] == "assisted_success") ==
                (mixed and result["response_result"] == "met"), "unsupported credit", witness)
        require((proof["classroom_status"] == "ready_for_next") == advance
                and set(result["unresolved"]) == missing and draft["question_id"] == proof["question_id"]
                and observed["answer_support"] == support and not observed["open_task_transfer_observed"]
                and observed["eligibility"] == "ineligible", "guided evidence", witness)
    require((cases, advances) == (1008, 10), "guided coverage", cases, advances)
    return dict(decision_cases=cases, permitted_advances=advances)


def rubric(task, draft, rating):
    anchor = dict(draft_id=draft["id"], draft_sha256=text_sha256(draft["text"]), quote="join")
    return dict(reviewer="synthetic", rubric_version="r1", target_skill_id=task["target_skill_id"],
                language_findings=[], criteria={key: dict(status=rating, reason="Synthetic finding.", anchor=anchor)
                                                for key in task["success_criteria"]})


def first_answer_history(root):
    """Use persisted exercise events, including hints shown before and after submission."""
    relations = {"fresh": "new_context", "repeat": "same_task", "same": "new_task_same_context",
                 "missing": "unknown"}
    supports = ("none", "hint", "example", "ai_rewrite", "unknown")
    count_cases = 0
    for context, support in product(relations, supports):
        key = "SYN-WRITING-" + f"{count_cases:024x}"

        def micro(key=key):
            return ws.current(root, key)["micro"]

        def send(kind, *, key=key, **payload):
            state = ws.current(root, key)
            posted = dict(kind=kind, attempt_id=state["attempt_id"], revision=state["revision"],
                          action_id=str(UUID(int=next(sequence))), **payload)
            return wp.operate(root, root, key, posted, coach=kind in ("assess", "exposure"))

        seed = task_spec()
        prior = wp.start(root, root, key, {"task": seed})
        send("submit", text="Please join the meeting.")
        task = task_spec("open", "none", "applicable", "new_context")
        if context != "missing":
            task["previous_attempt"] = prior["attempt_id"]
        task.update(task_id="second", context_id="meeting" if context == "same" else "concert",
                    context_basis="Class concert")
        if context != "repeat":
            task["prompt"] = task["surfaces"]["prompt"]["text"] = "Invite someone to the concert."
        wp.start(root, root, key, dict(task=task, expected_revision=ws.current(root, key)["revision"]))
        if support != "none":
            example = "Please join us." if support in ("example", "ai_rewrite") else "Check the intended reader."
            send("exposure", support=support, surface="chat", text=example)
        send("submit", text="Please join us.")
        draft = micro()["drafts"][0]
        review = rubric(task, draft, "not_met")
        require(not accepted(send, "assess", draft_id=draft["id"],
                             review=dict(review, target_skill_id="writing_skill:cohesion")), "wrong assessment target")
        send("assess", draft_id=draft["id"], review=review)
        first = wp.summarize(micro())["first"]
        expected = context == "fresh" and support == "none"
        require(first["task_relation"] == relations[context] and first["answer_support"] == support
                and (first["eligibility"] == "eligible") == expected
                and (first["production_origin"] == "ai_or_mixed") == (support in ("example", "ai_rewrite")),
                "recorded exposure", context, support)
        send("exposure", support="hint", surface="sidebar", text="Clarify the invitation.")
        send("submit", base_draft=draft["id"], text="Will you join our class?")
        revision = micro()["drafts"][-1]
        require(not accepted(send, "assess", draft_id=draft["id"], review=review), "old draft reassessed")
        send("assess", draft_id=revision["id"], review=rubric(task, revision, "met"))
        report = wp.report(root, key)["current"]
        require(wp.summarize(micro())["first"] == first and report["eligible"] == report["not_met"] == expected
                and report["met"] == 0, "revision replaced first score", context, support)
        count_cases += 1
    require(count_cases == 20, "exercise history coverage")
    return count_cases


def scores():
    """Use real rubric evaluation and aggregation, with one eligible condition tuple as the oracle."""
    cases = 0
    profiles = set()
    entries = []
    target = ("applicable", "none", "none", "new_context", "human_initial")
    for mode, cue, support, relation, origin, opportunity, rating in product(
        ("open", "training"), ("none", "form", "function", "unknown"),
        ("none", "hint", "example", "ai_rewrite", "unknown"),
        ("same_task", "new_task_same_context", "new_context", "unknown"),
        ("human_initial", "human_revision", "ai_or_mixed"),
        ("applicable", "not_applicable", "unknown"), ("met", "not_met", "unknown", None)
    ):
        if mode == "training" and cue == "none":
            continue  # The training surface always exposes at least the goal.
        task = tasks.task_contract(task_spec(mode, cue, opportunity, relation))
        conditions = dict(task_cue=task["task_cue"], answer_support=support, task_relation=relation,
                          production_origin=origin)
        draft = dict(id="draft", text="Please join us.", conditions=conditions,
                     parent="previous" if origin == "human_revision" else None)
        review = tasks.judge(task, draft, rubric(task, draft, rating)) if rating else None
        obs = tasks.observation(task, draft, review)
        facts = (opportunity, cue, support, relation, origin)
        possible = mode == "open" and all(f in (wanted, "unknown") for f, wanted in zip(facts, target))
        eligible = mode == "open" and facts == target
        result = "not_applicable" if opportunity == "not_applicable" else rating or "unknown"
        require(obs["eligibility"] == ("eligible" if eligible else "eligibility_pending" if possible else "ineligible")
                and obs["target_result"] == result
                and obs["open_task_transfer_observed"] == (eligible and result == "met"),
                "incorrect transfer evidence", mode, facts, rating)
        cases += 1
        if draft["parent"] is not None:
            continue  # Only first submissions can contribute to report metrics.
        entry = dict(first=obs, skipped=False, switched=False)
        entries.append(entry)
        row = tasks.metrics([entry])
        counts = tuple(row[k] for k in ("independent_initial", "eligible", "met", "not_met", "result_unknown"))
        independent = cue == support == "none" and origin == "human_initial"
        require(counts == (independent, eligible, eligible and result == "met",
                           eligible and result == "not_met", eligible and result == "unknown"), "score", facts, rating)
        profiles.add((not independent, eligible and result == "unknown", *counts))
    aggregate = tasks.metrics(entries)
    require((cases, len(entries), aggregate["eligible"], aggregate["met"], aggregate["not_met"],
             aggregate["result_unknown"], aggregate["eligibility_pending"], aggregate["not_applicable"],
             aggregate["observed_success_over_all_eligible"]) == (5040, 3360, 4, 1, 1, 2, 60, 1120, 0.25),
            "cohort coverage", aggregate)
    require(tasks.metrics([])["observed_success_over_all_eligible"] is None, "empty cohort")
    return dict(observations=cases, first_submissions=len(entries), aggregate=aggregate), sorted(profiles)


def prove_cohorts(profiles):
    """An arbitrary multiset of measured unit contributions under additive counting."""
    import z3

    weights = [z3.Int(f"n{i}") for i in range(len(profiles))]
    total = lambda column: z3.Sum([w * int(r[column]) for w, r in zip(weights, profiles)])
    independent, eligible, met, missed, unknown = map(total, range(2, 7))
    old_met, old_n = z3.Ints("old_met old_n")
    solver = z3.Solver()
    solver.set(timeout=10000)
    solver.add(*(w >= 0 for w in weights), old_met > 0, old_n >= old_met)
    require(solver.check() == z3.sat, "empty starting model")
    results = {}

    def disprove(name, assumptions, violation):
        solver.push()
        solver.add(*assumptions)
        require(solver.check() == z3.sat, "vacuous premises", name)
        solver.add(violation)
        status = solver.check()
        require(status == z3.unsat, name, status, solver.model() if status == z3.sat else solver.reason_unknown())
        solver.pop()
        results[name] = str(status)

    disprove("score_partition", [], z3.Or(met + missed + unknown != eligible, eligible > independent))
    disprove("nonindependent_additions", [total(0) == z3.Sum(weights), total(0) > 0],
             z3.Or(met != 0, eligible != 0))
    disprove("ungraded_dilution", [total(1) == z3.Sum(weights), total(1) > 0],
             (old_met + met) * old_n >= old_met * (old_n + eligible))
    return dict(z3=z3.get_version_string(), rows=profiles, counterexample_queries=results,
                columns=["not_independent", "eligible_unknown", "independent_initial", "eligible",
                         "met", "not_met", "result_unknown"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prove", action="store_true", help="also check the additive cohort model with z3-solver")
    args = parser.parse_args()
    repo = Path.cwd().resolve()
    if not (repo / "english_pipeline/guided_points.py").is_file():
        parser.error("run from the public repository root")
    sys.path.insert(0, str(repo))
    with TemporaryDirectory(prefix="lesson-proof-") as home, patch.dict(
            os.environ, {"HOME": home, "TMPDIR": home, "KAOYAN_ENGLISH_GUIDED_POINTS": "on"}, clear=True):
        from english_pipeline import guided_points as gp, lesson_point_memory as memory
        from english_pipeline import reading_writing_tasks as tasks, writing_practice as wp, writing_workspace as ws
        from english_pipeline.errors import ValidationError
        from english_pipeline.util import object_sha256, text_sha256

        sequence = count(10000)
        with patch.object(gp, "uuid4", lambda: UUID(int=next(sequence))), \
             patch.object(wp, "uuid4", lambda: UUID(int=next(sequence))):
            state, graded, submissions = classroom(Path(home))
            output = dict(submissions=submissions, bindings=packet_binding(state), guided=guided_outcomes(state),
                          controls=controls(state["micro"], graded))
            output["first_answer_histories"] = first_answer_history(Path(home))
        output["scores"], vectors = scores()
        if args.prove:
            output["additive_model"] = prove_cohorts(vectors)
        print(json.dumps(output, indent=2))
