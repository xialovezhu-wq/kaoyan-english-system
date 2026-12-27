#!/usr/bin/env python3
"""Build a review return beside study.zip. Also used by the local importer.

This file travels alone as build_return.py. Keep its dependencies in the
standard library and its checks limited to the public wire protocol.
"""
import argparse
import hashlib
import io
import json
import re
import stat
import unicodedata
import zipfile
from datetime import date, datetime, timedelta, timezone
from os import PathLike
from pathlib import Path, PurePosixPath

CONTRACT = "english-web-review-v1"
BUNDLE_SCHEMA = "english_web_bundle_v1"
ADVICE_SCHEMA = "english_web_advice_v1"
RETURN_SCHEMA = "english_web_return_v1"
RETURN_VALIDATION = "english-web-validation-v3"
TRANSCRIPT_GAP = "web_conversation_unavailable"
WEB_DECISIONS = ("propose", "skip", "needs_context", "already_formal")
COVERAGE_STATUSES = ("drafted", "no_change", "needs_context")
DRAFTS = (
    ("personal-summary", "english_personal_summary_draft_v1", "records"),
    ("vocab-export", "english_vocab_export_draft_v1", "items"),
)
PACKAGE_FIELDS = ("package_id", "package_sha256", "study_date", "source_id", "formal_status")
LOCAL_FIELDS = {"local_decision", "reviewed_formal_version", "reviewer_model", "local_review_id",
                "local_approval", "approval_id", "formal_receipt", "new_formal_version", "followup_evidence_index"}
ACTION_FIELDS = {
    "master_bank_insert": ("row",), "master_bank_update": ("record_id", "updates"),
    "mastered_insert": ("row", "mastery_evidence_kind"), "sentence_pattern_append": ("fields",),
    "sentence_pattern_merge": ("existing_sp_id", "additions"), "skip_duplicate": ("target", "item"),
    "learning_event_append": ("event",), "review_exclusion_append": ("item", "bank_id", "sentence_evidence"),
    "review_reactivation_append": ("item", "bank_id", "sentence_evidence"),
}
SUMMARY_FIELDS = ("key", "aliases", "visibility", "teaching_hint", "episodes", "history_refs")
EPISODE_FIELDS = ("episode_id", "study_date", "first_attempt", "correction", "later_observation",
                  "next_action", "hint_dependence", "evidence_refs")
VOCAB_FIELDS = ("item", "pos", "article_meaning", "priority", "priority_reason", "source_id", "source_article",
                "source_sentence", "source_translation", "usage", "review_note", "existing_bank_id", "export_reason",
                "evidence_refs", "history_refs", "generated_example", "example_status")
VOCAB_ENUMS = {"priority": ("A", "B", "C"),
               "match_status": ("same_sense", "different_sense", "not_found", "needs_context"),
               "effective_status": ("active", "mastered", "review_excluded", "reactivated", "unknown"),
               "export_decision": ("include", "exclude", "needs_context")}
VOCAB_REQUIRED_TEXT = {
    "all": ("item", "article_meaning", "priority_reason", "source_sentence", "export_reason"),
    "A/B": ("source_translation", "usage", "review_note"),
}


def return_validation(files):
    """Opt in only when the issuer actually froze this portable contract."""
    guide = files.get("contracts/typed-actions.md")
    if guide:
        try:
            if _object(guide, "typed actions").get("return_validation") == RETURN_VALIDATION:
                return RETURN_VALIDATION
        except ValueError:
            pass  # Historical guides could be prose.
    return None


def template_uncertainties(files, row, support):
    if return_validation(files) is None:
        return []
    gaps = [*row.get("missing_fields", []), TRANSCRIPT_GAP]
    if support is None:
        gaps.append("support_record: original source or segment identity unavailable")
    return list(dict.fromkeys(gaps))


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _object(data, member):
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys)
        if not isinstance(obj, dict):
            raise ValueError("expected object")
        # Reject non-finite numbers and isolated surrogates before any write.
        json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return obj
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid JSON object: " + member) from exc


def inventory(files):
    return [{"path": k, "size": len(v), "sha256": hashlib.sha256(v).hexdigest()}
            for k, v in sorted(files.items())]


def read_archive(path):
    """Check every member before trusting the manifest, without extracting it."""
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        if len(infos) > 20000 or sum(i.file_size for i in infos) > 512 * 1024 * 1024:
            raise ValueError("web ZIP exceeds the bounded archive size")
        files = {}
        for info in infos:
            p = PurePosixPath(info.filename)
            if (info.is_dir() or p.is_absolute() or ".." in p.parts or "\\" in info.filename
                    or str(p) != info.filename or info.filename in files
                    or stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1):
                raise ValueError("web ZIP contains an unsafe or duplicate member")
            files[info.filename] = archive.read(info)
    if "manifest.json" not in files:
        raise ValueError("web ZIP is missing its root manifest.json")
    manifest = _object(files["manifest.json"], "manifest.json")
    if manifest.get("files") != inventory({k: v for k, v in files.items() if k != "manifest.json"}):
        raise ValueError("web ZIP file inventory or actual hash differs")
    return manifest, files


