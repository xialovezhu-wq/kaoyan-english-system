"""The learner's confirmed writing choices, kept separately from teaching style and performance."""
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
import json
import re

from .errors import PipelineError
from .util import (atomic_write_bytes, canonical_bytes, atomic_write_json, exclusive_lock, file_sha256, learner_quote_at,
                   load_json, normalize_sentence, object_sha256, parse_iso_date, text_sha256)
from .writing_sources import digest_message, valid

CURRENT = Path("writing-sessions/habits-current.json")
SUMMARY = Path("wiki/writing/个人作文习惯.md")
EVIDENCE = Path("writing-sessions/habit-choices.json")
KINDS = {"word":"常用单词", "phrase":"常用词组", "template":"常用模板", "usage":"其他写作习惯",
         "coached":"本人委托选练", "practiced":"实际练用与订正"}


def line(text, limit):
    return isinstance(text, str) and 0 < len(text.strip()) <= limit and "\n" not in text and "\r" not in text


def anchor(messages, supplied, role=None, package=None):
    valid(isinstance(supplied, dict), "作文习惯需绑定原消息")
    row = next((m for m in messages if m.get("message_id") and m["message_id"] == supplied.get("message_id")), None)
    valid(row and row.get("created_at") and row["role"] in {"user","assistant"} and (not role or row["role"]==role),
          "作文习惯确认须是本人原话，所指表达须有原件")
    quote = supplied.get("quote")
    valid(isinstance(quote,str) and quote.strip(), "请引用实际选择或它所指的表达")
    offset = supplied.get("offset")
    if offset is None:
        valid(row["content"].count(quote)==1,"引句需在原消息中唯一，重复时提供 offset")
        offset = row["content"].index(quote)
    valid(type(offset) is int and offset>=0 and row["content"][offset:offset+len(quote)]==quote,
          "作文习惯引句与原件不符")
    if role=="user":
        valid(learner_quote_at(row, "", quote, offset), "选择依据须为本人原话")
    digest = digest_message({**row,"metadata":row.get("metadata",{})})
    valid(supplied.get("original_sha256",digest)==digest,"所指作文原话版本已变")
    proof = dict(message_id=row["message_id"], role=row["role"], original_sha256=digest,
                 quote=quote, offset=offset)
    if package:
        proof.update(package_id=package["package_id"],package_sha256=package["package_sha256"])
    return row, proof


def choice(host, session, raw, resolve, versions=None, *, repo=None):
    valid(isinstance(raw,dict) and raw.get("kind") in KINDS and line(raw.get("slot"),120),
          "选择须有类别和稳定的具体使用场景")
    action = raw.get("action","select")
    valid(action in {"select","withdraw"} and (action=="withdraw" or
          (line(raw.get("expression"),800) and line(raw.get("usage"),500))),
          "常用写法须注明采用的词句及其适用条件")
    row, confirmation = resolve(raw.get("confirmation"),"user")
    evidence = resolve(raw["reference"],None)[1] if raw.get("reference") else None
    if action=="select":
        quote = (evidence or confirmation)["quote"]
        expression = raw["expression"].strip().casefold()
        valid(re.search(r"(?<![a-z0-9])" + re.escape(expression) + r"(?![a-z0-9])", quote.casefold()),
              "所选表达须出现在本人确认或所指候选的引文中")
    version = (versions or {}).get(row["message_id"],{})
    at = version.get("source_updated_at") or row.get("metadata",{}).get("host_updated_at") or row["created_at"]
    valid(version.get("number",1)<=1 or version.get("source_updated_at"),"修改过的确认消息需核修改时间")
    stamp = datetime.fromisoformat(at.replace("Z","+00:00"))
    valid(stamp.tzinfo is not None, "选择原话缺少可核的时间")
    slot = raw["slot"].strip()
    event_id = object_sha256([host,session,row["message_id"],confirmation["original_sha256"],raw["kind"],slot])
    linked = {}
    if raw.get("applies_to") is not None:
        from .runtime_paths import REPO_ROOT
        from .writing_themes import BOOK, FORECASTS, items_by_id
        base = repo or REPO_ROOT
        ids = raw["applies_to"]
        available = set(items_by_id(load_json(base / BOOK))) | {p["id"] for p in load_json(base / FORECASTS)["predictions"]}
        valid(action == "select" and isinstance(ids, list) and all(isinstance(i, str) and i in available for i in ids)
              and len(set(ids)) == len(ids), "可复用场景须对应已登记的讲义词条或预测方向")
        linked["applies_to"] = ids
    return dict(event_id=event_id, kind=raw["kind"], slot=slot, action=action, **linked,
                expression=raw["expression"].strip() if action=="select" else "",
                usage=raw["usage"].strip() if action=="select" else "",
                at=stamp.astimezone(timezone.utc).isoformat(timespec="microseconds"),
                study_date=parse_iso_date(at), host=host, session_id=session, confirmation=confirmation, reference=evidence)


