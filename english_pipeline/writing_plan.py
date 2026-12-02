"""Read the dated exam plan, classroom progress and separately reported playback position."""
from datetime import date, datetime
from pathlib import Path

from .util import LOCAL_ZONE, atomic_write_json, exclusive_lock, load_json, object_sha256, parse_iso_date
from .writing_materials import COURSE, require

PLAN = COURSE / "考前逐日计划.json"
BOOKMARKS = Path("intake/views/course-playback/2026-english-writing.json")

def duration(seconds):
    return f"{seconds//3600}:{seconds%3600//60:02d}:{seconds%60:02d}" if seconds >= 3600 else f"{seconds//60}:{seconds%60:02d}"

def brief(writing, lessons):
    if writing.get("course_label"):
        return writing["course_label"]
    if writing["mode"] != "course":
        if "tasks" in writing:
            labels = []
            for item in writing["tasks"]:
                part = "大作文" if item["part"] == "B" else "小作文"
                labels.append(f'{item["year"]} {part}（{item["genre"]}，{item["activity"]}）')
            return " / ".join(labels)
        tag = "闭卷重写" if writing["mode"] == "rewrite" else "真题实写"
        return f'{writing["year"]} 英一大作文 1 篇、小作文 1 篇 · {tag}'
    groups=[]
    for name in ("大作文","小作文"):
        nums=[lessons[k]["number"] for k in writing["lessons"] if lessons[k]["playlist"]==name]
        if nums:
            groups.append(f"{name}第{nums[0]}–{nums[-1]}节" if len(nums)>1 else f"{name}第{nums[0]}节")
    return " → ".join(groups)

