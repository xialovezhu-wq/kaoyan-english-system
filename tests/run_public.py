"""Run the public test suites in fresh processes. Usage: python3 -B tests/run_public.py --workers 2"""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_DIRS = ("english_pipeline", "scripts", "tests", "schema", "examples", "codex-skill-sources", "assets")
SUITES = {
    "pipeline": "tests/english_pipeline",
    "intake": "codex-skill-sources/kaoyan-english-daily-intake-curation/tests",
    "reader": "codex-skill-sources/kaoyan-english-intensive-reading/tests",
}
BRIDGE_SKIP = (
    "test_web_prescreen.EnglishPrescreenTests.test_shared_core_roundtrip_uses_bound_evidence_and_cache_without_writes",
    "optional external Study-Pro-Bridge evidence prescreener is not configured",
)


def public_files(root):
    ignore = root / ".gitignore"
    if ignore.is_symlink() or not ignore.is_file():
        raise ValueError("Expected a regular public .gitignore policy")
    yield Path(".gitignore"), ignore.read_bytes()
    for name in PUBLIC_DIRS:
        folder = root / name
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError(f"Expected a public source directory: {name}")
        if name == "assets":
            # Only the versioned timeline belongs to the public renderer.
            if (folder / "english").is_symlink():
                raise ValueError("Linked public asset directory")
            paths = [folder / "english" / "tense_timeline.html"]
        else:
            paths = folder.rglob("*")
        for path in paths:
            if path.is_symlink():
                raise ValueError(f"Linked public input: {path}")
            relative = path.relative_to(root)
            if "__pycache__" in relative.parts or path.suffix in (".pyc", ".pyo") or path.is_dir():
                continue
            if not path.is_file():
                raise ValueError(f"Non-regular public input: {path}")
            yield relative, path.read_bytes()


