"""Read the dated exam plan, classroom progress and separately reported playback position."""
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from .util import LOCAL_ZONE, atomic_write_json, exclusive_lock, load_json, object_sha256, parse_iso_date
from .writing_materials import COURSE, require
from .writing_exercises import answers_on, exercise_source, minor_scope, pending_readings

PLAN = COURSE / "考前逐日计划.json"
BOOKMARKS = Path("intake/views/course-playback/2026-english-writing.json")

def duration(seconds):
    return f"{seconds//3600}:{seconds%3600//60:02d}:{seconds%60:02d}" if seconds >= 3600 else f"{seconds//60}:{seconds%60:02d}"

def brief(writing, lessons):
    if writing.get("course_label"):
        return writing["course_label"]
    if writing["mode"] == "complete":
        return "整篇练习日程已结束"
    if writing["mode"] != "course":
        if "tasks" in writing:
            labels = []
            for item in essay_parts(writing):
                part = "大作文" if item["part"] == "B" else "小作文"
                detail = "，".join(item[k] for k in ("genre", "activity") if item.get(k))
                labels.append(f'{item["year"]} {part}' + (f"（{detail}）" if detail else ""))
            return " / ".join(labels)
        tag = "闭卷重写" if writing["mode"] == "rewrite" else "真题实写"
        return f'{writing["year"]} 英一大作文 1 篇、小作文 1 篇 · {tag}'
    groups=[]
    for name in ("大作文","小作文"):
        nums=[lessons[k]["number"] for k in writing["lessons"] if lessons[k]["playlist"]==name]
        if nums:
            groups.append(f"{name}第{nums[0]}–{nums[-1]}节" if len(nums)>1 else f"{name}第{nums[0]}节")
    return " → ".join(groups)

def essay_parts(writing):
    """Use the part's own year, including on mixed-year genre practice days."""
    tasks = writing.get("tasks")
    if tasks is None:
        tasks = [dict(part=part, year=writing.get("year")) for part in ("B", "A")]
    require(isinstance(tasks, list) and len(tasks) == 2
            and all(isinstance(t, dict) and type(t.get("year")) is int and 2020 <= t["year"] <= 2026
                    and t.get("part") in ("A", "B") for t in tasks)
            and tasks[0]["part"] != tasks[1]["part"], "daily practice requires Part A and Part B from 2020–2026")
    return sorted(tasks, key=lambda t: t["part"] != "B")


def _writing_tasks(repo, day, writing, study_course):
    if writing["mode"] == "complete":
        return []
    if writing["mode"] == "course":
        return [] if not study_course else [{"kind":"writing", "unit":study_course["unit"],
                                           "position":study_course["position"]}]
    from .writing_sessions import essay_submissions
    tasks = essay_parts(writing)
    completed = essay_submissions(repo, day, tasks)
    return [dict(kind="writing", part=t["part"], year=t["year"]) for t in tasks if t["part"] not in completed]


def _essay_assignment(repo, snapshot, schedule):
    """Resolve the first unfinished dated pair, keeping its original receipt date."""
    day, first = snapshot["date"], snapshot.get("practice_starts")
    rule = snapshot.get("essay_start_rule")
    calendar = snapshot.get("scheduled_writing", snapshot["writing"])
    if calendar is None:
        calendar = dict(mode="complete", minutes=[0,0], course_label="整篇练习日程已结束")
    if calendar["mode"] == "course":
        return day, calendar, _writing_tasks(repo, day, calendar, snapshot.get("study_course")), "course"
    sequence = []
    if first and rule == "after_course":
        start = date.fromisoformat(first)
        sequence = [((start + timedelta(days=i)).isoformat(), w)
                    for i,w in enumerate(schedule.get("post_course_essays", []))]
    elif first and rule == "fixed_date":
        sequence = [(r["date"], r["writing"]) for r in schedule.get("days", [])
                    if r["writing"]["mode"] not in {"course", "complete"} and r["date"] >= first]
    # Older schedules only have a date cursor. Before the first tracked pair,
    # a missing file says nothing about what the learner did on that day.
    from .writing_sessions import essay_pair_path
    tracked = False
    for index, (due, writing) in enumerate(sequence):
        if due > day:
            break
        pending = _writing_tasks(repo, due, writing, None)
        if not tracked and due < day and len(pending) == 2:
            if not essay_pair_path(repo, due, essay_parts(writing)).is_file():
                continue
        if len(sequence) >= 4 and index < 4:
            require({t["year"] for t in essay_parts(writing)} == {2026-index},
                    "recent essay sequence does not match the four scheduled papers")
        tracked = True
        if pending or due == day:
            return due, writing, pending, "pending" if pending else "complete"
    if calendar["mode"] == "complete":
        return day, calendar, [], "complete" if tracked else "schedule_exhausted"
    pending = _writing_tasks(repo, day, calendar, None)
    return day, calendar, pending, "pending" if pending else "complete"


