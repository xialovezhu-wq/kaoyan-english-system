"""Verify pinned public PR trees using isolated synthetic tests and a temporary Git index.

This is a one-run verification branch. It does not publish to any pull request,
write a branch or select the user's working files. No credentials are required.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
PINS = json.loads((HERE / "inputs.json").read_text(encoding="utf-8"))
BASE = PINS["base"]
HEADS = {str(n): row for n, row in PINS["heads"].items()}
RUNNER = "tests/run_public.py"
READER = "codex-skill-sources/kaoyan-english-intensive-reading/tests/"
FIXTURES = [READER + leaf for leaf in (
    "reader_fixture.py", "test_compact_diagram.py", "test_contracts.py", "test_question_diagram.py",
)]


def git(*args, stdin=None):
    return subprocess.run(["git", *args], check=True, input=stdin, stdout=subprocess.PIPE).stdout


def oid(obj):
    return git("rev-parse", "--verify", obj).decode().strip()


def verify(number):
    ref = HEADS[number]
    for field in ("commit", "base", "tree"):
        if not re.fullmatch(r"[0-9a-f]{40}", ref[field]):
            raise ValueError("Unexpected object identity")
    parents = PINS["parents"]
    parent = parents.get(number)
    if parent is not None and int(parent) >= int(number):
        raise ValueError("Out of order dependency")
    expected_base = HEADS[parent]["commit"] if parent else BASE
    commit = ref["commit"]
    if (ref["base"] != expected_base or oid(commit + "^{tree}") != ref["tree"]
            or git("merge-base", expected_base, commit).decode().strip() != expected_base):
        raise ValueError("Unavailable or modified PR snapshot " + number)
    return ref


def patch(start, end, *files):
    diff = git("diff", "--binary", "--full-index", "--no-ext-diff", start, end, "--", *files)
    if not diff:
        raise ValueError("Empty change")
    git("apply", "--cached", "--3way", "--whitespace=nowarn", "-", stdin=diff)
    if git("ls-files", "--unmerged"):
        raise ValueError("Overlapping changes require manual review")


def carries(number, ancestor):
    while number:
        if number == ancestor:
            return True
        parent = PINS["parents"].get(number)
        if parent is not None and int(parent) >= int(number):
            raise ValueError("Invalid dependency order")
        number = parent
    return False


def prepare(number):
    overlays = []
    if number == "combined":
        git("read-tree", BASE)
        for n in sorted(HEADS, key=int):
            ref = verify(n)
            patch(ref["base"], ref["commit"])
        source = git("write-tree").decode().strip()
        if PINS.get("union") and source != PINS["union"]:
            raise ValueError("The integrated tree differs from local verification")
    else:
        ref = verify(number)
        source = ref["tree"]
        git("read-tree", ref["commit"])
        if not carries(number, "2"):
            if git("diff", "--name-only", BASE, ref["commit"], "--", *FIXTURES):
                raise ValueError("Reader overlay overlaps the tested PR")
            patch(BASE, verify("2")["commit"], *FIXTURES)
            overlays.append("reader-test-fixture-2")
        if not carries(number, "11"):
            if git("ls-files", "--", RUNNER):
                raise ValueError("Runner overlay overlaps the tested PR")
            patch(HEADS["2"]["commit"], verify("11")["commit"], RUNNER)
            overlays.append("runner-only-11")
    tree = git("write-tree").decode().strip()
    for line in git("ls-tree", "-rz", tree).split(b"\0"):
        if not line:
            continue
        meta, path = line.split(b"\t",1)
        if meta.split()[0] not in (b"100644", b"100755") or b".." in path.split(b"/") or path.startswith(b"/"):
            raise ValueError("Only regular repository files are allowed")
    runner = "33" if number == "combined" or carries(number, "33") else "11"
    if oid(tree+":"+RUNNER) != oid(HEADS[runner]["commit"]+":"+RUNNER):
        raise ValueError("Unexpected runner")
    print(json.dumps(dict(case=number, source=source, tree=tree, overlays=overlays)), flush=True)
    return tree


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=[*HEADS, "combined", "preflight"])
    args = parser.parse_args()
    entries = list(HEADS)+["combined"] if args.case == "preflight" else [args.case]
    with tempfile.TemporaryDirectory(prefix="public-check-") as folder:
        scratch = Path(folder).resolve()
        os.environ["GIT_INDEX_FILE"] = str(scratch / "review.index")
        for number in entries:
            tree = prepare(number)
        if args.case == "preflight":
            return
        dest = scratch / "source"
        dest.mkdir()
        git("checkout-index", "--all", "--prefix="+str(dest)+os.sep)
        env = dict(PATH=os.environ["PATH"], HOME=str(scratch), TMPDIR=str(scratch), LANG="C.UTF-8",
                   PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
        began = time.monotonic()
        subprocess.run([sys.executable, "-B", RUNNER, "--workers", "4"], check=True, cwd=dest, env=env)
        print("PUBLIC_VERIFIED", args.case, tree, round(time.monotonic() - began, 3), flush=True)


if __name__ == "__main__":
    main()
