"""Offline display receipt proof and bounded checks. Optional dependency: z3-solver.

Run python -I -B tests/proofs/receipts.py [public-checkout]. No browser or
service is started. The ordered acknowledgement machine is a proposed model,
not an assertion that the external display owner implements that machine.
"""
from __future__ import annotations

from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
from itertools import product, takewhile
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
import sys
import tempfile
from typing import NamedTuple
from unittest.mock import patch

import z3 as z


STAGES = ("saved", "served", "rendered", "placed")
EVENTS = ("unused", *STAGES, "failure", "retry", "publish", "revoke")
FAIL, BEGIN, PUBLISH, REVOKE = 5, 6, 7, 8


class State(NamedTuple):
    op: object
    revision: object
    epoch: object
    live_revision: object
    live_epoch: object
    progress: object
    blocked: object
    evidence: tuple


class Event(NamedTuple):
    kind: object
    op: object
    revision: object
    epoch: object
    revision_type: object  # 0 integer, 1 JSON true, 2 equal-valued float


def event(index):
    return Event(*z.Ints(" ".join(f"{name}_{index}" for name in Event._fields)))


def legal(e):
    return z.And(e.kind >= 1, e.kind <= REVOKE, e.op > 0, e.revision > 0, e.epoch > 0,
                 e.revision_type >= 0, e.revision_type <= 2,
                 z.Implies(e.revision_type == 1, e.revision == 1))


def fresh(s):
    return z.And(s.revision == s.live_revision, s.epoch == s.live_epoch)


def transition(s, e, omit=None):
    """A request accumulates a prefix. A retry gets a fresh operation number."""
    start = e.kind == BEGIN
    changed = z.Or(e.kind == PUBLISH, e.kind == REVOKE)
    guards = {"operation": e.op == s.op, "revision": e.revision == s.revision,
              "epoch": e.epoch == s.epoch, "integer": e.revision_type == 0}
    matches = z.And(*(value for key, value in guards.items() if key != omit))
    q = s.progress
    failed = z.And(e.kind == FAIL, matches, omit != "failure")
    next_stage = z.And(matches, q >= 0, e.kind <= 4, z.Or(omit == "order", e.kind == q + 1))
    progress = z.If(start, q if omit == "reset" else 0,
                    z.If(failed, -1, z.If(next_stage, e.kind, q)))

    # Independent history monitor: H[i] records existence of an ordered subsequence
    # of valid reports through stage i since the last boundary. It uses the live
    # version directly and never consults the proposed implementation's counter.
    exact = z.And(e.op == s.op, e.revision == s.live_revision, e.epoch == s.live_epoch,
                  e.revision_type == 0)
    blocked = z.And(z.Not(start), z.Or(s.blocked, changed, z.And(exact, e.kind == FAIL)))
    evidence = tuple(z.And(z.Not(start), z.Not(blocked),
                           z.Or(old, z.And(exact, e.kind == i + 1, s.evidence[i-1] if i else True)))
                     for i, old in enumerate(s.evidence))
    return State(z.If(start, s.op + 1, s.op), z.If(start, s.live_revision, s.revision),
                 z.If(start, s.live_epoch, s.epoch),
                 s.live_revision + z.If(e.kind == PUBLISH, 1, 0),
                 s.live_epoch + z.If(e.kind == REVOKE, 1, 0), progress, blocked, evidence)


def credit(s, level, omit=None):
    return z.And(s.progress >= level, z.Or(omit == "recheck", fresh(s)))


def invariant(s):
    return z.And(s.op > 0, s.revision > 0, s.epoch > 0,
                 s.revision <= s.live_revision, s.epoch <= s.live_epoch,
                 s.progress >= -1, s.progress <= 4,
                 s.blocked == z.Or(s.progress < 0, z.Not(fresh(s))),
                 *(credit(s, i) == s.evidence[i-1] for i in range(1, 5)))


def solve(*conditions):
    solver = z.Solver()
    solver.add(*conditions)
    result = solver.check()
    if result == z.unknown:
        raise RuntimeError(solver.reason_unknown())
    return solver.model() if result == z.sat else None


def initial():
    return State(1, 1, 1, 1, 1, 0, False, (False,) * 4)


def shortest(omit):
    """Minimize event count first, then the number of malformed report fields."""
    state = initial()
    events, constraints, malformed = [], [], []
    for length in range(1, 6):
        e = event(length)
        events.append(e)
        constraints.append(legal(e))
        for mismatch in (e.op != state.op, e.revision != state.revision, e.epoch != state.epoch,
                         e.revision_type != 0):
            malformed.append(z.If(z.And(e.kind <= FAIL, mismatch), 1, 0))
        state = transition(state, e, omit)
        lie = z.And(credit(state, 4, omit), z.Not(state.evidence[3]))
        if solve(*constraints, lie) is None:
            continue
        for cost in range(4 * length + 1):
            model = solve(*constraints, lie, z.Sum(malformed) == cost)
            if model is not None:
                break
        trace = []
        for item in events:
            fields = {k: model.eval(v, model_completion=True).as_long() for k, v in item._asdict().items()}
            kind = fields.pop("kind")
            if kind <= FAIL:
                fields["revision_type"] = ("int", "bool", "float")[fields["revision_type"]]
                trace.append({"event": EVENTS[kind], **fields})
            else:
                trace.append({"event": EVENTS[kind]})
        return {"events": length, "malformed_fields": cost, "trace": trace}
    raise AssertionError(f"No separating trace within five steps for {omit}")


