"""Source-bound formative feedback. These private comparisons never create a learner attempt."""
from datetime import datetime
from pathlib import Path

from .util import atomic_write_json, exclusive_lock, learner_quote_at, load_json, object_sha256, parse_iso_date
from .web_review import package_root
from .writing_sources import digest_message, valid

OUTCOMES = {"addressed": "改到了反馈指出的问题", "partial": "改到了一部分", "missed": "这次修改仍未解决", "no_revision": "还没有实际改稿"}


def resolve_anchor(root, task, anchor, role):
    receipt = load_json(root / "receipt.json")
    binding = load_json(root / "source.json")["identity"].get("writing_session", {})
    valid(all(binding.get(k) == task[k] for k in ("host", "session_id", "attempt_id")), "反馈、前稿和改稿须属于同一次作答")
    rows = load_json(root / "conversation.json")["messages"]
    row = next((m for m in rows if m["message_id"] == anchor["message_id"] and m["role"] == role), None)
    valid(row is not None, "反馈对照的原消息或作者不符")
    quote = anchor.get("quote")
    valid(isinstance(quote, str) and quote.strip(), "缺少要对照的原句")
    attachment = anchor.get("attachment_sha256")
    if attachment:
        assets = load_json(root / "manifest.json")["attachments"]
        valid(role == "user" and anchor.get("checked_original") is True and
              any(a["attachment_id"] in row["attachment_refs"] and a["sha256"] == attachment for a in assets), "手写引句需对应核过的原稿附件")
        location = {"attachment_sha256": attachment, "checked_original": True}
    else:
        value = row["content"]
        start = anchor.get("offset")
        if start is None:
            valid(value.count(quote) == 1, "引句须在原消息中唯一，重复时指定实际字符位置")
            start = value.index(quote)
        valid(type(start) is int and start >= 0 and value[start:start + len(quote)] == quote, "引句与原消息位置不符")
        if role == "user":
            valid(learner_quote_at(row, task["task"]["prompt"], quote, start), "所引文字来自题面或引述，须核本人实际提交的部分")
        location = {"offset": start, "length": len(quote)}
    version = binding.get("message_versions", {}).get(row["message_id"], {})
    at = version.get("source_updated_at") or row["created_at"]
    return dict(package_id=receipt["package_id"], package_sha256=receipt["package_sha256"], message_id=row["message_id"],
                original_sha256=digest_message(row), role=role, at=at, quote=quote, **location)


def comparison(repo, state, owner, item, *, resolve_root=None):
    """Resolve exact excerpts within the named lesson. All coordinates count Unicode code points."""
    task = load_json(owner / "source.json")["identity"]["writing_session"]
    def resolve(anchor, role):
        root = resolve_root(anchor) if resolve_root else package_root(state, repo, anchor["package_id"])
        return resolve_anchor(root, task, anchor, role)

    from .writing_personal import skill_key
    point = skill_key(item["point_key"])
    result = item.get("result")
    valid(result in OUTCOMES and isinstance(item.get("reason"), str) and item["reason"].strip(), "反馈需要实际修改结果与判断依据")
    before = resolve(item["original"], "user")
    advice = resolve(item["feedback"], "assistant")
    after = resolve(item["revision"], "user") if item.get("revision") else None
    first = resolve(item["first_draft"], "user") if item.get("first_draft") else None
    valid((after is None) == (result == "no_revision"), "有真实改稿才可评价是否改到点上")
    time_of = lambda anchor: datetime.fromisoformat(anchor["at"].replace("Z", "+00:00"))
    valid(time_of(before) <= time_of(advice), "讲评早于所指原句")
    if first:
        first_root = resolve_root(first) if resolve_root else package_root(state,repo,first["package_id"])
        session = load_json(first_root / "source.json")["identity"]["writing_session"]
        mark = session.get("observed_stages", {}).get(first["message_id"], {})
        sealed_first = mark.get("stage")=="first_draft" and mark.get("original_sha256")==first["original_sha256"]
        if not sealed_first:
            from .learning_state import learning_events_path, load_learning_events
            sealed_first = any((w.get("attempt_id"),w.get("message_id"),w.get("original_sha256"),w.get("stage"))
                               == (task["attempt_id"],first["message_id"],first["original_sha256"],"first_draft")
                               for r in load_learning_events(learning_events_path(repo))
                               if (w := r["event"].get("writing_memory")))
        valid(sealed_first and time_of(first)<=time_of(before), "首稿引句须对应同次作品已核的首次提交")
    if after:
        valid(time_of(advice) <= time_of(after) and (before["message_id"],before["original_sha256"]) !=
              (after["message_id"],after["original_sha256"]), "实际改稿须有后续的本人原件")
    owner_id=load_json(owner/"receipt.json")["package_id"]
    valid(owner_id in {advice["package_id"], (after or advice)["package_id"]}, "反馈对照应从本包的讲评或实际改稿提交")
    def identity_of(anchor):
        return None if anchor is None else {k:anchor[k] for k in ("message_id","original_sha256","offset","quote","attachment_sha256") if k in anchor}
    identity = object_sha256([task["host"], task["session_id"], task["attempt_id"], point,
                              identity_of(before), identity_of(advice), identity_of(after),
                              *([identity_of(first)] if first else [])])
    return dict(version="writing-feedback/1", comparison_id=identity, point_key=point, original=before,
                feedback=advice, revision=after, result=result, reason=item["reason"].strip(),
                study_date=parse_iso_date((after or advice)["at"]), **({"first_draft":first} if first else {}))


