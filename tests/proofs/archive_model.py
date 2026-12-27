"""Independent single-package process model. No runtime imports, files or cleanup.
Inputs 0..5 are view, retain, finish, crash, local addition, archived addition.
Stages 0..6: committed / copied / sealed / intent / pointer / absent / documented.
Cells are file identities. Bit zero is an immutable tracked core. Bits one and two
are possible sidecars. 'ever' records the union of all accepted local file identities.
This is the proposed safety contract, not a model checked extraction of Python.
"""

import json
import sys
from typing import NamedTuple
from z3 import (
    And,
    BitVec,
    BitVecVal,
    Bool,
    BoolVal,
    If,
    Implies,
    Int,
    IntVal,
    Not,
    Or,
    Solver,
    get_version_string,
    sat,
    unsat,
)


def no_actions(event, args):
    if event.startswith(("socket.", "subprocess.")) or event in (
        "os.remove",
        "os.rename",
        "os.rmdir",
        "os.mkdir",
        "os.system",
    ):
        raise AssertionError(event)
    if event == "open" and args[1] and any(c in args[1] for c in "awx+"):
        raise AssertionError("write forbidden")


VIEW, RETAIN, FINISH, FAIL, ADD_LOCAL, ADD_ARCHIVE = range(6)
NAMES = ("view", "retain", "finish", "crash", "new-local", "new-archived")


def mask(value):
    return BitVecVal(value, 3)


class State(NamedTuple):
    phase: object
    local: object
    archive: object
    receipt: object
    ever: object


class Command(NamedTuple):
    mode: object
    selected: object
    eligible: object
    evidence: object
    bit: object


def new_state(i):
    return State(
        Int("phase" + str(i)), *(BitVec(n + str(i), 3) for n in ("local", "archive", "receipt", "ever"))
    )


def new_command(i):
    return Command(
        Int("mode" + str(i)),
        Bool("scope" + str(i)),
        Bool("eligible" + str(i)),
        Bool("evidence" + str(i)),
        BitVec("sidecar" + str(i), 3),
    )


def domain(c):
    return And(c.mode >= VIEW, c.mode <= ADD_ARCHIVE, Or(c.bit == mask(2), c.bit == mask(4)))


def eq(a, b):
    return And(*(x == y for x, y in zip(a, b)))


def start():
    return State(IntVal(0), mask(1), mask(0), mask(0), mask(1))


def invariant(s):
    p, L, A, F, H = s
    return And(
        0 <= p,
        p <= 6,
        (H & mask(1)) != 0,
        If(p < 5, L == H, L == 0),
        If(p == 0, A == 0, (A & mask(1)) != 0),
        If(p < 2, F == 0, (F & mask(1)) != 0),
        Implies(And(p >= 2, p < 5), And((F & L) == F, (F & A) == F)),
        Implies(p >= 5, And(A == F, H == A)),
    )


def step(s, c, variant="safe"):
    p, L, A, F, H = s
    op, same, completed, ok, bit = c
    permit = And(completed, ok, same if variant != "other-package" else True)
    forward = And(permit, p < 6, Or(op == FINISH, And(op == RETAIN, p < 2)))
    verified = And(L == A, A == F)
    if variant == "manifest-only":
        verified = BoolVal(True)
    if variant == "peers-only":
        verified = L == A
    allowed = And(forward, Implies(p == 1, L == A), Implies(p == 4, verified))
    if variant == "missing-receipt-stall":
        allowed = And(allowed, p != 5)
    add_l = And(op == ADD_LOCAL, p < 5)
    add_a = And(op == ADD_ARCHIVE, p >= 1, p < 5)
    retire = And(allowed, p == 4)
    q = If(allowed, p + 1, p)
    if variant == "skip-intent-pointer":
        direct = And(allowed, p == 2)
        q = If(direct, 5, q)
        retire = Or(retire, direct)
    return State(
        q,
        If(retire, mask(0), If(add_l, L | bit, L)),
        If(And(allowed, p == 0), L, If(add_a, A | bit, A)),
        If(And(allowed, p == 1), A, F),
        If(add_l, H | bit, H),
    )