def _covers(values, expected, *, rows=False):
    if not isinstance(values, list) or len(values) != len(expected):
        return False
    if rows:
        values = [row.get("package_id") if isinstance(row, dict) else None for row in values]
    return all(isinstance(v, str) for v in values) and set(values) == set(expected)


def _bindings(source):
    packages = source.get("packages")
    if (source.get("schema_version") != BUNDLE_SCHEMA or source.get("contract_version") != CONTRACT
            or source.get("subject") != "english"
            or not isinstance(source.get("bundle_id"), str)
            or not re.fullmatch(r"EN-BUNDLE-[A-F0-9]{24}", source["bundle_id"])
            or not isinstance(source.get("snapshot"), dict)
            or not isinstance(source["snapshot"].get("source_commit"), str)
            or not isinstance(packages, list) or not packages
            or any(not isinstance(row, dict) or not isinstance(row.get("package_id"), str)
                   or not isinstance(row.get("package_sha256"), str) for row in packages)):
        raise ValueError("invalid original English web bundle")
    bindings = {row["package_id"]: row for row in packages}
    if len(bindings) != len(packages):
        raise ValueError("duplicate original package")
    return bindings


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _public(row):
    if not isinstance(row, dict) or not LOCAL_FIELDS.isdisjoint(row):
        raise ValueError("expected a proposal object without local approval fields")


def _matches(value, rule, defs):
    """Evaluate the small schema vocabulary frozen in the three native contracts."""
    if isinstance(rule, bool):
        return rule
    if not rule:
        return True
    if "$ref" in rule:
        return _matches(value, defs[rule["$ref"].removeprefix("#/$defs/")], defs)
    if "type" in rule:
        kind = {dict: "object", list: "array", str: "string", int: "integer",
                float: "number", bool: "boolean", type(None): "null"}[type(value)]
        types = rule["type"]
        if kind not in (types if isinstance(types, list) else [types]):
            return False
    if ("enum" in rule and value not in rule["enum"]) or ("const" in rule and value != rule["const"]):
        return False
    if "not" in rule and _matches(value, rule["not"], defs):
        return False
    if "if" in rule:
        branch = "then" if _matches(value, rule["if"], defs) else "else"
        if not _matches(value, rule.get(branch, {}), defs):
            return False
    if "oneOf" in rule and sum(_matches(value, r, defs) for r in rule["oneOf"]) != 1:
        return False
    if "anyOf" in rule and not any(_matches(value, r, defs) for r in rule["anyOf"]):
        return False
    if not all(_matches(value, r, defs) for r in rule.get("allOf", ())):
        return False
    if isinstance(value, dict):
        props = rule.get("properties", {})
        other = rule.get("additionalProperties", {})
        return (set(rule.get("required", ())) <= value.keys()
                and rule.get("minProperties", 0) <= len(value) <= rule.get("maxProperties", len(value))
                and all((k in props or other is not False) and _matches(v, props.get(k, other), defs)
                        for k, v in value.items()))
    if isinstance(value, list):
        return (rule.get("minItems", 0) <= len(value) <= rule.get("maxItems", len(value))
                and (not rule.get("uniqueItems") or len(set(map(repr, value))) == len(value))
                and all(_matches(v, rule.get("items", {}), defs) for v in value))
    if isinstance(value, str):
        try:
            if rule.get("format") == "date" and date.fromisoformat(value).isoformat() != value:
                return False
            if rule.get("format") == "date-time" and datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is None:
                return False
        except ValueError:
            return False
        return (rule.get("minLength", 0) <= len(value) <= rule.get("maxLength", len(value))
                and ("pattern" not in rule or re.search(rule["pattern"], value) is not None))
    return "minimum" not in rule or value >= rule["minimum"]


def _pointer(node, fragment):
    if not fragment.startswith("/"):
        raise ValueError("invalid frozen JSON locator")
    for raw in fragment[1:].split("/"):
        key = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and key in node:
            node = node[key]
        elif (isinstance(node, list) and re.fullmatch(r"0|[1-9][0-9]*", key)
              and len(key) <= len(str(len(node))) and int(key) < len(node)):
            node = node[int(key)]
        else:
            raise ValueError("locator does not resolve in frozen document")
    return node


def _document_reader(files, inventory_paths):
    """Read each cited object once, including the original advice template."""
    cache = {}

    def read(path):
        if path not in cache:
            data = files.get(path)
            if not data or hashlib.sha256(data).hexdigest() != inventory_paths.get(path):
                raise ValueError("missing or changed original member: " + path)
            cache[path] = _object(data, path)
        return cache[path]

    return read


def _resolved(ref, read):
    document, fragment = ref["pointer"].split("#", 1)
    node = _pointer(read(f"packages/{ref['package_id']}/{document}"), fragment)
    kind = ref["kind"]
    if document == "conversation.json":
        role = "assistant" if kind == "assistant_message" else "user"
        if not isinstance(node, dict) or node.get("role") != role:
            raise ValueError("evidence kind differs from original message role")
        metadata = node.get("metadata") or {}
        if (not isinstance(metadata, dict) or metadata.get("example_only") is True
                or metadata.get("learning_evidence") is False):
            raise ValueError("message is not learner evidence")
        tags = metadata.get("evidence_tags")
        if (kind == "independent_correct_use" and tags != kind
                and not (isinstance(tags, list) and kind in tags and all(isinstance(t, str) for t in tags))):
            raise ValueError("independent evidence requires a tagged learner message")
    elif document == "manifest.json":
        if not isinstance(node, dict) or node.get("role") != kind:
            raise ValueError("evidence kind differs from original attachment role")
    elif not isinstance(node, (str, int, float, bool)) or node == "":
        raise ValueError("source pointer must identify a scalar fact")
    return node