def due_essay_progress(repo, plan):
    """Use one receipt read for the effective date, task, pending parts and completion status."""
    if not (repo / PLAN).is_file():
        plan = {**plan, "date":plan.get("writing_date", plan["date"]), "scheduled_writing":plan["writing"]}
        return _essay_assignment(repo, plan, {})
    return _essay_assignment(repo, plan, load_json(repo / PLAN))


def due_essays(repo, plan):
    return due_essay_progress(repo, plan)[:2]


def _method_progress(progress, unit, video, day):
    """A calendar slot and an unbound player state are not viewing reports."""
    since = video.get("if_unfinished_since", day)
    reports = []
    for item in progress.get("method_observations", []):
        if (not isinstance(item, dict) or item.get("unit") != unit or item.get("state") not in ("watched", "paused")
                or not all(isinstance(item.get(k), str) and item[k].strip()
                           for k in ("message_id", "session_id", "quote", "observed_at"))):
            continue
        try:
            stamp = datetime.fromisoformat(item["observed_at"].replace("Z", "+00:00"))
        except ValueError:
            continue
        if not stamp.tzinfo or not since <= parse_iso_date(item["observed_at"]) <= day:
            continue
        if item["state"] == "paused":
            position = item.get("position")
            if type(position) is not int or not video["start_seconds"] <= position < video["end_seconds"]:
                continue
        reports.append((stamp, item))
    if not reports:
        return "unconfirmed", None
    latest = max(reports, key=lambda report:report[0])[1]
    return latest["state"], latest.get("position") if latest["state"] == "paused" else None


def _daily_tasks(repo, plan, row, readings, lessons, video, progress):
    day = row["date"]
    scope = minor_scope(row["minor"])
    answers = answers_on(repo, day) if readings or scope else {}
    reading = pending_readings(repo, readings, day, answers)
    minor = []
    if scope:
        completed = answers.get(scope["paper_id"], {})
        scope["questions"] = [n for n in scope["questions"] if n not in completed]
        if scope["questions"]:
            minor.append({"kind":"minor", **scope})
    if video:
        require(video["sequence"] in {"before", "after"}, "unknown method lesson order")
        unit = "method:" + row["method_video"]["key"]
        status, position = _method_progress(progress, unit, video, day)
        video.update(training_paper_year=row["minor"].get("year"), watch_status=status, unit=unit,
                     watched=True if status == "watched" else None, resume_seconds=position)
        if video["sequence"] == "after" and (not scope or minor):
            video.pop("url")
            if not scope:
                minor.append(dict(kind="method", unit=unit, status="awaiting_question_scope"))
        elif status != "watched":
            if position is not None:
                url = plan["method_videos"][row["method_video"]["key"]]["url"]
                video["url"] = url + ("&" if "?" in url else "?") + "t=" + str(position)
            minor.insert(0, dict(kind="method", unit=unit, position=position))
    groups = {"reading":reading, "writing":lessons, "minor":minor}
    preferred = row.get("first_task")
    if preferred in {"method", "specialty"}:
        preferred = "minor"
    order = ([preferred] if preferred in groups else []) + [g for g in groups if g != preferred]
    current = next((groups[g][0] for g in order if groups[g]), None)
    counts = dict(readings=len(reading), reading_questions=sum(len(r["questions"]) for r in reading),
                  writing=len(lessons), specialty_questions=len(scope["questions"]) if scope else 0)
    original = plan.get("original_papers", {}).get(str(row["minor"].get("year")), {})
    selection = exercise_source(repo, original, scope, release=bool(current and current["kind"] == "minor"))
    return current, counts, selection


def _language_reviews(row):
    """Read explicitly registered review receipts only. A theme ID is not a sense."""
    slots = row.get("language_reviews", [])
    require(isinstance(slots, list), "expected a list of language reviews")
    seen = {}
    for item in slots:
        require(isinstance(item, dict) and set(item) == {"review_key", "readback_sha256"}
                and all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)
                        for v in item.values()), "invalid language review identity")
        previous = seen.setdefault(item["review_key"], item)
        require(previous == item, "conflicting language review versions on one day")
    return list(seen.values())


