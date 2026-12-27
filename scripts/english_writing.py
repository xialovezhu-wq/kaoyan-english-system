#!/usr/bin/env python3
"""Native course-led writing entry. UI actions and display state never submit learning events."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def _run_memory():
    from english_pipeline.writing_workflow import main as memory_main
    return memory_main(sys.argv[2:])


# Each independent memory reader can finish before loading the display and HTTP stack.
if __name__ == "__main__" and sys.argv[1:2] == ["memory"]:
    raise SystemExit(_run_memory())

from english_pipeline import writing_workspace as ws
from english_pipeline.article_present import display_home, manifest, register, present, chat_link
from english_pipeline.article_service import ROUTE, context, ensure, read_http
from english_pipeline.article_workspace import RUNTIME, metadata
from english_pipeline.errors import PipelineError, ValidationError
from english_pipeline.util import load_json, object_sha256, atomic_write_json, exclusive_lock
from english_pipeline.writing_contract import source_id
from english_pipeline.writing_materials import verified_page, EDITION

def call_owner(action, payload):
    ready = manifest(display_home()) or {}
    argv = ready.get("writing_argv")
    if not argv:
        raise ValidationError("writing_layout_not_installed")
    run = subprocess.run([*argv,action], input=json.dumps(payload), text=True,capture_output=True,timeout=35)
    try:
        result = json.loads(run.stdout)
    except ValueError as exc:
        raise ValidationError("writing layout did not return a receipt") from exc
    if not isinstance(result, dict) or run.returncode or result.get("errors"):
        raise ValidationError("writing layout: "+str(result))
    return result

def _owner_layout(key, *, opening=False):
    status = call_owner("status", {"entity_key": key})
    layout = status if status.get("layout") is None else status["layout"]
    if not isinstance(layout, dict) or any(
        record.get(field) not in (None, key)
        for record in (status, layout)
        for field in ("entity_key", "occupied_by", "owner_entity_key")
    ):
        raise ValidationError("writing_layout_owned_elsewhere")
    # Only an explicit first entry may acquire an unoccupied layout. A display retry never does.
    if opening and layout.get("status") == "inactive" and not layout.get("state") and not layout.get("entity_key"):
        return layout
    if layout.get("entity_key") != key:
        raise ValidationError("writing_layout_owned_elsewhere")
    if (layout.get("status") == "inactive" or "state" in layout and layout["state"] != "active"
            or "targets" in layout and layout.get("state") != "active"):
        raise ValidationError("writing_mode_inactive")
    return layout


def enter_layout(key, **options):
    _owner_layout(key, opening=True)
    return call_owner("enter", {**options, "entity_key": key})


def _layout(key, paired, *, shown=None):
    layout = _owner_layout(key)
    if "targets" in layout:
        # The writing lease owns the portrait reference window. The -DRAFT route uses the
        # ordinary reading display, recorded as the video target when the layout is bound.
        bound = layout["targets"]
        if not isinstance(bound, dict) or any(
            field in layout and not layout[field] for field in ("page_id", "window_id", "native_id", "url")
        ):
            raise ValidationError("writing_target_display_unverified")
        main, draft = bound.get("reference"), bound.get("video")
        placements = layout.get("placements", {})
        if not isinstance(placements, dict):
            raise ValidationError("writing_target_display_unverified")
        placement = placements.get("reference")
        if placement is not None and (not isinstance(placement, dict)
                or placement.get("status") != "verified" or placement.get("screen") != main):
            raise ValidationError("writing_target_display_unverified")
        if shown is not None and shown.get("status") == "presented":
            # Only the main page belongs to this lease. The ordinary tab has its own window.
            for field, receipt in (("page_id", "page_id"), ("window_id", "window_id"),
                                   ("native_id", "native_id"), ("url", "canonical_url")):
                if field in layout and (type(shown.get(receipt)) is not type(layout[field])
                                        or shown[receipt] != layout[field]):
                    raise ValidationError("writing_layout_changed")
    else:
        main = layout.get("target_display_id", layout.get("display_id"))
        draft = layout.get("draft_display_id")
    targets = {key: main}
    if paired:
        targets[key + "-DRAFT"] = draft
    if any(type(t) not in (str, int) or not t for t in targets.values()) or paired and main == draft:
        raise ValidationError("writing_target_display_unverified")
    return targets


def _bound_page(rec, expected):
    path = ROUTE.format(entity_key=expected["entity_key"]) + "/revision"
    page = read_http(rec, path)
    if (not isinstance(page, dict) or type(page.get("revision")) is not int
            or any(page.get(k) != v for k, v in expected.items())):
        raise ValidationError("writing_projection_changed")


def _page_receipt(ready, rec, expected, target):
    key = expected["entity_key"]
    _bound_page(rec, expected)
    run = subprocess.run(ready["html_argv"], input=json.dumps({"subject": "english", "entity_key": key}),
                         text=True, capture_output=True, timeout=40)
    shown = json.loads(run.stdout)
    if not isinstance(shown, dict) or not isinstance(shown.get("errors", []), list):
        raise ValidationError("invalid_writing_receipt")
    # An error for a different page or version cannot authorize a retry.
    binding = {**expected, "subject": "english", "requested_revision": expected["revision"],
               "browser_revision": expected["revision"]}
    if any(k in shown and (type(shown[k]) is not type(v) or shown[k] != v) for k, v in binding.items()):
        raise ValidationError("writing_page_unverified")
    if shown.get("errors"):
        return {**shown, "status": "pending"}
    checks = shown.get("checks")
    window = shown.get("window", shown)
    observed = shown.get("observed_revision", shown.get("revision"))
    points = window.get("visible_points") if isinstance(window, dict) else None
    if (run.returncode or shown.get("status") != "presented" or shown.get("entity_key") != key
            or type(observed) is not int or observed != expected["revision"]
            or not isinstance(checks, dict)
            or any(checks.get(k) != "pass" and checks.get(k) is not True for k in ("rendered", "placed"))
            or any(checks.get(k) == "fail" for k in ("saved", "served"))
            or not isinstance(window, dict) or window.get("on_screen") is not True
            or "visible_points" in window and (type(points) is not int or points < 3)
            or type(window.get("display_id")) is not type(target) or window["display_id"] != target):
        return {**shown, "status": "pending", "errors": ["writing_page_unverified"]}
    _bound_page(rec, expected)
    return {**shown, **expected, "errors": []}


def _review_pair(ready, key, state, projection):
    """The review host verifies the exact marks and restores the learner's selection."""
    from scripts.english_writing_review import start_review
    opened = start_review(key)
    binding = opened["binding"]
    expected = {**metadata(state),"lesson_id":state["lesson_id"]}
    if any(binding.get(k)!=v or projection.get(k)!=v for k,v in expected.items()):
        raise ValidationError("writing_review_changed")
    argv = ready.get("writing_review_argv")
    if not argv:
        return {"status":"pending","errors":["writing_review_display_unavailable"],"binding":binding,
                "detail":"Both lesson pages are prepared. The display owner has no registered paired-review command. "
                         "Placement and click-through remain unverified."}
    reports = []
    for operation in ("present","verify"):
        run = subprocess.run(argv, input=json.dumps({"operation":operation,"entity_key":key}),
                             text=True,capture_output=True,timeout=60)
        report = json.loads(run.stdout)
        if run.returncode or report.get("errors") or report.get("binding")!=binding:
            raise ValidationError("writing_review_binding_unverified")
        reports.append(report)
    placed,verified = reports
    marks = [row["id"] for card in projection["cards"] for row in card.get("corrections",[])]
    checked = [item["mark"] for item in verified.get("checks",[])]
    figures = [note["figure"] for note in state["notes"] if note.get("figure")]
    if (verified.get("paired_verified") is not True
            or not all((verified.get("document_sha256") or {}).get(k) for k in ("overview","detail"))
            or placed.get("document_sha256")!=verified["document_sha256"]
            or len(checked)!=len(marks) or set(marks)!=set(checked)
            or figures!=[s["figure"] for s in verified.get("sentences",[]) if s.get("figure")]):
        raise ValidationError("writing_review_pair_unverified")
    return {**verified,**metadata(state),"status":"presented"}


