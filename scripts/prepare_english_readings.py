#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from english_pipeline.errors import PipelineError, ValidationError
from english_pipeline.reading_preparation import DEFAULT_OUTPUT, build, query, query_review, verify


def main() -> int:
    parser = argparse.ArgumentParser(description="Build and query answer-safe English reading preparation.")
    parser.add_argument("--repo-root", type=Path, default=REPO)
    parser.add_argument("--output", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build")
    commands.add_parser("verify")
    lookup = commands.add_parser("query")
    lookup.add_argument("--source-id", required=True)
    section = lookup.add_mutually_exclusive_group()
    section.add_argument("--unit-id")
    section.add_argument("--paragraph-id", help="Read a complete Pxx with its sentence IDs and pinned next read.")
    review = commands.add_parser("query-review", help="Read one explicitly unlocked exam question")
    review.add_argument("--source-id", required=True)
    review.add_argument("--question-id", required=True)
    review.add_argument("--unlocked-question", required=True, metavar="SOURCE-ID/QN")
    for reader in (lookup, review):
        reader.add_argument("--source-hash", help="Require the article version returned by the earlier read.")
        reader.add_argument("--record-sha256", help="Require the same prepared text and unit locations.")
    args = parser.parse_args()
    repo = args.repo_root.resolve(strict=True)
    output = (args.output or (repo / DEFAULT_OUTPUT)).resolve()
    if args.command == "build":
        result = build(repo, output)
    elif args.command == "verify":
        result = verify(repo, output)
    else:
        scope = dict(source_id=args.source_id, repo_root=repo, source_hash=args.source_hash,
                     record_sha256=args.record_sha256)
        try:
            if args.command == "query":
                result = query(output, unit_id=args.unit_id, paragraph_id=args.paragraph_id, **scope)
            else:
                from english_pipeline.question_scope import review_withdrawn
                article = query(output, **scope)
                if review_withdrawn(article["source_id"], args.question_id, repo=repo):
                    raise ValidationError("question review authorization was withdrawn")
                scope.update(source_hash=article["source_hash"], record_sha256=article["record_sha256"])
                result = query_review(output, question_id=args.question_id, unlocked_question=args.unlocked_question,
                                      **scope)
        except (PipelineError, OSError) as exc:
            parser.exit(2, f"{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
