"""Run the public test suites in fresh processes. Usage: python3 -B tests/run_public.py --workers 2"""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SUITES = {
    "pipeline": "tests/english_pipeline",
    "intake": "codex-skill-sources/kaoyan-english-daily-intake-curation/tests",
    "reader": "codex-skill-sources/kaoyan-english-intensive-reading/tests",
}
BRIDGE_SKIP = (
    "test_web_prescreen.EnglishPrescreenTests.test_shared_core_roundtrip_uses_bound_evidence_and_cache_without_writes",
    "optional external Study-Pro-Bridge evidence prescreener is not configured",
)


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def shares_fixture(case):
    module = sys.modules[type(case).__module__]
    return (any(hasattr(module, hook) for hook in ("setUpModule", "tearDownModule"))
            or any(hook in vars(cls) for cls in type(case).__mro__ if cls is not unittest.TestCase
                   for hook in ("setUpClass", "tearDownClass")))


def partition(tests, count):
    # Approximate tenths of a second from a serial run. Weights never select tests.
    writing = "test_writing_session_memory"
    weights = {writing: 133, "test_web_review": 46, "test_direct_packages": 26, "test_backlog_gate": 26}
    groups = {}
    for test in tests:
        key = type(test).__module__
        if (count == 4 and key == writing and test.id().endswith(".test_writer_recovery_and_independent_new_reader")
                and not shares_fixture(test)):
            key = test.id()
            weights[key], weights[writing] = 72, 61
        groups[test.id()] = key
    loads = [0] * count
    owners = {}
    for key in sorted(set(groups.values()), key=lambda k: (-weights.get(k, 5), k)):
        index = loads.index(min(loads))
        owners[key] = index
        loads[index] += weights.get(key, 5)
    shards = [[] for _ in loads]
    for test in tests:
        shards[owners[groups[test.id()]]].append(test)
    return shards


def verify_coverage(reports):
    if not reports:
        raise ValueError("Missing test suite")
    expected = reports[0]["discovered"]
    executed = [test for report in reports for test in report["executed"]]
    if not expected or len(expected) != len(set(expected)) or any(
            r["discovered"] != expected or not r["executed"] for r in reports):
        raise ValueError("Empty shard, duplicate test IDs or inconsistent discovery")
    if sorted(executed) != sorted(expected):
        raise ValueError("Executed test IDs differ from discovery")


def run_shard(name, index, count, receipt):
    sys.path.insert(0, str(ROOT))
    loader = unittest.TestLoader()
    suite = loader.discover(SUITES[name])
    if loader.errors:
        raise RuntimeError("\n".join(loader.errors))
    tests = list(cases(suite))
    selected = partition(tests, count)[index]
    executed = []

    class Result(unittest.TextTestResult):
        def startTest(self, test):
            executed.append(test.id())
            super().startTest(test)

    result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(
        suite if count == 1 else unittest.TestSuite(selected))
    if not result.wasSuccessful() or not executed or executed != [t.id() for t in selected]:
        raise SystemExit(f"{name} failed, was empty or ran unexpected tests")
    for test, reason in result.skipped:
        if name != "pipeline" or (test.id(), reason) != BRIDGE_SKIP:
            raise SystemExit(f"Unexpected skip: {test.id()} ({reason})")
    receipt.write_text(json.dumps({"discovered": [t.id() for t in tests], "executed": executed}))


def launch(job):
    name, command = job
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        env = dict(PATH=os.environ["PATH"], HOME=str(home), TMPDIR=str(home), TMP=str(home), TEMP=str(home),
                   PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", CODEX_HOME=str(home / "codex"),
                   STUDY_STORAGE_MAP_ROOT=str(home / "map"),
                   STUDY_BRIDGE_ROOT=os.environ.get("STUDY_BRIDGE_ROOT", str(home / "bridge")))
        report = home / "result.json"
        if name in SUITES:
            command = [sys.executable, "-B", __file__, "_shard", name, *command, str(report)]
        proc = subprocess.run(command, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        print(f"--- {name} ---\n{proc.stdout}", flush=True)
        proc.check_returncode()
        return name, json.loads(report.read_text()) if name in SUITES else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, choices=(1, 2, 4), default=2)
    workers = parser.parse_args().workers
    jobs = []
    for name in SUITES:
        count = workers if name == "pipeline" else 1
        jobs.extend((name, [str(i), str(count)]) for i in range(count))
    jobs.append(("instructions", [sys.executable, "-B", "scripts/verify_gpt56_prompt_stack.py"]))
    scripts = sorted((ROOT / "tests").glob("*.test.mjs"))
    if scripts:
        jobs.append(("node", ["node", "--test", *scripts]))
    reports = defaultdict(list)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = [pool.submit(launch, job) for job in jobs]
        for future in pending:
            name, report = future.result()
            if report is not None:
                reports[name].append(report)
    for name in SUITES:
        verify_coverage(reports[name])
        print(f"{name}: verified {len(reports[name][0]['discovered'])} test IDs")


if __name__ == "__main__":
    if sys.argv[1:2] == ["_shard"]:
        run_shard(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), Path(sys.argv[5]))
    else:
        main()
