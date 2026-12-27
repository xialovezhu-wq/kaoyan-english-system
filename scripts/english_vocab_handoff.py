#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from english_pipeline.util import load_json
from english_pipeline.vocab_handoff import create_vocab_handoff, rank_handoff


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create a vocabulary handoff or validate explicit choices read-only.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--source-id")
    mode.add_argument("--rank-handoff", type=Path, metavar="HANDOFF")
    parser.add_argument("--submission", type=Path, help=(
        "JSON with handoff_id, observations and choices. A/B choices may include an example proposal "
        "with the selector references, pos, translation, structure_breakdown and naturalness_check. "
        "Each proposed example is rechecked against its frozen learner message. See example_checks for gaps."))
    parser.add_argument("--repo-root", type=Path, default=REPO)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args(argv)
    repo = args.repo_root.resolve(strict=True)
    state = args.state_dir or repo / "intake"
    if args.rank_handoff is not None:
        if args.submission is None or args.output_dir is not None:
            parser.error("--rank-handoff requires --submission and cannot write --output-dir")
        result = rank_handoff(repo, state, args.rank_handoff, load_json(args.submission))
    else:
        if args.submission is not None:
            parser.error("--submission requires --rank-handoff")
        result = create_vocab_handoff(repo, state, source_id=args.source_id, output_dir=args.output_dir)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