def package_session(state,root,session=None):
    source=load_json(root/"source.json")["identity"]
    if source.get("writing_session"):
        return source["writing_session"]
    valid(str(source.get("source_id","")).startswith("WRCOURSE-"),"作文选择须取自作文课")
    manifest=load_json(root/"manifest.json")
    provenance=state/"memory-use/observations"/(manifest["package_id"]+".json")
    if session is None and provenance.is_file():
        session=load_json(provenance).get("unit_binding",{}).get("session_id")
    valid(isinstance(session,str) and text_sha256("codex-thread:"+session)==manifest["thread_ref_sha256"],
          "旧课包需用原会话 ID 核对写作选择的来源")
    return dict(host="codex",session_id=session)


def from_package(repo, state, root, raw, session=None):
    from .web_review import package_root
    owner = package_session(state,root,session)
    receipt = load_json(root/"receipt.json")
    def resolve(ref, role):
        valid(isinstance(ref,dict), "缺少作文选择原话")
        pid = ref.get("package_id",receipt["package_id"])
        valid(not role or pid==receipt["package_id"], "选择应归在含本人确认的正式包")
        src = root if pid==receipt["package_id"] else package_root(state,repo,pid)
        binding = package_session(state,src,owner["session_id"])
        valid(all(binding[k]==owner[k] for k in ("host","session_id")), "所指选项与选择不在同一作文会话")
        return anchor(load_json(src/"conversation.json")["messages"],ref,role,load_json(src/"receipt.json"))
    return choice(owner["host"],owner["session_id"],raw,resolve,owner.get("message_versions"),repo=repo)

def package_choices(repo,state,root,raw,session=None):
    valid(isinstance(raw,list),"须核本次作文有没有本人选定的常用写法")
    verified=[from_package(repo,state,root,c,session) for c in raw]
    valid(len({c["event_id"] for c in verified})==len(verified),"同一确认消息和使用场景重复")
    return verified


def from_transcript(transcript, raw, *, repo=None):
    return choice(transcript.host,transcript.session,raw,lambda ref,role: anchor(transcript.messages,ref,role),repo=repo)


def current_entries(events):
    latest = {}
    for wrapped in sorted(events.values(),key=lambda w:(w["choice"]["at"], w["choice"]["event_id"])):
        c = wrapped["choice"]
        latest[c["kind"],c["slot"]] = wrapped
    return [w for w in latest.values() if w["choice"]["action"]=="select"]


def selection_history(events):
    """A withdrawal closes the history of that slot, even across conversations."""
    history = {}
    for wrapper in sorted(events.values(), key=lambda w: (w["choice"]["at"], w["choice"]["event_id"])):
        row = wrapper["choice"]
        group = row["kind"], row["slot"]
        if row["action"] == "select":
            history.setdefault(group, []).append(row)
        else:
            history.pop(group, None)
    return history


def _previous_choices(repo, state, history, current):
    from .writing_history import sealed_package
    selected = history.get((current["kind"], current["slot"]), [])
    if not selected or selected[-1]["event_id"] != current["event_id"]:
        return []
    previous = []
    for row in selected[:-1]:
        if (row.get("host"), row.get("session_id")) != (current.get("host"), current.get("session_id")):
            continue
        try:
            proof = row["confirmation"]
            root = sealed_package(repo, state, proof["package_id"], proof["package_sha256"])
            if from_package(repo, state, root, row) == row:
                previous.append(row)
        except (KeyError, OSError, TypeError, ValueError, PipelineError):
            continue
    return previous