def current_plan(repo, day=None):
    plan=load_json(repo/PLAN)
    today=day or datetime.now(LOCAL_ZONE).date()
    if isinstance(today,str):today=date.fromisoformat(today)
    row=next((d for d in plan["days"] if d["date"]==today.isoformat()),None)
    if row is None:
        return {"status":"outside_plan","start":plan["start"],"end":plan["end"],"date":today.isoformat()}
    lessons=plan["lessons"]
    basis = plan.get("revision_basis", {})
    after_course = bool(basis.get("essay_start_rule") == "after_course" and plan.get("post_course_essays")
                        and today.isoformat() >= basis.get("after_course_from", plan["start"]))
    order = list(lessons) if after_course else list(dict.fromkeys(
        k for d in plan["days"] for k in d["writing"].get("lessons", [])))
    path=repo/BOOKMARKS
    progress=load_json(path) if path.exists() else {}
    observations=[o for o in progress.get("observations", []) if parse_iso_date(o["observed_at"]) <= today.isoformat()]
    latest=max(observations,key=lambda x:(x["observed_at"],x["message_id"],x["unit"])) if observations else None
    pos=order.index(latest["unit"]) + (latest["state"]=="watched") if latest else 0
    target=order[pos] if pos<len(order) else None
    cursor=None if not target else {"unit":target,**lessons[target],
          "position":latest["position"] if latest and latest["state"]=="paused" else None}
    study_course = cursor
    checkpoints = [basis.get("classroom_checkpoint"), *(d.get("classroom_checkpoint") for d in plan["days"])]
    checkpoint = max((c for c in checkpoints if c and c["effective_from"] <= today.isoformat()),
                     key=lambda c: (c["effective_from"], c["observed_at"]), default=None)
    if checkpoint:
        observed = datetime.fromisoformat(checkpoint["observed_at"].replace("Z", "+00:00"))
        if not latest or datetime.fromisoformat(latest["observed_at"].replace("Z", "+00:00")) <= observed:
            next_unit = checkpoint["next_unit"]
            study_course = {"unit": next_unit, **lessons[next_unit], "position": None} if next_unit else None
    first_essays = next((d["date"] for d in plan["days"] if d["writing"]["mode"] != "course"), None)
    writing_start = basis.get("writing_start")
    writing_day = None
    if writing_start and today.isoformat() >= writing_start:
        writing_day = (today - date.fromisoformat(writing_start)).days + 1
    writing=row["writing"]
    if after_course:
        watched = {o["unit"] for o in observations if o["state"] == "watched"}
        confirmed = {lessons[o["unit"]]["playlist"] for o in observations if o["state"] == "watched" and o.get("playlist_complete")}
        pending = [k for k in order if k not in watched and lessons[k]["playlist"] not in confirmed]
        first_essays = None
        if pending:
            if not study_course or study_course["unit"] not in pending:
                next_unit = checkpoint.get("next_unit") if checkpoint else None
                if next_unit not in pending:
                    next_unit = pending[0]
                study_course = {"unit": next_unit, **lessons[next_unit], "position": None}
            current_unit = study_course["unit"]
            scheduled = writing.get("lessons", [])
            remaining = [k for k in scheduled if k in pending and order.index(k) >= order.index(current_unit)]
            if not remaining or remaining != scheduled:
                units = remaining or [current_unit]
                writing = dict(mode="course", lessons=units, minutes=writing["minutes"],
                               duration_seconds=sum(lessons[k]["duration_seconds"] for k in units),
                               practice_target="从当前课节续看，两套作文视频学完后开始正式写作。")
        else:
            study_course = None
            opened = progress.get("first_essay_day")
            first_essays = opened if opened and opened <= today.isoformat() else None
            offset = (today - date.fromisoformat(first_essays)).days if first_essays else 0
            writing = plan["post_course_essays"][offset]
        minutes = [row["reading_minutes"][i] + row["specialty_minutes"][i] + writing["minutes"][i] for i in (0,1)]
        row = {**row, "writing": writing, "minutes": minutes}
    play=[dict(unit=k,**lessons[k]) for k in writing.get("lessons",[])]
    for entry in play:
        if entry["unit"] in writing.get("segments",{}):
            start,end=writing["segments"][entry["unit"]]
            entry.update(start_seconds=start,end_seconds=end,planned_duration_seconds=end-start)
    block=row.get("method_video")
    video=None
    if block:
        v=plan["method_videos"][block["key"]]
        url=v["url"]
        if block["start_seconds"]:url+=("&" if "?" in url else "?")+"t="+str(block["start_seconds"])
        video=dict(label=v["label"],uploader=v["up"],url=url,start_seconds=block["start_seconds"],
                   end_seconds=block["end_seconds"],full_duration_seconds=v["duration_seconds"],
                   sequence=block.get("sequence","before"))
    readings = row.get("readings")
    if readings is None:
        readings = [row["reading"]] if row.get("reading") else []
    first_task = "reading" if readings else "writing"
    if writing["mode"] == "course":
        first_task = row.get("first_task", first_task)
    day_row = {**row, "readings": readings, "reading": readings[0] if readings else None,
               "reading_count": len(readings), "reading_question_count": sum(r["questions"] for r in readings),
               "first_task": first_task}
    selection={}
    if row["minor"].get("year") and row["minor"]["section"] in {"C","T","N"}:
        year=row["minor"]["year"]
        part={"C":"section1","T":"section2-part-c","N":"section2-part-b"}[row["minor"]["section"]]
        original=plan.get("original_papers",{}).get(str(year),{})
        selection=dict(paper_id=f"{year}-I",section=part,questions=row["minor"]["questions"],
                       pdf=original.get("pdf"),sha256=original.get("sha256"),
                       physical_page=original.get("verified_heading_pages",{}).get(part))
        if original.get("native_html"):
            selection.update(native_html=original["native_html"], native_html_sha256=original["native_html_sha256"],
                             question_url=original["section_urls"][part])
    if video:
        video["published_date"] = v.get("date_published")
        video["lesson_paper_year"] = v.get("lesson_paper_year")
        if block.get("if_unfinished_since"):
            video["if_unfinished_since"] = block["if_unfinished_since"]
    from .writing_themes import scheduled
    from . import writing_forecast
    theme_plan = scheduled(plan, today, writing_forecast.load(repo))
    if theme_plan:
        day_row["large_essay_themes"] = theme_plan
    return dict(status="planned",version=plan["version"],**day_row,today_method=video,exercise_source=selection,writing_label=brief(writing,lessons),
                planned_lectures=play,resume_course=cursor,last_bookmark=latest,
                study_course=study_course, writing_day=writing_day, practice_starts=first_essays, essay_start_rule=basis.get("essay_start_rule"),
                practice_parts=["B","A"] if writing["mode"]!="course" else [])

def record_essay_open(repo, day):
    """Anchor the paper sequence on its first real prompt, independently of course completion."""
    path = repo / BOOKMARKS
    with exclusive_lock(path.with_suffix(".lock")):
        progress = load_json(path)
        if not progress.get("first_essay_day"):
            progress["first_essay_day"] = day
            atomic_write_json(path, progress)