def deliver(root, key, state, explicit):
    try:
        rec = ensure(REPO, RUNTIME)
        ready = manifest(display_home())
        register(rec, display_home(), ready)
        saved = metadata(state)
        if not explicit:
            return present(rec,RUNTIME,saved,mode="update_only",operation_id="writing-"+uuid4().hex)
        if not ready:
            raise ValidationError("display_not_registered")
        if saved["entity_key"]!=key or ws.current(root,key)!=state:
            raise ValidationError("writing_revision_changed")
        review = (not key.startswith("SYN-") and state.get("stage") in {"guided","review"}
                  and not state.get("micro") and bool(state.get("notes")))
        paired = state["status"]=="active" and not review
        targets = _layout(key,paired)
        if review or state.get("training_chart") and state.get("reading_target"):
            projection=read_http(rec,ROUTE.format(entity_key=key)+"/projection")
        if state.get("training_chart") and state.get("reading_target"):
            from english_pipeline.writing_practice_cli import verify_training_chart
            verify_training_chart(root,state,projection)
        if review:
            _bound_page(rec,saved)
            shown = _review_pair(ready,key,state,projection)
            _bound_page(rec,saved)
        else:
            def show_pair():
                draft = None
                if paired:
                    mirror = key+"-DRAFT"
                    draft = _page_receipt(ready,rec,{**saved,"entity_key":mirror},targets[mirror])
                    if _layout(key,paired) != targets:
                        raise ValidationError("writing_layout_changed")
                page = _page_receipt(ready,rec,saved,targets[key])
                if draft is not None:
                    page["draft_reference"] = draft
                    if draft.get("errors"):
                        page.update(status="pending",errors=[*page.get("errors",[]),*draft["errors"]])
                return page
            shown = show_pair()
            errors = set(shown.get("errors",[]))
            if (errors and errors <= {"writing_mode_inactive","tab_gone"}
                    and not shown.get("draft_reference", {}).get("errors")):
                # Only the lesson belongs to the writing owner. It cannot repair the ordinary draft tab.
                if _layout(key,paired)!=targets or ws.current(root,key)!=state:
                    raise ValidationError("writing_layout_changed")
                _bound_page(rec, saved)
                call_owner("enter",{"entity_key":key})
                if _layout(key,paired)!=targets:
                    raise ValidationError("writing_layout_changed")
                shown = show_pair()
        # A review has separate overview/detail tabs. Their identities are
        # checked by the paired-review owner, not the ordinary lesson route.
        if ws.current(root,key)!=state or _layout(key,paired,shown=None if review else shown) != targets:
            raise ValidationError("writing_layout_changed")
        if shown["status"] == "pending":
            shown["saved_revision"] = state["revision"]
        return shown
    except (OSError,KeyError,TypeError,ValueError,PipelineError,subprocess.SubprocessError) as exc:
        return {"status":"pending","errors":[str(exc)[:250]],"saved_revision":state["revision"]}