def properties(s, c, t):
    internal = c.mode <= FAIL
    changed = Not(eq(s, t))
    vanished = And(s.local != 0, t.local == 0)
    return {
        "authorization": Implies(
            And(internal, changed),
            And(
                c.selected, c.eligible, c.evidence, Or(c.mode == FINISH, And(c.mode == RETAIN, s.phase < 2))
            ),
        ),
        "lossless": (t.ever & (t.local | t.archive)) == t.ever,
        "prior_receipts": Implies(
            vanished, And(s.phase == 4, c.mode == FINISH, s.archive == s.receipt, s.local == s.receipt)
        ),
        "retained_and_readonly": Implies(
            Or(c.mode == VIEW, c.mode == FAIL, c.mode == RETAIN), s.local == t.local
        ),
        "monotonic": And(
            t.phase >= s.phase, t.phase <= s.phase + 1, Implies(s.phase >= 2, t.receipt == s.receipt)
        ),
    }


def require_unsat(name, *query):
    solver = Solver()
    solver.add(*query)
    answer = solver.check()
    if answer != unsat:
        raise AssertionError((name, str(answer), str(solver.model()) if answer == sat else "unknown"))
    return str(answer)


def stable(s):
    return Or(
        s.phase == 0,
        And(s.phase == 1, s.local == s.archive),
        And(s.phase >= 2, s.phase < 5, s.local == s.archive, s.archive == s.receipt),
        s.phase >= 5,
    )


def progress(s):
    # A crash discards transient work. A fresh correctly scoped command starts
    # from each durable prefix. Repeating successful steps must converge.
    crash = Command(IntVal(FAIL), False, False, False, mask(2))
    complete = Command(IntVal(FINISH), True, True, True, mask(2))
    whole = step(s, crash)
    for _ in range(6):
        whole = step(whole, complete)
    return And(
        whole.phase == 6, whole.archive == s.ever, whole.local == 0, eq(whole, step(whole, complete))
    )


def shortest(variant, condition, bound):
    slv = Solver()
    states = [new_state(200 + i) for i in range(bound + 1)]
    commands = [new_command(200 + i) for i in range(bound)]
    slv.add(eq(states[0], start()))
    for i, c in enumerate(commands):
        s, t = states[i : i + 2]
        slv.add(domain(c), eq(t, step(s, c, variant)))
        slv.push()
        slv.add(Not(properties(s, c, t)[condition]))
        result = slv.check()
        if result == sat:
            m = slv.model()

            def val(x, m=m):
                return str(m.eval(x, model_completion=True))

            def row(state):
                return {field: int(val(x)) for field, x in zip(State._fields, state)}

            return dict(
                violates=condition,
                min_steps=i + 1,
                shorter_prefixes_unsat=i,
                steps=[
                    dict(
                        op=NAMES[int(val(a.mode))],
                        selected=val(a.selected),
                        eligible=val(a.eligible),
                        evidence=val(a.evidence),
                        bit=int(val(a.bit)),
                        after=row(states[j + 1]),
                    )
                    for j, a in enumerate(commands[: i + 1])
                ],
            )
        if result != unsat:
            raise AssertionError(result)
        slv.pop()
    raise AssertionError(variant)


def main():
    if not __debug__:
        raise SystemExit("Assertions must be enabled")
    sys.addaudithook(no_actions)
    s, c = new_state(0), new_command(0)
    t = step(s, c)
    proofs = {
        "initial": require_unsat("initial", Not(invariant(start()))),
        "inductive": require_unsat("inductive", invariant(s), domain(c), Not(invariant(t))),
        "retry_converges": require_unsat("retry", invariant(s), stable(s), Not(progress(s))),
    }
    for name, condition in properties(s, c, t).items():
        proofs[name] = require_unsat(name, invariant(s), domain(c), Not(condition))
    coverage = []
    trace = start()
    complete = Command(IntVal(FINISH), True, True, True, mask(2))
    for p in range(7):
        solver = Solver()
        solver.add(invariant(trace), trace.phase == p)
        if solver.check() != sat:
            raise AssertionError("unreachable valid prefix")
        coverage.append(p)
        trace = step(trace, complete)
    mutants = {
        v: shortest(v, k, 8)
        for v, k in (
            ("manifest-only", "lossless"),
            ("peers-only", "prior_receipts"),
            ("other-package", "authorization"),
            ("skip-intent-pointer", "prior_receipts"),
        )
    }
    after = step(start(), complete)
    for _ in range(4):
        after = step(after, complete)
    stalled = after
    for _ in range(6):
        stalled = step(stalled, complete, "missing-receipt-stall")
    solver = Solver()
    solver.add(after.phase == 5, stalled.phase == 5)
    assert solver.check() == sat
    mutants["missing-receipt-stall"] = dict(
        violates="retry_converges", prefix=5, successful_requests=6, final_phase=5
    )
    print(
        json.dumps(
            dict(
                z3=get_version_string(),
                negated_goals=proofs,
                nonempty_reachable_phases=coverage,
                mutation_witnesses=mutants,
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
