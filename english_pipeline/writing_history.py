"""Read-only fixed-cohort checks. Retrieval, context inclusion and version identity are distinct."""
from .memory_query import query_memory_context
from .memory_store import open_memory_projection
from .util import load_json,object_sha256
from .web_review import package_root
from .writing_sources import digest_message, valid
from .memory_store import search_tokens
from .errors import PipelineError
from .util import atomic_write_json
import re

CATALOG = "writing-view/first-submission-locators.json"


def publish_locators(repo,state,manifest,dates,evidence):
    """Index one verified original per attempt from existing formal rows. Exclude unreviewed work."""
    attempts={}
    for records in dates.values():
        for ep,point in records:
            ident=ep["episode_id"]; row=evidence.get(ident)
            if (not row or ep.get("writing_stage")!="first_draft" or row["record_sha256"]!=ep.get("formal_event_sha256")):
                continue
            w=row["event"]["writing_memory"]
            ordering=(ep["observed_at"],ident)
            if w["attempt_id"] not in attempts or ordering<attempts[w["attempt_id"]][0]:
                attempts[w["attempt_id"]]=(ordering,row,point)
    members=[]; unavailable=0
    for order,row,point in attempts.values():
        w=row["event"]["writing_memory"]
        ref=next(r for r in row["evidence_refs"] if r["kind"]=="user_message")
        try:
            root=package_root(state,repo,ref["package_id"])
            original=load_json(root/"source.json")["identity"]["writing_session"]
            if (original["attempt_id"]!=w["attempt_id"] or load_json(root/"receipt.json")["package_sha256"]!=ref["package_sha256"]):
                unavailable+=1;continue
        except (OSError,KeyError,ValueError,PipelineError):
            unavailable+=1;continue
        task=original["task"]
        terms=search_tokens(task["prompt"]+" "+re.sub(r"[-_]+"," ",task["task_id"]))
        members.append(dict(episode_id=row["event_id"],point_key=point,terms=terms,attempt_id=w["attempt_id"]))
    payload=dict(generation=manifest["generation"],members=members,unavailable=unavailable)
    atomic_write_json(state/CATALOG,dict(payload,sha256=object_sha256(payload)))


def sealed_package(repo, state, pid, sha):
    from .archive import resolve_archived_package_from_pointer
    from .web_review import PACKAGE_ID
    match = PACKAGE_ID.fullmatch(pid)
    valid(match, "作文原件缺少有效包号")
    date = match[1]
    day = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    if (state / "packages" / day / pid).exists():
        root = package_root(state, repo, pid)
    else:
        root = resolve_archived_package_from_pointer(state, repo, study_date=day, package_id=pid,
                                                    expected_package_sha256=sha)
    valid(load_json(root / "receipt.json")["package_sha256"] == sha, "作文原件包的封存版本已变")
    return root


def submission_message(repo, state, row):
    writing = row["event"]["writing_memory"]
    ref, = (r for r in row["evidence_refs"] if r["kind"] == "user_message")
    root = sealed_package(repo, state, ref["package_id"], ref["package_sha256"])
    identity = load_json(root / "source.json")["identity"]
    match = re.fullmatch(r"conversation\.json#/messages/(\d+)", ref["pointer"])
    valid(match and identity.get("source_id") == row["event"]["source_id"]
          and identity.get("unit_id") == row["event"]["unit_id"]
          and identity["writing_session"]["attempt_id"] == writing["attempt_id"], "本次作文的封存来源不符")
    msg = load_json(root / "conversation.json")["messages"][int(match[1])]
    valid(msg["role"] == "user" and msg["message_id"] == writing["message_id"]
          and digest_message(msg) == writing["original_sha256"], "本次作答的原话版本已变")
    return msg, ref


