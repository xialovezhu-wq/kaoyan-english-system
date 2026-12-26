#!/usr/bin/env python3
"""Verify frozen trials and recompute the reveal without executing any evidence.

The three original anchors authenticate the preregistration, score and product
manifests. The optional evidence hash pins the accepted-run receipts, redacted
observations and reveal to those anchors. Keep that hash separately after review.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
from statistics import median


def check(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return sha256(data).hexdigest()


def canonical(value):
    # JSON distinguishes true from 1 and integer scores from floats.
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def unique(pairs):
    result = dict(pairs)
    check(len(result) == len(pairs), "duplicate JSON field")
    return result


def parse(data):
    value = json.loads(data, object_pairs_hook=unique)
    canonical(value)  # Reject non-finite measurements even in auxiliary fields.
    return value


class Evidence:
    def __init__(self, root):
        self.root = root.resolve(strict=True)
        self.receipts = {}

    def raw(self, name, *, optional=False):
        rel = Path(name)
        check(not rel.is_absolute() and ".." not in rel.parts and rel.as_posix() == name, "invalid evidence path")
        path = self.root / rel
        check(path.resolve() == path and not path.is_symlink(), "indirect evidence path")
        if optional and not path.exists():
            self.receipts[name] = None
            return b""
        check(path.is_file(), "missing evidence: " + name)
        return path.read_bytes()

    def read(self, name, anchor=None):
        data = self.raw(name)
        self.receipts[name] = digest(data)
        check(anchor is None or self.receipts[name] == anchor, "manifest hash mismatch: " + name)
        return parse(data)

    def manifest(self, directory, manifest, *, exclude=()):
        folder = self.root / directory
        check(folder.resolve() == folder and folder.is_dir(), "indirect evidence directory")
        actual = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_symlink() or not p.is_dir()}
        check(set(manifest) == actual - set(exclude), "file set differs: " + directory)
        verified = {}
        for name, receipt in manifest.items():
            data = self.raw(directory + "/" + name)
            check(canonical(receipt) == canonical({"bytes": len(data), "sha256": digest(data)}),
                  "evidence changed: " + name)
            verified[name] = data
        return verified

    def access(self, folder):
        name = folder + "access.jsonl"
        data = self.raw(name, optional=True)
        self.receipts.setdefault(name, digest(data))
        return [parse(line) for line in data.splitlines() if line.strip()]


def statistics(arms):
    check(set(arms) == set("ABC") and all(len(v) == 3 for v in arms.values()), "expected three paired trials per arm")
    stats = {}
    for group, smaller in (("C", ""), ("B", "C"), ("A", "CB")):
        series = sorted(arms[group], key=lambda x: x["rep"])
        check(all(type(r["rep"]) is int for r in series) and [r["rep"] for r in series] == [1, 2, 3],
              "missing or repeated replicate")
        scores = [r["score"] for r in series]
        check(all(type(s) is int and 0 <= s <= 20 for s in scores), "invalid score")
        critical = all(not r["gates"] for r in series)
        comparisons = [
            dict(against=k, gain=median(scores) - stats[k]["median"],
                 wins=sum(a > b for a, b in zip(scores, stats[k]["scores"], strict=True)))
            for k in smaller
        ]
        failures = Counter(k for r in series for k in r.get("failed", ()))
        stats[group] = dict(scores=scores, median=median(scores), comparison=comparisons, critical_ok=critical,
                            eligible=critical and all(x["gain"] >= 2 and x["wins"] >= 2 for x in comparisons),
                            recurring=[k for k, n in failures.items() if n >= 2])
    return stats


def decision(arms):
    stats = statistics(arms)
    return {"medians": {k: x["median"] for k, x in stats.items()},
            "qualified": next((k for k in "ABC" if stats[k]["eligible"]), None)}


def tally(score, contract):
    tests = score["tests"]
    groups = tests["groups"]
    check(groups.keys() == contract["groups"].keys() and len(groups) == 16, "probe groups differ")
    check(tests["status"] in ("ok", "build_failed", "runtime-abort", "timeout"), "unknown probe status")
    check(set(contract["mandatory"]) <= {k[:3] for k in groups}, "unknown mandatory probe")
    for name, expected in contract["groups"].items():
        value = groups[name]
        check(type(expected) is int and expected > 0 and type(value["count"]) is int and value["count"] == expected
              and type(value["passed"]) is bool, "invalid probe result")
        failures = value["fail"]
        check(isinstance(failures, list), "invalid failure list")
        previous = 0
        for entry in failures:
            check(isinstance(entry, list) and len(entry) == 2 and type(entry[0]) is int
                  and previous < entry[0] <= expected and isinstance(entry[1], str) and entry[1].strip()
                  and entry[1] != "pass", "invalid failure index or reason")
            previous = entry[0]
        if tests["status"] == "ok":
            check(value["passed"] == (not failures), "contradictory failures")
        else:
            check(not value["passed"] and not failures, "unrun probes contain results")
    automatic = sum(x["passed"] for x in groups.values())
    gates = sorted(k for k, v in groups.items() if not v["passed"] and k[:3] in contract["mandatory"])
    check(type(tests["total"]) is int and automatic == tests["total"]
          and isinstance(tests["critical_failures"], list) and gates == sorted(tests["critical_failures"]),
          "derived probe totals differ")
    bits = score["model"]["bits"]
    check(isinstance(bits, list) and len(bits) == 4 and all(type(n) is int and n in (0, 1) for n in bits),
          "invalid verdict")
    check(tests["status"] != "build_failed" or not any(bits), "unbuilt submission earned points")
    check(type(score["total"]) is int and score["total"] == automatic + sum(bits), "incorrect total")
    return score["total"], gates


def replay_access(records, audit, redacted, index, source):
    """Rebuild the historical broker's replies from the frozen public inputs."""
    opened, listed = set(), set()
    accessed = iter(audit["accessed"])
    projected = redacted["result_records"]
    check(type(audit["calls"]) is int and audit["calls"] == len(records) == len(projected), "call count mismatch")
    for row, public in zip(records, projected, strict=True):
        op, args = row["op"], row["args"]
        reduced = {k: v for k, v in row.items() if k not in ("t_ns", "listed")}
        if op == "read":
            name = args["path"]
            start, count = args.get("start", 1), args.get("lines", 250)
            check(name in index and type(start) is int and start > 0 and type(count) is int and 1 <= count <= 250,
                  "read outside supplied files or range")
            lines = source[name].decode().splitlines(keepends=True)
            end = min(len(lines), start - 1 + count)
            while end > start and len("".join(lines[start-1:end]).encode()) > 18000:
                end -= 1
            body = "".join(lines[start-1:end])
            suffix = f" next={end + 1}" if end < len(lines) else " end"
            response = f"{name} lines {start}-{end}/{len(lines)}{suffix}\n{body}"
            expected = dict(path=name, start=start, end=end, total=len(lines), body_bytes=len(body.encode()),
                            source_hash=index[name]["sha256"])
            check(canonical({k: row[k] for k in expected}) == canonical(expected), "read receipt mismatch")
            if body:
                opened.add(name)
                observed = next(accessed, {})
                binding = dict(path=name, start=start, end=end, length=len(body.encode()), response_hash=row["response_hash"])
                check(canonical({k: observed.get(k) for k in binding}) == canonical(binding), "audit read mismatch")
            # The redacted visibility observation is separate from the raw audit's string match.
            check(type(public.get("shown_as_whole")) is bool, "missing visibility observation")
            reduced["shown_as_whole"] = public["shown_as_whole"]
        elif op == "list":
            prefix = args.get("prefix", "").strip("/")
            prefix = "" if prefix in ("", ".") else prefix + "/"
            entries = {}
            for name, meta in index.items():
                if name.startswith(prefix):
                    tail = name[len(prefix):]
                    if not args.get("recursive") and "/" in tail:
                        entries[prefix + tail.split("/")[0] + "/"] = "dir"
                    else:
                        entries[name] = meta["bytes"]
                        listed.add(name)
            check(row["listed"] == sorted(entries), "listed files differ")
            response = "\n".join(f"{k} {v}" for k, v in sorted(entries.items())) or "(no matches)"
        else:
            check(op == "denied" and row["name"] == "read_file" and row["reason"], "unknown access receipt")
            response = "request rejected: " + row["reason"]
        check(row["response_hash"] == digest(response.encode()), "broker response mismatch")
        check(canonical(public) == canonical(reduced), "redacted record mismatch")
    check(next(accessed, None) is None and audit["opened"] == sorted(opened)
          and audit["listed_only"] == sorted(listed - opened), "audit file set differs")
    return listed


