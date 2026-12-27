"""The writing display stores lesson position and UI requests, never learner outcomes."""
from __future__ import annotations

import re
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

from .article_workspace import metadata
from . import writing_card_evidence as evidence
from .util import atomic_write_bytes, atomic_write_json, exclusive_lock, load_json, object_sha256, file_sha256, utc_now
from .writing_contract import TASKS, VERSION, lesson, source_id
from .writing_materials import COURSE, EDITION, edition_path, inside, lines, require

KEY = re.compile(r"(?:SYN-)?WRITING-[a-f0-9]{24}")
STAGES = {"course":"跟课", "attempt":"独立练习", "guided":"提示与修订", "review":"本节回看"}
ACTIVE = "active"
CHART_TASKS = {
    "p1": "请自己选择要概括的特征和数据，写出图表描述的第一段。",
    "p2": "请围绕图中的一个现象，自选理由，写出第二段。",
    "p3": "请结合原图，自选结论或建议，写出第三段。",
    "essay": "请自行选择要点和数据，完成本题整篇作文。",
}

def folder(root, key):
    require(KEY.fullmatch(key), "invalid writing session")
    return root / "writing" / key

def lesson_file(repo, sha):
    require(re.fullmatch(r"[0-9a-f]{64}", sha), "invalid lesson hash")
    return repo / COURSE / "lessons" / (sha + ".json")

def current(root, key):
    state = load_json(folder(root, key) / "current.json")
    require(state["entity_key"] == key, "wrong writing session")
    return state

def spec_for(repo, state):
    spec = load_json(lesson_file(repo, state["source_version"]))
    require(object_sha256(spec) == state["source_version"], "course lesson changed")
    return spec

def commit(directory, state):
    # Retain the exact tutor projection at each revision for later native Capture.
    state = {**state,"issued_at":utc_now()}
    revision_file = directory / "revisions" / f'{state["revision"]}.json'
    if revision_file.is_file():
        pending = load_json(revision_file)
        require(pending["entity_key"]==state["entity_key"] and pending["revision"]==state["revision"],"revision identity mismatch")
        # Finish a pointer update interrupted after the immutable revision was saved.
        atomic_write_json(directory/"current.json", pending)
        if pending.get("micro") and state.get("micro"):
            previous=pending["micro"]["events"]
            incoming=state["micro"]["events"]
            if (previous and incoming and previous[-1]["request_sha256"]==incoming[-1]["request_sha256"]
                    or not previous and not incoming and pending["source_version"]==state["source_version"]):
                return pending
        require({k:v for k,v in pending.items() if k!="issued_at"}=={k:v for k,v in state.items() if k!="issued_at"},
                "recovered saved revision; retry on its current version")
        return pending
    atomic_write_json(revision_file, state)
    atomic_write_json(directory / "current.json", state)
    return state

def standby(repo, root, key, *, incomplete_open=False):
    directory = folder(root,key)
    path = edition_path(repo, EDITION)
    catalog = load_json(path) if path.is_file() else None
    version = catalog["source_manifest_sha256"] if catalog is not None else object_sha256({"edition": EDITION, "available": False})
    from .writing_plan import screen_plan
    schedule=screen_plan(repo)
    with exclusive_lock(directory/"display.lock"):
        old = current(root,key) if (directory/"current.json").exists() else None
        if incomplete_open and old:
            require(old["status"] == "standby", "incomplete lesson cannot replace an existing course")
            return old
        if old and old["status"]=="standby":
            if old.get("schedule")==schedule and old["source_version"]==version:return old
            return commit(directory,{**old,"revision":old["revision"]+1,"schedule":schedule,"source_version":version})
        require(not old or old["status"] in {"closed","standby_closed"}, "resume the existing course instead")
        return commit(directory, dict(entity_key=key, revision=1 if not old else old["revision"]+1,
            source_version=version,attempt_id=uuid4().hex,access_epoch=uuid4().hex,
            status="standby",lesson_id="COURSE-STANDBY",stage="standby",schedule=schedule))