def summary_text(events):
    rows = current_entries(events)
    lines = ["# 个人作文习惯", "", "先看本人已选的常用词、词组和模板。另列随课委托选练、实际练用与订正，便于改稿时沿用熟悉的表达。"]
    for kind,title in KINDS.items():
        group=sorted((w for w in rows if w["choice"]["kind"]==kind),key=lambda w:w["choice"]["slot"])
        if not group:
            continue
        lines.extend(["","## "+title,""])
        for w in group:
            c=w["choice"]
            lines.append(f'- **{c["slot"]}**　{c["expression"]}　{c["usage"]}')
    if not rows:
        lines.extend(["","目前没有已确认的常用写法。"])
    return "\n".join(lines)


def state_events(state):
    path = state/EVIDENCE
    if not path.is_file():
        return {}
    obj = load_json(path)
    valid(obj.get("version")=="writing-habits/1" and isinstance(obj.get("events"),dict),
          "作文习惯来源索引版本不符")
    valid(obj.get("events_sha256")==object_sha256(obj["events"]), "作文习惯来源索引校验失败")
    return obj["events"]


def preselected(state,root):
    """Reuse explicit classroom choices when their exact confirmation is in this package."""
    events=state_events(state)
    if not events:
        return []
    binding=load_json(root/"source.json")["identity"].get("writing_session")
    if not binding:
        return []
    own={m["message_id"]:digest_message(m) for m in load_json(root/"conversation.json")["messages"]}
    book=state/"writing-sessions"/object_sha256(binding["host"]+":"+binding["session_id"])/"session.json"
    locators={(mid,sha):cap["package_id"] for cap in (load_json(book)["captures"] if book.is_file() else [])
              for mid,sha in cap["messages"].items()}
    picked=[]
    for wrapped in events.values():
        c=wrapped["choice"];msg=c["confirmation"]
        if (c["host"],c["session_id"])!=(binding["host"],binding["session_id"]) or own.get(msg["message_id"])!=msg["original_sha256"]:
            continue
        raw={k:c[k] for k in ("action","kind","slot","expression","usage")}
        if "applies_to" in c:
            raw["applies_to"] = c["applies_to"]
        for field in ("confirmation","reference"):
            a=c[field]
            if a:
                raw[field]={k:a[k] for k in ("message_id","quote","offset","original_sha256")}
                if field=="reference" and own.get(a["message_id"])!=a["original_sha256"]:
                    pid=locators.get((a["message_id"],a["original_sha256"])) or a.get("package_id")
                    if pid:raw[field]["package_id"]=pid
        picked.append(raw)
    return picked


def source_stamp(path):
    if not path.exists():
        return None
    info=path.stat()
    return [info.st_size,info.st_mtime_ns]


def current_projection(state):
    path = state / CURRENT
    if path.is_file():
        try:
            obj = load_json(path)
        except (ValueError, UnicodeError):
            return None
        if (isinstance(obj, dict) and obj.get("version") == "writing-habits-current/1"
                and isinstance(obj.get("items"), list) and obj.get("source_stamp") == source_stamp(state / EVIDENCE)
                and obj.get("items_sha256") == object_sha256(obj["items"])):
            return obj
    return None