_PLACEHOLDER = re.compile(
    r"(?:TODO|TBD|FIXME|PLACEHOLDER|待补(?:充|写)?|待填(?:写)?|占位(?:符|语)?)(?:\s*[:：].*)?"
    r"|(?:请|由|交给)?(?:本地|本机)(?:再|后续)?(?:补充|补写|填写|完善|撰写).*"
    r"|(?:please\s+)?(?:fill in|complete|write|add)\b.*\b(?:locally|on the local machine)[.!]?"
    r"|<[^<>]{1,80}>|\{\{[^{}]{1,80}\}\}", re.I | re.S)


def _placeholder(value):
    if isinstance(value, str):
        return bool(_PLACEHOLDER.fullmatch(value.strip()))
    if isinstance(value, list):
        return any(map(_placeholder, value))
    if isinstance(value, dict):
        # Transcribed answers and quotations can legitimately contain these words.
        return any(_placeholder(v) for k, v in value.items()
                   if k not in ("evidence_refs", "source_sentence", "evidence_sentence", "user_response", "reasoning"))
    return False



def _evidence(refs, bindings, inventory_paths, read=None):
    if not isinstance(refs, list) or not refs:
        raise ValueError("missing package evidence")
    for ref in refs:
        if not isinstance(ref, dict) or not _text(ref.get("package_id")) or not _text(ref.get("pointer")):
            raise ValueError("invalid evidence reference")
        if read and set(ref) != {"package_id", "package_sha256", "pointer", "kind"}:
            raise ValueError("unknown evidence fields")
        pid, pointer, kind = ref["package_id"], ref["pointer"], ref.get("kind")
        document, _, fragment = pointer.partition("#")
        if (pid not in bindings or ref.get("package_sha256") != bindings[pid]["package_sha256"]
                or f"packages/{pid}/{document}" not in inventory_paths):
            raise ValueError("evidence outside frozen package inventory")
        if not ((document == "conversation.json" and re.fullmatch(r"/messages/(0|[1-9][0-9]*)", fragment)
                 and kind in ("user_message", "assistant_message", "independent_correct_use"))
                or (document == "source.json" and fragment.startswith("/") and kind == "source_text")
                or (document == "manifest.json" and re.fullmatch(r"/attachments/(0|[1-9][0-9]*)", fragment)
                    and kind in ("question_image", "solution_image", "explanation_image", "user_work_image",
                                 "source_article_image", "other_attachment"))):
            raise ValueError("evidence pointer and kind differ")
    return [_resolved(ref, read) for ref in refs] if read else []


def _history(refs, commit, inventory_paths, read=None):
    if not isinstance(refs, list):
        raise ValueError("history_refs must be an array")
    for ref in refs:
        if (not isinstance(ref, dict) or not _text(ref.get("path")) or not _text(ref.get("locator"))
                or not isinstance(ref.get("sha256"), str) or not re.fullmatch("[0-9a-f]{64}", ref["sha256"])):
            raise ValueError("invalid history reference")
        if ref.get("origin") == "input_context":
            if inventory_paths.get(ref["path"]) != ref["sha256"]:
                raise ValueError("history reference differs from frozen input")
            if read and ref["path"].endswith(".json"):
                _pointer(read(ref["path"]), ref["locator"].removeprefix("#"))
        elif ref.get("origin") != "study_library" or ref.get("source_commit") != commit:
            raise ValueError("history reference differs from pinned Study Library")


def _transcript_part(part):
    """A part must carry actual prose or an attachment reference, not just a type."""
    if not isinstance(part, dict):
        return _text(part)
    image = part.get("image_url")
    if isinstance(image, dict):
        image = image.get("url")
    return any(_text(v) for v in (part.get("text"), part.get("file_id"), part.get("asset_pointer"), image))


def transcript_unavailable(source, files, *, advice=None):
    """Return whether every item must disclose a gap. Keep old file-presence semantics."""
    data = files.get("web_conversation.json")
    if data is None or source.get("return_validation") != RETURN_VALIDATION:
        return data is None
    if advice is None:
        advice = _object(files.get("advice.json", b""), "advice.json")
    return _check_transcript(data, advice)


def _check_transcript(data, advice):
    try:
        transcript = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid web transcript") from exc
    document = transcript if isinstance(transcript, dict) else {}
    turns = document.get("messages") if isinstance(transcript, dict) else transcript
    if transcript == advice or not isinstance(turns, list) or not turns:
        raise ValueError("a transcript must contain original turns, not advice")
    for turn in turns:
        content = turn.get("content") if isinstance(turn, dict) else None
        if (not isinstance(turn, dict) or turn.get("role") not in ("user", "assistant")
                or not (_text(content) or isinstance(content, list) and content and all(map(_transcript_part, content)))):
            raise ValueError("web transcript needs original message roles and content")
    if {t["role"] for t in turns} != {"user", "assistant"}:
        raise ValueError("incomplete transcript: record web_conversation_unavailable instead")
    if any(type(document[key]) is not bool for key in ("complete", "truncated") if key in document):
        raise ValueError("invalid web transcript completeness flags")
    return not document.get("complete", True) or document.get("truncated", False)