def pause(root,key):
    directory=folder(root,key)
    with exclusive_lock(directory/"display.lock"):
        s=current(root,key)
        if s["status"] not in {ACTIVE,"standby"}:return s
        return commit(directory,{**s,"status":"suspended" if s["status"]==ACTIVE else "standby_closed",
                                 "access_epoch":uuid4().hex,"revision":s["revision"]+1})

def resume(root,key):
    directory=folder(root,key)
    with exclusive_lock(directory/"display.lock"):
        s=current(root,key)
        if s["status"] in {ACTIVE,"standby"}:return s
        require(s["status"] in {"suspended","standby_closed"},"course session unavailable")
        return commit(directory,{**s,"status":ACTIVE if s["status"]=="suspended" else "standby",
                                 "access_epoch":uuid4().hex,"revision":s["revision"]+1})

def release_page(repo, root, spec, permission):
    if permission is None:return None
    require(permission in {"lesson_page","worked_example"},"unknown page permission")
    src=spec["source"]
    require(src.get("source_kind")!="video","video-only point has no PDF page to release")
    if src["role"]=="worked_examples_with_answers":
        require(permission=="worked_example","full worked page requires its specific release")
    catalog=load_json(edition_path(repo,src["edition"]))
    bundle=Path(catalog["bundle"]).resolve(strict=True)
    record=next(r for r in lines(inside(bundle,"indexes/pages.jsonl")) if r["source_id"]==src["source_id"] and r["pdf_page"]==src["pdf_page"])
    require(record["source_sha256"]==src["sha256"],"course page edition changed")
    original=inside(bundle,record["page_image_path"])
    require(file_sha256(original)==record["page_image_sha256"],"changed course page image")
    target=root/"writing-pages"/(record["page_image_sha256"]+".webp")
    if not target.exists():atomic_write_bytes(target,original.read_bytes())
    require(file_sha256(target)==record["page_image_sha256"],"hot page hash mismatch")
    return {"sha256":record["page_image_sha256"],"permission":permission}

def page_bytes(root,key,epoch,sha):
    s=current(root,key)
    require(s["status"]==ACTIVE and s["stage"]!="attempt" and s["access_epoch"]==epoch and
            (s.get("page_release") or {}).get("sha256")==sha and re.fullmatch(r"[0-9a-f]{64}",sha),"scope_expired")
    path=root/"writing-pages"/(sha+".webp")
    require(file_sha256(path)==sha,"course image integrity failure")
    return path.read_bytes()

def enter(repo, root, key, request, *, expected=None):
    require(isinstance(request, dict), "invalid writing lesson")
    required = ("course", "section", "goal", "task_profile", "source_id", "lesson_id")
    material = request.get("video_material") if "video_material" in request else request
    fields = ("path", "sha256") if "video_material" in request else ("source_sha256", "pdf_page")
    def missing(data, names):
        return any(data.get(k) is None or isinstance(data[k], str) and not data[k].strip() for k in names)
    if missing(request, required) or material is None or isinstance(material, dict) and missing(material, fields):
        # Check the current lesson under the same lock as the first standby write.
        return standby(repo, root, key, incomplete_open=True)
    require(isinstance(material, dict), "invalid lesson source")
    spec = lesson(repo, request)
    sha = object_sha256(spec)
    directory = folder(root, key)
    with exclusive_lock(directory / "display.lock"):
        prev = current(root, key) if (directory / "current.json").exists() else None
        if prev and prev["source_version"] == sha and prev["status"] == ACTIVE:
            return prev
        if prev and prev["status"] not in {"standby","standby_closed"}:
            require(expected == prev["revision"], "revision_conflict")
        path = lesson_file(repo, sha)
        if path.exists():
            require(load_json(path) == spec, "immutable lesson mismatch")
        else:
            atomic_write_json(path, spec)
        return commit(directory, dict(entity_key=key, revision=1 if not prev else prev["revision"]+1,
            source_version=sha, attempt_id=uuid4().hex, access_epoch=uuid4().hex, status=ACTIVE,
            lesson_id=spec["lesson_id"], stage="course", notes=[], templates=[], started_at=utc_now(),
            page_release=release_page(repo,root,spec,request.get("page_permission"))))