def read_summary(repo, state, query=None, *, evidence=False, include_templates=False):
    """Read the compact coach projection without parsing the journal or the Markdown mirror."""
    path=state/CURRENT
    result={"path":str(path),"items":[],"count":0}
    lock = (state/EVIDENCE).with_suffix(".lock")
    # A first read or a legacy projection must not create a journal or lock.
    # A publisher creates the lock before it can start changing the projection.
    guarded = include_templates or lock.exists()
    with exclusive_lock(lock) if guarded else nullcontext():
        if not path.is_file():
            return {**result,"status":"pending" if (state/EVIDENCE).exists() or (repo/SUMMARY).exists() else "empty"}
        obj=current_projection(state)
        if obj is None:
            return {**result,"status":"pending"}
        items=obj["items"]
        if query:
            needle=query.strip().casefold()
            items=[r for r in items if any(needle in r[k].casefold() for k in ("slot","expression","usage","kind"))]
        if evidence:
            valid(bool(query and query.strip()), "查看原话时请指定场景或词句")
            events=state_events(state)
            history = selection_history(events)
            items=[{**r,"source":events[r["event_id"]]["choice"]["confirmation"],
                    "reference":events[r["event_id"]]["choice"]["reference"],
                    "previous_choices":_previous_choices(repo,state,history,events[r["event_id"]]["choice"])}
                   for r in items]
        if not evidence:
            items=[{k:v for k,v in row.items() if k!="event_id"} for row in items]
        digest = file_sha256(path)
        if not guarded and (lock.exists() or current_projection(state) != obj):
            return {**result,"status":"pending"}
        result = dict(path=str(path),status="ready",sha256=digest,
                      count=len(obj["items"]),items=items)
        if include_templates:
            from .writing_templates import enabled, refresh_locked, overview
            if enabled(repo, state):
                result["template_bank"] = overview(repo, state, refresh_locked(repo, state, obj))
        return result


def _template_binding(projection, bank, event_id):
    from .writing_templates import projected_item
    selected = next((r for r in projection["items"] if r["event_id"] == event_id and r["kind"] == "template"), None)
    item = bank["habits"].get(event_id)
    valid(selected and item and all(item.get(k) == v for k, v in selected.items())
          and bank["sources"].get("habits") == projection["items_sha256"] and bank["sources"].get("corpus"),
          "个人模板已撤回、改选或与本版阅读依据不一致")
    return {"event_id":event_id, "slot":selected["slot"], "expression":selected["expression"],
            "habit_revision":object_sha256(selected), "bank_revision":bank["revision"],
            "corpus_version":bank["sources"]["corpus"], "reading_evidence":projected_item(bank, item)["reading_evidence"]}


def template_revision(repo, state, event_id, sentence):
    """Bind a diagram to the active choice and the same edition of its Reading A comparison."""
    from .writing_templates import enabled, refresh_locked
    with exclusive_lock((state / EVIDENCE).with_suffix(".lock")):
        projection = current_projection(state)
        valid(projection and enabled(repo, state), "个人背诵版及阅读对照暂不可核")
        binding = _template_binding(projection, refresh_locked(repo, state, projection), event_id)
        valid(isinstance(sentence, str) and normalize_sentence(sentence).rstrip(".!?") ==
              normalize_sentence(binding["expression"]).rstrip(".!?"), "句图不是本场景已选定的原句")
        return binding


def _diagram_status(repo, choice, binding):
    """Check only a compiled snapshot in the selecting conversation. This cannot prove screen visibility."""
    from .writing_practice_evidence import runtime_for
    from .writing_workspace import current
    from .article_figures import SENTENCE_PAYLOAD
    if choice["host"] != "codex":
        return "pending"
    root = runtime_for(repo)
    key = "WRITING-" + object_sha256(choice["session_id"])[:24]
    try:
        snapshot = current(root, key)
        if snapshot.get("stage") not in {"guided","review"} or snapshot.get("status") != "active":
            return "pending"
        for note in snapshot.get("notes", []):
            if note.get("habit_binding") != binding or note.get("habit_event_id") != choice["event_id"]:
                continue
            digest = note.get("figure", "")
            if not re.fullmatch("[0-9a-f]{64}", digest):
                continue
            path = root / "figures" / (digest + ".html")
            if file_sha256(path) != digest:
                continue
            payload, = SENTENCE_PAYLOAD.findall(path.read_text())
            sentence = json.loads(payload)["sentence"]
            if (sentence == note["diagram"]["sentence"] and normalize_sentence(sentence).rstrip(".!?") ==
                    normalize_sentence(binding["expression"]).rstrip(".!?") and current(root,key) == snapshot):
                return "verified_snapshot"
    except (OSError, KeyError, TypeError, ValueError, PipelineError):
        pass
    return "pending"


