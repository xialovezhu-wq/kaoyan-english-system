#!/usr/bin/env python3
"""Installed English skill entry for an article, its live updates and display receipt."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from english_pipeline.article_present import (
    CHECKS, chat_link, display_home, fallback_text, manifest, present, register, same_revision,
)
from english_pipeline.article_service import context, ensure, origin, serve, stop_worker
from english_pipeline.article_source import checked_key, read_article
from english_pipeline.article_workspace import RUNTIME, SCOPE, apply, database, head, metadata, project, sentence_round
from english_pipeline.errors import PipelineError, ValidationError
from english_pipeline.util import atomic_write_text, exclusive_lock, load_json


def input_object():
    raw = sys.stdin.buffer.read(500_001)
    if len(raw) > 500_000:
        raise ValidationError("display_input_too_large")
    result = json.loads(raw)
    if not isinstance(result,dict):
        raise ValidationError("display_object_required")
    return result


def prepare_sentence(args, repo, root):
    from english_pipeline.expression_receipts import Conversation, live_session

    session = live_session(None)
    ctx = Conversation(session)
    ctx.session = session
    reuse = getattr(args, "reuse_context", False)
    if reuse and args.context is None:
        raise ValidationError("--reuse-context requires an existing --context file")
    if args.context is None and not (args.key or args.diagram_vocab):
        return sentence_round(repo, root, ctx, args.entity, args.unit)
    from english_pipeline.diagram_context import parse_vocabulary_terms, prepare_diagram_context
    from english_pipeline.memory_cli import _brief_diagram_result

    def prepare(citation, receipt):
        prepared = prepare_diagram_context(
            repo, repo / "intake", args.context, source_id=citation["source_id"], unit_id=args.unit,
            keys=args.key, vocabulary=parse_vocabulary_terms(args.diagram_vocab),
            source_hash=citation["source_hash"], record_sha256=citation["record_sha256"],
            article_receipt=receipt, reuse=reuse, article_root=root,
        )
        return _brief_diagram_result(prepared) if args.context else prepared
    return sentence_round(repo, root, ctx, args.entity, args.unit, prepare=prepare)


def feedback_complete(check):
    if not isinstance(check, dict) or check.get("missing") != []:
        return False
    expected, covered = check.get("expected"), check.get("covered")
    return (type(expected) is int and type(covered) is int and expected == covered and
            ((expected > 0 and check.get("status") == "pass") or
             (expected == 0 and check.get("status") == "not_applicable")))


def inline_delivery(inline, display, state, mode, operation_id):
    """A generated fragment can be retained for repair without offering it to chat."""
    result = dict(inline)
    reference = result.pop("visualize_reference", None)
    tabs = result.get("reading_feedback_by_tab", {})
    if result.get("inline_error") or not isinstance(reference, str) or not reference:
        result.setdefault("inline_error", "inline_reference_unavailable")
        return {**result, "delivery_status": "generation_failed"}
    if (not isinstance(tabs, dict) or not all(feedback_complete(item) for item in tabs.values())
            or ((result.get("reading_feedback_required") is not False or "reading_feedback_check" in result)
                and not feedback_complete(result.get("reading_feedback_check")))):
        return {**result, "delivery_status": "feedback_incomplete", "inline_error": "reading_feedback_incomplete"}
    if mode == "update_only":
        return {**result, "delivery_status": "generated_only"}
    if (type(state.get("revision")) is not int or display.get("errors") != []
            or display.get("entity_key") != state["entity_key"]
            or display.get("operation_id") != operation_id
            or any(type(display.get(key)) is not int or display[key] != state["revision"]
                   for key in ("requested_revision", "observed_revision"))
            or not isinstance(display.get("checks"), dict)
            or any(display["checks"].get(key) != "pass" for key in CHECKS)):
        return {**result, "delivery_status": "display_pending", "inline_error": "display_not_verified"}
    return {**result, "delivery_status": "ready", "visualize_reference": reference}


def run(args):
    root,repo = args.runtime.resolve(),args.repo.resolve()
    action = args.action
    if action == "prepare-sentence":
        return prepare_sentence(args, repo, root)
    if action == "witness":
        from english_pipeline.expression_receipts import Conversation, live_session
        c = Conversation(live_session(None))
        return {"message_id":c.current_user()["message_id"], "turn_id":c.turn_id}
    if action == "serve":
        serve(repo,root)
        return None
    if action == "stop":
        with exclusive_lock(root / "service.lock"):
            config = root / "service.json"
            return stop_worker(load_json(config),repo,root) if config.is_file() else {"status":"already_stopped"}
    if action in ("disable","enable"):
        flag = root / "external-disabled"
        if action == "disable":
            atomic_write_text(flag,"Text and stable links only.\n")
        else:
            flag.unlink(missing_ok=True)
        return {"external_adapter":action+"d"}
    if action == "link":
        key = checked_key(args.entity)
        rec = ensure(repo,root)
        ready = manifest(display_home())
        register(rec,display_home(),ready)
        return {"entity_key":key, "chat_link":chat_link(root,key,ready)}
    if action == "service":
        rec = ensure(repo,root)
        ready = manifest(display_home())
        path = register(rec,display_home(),ready)
        return {**rec,"origin":origin(rec),"endpoint":str(path),"shared_status":"ready" if ready else "integration_pending"}
    if action == "demo":
        from english_pipeline.article_demo import run_round
        state = run_round(root,args.round)
        op = "demo-present-" + str(args.round)
    elif action == "apply":
        from english_pipeline.expression_receipts import Conversation, live_session
        req = input_object()
        if req.get("entity_key","").startswith("SYN-"):
            raise ValidationError("reserved_synthetic_identity")
        ctx = Conversation(live_session(None))
        ctx.session = live_session(None)
        ctx.repo, ctx.root = repo, root
        state = apply(repo,root,ctx,req)
        op = req["operation_id"]
    elif action == "present":
        previous = input_object()
        op = previous.get("operation_id") or previous["display"]["operation_id"]
        # A retry must not echo an old inline offer or old success fields from stdin.
        state = {k: previous[k] for k in ("entity_key", "revision", "content_hash", *SCOPE)}
    elif action in ("status","source"):
        key = checked_key(args.entity)
        actual_repo,actual_root = context(repo,root,key)
        if action == "source":
            material = read_article(actual_repo,actual_root,key)
            return {**material["binding"],"source_version":material["source_version"],
                    "units":list(material["sections"])}
        # Private CLI-only manifest identity lets a caller CAS-reset even after drift.
        with database(actual_root,key) as db:
            state = head(db)
        if not state:
            raise ValidationError("article_unavailable")
        current = metadata(state)
        if "catalog_mapping" in state:
            current["catalog_mapping"] = state["catalog_mapping"]
        try:
            project(actual_repo,actual_root,key,meta_only=True)
            current["source_status"] = "current"
        except ValidationError as exc:
            current["source_status"] = str(exc)
        return current
    extra = {}
    offline = False
    try:
        rec = ensure(repo,root)
        display = present(rec,root,state,mode=args.mode,operation_id=op,anchor=args.anchor,
                          tab=getattr(args, "tab", None), block_id=getattr(args, "block_id", None))
    except (OSError, ValueError, PipelineError, subprocess.SubprocessError) as exc:
        offline = isinstance(exc, (OSError, subprocess.SubprocessError))
        extra["delivery_error"] = str(exc)
        display = {"errors": [str(exc)], "checks": {k: "not_checked" for k in CHECKS},
                   "link_status": "unavailable"}
    if display.get("errors") and display.get("checks", {}).get("served") != "pass":
        display["link_status"] = "unavailable"
    # A verified service response is authoritative, including a refusal.
    # Only an unavailable transport can use the local, explicitly named unit.
    if offline and args.mode == "present" and args.anchor:
        try:
            actual_repo, actual_root = context(repo, root, state["entity_key"])
            current = project(actual_repo, actual_root, state["entity_key"], meta_only=True)
            if not same_revision(state, current) or args.anchor not in current.get("focus_anchors", ()):
                raise ValidationError("focus_outside_scope")
            page = project(actual_repo, actual_root, state["entity_key"])
            text = fallback_text(state, page, args.anchor, getattr(args, "tab", None),
                                 root=actual_root, block_id=getattr(args, "block_id", None))
            if text:
                display["text_fallback"] = text
                display["checks"]["saved"] = "pass"
        except (OSError, ValueError, KeyError, PipelineError):
            pass  # No older projection can stand in for the requested scope.
    if display.get("errors") and (action == "apply" or display.get("checks", {}).get("saved") == "pass"):
        extra["display_commit_retained"] = True
    inline = {}
    if getattr(args, "inline_root", None) and display.get("errors"):
        inline = {"delivery_status": "display_pending", "inline_error": "display_not_verified"}
    elif getattr(args, "inline_root", None):
        from english_pipeline.article_figures import article_inline
        try:
            actual_repo, actual_root = context(repo, root, state["entity_key"])
            inline = article_inline(actual_repo, actual_root, state, args.inline_root, unit=args.anchor,
                                    tab=args.tab, block_id=args.block_id, article_url=display.get("chat_link"))
            if not same_revision(state, project(actual_repo, actual_root, state["entity_key"], meta_only=True)):
                raise ValidationError("inline_revision_changed")
        except (OSError, ValueError, PipelineError, subprocess.SubprocessError) as exc:
            inline = {"inline_error": str(exc)}
        inline = inline_delivery(inline, display, state, args.mode, op)
    return {**state, **inline, **extra, "operation_id":op, "display":display,
            "formal_write_count":0,"capture_write_count":0,"model_requests":0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime",type=Path,default=RUNTIME)
    parser.add_argument("--repo",type=Path,default=ROOT)
    sub = parser.add_subparsers(dest="action",required=True)
    prepare = sub.add_parser("prepare-sentence")
    prepare.add_argument("entity")
    prepare.add_argument("unit", help="Exact sentence ID, such as S01")
    prepare.add_argument("--key", action="append", default=[], help="An exact personal-summary key")
    prepare.add_argument("--diagram-vocab", action="append", default=[], metavar="ITEM|SOURCE_FORM[|MODE]")
    prepare.add_argument("--context", type=Path, help="Optional absolute .context.json for figure reuse")
    prepare.add_argument("--reuse-context", action="store_true",
                         help="Reuse this revision's verified --context, fetching only missing or changed requested keys and vocabulary.")
    for action in ("serve","service","link","witness","enable","disable","stop","source","status","apply","demo","present"):
        command = sub.add_parser(action)
        if action in ("source","status","link"):
            command.add_argument("entity")
        if action in ("apply","demo","present"):
            command.add_argument("--mode",choices=("present","update_only"),
                                 default="update_only" if action=="demo" else "present")
            command.add_argument("--anchor")
        if action in ("apply","present"):
            command.add_argument("--inline-root", type=Path, help="This chat's visualization directory")
            command.add_argument("--tab", help="Initially selected question language tab in chat")
            command.add_argument("--block-id", help="Specific current unit figure for the chat")
        if action == "demo":
            command.add_argument("--round",type=int,choices=range(4),required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        result = run(args)
        if result is not None:
            print(json.dumps(result,ensure_ascii=False))
        return 2 if result and (result.get("inline_error") or result.get("delivery_error") or result.get("display",{}).get("errors")) else 0
    except (OSError,ValueError,TypeError,KeyError,PipelineError) as exc:
        print(json.dumps({"status":"error","error":str(exc),"formal_write_count":0},ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