def update(repo, root, key, expected, stage, notes, *, page_permission=None, practice=None,
           reading_variant=None, training_chart=None, review_drafts=None, question_vocabulary=None, draft_source=None):
    directory = folder(root, key)
    chart_lock = exclusive_lock(root/"writing-chart.lock") if training_chart is not None else nullcontext()
    with chart_lock, exclusive_lock(directory / "display.lock"):
        s = current(root,key)
        require(s["revision"] == expected and s["status"] == ACTIVE, "revision_conflict")
        require(not s.get("micro"), "use version-bound short writing feedback for this task")
        require(stage in STAGES and isinstance(notes, list), "invalid writing stage or note")
        teaching = stage in {"guided", "review"} and reading_variant is None
        require(teaching or not notes and review_drafts is None and question_vocabulary is None and draft_source is None,
                "an exercise cannot include feedback, suggested vocabulary or draft material")
        require(page_permission is None or stage != "attempt" and reading_variant is None,
                "practice cannot include a teaching page")
        spec = spec_for(repo, s)
        task = s.get("practice") or {"phase": "first_draft", "prompt": spec["prompt"]}
        if practice is not None:
            require(stage == "attempt" and isinstance(practice, dict) and set(practice) == {"phase", "prompt"}
                    and practice["phase"] in {"first_draft", "transfer"} and isinstance(practice["prompt"], str)
                    and practice["prompt"].strip(), "invalid practice task")
            require(practice["phase"] != "transfer" or practice["prompt"] != spec["prompt"],
                    "transfer requires a new context")
        # A changed assignment revokes both the last question and its private preparation.
        previous_target = s.pop("reading_target", None)
        if previous_target and "assigned_target" not in s:
            s["assigned_target"] = {k: previous_target[k] for k in ("theme_items", "prediction_id") if k in previous_target}
            prior_chart = s.get("training_chart", {})
            if prior_chart.get("purpose") in CHART_TASKS:
                s["chart_offer"] = {"at": s["issued_at"], "chart_id": prior_chart["id"],
                                    "purpose": prior_chart["purpose"], "revision": s["revision"]}
        if reading_variant is not None or practice is not None and practice != task:
            s.pop("assigned_target", None)
            s.pop("chart_offer", None)
            s.pop("chart_draft_receipt", None)
            if training_chart is None:
                s.pop("training_chart", None)
        if practice is not None:
            task = practice
        if reading_variant is not None:
            from .reading_to_writing import bind_variant
            require(stage == "guided" and practice is None and task["phase"] != "transfer",
                    "use reading substitutions in a guided course exercise")
            require(isinstance(reading_variant, dict) and "targets" in reading_variant,
                    "cite the Chinese wording for each reading substitution")
            prompt, target = bind_variant(repo, reading_variant, "function")
            s["reading_target"] = target
            s["assigned_target"] = {k: target[k] for k in ("theme_items", "prediction_id") if k in target}
            task = {"phase": "first_draft", "prompt": prompt}
        if training_chart is not None:
            from .writing_charts import prepare
            require(reading_variant is not None, "bind the chart to this exercise")
            chart = prepare(repo, root, key, training_chart, s.get("training_chart"),
                            reading_target=s["reading_target"])
            s["training_chart"] = chart
            # A privately prepared translation can select the answer. Independent tasks use only the scope.
            if chart["purpose"] in CHART_TASKS:
                task["prompt"] = CHART_TASKS[chart["purpose"]]
                s["chart_offer"] = {"at": utc_now(), "chart_id": chart["id"], "purpose": chart["purpose"],
                                    "revision": expected + 1}
        require(stage != "attempt" or task["prompt"].strip(), "independent practice needs the complete prompt")
        awaiting_chart = s.get("chart_offer") and not s.get("chart_draft_receipt")
        if awaiting_chart:
            require(stage != "course", "the independent chart task is still open")
        require(draft_source is None or awaiting_chart, "no chart submission to verify")
        if teaching:
            limit = 24 if (s.get("training_chart") or {}).get("purpose") == "essay" else 8
            require(len(notes) <= limit, "too many writing notes in one update")
            prior = s.get("review_drafts", [])
            drafts = evidence.merge_drafts(spec, prior, review_drafts)
            if awaiting_chart and (notes or drafts or stage == "review" or question_vocabulary or draft_source or page_permission):
                s["chart_draft_receipt"] = evidence.chart_submission(s, notes, drafts, draft_source)
            changed = {d["id"] for d in prior if d not in drafts}
            existing = [n for n in s["notes"] if n.get("draft_id") not in changed]
            notes = evidence.merge_notes(repo, root, directory, spec, existing, notes, drafts, expected + 1)
            s["review_drafts"] = drafts
            if question_vocabulary is not None:
                s["question_vocabulary"] = evidence.question_vocabulary(repo, s.get("assigned_target"), question_vocabulary)
            evidence.prepare_evidence(repo, s, spec, notes, f"{key}:{expected + 1}")
        else:
            for field in ("review_drafts", "question_vocabulary", "question_use_review", "material_counts",
                          "correction_evidence"):
                s.pop(field, None)
        page = release_page(repo, root, spec, page_permission)
        templates = template_cards(repo, spec) if stage == "review" else []
        boundary = (practice is not None or reading_variant is not None or stage != s["stage"]
                    or page != s.get("page_release"))
        return commit(directory, {**s, "access_epoch": uuid4().hex if boundary else s["access_epoch"],
            "revision": expected + 1, "stage": stage, "notes": notes, "templates": templates,
            "practice": task, "page_release": page, "status": ACTIVE})