def _check_support(item, template, original, read, bindings, paths, missing_transcript):
    pid = item["package_id"]
    gaps = item["uncertainties"]
    if (not isinstance(gaps, list) or not all(_text(g) and not _placeholder(g) for g in gaps)
            or item["missing_fields"] != original["missing_fields"]):
        raise ValueError("invalid original missing fields or uncertainties: " + pid)
    if missing_transcript and TRANSCRIPT_GAP not in gaps:
        raise ValueError("missing web_conversation_unavailable on " + pid)
    if any(not any(g == f or g.startswith((f + ":", f + "：")) for g in gaps) for f in original["missing_fields"]):
        raise ValueError("uncertainties must preserve each original missing field on " + pid)
    record = item["support_record"]
    if record is None:
        gap_names = {re.split("[:：]", g, maxsplit=1)[0].strip().casefold() for g in gaps}
        if item["decision"] != "needs_context" or not gap_names - {"", TRANSCRIPT_GAP}:
            raise ValueError("null support requires needs_context and an evidence gap on " + pid)
        return
    schema = read("contracts/sentence-support.schema.json")["$defs"]
    frozen = template["support_record"]
    if (not _matches(record, schema["record"], schema)
            or record["package_id"] != pid or record["package_sha256"] != original["package_sha256"]
            or frozen is None or any(record[k] != frozen[k] for k in ("record_kind", "source_identity"))):
        raise ValueError("support record differs from native schema or frozen source on " + pid)
    refs = record["evidence_refs"]
    if any(r["package_id"] != pid for r in refs):
        raise ValueError("support must cite its own package")
    evidence = _evidence(refs, bindings, paths, read)
    context, history = record["paragraph_context"], record["history_episodes"]
    cues = [c for group in record["teaching_cues"].values() for c in group]
    candidates = record["vocabulary_candidates"]
    if record["record_kind"] == "protected_sidecar" and (
            context != frozen["paragraph_context"] or history or candidates or cues or "display_review" in record):
        raise ValueError("protected support must remain locator-only")
    if any(e["observed_date"] != original["study_date"] for e in history):
        raise ValueError("support history differs from original study date")
    for obj in [context, *history, *cues, *candidates, record.get("display_review", {})]:
        indexes = obj.get("evidence_ref_indexes", [])
        if (any(i >= len(refs) for i in indexes)
                or obj is context and (context["text"] is not None or context["locator"] is not None) and not indexes
                or "observed_date" in obj and not indexes):
            raise ValueError("support evidence index is missing or out of range")
        if (obj.get("state", obj.get("evidence_state")) in ("independent", "transfer_verified")
                and not any(refs[i]["kind"] == "independent_correct_use" for i in indexes)):
            raise ValueError("independent support claim lacks tagged evidence")
    selected = context["evidence_ref_indexes"]
    if context["locator"] is not None and context["locator"] not in [refs[i]["pointer"] for i in selected]:
        raise ValueError("support context locator is outside its cited evidence")
    if context["text"] is not None and (not _text(context["text"]) or not any(
            context["text"] in _prose(evidence[i]) for i in selected)):
        raise ValueError("support context text is absent from its cited evidence")


def _prose(node):
    if isinstance(node, dict):
        return node.get("content", "") if node.get("role") in ("user", "assistant") else ""
    return node if isinstance(node, str) else ""


