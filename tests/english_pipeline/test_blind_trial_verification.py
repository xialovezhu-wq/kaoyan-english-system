"""Tampered trials and post-hoc selection must not produce a retention recommendation."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from scripts.verify_agent_trials import decision, tally, verify


def rows(*points):
    return [dict(rep=i + 1, score=x, gates=[]) for i, x in enumerate(points)]


class TrialVerification(TestCase):
    def test_critical_failures_override_a_two_point_gain_even_when_no_arm_qualifies(self):
        arms = {"A": rows(15, 15, 13), "B": rows(14, 13, 13), "C": rows(14, 11, 13)}
        self.assertEqual(decision(arms)["qualified"], "A")
        for name in "ABC":
            arms[name][1]["gates"].append("scope")
        self.assertIsNone(decision(arms)["qualified"])

    def test_order_independent_pairing_and_median_against_both_smaller_arms(self):
        arms = {"A": rows(19, 18, 19), "B": rows(20, 20, 19), "C": rows(20, 20, 18)}
        self.assertEqual(decision(arms)["qualified"], "C")
        arms["C"] = rows(17, 17, 19)
        arms["B"].reverse()
        self.assertEqual(decision(arms)["qualified"], "B")
        arms["B"] = rows(14, 17, 17)
        self.assertEqual(decision(arms)["qualified"], "A")
        arms["A"] = rows(19, 12, 19)
        self.assertEqual(decision(arms)["qualified"], "C")
        arms["A"][2]["rep"] = 2
        with self.assertRaises(ValueError):
            decision(arms)

    def test_probe_scores_are_derived_from_cases_and_json_types(self):
        groups = {f"t{i:02d}": dict(passed=True, count=2, fail=[]) for i in range(16)}
        spec = dict(groups={k: 2 for k in groups}, mandatory=["t01"])
        score = dict(tests=dict(groups=groups, total=16, critical_failures=[], status="ok"),
                     model=dict(bits=[1] * 4), total=20)
        self.assertEqual(tally(score, spec), (20, []))
        for mutate in (
            lambda x: x["tests"]["groups"]["t01"].update(fail=[[1, "wrong"]]),
            lambda x: x["tests"]["groups"]["t01"].update(count=1),
            lambda x: x["tests"]["groups"]["t01"].update(passed=False, fail=[[1, "wrong"]]),
            lambda x: x["model"]["bits"].__setitem__(0, True),
            lambda x: x.update(total=19),
        ):
            altered = deepcopy(score)
            mutate(altered)
            with self.assertRaises(ValueError):
                tally(altered, spec)

    def test_boolean_numbers_duplicate_indices_and_malformed_failures_are_rejected(self):
        groups = {f"t{i:02d}": dict(passed=True, count=1, fail=[]) for i in range(16)}
        spec = dict(groups={k: 1 for k in groups}, mandatory=["t01"])
        score = dict(tests=dict(groups=groups, total=16, critical_failures=[], status="ok"),
                     model=dict(bits=[1] * 4), total=20)
        for group in ({"count": True}, {"count": 1.0}, {"fail": None}, {"fail": {}}, {"passed": 1}):
            with self.subTest(group=group), self.assertRaises(ValueError):
                changed = deepcopy(score)
                changed["tests"]["groups"]["t01"].update(group)
                tally(changed, spec)
        for key in ("tests", "total"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                changed = deepcopy(score)
                target = changed["tests"] if key == "tests" else changed
                target["total"] = float(target["total"])
                tally(changed, spec)
        score.update(total=19)
        score["tests"].update(total=15, critical_failures=["t01"])
        groups["t01"].update(passed=False, fail=[[1, "wrong"]])
        self.assertEqual(tally(score, spec), (19, ["t01"]))
        for fail in ([[True, "wrong"]], [[0, "wrong"]], [[2, "wrong"]], [[1, "wrong"]] * 2,
                     [[1, ""]], [[1, "pass"]], [[1, None]], [1], [[1]], [[]]):
            with self.subTest(fail=fail), self.assertRaises(ValueError):
                groups["t01"]["fail"] = fail
                tally(score, spec)


def hash_bytes(data):
    return sha256(data).hexdigest()


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


class FrozenTrial(TestCase):
    """One complete task with nine paired products, eighteen sessions and no live dependencies."""
    SKILL = "skills/demo/SKILL.md"
    TOPIC = "topic.txt"
    START = "2026-01-01T01:00:00+00:00"
    SEAL = "2026-01-01T02:00:00+00:00"
    END = "2026-01-01T03:00:00+00:00"

    def put(self, name, obj):
        data = obj if isinstance(obj, bytes) else encode(obj)
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return {"bytes": len(data), "sha256": hash_bytes(data)}

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.anchors = {}
        self.trace = []
        self.extra = {}
        self.raw = b"---\nname: demo\n---\nExample\n"
        self.full = {self.SKILL: self.put("pre/base/" + self.SKILL, self.raw),
                     self.TOPIC: self.put("pre/base/" + self.TOPIC, b"Subject\n")}
        scoped = {"A": self.full, "B": {self.TOPIC: self.full[self.TOPIC]}, "C": {}}
        groups = {f"t{i:02d}": 2 for i in range(16)}
        schedule, rows, products, scores = [], [], {}, {}
        totals = {"A": 20, "B": 18, "C": 15}
        commits = {"T" + arm: hash_bytes(arm.encode())[:40] for arm in "ABC"}
        for arm in "ABC":
            for rep in (1, 2, 3):
                trial = "T" + arm + str(rep)
                job = dict(task="T", rep=rep, arm=arm, worker="w" + trial, blind="b" + trial)
                schedule.append(job)
                worker = self.session(trial, "worker", job["worker"], commits["T" + arm], scoped[arm])
                self.session(trial, "judge", job["blind"], "0" * 40, {})
                token = job["blind"] + ".json"
                products[token] = self.put("experiment/anonymous/" + token, {
                    "task": "T", "patch": "anonymous diff", "build": {"compiled": True}})
                probes = {k: dict(count=2, passed=True, fail=[]) for k in groups}
                failed = []
                if arm == "C":
                    failed = ["t01"]
                    probes["t01"].update(passed=False, fail=[[2, "wrong"]])
                auto = 16 - len(failed)
                judge = totals[arm] - auto
                grade = dict(task="T", tests=dict(groups=probes, status="ok", critical_failures=failed, total=auto),
                             model=dict(bits=[1] * judge + [0] * (4-judge)), total=totals[arm])
                scores[token] = self.put("experiment/scores/" + token, grade)
                rows.append(dict(**job, total=totals[arm], automatic=auto, judge=judge, gates=failed, failed=failed,
                                 shown=worker["menu_seen"], opened_docs=worker["opened"], calls=worker["calls"],
                                 seconds=1.5, usage={}))
        tasks = {"T": dict(request="Synthetic task", groups=groups, mandatory=["t01"])}
        plan = dict(tasks=tasks, created=self.START, replications=3, schedule=schedule[::-1],
                    models=dict(worker="worker", judge="judge"))
        frozen = {"base/" + k: v for k, v in self.full.items()}
        frozen["protocol.json"] = self.put("pre/protocol.json", plan)
        frozen["inputs.json"] = self.put("pre/inputs.json", dict(full=self.full, domain={"T": scoped["B"]}, common={}))
        frozen["probes.py"] = self.put("pre/probes.py", b'raise RuntimeError("must never run")\n')
        for name, member, data in (("freeze", "pre/frozen.json", frozen), ("products", "experiment/sealed-diffs.json", products),
                                   ("seal", "experiment/sealed-scores.json", dict(files=scores, stamp=self.SEAL))):
            self.anchors[name] = self.extra[member] = self.put(member, data)["sha256"]
        stats = {}
        for arm, smaller in (("C", ""), ("B", "C"), ("A", "CB")):
            score = totals[arm]
            stats[arm] = dict(scores=[score]*3, median=score, critical_ok=arm != "C", eligible=arm != "C",
                              recurring=["t01"] if arm == "C" else [],
                              comparison=[dict(against=k, gain=score-totals[k], wins=3) for k in smaller])
        table = {"T": dict(qualified="A", statistics=stats, eligible_for_judgment_review=[self.SKILL])}
        report = dict(registered=self.START, sealed=self.SEAL, revealed=self.END, session_count=18,
                      commits=commits, rows=rows, table=table)
        a, b = ["TA1", "TA2", "TA3"], ["TB1", "TB2", "TB3"]
        exposure = {self.SKILL: dict(bytes=len(self.raw), trials=a, menu=a, opened=a, listed=[], visible=a, partial=[]),
                    self.TOPIC: dict(bytes=8, trials=a+b, menu=[], opened=[], listed=b, visible=[], partial=[])}
        for member, obj in (("experiment/reveal.json", report), ("results/exposure.json", exposure),
                            ("results/traces-redacted.json", self.trace)):
            self.extra[member] = self.put(member, obj)["sha256"]
        self.pin = hash_bytes(encode(self.extra))

    def session(self, trial, role, identifier, commit, index):
        folder = f"experiment/{role}s/{identifier}/"
        self.extra[folder + "accepted.json"] = self.put(folder + "accepted.json", dict(dir="run1"))["sha256"]
        folder += "run1/"
        catalog, records, accessed, opened, listed = {}, [], [], [], []
        if self.SKILL in index:
            catalog[self.SKILL] = "name: demo\nfile: " + self.SKILL
            opened.append(self.SKILL)
            response = hash_bytes((self.SKILL + " lines 1-4/4 end\n").encode() + self.raw)
            records.append(dict(op="read", args={"path": self.SKILL}, path=self.SKILL, start=1, end=4, total=4,
                                source_hash=hash_bytes(self.raw), body_bytes=len(self.raw), response_hash=response))
            accessed.append(dict(path=self.SKILL, start=1, end=4, length=len(self.raw), response_hash=response))
        elif self.TOPIC in index:
            listed.append(self.TOPIC)
            records.append(dict(op="list", args={}, listed=listed, response_hash=hash_bytes(b"topic.txt 8")))
        elif role == "worker":
            records.append(dict(op="denied", name="read_file", args={"path": self.TOPIC}, reason="unavailable",
                                response_hash=hash_bytes(b"request rejected: unavailable")))
        task_hash = hash_bytes(b"Synthetic task" if role == "worker" else b"Synthetic verdict")
        dev_hash = hash_bytes(role.encode())
        view = dict(catalog=catalog, task_hash=task_hash, dev_hash=dev_hash)
        audit = dict(valid=True, receipt_match=True, issues=[], unexpected_docs=[], dev_matched=True, prompt_matched=1,
                     role=role, models=[role], identity=identifier, before=commit, after=commit, calls=len(records),
                     failed_calls=0, native_call_count=0, opened=opened, listed_only=listed, menu_seen=list(catalog),
                     accessed=accessed, usage={}, elapsed=1.5)
        for name, value in (("exposure.json", view), ("index.json", index), ("audit.json", audit)):
            self.extra[folder + name] = self.put(folder + name, value)["sha256"]
        path = folder + "access.jsonl"
        self.extra[path] = self.put(path, b"".join(encode(dict(r, t_ns=1))+b"\n" for r in records))["sha256"] if records else None
        redacted = [{k: v for k, v in r.items() if k != "listed"} for r in records]
        if opened:
            redacted[0]["shown_as_whole"] = True
        self.trace.append(dict(id=trial, role=role, model=role, task_sha256=task_hash, dev_sha256=dev_hash,
                               identity_sha256=hash_bytes(identifier.encode()), pristine=True, receipt_match=True,
                               called=len(records), tool_events=len(records), usage={}, seconds=1.5, opened=opened,
                               listed_only=listed, menu=list(catalog), unexpected_files=[], result_records=redacted))
        return audit

    def test_recompute_and_cli_with_an_independently_derived_hash(self):
        result = verify(self.root, **self.anchors)
        self.assertEqual(result["sessions"], 18)
        self.assertEqual(result["results"], {"T": {"qualified": "A", "medians": dict(A=20, B=18, C=15)}})
        self.assertEqual(result["evidence_hash"], self.pin)
        self.assertFalse(result["evidence_hash_verified"])
        script = Path(__file__).resolve().parents[2] / "scripts/verify_agent_trials.py"
        command = [sys.executable, "-I", "-B", str(script), str(self.root), "--evidence-hash", self.pin]
        for key, value in self.anchors.items():
            command.extend(["--" + key, value])
        result = subprocess.run(command, check=True, capture_output=True, text=True)
        self.assertTrue(json.loads(result.stdout)["evidence_hash_verified"])
        with self.assertRaisesRegex(ValueError, "aggregate evidence hash mismatch"):
            verify(self.root, **self.anchors, evidence_hash="0" * 64)

    def test_anchors_include_preregistered_code_products_and_scores(self):
        for name in ("pre/probes.py", "pre/base/topic.txt", "experiment/anonymous/bTA1.json",
                     "experiment/scores/bTA1.json", "experiment/sealed-scores.json", "pre/frozen.json"):
            path = self.root / name
            original = path.read_bytes()
            path.write_bytes(original + b" ")
            with self.subTest(name=name), self.assertRaises(ValueError):
                verify(self.root, **self.anchors)
            path.write_bytes(original)

    def test_aggregate_pins_all_receipts_including_the_absence_of_judge_calls(self):
        worker = "experiment/workers/wTA1/"
        names = [worker + "accepted.json", "results/exposure.json", "results/traces-redacted.json", "experiment/reveal.json"]
        names.extend(worker + "run1/" + k for k in ("index.json", "audit.json", "access.jsonl", "exposure.json"))
        for name in names:
            path = self.root / name
            original = path.read_bytes()
            path.write_bytes(original + b" ")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "aggregate evidence hash mismatch"):
                verify(self.root, **self.anchors, evidence_hash=self.pin)
            path.write_bytes(original)
        self.put("experiment/judges/bTA1/run1/access.jsonl", b"")
        with self.assertRaisesRegex(ValueError, "aggregate evidence hash mismatch"):
            verify(self.root, **self.anchors, evidence_hash=self.pin)

    def test_recompute_rejects_inconsistent_rows_thresholds_wins_and_trace_claims_even_without_pin(self):
        a = ("table", "T", "statistics", "A")
        changes = [
            ("experiment/reveal.json", (*a, "comparison", 0, "wins"), 1),
            ("experiment/reveal.json", (*a, "comparison", 1, "gain"), 3),
            ("experiment/reveal.json", (*a, "scores", 0), 19),
            ("experiment/reveal.json", (*a, "eligible"), 1),
            ("experiment/reveal.json", ("table", "T", "statistics", "C", "critical_ok"), True),
            ("experiment/reveal.json", ("table", "T", "eligible_for_judgment_review"), []),
            ("experiment/reveal.json", ("rows", 0, "judge"), 3),
            ("results/exposure.json", (self.TOPIC, "trials"), []),
            ("results/traces-redacted.json", (0, "identity_sha256"), "0"*64),
            ("experiment/workers/wTA1/run1/audit.json", ("opened",), []),
            ("experiment/workers/wTA1/run1/index.json", (self.TOPIC, "bytes"), 10),
            ("experiment/workers/wTA1/run1/exposure.json", ("catalog",), {}),
            ("experiment/workers/wTA1/run1/access.jsonl", ("end",), 1),
        ]
        for name, keys, replacement in changes:
            path = self.root / name
            original = path.read_bytes()
            obj = target = json.loads(original)
            for key in keys[:-1]:
                target = target[key]
            target[keys[-1]] = replacement
            self.put(name, obj)
            with self.subTest(name=name, keys=keys), self.assertRaises(ValueError):
                verify(self.root, **self.anchors)
            path.write_bytes(original)