def template_cards(repo, spec):
    path = repo / "intake" / "writing-view" / "current.json"
    if not path.exists():
        return []
    view = load_json(path)
    return [r for r in view["modules"] if r["asset_id"] in spec["assets"] and r["task_profile"] == spec["task_profile"]
            and r["source_id"] == source_id(spec)]


def _chart_card(chart, *, question_only):
    from .writing_charts import chart_card
    card = chart_card(chart)  # Keep the original chart and lesson validation in both views.
    if question_only and not chart.get("source_id"):
        # Lesson targets and forecast titles can give away the intended comparison.
        card["body"] = chart.get("source_label") or "自拟练习图 · " + chart["theme"]
        if not chart.get("source_label") and chart.get("prototype"):
            card["body"] += " · 真题原型 " + chart["prototype"]
    return card


def projection(repo, root, key, *, meta_only=False):
    s = current(root, key)
    require(s["status"] in {ACTIVE,"standby"}, "scope_expired")
    meta = {**metadata(s), "presentation_profile":"english_writing", "focus_anchors":[]}
    if s.get("micro"):
        if meta_only:
            return meta
        from .writing_practice import projection as practice_projection
        projected = practice_projection(repo,root,s,meta)
        if s.get("training_chart"):
            public = projected["micro"]
            guided = public.get("guided") or {}
            asking = not public["drafts"] or guided.get("status") == "needs_practice"
            projected["cards"].append(_chart_card(s["training_chart"], question_only=asking))
        return projected
    if s["status"]=="standby":
        meta["writing_standby"]=True
        if meta_only:return meta
        today=s.get("schedule") or {}
        path = edition_path(repo, EDITION)
        catalog = load_json(path) if path.is_file() else {"sources": {}}
        return {**meta, "schema":VERSION,"session_id":key,"lesson_id":s["lesson_id"],"stage":"standby","stage_label":"待开课",
                "course":"考研英语一 · 写作","section":today.get("section","作文随课资料"),"goal":today.get("goal","开课后，这里跟随老师正在讲的小节。"),
                "source":None,"video":None,"cards":today.get("cards",[]),"inventory":[{"id":k,"name":v["filename"],"pages":v["pages"]}
                    for k,v in catalog["sources"].items()]}
    spec = spec_for(repo,s)
    src = spec["source"]
    chart = s.get("training_chart")
    question_only = s["stage"] == "attempt" or "reading_target" in s or (
        s["stage"] == "guided" and "assigned_target" in s and not s["notes"] and not s.get("chart_draft_receipt"))
    if not question_only and s["stage"] in {"guided", "review"}:
        evidence.verify_templates(repo, s["notes"])
    if meta_only:
        return meta
    cards = [_chart_card(chart, question_only=question_only)] if chart else []
    if question_only:
        # The ordinary guided projection may contain answers. An offer is a task-only view.
        task = s.get("practice") or {"phase": "first_draft", "prompt": spec["prompt"]}
        prompt = CHART_TASKS.get((chart or {}).get("purpose"), task["prompt"])
        cards.append({"id": "task", "title": "题目" if not chart else "本轮练写", "body": prompt})
        return {**meta, "schema": VERSION, "session_id": key,
                "lesson_id": s["attempt_id"] if task["phase"] == "transfer" else spec["lesson_id"],
                "course": "考研英语一", "section": "写作练习", "goal": "", "source": None, "video": None,
                "stage": s["stage"], "stage_label": STAGES[s["stage"]], "cards": cards}
    result = {**meta, "schema":VERSION, "session_id":key, "lesson_id":spec["lesson_id"], "course":spec["course"],
              "section":spec["section"], "goal":spec["goal"], "stage":s["stage"], "stage_label":STAGES[s["stage"]],
              "source":{k:src[k] for k in ("filename","sha256","pdf_page","source_id")},
              "video":spec["video"], "cards":cards}
    if s.get("page_release"):
        result["page_image"] = s["page_release"]["sha256"]
    if s["stage"] == "course":
        cards.append({"id": "task", "title": TASKS[spec["task_profile"]][0], "body": spec["task_constraint"]})
        return result
    note_cards = evidence.project_notes(s)
    if s.get("review_drafts"):
        result["review_drafts"] = s["review_drafts"]
    if s.get("question_vocabulary"):
        result["question_vocabulary"] = s["question_vocabulary"]
        lines = []
        for term in s["question_vocabulary"]["items"]:
            hits, texts = term["exact_hits"], term["exact_texts"]
            counts = f"{hits} hits in {texts} texts" if None not in (hits, texts) else "Unverified"
            lines.append(f'{term["en"]} · {term["zh"]} · {term["label"]} · {counts}')
        cards.append({"id": "question-vocabulary", "title": "Reading A · English I (2010–2026) · Exact forms",
                      "body": "\n".join(lines)})
    if s["stage"] == "review":
        pending = evidence.attach_templates(s, note_cards)
        if pending:
            result["templates_awaiting_diagrams"] = pending
    cards.extend(note_cards)
    # A focused correction should not open any unrelated lesson examples.
    if s["stage"] == "guided" and any(n.get("corrections") for n in note_cards):
        return result
    for ident, asset in spec["assets"].items():
        fields = (asset["collocation"], asset["function"], asset.get("usage", ""), asset.get("restriction", ""))
        counts = s.get("material_counts", {})
        cards.append({"id": ident, "title": asset["lemma"] + " · " + asset["sense"],
                      "body": "\n".join(fields).strip(),
                      "reading_evidence": [counts[v] for v in (asset["lemma"], asset["collocation"]) if v in counts]})
        for link in asset["reading_sources"]:
            cards.append({"id": ident + "-" + link["source_id"] + "-" + link["unit_id"],
                          "title": link["reference_id"] + " · " + link["unit_id"], "body": link["sentence"]})
    return result