def _check_action(action, item, bindings, evidence, read, action_ids):
    kind, refs = action["action_type"], action["evidence_refs"]
    schema = read("contracts/typed-actions.md")
    fields = {"action_id", "action_type", "reason", "evidence_refs"} | set(ACTION_FIELDS[kind])
    if (set(action) != fields or not _matches(action, schema["action_variants"][kind], schema["$defs"])
            or _placeholder(action)):
        raise ValueError("invalid native action fields or unfinished content: " + kind)
    day = item["study_date"]
    if any(bindings[r["package_id"]]["study_date"] != day for r in refs):
        raise ValueError("an action must preserve one study date")
    identity = (day, action["action_id"])
    if identity in action_ids:
        raise ValueError("duplicate web action ID for one study date")
    action_ids.add(identity)
    for name in ("row", "updates", "fields", "additions"):
        for key, value in action.get(name, {}).items():
            if key in ("id", "use_count", "use_count_increment", "appear_count"):
                continue  # These have their own native enum or integer schema.
            if key in ("matched_id", "matched_type") and value is None:
                continue
            if isinstance(value, list) and (key in ("结构拆解", "来源与示例") or name == "additions" and key != "last_used"):
                if all(map(_text, value)):
                    continue
            if not isinstance(value, str):
                raise ValueError("invalid native row text or list: " + key)
    if kind in ("master_bank_insert", "mastered_insert"):
        row = action["row"]
        if (not _text(row["item"]) or row.get("date", row.get("mastered_date")) != day
                or kind == "master_bank_insert" and not _text(row["source_article"])):
            raise ValueError("native row needs the original day, item and source")
        if kind == "master_bank_insert" and not any(row["source_sentence"] in _prose(n) for n in evidence):
            raise ValueError("new bank source is absent from raw evidence")
        if kind == "mastered_insert" and not any(
                ref["kind"] == "independent_correct_use" and row["evidence_sentence"] in node.get("content", "")
                for ref, node in zip(refs, evidence)):
            raise ValueError("mastery needs verbatim learner evidence")
    if kind == "master_bank_update":
        updates = action["updates"]
        if not _text(action["record_id"]):
            raise ValueError("bank update must identify a record")
        if "meaning" in updates and not any(updates["meaning"].casefold() in _prose(n).casefold() for n in evidence):
            raise ValueError("bank correction is absent from raw evidence")
        if "source_sentence" in updates:
            def normalize(s):
                return " ".join(unicodedata.normalize("NFC", s).split())
            if not any(ref["pointer"] == "source.json#/identity/source_sentence"
                       and normalize(updates["source_sentence"]) == normalize(_prose(n))
                       for ref, n in zip(refs, evidence)):
                raise ValueError("corrected bank sentence differs from cited original")
    if kind == "skip_duplicate" and not all(_text(action[k]) for k in ("target", "item")):
        raise ValueError("duplicate needs an item and target")
    if kind in ("review_exclusion_append", "review_reactivation_append"):
        proof = action["sentence_evidence"]
        if (not _text(action["item"]) or action["bank_id"] is not None and not _text(action["bank_id"])
                or not (_text(proof) or isinstance(proof, list) and proof and all(isinstance(p, dict) and p for p in proof))):
            raise ValueError("review status lacks a typed target or evidence")
    if kind == "learning_event_append":
        event = action["event"]
        if not _matches(event, read("contracts/learning-event.schema.json"), {}):
            raise ValueError("invalid native learning event")
        daily = event["origin"] == "daily"
        adjudication = event["kind"] == "adjudication"
        if (daily and (event["task_id"] is not None or event["source_commit"] is not None)
                or not daily and (not _text(event["task_id"]) or not _text(event["source_commit"]))
                or adjudication and event["origin"] not in ("project-A", "project-E")
                or adjudication != (event["outcome"] in ("accepted", "modified", "rejected"))
                or any(not _text(key) for ids in ("bank_ids", "sentence_pattern_ids", "concept_ids") for key in event[ids])):
            raise ValueError("invalid learning event origin or outcome")
        user_text = [_prose(n) for n in evidence if isinstance(n, dict) and n.get("role") == "user"]
        reasoning = event["reasoning"]
        if ((event["reasoning_status"] == "not_observed" and reasoning)
                or (event["reasoning_status"] != "not_observed"
                    and (not _text(reasoning) or not any(reasoning in text for text in user_text)))
                or event["correction"] and not any(event["correction"] in _prose(n) for n in evidence)):
            raise ValueError("learning event reasoning or correction lacks original evidence")
        if not adjudication and "writing_memory" not in event and (
                not _text(event["user_response"]) or not any(event["user_response"] in text for text in user_text)):
            raise ValueError("learning event response must cite original learner text")
        observed = datetime.fromisoformat(event["observed_at"].replace("Z", "+00:00"))
        if (observed.astimezone(timezone(timedelta(hours=8))).date().isoformat() != day
                and not (adjudication and event["origin"] == "project-E")
                and not (daily and any(isinstance(n, dict) and n.get("role") == "user"
                                       and n.get("created_at") == event["observed_at"] and _text(event["user_response"])
                                       and event["user_response"] in n.get("content", "") for n in evidence))):
            raise ValueError("learning event observation differs from bound study day")


