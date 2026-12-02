#!/usr/bin/env python3
"""Query exact exam word/phrase frequencies and complete dictionary references."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contextlib import closing
from english_pipeline.exam_lexicon import DEFAULT_DB, connect, lookup_many, status
from english_pipeline.exam_sense_examples import candidates, reading_order
from english_pipeline.errors import ValidationError


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=["query", "status", "examples"])
    p.add_argument("--item", action="append", default=[])
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument("--mode", choices=["lemma", "surface"], default="lemma")
    p.add_argument("--scope", choices=["main", "directions"], default="main")
    p.add_argument("--exam-examples", type=int, choices=range(0, 6), default=0)
    p.add_argument("--limit",type=int,default=30)
    p.add_argument("--exclude-paper",help="Current paper identity, e.g. 2018-I")
    p.add_argument("--before-reading",help="Only material before this reading, e.g. 2018-I-T3")
    args = p.parse_args()
    try:
        if args.command == "examples" or (args.command=="query" and args.exam_examples):
            before = reading_order(args.before_reading or ((args.exclude_paper+"-T1") if args.exclude_paper else ""))
            with closing(connect(args.db)) as conn:
                found = {w: candidates(conn, w, args.exam_examples or args.limit, args.exclude_paper,
                                       before=before, mode=args.mode) for w in args.item}
            if args.command == "examples":
                result = {"status":"ready","candidates":found}
            else:
                items = lookup_many(args.item, db=args.db, scope=args.scope, mode=args.mode)
                result = {"status":"ready","items":[dict(v,exam_examples=found[w]) for w,v in zip(args.item,items)]}
        else:
            result = status(db=args.db) if args.command == "status" else {
                "status": "ready", "items": lookup_many(args.item, db=args.db, scope=args.scope, mode=args.mode, exam_examples=args.exam_examples)}
    except (OSError, ValueError, ValidationError) as exc:
        print(json.dumps({"status": "unavailable", "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