def observation_detail(repo, state, row, episode, point, source, unit):
    """Resolve one scoped formal observation to the submission on which its finding was based."""
    event = row["event"]
    writing = event["writing_memory"]
    valid((row["event_id"], row["record_sha256"], event["source_id"], event["unit_id"],
           writing["point_key"], writing["attempt_id"], writing["stage"]) ==
          (episode["episode_id"], episode.get("formal_event_sha256"), source, unit,
           point, episode.get("attempt_id"), episode.get("writing_stage")),
          "本次查询的作答、技能点或正式版本不符")
    msg, ref = submission_message(repo, state, row)
    return dict(finding=writing["finding"], next_check=writing["next_check"], outcome=event["outcome"],
                source_ref=dict(package_id=ref["package_id"], pointer=ref["pointer"],
                                message_id=msg["message_id"], original_sha256=writing["original_sha256"]))


def _handout_quotes(owner, task, pid):
    """Read only publisher quotations already frozen with this exact course lesson."""
    from .writing_contract import json_document
    subject = task["task"]
    origin = subject.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "course":
        return []
    for asset in load_json(owner / "manifest.json")["attachments"]:
        if (asset.get("role") != "other_attachment" or not asset["path"].endswith(".json")
                or asset["sha256"] not in subject.get("material_hashes", [])):
            continue
        lesson = json_document(owner, asset)
        if object_sha256(lesson) != origin.get("lesson_sha256"):
            continue
        valid(lesson["lesson_id"] == subject["task_id"], "讲义原句与作文课次不符")
        return [{"package_id":pid, "lesson_sha256":origin["lesson_sha256"], "asset_id":ident,
                 "attachment_sha256":asset["sha256"], "source":row["source"], "quote":row["source_quote"]}
                for ident, row in lesson.get("assets", {}).items()
                if row.get("source_channel") == "publisher_native_text" and row.get("source_quote")]
    raise ValueError("本课讲义原件不可核")