def verify_session(evidence, job, role, plan, scope, index, source, redacted, sessions, exposure):
    key = job["worker" if role == "worker" else "blind"]
    check(re.fullmatch(r"[a-zA-Z0-9_-]+", key), "invalid trial identifier")
    prefix = f"experiment/{role}s/{key}/"
    attempt = evidence.read(prefix + "accepted.json")["dir"]
    check(re.fullmatch(r"run[123]", attempt), "invalid accepted attempt")
    folder = prefix + attempt + "/"
    audit = evidence.read(folder + "audit.json")
    view = evidence.read(folder + "exposure.json")
    check(canonical(evidence.read(folder + "index.json")) == canonical(index), "unregistered input files")
    check(audit["valid"] is True and audit["receipt_match"] is True and audit["issues"] == []
          and audit["unexpected_docs"] == [] and audit["dev_matched"] is True and audit["prompt_matched"] == 1,
          "unaudited exposure")
    check(audit["role"] == role and audit["models"] == [plan["models"][role]], "wrong model")
    identity = audit["identity"]
    check(isinstance(identity, str) and identity and identity not in sessions, "missing or reused conversation")
    sessions.add(identity)
    check(audit["before"] == audit["after"] and audit["before"], "working tree changed")
    catalog = {}
    if role == "worker":
        check(view["task_hash"] == digest(plan["tasks"][job["task"]]["request"].encode()), "worker request changed")
        for name in sorted(scope):
            if name.endswith("/SKILL.md"):
                header = re.match(r"\A---\n(.*?)\n---\n", source[name].decode().replace("\r\n", "\n"), re.S)
                check(header, "invalid skill catalog")
                catalog[name] = header.group(1) + "\nfile: " + name
    else:
        check(not any(audit[k] for k in ("calls", "failed_calls", "native_call_count")), "judge context leak")
    check(view["catalog"] == catalog and audit["menu_seen"] == list(catalog), "menu mismatch")
    trial = job["task"] + job["arm"] + str(job["rep"])
    public = redacted.pop((trial, role), None)
    check(public is not None, "missing redacted session")
    records = evidence.access(folder)
    facts = dict(id=trial, role=role, model=plan["models"][role], task_sha256=view["task_hash"],
                 dev_sha256=view["dev_hash"], identity_sha256=digest(identity.encode()), pristine=True,
                 receipt_match=True, called=audit["calls"], tool_events=len(records), usage=audit["usage"],
                 seconds=audit["elapsed"], opened=audit["opened"], listed_only=audit["listed_only"],
                 menu=audit["menu_seen"], unexpected_files=[])
    check(canonical({k: public.get(k) for k in facts}) == canonical(facts), "redacted session mismatch")
    listed = replay_access(records, audit, public, index, source)
    if role == "worker":
        seen = {True: set(), False: set()}
        for row in public["result_records"]:
            if row["op"] == "read" and row["body_bytes"]:
                seen[row["shown_as_whole"]].add(row["path"])
        for name in scope:
            for field, items in (("trials", scope), ("menu", catalog), ("listed", listed), ("opened", audit["opened"]),
                                 ("visible", seen[True]), ("partial", seen[False] - seen[True])):
                if name in items:
                    exposure[name][field].append(trial)
    return audit