def actions(root, key, *, posted=None, ack=None, coach_read=False):
    directory = folder(root,key)
    with exclusive_lock(directory / "display.lock"):
        s = current(root,key)
        require(s["status"] == ACTIVE,"scope_expired")
        path = directory / "actions.json"
        ledger = load_json(path) if path.exists() else {"actions": []}
        rows = ledger["actions"]
        transfer = s["stage"] == "attempt" and (s.get("practice") or {}).get("phase") == "transfer"
        scope = dict(session_id=key, lesson_id=s["attempt_id"] if transfer else s["lesson_id"],
                     payload_revision=s["revision"], access_epoch=s["access_epoch"])
        eligible = [r for r in rows if all(r.get(k)==v for k,v in scope.items())]
        require(sum((posted is not None, ack is not None, bool(coach_read))) <= 1, "conflicting action modes")
        if posted is not None:
            require(isinstance(posted,dict) and set(posted)==set(scope)|{"action_id","kind"}
                    and isinstance(posted["action_id"],str) and re.fullmatch(r"[0-9a-f-]{36}",posted["action_id"])
                    and posted["kind"]=="request_explanation" and all(posted[k]==v for k,v in scope.items()), "stale_or_invalid_action")
            existing = next((r for r in rows if r["action_id"]==posted["action_id"]),None)
            if existing:
                require(existing in eligible,"stale_or_invalid_action")
                return existing
            row = {**posted,"status":"queued"}
            atomic_write_json(path, {**ledger, "actions": [*rows, row]})
            return row
        if ack is not None:
            row = next((r for r in eligible if r["action_id"]==ack),None)
            require(row is not None and (ack in ledger.get("events_read", []) or row["status"] == "coach_read"),
                    "stale_or_unread_action")
            row["status"]="coach_read"
            atomic_write_json(path, ledger)
            return row
        # The reader polls the same route for delivery status. Only CLI events counts as a coach read.
        offered = [r["action_id"] for r in eligible]
        if coach_read and offered != ledger.get("events_read", []):
            atomic_write_json(path, {**ledger, "events_read": offered})
        return {"actions":eligible, **scope}