def version_readback(repo, state, pid, comparison_id=None):
    """Private, on-demand draft evidence from one formally reviewed writing unit."""
    from functools import lru_cache
    from .learning_state import learning_events_path, load_learning_events
    from .memory_query import _state_identity
    from .memory_store import read_lifecycle
    from .util import learner_message_spans
    from .web_review import PACKAGE_ID
    from .writing_author import reviewed, verified_writer
    from .writing_feedback import comparison, resolve_anchor, reviewed_first_source
    from .writing_habits import EVIDENCE, current_entries, from_package, source_stamp, state_events

    valid(isinstance(pid, str) and PACKAGE_ID.fullmatch(pid), "需要本次作文的封存包号")
    day = f"{pid[7:11]}-{pid[11:13]}-{pid[13:15]}"
    def snapshot():
        return _state_identity(state), source_stamp(state / EVIDENCE)
    initial = snapshot()
    lifecycle = read_lifecycle(state)
    if lifecycle.get("global_pending"):
        return dict(status="pending", reason="memory_update_pending", comparisons=[])
    roots = lru_cache(maxsize=None)(lambda package, sha: sealed_package(repo, state, package, sha))
    def root_for(anchor):
        return roots(anchor["package_id"], anchor["package_sha256"])
    pairs = {}
    source_issues = []
    message_dependencies = {}
    task = None
    for path in sorted((state / "receipts/nightly" / day).glob("*.json")):
        writer = load_json(path)
        if writer.get("mode") != "apply" or writer.get("package_dispositions", {}).get(pid) != "completed":
            continue
        bound = reviewed(state, writer).get(pid)
        if not bound:
            continue
        verified_writer(repo, state, path)
        owner = roots(pid, bound["package_sha256"])
        task = load_json(owner / "source.json")["identity"].get("writing_session")
        if not task:
            continue
        for saved in bound["review"].get("feedback_reviews", []):
            ident = saved["comparison_id"]
            first_source=reviewed_first_source(state,writer,pid,saved)
            if first_source:
                saved={**saved,"first_draft":first_source}
            message_dependencies[ident] = [(a["message_id"],a["original_sha256"]) for a in
                                            (saved.get("first_draft"),saved["original"],saved["revision"]) if a]
            try:
                pair = comparison(repo, state, owner, saved, resolve_root=root_for)
                if first_source:
                    pair["comparison_id"]=ident  # Keep the original link and comparison identity.
                valid(pair == saved, "作文稿次的作者、引句或封存版本已变")
            except (OSError, KeyError, ValueError, PipelineError):
                pair = dict(point_key=saved["point_key"], comparison_id=ident)
                missing_refs = []
                for name, role in (("original","user"),("feedback","assistant"),("revision","user"),("first_draft","user")):
                    anchor = saved.get(name)
                    pair[name] = None
                    if anchor:
                        try:
                            checked = resolve_anchor(root_for(anchor),task,anchor,role)
                            valid(checked == anchor, "稿件引句版本不符")
                            pair[name] = checked
                        except (OSError, KeyError, ValueError, PipelineError):
                            missing_refs.append(name)
                if not missing_refs:
                    # The individual texts exist, but their order or stage binding failed.
                    pair.update(original=None, revision=None, first_draft=None)
                    missing_refs.append("version_relationship")
                source_issues.append(dict(comparison_id=ident,unverified=missing_refs))
            pairs[ident] = pair
    if not task:
        return dict(status="no_reviewed_writing_unit", comparisons=[])
    if comparison_id:
        valid(comparison_id in pairs, "这一组讲评未绑定本作文包")
    active = load_json(state / "personal-summary/current.json")["routes"]
    from .personal_summary import key_hash
    def withheld(point):
        digest = active.get(key_hash(point), {}).get("sha256")
        return (not digest or point in lifecycle.get("pending_keys", {}) or
                (point in lifecycle.get("invalidated_summary_keys", []) and
                 lifecycle.get("accepted_summary_hashes", {}).get(point) != digest))
    revoked = set(lifecycle.get("invalidated_episode_ids", []))
    rejected_sources = set()
    drafts = {}
    for row in load_learning_events(learning_events_path(repo)):
        event = row["event"]
        w = event.get("writing_memory", {})
        if w.get("attempt_id") != task["attempt_id"]:
            continue
        message = w["message_id"], w["original_sha256"]
        if row["event_id"] in revoked or withheld(w["point_key"]):
            rejected_sources.add((w["point_key"], message))
            continue
        if w["stage"] != "first_draft" or message in drafts:
            continue
        reply = query_memory_context(repo,state,keys=[w["point_key"]],ids=[row["event_id"]],
                                     source_id=event["source_id"],unit_id=event["unit_id"])
        if not any(p.get("latest_observation",{}).get("formal_event_sha256") == row["record_sha256"]
                   for p in reply["matched"] if p["key"] == w["point_key"] and p["audit"]["status"] == "verified"):
            continue
        try:
            msg, ref = submission_message(repo, state, row)
        except (OSError, ValueError, KeyError, IndexError, PipelineError):
            source_issues.append(dict(episode_id=row["event_id"],unverified=["first_submission"]))
            continue
        doc = dict(package_id=ref["package_id"], message_id=msg["message_id"], original_sha256=w["original_sha256"],
                   submission=w.get("submission", {"medium":"submitted_text","verification":"as_submitted"}),
                   hint_dependence=event["hint_dependence"])
        if doc["submission"]["medium"] in {"submitted_text","typed"}:
            doc["submitted_text"] = "\n\n".join(learner_message_spans(msg, task["task"]["prompt"]))
        drafts[message] = doc
    def message_of(anchor):
        return anchor["message_id"], anchor["original_sha256"]
    def span(anchor):
        return (*message_of(anchor), anchor.get("offset"), anchor.get("attachment_sha256"), anchor["quote"])
    def usable(pair):
        return not withheld(pair["point_key"]) and not any(
            (pair["point_key"], m) in rejected_sources for m in message_dependencies[pair["comparison_id"]])
    predecessors = {}
    for pair in pairs.values():
        if pair["original"] and pair["revision"] and usable(pair):
            parent = pair["original"]
            predecessors.setdefault(span(pair["revision"]), {})[span(parent)] = parent

    choices = {}
    journal = state_events(state)
    current = {row["choice"]["event_id"] for row in current_entries(journal)}
    for wrapper in sorted(journal.values(), key=lambda r:(r["choice"]["at"], r["choice"]["event_id"])):
        sel = wrapper["choice"]
        ref, confirmed = sel["reference"], sel["confirmation"]
        if (sel["kind"] in {"coached","practiced"} or sel["action"] != "select"
                or sel["host"] != task["host"] or sel["session_id"] != task["session_id"] or not ref
                or not ref.get("package_sha256") or not confirmed.get("package_sha256")
                or ref["quote"] != sel["expression"] or message_of(ref) == message_of(confirmed)):
            continue
        choices.setdefault(span(ref), []).append(sel)
    output = []
    for ident, pair in pairs.items():
        if comparison_id and ident != comparison_id:
            continue
        if not usable(pair):
            output.append(dict(comparison_id=ident,status="withheld",reason="observation_requires_review"))
            continue
        before, revision = pair["original"], pair["revision"]
        start = pair.get("first_draft") or before
        seen = set()
        while start and message_of(start) not in drafts and span(start) not in seen:
            seen.add(span(start))
            parents = predecessors.get(span(start), {})
            if len(parents) != 1:
                break
            start = next(iter(parents.values()))
        draft = drafts.get(message_of(start), {}) if start else {}
        first = start if draft and (draft.get("submitted_text") or (
            start.get("attachment_sha256") and start["attachment_sha256"] == draft["submission"].get("attachment_sha256")
            and draft["submission"].get("verification") == "checked_original")) else None
        from .personal_summary import observation_time
        adopted, previous = [], []
        seen_choices = set()
        for version in (first, before, revision):
            if not version:
                continue
            for sel in choices.get(span(version), []):
                if sel["event_id"] in seen_choices or observation_time(sel["at"]) < observation_time(version["at"]):
                    continue
                seen_choices.add(sel["event_id"])
                active_choice = sel["event_id"] in current
                if active_choice and (version not in (before, revision)
                                      or observation_time(sel["at"]) < observation_time((revision or before)["at"])):
                    continue
                try:
                    verified = from_package(repo, state, root_for(sel["confirmation"]), sel)
                    valid(verified == sel, "当前选用依据和本人确认原话不一致")
                except (OSError, ValueError, KeyError, PipelineError):
                    source_issues.append(dict(comparison_id=ident,unverified=["current_choice" if active_choice else "previous_choice"]))
                    continue
                (adopted if active_choice else previous).append(dict(expression=sel["expression"], slot=sel["slot"],
                    confirmation=sel["confirmation"], reference=sel["reference"], event_id=sel["event_id"]))
        missing = [name for name,value in (("first_draft",first),("revision",revision),("current_choice",adopted)) if not value]
        conflicting = len({c["expression"] for c in adopted}) > 1
        output.append(dict(comparison_id=ident, point_key=pair["point_key"], first_draft=first, previous=before,
                           feedback=pair["feedback"], revision=revision, current_choices=adopted,
                           previous_choices=previous, missing=missing,
                           status="conflicting_choices" if conflicting else "partial" if missing else "complete"))
    handout = []
    if any(row["status"] != "withheld" for row in output):
        try:
            handout = _handout_quotes(owner, task, pid)
        except (OSError, KeyError, ValueError, PipelineError):
            source_issues.append(dict(package_id=pid, unverified=["handout"]))
    valid(snapshot() == initial, "本次稿次核对期间资料有更新，请重读")
    return dict(status="verified_scope", attempt_id=task["attempt_id"], first_submissions=list(drafts.values()),
                comparisons=output, handout_quotes=handout, source_issues=source_issues, formal_write_count=0)