def prove_protocol():
    s = State(*z.Ints("op revision epoch live_revision live_epoch progress"),
              z.Bool("blocked"), z.Bools("saved served rendered placed"))
    e = event("step")
    assert solve(invariant(initial())) is not None
    assert solve(z.Not(invariant(initial()))) is None
    assert solve(invariant(s), legal(e)) is not None
    assert solve(invariant(s), legal(e), z.Not(invariant(transition(s, e)))) is None
    # Check reachable states, not just arbitrary satisfying assignments.
    state = initial()
    for step, kind in enumerate((1, 2, 3, 4, FAIL, BEGIN, 1, 2, 3, 4, PUBLISH, BEGIN, 1, 2, 3, 4, REVOKE)):
        state = transition(state, Event(kind, state.op, state.revision, state.epoch, 0))
        expected = (1, 2, 3, 4, -1, 0, 1, 2, 3, 4, -1, 0, 1, 2, 3, 4, -1)[step]
        assert solve(invariant(state), state.blocked == (expected == -1),
                     *(credit(state, i) == (i <= expected) for i in range(1, 5))) is not None
    variants = ("operation", "revision", "epoch", "integer", "order", "failure", "reset", "recheck")
    return {"base_violation": "unsat", "inductive_violation": "unsat", "nonempty_steps": 17,
            "relaxed_guards": {key: shortest(key) for key in variants}}


def profile(checks, mode, clean):
    """Requested evidence target: serving for update_only, placement for present."""
    depth = len(list(takewhile(lambda key: checks[key] == "pass", STAGES)))
    goal = 2 if mode == "update_only" else 4
    outcome = "success" if clean and depth >= goal else "partial" if depth else "unverified"
    return outcome, ("none", *STAGES)[depth]