def publish(repo,state,choices,receipt_id=None):
    from .writing_coach import managed, OPEN, END
    path=state/EVIDENCE
    with exclusive_lock(path.with_suffix(".lock")):
        if not path.exists() and (repo/SUMMARY).is_file():
            valid(not any(s.startswith("- **") for s in (repo/SUMMARY).read_text().splitlines()),
                  "既有作文习惯的来源索引缺失，保留摘要待恢复")
        events=state_events(state)
        changed=False
        for c in choices:
            eid=c["event_id"]
            old=events.get(eid)
            if old and old.get("receipt_id"):
                if receipt_id:
                    valid(all(old["choice"][k]==c[k] for k in ("action","expression")),
                          "同一确认原件的正式选择发生冲突，请核对原稿")
                continue
            if old and not receipt_id:
                valid(all(old["choice"][k]==c[k] for k in ("action","expression")),
                      "同一确认原件已有不同选择，请核原话或用新的本人选择更新")
                continue
            events[eid]={"choice":c,"receipt_id":receipt_id}
            changed=True
        if changed:
            atomic_write_json(path,{"version":"writing-habits/1","events":events,"events_sha256":object_sha256(events)})
        body=summary_text(events)
        managed(repo/SUMMARY,body)
        valid(OPEN+"\n"+body+"\n"+END in (repo/SUMMARY).read_text(), "作文习惯摘要未验回")
        rows=sorted(current_entries(events),key=lambda w:(list(KINDS).index(w["choice"]["kind"]),w["choice"]["slot"]))
        items=[{k:w["choice"][k] for k in ("kind","slot","expression","usage","event_id","applies_to")
                if k in w["choice"]} for w in rows]
        projection={"version":"writing-habits-current/1","source_stamp":source_stamp(path),"items":items,"items_sha256":object_sha256(items)}
        hot=state/CURRENT
        encoded=canonical_bytes(projection)
        if not hot.is_file() or hot.read_bytes()!=encoded:
            atomic_write_bytes(hot,encoded)
        valid(load_json(hot)==projection,"作文习惯机器摘要未验回")
        result = dict(status="verified",path=str(hot),sha256=file_sha256(hot),
                      batch_choices=len(choices),active_choices=len(items))
        from .writing_templates import enabled, refresh_locked, overview, handbook, READER
        affected = {c["event_id"] for c in choices if c["kind"] == "template"}
        active = [row for row in items if row["event_id"] in affected]
        if enabled(repo, state):
            bank = refresh_locked(repo, state, projection)
            result["template_bank"] = overview(repo, state, bank)
            if affected:
                reader = handbook(bank)
                managed(repo / READER, reader)
                valid(OPEN+"\n"+reader.rstrip()+"\n"+END in (repo / READER).read_text(), "个人背诵版未验回")
            if active:
                result["template_sync"] = []
                for row in active:
                    eid = row["event_id"]
                    binding = _template_binding(projection, bank, eid)
                    result["template_sync"].append({k:v for k,v in binding.items()
                        if k not in {"expression","reading_evidence"}} | {
                        "reading_status":"ready" if binding["reading_evidence"] else "no_contiguous_form",
                        "diagram_status":_diagram_status(repo, events[eid]["choice"], binding),
                        "physical_display":"unverified"})
        elif active:
            result["template_sync"] = [{"event_id":r["event_id"], "slot":r["slot"], "reading_status":"unavailable",
                                        "diagram_status":"pending", "physical_display":"unverified"} for r in active]
        return result


def publish_formal(repo,state,writer):
    from .writing_author import reviewed
    decisions=reviewed(state,writer,include_legacy_habits=True) if writer.get("batch_id") and writer.get("actions_sha256") else {}
    completed={pid for pid in decisions if writer["package_dispositions"].get(pid)=="completed"}
    legacy=any(r.get("writing_contract")=="english-read-write/1" for r in writer.get("action_results",[]))
    if not completed and not legacy:
        return None
    events=[]
    for pid in sorted(completed):
        reviewed_package=decisions[pid]
        for c in reviewed_package["review"].get("habit_choices",[]):
            valid(c["confirmation"]["package_id"]==pid and
                  c["confirmation"]["package_sha256"]==reviewed_package["package_sha256"],"作文选择与已审包失配")
            events.append(c)
    return publish(repo,state,events,writer["receipt_id"])