def _check_vocab(row, read, history):
    sentence = row["source_sentence"]
    if sentence is not None and not isinstance(sentence, str):
        raise ValueError("vocabulary source must be text or null")
    if _text(sentence):
        matched = False
        for ref in row["evidence_refs"]:
            if ref["pointer"] != "source.json#/identity/source_sentence":
                continue
            source = read(f"packages/{ref['package_id']}/source.json")["identity"]
            article = source.get("source_article")
            if (row["source_id"] != source.get("source_id") or row.get("package_id", ref["package_id"]) != ref["package_id"]
                    or article and row["source_article"] not in (article, PurePosixPath(article).name,
                                                                 source.get("source_id"), source.get("reference_id"))):
                continue
            text = source["source_sentence"]
            whole = (source.get("reference_id") and source.get("unit_id") == source["reference_id"]
                     and not any(source.get(k) for k in ("sentence_id", "paragraph_id", "question_id", "knowledge_point_id")))
            if isinstance(text, str) and (sentence == text or whole and sentence in text.split("\n\n")):
                matched = True
                break
        if not matched:
            raise ValueError("vocabulary source sentence does not match a cited original")
    if row["export_decision"] == "needs_context":
        return
    required = VOCAB_REQUIRED_TEXT["all"] + (() if row["priority"] == "C" else VOCAB_REQUIRED_TEXT["A/B"])
    if any(not _text(row[k]) or k != "source_sentence" and _placeholder(row[k]) for k in required):
        raise ValueError("missing completed vocabulary text for tier " + row["priority"])
    bank_id, status = row["existing_bank_id"], row["effective_status"]
    if ((row["match_status"] == "same_sense" and bank_id is None)
            or row["match_status"] == "not_found" and bank_id is not None
            or row["match_status"] == "needs_context" or status == "unknown"):
        raise ValueError("unresolved vocabulary identity or status requires deferral")

    def normalize(s):
        return " ".join(s.casefold().split())

    key = normalize(row["item"])
    refs = [r for r in row["history_refs"] if r["origin"] == "study_library"]
    if history is not None:
        for ref in refs:
            hashes = history["sha256"]
            if ref["path"] in hashes and ref["sha256"] != hashes[ref["path"]]:
                raise ValueError("vocabulary history hash differs from frozen snapshot")
        if bank_id is not None and normalize(history["bank"].get(bank_id, "")) != key:
            raise ValueError("existing vocabulary ID does not identify this item in frozen bank")
        if row["match_status"] == "not_found" and any(normalize(s) == key for s in history["bank"].values()):
            raise ValueError("a frozen bank match cannot be labelled not_found")
        proof = history["status"].get(key, {})
        if (proof.get("effective_status", "active") != status
                or bank_id and proof.get("bank_id") and bank_id != proof["bank_id"]):
            raise ValueError("vocabulary status differs from local frozen ledger")
    else:
        proof = {}
    if bank_id is not None and not any(
            r["path"] == "bank/master_bank.csv" and r["locator"] == "row:" + bank_id for r in refs):
        raise ValueError("existing vocabulary ID requires its exact pinned bank row")
    if status in ("mastered", "review_excluded", "reactivated"):
        for ref in refs:
            locator = ref["locator"]
            if ref["path"] == "bank/mastered_items.csv" and status == "mastered" and not proof.get("event_id"):
                if ((bank_id and locator == "row:" + bank_id)
                        or locator.startswith("item:") and normalize(locator[5:]) == key):
                    return
            if (ref["path"] == "bank/review_exclusion_ledger.jsonl" and locator.startswith("event:")
                    and _text(locator[6:]) and (history is None or locator[6:] == proof.get("event_id"))):
                return
        raise ValueError("vocabulary status requires its original mastery or review ledger locator")


def _check_episodes(row, read, seen):
    contract = read("contracts/point-personal-summary.md")
    key = " ".join(unicodedata.normalize("NFKC", row["key"]).casefold().split())
    for episode in row["episodes"]:
        if ("first_attempt_hint_dependence" in episode
                and episode["first_attempt_hint_dependence"] not in contract["hint_dependence"]):
            raise ValueError("invalid first-attempt hint dependence")
        if "followup_status" in episode:
            status = episode["followup_status"]
            if not _text(status) or episode["hint_dependence"] not in contract["followup_hints"].get(status, ()):
                raise ValueError("summary follow-up differs from observed hint dependence")
            if status != "not_observed" and not any(
                    r["kind"] in ("user_message", "independent_correct_use") for r in episode["evidence_refs"]):
                raise ValueError("observed follow-up requires a learner message")
        ranges = {}
        for ref in episode["evidence_refs"]:
            if ref["pointer"].startswith("conversation.json#/messages/"):
                ranges.setdefault(ref["package_id"], []).append(int(ref["pointer"].rsplit("/", 1)[-1]))
        scope = (key, tuple(sorted((pid, min(nums), max(nums)) for pid, nums in ranges.items())))
        identity = (key, episode["episode_id"])
        if identity in seen or (ranges and scope in seen):
            raise ValueError("duplicate or conflicting episode ID or message range")
        seen.update((identity, scope))


def _draft_row(row, field, commit, bindings, inventory_paths, read, verified_history, seen):
    _public(row)
    _history(row.get("history_refs"), commit, inventory_paths, read)
    if field == "records":
        if (not set(SUMMARY_FIELDS).issubset(row) or not _text(row["key"])
                or row["visibility"] not in ("answer_free", "protected")
                or not isinstance(row["aliases"], list) or not all(map(_text, row["aliases"]))
                or not isinstance(row["episodes"], list) or not row["episodes"]):
            raise ValueError("invalid summary record")
        for episode in row["episodes"]:
            _public(episode)
            if (not set(EPISODE_FIELDS).issubset(episode) or not _text(episode["episode_id"])
                    or episode["hint_dependence"] not in ("none", "hint", "explanation", "not_observed")):
                raise ValueError("invalid summary episode")
            _evidence(episode["evidence_refs"], bindings, inventory_paths, read)
            if not any(bindings[r["package_id"]].get("study_date") == episode["study_date"]
                       for r in episode["evidence_refs"]):
                raise ValueError("summary date differs from original evidence")
        if read:
            _check_episodes(row, read, seen)
        return
    if (not set(VOCAB_FIELDS).issubset(row) or any(row.get(k) not in values for k, values in VOCAB_ENUMS.items())
            or not _text(row["item"]) or not _text(row["export_reason"]) or row["generated_example"] is not None):
        raise ValueError("invalid vocabulary proposal")
    _evidence(row["evidence_refs"], bindings, inventory_paths, read)
    status, decision = row["effective_status"], row["export_decision"]
    deferred = decision == "needs_context"
    if row["existing_bank_id"] is not None and not _text(row["existing_bank_id"]):
        raise ValueError("invalid existing bank ID")
    if status in ("mastered", "review_excluded") and decision == "include":
        raise ValueError("excluded item cannot be included")
    if not deferred and not _text(row["source_sentence"]):
        raise ValueError("a missing source sentence requires deferral")
    needs_history = row["existing_bank_id"] is not None or status in ("mastered", "review_excluded", "reactivated")
    if needs_history and not deferred and not any(r["origin"] == "study_library" for r in row["history_refs"]):
        raise ValueError("vocabulary status requires pinned history or deferral")
    allowed = ("pending_local_foundation", "not_required")
    if row["priority"] == "C" or decision == "exclude":
        allowed = ("not_required",)
    elif not deferred:
        allowed = ("pending_local_foundation",)
    if row["example_status"] not in allowed:
        raise ValueError("example status differs from export scope")
    if read:
        _check_vocab(row, read, verified_history)