def measure(root):
    """Exercise production request assembly, validation, error handling and CLI exit."""
    from english_pipeline import article_present as api
    from english_pipeline.article_workspace import require_revision
    from scripts import english_article as cli

    assert Path(api.__file__).resolve() == root / "english_pipeline/article_present.py"
    assert Path(cli.__file__).resolve() == root / "scripts/english_article.py"
    assert tuple(api.CHECKS) == STAGES
    values = api.SCHEMA["check_values"]
    modes = api.SCHEMA["present_modes"]
    assert set(values) == {"pass", "fail", "not_checked"} and set(modes) == {"present", "update_only"}
    state = dict(entity_key="SYN-page", operation_id="op-A", source_version="source", attempt_id="attempt",
                 access_epoch="epoch", revision=1, content_hash="synthetic")
    service = dict(port=12345, instance_id="fake")
    identity = dict(protocol=api.PROTOCOL, subject="english", entity_key=state["entity_key"],
                    canonical_url="http://127.0.0.1:12345/english/a/SYN-page", operation_id="op-A",
                    requested_revision=1, observed_revision=1)
    default = {**identity, "errors": [], "checks": dict.fromkeys(STAGES, "pass")}
    actual = state.copy()
    owner = default
    calls = Counter()
    after = {}
    returncode = 0
    home = Path.cwd()

    def read(*_):
        calls["revision"] += 1
        return actual.copy()

    def launch(argv, **kwargs):
        calls["launcher"] += 1
        request = json.loads(kwargs["input"])
        assert request["operation_id"] == state["operation_id"] and request["expected_revision"] == state["revision"]
        response = CompletedProcess(argv, returncode, json.dumps(owner))
        actual.update(after)  # A commit after the owner's observation, before receipt delivery.
        return response

    def run_cli(mode):
        stream = StringIO()
        with patch.object(sys, "argv", ["english_article.py", "present", "--mode", mode]), redirect_stdout(stream):
            code = cli.main()
        return code, json.loads(stream.getvalue())["display"]

    def run_consumer():
        return api.present(service, home, state, operation_id=state["operation_id"], mode="present", home=home)

    with (patch.object(cli, "ensure", lambda *_: service), patch.object(cli, "input_object", state.copy),
          patch.object(api, "read_http", read), patch.object(api, "register", lambda *_: None),
          patch.object(api, "manifest", lambda *_: {"invocation": {"argv": ["fixture"]}}),
          patch.object(api.subprocess, "run", launch)):
        groups = {}
        for mode, returncode, errors in product(modes, (0, 1), ([], ["reported_failure"])):
            totals, prefix, outcomes = Counter(), Counter(), Counter()
            examples = {}
            for vector in product(values, repeat=4):
                owner = {**default, "checks": dict(zip(STAGES, vector)), "errors": errors}
                code, receipt = run_cli(mode)
                outcome, highest = profile(receipt["checks"], mode, code == 0 and not receipt["errors"])
                outcomes[outcome] += 1
                prefix[highest] += 1
                totals["cases"] += 1
                totals["cli_zero"] += code == 0
                totals["cli_zero_with_failure"] += code == 0 and "fail" in vector
                totals["cli_zero_below_target"] += code == 0 and outcome != "success"
                totals["cli_zero_placed_without_rendered"] += (
                    code == 0 and vector[3] == "pass" and vector[2] != "pass")
                if code == 0 and outcome != "success":
                    distance = sum(v != "pass" for v in vector)
                    issue = "failed" if "fail" in vector else "unchecked"
                    if distance < examples.get(issue, {}).get("changes", 5):
                        examples[issue] = dict(changes=distance, checks=owner["checks"], exit=code, prefix=highest)
            assert totals["cases"] == 81
            groups[f"{mode}/exit{returncode}/errors{len(errors)}"] = {
                **totals, "evidence_prefix": dict(prefix), "outcome": dict(outcomes), "nearest": examples}

        # Hold all four component checks at pass and vary each revision independently.
        atoms = (None, False, True, 0, 1, 2, 1.0, 2.0, "1", "2")
        writer = Counter()
        for expected, supplied in product((1, 2), atoms):
            try:
                require_revision({"revision": expected}, {"expected_revision": supplied})
                allowed = True
            except api.ValidationError:
                allowed = False
            strict = type(supplied) is int and supplied == expected
            writer["cases"] += 1
            writer["accepted"] += allowed
            writer["strict_mismatch"] += allowed != strict

        counts, witnesses = Counter(), {}
        returncode = 0
        for expected, actual_rev, requested, observed, operation in product((1, 2), atoms, atoms, atoms, ("op-A", "op-B")):
            state["revision"] = expected
            actual = {**state, "revision": actual_rev}
            owner = {**default, "requested_revision": requested, "observed_revision": observed,
                     "operation_id": operation}
            result = run_consumer()
            accepted = not result["errors"]
            versions = {"service": actual_rev, "requested_revision": requested, "observed_revision": observed}
            different = [k for k, v in versions.items() if type(v) is not int or v != expected]
            strict = not different and operation == state["operation_id"]
            counts["cases"] += 1
            counts["clean"] += accepted
            counts["strict_matches"] += strict
            counts["clean_but_not_strict"] += accepted and not strict
            counts["strict_but_rejected"] += strict and not accepted
            counts["foreign_operation_accepted"] += accepted and operation != state["operation_id"]
            if accepted and len(different) == 1 and operation == state["operation_id"]:
                field, = different
                label = field + "/" + type(versions[field]).__name__
                if label not in witnesses:
                    code, received = run_cli("present")
                    witnesses[label] = {"expected": expected, **versions, "exit": code, "errors": received["errors"]}
        assert writer["cases"] == 20 and counts["cases"] == 4000

        state["revision"] = 1
        owner = default
        races = {}
        for timing, action in product(("before", "after"), ("publish", "revoke", "replace_attempt")):
            change = {"revision": 2, "content_hash": "updated"}
            if action == "revoke":
                change["access_epoch"] = "new-epoch"
            if action == "replace_attempt":
                change.update(attempt_id="new-attempt", access_epoch="new-epoch")
            actual = {**state, **change} if timing == "before" else state.copy()
            after = change if timing == "after" else {}
            calls.clear()
            code, receipt = run_cli("present")
            races[f"{timing}/{action}"] = dict(exit=code, live_revision=actual["revision"],
                                               observed_revision=receipt["observed_revision"],
                                               checks=receipt["checks"], errors=receipt["errors"], calls=dict(calls))
        return {"components": groups, "identity": {**counts, "single_field_examples": witnesses},
                "writer_revision_guard": dict(writer), "interleavings": races}


def main():
    if not __debug__:
        raise SystemExit("Run with assertions enabled.")
    root = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[2]).resolve(strict=True)
    sys.path.insert(0, str(root))

    def guard(name, _):
        if name.startswith(("socket.", "subprocess.")) or name in ("os.system", "os.exec", "os.posix_spawn"):
            raise RuntimeError("Offline proof only")

    sys.addaudithook(guard)
    model = prove_protocol()
    with tempfile.TemporaryDirectory() as temp:
        old = Path.cwd()
        old_mask = os.umask(0o077)
        try:
            os.chdir(temp)
            with patch.dict(os.environ, HOME=temp, TMPDIR=temp, STUDY_DISPLAY_HOME=temp, CODEX_HOME=temp):
                observations = measure(root)
        finally:
            os.umask(old_mask)
            os.chdir(old)
    print(json.dumps({"solver": z.get_version_string(), "strict_model": model, "consumer": observations},
                     indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