def verify(root: Path, *, freeze: str, seal: str, products: str, evidence_hash: str | None = None):
    evidence = Evidence(root)
    locked = evidence.read("pre/frozen.json", freeze)
    scores = evidence.read("experiment/sealed-scores.json", seal)
    artifacts = evidence.read("experiment/sealed-diffs.json", products)
    frozen = evidence.manifest("pre", locked, exclude=("frozen.json",))
    graded = evidence.manifest("experiment/scores", scores["files"])
    patches = evidence.manifest("experiment/anonymous", artifacts)
    plan, files = parse(frozen["protocol.json"]), parse(frozen["inputs.json"])
    source = {k[5:]: v for k, v in frozen.items() if k.startswith("base/")}
    common, full, domain = files["common"], files["full"], files["domain"]
    check(common.keys().isdisjoint(full) and domain.keys() == plan["tasks"].keys()
          and canonical(common | full) == canonical({k: locked["base/" + k] for k in source}), "frozen inputs differ")
    for part in domain.values():
        check(part.keys() <= full.keys() and canonical(part) == canonical({k: full[k] for k in part}),
              "domain inputs changed")
    check(len(plan["tasks"]) in (1, 2) and type(plan["replications"]) is int and plan["replications"] == 3,
          "unexpected trial design")
    check(plan["models"]["worker"] != plan["models"]["judge"], "judge model must be independent")
    revealed = evidence.read("experiment/reveal.json")
    traces = evidence.read("results/traces-redacted.json")
    redacted = {(t["id"], t["role"]): t for t in traces}
    check(len(redacted) == len(traces), "duplicate redacted session")
    exposure = {name: dict(bytes=meta["bytes"], trials=[], menu=[], listed=[], opened=[], visible=[], partial=[])
                for name, meta in full.items()}
    rows, issued, sessions, commits, conditions = [], set(), set(), {}, {}
    for job in sorted(plan["schedule"], key=lambda x: (x["task"], x["arm"], x["rep"])):
        task, arm = job["task"], job["arm"]
        token = job["blind"] + ".json"
        check(task in plan["tasks"] and arm in ("A", "B", "C") and token not in issued, "invalid scheduled trial")
        issued.add(token)
        check(token in graded and token in patches, "missing sealed trial")
        product, score = parse(patches[token]), parse(graded[token])
        check(score["task"] == product["task"] == task, "mixed task")
        check({"branch", "worker", "arm"}.isdisjoint(product), "product carries trial labels")
        check(product["build"]["compiled"] is (score["tests"]["status"] != "build_failed"), "build status mismatch")
        points, gates = tally(score, plan["tasks"][task])
        scope = {"A": full, "B": domain[task], "C": {}}[arm]
        index = common | scope
        worker = verify_session(evidence, job, "worker", plan, scope, index, source, redacted, sessions, exposure)
        judge = verify_session(evidence, job, "judge", plan, {}, {}, source, redacted, sessions, exposure)
        check(all(a["before"] not in product["patch"] for a in (worker, judge)), "commit in product")
        commit = worker["before"]
        check(commit == commits.setdefault(task + arm, commit), "replicate drift")
        check(commit == conditions.setdefault(canonical(index), commit) and len(set(conditions.values())) == len(conditions),
              "different conditions share a commit or identical conditions drifted")
        rows.append(dict(**job, total=points, automatic=score["tests"]["total"], judge=sum(score["model"]["bits"]),
                         gates=gates, failed=[k for k, x in score["tests"]["groups"].items() if not x["passed"]],
                         shown=worker["menu_seen"], opened_docs=sorted(set(worker["opened"]) & full.keys()),
                         calls=worker["calls"], seconds=worker["elapsed"], usage=worker["usage"]))
    check(issued == set(graded) == set(patches) and not redacted, "missing or extra score or session")
    check(canonical(evidence.read("results/exposure.json")) == canonical(exposure), "exposure summary mismatch")
    table, result = {}, {}
    for task in plan["tasks"]:
        arms = {g: [dict(r, score=r["total"]) for r in rows if r["task"] == task and r["arm"] == g] for g in "ABC"}
        result[task] = decision(arms)
        best = result[task]["qualified"]
        opened = Counter(k for row in arms.get(best, ()) for k in row["opened_docs"])
        table[task] = dict(statistics=statistics(arms), qualified=best,
                           eligible_for_judgment_review=sorted(k for k, n in opened.items() if n >= 2))
    check(datetime.fromisoformat(plan["created"]) <= datetime.fromisoformat(scores["stamp"])
          <= datetime.fromisoformat(revealed["revealed"]), "invalid reveal chronology")
    report = dict(registered=plan["created"], sealed=scores["stamp"], revealed=revealed["revealed"],
                  session_count=len(sessions), commits=commits, rows=rows, table=table)
    check(canonical(report) == canonical(revealed), "reveal mismatch")
    aggregate = digest(canonical(evidence.receipts))
    check(evidence_hash is None or evidence_hash == aggregate, "aggregate evidence hash mismatch")
    return {"sessions": len(sessions), "results": result, "evidence_hash": aggregate,
            "evidence_hash_verified": evidence_hash is not None}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--freeze", required=True, help="SHA-256 of the preregistration manifest")
    parser.add_argument("--seal", required=True, help="SHA-256 of the blind score manifest")
    parser.add_argument("--products", required=True, help="SHA-256 of the blinded build and patch manifest")
    parser.add_argument("--evidence-hash", help="Independent SHA-256 of the accepted sessions, results and three anchors")
    args = parser.parse_args()
    try:
        print(json.dumps(verify(args.evidence, freeze=args.freeze, seal=args.seal, products=args.products,
                                evidence_hash=args.evidence_hash), sort_keys=True))
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