def _draft_document_counts(rows, terms):
    """Count each matching query term once per draft, even when a stored term repeats."""
    if len(terms) > 2:
        counts = dict.fromkeys(terms, 0)
        for row in rows:
            words = row["terms"]
            if not isinstance(words, list):
                break
            try:
                present = terms.intersection(words)
            except TypeError:
                break
            for term in present:
                counts[term] += 1
        else:
            return counts
    # Short queries need no extra sets. Preserve containment and error order for nonstandard rows.
    return {term: sum(term in row["terms"] for row in rows) for term in terms}


def first_draft_candidates(state,generation,query):
    """Find task locators only on explicit original-draft history requests; native memory enforces scope afterwards."""
    path=state/CATALOG
    if not re.search(r"首稿|原稿|初稿|first draft|initial submission",query,re.I) or not path.is_file():
        return []
    catalog=load_json(path)
    if catalog.get("generation")!=generation or catalog.get("sha256")!=object_sha256({k:v for k,v in catalog.items() if k!="sha256"}):
        return []
    terms=set(search_tokens(query))
    # General exam vocabulary gives short Chinese comparison terms an English task-label lookup.
    for labels,words in ((("排名","排序","名次"),("ranking","rank")), (("倍数","几倍"),("multiple","multiples")),
                         (("趋势","走势"),("trend",)), (("占比","份额","比例"),("share","proportion")),
                         (("邀请","请柬"),("invitation","invite")), (("建议","建议信"),("advice","suggestion")),
                         (("申请",),("application",)), (("道歉",),("apology",)), (("投诉",),("complaint",))):
        if any(label in query for label in labels):terms.update(words)
    rows=catalog["members"]
    document_counts = _draft_document_counts(rows, terms)
    ranked=[]
    for r in rows:
        score=sum(len(term)/(1+document_counts[term]) for term in terms.intersection(r["terms"]))
        if score:ranked.append((-score,r["episode_id"],r["point_key"]))
    return [(point,ident) for _,ident,point in sorted(ranked)[:5]]