def rebuild(repo, state_root, receipt):
    """A derived and reproducible view; an empty or unrelated receipt touches nothing."""
    applied = [r for r in receipt["action_results"] if r.get("writing_contract") == VERSION]
    if not applied:
        return None
    from .learning_state import load_learning_events, learning_events_path
    path = state_root / "writing-view/current.json"
    with exclusive_lock(path.with_suffix(".lock")):
        events = load_learning_events(learning_events_path(repo))
        by_id = {r["event_id"]:r for r in events}
        require(all(by_id[r["assigned_id"]]["record_sha256"]==r["learning_event_sha256"] for r in applied), "writer receipt mismatch")
        history, directions, modules, assets = [], {}, {}, {}
        for row in events:
            ev = row["event"]
            w = ev.get("writing")
            if not w:
                continue
            spec = spec_for(repo,{"source_version":w["lesson_sha256"]})
            key = w["asset_id"]
            asset=spec["assets"][key]
            a=assets.setdefault(key,{"identity":{k:asset[k] for k in ("lemma","sense","collocation","function","register")},
                                     "sources":[],"reading_sources":[]})
            for field,items in (("sources",[asset["source"]]),("reading_sources",asset["reading_sources"])):
                for item in items:
                    if item not in a[field]:a[field].append(item)
            evidence = dict(event_id=row["event_id"], outcome=ev["outcome"], hint_dependence=ev["hint_dependence"],
                            phase=w["phase"], matched=bool(w["matched_text"]), source=spec["source"],
                            source_id=ev["source_id"], lesson_id=spec["lesson_id"], task_profile=spec["task_profile"])
            directions.setdefault(key,{}).setdefault(w["direction"],[]).append(evidence)
            if w["template_change"]:
                module_key = (key,spec["task_profile"])
                previous = modules.get(module_key)
                change = w["template_change"]
                if previous and all(previous[k]==v for k,v in change.items()) and previous["hint_dependence"]==ev["hint_dependence"]:
                    continue
                m = {**change,**evidence,"asset_id":key,"version":previous["version"]+1 if previous else 1}
                history.append(m)
                modules[module_key]=m
        result = dict(contract=VERSION, formal_high_water=len(events), assets=assets, directions=directions, modules=list(modules.values()), history=history)
        atomic_write_json(path,result)
        require(load_json(path)==result,"writing view readback failed")
    return dict(contract=VERSION, status="ready", formal_high_water=len(events), view_sha256=object_sha256(result),
                template_revision=len(history), writer_receipt_id=receipt["receipt_id"],
                observations=[{"event_id":r["assigned_id"], **r["writing_binding"]} for r in applied])