def registered_review_dates(repo):
    """Group identical same-day entries without creating or moving any assignments."""
    path = repo / PLAN
    dates = {}
    if path.is_file():
        rows = load_json(path).get("days", [])
        require(isinstance(rows, list), "invalid study dates")
        for row in rows:
            require(isinstance(row, dict), "invalid study date")
            for slot in _language_reviews(row):
                day = row.get("date")
                try:
                    valid = isinstance(day, str) and date.fromisoformat(day).isoformat() == day
                except ValueError:
                    valid = False
                require(valid, "language review needs its registered study date")
                days = dates.setdefault(slot["review_key"], {})
                revision = slot["readback_sha256"]
                require(days.setdefault(day, revision) == revision,
                        "conflicting language review versions on one day")
    return dates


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
            papers = plan["post_course_essays"]
            writing = papers[offset] if offset < len(papers) else dict(
                mode="complete", minutes=[0,0], course_label="整篇练习日程已结束")
    calendar = writing if writing["mode"] != "complete" else None
    snapshot = dict(date=row["date"], writing=writing, practice_starts=first_essays,
                    essay_start_rule=basis.get("essay_start_rule"), study_course=study_course)
    from .writing_sessions import EssayEvidenceUnavailable
    try:
        writing_date, writing, pending_tasks, essay_status = _essay_assignment(repo, snapshot, plan)
    except EssayEvidenceUnavailable:
        return dict(status="pending", date=row["date"], essay_status="unverified", formal_write_count=0)
    if "reading_minutes" in row and "specialty_minutes" in row and "minutes" in writing:
        base = [row["reading_minutes"][i] + row["specialty_minutes"][i] for i in (0,1)]
        scheduled_minutes = snapshot["writing"].get("minutes", [0,0])
        row = {**row, "scheduled_minutes":[base[i] + scheduled_minutes[i] for i in (0,1)],
               "minutes":[base[i] + writing["minutes"][i] for i in (0,1)]}
    row = {**row, "writing":writing, "writing_date":writing_date, "scheduled_writing":calendar,
           "essay_schedule_exhausted":calendar is None, "essay_status":essay_status,
           "pending_parts":[t["part"] for t in pending_tasks if "part" in t]}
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
                   published_date=v.get("date_published"), lesson_paper_year=v.get("lesson_paper_year"),
                   sequence=block.get("sequence","before"))
        if block.get("if_unfinished_since"):
            video["if_unfinished_since"] = block["if_unfinished_since"]
    readings = row.get("readings")
    if readings is None:
        readings = [row["reading"]] if row.get("reading") else []
    current, counts, selection = _daily_tasks(repo, plan, row, readings, pending_tasks, video, progress)
    first_task = current["kind"] if current else "complete"
    day_row = {**row, "readings": readings, "reading": readings[0] if readings else None,
               "reading_count": len(readings), "reading_question_count": sum(r["questions"] for r in readings),
               "first_task": first_task, "current_task": current, "remaining_counts": counts}
    from .writing_themes import scheduled
    from . import writing_forecast
    if "language_reviews" in row:
        day_row["language_reviews"] = _language_reviews(row)
    theme_plan = scheduled(plan, today, writing_forecast.load(repo))
    if theme_plan:
        day_row["large_essay_themes"] = theme_plan
    status = "post_course_complete" if writing["mode"] == "complete" else "planned"
    return dict(status=status,version=plan["version"],**day_row,today_method=video,exercise_source=selection,writing_label=brief(writing,lessons),
                planned_lectures=play,resume_course=cursor,last_bookmark=latest,
                study_course=study_course, writing_day=writing_day, practice_starts=first_essays, essay_start_rule=basis.get("essay_start_rule"),
                practice_parts=["B","A"] if writing["mode"] not in {"course", "complete"} else [])

def record_essay_open(repo, day):
    """Anchor the paper sequence on its first real prompt, independently of course completion."""
    path = repo / BOOKMARKS
    with exclusive_lock(path.with_suffix(".lock")):
        progress = load_json(path) if path.is_file() else {"role":"course_position_self_report","observations":[]}
        if not progress.get("first_essay_day"):
            progress["first_essay_day"] = day
            atomic_write_json(path, progress)