def validate_return(source, files, *, original_files=None, verified_history=None):
    """Validate the frozen contract. Only legacy envelopes can omit the original members."""
    bindings = _bindings(source)
    required = source.get("required_return_files", [])
    known = {name + "-draft.json" for name, _, _ in DRAFTS}
    if (not isinstance(required, list) or any(not isinstance(n, str) or n not in known for n in required)
            or len(required) != len(set(required))):
        raise ValueError("invalid required_return_files")
    snapshot = source["snapshot"]
    commit = snapshot["source_commit"]
    # Early advice-only bundles may not carry a separate snapshot_id.
    if (not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit)
            or snapshot.get("snapshot_id", None if required else commit) != commit):
        raise ValueError("snapshot_id differs from pinned source_commit")
    inventory_paths = {entry["path"]: entry["sha256"] for entry in source.get("files", [])}
    read = None
    if source.get("return_validation") is not None:
        if source["return_validation"] != RETURN_VALIDATION:
            raise ValueError("unsupported original return validation contract")
        originals = {f"packages/{pid}/{name}" for pid in bindings
                     for name in ("manifest.json", "source.json", "conversation.json", "receipt.json")}
        if (not isinstance(original_files, dict) or inventory_paths.keys() - original_files.keys()
                or not originals <= inventory_paths.keys()):
            raise ValueError("v3 return validation requires the original ZIP members")
        if return_validation(original_files) != RETURN_VALIDATION:
            raise ValueError("missing original typed action contract")
        read = _document_reader(original_files, inventory_paths)
    if verified_history is not None and (not read or verified_history.get("source_commit") != commit):
        raise ValueError("vocabulary history differs from pinned snapshot")
    advice = _object(files.get("advice.json", b""), "advice.json")
    _public(advice)
    if (advice.get("schema_version") != ADVICE_SCHEMA or advice.get("bundle_id") != source["bundle_id"]
            or advice.get("source_commit") != commit):
        raise ValueError("advice identity or version differs")
    items = advice.get("items")
    if not _covers(items, bindings, rows=True):
        raise ValueError("advice must cover the exact input package set once")
    action_ids, seen = set(), set()
    if read:
        template = read("advice.template.json")
        if set(advice) != set(template):
            raise ValueError("advice must retain the original top-level fields")
        templates = {t["package_id"]: t for t in template["items"]}
        missing_transcript = transcript_unavailable(source, files, advice=advice)
    for item in items:
        _public(item)
        if item.get("support_record") is not None:
            _public(item["support_record"])
        original = bindings[item["package_id"]]
        if item.get("package_sha256") != original["package_sha256"]:
            raise ValueError("advice package hash differs")
        if any(item.get(k) != original.get(k) for k in PACKAGE_FIELDS):
            raise ValueError("advice changed an original package identity or formal status")
        if item.get("decision") not in WEB_DECISIONS:
            raise ValueError("invalid web item decision")
        if item["decision"] == "already_formal" and original.get("formal_status") != "already_formal":
            raise ValueError("already_formal requires a frozen formal receipt")
        if (not isinstance(item.get("actions"), list) or not isinstance(item.get("reason"), str)
                or any(not isinstance(action, dict) for action in item["actions"])):
            raise ValueError("advice actions/reason are missing")
        if read:
            frozen = templates[item["package_id"]]
            if set(item) != set(frozen):
                raise ValueError("advice item must retain the original fields")
            _check_support(item, frozen, original, read, bindings, inventory_paths, missing_transcript)
        for action in item["actions"]:
            _public(action)
            kind = action.get("action_type")
            if (not _text(kind) or kind not in ACTION_FIELDS or not set(ACTION_FIELDS[kind]).issubset(action)
                    or not _text(action.get("action_id")) or not _text(action.get("reason"))):
                raise ValueError("unknown or incomplete typed action")
            evidence = _evidence(action.get("evidence_refs"), bindings, inventory_paths, read)
            if read:
                _check_action(action, item, bindings, evidence, read, action_ids)
            if kind == "master_bank_insert" and (not isinstance(action["row"], dict)
                                                  or action["row"].get("id") not in ("", None)):
                raise ValueError("new bank IDs are allocated locally")
            if kind == "mastered_insert" and (action["mastery_evidence_kind"] != "independent_correct_use"
                                              or not any(r["kind"] == "independent_correct_use" for r in action["evidence_refs"])):
                raise ValueError("mastery requires independent evidence")
    for name, schema, field in DRAFTS:
        member = name + "-draft.json"
        if member not in files:
            if member in required:
                raise ValueError("required enhancement draft missing: " + member)
            continue
        draft = _object(files[member], member)
        _public(draft)
        coverage = draft.get("package_coverage")
        if (draft.get("schema_version") != schema or draft.get("bundle_id") != source["bundle_id"]
                or draft.get("source_commit") != commit or not isinstance(draft.get(field), list)
                or any(not isinstance(row, dict) for row in draft[field])
                or not _covers(draft.get("package_ids"), bindings) or not _covers(coverage, bindings, rows=True)
                or any(row.get("status") not in COVERAGE_STATUSES
                       or not isinstance(row.get("reason"), str) or not row["reason"].strip() for row in coverage)):
            raise ValueError("enhancement draft identity or package coverage differs: " + member)
        for row in draft[field]:
            _draft_row(row, field, commit, bindings, inventory_paths, read, verified_history, seen)
    return items