def links(repo, *, asset_id=None, source=None, unit=None):
    """Look up either a precise reading location or one sense from writing."""
    require(bool(asset_id) != bool(source and unit),"select an asset or a reading sentence")
    from .writing_plan import registered_review_dates
    calendar = registered_review_dates(repo)
    catalog=load_json(repo/COURSE/"shared-language-assets.json")["assets"]
    index=repo/"intake/writing-view/current.json"
    view=load_json(index) if index.exists() else {}
    assets={r["asset_id"]:{"identity":{k:r[k] for k in ("lemma","sense","collocation","function","register")},
            "sources":[{k:r[k] for k in ("edition","source_id","source_sha256","pdf_page","source_quote","lines")}],
            "reading_sources":list(r["readings"])} for r in catalog}
    for key,stored in view.get("assets",{}).items():
        a=assets.setdefault(key,{"identity":stored["identity"],"sources":[],"reading_sources":[]})
        for field in ("sources","reading_sources"):
            for row in stored[field]:
                if row not in a[field]:a[field].append(row)
    result=[]
    for key,a in assets.items():
        if asset_id and key!=asset_id:continue
        if source and not any(r["source_id"]==source and r["unit_id"]==unit for r in a["reading_sources"]):continue
        directions=view.get("directions",{}).get(key,{})
        relevant, receipts = {}, {}
        enabled = ["reading_recognition", "writing_production"]
        if directions.get("paraphrase_or_summary"):
            enabled.append("paraphrase_or_summary")
        for direction in enabled:
            observations = {}
            for row in directions.get(direction, []):
                observation = {k:row[k] for k in ("event_id","outcome","hint_dependence","phase","matched","task_profile")}
                prior = observations.setdefault(row["event_id"], observation)
                require(prior == observation, "conflicting observations for the same review direction")
            relevant[direction] = list(observations.values())
            # Neither the theme calendar nor a bank-level exclusion binds a plan to this sense and direction.
            receipts[direction] = {"review_key": object_sha256([key, direction]),
                                   "event_ids": list(observations), "plan_status": "unverified",
                                   "readback_sha256": object_sha256([key, direction, relevant[direction]])}
            item = receipts[direction]
            dates = calendar.get(item["review_key"], {})
            matched = sorted(day for day, version in dates.items() if version == item["readback_sha256"])
            if observations and matched:
                item.update(plan_status="scheduled", planned_dates=matched)
        # The ordinary reading route receives locators only. Retrieve published body text through its own scope.
        refs=[{k:v for k,v in r.items() if k!="sentence"} for r in a["reading_sources"]]
        result.append(dict(asset_id=key,**a["identity"],writing_sources=a["sources"],reading_sources=refs,
                           directions=relevant, direction_receipts=receipts))
    return {"contract":VERSION,"assets":result,"empty_direction":"not_observed_in_contract"}