def close_unit(repo, root, key, args):
    """Capture once, then hand the exact package to existing scoped formal authoring."""
    s = ws.current(root,key)
    spec = ws.spec_for(repo,s)
    if s["status"] != "active" or args.synthetic:
        raise ValidationError("capture requires an active real course unit")
    frozen = ws.lesson_file(repo, s["source_version"])
    cmd = [sys.executable,str(repo/"scripts/capture_current_english.py"),"--source-id",source_id(spec),
           "--source-hash",s["source_version"],"--unit-id",spec["lesson_id"],"--source-text",spec["prompt"] or spec["goal"],
           "--source-kind","explanation","--answer-exposure","protected","--attachment","other_attachment:"+str(frozen),
           "--start-line",str(args.start_line),"--end-line",str(args.end_line)]
    for turn in args.turn_id:
        cmd.extend(["--turn-id",turn])
    for path in sorted((ws.folder(root,key)/"revisions").glob("*.json"), key=lambda p:int(p.stem)):
        version = load_json(path)
        if version["attempt_id"]==s["attempt_id"] and version["source_version"]==s["source_version"]:
            cmd.extend(["--attachment","other_attachment:"+str(path)])
            if version.get("page_release"):
                image=root/"writing-pages"/(version["page_release"]["sha256"]+".webp")
                if str(image) not in cmd:cmd.extend(["--attachment","explanation_image:"+str(image)])
    binding=ws.folder(root,key)/"captures"/(s["attempt_id"]+".json")
    with exclusive_lock(binding.with_suffix(".lock")):
        if binding.is_file():
            saved=load_json(binding)
            if saved["bounds"] != [args.start_line,args.end_line,args.turn_id]:
                raise ValidationError("unit already has a Capture intent; use the original bounds or a native supplement")
            cmd=saved["command"]
        else:
            saved={"bounds":[args.start_line,args.end_line,args.turn_id],"command":cmd}
            atomic_write_json(binding,saved)
        if saved.get("receipt"):
            r=saved["receipt"]
        else:
            cap=subprocess.run(cmd,capture_output=True,text=True)
            if cap.returncode:raise ValidationError("capture pending: "+(cap.stdout+cap.stderr)[-1100:])
            r=json.loads(cap.stdout)
            atomic_write_json(binding,{**saved,"receipt":r})
    pid = r.get("package_id") or r.get("receipt",{}).get("package_id")
    if not pid:raise ValidationError("read the saved native Capture receipt before continuing")
    planning = subprocess.run([sys.executable,str(repo/"scripts/english_learning_pipeline.py"),"plan-local-intake",
                      "--package-id",pid,"--no-legacy-audit"],capture_output=True,text=True)
    plan=json.loads(planning.stdout) if not planning.returncode else {}
    formal_status="check_original_closeout" if plan.get("status")=="NOOP" else "awaiting_native_authorship"
    return {"capture":r, "package_id":pid,"formal_status":formal_status,
            "plan":json.loads(planning.stdout) if not planning.returncode else None,
            "planning_error":(planning.stderr or planning.stdout)[-400:] if planning.returncode else None}