def supports_comparison(pair, binding, refs):
    if binding.get("point_key") != pair["point_key"]:
        return False
    return any(
        a and binding.get("message_id") == a["message_id"]
        and any(r.get("kind") == "user_message" and r.get("package_id") == a["package_id"]
                and r.get("package_sha256") == a["package_sha256"] for r in refs)
        for a in (pair.get("first_draft"),pair["original"],pair["revision"])
    )


def _first_source_path(state, writer, pid, comparison_id):
    import re
    from .web_review import PACKAGE_ID
    valid(PACKAGE_ID.fullmatch(pid) and re.fullmatch(r"[a-f0-9]{64}",comparison_id)
          and re.fullmatch(r"EN-BATCH-\d{8}-[0-9A-F]{12}",writer["batch_id"]), "作文原稿补证的归属标识无效")
    return state/"writing-sessions/reviewed"/writer["batch_id"]/"first-draft-sources"/pid/(comparison_id+".json")


def reviewed_first_source(state, writer, pid, saved):
    path=_first_source_path(state,writer,pid,saved["comparison_id"])
    if not path.is_file():
        return None
    obj=load_json(path)
    core={k:v for k,v in obj.items() if k!="sha256"}
    valid(obj.get("schema")=="english_reviewed_first_draft_v1" and obj.get("sha256")==object_sha256(core)
          and obj.get("owner")==pid and obj.get("receipt_id")==writer["receipt_id"]
          and obj.get("writer_digest")==object_sha256(writer) and obj.get("parent_sha256")==object_sha256(saved),
          "首稿补证与原正式回执或原讲评不符")
    return obj["first_draft"]


def bind_first_source(repo, state, receipt_path, pid, comparison_id, anchor, reason):
    """Add only a verified first-submission anchor to an already committed, specific comparison."""
    from .writing_author import reviewed, verified_writer
    verified_writer(repo,state,receipt_path)
    writer=load_json(receipt_path)
    valid(writer.get("package_dispositions",{}).get(pid)=="completed" and isinstance(reason,str) and reason.strip(),
          "首稿补证需要已完成的原作文包与实际核对依据")
    decisions=reviewed(state,writer).get(pid,{})
    pairs=decisions.get("review",{}).get("feedback_reviews",[])
    parent=next((p for p in pairs if p["comparison_id"]==comparison_id),None)
    valid(parent and not parent.get("first_draft"), "原讲评未找到或已经自带首稿")
    checked=comparison(repo,state,package_root(state,repo,pid),{**parent,"first_draft":anchor})
    valid(all(checked.get(k)==v for k,v in parent.items() if k!="comparison_id"),"补证不得改变原讲评、原修订和结果")
    core=dict(schema="english_reviewed_first_draft_v1",owner=pid,receipt_id=writer["receipt_id"],writer_digest=object_sha256(writer),
              parent_sha256=object_sha256(parent),comparison_id=comparison_id,first_draft=checked["first_draft"],reason=reason.strip())
    path=_first_source_path(state,writer,pid,comparison_id)
    with exclusive_lock(path.parent/".lock"):
        previous=reviewed_first_source(state,writer,pid,parent)
        if previous is None:
            atomic_write_json(path,{**core,"sha256":object_sha256(core)})
        else:
            valid(previous==core["first_draft"],"同一讲评已核到另一处首稿，需复核原件")
        valid(reviewed_first_source(state,writer,pid,parent)==core["first_draft"],"首稿补证未读回")
    return dict(status="verified",path=str(path),comparison_id=comparison_id,formal_apply_invocation_count=0)


def publish_reviewed(state, writer, reviewed):
    """Index the private comparisons from the verified local author's immutable decisions."""
    folder = state / "writing-sessions/feedback-days"
    for pid, row in reviewed.items():
        if writer["package_dispositions"].get(pid) != "completed":
            continue
        for item in row["review"].get("feedback_reviews", []):
            key = item["comparison_id"]
            path = folder / item["study_date"] / (key + ".json")
            ids = [r["assigned_id"] for r in writer["action_results"]
                   if supports_comparison(item,r.get("writing_binding",{}),r.get("evidence_refs",[]))]
            with exclusive_lock(folder / ".lock"):
                if path.is_file():
                    saved=load_json(path)
                    original=saved["comparison"]
                    valid(saved["sha256"]==object_sha256(original) and original["comparison_id"]==key and original["result"]==item["result"] and
                          original["reason"]==item["reason"], "同一组原件的反馈判断发生冲突，需沿原回执更正")
                    if (saved["writer_receipt"]==writer["receipt_id"] and saved["actions_sha256"]==writer["actions_sha256"]
                            and original==item and saved["event_ids"]!=ids):
                        atomic_write_json(path,{**saved,"event_ids":ids})
                    continue
                atomic_write_json(path, {"comparison": item, "sha256": object_sha256(item),
                    "writer_receipt": writer["receipt_id"], "actions_sha256": writer["actions_sha256"],
                    "event_ids": ids})
