"""Coach controls for the existing writing reader and its protected native Capture path."""
import argparse
import json
import os
import re
import sys
import subprocess
from pathlib import Path

from . import writing_practice as practice
from .article_workspace import RUNTIME
from .constants import REPO_ROOT
from .errors import PipelineError
from .util import atomic_write_json, file_sha256, object_sha256


def verify_training_chart(root, state, projection):
    """Check the actual served public prompt and the immutable asset, never a coach reference."""
    chart = state["training_chart"]
    figure = chart["figure"]
    cards = [c for c in projection["cards"] if c.get("id") == "training-chart"]
    practice.check(len(cards) == 1 and cards[0].get("figure") == figure and
                   isinstance(figure, str) and re.fullmatch(r"[0-9a-f]{64}", figure) and
                   file_sha256(root / "figures" / (figure + ".html")) == figure, "training chart mismatch")
    if state.get("micro"):
        m = state["micro"]
        from .guided_points import assignment_prompt, displayed_question
        practice.check(object_sha256(m["task"]) == state["source_version"], "frozen chart task changed")
        if m.get("guided"):
            practice.check(m["guided"]["questions"][0]["text"] == m["task"]["prompt"],
                           "frozen chart question changed")
            if m["guided"]["status"] != "needs_practice":
                return
            prompt = displayed_question(state)["text"]
        else:
            prompt = assignment_prompt(state)
        served = projection["micro"]["prompt"]
    else:
        prompt = practice.workspace.CHART_TASKS.get(chart.get("purpose"), state["practice"]["prompt"])
        tasks = [c for c in projection["cards"] if c.get("id") == "task"]
        practice.check(len(tasks) == 1, "missing or ambiguous chart task")
        served = tasks[0]["body"]
    practice.check(served == prompt and re.search(r"[\u3400-\u9fff]", prompt), "authorized Chinese prompt mismatch")


def _check_page(page, meta, stage, receipt):
    practice.check(isinstance(page, dict) and isinstance(receipt, dict) and receipt.get("status") == "presented" and not receipt.get("errors")
                   and page.get("stage") == stage and receipt.get("stage", stage) == stage
                   and all(page.get(k) == receipt.get(k) == v for k, v in meta.items()),
                   "displayed page, revision or authorization changed")


def present_practice(repo, root, key, state, session, *, refresh=False):
    from .article_service import ensure, read_http, writing_version
    from scripts.english_writing import call_owner, deliver
    result = {"presentation_status": "pending"}
    try:
        if state.get("training_chart"):
            verify_training_chart(root, state, practice.workspace.projection(repo, root, key))
        service = ensure(repo, root)
        if not refresh:
            result["layout"] = call_owner("enter", {"entity_key": key})
        display = deliver(root, key, state, True)
        practice.check(isinstance(display, dict), "invalid writing display receipt")
        result.update(display=display, draft_reference=display.get("draft_reference"))
        meta = practice.workspace.metadata(state)
        path = "/english/a/" + key
        main = read_http(service, path + "/projection")
        mirror = read_http(service, path + "-DRAFT/projection")
        _check_page(main, meta, "micro", display)
        _check_page(mirror, {**meta, "entity_key": key + "-DRAFT"}, "reference", result["draft_reference"])
        # The HTTP reader adds its own template version to the authorized workspace fields.
        expected = {**practice.workspace.projection(repo, root, key), "reader_template": writing_version()}
        practice.check(state["status"] == "active" and main == expected,
                       "current authorized writing projection changed")
        if state.get("training_chart"):
            verify_training_chart(root, state, main)
        m = state["micro"]
        if m.get("surface_proof_required") and not m["drafts"] and m["task"]["mode"] == "open":
            reference = mirror["reference"]
            practice.check(reference["draft"] is None and reference.get("anchor") is None,
                           "the independent draft reference is not blank")
            directory = practice.workspace.folder(root, key)
            atomic_write_json(directory / "observations" / (state["attempt_id"] + ".json"),
                              dict(session=session, metadata=meta, prompt=main["micro"]["prompt"], sidebar=""))
        result["presentation_status"] = "presented"
    except (KeyError, TypeError, OSError, ValueError, PipelineError, subprocess.SubprocessError) as exc:
        result["display"] = {"status":"pending", "reason":str(exc), "saved_revision":state["revision"]}
    return result


def _coach_materials(repo, root, key, action, request):
    if action not in ("start", "feedback", "assess") or os.environ.get("KAOYAN_ENGLISH_MICRO_WRITING") == "off":
        return None
    if action == "start":
        task = request["task"]
        if task.get("mode") == "open" or task.get("source_ref") and not request.get("reading_completed"):
            return None
    else:
        state = practice.workspace.current(root, key)
        if state["attempt_id"] != request["attempt_id"] or not state["micro"]["drafts"]:
            return None
        task = state["micro"]["task"]
    from .writing_coach import scene_materials
    return scene_materials(repo, repo / "intake", scene=request.get("scene") or task.get("scene") or task["target_description"],
                           prediction=request.get("prediction_id") or task.get("prediction_id"))


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("start","feedback","assess","exposure","correct_opportunity","report","read"))
    parser.add_argument("--repo",type=Path,default=REPO_ROOT)
    parser.add_argument("--runtime",type=Path,default=RUNTIME)
    parser.add_argument("--session",default=os.environ.get("CODEX_THREAD_ID"))
    parser.add_argument("--update-only",action="store_true",help="Save the practice change without switching the visible pages")
    args=parser.parse_args(argv)
    try:
        practice.check(args.session,"actual writing session required")
        key="WRITING-"+object_sha256(args.session)[:24]
        repo=args.repo.resolve(); root=args.runtime.resolve()
        practice.check((repo==REPO_ROOT.resolve())==(root==RUNTIME.resolve()),"production and fixture roots must stay separate")
        if args.action=="report":
            result=practice.report(root,key)
            result["formal_transfer"]=practice.confirmed_transfer(repo)
        elif args.action=="read":
            result=practice.workspace.projection(repo,root,key)
        else:
            request=json.load(sys.stdin)
            materials = _coach_materials(repo, root, key, args.action, request)
            if args.action=="start":
                result=practice.start(repo,root,key,request,reader=True)
            else:
                result=practice.operate(repo,root,key,{**request,"kind":args.action},coach=True)
            if materials and result.get("status") in {"offered", "already_offered", "saved"}:
                result["coach_materials"] = materials
            if repo==REPO_ROOT.resolve() and result.get("status") in {"offered","already_offered","saved"}:
                state=practice.workspace.current(root,key)
                show_start = args.action == "start" and state["attempt_id"] == result.get("attempt_id")
                show_feedback = args.action in ("feedback", "assess", "correct_opportunity") and result.get("revision") == state["revision"]
                if not args.update_only and (show_start or show_feedback):
                    result.update(present_practice(repo, root, key, state, args.session,
                                                   refresh=show_feedback or result["status"] == "already_offered"))
        print(json.dumps(result,ensure_ascii=False))
        return int(result.get("presentation_status")=="pending")
    except (KeyError,TypeError,OSError,ValueError,PipelineError) as exc:
        print(json.dumps({"status":"unavailable","reason":str(exc)},ensure_ascii=False))
        return 1