def readback(repo,root,key,path):
    from english_pipeline.packages import validate_canonical_writer_closeout, frozen_package_overrides
    from english_pipeline.publication import complete_formal_closeout
    state=repo/"intake"
    receipt=load_json(path)
    manifest=state/"nightly"/path.parent.name/(receipt["batch_id"]+".manifest.json")
    overrides=frozen_package_overrides(state,repo,load_json(manifest))
    receipt, _=validate_canonical_writer_closeout(state,path,expected_manifest_path=manifest,package_root_overrides=overrides)
    display=ws.current(root,key)
    bindings=[]
    for intent in (ws.folder(root,key)/"captures").glob("*.json"):
        capture=load_json(intent).get("receipt",{})
        if capture.get("package_id") in receipt["package_ids"]:
            bindings.append((intent.stem,capture))
    if len(bindings)!=1:
        raise ValidationError("receipt must identify exactly one saved unit in this writing session")
    attempt,capture=bindings[0]
    quality_path=state/"receipts/local-quality"/(receipt["receipt_id"]+".json")
    quality=load_json(quality_path) if quality_path.is_file() else {}
    if quality.get("status")!="VERIFIED_CURRENT":
        quality=complete_formal_closeout(repo,state,receipt)["local_quality"]
    result={"contract":ws.VERSION,"capture_id":capture["package_id"],
            "writer_id":receipt["receipt_id"],"writer_status":receipt["status"],"native_status":quality.get("status"),
            "memory":quality.get("memory"),"writing_view":quality.get("writing_view"),
            "pending_component":quality.get("pending_component"),"formal_apply_invocation_count":0}
    if display["attempt_id"]==attempt and display["status"]=="active" and display["stage"]=="review":
        spec=ws.spec_for(repo,display)
        if ws.template_cards(repo,spec)!=display["templates"]:
            display=ws.update(repo,root,key,display["revision"],"review",display["notes"],
                              page_permission=(display.get("page_release") or {}).get("permission"))
        result["display"]=deliver(root,key,display,False)
    return result

def _present_lesson(repo,root,key,args,state,coaching):
    if args.action in {"open","resume"} and state["status"]=="active" and not args.synthetic:
        # Explicitly resuming another lesson leaves its history and the unfinished paper pair intact.
        from english_pipeline.writing_sessions import essay_pointer
        pointer=essay_pointer(repo,key)
        if pointer.is_file():
            atomic_write_json(pointer,{**load_json(pointer),"suspended":True})
    layout_req = {}
    if args.chat_id:layout_req["chat_id"]=args.chat_id
    if args.chat_title:layout_req["chat_title"]=args.chat_title
    try:
        if args.video_id:
            if state["status"] != "active" or not ws.spec_for(repo,state)["video"]:
                raise ValidationError("video is not bound to this course unit")
            layout_req["video_id"]=args.video_id
        rec=ensure(REPO,RUNTIME)
        ready=manifest(display_home())
        register(rec,display_home(),ready)
        layout=enter_layout(key, **layout_req)
        return {**coaching,"saved":metadata(state),"layout":layout,"display":deliver(root,key,state,True)}
    except (OSError,KeyError,TypeError,ValueError,PipelineError,subprocess.SubprocessError) as exc:
        pending = {"status":"pending","reason":str(exc),"resume":"resume this same unit"}
        try:
            pending["chat_url"] = chat_link(RUNTIME,key,manifest(display_home()))
        except (OSError,KeyError,TypeError,ValueError,PipelineError,subprocess.SubprocessError):
            pass
        return {**coaching,"saved":metadata(state),"display":pending}

def _parts(writing):
    from english_pipeline.writing_plan import essay_parts
    return essay_parts(writing)


def _resume_short_writing(repo,root,key,prior):
    """Continue a disabled guided point in V2. Keep its evidence and drafts in the original attempt."""
    from english_pipeline import writing_practice as practice
    if prior["micro"]["task"].get("mode")!="training":
        raise ValidationError("guided task version changed")
    task=practice.continuation_task(prior)
    result=practice.start(repo,root,key,dict(task=task,expected_revision=prior["revision"],
                          reading_completed=bool(task.get("source_ref"))),continuation=prior)
    if result["status"]!="offered":
        return None,result
    directory=ws.folder(root,key)
    with exclusive_lock(directory/"display.lock"):
        current=ws.current(root,key)
        if current["attempt_id"]!=result["attempt_id"] or current["revision"]!=result["revision"]:
            raise ValidationError("short writing continuation changed")
        scratch=prior["micro"].get("unsubmitted","")
        if scratch or prior.get("training_chart"):
            current["micro"]["unsubmitted"]=scratch
            if prior.get("training_chart"):
                current["training_chart"]=prior["training_chart"]
            current=ws.commit(directory,{**current,"revision":current["revision"]+1})
    return current,{"status":"resume_short_writing","formal_write_count":0}


def _due_essays(repo, plan):
    from english_pipeline.writing_plan import due_essays
    return due_essays(repo,plan)