def record_bookmark(repo, unit, state, quote, position=None, playlist_complete=False):
    from .expression_receipts import Conversation, live_session, event_ref
    session=live_session(None)
    message=Conversation(session).current_user()
    require(isinstance(quote,str) and quote.strip() and quote in message["content"],"course bookmark requires the learner's exact report")
    plan=load_json(repo/PLAN)
    method = unit.startswith("method:")
    units = plan.get("method_videos", {}) if method else plan["lessons"]
    ident = unit.removeprefix("method:") if method else unit
    require(ident in units and state in {"paused","watched"} and not (method and playlist_complete),
            "invalid course bookmark")
    if position is not None:
        require(type(position) is int and 0<=position<=units[ident]["duration_seconds"],"invalid observed position")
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
        reports = saved.setdefault("method_observations" if method else "observations", [])
        same=[x for x in reports if (x["session_id"],x["message_id"],x["unit"])==(session,ref["message_id"],unit)]
        if same:
            require(len(same) == 1 and {k:v for k,v in same[0].items() if k != "playlist_complete"} ==
                    {k:v for k,v in row.items() if k != "playlist_complete"}, "bookmark conflicts with the same original report")
            if playlist_complete and not same[0].get("playlist_complete"):
                same[0]["playlist_complete"] = True
                atomic_write_json(path,saved)
            row = same[0]
        else:
            reports.append(row)
            atomic_write_json(path,saved)
    return {"cursor":row,"formal_write_count":0}

def screen_plan(repo):
    if not (repo/PLAN).exists():return None
    state=current_plan(repo)
    if state["status"] not in {"planned", "post_course_complete"}:return None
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
    elif w["mode"] == "complete":
        goal = state["writing_label"]
        cards = []
    else:
        goal=state["writing_label"]
        parts = state["pending_parts"]
        if len(parts) == 2:
            cards=[dict(id="plan-essays",title="先写大作文，再写小作文",body="大作文 30–35 分钟，小作文 15–20 分钟。两篇写完留 10 分钟核任务、改写一处。")]
        elif parts:
            title,body = ("大作文", "30–35 分钟。") if parts == ["B"] else ("小作文", "15–20 分钟。")
            cards=[dict(id="plan-essays", title=title, body=body)]
        else:
            goal = "两篇首稿均已提交。"
            cards=[]
        if w.get("lessons") and w.get("practice_target"):
            cards.append(dict(id="plan-course",title="当天补的作文课",body=w["practice_target"]))
    reading_rows = [f'英一 {r["year"]} Text {r["text"]}（{r["questions"]} 题）' for r in state["readings"]]
    reading_line = "、".join(reading_rows) if reading_rows else "今天阅读休息"
    method=state.get("today_method")
    description=state["minor"]["label"].rstrip("。")+"。"
    if method:
        span = duration(method["start_seconds"])+"–"+duration(method["end_seconds"])
        issued = method.get("published_date")
        years = [f"发布日期 {issued or '未登记'}", f"示范卷 {method.get('lesson_paper_year') or '未登记'}",
                 f"训练卷 {method.get('training_paper_year') or '未登记'}"]
        clip = method["label"]+"（"+"，".join([*years,span])+"）"
        if method["sequence"] == "after":
            description += "\n交卷后看"+clip+"。"
        else:
            instruction = "如尚未看过，先看" if method.get("if_unfinished_since") else "先看"
            description = instruction+clip+"。\n配套练习　"+description
    card=dict(id="plan-english",title="今天的阅读和专项",body=reading_line+"。\n"+description)
    if method and method.get("url"):card.update(href=method["url"],link_label="打开今天的 B 站方法课")
    cards.append(card)
    task = state["current_task"]
    if not task:
        goal = "当前日程没有待发练习。" if state["essay_status"] == "schedule_exhausted" else "今天的计划已完成。"
    elif task["kind"] == "reading":
        goal = f'英一 {task["year"]} Text {task["text"]} · 还需核对 {len(task["questions"])} 题首答。'
    elif task["kind"] == "minor":
        goal = state["minor"]["label"].rstrip("。") + f' · 剩余 {len(task["questions"])} 题。'
    elif task["kind"] == "method":
        goal = clip if method.get("url") else "The original question scope still needs verification."
        if method.get("url") and task.get("position") is not None:
            goal += " · Resume at " + duration(task["position"])
    elif task.get("part"):
        goal = f'{task["year"]} 英一 · ' + ("大作文" if task["part"] == "B" else "小作文")
    return dict(section=section,goal=goal,cards=cards,date=state["date"],fingerprint=object_sha256([state["date"],goal,cards]))