def _return_path(source, original_files, output):
    expected = None
    if "PART_PROMPT.txt" in original_files:
        prompt = original_files["PART_PROMPT.txt"].decode("utf-8")
        declared = re.findall(r"(?:^|\s)return=(\S+)", prompt)
        if declared:
            if len(declared) != 1 or not re.fullmatch(r"advice-part-[0-9]{3,}\.zip", declared[0]):
                raise ValueError("invalid return filename in PART_PROMPT.txt")
            expected = declared[0]
        elif source.get("return_validation"):
            raise ValueError("missing return filename in PART_PROMPT.txt")
    if output is None:
        return Path(expected or "advice.zip")
    if expected and isinstance(output, (str, PathLike)):
        name = Path(output).name
        # Old programmatic callers can keep their private storage aliases.
        if name != expected and (source.get("return_validation") or name.startswith("advice-part-")):
            raise ValueError("PART_PROMPT.txt requires " + expected)
    return output


def build(input_zip, advice_path, output=None, conversation=None, personal_summaries=None, vocab_draft=None):
    raw = input_zip.read_bytes()
    source, original_files = read_archive(io.BytesIO(raw))
    output = _return_path(source, original_files, output)
    files = {"advice.json": advice_path.read_bytes()}
    if conversation is not None:
        files["web_conversation.json"] = conversation.read_bytes()
    for (name, _, _), path in zip(DRAFTS, (personal_summaries, vocab_draft)):
        if path is not None:
            files[name + "-draft.json"] = path.read_bytes()
    validate_return(source, files, original_files=original_files)
    manifest = {"schema_version": RETURN_SCHEMA, "contract_version": CONTRACT, "subject": "english",
                "bundle_id": source["bundle_id"], "source_commit": source["snapshot"]["source_commit"],
                "input_zip_sha256": hashlib.sha256(raw).hexdigest(), "files": inventory(files)}
    files["manifest.json"] = json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode()
    if isinstance(output, (str, PathLike)):
        target = Path(output).resolve()
        inputs = (input_zip, advice_path, conversation, personal_summaries, vocab_draft)
        if target.exists() and any(target.samefile(p) for p in inputs if p is not None):
            raise ValueError("output ZIP must not overwrite an input file")
    else:
        can_read = getattr(output, "readable", lambda: hasattr(output, "read"))()
        can_seek = getattr(output, "seekable", lambda: hasattr(output, "seek") and hasattr(output, "tell"))()
        if not can_seek or (not can_read and not isinstance(getattr(output, "name", None), (str, PathLike))):
            raise ValueError("output ZIP stream must support readback")
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        stream = archive.fp
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, (1980,1,1,0,0,0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    # ZipFile closes path-backed outputs but leaves caller-owned streams open.
    # Reopen the completed archive only after its central directory is written.
    try:
        if getattr(stream, "closed", False):
            saved_manifest, saved = read_archive(output)
        elif isinstance(getattr(stream, "name", None), (str, PathLike)) and not getattr(
                stream, "readable", lambda: hasattr(stream, "read"))():
            saved_manifest, saved = read_archive(stream.name)
        else:
            position = stream.tell()
            try:
                saved_manifest, saved = read_archive(stream)
            finally:
                stream.seek(position)
    except (OSError, EOFError, zipfile.BadZipFile) as exc:
        raise ValueError("could not reopen completed return ZIP") from exc
    if saved_manifest != manifest or saved != files:
        raise ValueError("completed return ZIP differs from validated manifest or deliverables")
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--advice", type=Path, required=True)
    parser.add_argument("--conversation", type=Path)
    parser.add_argument("--personal-summaries", type=Path)
    parser.add_argument("--vocab-draft", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        print(build(args.input, args.advice, args.output, args.conversation, args.personal_summaries, args.vocab_draft))
    except ValueError as exc:
        parser.error(str(exc))
