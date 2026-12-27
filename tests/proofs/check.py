"""Run the offline contract checks in separate interpreters, optionally with Z3."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prove", action="store_true", help="include the four Z3 models")
    parser.add_argument("--require-joint", action="store_true", help="fail on split learner evidence")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(PATH=os.environ["PATH"], HOME=tmp, TMPDIR=tmp, CODEX_HOME=tmp,
                   STUDY_STORAGE_MAP_ROOT=tmp, STUDY_BRIDGE_ROOT=tmp)
        subprocess.run([sys.executable, "-sEB", "-m", "unittest", "tests.proofs.archive"],
                       cwd=ROOT, env=env, check=True)

        def run(name, *options):
            command = [sys.executable, "-IB", str(HERE / (name + ".py")), *options]
            return json.loads(subprocess.check_output(command, cwd=ROOT, env=env))

        exact = run("visibility", "--z3") if args.prove else run("visibility")
        lesson = run("lesson", "--prove") if args.prove else run("lesson")
        split = exact["split"]["counterexamples"]
        report = dict(reads=exact["reader"]["counts"], grades=exact["grade"]["counts"],
                      split_witnesses=split, scores=lesson["scores"], symbolic=args.prove)
        if args.prove:
            report.update(archive=run("archive_model")["negated_goals"],
                          receipts=run("receipts")["strict_model"],
                          additive=lesson["additive_model"], evidence=exact["symbolic"])
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return int(args.require_joint and bool(split))


if __name__ == "__main__":
    raise SystemExit(main())