@contextmanager
def checked_checkout(root):
    """Build a private, single-run cache without using caches from the source checkout."""
    import py_compile

    if Path(tempfile.gettempdir()).resolve().is_relative_to(root.resolve()):
        raise ValueError("The temporary directory must be outside the source checkout")
    inputs = dict(public_files(root))
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp).resolve()
        for name in PUBLIC_DIRS:
            (copy / name).mkdir()
        for relative, data in inputs.items():
            dest = copy / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            if relative.parts[0] == "english_pipeline" and dest.suffix == ".py":
                # An inherited PYTHONPYCACHEPREFIX must never redirect writes outside this copy.
                cache = dest.parent / "__pycache__" / f"{dest.stem}.{sys.implementation.cache_tag}.pyc"
                py_compile.compile(str(dest), cfile=str(cache), doraise=True, optimize=0,
                                   invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
        if dict(public_files(copy)) != inputs:
            raise ValueError("The test copy differs from the public inputs")
        yield copy
        if dict(public_files(copy)) != inputs or dict(public_files(root)) != inputs:
            raise ValueError("Public inputs changed while running tests")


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


def partition(tests, count, *, checked_cache=False, reader_startup=False):
    # Approximate tenths of a second from a serial run. Weights never select tests.
    writing = "test_writing_session_memory"
    weights = {writing: 133, "test_web_review": 46, "test_direct_packages": 26, "test_backlog_gate": 26}
    default, split = 5, (72, 61)
    loads = [0] * count
    if checked_cache and count == 4:
        # Faster fresh readers move the bottleneck to the package and history tests.
        weights = {writing: 40, "test_web_review": 28, "test_direct_packages": 13, "test_backlog_gate": 21,
                   "test_memory_history_batch": 9, "test_memory_preview": 5, "test_vocab_handoff": 5,
                   "test_memory_query": 5, "test_package_attachment_links": 4, "test_memory_lifecycle": 3}
        default, split = 1, (21, 19)
        if reader_startup:
            # The reader suite's 16 fresh interpreters must wait for a free worker.
            # Leave room for that queued job and spread the larger property modules.
            loads[-1] = 18
            weights.update({"test_properties_formal_receipts": 20, "test_properties_claims": 12,
                            "test_properties_source_aliases": 10})
    groups = {}
    for test in tests:
        key = type(test).__module__
        if (count == 4 and key == writing and test.id().endswith(".test_writer_recovery_and_independent_new_reader")
                and not shares_fixture(test)):
            key = test.id()
            weights[key], weights[writing] = split
        groups[test.id()] = key
    owners = {}
    for key in sorted(set(groups.values()), key=lambda k: (-weights.get(k, default), k)):
        # A reservation must never make a shard empty when enough groups exist.
        index = len(owners) if len(owners) < count else loads.index(min(loads))
        owners[key] = index
        loads[index] += weights.get(key, default)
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


def run_shard(name, index, count, receipt, *, checked_cache=False):
    sys.path.insert(0, str(ROOT))
    loader = unittest.TestLoader()
    suite = loader.discover(SUITES[name])
    if loader.errors:
        raise RuntimeError("\n".join(loader.errors))
    tests = list(cases(suite))
    reader_startup = (name == "pipeline" and checked_cache and count == 4
                      and (ROOT / SUITES["reader"] / "test_reader_environment.py").is_file())
    selected = partition(tests, count, checked_cache=checked_cache, reader_startup=reader_startup)[index]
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


def launch(job, root=ROOT):
    name, command = job
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        env = dict(PATH=os.environ["PATH"], HOME=str(home), TMPDIR=str(home), TMP=str(home), TEMP=str(home),
                   PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", CODEX_HOME=str(home / "codex"),
                   STUDY_STORAGE_MAP_ROOT=str(home / "map"),
                   STUDY_BRIDGE_ROOT=os.environ.get("STUDY_BRIDGE_ROOT", str(home / "bridge")))
        if name == "node" and os.environ.get("GITHUB_ACTIONS") == "true":
            # Enable the isolated Linux browser check without inheriting other host settings.
            env["GITHUB_ACTIONS"] = "true"
        report = home / "result.json"
        if name in SUITES:
            command = [sys.executable, "-B", str(root / "tests/run_public.py"), "_shard", name, *command, str(report)]
            if root != ROOT:
                command.append("--checked-cache")
        proc = subprocess.run(command, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        print(f"--- {name} ---\n{proc.stdout}", flush=True)
        proc.check_returncode()
        return name, json.loads(report.read_text()) if name in SUITES else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, choices=(1, 2, 4), default=2)
    parser.add_argument("--checked-cache", action="store_true",
                        help="Run from a disposable public source copy with checked-hash Python bytecode.")
    args = parser.parse_args()
    if args.checked_cache:
        with checked_checkout(ROOT) as copy:
            run_suites(args.workers, copy)
    else:
        run_suites(args.workers, ROOT)


def instruction_command():
    command = [sys.executable, "-B", "scripts/verify_gpt56_prompt_stack.py"]
    if (ROOT / ".git").exists() or os.environ.get("GITHUB_ACTIONS") == "true":
        command.append("--tracked")
    return command


def run_suites(workers, root):
    jobs = []
    for name in SUITES:
        count = workers if name == "pipeline" else 1
        jobs.extend((name, [str(i), str(count)]) for i in range(count))
    jobs.append(("instructions", instruction_command()))
    scripts = sorted((root / "tests").glob("*.test.mjs"))
    if scripts:
        jobs.append(("node", ["node", "--test", *scripts]))
    reports = defaultdict(list)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        # The disposable source copy intentionally excludes root instructions and dot directories.
        pending = [pool.submit(launch, job, ROOT if job[0] == "instructions" else root) for job in jobs]
        for future in pending:
            name, report = future.result()
            if report is not None:
                reports[name].append(report)
    for name in SUITES:
        verify_coverage(reports[name])
        print(f"{name}: verified {len(reports[name][0]['discovered'])} test IDs")


if __name__ == "__main__":
    if sys.argv[1:2] == ["_shard"]:
        run_shard(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), Path(sys.argv[5]),
                  checked_cache=sys.argv[6:] == ["--checked-cache"])
    else:
        main()