def record_bookmark(repo, unit, state, quote, position=None, playlist_complete=False):
    from .expression_receipts import Conversation, live_session, event_ref
    session=live_session(None)
    message=Conversation(session).current_user()
    require(isinstance(quote,str) and quote.strip() and quote in message["content"],"course bookmark requires the learner's exact report")
    plan=load_json(repo/PLAN)
    require(unit in plan["lessons"] and state in {"paused","watched"},"invalid course bookmark")
    if position is not None:
        require(type(position) is int and 0<=position<=plan["lessons"][unit]["duration_seconds"],"invalid observed position")
    ref=event_ref(message)
    row=dict(unit=unit,state=state,position=position,quote=quote,observed_at=message["created_at"],session_id=session,**ref)
    if playlist_complete:
        group = plan["lessons"][unit]["playlist"]
        last = max((k for k in plan["lessons"] if plan["lessons"][k]["playlist"] == group),
                   key=lambda k: plan["lessons"][k]["number"])
        require(unit == last and state == "watched", "整套看完的自述应绑定该套视频的最后一节")
        row["playlist_complete"] = True
    path=repo/BOOKMARKS
    with exclusive_lock(path.with_suffix(".lock")):
        saved=load_json(path) if path.exists() else {"role":"course_position_self_report","observations":[]}
        same=[x for x in saved["observations"] if (x["session_id"],x["message_id"],x["unit"])==(session,ref["message_id"],unit)]
        if same:
            require(len(same) == 1 and {k:v for k,v in same[0].items() if k != "playlist_complete"} ==
                    {k:v for k,v in row.items() if k != "playlist_complete"}, "bookmark conflicts with the same original report")
            if playlist_complete and not same[0].get("playlist_complete"):
                same[0]["playlist_complete"] = True
                atomic_write_json(path,saved)
            row = same[0]
        else:
            saved["observations"].append(row)
            atomic_write_json(path,saved)
    return {"cursor":row,"formal_write_count":0}

def screen_plan(repo):
    if not (repo/PLAN).exists():return None
    state=current_plan(repo)
    if state["status"]!="planned":return None
    w=state["writing"]
    section=f'第 {state["day"]} 天 · {state["date"][5:]}'
    if state["writing_day"] is not None:
        section=f'作文第 {state["writing_day"]} 天 · {state["date"][5:]}'
    if w["mode"]=="course":
        c=state["study_course"]
        goal=f'从{c["playlist"]}第 {c["number"]} 节《{c["title"]}》开始。' if c else "课程已走到最后一节，按当天实际进度安排练习。"
        if c and c["position"] is not None:goal=f'续看{c["playlist"]}第 {c["number"]} 节，从 {duration(c["position"])} 接起。'
        def time_label(x):
            if "start_seconds" in x:
                return f'{duration(x["start_seconds"])}–{duration(x["end_seconds"])}'
            return duration(x["duration_seconds"])
        body="\n".join(f'{x["playlist"]} {x["number"]}　{x["title"]}　{time_label(x)}' for x in state["planned_lectures"])
        if w.get("practice_target"):
            body += "\n" + w["practice_target"]
        cards=[dict(id="plan-course",title="今天的课 · "+duration(w["duration_seconds"]),body=body)]
    else:
        goal=state["writing_label"]
        cards=[dict(id="plan-essays",title="先写大作文，再写小作文",body="大作文 30–35 分钟，小作文 15–20 分钟。两篇写完留 10 分钟核任务、改写一处。")]
        if w.get("lessons") and w.get("practice_target"):
            cards.append(dict(id="plan-course",title="当天补的作文课",body=w["practice_target"]))
    reading_rows = [f'英一 {r["year"]} Text {r["text"]}（{r["questions"]} 题）' for r in state["readings"]]
    reading_line = "、".join(reading_rows) if reading_rows else "今天阅读休息"
    method=state.get("today_method")
    description=state["minor"]["label"].rstrip("。")+"。"
    if method:
        span = duration(method["start_seconds"])+"–"+duration(method["end_seconds"])
        issued = method.get("published_date")
        clip = method["label"]+"（"+(issued+" 发布，" if issued else "")+span+"）"
        if method["sequence"] == "after":
            description += "\n交卷后看"+clip+"。"
        else:
            instruction = "如尚未看过，先看" if method.get("if_unfinished_since") else "先看"
            description = instruction+clip+"。\n配套练习　"+description
    card=dict(id="plan-english",title="今天的阅读和专项",body=reading_line+"。\n"+description)
    if method:card.update(href=method["url"],link_label="打开今天的 B 站方法课")
    cards.append(card)
    return dict(section=section,goal=goal,cards=cards,date=state["date"],fingerprint=object_sha256([state["date"],goal,cards]))