def run(args):
    if args.action == "today":
        from english_pipeline.writing_plan import current_plan
        return current_plan(REPO,args.date)
    if args.action == "bookmark":
        from english_pipeline.writing_plan import record_bookmark
        return record_bookmark(REPO,args.unit,args.state,args.quote,args.position,args.playlist_complete)
    if args.action == "links":
        return ws.links(REPO,asset_id=args.asset_id,source=args.source_id,unit=args.unit)
    if args.action == "page":
        return verified_page(REPO,args.edition,args.source,args.page)
    thread = os.getenv("CODEX_THREAD_ID")
    if not thread:raise ValidationError("missing actual Codex session")
    key = ("SYN-" if args.synthetic else "")+"WRITING-"+object_sha256(thread)[:24]
    repo,root = context(REPO,RUNTIME,key)
    if args.action=="submit":
        from english_pipeline.writing_sessions import essay_progress
        from english_pipeline.writing_workflow import active_context
        request=json.load(sys.stdin)
        if args.synthetic or not request.get("essay_submissions"):
            raise ValidationError("actual essay submissions required")
        # Both parts stay protected while the source messages are being verified.
        lesson=active_context(repo,repo/"intake",phase="open_assessment",sentence_practice=False)
        result=essay_progress(repo,key,request["essay_submissions"])
        if result["status"] == "ready_for_feedback":
            lesson=active_context(repo,repo/"intake",phase="after_attempt",sentence_practice=False)
        return {**result,"lesson_context":lesson}
    if args.action in {"status","template"}:
        path = repo/"intake/writing-view/current.json"
        template = load_json(path) if path.exists() else {"template_revision":0,"modules":[],"status":"no_writing_observation"}
        if args.action=="template":
            return {"contract":ws.VERSION,"template_revision":len(template.get("history",[])),"modules":template["modules"]}
        if not (ws.folder(root,key)/"current.json").exists():
            return {"status":"course_not_started","session_id":key,"template_revision":len(template.get("history",[]))}
        s = ws.current(root,key)
        return {**metadata(s),"status":s["status"],"stage":s["stage"],"lesson_id":s["lesson_id"],
                "template_revision":len(template.get("history",[]))}
    coaching={}
    native_lesson=args.action in {"open","start-today","resume"} and not args.synthetic
    plan=None
    paper_day=False
    resume_guided=False
    resume_v2=False
    open_task=False
    if args.action in {"start-today","resume"}:
        from english_pipeline.guided_point_cli import selected
        from english_pipeline.guided_points import enabled,state_view
        guided_key=selected(root,thread) if not args.synthetic else key
        current_path=ws.folder(root,guided_key)/"current.json"
        saved=load_json(current_path) if current_path.is_file() else {}
        guided=saved.get("micro",{}).get("guided")
        resume_guided=bool(guided and enabled(root))
        resume_v2=bool(guided and not resume_guided)
        if args.action=="start-today":
            from english_pipeline.writing_plan import PLAN, current_plan
            open_task=saved.get("status")=="active" and (
                saved.get("micro",{}).get("task",{}).get("mode")=="open" or (saved.get("practice") or {}).get("phase")=="transfer")
            if (repo/PLAN).is_file() or not (open_task or resume_guided or resume_v2):
                plan=current_plan(repo)
                if plan.get("essay_status") == "unverified":
                    return plan
                paper_day=bool(plan.get("practice_parts") and (plan.get("essay_start_rule")=="fixed_date"
                               or (plan.get("essay_start_rule")=="after_course" and not plan.get("study_course"))))
                if plan.get("essay_start_rule")=="after_course" and plan.get("study_course"):
                    course_id=saved.get("micro",{}).get("task",{}).get("course_point",{}).get("lesson_id",saved.get("lesson_id"))
                    if course_id != "WC27-"+plan["study_course"]["unit"]:
                        resume_guided=False
                        resume_v2=False
                        open_task=False
            if paper_day or (plan and plan.get("status")=="post_course_complete"):
                resume_guided=False
                resume_v2=False
            elif resume_guided:
                plan=None
    follow_course = bool(plan and plan["status"]=="planned" and (
        plan["writing"]["mode"]=="course" or (
            plan.get("essay_start_rule")=="after_course" and plan["study_course"])))
    assignment=None
    if plan and plan["status"]=="planned" and not follow_course:
        from english_pipeline.writing_plan import due_essay_progress
        from english_pipeline.writing_sessions import EssayEvidenceUnavailable
        try:
            assignment=due_essay_progress(repo,plan)
        except EssayEvidenceUnavailable:
            return dict(status="pending", date=plan["date"], essay_status="unverified", formal_write_count=0)
    if native_lesson:
        from english_pipeline.writing_workflow import active_context
        current = saved if args.action in {"start-today","resume"} else (
            ws.current(root,key) if (ws.folder(root,key)/"current.json").is_file() else {})
        protected = (assignment is not None or paper_day or (current.get("micro") or {}).get("task",{}).get("mode")=="open"
                     or (current.get("practice") or {}).get("phase")=="transfer")
        phase="open_assessment" if protected else "before_attempt"
        coaching["lesson_context"]=active_context(repo,repo/"intake",phase=phase,
            sentence_practice=plan is None or follow_course)
        coaching["capture_scope"]={"status":"after_class_import","formal_write_count":0}
    if resume_v2:
        state,report=_resume_short_writing(repo,root,guided_key,saved)
        if state is None:return {**coaching,**report}
        return _present_lesson(repo,root,guided_key,args,state,{**coaching,**report})
    if resume_guided:
        from english_pipeline.guided_points import read_scope
        read_scope(repo,root,saved["micro"]["task"])
        state=ws.resume(root,guided_key)
        return _present_lesson(repo,root,guided_key,args,state,{**coaching,"status":"resume_guided_course_point",
                               "point":state_view(state)})
    if open_task and not paper_day:
        return _present_lesson(repo,root,guided_key,args,ws.resume(root,guided_key),
            {**coaching,"status":"open_assessment_active","entity_key":guided_key,
             "answer_view":"current_prompt_only","formal_write_count":0})
    if args.action=="start-today":
        if plan["status"]!="planned":return {**coaching,**plan}
        if not follow_course:
            from english_pipeline.writing_sessions import open_essay
            day,writing,pending,essay_status=assignment
            if writing["mode"]=="complete":
                # The last overdue pair may have been turned in between planning and opening.
                return {**coaching,"status":"post_course_complete","date":plan["date"],
                        "essay_status":essay_status,"practice_parts":[],"formal_write_count":0}
            tasks=_parts(writing)
            missing=[t["part"] for t in pending]
            coaching["assessment"]={"date":day,"missing_parts":missing,"feedback_allowed":False}
            coaching.update(date=plan["date"],writing_date=day,essay_status=essay_status)
            requested=getattr(args,"part",None)
            if not missing and not requested:
                return {**coaching,"status":"drafts_submitted","writing":writing,"formal_write_count":0}
            first=requested or missing[0]
            if native_lesson:
                from english_pipeline.evening_feedback import writing_prompt
                task=next(t for t in tasks if t["part"]==first)
                coaching["current_prompt"]=writing_prompt(repo,task["year"],first,"I")
                if missing:
                    open_essay(repo,key,day,tasks,first,coaching["current_prompt"])
                if missing and plan.get("essay_start_rule")=="after_course" and not plan["practice_starts"]:
                    from english_pipeline.writing_plan import record_essay_open
                    record_essay_open(repo, plan["date"])
            if plan.get("large_essay_themes"):
                coaching["after_draft_practice"] = {"parts":["A","B"], "part":first, "coach_entry":"themes day",
                    "when":"本人交卷后，从当天讲义和预测里选贴题场景做改稿或迁移。"}
            return {**coaching,"status":"daily_essay_practice","writing":writing,"first_part":first,
                    "prompt_requests":[{"paper":"I","year":t["year"],"part":t["part"]} for t in tasks],
                    "prompt_entry":"query-writing-prompt","answer_view":"question_only"}
        cursor=plan["study_course"]
        if not cursor:return {**coaching,"status":"course_watch_complete","today":plan["writing_label"]}
        from english_pipeline.guided_points import enabled
        if enabled(root):
            coaching["point_entry"]={"teaching_mode":"guided_course_point","command":"english_writing.py point start",
                                    "when_unknown":"继续视频，把当前老师讲到的一个知识点告诉我。"}
        fields=("unit","playlist","number","title","position")
        playback=plan["resume_course"]
        coaching["resume_course"]={k:playback[k] for k in fields} if playback else None
        coaching["study_course"]={k:cursor[k] for k in fields}
        goal="跟随老师学习"+cursor["title"]+"。"
        if cursor["position"] is not None:
            from english_pipeline.writing_plan import duration
            goal=f'从 {duration(cursor["position"])} 续看《{cursor["title"]}》。'
        request=dict(course="27 考研英语一"+cursor["playlist"],section=cursor["title"],lesson_id="WC27-"+cursor["unit"],
                     goal=goal,task_profile=cursor["task_profile"],source_id=cursor["source_id"],
                     source_sha256=cursor["source_sha256"],pdf_page=cursor["reference_pages"][0],prompt="")
        # Full teaching pages are released separately as the learner reaches them.
        prev=ws.current(root,key) if (ws.folder(root,key)/"current.json").is_file() else None
        if prev and not prev.get("micro") and prev["lesson_id"]==request["lesson_id"] and prev["status"] in ("active","suspended"):
            state=ws.resume(root,key)
        else:
            state=ws.enter(repo,root,key,request,expected=prev["revision"] if prev else None)
        if enabled(root):
            frozen=ws.spec_for(repo,state)
            if frozen.get("points"):
                from english_pipeline.guided_points import begin,state_view
                entry=frozen["points"][0]
                first_point={**entry,"lesson_id":frozen["lesson_id"],"revision":state["revision"],
                             "practice_id":object_sha256([state["attempt_id"],entry["lesson_point_id"]])[:32],
                             "source":{"kind":"registered_lesson","lesson_sha256":state["source_version"]}}
                if entry["target_kind"]!="reading_judgment":
                    # The tutor can author a fitting Chinese variant before the first question is shown.
                    coaching["point_entry"]["start_request"]=first_point
                else:
                    result=begin(repo,root,key,first_point,thread)
                    state=ws.current(root,key)
                    return _present_lesson(repo,root,key,args,state,{**coaching,**result,"point":state_view(state)})
    elif args.action=="preview":
        state=ws.standby(repo,root,key)
    elif args.action=="open":
        request = json.load(sys.stdin)
        state = ws.enter(repo,root,key,request,expected=args.revision)
    elif args.action=="resume":
        state = ws.resume(root,key)
    elif args.action=="update":
        req=json.load(sys.stdin)
        if not args.synthetic and (req.get("stage") in {"guided","review"} or req.get("essay_submissions")):
            from english_pipeline.writing_sessions import essay_progress
            from english_pipeline.writing_workflow import active_context
            if req.get("essay_submissions"):
                active_context(repo,repo/"intake",phase="open_assessment",sentence_practice=False)
            progress=essay_progress(repo,key,req.get("essay_submissions",[]))
            if progress and progress["status"] != "ready_for_feedback":
                raise ValidationError("independent first drafts required: "+", ".join(progress["missing_parts"]))
        optional = {k:req[k] for k in ("review_drafts","question_vocabulary","draft_source") if k in req}
        basis = None
        if not args.synthetic and any(n.get("corrections") for n in req.get("notes",[])):
            from english_pipeline.writing_workflow import correction_context, checked_correction_basis
            basis = correction_context(repo,repo/"intake",ws.current(root,key),args.revision,req["notes"])
        elif not args.synthetic and any(d.get("id") in {"first","rewrite"} for d in req.get("review_drafts") or []):
            from english_pipeline.writing_workflow import active_context
            current=ws.current(root,key)
            if current["revision"]!=args.revision:
                raise ValidationError("revision_conflict")
            coaching["lesson_context"]=active_context(repo,repo/"intake",phase="after_attempt",
                source=source_id(ws.spec_for(repo,current)),unit=current["lesson_id"],sentence_practice=False)
        state=ws.update(repo,root,key,args.revision,req["stage"],req.get("notes",[]),page_permission=req.get("page_permission"),
                        practice=req.get("practice"),reading_variant=req.get("reading_variant"),training_chart=req.get("training_chart"),
                        **optional)
        if basis is not None:
            coaching["correction_basis"] = checked_correction_basis(basis,state)
        result={**coaching,"saved":metadata(state),"display":deliver(root,key,state,not getattr(args,"update_only",False))}
        if state.get("correction_evidence") and any(note.get("corrections") for note in req.get("notes", [])):
            result["correction_evidence"] = state["correction_evidence"]
        result["figures"] = [{"sentence":n,"figure":note["figure"]} for n,note in enumerate(state.get("notes",[]),1)
                             if note.get("figure")]
        if state.get("reading_target"):
            result["prompt_zh"]=state["practice"]["prompt"]
            target = state["reading_target"]
            if target.get("theme_items"):
                result["theme_item_ids"] = [item["id"] for item in target["theme_items"]]
            if target.get("prediction_id"):
                result["prediction_id"] = target["prediction_id"]
            if state.get("training_chart"):
                result["chart_id"]=state["training_chart"]["id"]
        elif state["stage"]=="guided" and state["notes"] and "corrections" in state["notes"][0]:
            result["chat_feedback_instruction"]="按本人作答判断本点。已达到目标，在聊天明确说本轮过关、可以进入下一个点。仍有缺口，当轮给一道针对该处的中文让本人译成英文，等待改句。"
        elif state["stage"]=="guided":
            lesson = ws.spec_for(repo, state)
            if lesson["task_profile"] in {"kaoyan_i_chart", "kaoyan_i_argument"} or lesson["lesson_id"].startswith("WC27-B"):
                result["reading_variant_status"] = (
                    "出大作文新题先运行 english_writing.py themes day，依本日预测方向和对应主题词选具体情境，"
                    "从 template_bank 取能说明题意的本人写法、阅读配词和已学用法。订正先保留原句骨架。"
                    "作文题面、图式取 2020–2026 年。用 reading_variant 提交讲义词条和备课句。"
                )
            else:
                result["reading_variant_status"] = "小作文仿写从 themes day 取现行预测的 part_a 与贴题主题词，按收件人和题干任务写。用 reading_variant 绑定 prediction_id、theme_items 和备课句。"
        return result
    elif args.action in {"events","ack"}:
        return {**coaching,**ws.actions(root,key,ack=getattr(args,"action_id",None),coach_read=args.action=="events")}
    elif args.action=="readback":
        return readback(repo,root,key,args.writer_receipt)
    elif args.action=="capture":
        return close_unit(repo,root,key,args)
    elif args.action=="exit":
        ws.pause(root,key)
        return {**coaching,**call_owner("exit",{"entity_key":key})}
    else:
        raise ValidationError("unknown writing action")
    return _present_lesson(repo,root,key,args,state,coaching)


