#!/usr/bin/env python3
"""Offline, opt-in visibility and evidence checks against a public checkout.

Run python -B tests/proofs/visibility.py [--repo PATH] [--z3] > receipt.json.
No production writes. The projection and observation fixtures are temporary.
Only --z3 needs the optional proof environment. Use --witness for a minimal
split-evidence replay. With --require-joint a detected gap exits nonzero.

The reader oracle is a set of (article, question) cells, not a copy of the
reader's branching or SQL. The grade automaton is extracted by calling the
actual validator, dry-run writer and review projection on each finite input.
The symbolic argument is about the resulting three-state abstraction. It does
not establish authenticity of upstream packages, semantic classification of
free prose, or atomicity during concurrent publication.
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

ARTICLES = ("ARTICLE-A", "ARTICLE-B")
QUESTIONS = ("Q21", "Q22")
CELLS = tuple(itertools.product(ARTICLES, QUESTIONS))
KEYS = ("syntax:clarity", "syntax:seclusion")
ALIASES = ("word:quartz", "word:teal")
ROUTES = ("key", "alias", "episode", "candidate", "lexical")
LIFECYCLES = ("current", "global", "point", "withdrawn", "wrong_version",
              "accepted", "all_removed", "claim_only", "summary")
CLAIMS = ((0,), (1,), (2,), (3,), (0, 1), (0, 2), (0, 1, 2, 3))
DAY = "2025-03-06"
STAMP = DAY + "T12:00:00+08:00"


def require(condition, **detail):
    if not condition:
        raise AssertionError(json.dumps(detail, sort_keys=True, ensure_ascii=False))


def store(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, sort_keys=True), encoding="utf-8")


def subsets(items):
    for mask in range(1 << len(items)):
        yield tuple(value for i, value in enumerate(items) if mask & (1 << i))


def scope_matrix():
    """A set of mixed bindings never permits combining two different cells."""
    from english_pipeline.memory_query import _scoped

    # Two legitimate units of one question can coexist. A range, or an
    # article-only binding in this protected domain, cannot stand in for one.
    atoms = [(s, q, q + "-" + part, (s, q))
             for s, q in CELLS for part in ("STEM", "A")]
    atoms += [(s, "Q21", "Q21-Q22", None) for s in ARTICLES]
    atoms += [(s, None, "S01", None) for s in ARTICLES]
    total = allowed = 0
    mutation = None
    for group in subsets(atoms):
        episode = {"bindings": [{"source_ids": [s], "question_ids": [q] if q else [],
                                 "unit_ids": [unit]} for s, q, unit, _ in group],
                   # A union of independently indexed IDs cannot prove a single binding.
                   "source_ids": list(ARTICLES), "unit_ids": [], "question_ids": list(QUESTIONS)}
        for s, q in CELLS:
            expected = {atom[3] for atom in group} == {(s, q)}
            actual = _scoped(episode, s, None, q, language_container=False)
            require(actual == expected, group=group, request=[s, q], observed=actual, expected=expected)
            if mutation is None and not actual and any(atom[3] == (s, q) for atom in group):
                mutation = dict(case=group, request=[s, q], actual=False, any_binding_mutant=True)
            total += 1
            allowed += actual
    require(total == 16384 and allowed == 12 and mutation, total=total, allowed=allowed)
    return dict(cases=total, allowed=allowed, denied=total - allowed, mutant=mutation)


def episode_id(k, i):
    return f"E{k}-{i}"


def marker(k, i):
    return f"observationx{k}x{i}x"


def key_records(repo):
    from english_pipeline.util import file_sha256

    records = []
    for k, key in enumerate(KEYS):
        episodes = []
        for i, (article, question) in enumerate(CELLS):
            source = Path("articles") / f"record{k}-{i}.md"
            (repo / source).parent.mkdir(parents=True, exist_ok=True)
            (repo / source).write_text(marker(k, i) + "\n", encoding="utf-8")
            episodes.append(dict(episode_id=episode_id(k, i), study_date=f"2025-01-0{i + 1}",
                                 source_id=article, question_id=question, unit_id=question + "-STEM",
                                 first_attempt=marker(k, i), correction="Synthetic correction.",
                                 later_observation="Guided follow-up.", hint_dependence="hint",
                                 evidence=[dict(path=source.as_posix(), sha256=file_sha256(repo / source),
                                                locator="lines/1-1")]))
        records.append(dict(key=key, aliases=[ALIASES[k]], episodes=episodes,
                            visibility=("answer_free", "protected")[k],
                            teaching_hint=f"aggregatex{k}x"))
    return records


def lifecycle_for(k, policy, current):
    key = KEYS[k]
    version = {key: current} if policy in ("accepted", "all_removed") else {}
    if policy == "wrong_version":
        version = {key: "0" * 64}
    revoked = {"withdrawn": (0,), "wrong_version": (0,), "accepted": (0,),
               "all_removed": (0, 1, 2, 3)}.get(policy, ())
    return dict(global_pending=policy == "global", pending_keys={key: ["revision"]} if policy == "point" else {},
                invalidated_summary_keys=[key] if policy == "summary" else [],
                invalidated_episode_ids=[episode_id(k, i) for i in revoked], accepted_summary_hashes=version,
                invalidated_claim_ids=[f"C{k}-3"] if policy == "claim_only" else [])


def expected_cells(k, route, article, question, unlock, policy, view):
    # Only a currently accepted revision survives withdrawal, and only
    # remaining cells may be read. A short question has no global meaning.
    if policy not in ("current", "accepted", "claim_only") or (question and not article):
        return set()
    if k and not (route in ("key", "alias", "episode") and (article, question) in CELLS
                  and question in unlock):
        return set()
    requested = {0} if route == "episode" else set(range(4))
    if policy == "accepted":
        requested.discard(0)
    selected = {i for i in requested if article in (None, CELLS[i][0]) and question in (None, CELLS[i][1])}
    return {max(selected)} if view == "teaching" and selected else selected


def reader_matrix(repo):
    from english_pipeline import memory_query as mq, memory_store as ms, personal_summary as ps
    from english_pipeline.util import canonical_bytes, load_json

    state = repo / "intake"
    records = key_records(repo)
    ps.publish_personal_summaries(repo, state, dict(schema_version=ps.SCHEMA, records=records),
                                  bootstrap_existing_formal=True)
    built = ms.build_memory_projection(repo, state)
    require(built["counts"]["safe_point_count"] == 1 and not built["counts"]["issues"],
            fixture=built["counts"])
    claims = {}
    for k, key in enumerate(KEYS):
        for j, dependencies in enumerate(CLAIMS):
            cid = f"C{k}-{j}"
            claims[cid] = dict(claim_id=cid, point_key=key, status="candidate", basis="inference",
                               content=f"claimx{k}x{j}x", valid_from="2025-01-01",
                               evidence_episode_ids=[episode_id(k, i) for i in dependencies])
    store(state / "memory/claims.json", {"claims": claims})
    life = state / "memory/lifecycle.json"
    index = load_json(state / "personal-summary/current.json")
    counts, examples, mutants = Counter(), {}, {}
    for k, policy in itertools.product(range(2), LIFECYCLES):
        key = KEYS[k]
        digest = index["routes"][ps.key_hash(key)]["sha256"]
        store(life, lifecycle_for(k, policy, digest))
        for route, article, question, unlock, view in itertools.product(
                ROUTES, (None, *ARTICLES), (None, *QUESTIONS), subsets(QUESTIONS), ("history", "teaching")):
            request = {"key": dict(keys=[key]), "alias": dict(keys=[ALIASES[k]]),
                       "episode": dict(ids=[episode_id(k, 0)]),
                       "candidate": dict(query="nonexistentquery", candidate_keys=[key]),
                       "lexical": dict(query=f"aggregatex{k}x")}[route]
            case = [k, policy, route, article, question, unlock, view]
            result = mq.query_memory_context(repo, state, **request, source_id=article, question_id=question,
                                             unlocked_question_ids=list(unlock), view=view, max_bytes=16384)
            encoded = canonical_bytes(result).decode()
            expected = expected_cells(k, route, article, question, unlock, policy, view)
            expected_ids = [episode_id(k, i) for i in sorted(expected, reverse=True)]
            points = result["matched"]
            episodes = [ep for point in points for ep in
                        ([point["latest_observation"]] if view == "teaching" else point["episodes"])]
            actual_ids = [ep["episode_id"] for ep in episodes]
            require(actual_ids == expected_ids and [p["key"] for p in points] == ([key] if expected else []),
                    case=case, expected=expected_ids, observed=actual_ids, status=result["status"])
            require(all((marker(j, i) in encoded) == (j == k and i in expected)
                        for j in range(2) for i in range(4)), case=case, unexpected_observation=True)
            paths = {ref["path"] for p in points for ref in p["sources"]}
            require(paths == {f"articles/record{k}-{i}.md" for i in expected}
                    and all(p["visibility"] == ("answer_free", "protected")[k] for p in points),
                    case=case, unexpected_source_or_visibility=sorted(paths))
            require(all(e["hint_dependence"] == "hint" for e in episodes)
                    and result["coverage"]["not_a_mastery_assessment"]
                    and result["formal_write_count"] == result["learning_event_write_count"] == 0,
                    case=case, evidence_changed=True)
            require(not (article or question) or "teaching_hint" not in (points or [{}])[0],
                    case=case, unscoped_hint=True)
            if not expected and route in ("alias", "episode"):
                require(key not in encoded, case=case, denied_identity=True)
            expected_claims = {f"C{k}-{j}" for j, deps in enumerate(CLAIMS) if set(deps) <= expected
                               and not (policy == "claim_only" and j == 3)}
            returned = [c for p in points for c in p["claims"]]
            require({c["claim_id"] for c in returned} == expected_claims and len(returned) == len(expected_claims)
                    and all(c["status"] == "candidate" and set(c["evidence_episode_ids"]) <= set(actual_ids)
                            for c in returned)
                    and all((f"claimx{j}x{i}x" in encoded) == (f"C{j}-{i}" in expected_claims)
                            for j in range(2) for i in range(len(CLAIMS))),
                    case=case, wanted=sorted(expected_claims), got=returned)
            counts["cases"] += 1
            counts["allowed" if expected else "denied"] += 1
            counts["claims_delivered"] += len(returned)
            label = ("protected" if k else "public") + ("_allowed" if expected else "_denied")
            counts[label] += 1
            examples.setdefault(label, dict(case=case, episodes=actual_ids, status=result["status"]))
            if expected and policy == "accepted" and route == "key":
                examples.setdefault("after_withdrawal", dict(case=case, episodes=actual_ids))
            # Independent policy mutants. A mutant is killed only if the real
            # reader disagrees on the same complete case and the oracle agreed.
            changes = {}
            if k and question and unlock and question not in unlock:
                changes["any_unlock"] = (route, article, question, QUESTIONS, policy)
            if k and route == "candidate":
                changes["treat_candidate_as_exact"] = ("key", article, question, unlock, policy)
            if k and question and not article:
                changes["guess_missing_article"] = (route, ARTICLES[0], question, unlock, policy)
            if policy == "accepted":
                changes["restore_withdrawn_episode"] = (route, article, question, unlock, "current")
            if policy == "wrong_version":
                changes["accept_wrong_revision"] = (route, article, question, unlock, "accepted")
            if policy == "global":
                changes["ignore_global_pending"] = (route, article, question, unlock, "current")
            for name, fields in changes.items():
                alternative = expected_cells(k, *fields, view)
                if alternative != expected:
                    mutants.setdefault(name, dict(case=case, production=actual_ids,
                                                  mutant=[episode_id(k, i) for i in sorted(alternative, reverse=True)]))
            if expected and not expected_claims.issuperset({f"C{k}-4"}) and expected.intersection({0, 1}):
                mutants.setdefault("any_claim_dependency", dict(case=case, production=sorted(expected_claims),
                                                                mutant_extra=f"C{k}-4"))
    require(counts["cases"] == 6480 and counts["protected_allowed"] > 0 and counts["public_allowed"] > 0
            and counts["denied"] > 0 and len(mutants) == 7, counts=counts, mutants=list(mutants))
    store(life, {})
    return dict(counts=counts, witnesses=examples, mutants=mutants), check_archive(repo, state, records, built)


def check_archive(repo, state, records, built):
    """The reader must apply current source checks when an earlier publication is pinned."""
    from english_pipeline import memory_query as mq, memory_store as ms, personal_summary as ps

    publication = "EN-MEMORY-" + "C" * 24
    store(state / "memory/publications" / (publication + ".json"),
          dict(publication_id=publication, status="ready", pending_component=None, ready_at="2099-01-01T00:00:00Z",
               memory_generation=built["generation"], summary_index_sha256=built["summary_index_sha256"]))
    request = dict(keys=[KEYS[0]], source_id=ARTICLES[0], question_id=QUESTIONS[0],
                   unlocked_question_ids=[QUESTIONS[0]], view="history", max_bytes=16384)
    receipts = {}
    def check(name, pinned, allowed):
        extra = dict(as_of="2099-01-02", known_publication=publication) if pinned else {}
        result = mq.query_memory_context(repo, state, **request, **extra)
        ids = [e["episode_id"] for point in result["matched"] for e in point["episodes"]]
        require(ids == ([episode_id(0, 0)] if allowed else []), stage=name, observed=ids)
        receipts[name] = dict(status=result["status"], episodes=ids)

    check("initial", True, True)
    life = state / "memory/lifecycle.json"
    store(life, {"invalidated_episode_ids": [episode_id(0, 0)]})
    check("withdrawal", True, False)
    store(life, {})
    changed = dict(records[0], visibility="protected")
    ps.publish_personal_summaries(repo, state, dict(schema_version=ps.SCHEMA, records=[changed]),
                                  bootstrap_existing_formal=True)
    check("projection_behind_current", True, False)
    ms.build_memory_projection(repo, state, keys=[KEYS[0]])
    check("new_protection", True, False)
    check("current_exact_unlock", False, True)
    return receipts


# An evidence row is already resolved to one synthetic user message. The
# resolver and capture receipt are upstream of this model. No package prefix
# or real message is read from the user's account.
PACKAGE = "EN-PKG-20250306-0000000000000001"
ITEM = "20250306-001"
OTHER = "20250306-002"
RESPONSE = "The lamp was amber."
REASON = "Its yellow light matched the sample."
HINTS = ("none", "hint", "explanation", "not_observed")
REASONS = ("valid", "invalid", "not_observed")
ORDINARY = ("answer", "review", "correction")
OUTCOMES = ("correct", "incorrect", "unresolved")
PROPOSALS = ("accepted", "modified", "rejected")
# Automaton states: no decision, active for review, prior independent proof.
UNSEEN, ACTIVE, MASTERED = range(3)
HOLD, CONTRADICTION, INDEPENDENT = range(3)


def evidence_fixture(repo):
    identity = dict(source_id="ARTICLE-A", sentence_id="S01", source_kind="article",
                    answer_exposure="answer_free", source_sentence="A lamp illuminated the wall.",
                    web_result=dict(origin="project-A", task_id="synthetic", source_commit="a" * 40))
    root = repo / "synthetic-review"
    store(root / "source.json", {"identity": identity})
    store(root / "manifest.json", {"study_date": DAY, "created_at": STAMP})
    return [dict(package_id=PACKAGE, path=str(root))]


def message_rows(bits):
    from english_pipeline.util import object_sha256

    rows = []
    for ordinal, (supports, tagged) in enumerate(bits):
        content = RESPONSE + " " + REASON if supports else "A boat is green. The paint was emerald."
        node = dict(role="user", sequence=ordinal + 1, content=content,
                    metadata={"evidence_tags": ["independent_correct_use"] if tagged else []})
        binding = dict(package_id=PACKAGE, package_sha256="b" * 64, resolved_role="user",
                       resolved_type="conversation_message", resolved_node_sha256=object_sha256(node),
                       pointer=f"conversation.json#/messages/{ordinal}",
                       kind="independent_correct_use" if tagged else "user_message")
        rows.append(dict(binding=binding, value=node))
    return rows


def event_for(kind, outcome, hint, reasoning, target):
    proposal = kind == "adjudication"
    return dict(event_key="synthetic-event", kind=kind, origin="project-A" if proposal else "daily",
                task_id="synthetic" if proposal else None, source_commit="a" * 40 if proposal else None,
                source_id="ARTICLE-A", unit_id="S01", observed_at=STAMP, outcome=outcome,
                bank_ids={"direct": [ITEM], "concept": [], "both": [ITEM], "unrelated": [OTHER]}[target],
                concept_ids=["bank:" + ITEM] if target in ("concept", "both") else [],
                sentence_pattern_ids=[], hint_dependence=hint, reasoning_status=reasoning,
                user_response=RESPONSE, reasoning=REASON if reasoning != "not_observed" else "", correction="")


def action_for(documents, event, resolved):
    from english_pipeline.errors import ValidationError
    from english_pipeline.learning_state import validate_learning_event

    try:
        visibility = validate_learning_event(event, resolved, study_date=DAY, package_documents=documents)
    except ValidationError:
        return None
    fields = ("package_id", "package_sha256", "pointer", "kind")
    return dict(action_type="learning_event_append", action_id="synthetic-action", reason="synthetic",
                event=event, _learning_visibility=visibility, _resolved_evidence=resolved,
                evidence_refs=[{k: row["binding"][k] for k in fields} for row in resolved])


def prior_rows(state, backfill):
    from english_pipeline.review_status import append_review_status_record

    if state == UNSEEN:
        return []
    when = "13:00" if backfill else "11:00"
    return [append_review_status_record(
        [], event_type="reactivate_for_review" if state == ACTIVE else "independent_mastery_confirmed",
        item="quartz", bank_id=ITEM, study_date=DAY, observed_at=DAY + "T" + when + ":00+08:00",
        source_capture_event_ids=[PACKAGE], sentence_evidence=[{"user_response": "Prior observation."}],
        reason="synthetic prior")]


def simulate(action, prior, learning=()):
    from english_pipeline import writer
    from english_pipeline.review_status import effective_review_status

    if action is None:
        rows, events = prior, learning  # A rejected event is never submitted to the writer.
    else:
        outcome = writer._simulate(
            [action], [], master_rows=[dict(id=ITEM, item="quartz"), dict(id=OTHER, item="teal")],
            mastered_rows=[], sp_text="", review_status_records=prior, learning_event_records=list(learning),
            study_date=DAY, dry_run=True)
        rows, events = outcome[3], outcome[7]
    projection = effective_review_status(rows).get("quartz", {}).get("status")
    state = {None: UNSEEN, "unmastered_reactivated": ACTIVE, "independent_correct_use": MASTERED}[projection]
    return state, rows, events


def grade_matrix(documents):
    """Collect a transition relation directly from production, not the oracle."""
    labels = [*itertools.product(ORDINARY, OUTCOMES), *(("adjudication", out) for out in PROPOSALS)]
    counts, edge_cases = Counter(), {}
    responses = {bit: message_rows([(True, bit)]) for bit in (False, True)}
    # There is no earlier/later distinction without a previous observation.
    histories = {(UNSEEN, False): []}
    histories.update({(pre, old): prior_rows(pre, old) for pre in (ACTIVE, MASTERED) for old in (False, True)})
    for (kind, outcome), hint, reason, tagged, target in itertools.product(
            labels, HINTS, REASONS, (False, True), ("direct", "concept", "both", "unrelated")):
        event = event_for(kind, outcome, hint, reason, target)
        action = action_for(documents, event, responses[tagged])
        assessment = kind in ("answer", "review")
        strong = assessment and (outcome, hint, reason) == ("correct", "none", "valid")
        negative = assessment and ("incorrect" == outcome or reason == "invalid")
        case = [kind, outcome, hint, reason, tagged, target]
        require((action is not None) == (not strong or tagged), case=case, accepted=bool(action))
        counts["validator_inputs"] += 1
        counts["validator_rejections"] += action is None
        for (pre, old), prior in histories.items():
            # Independent temporal rule. Older precise observations may be
            # recorded, but do not supersede an existing later observation.
            current = target != "unrelated" and (pre == UNSEEN or not old)
            effect = INDEPENDENT if current and strong and tagged else CONTRADICTION if current and negative else HOLD
            seen, rows, events = simulate(action, prior)
            expected = {HOLD: pre, INDEPENDENT: MASTERED, CONTRADICTION: ACTIVE}[effect]
            require(seen == expected, case=case, prior=pre, backfill=old, observed=seen, expected=expected)
            require(len(rows) - len(prior) == int(negative or (strong and tagged))
                    and len(events) == int(action is not None), case=case, ledger_counts=[len(rows), len(events)])
            if action is not None:
                again, new_rows, new_events = simulate(action, rows, events)
                require((again, new_rows, new_events) == (seen, rows, events), duplicate=case)
                counts["replay_checks"] += 1
            counts["transitions"] += 1
            counts[("hold", "reactivate", "independent")[effect]] += 1
            key = (pre, effect, seen)
            if key not in edge_cases or (effect == HOLD and case == ["answer", "correct", "hint", "valid", False, "direct"] and not old):
                edge_cases[key] = dict(input=case, prior=pre, backfill=old, observed=seen, effect=effect)
    require(counts["validator_inputs"] == 1152 and counts["transitions"] == 5760
            and counts["validator_rejections"] == 8 and counts["replay_checks"] == 5720
            and len(edge_cases) == 9, counts=counts, cases=len(edge_cases))
    return dict(counts=counts, edge_witnesses=list(edge_cases.values())), edge_cases


def split_case(documents, kind, bits):
    event = event_for(kind, "correct", "none", "valid", "direct")
    action = action_for(documents, event, message_rows(bits))
    observed, _rows, _events = simulate(action, [])
    return dict(kind=kind, messages=bits, validator_accepted=action is not None,
                separate=any(a for a, _ in bits) and any(b for _, b in bits),
                joint=any(a and b for a, b in bits), simulated_mastery=observed == MASTERED)


def split_matrix(documents):
    """Detect an evidence-binding gap without requiring that a bug persist."""
    rows = [split_case(documents, kind, bits) for kind in ("answer", "review") for n in (1, 2)
            for bits in itertools.product(tuple(itertools.product((False, True), repeat=2)), repeat=n)]
    counterexamples = [r for r in rows if r["simulated_mastery"] and not r["joint"]]
    require(len(rows) == 40 and any(r["joint"] and r["simulated_mastery"] for r in rows)
            and any(not r["separate"] and not r["simulated_mastery"] for r in rows),
            message_matrix_not_discriminating=True)
    require(all(not r["joint"] or r["simulated_mastery"] for r in rows), legitimate_evidence_rejected=True)
    return dict(cases=len(rows), counterexamples=counterexamples, rows=rows)


def symbolic(edge_cases, documents):
    import z3 as z

    def check(expressions, expected):
        solver = z.Solver()
        solver.add(*expressions)
        result = solver.check()
        require(result == expected, solver=str(result), expected=str(expected))
        return solver.model() if result == z.sat else None

    # Independent history monitor. Its bit says the last effective decisive
    # event was strong. The implementation state comes from observed transitions.
    state, effect, following = z.Ints("state effect following")
    last_strong = z.Bool("last_strong")
    monitor_next = z.If(effect == HOLD, last_strong, effect == INDEPENDENT)
    invariant = (state == MASTERED) == last_strong
    next_invariant = (following == MASTERED) == monitor_next

    def relation(rows):
        return z.Or([z.And(state == old, effect == label, following == new) for old, label, new in rows])

    edges = relation(edge_cases)
    check([state == UNSEEN, z.Not(last_strong), z.Not(invariant)], z.unsat)
    check([edges, invariant, z.Not(next_invariant)], z.unsat)
    check([edges, effect == CONTRADICTION, following != ACTIVE], z.unsat)
    check([edges, state == ACTIVE, effect == INDEPENDENT, following == MASTERED], z.sat)
    # A concrete, production-observed guided transition is the negative
    # control. The mutant promotes that event and must violate induction.
    original = (ACTIVE, HOLD, ACTIVE)
    mutant = (set(edge_cases) - {original}) | {(ACTIVE, HOLD, MASTERED)}
    guided = check([relation(mutant), invariant, z.Not(next_invariant)], z.sat)
    require((guided[state].as_long(), guided[effect].as_long()) == (ACTIVE, HOLD), mutant_unexpected=True)
    witness = edge_cases[original]
    input_case = witness["input"]
    action = action_for(documents, event_for(*input_case[:4], input_case[5]), message_rows([(True, input_case[4])]))
    observed, _, _ = simulate(action, prior_rows(ACTIVE, witness["backfill"]))
    require(observed == ACTIVE and guided[following].as_long() == MASTERED, witness=witness)

    # Two predicates on the SAME finite set of messages. A_i means that
    # response and reasoning occur together. T_i is an independent-use tag.
    # For one message the separate tests imply joint support, but two
    # messages suffice to invalidate that implication.
    replay = []
    for n in (1, 2):
        a = [z.Bool(f"answer_{i}") for i in range(n)]
        t = [z.Bool(f"tag_{i}") for i in range(n)]
        separate = z.And(z.Or(a), z.Or(t))
        joint = z.Or([z.And(x, y) for x, y in zip(a, t)])
        check([joint, z.Not(separate)], z.unsat)
        m = check([separate, z.Not(joint)], z.unsat if n == 1 else z.sat)
        if m is not None:
            bits = [(z.is_true(m.eval(x)), z.is_true(m.eval(y))) for x, y in zip(a, t)]
            for kind in ("answer", "review"):
                trial = split_case(documents, kind, bits)
                require(trial["separate"] and not trial["joint"], faulty_model_witness=trial)
                replay.append(trial)
    return dict(z3=z.get_version_string(), initial="unsat", inductive_step="unsat",
                contradiction_preserving_mastery="unsat", real_promotion_reachable="sat",
                guided_promotion_mutant=dict(solver="sat", actual=witness, mutant_next=MASTERED),
                split_witness=dict(one_message="unsat", two_messages="sat", production_replay=replay))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--z3", action="store_true", help="Check induction and witness minimality with optional Z3")
    parser.add_argument("--witness", action="store_true", help="Run only a split-witness example and controls")
    parser.add_argument("--require-joint", action="store_true", help="Exit nonzero if the stricter evidence rule fails")
    args = parser.parse_args()
    source = args.repo.resolve(strict=True)
    require((source / "english_pipeline/memory_query.py").is_file(), expected_public_checkout=True)
    sys.path.insert(0, str(source))
    sys.dont_write_bytecode = True

    def offline(event, _args):
        if event.startswith("socket."):
            raise RuntimeError("offline proof attempted a network operation")

    sys.addaudithook(offline)
    with tempfile.TemporaryDirectory(prefix="visibility-proof-") as temporary:
        repo = Path(temporary).resolve()
        os.environ.update(HOME=str(repo), TMPDIR=str(repo))
        from english_pipeline import memory_query, writer
        for module in (memory_query, writer):
            require(Path(module.__file__).resolve().is_relative_to(source), wrong_module=module.__name__)
        if args.witness:
            docs = evidence_fixture(repo)
            cases = {"response_only": [(True, False)], "tag_only": [(False, True)],
                     "joint_control": [(True, True)], "split": [(False, True), (True, False)]}
            rows = {name: split_case(docs, "answer", bits) for name, bits in cases.items()}
            require(rows["joint_control"]["simulated_mastery"]
                    and not any(rows[k]["simulated_mastery"] for k in ("response_only", "tag_only")),
                    invalid_controls=rows)
            print(json.dumps(rows, indent=2, sort_keys=True))
            return int(args.require_joint and rows["split"]["simulated_mastery"])
        scope = scope_matrix()
        matrix, archive = reader_matrix(repo)
        documents = evidence_fixture(repo)
        grade, edges = grade_matrix(documents)
        split = split_matrix(documents)
        result = dict(binding_scope=scope, reader=matrix, publication_replay=archive,
                      grade=grade, split=split, formal_writes=0)
        if args.z3:
            result["symbolic"] = symbolic(edges, documents)
    print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))
    if args.require_joint and split["counterexamples"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
