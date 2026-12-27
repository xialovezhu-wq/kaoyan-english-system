"""Recover only this saved unit's offered display blocks at their original revisions."""
from __future__ import annotations

import html
import json
from datetime import datetime
from pathlib import Path
import re

from .article_source import KEY, offered_article
from .article_workspace import database, path_for, public_blocks, saved_section
from .errors import ValidationError
from .util import bytes_sha256, file_sha256, object_sha256


def _inline_offers(attachments):
    """Only content-addressed lesson HTML already collected from the dialogue."""
    offers = {}
    for index, attachment in enumerate(attachments, 1):
        if not attachment.get("expected_sha256"):
            continue
        path = Path(attachment["path"])
        with path.open("rb") as stream:
            marker = re.fullmatch(rb"<!--english-article ([0-9a-f]{64}) (S[0-9]+)-->\n", stream.readline(128))
        if marker:
            if file_sha256(path) != attachment["expected_sha256"]:
                raise ValidationError("inline article revision changed")
            offers[f"ATT-{index:03d}"] = (marker[1].decode(), marker[2].decode())
    return offers


def _offered_sections(db, session, message, offers, source, missing):
    """An inline marker pins a manifest. A stable URL cannot distinguish two edits."""
    turn = message["metadata"]["turn_id"]
    uid = source["unit_id"]
    try:
        posted = datetime.fromisoformat(str(message.get("created_at")).replace("Z", "+00:00"))
        cutoff = posted.timestamp() if posted.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        cutoff = None
    candidates = {}
    for raw, written in db.execute(
            "SELECT manifest,written_at FROM revisions WHERE session=? AND turn=? ORDER BY revision",
            (session, turn)):
        state = json.loads(raw)
        if offers:
            digest = object_sha256(state)
            units = [unit for sha, unit in offers if sha == digest]
        else:
            if cutoff is not None and written > cutoff:
                continue
            units = [u for u, revision in state["sections"].items() if revision == state["revision"]]
        for unit in sorted(units):
            if unit not in state["sections"]:
                continue
            section = saved_section(db, state, unit)
            original = section.get("bound_original", {})
            if not (uid == unit or uid == original.get("paragraph_id") or uid.startswith(unit + "-")
                    or uid == source.get("reference_id")):
                continue
            key = (state["attempt_id"], state["section_hashes"][unit])
            candidates.setdefault(unit, {})[key] = (state, section)
    for unit, versions in candidates.items():
        if not offers and len(versions) != 1:
            missing.append("attachments.article_projection.display_revision_ambiguous")
            continue
        for state, section in versions.values():
            yield unit, state, section


def article_attachments(root, source, selected, session, temporary, *, attachments=()):
    """Called only inside native authorized Capture. Never snapshot the latest URL."""
    key = source.get("source_id","")
    if not isinstance(key,str) or not KEY.fullmatch(key) or key.startswith("SYN-") or not path_for(root,key).exists():
        return [], []
    inline = _inline_offers(attachments)
    # Preserve the original message/attachment association when replaying a
    # sealed unit that linked the article more than once in a turn.
    linked_turns = {m["metadata"]["turn_id"]: m for m in selected
                    if m["role"] == "assistant" and offered_article(m["content"], root, key)}
    uid = source["unit_id"]
    attached, missing = [], []
    with database(root,key) as db:
        for message in selected:
            if message["role"] != "assistant":
                continue
            turn = message["metadata"]["turn_id"]
            linked = linked_turns.get(turn) is message
            offers = {inline[ref] for ref in message.get("attachment_refs", ()) if ref in inline}
            if not linked and not offers:
                continue
            for unit, state, section in _offered_sections(db, session, message, offers, source, missing):
                revision = state["revision"]
                binding = state["binding"]
                if (source.get("source_hash") != binding["source_hash"] or
                        (source.get("record_sha256") and source["record_sha256"] != binding["record_sha256"])):
                    missing.append("attachments.article_projection.source_binding_changed")
                    continue
                original = section.get("bound_original",{})
                tab = uid.split("-",1)[1] if uid.startswith("Q") and "-" in uid else None
                blocks = public_blocks(section,state["binding"],unit,root=root)
                parts = []
                for b in blocks:
                    stored = next(v for v in section["blocks"] if v["id"] == b["id"])
                    if stored.get("turn") != turn or (tab and b.get("tab") != tab):
                        continue
                    if b["role"] in {"answer","review_figure"} and source.get("answer_exposure") != "protected":
                        raise ValidationError("saved_question_feedback_requires_protected_exposure")
                    parts.append("<h3>"+html.escape(b["label"])+"</h3>")
                    if "text" in b:
                        parts.append("<p>"+html.escape(b["text"])+"</p>")
                    for suggestion in b.get("suggestions",[]):
                        parts.append("<p>"+html.escape(" · ".join(suggestion.values()))+"</p>")
                    if "figure" in b:
                        figure = root / "figures" / (b["figure"]+".html")
                        if not figure.exists() or file_sha256(figure) != b["figure"]:
                            missing.append("attachments.article_figure.original_unavailable")
                        else:
                            attached.append((message,figure))
                if parts:
                    heading = html.escape(unit + " · v" + str(revision))
                    original_text = original.get("text") or original.get("tabs",{}).get(tab or "STEM","")
                    data = ("<!doctype html><meta charset=utf-8><h2>" + heading + "</h2><p>"
                            +html.escape(original_text)+"</p>"+"".join(parts)).encode()
                    file = temporary / (bytes_sha256(data)+".html")
                    file.write_bytes(data)
                    attached.append((message,file))
    return attached, missing