def main():
    if sys.argv[1:2]==["charts"]:
        from english_pipeline.writing_charts import main as chart_main
        key="WRITING-"+object_sha256(os.getenv("CODEX_THREAD_ID",""))[:24]
        try:
            print(json.dumps(chart_main(REPO,RUNTIME,key,sys.argv[2:]),ensure_ascii=False,indent=2))
            return 0
        except (OSError,ValueError,PipelineError) as exc:
            print(json.dumps({"status":"unavailable","detail":str(exc)},ensure_ascii=False))
            return 1
    if sys.argv[1:2] in (["common"], ["themes"]):
        if sys.argv[1] == "themes":
            from english_pipeline.writing_themes import main as command
        else:
            from english_pipeline.writing_common import main as command
        try:
            result=command(REPO,sys.argv[2:])
            print(json.dumps(result,ensure_ascii=False,indent=2))
            return int(isinstance(result,dict) and result.get("ok") is False)
        except (OSError,KeyError,TypeError,ValueError,PipelineError) as exc:
            print(json.dumps({"status":"unavailable","detail":str(exc)},ensure_ascii=False))
            return 1
    if sys.argv[1:2]==["point"]:
        from english_pipeline.guided_point_cli import main as point_main
        return point_main(sys.argv[2:])
    if sys.argv[1:2]==["micro"]:
        from english_pipeline.writing_practice_cli import main as micro_main
        return micro_main(sys.argv[2:])
    if sys.argv[1:2]==["memory"]:
        return _run_memory()
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--synthetic",action="store_true",help="isolated UI QA, native Capture disabled")
    sub=p.add_subparsers(dest="action",required=True)
    for name in ("open","resume","preview","start-today"):
        a=sub.add_parser(name);a.add_argument("--chat-id",type=int);a.add_argument("--chat-title")
        a.add_argument("--video-id",type=int);a.add_argument("--revision",type=int)
    sub.choices["start-today"].add_argument("--part",choices=["A","B"])
    u=sub.add_parser("update");u.add_argument("--revision",type=int,required=True)
    u.add_argument("--update-only",action="store_true",help="Update without selecting the writing page")
    for n in ("exit","status","events","template"):sub.add_parser(n)
    sub.add_parser("submit",help="Bind complete first drafts to the opened daily papers",
        description="stdin essay_submissions entries need part, message_id, original_sha256, complete=true, "
                    "hint_dependence=none. Include quote + offset for separate drafts in one message, or "
                    "attachment_sha256 and verification=checked_original for reviewed handwriting.")
    sub.add_parser("ack").add_argument("action_id")
    sub.add_parser("readback").add_argument("--writer-receipt",type=Path,required=True)
    c=sub.add_parser("capture");c.add_argument("--start-line",type=int,required=True);c.add_argument("--end-line",type=int,required=True)
    c.add_argument("--turn-id",action="append",default=[])
    sub.add_parser("today").add_argument("--date",help="Preview an ISO calendar date without advancing progress")
    mark=sub.add_parser("bookmark");mark.add_argument("unit");mark.add_argument("state",choices=["paused","watched"])
    mark.add_argument("--quote",required=True);mark.add_argument("--position",type=int,help="actual paused second")
    mark.add_argument("--playlist-complete",action="store_true",help="本人明确确认这一整套视频已看完")
    links=sub.add_parser("links");links.add_argument("--asset-id");links.add_argument("--source-id");links.add_argument("--unit")
    page=sub.add_parser("page");page.add_argument("source");page.add_argument("page",type=int);page.add_argument("--edition",default=EDITION)
    args=p.parse_args()
    try:
        value=run(args);print(json.dumps(value,ensure_ascii=False,indent=2))
        return int(value.get("display",{}).get("status") in ("unavailable","pending"))
    except (OSError,KeyError,TypeError,ValueError,PipelineError,subprocess.SubprocessError) as exc:
        print(json.dumps({"status":"pending","detail":str(exc)},ensure_ascii=False));return 1
if __name__=="__main__":
    raise SystemExit(main())