def evaluate(repo,state,cohort):
    db,manifest=open_memory_projection(state)
    result=[]
    try:
        for sample in cohort["samples"]:
            target=sample["event_id"]
            root=package_root(state,repo,sample["package"])
            file=load_json(root/"conversation.json")
            index=int(sample["pointer"].split("/")[-1])
            m=file["messages"][index]
            identity=load_json(root/"source.json")["identity"]["writing_session"]
            source_ok=(m["role"]=="user" and m["message_id"]==sample["message_id"] and
                digest_message(m)==sample["source_sha256"] and identity["attempt_id"]==sample["attempt_id"] and
                identity["task"]["task_id"]==sample["task_id"] and identity["session_id"]==sample["session_id"] and
                load_json(root/"receipt.json")["package_sha256"]==sample["package_sha256"])
            options=dict(view=cohort["view"],max_bytes=cohort["max_bytes"])
            exact=query_memory_context(repo,state,ids=[target],**options)
            natural=query_memory_context(repo,state,query=sample["query"],**options)
            def episodes(point):
                return point.get("episodes") or ([point["latest_observation"]] if point.get("latest_observation") else [])
            ranked=[e for p in natural["matched"] for e in episodes(p)]
            hit=next((i+1 for i,e in enumerate(ranked[:cohort["k"]]) if e["episode_id"]==target),None)
            exact_ok=any(e["episode_id"]==target and e.get("attempt_id")==sample["attempt_id"]
                         and e.get("writing_stage")=="first_draft" for p in exact["matched"] for e in episodes(p))
            indexed=bool(db.execute("SELECT 1 FROM episodes WHERE point_key=? AND episode_id=?",
                                    (sample["point_key"],target)).fetchone())
            result.append(dict(event_id=target,original_verified=source_ok,indexed=indexed,exact_version=exact_ok,
                natural_rank=hit,returned_episodes=len(ranked),returned_points=len(natural["matched"]),
                natural_candidate_point=any(p["key"]==sample["point_key"] for p in natural["matched"]),
                context_included=any(e["episode_id"]==target for e in ranked),context_coverage=natural.get("coverage",{}),
                original_export_scope=sample["scope"]))
    finally:
        db.close()
    return dict(cohort_id=cohort["cohort_id"],cohort_sha256=object_sha256(cohort),generation=manifest["generation"],
        k=cohort["k"],budget=cohort["max_bytes"],n=len(result),exact=sum(r["exact_version"] for r in result),
        originals=sum(r["original_verified"] for r in result),natural=sum(r["natural_rank"] is not None for r in result),
        cases=result,formal_write_count=0)
