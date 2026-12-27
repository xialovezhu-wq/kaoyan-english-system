"""Formally reviewed reading observations for same-day sentence practice."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
import unicodedata

from .answer_safety import contains_answer_signal
from .errors import PipelineError, ValidationError
from .evening_feedback import counts_for, grammar_for, valid_date
from .exam_lexicon import LEXICON_DB, _lookup, connect, paper_counts
from .memory_lifecycle import _verified_authority
from .memory_query import _state_identity, query_memory_context
from .memory_store import open_memory_projection, read_lifecycle
from .sentence_evidence import package_root
from .util import LOCAL_ZONE, learner_message_spans, load_json


KINDS = ("word", "phrase", "syntax")
BASES = {"mistranslation", "omission", "structure_error", "reported_unfamiliar"}


def validate_target(repo, state, point, episode, authority, originals):
    """Validate the cited learner turn once against the same formal batch as POINTS."""
    target = episode["writing_reuse"]
    required = {"basis", "form", "sense", "evidence_index"}
    if (not isinstance(target, dict) or not required <= target.keys()
            or target.keys() - required - {"grammar_id"}
            or point.partition(":")[0] not in KINDS or not isinstance(target["basis"], str) or target["basis"] not in BASES
            or any(not isinstance(target[k], str) or not 0 < len(target[k].strip()) <= 160
                   for k in ("form", "sense"))
            or contains_answer_signal(target)):
        raise ValidationError("reading reuse needs a reviewed language point, its form, contextual sense and evidence")
    if "grammar_id" in target and (not point.startswith("syntax:") or
            not isinstance(target["grammar_id"], str) or not re.fullmatch(r"[a-z0-9-]{1,80}", target["grammar_id"])):
        raise ValidationError("only syntax observations can reference a reviewed grammar pattern")
    index = target["evidence_index"]
    if type(index) is not int or not 0 <= index < len(episode["evidence"]):
        raise ValidationError("reading reuse needs the exact learner-message evidence index")
    ref = episode["evidence"][index]
    path = Path(ref.get("path", ""))
    pid = ref.get("package_id") or path.parent.name
    match = re.fullmatch(r"#?/?messages/(\d+)(?:/content)?", ref.get("locator") or "")
    packages = dict(zip((authority or {}).get("package_ids", []), (authority or {}).get("package_sha256s", []), strict=True))
    if (not _verified_authority(authority, None) or pid not in packages
            or authority.get("package_dispositions", {}).get(pid, "completed") != "completed"
            or ref.get("member", path.name) != "conversation.json" or not match):
        raise ValidationError("reading reuse requires a learner message in this completed formal reading package")
    if pid not in originals:
        root = package_root(repo, state, pid, packages[pid])
        manifest = load_json(root / "manifest.json")
        originals[pid] = (manifest, load_json(root / "conversation.json")["messages"])
    manifest, messages = originals[pid]
    source = manifest["source_identity"]
    bound_unit = source.get("unit_id") or source.get("sentence_id")
    unit = episode.get("unit_id")
    if (episode.get("study_date") != manifest["study_date"] or not episode.get("source_id")
            or episode["source_id"] not in (source.get("source_id"), source.get("reference_id"))
            or not isinstance(unit, str) or not unit or source.get("writing_session")
            or (bound_unit and re.fullmatch(r"S\d+|Q\d+-(?:STEM|[ABCD])", bound_unit) and unit != bound_unit)
            or str(source.get("source_id", "")).startswith(("WRUNIT-", "WRCOURSE-"))
            or not (source.get("source_kind") == "article" or source.get("source_article")
                    or str(source.get("reference_id", "")).startswith("EXAM-READING-"))):
        raise ValidationError("reading reuse must belong to the cited reading and original study date")
    if target.get("grammar_id") and (not source.get("source_hash") or episode.get("source_hash") != source["source_hash"]):
        raise ValidationError("a grammar frequency reference needs the original reading source hash")
    number = int(match[1])
    if (ref.get("sha256") != manifest["files"]["conversation.json"]["sha256"]
            or number >= len(messages) or not any(episode["first_attempt"] in span for span in
                learner_message_spans(messages[number], source.get("source_sentence") or ""))):
        raise ValidationError("reading reuse must quote the learner's actual words at the cited message")


def _frequencies(repo, state, rows):
    """Word/phrase totals cover all senses. Syntax needs the exact audited construction and sentence."""
    if not rows:
        return
    try:
        with closing(connect(repo / LEXICON_DB)) as conn:
            words, grammars = {}, {}
            for row in rows:
                if row["kind"] != "syntax":
                    form = row["form"]
                    if form not in words:
                        if row["kind"] == "word":
                            entry = _lookup(conn, form)
                            matches = paper_counts(conn, entry["item"], mode=entry["count_mode"])
                            modern = [r for r in matches if r["series"] == "I" and 2010 <= r["year"] <= 2026 and r["n"]]
                            words[form] = {"papers": len({r["year"] for r in modern}), "hits": sum(r["n"] for r in modern)}
                        else:
                            words[form] = counts_for(conn, form)["I"]
                    row["frequency"] = words[form]
                elif row.get("grammar_id"):
                    from .reading_preparation import query
                    source = (row["source_id"], row["source_hash"])
                    if source not in grammars:
                        try:
                            article = query(state / "reading-preparation", source_id=source[0], source_hash=source[1], repo_root=repo)
                            sentences = {u["unit_id"]: u["text"] for u in article["units"] if u["kind"] == "article"}
                            grammars[source] = grammar_for(repo, conn, sentences)
                        except (OSError, ValueError, PipelineError):
                            grammars[source] = {}
                    pattern = grammars[source].get(row["grammar_id"])
                    if pattern and row["unit_id"] in pattern["units"]:
                        row["frequency"] = pattern["counts"]["I"]
    except (OSError, ValueError, sqlite3.Error, PipelineError):
        # Keep the actual observations when the optional reference corpus is unavailable.
        pass


def _article_counts(repo, state, rows):
    """Count the displayed form in the verified article body, separately from exam-wide lemma totals."""
    from .reading_preparation import query
    bodies = {}
    for row in rows:
        row["article_exact_hits"] = None
        if row["kind"] == "syntax":
            continue
        source = row["source_id"]
        if source not in bodies:
            try:
                article = query(state / "reading-preparation", source_id=source, repo_root=repo)
                bodies[source] = [u["text"].replace("’", "'") for u in article["units"] if u["kind"] == "article"]
            except (OSError, ValueError, PipelineError):
                bodies[source] = []
        if bodies[source]:
            form = re.escape(row["form"].replace("’", "'"))
            pattern = re.compile(r"(?<![\w'-])" + form + r"(?![\w'-])", re.IGNORECASE)
            row["article_exact_hits"] = sum(len(pattern.findall(sentence)) for sentence in bodies[source])


def reading_targets(repo, state, *, day=None, source=None, kind=None, limit=None, episode_id=None, package_ids=None,
                    include_article_counts=False, common_only=False, earlier_forms=None):
    day = valid_date(day or datetime.now(LOCAL_ZONE).date().isoformat())
    if kind is not None and kind not in KINDS:
        raise ValidationError("unknown reading practice point kind")
    base = dict(study_date=day, status="ready", targets=[], available=0, formal_write_count=0)
    identity = _state_identity(state)
    try:
        if read_lifecycle(state).get("global_pending"):
            return {**base, "status": "memory_pending"}
        db, manifest = open_memory_projection(state)
        with closing(db):
            rows = db.execute("""
                SELECT e.point_key, e.episode_id, e.episode_json
                FROM episodes e JOIN points p USING(point_key)
                WHERE p.answer_safe=1 AND p.visibility='answer_free'
                  AND json_type(e.episode_json,'$.writing_reuse')='object'
                  AND json_extract(e.episode_json,'$.study_date') BETWEEN ? AND ?
                  AND (? IS NULL OR EXISTS (SELECT 1 FROM json_each(e.source_ids_json) WHERE value=?))
                  AND (? IS NULL OR e.episode_id=?)
                ORDER BY e.point_key,e.episode_id
            """, (day if earlier_forms is None else "", day, source, source, episode_id, episode_id)).fetchall()
    except (OSError, ValueError, sqlite3.Error, PipelineError):
        return {**base, "status": "memory_unavailable"}
    found = []
    reviewed = 0
    incomplete = False
    for point, eid, raw in rows:
        category = point.partition(":")[0]
        if category not in KINDS or (kind and kind != category):
            continue
        ep = json.loads(raw)
        t = ep["writing_reuse"]
        if earlier_forms is not None and t["form"].casefold() not in earlier_forms:
            continue
        ref = ep["evidence"][t["evidence_index"]]
        pid = ref.get("package_id") or Path(ref["path"]).parent.name
        if package_ids is not None and pid not in package_ids:
            continue
        reviewed += 1
        # Discovery is not authority. The native reader checks the live route, lifecycle, scope and audit.
        read = query_memory_context(repo, state, ids=[eid], max_bytes=16384)
        if read.get("generation") and read["generation"] != manifest["generation"]:
            return {**base, "status": "memory_changed"}
        verified = next((p for p in read["matched"] if read.get("generation") == manifest["generation"]
                         and p["key"] == point and p["visibility"] == "answer_free"
                         and p.get("latest_observation", {}).get("episode_id") == eid
                         and p.get("sources") and all(s["status_at_build"] == "verified" for s in p["sources"])), None)
        if not verified:
            if read.get("pending") or read.get("conflicts") or read.get("coverage", {}).get("budget_limited"):
                incomplete = True
            continue
        found.append(dict(key=point, kind=category, episode_id=eid, source_id=ep["source_id"], package_id=pid,
                          unit_id=ep["unit_id"], frequency=None,
                          **({"study_date": ep["study_date"]} if earlier_forms is not None else {}),
                          **({"source_hash": ep["source_hash"]} if t.get("grammar_id") else {}),
                          **{k: t[k] for k in ("form", "sense", "basis", "grammar_id") if k in t}))
    if common_only and found:
        from .writing_common import table, resolved_entry, MIN_HITS
        _frequencies(repo, state, [r for r in found if r["kind"]=="syntax"])
        try:
            with table(repo) as db:
                for r in found:
                    if r["kind"]!="syntax":
                        term = resolved_entry(db, r["form"])
                        r["frequency"] = {"papers":term["papers"], "hits":term["hits"]} if term else None
        except (OSError, ValueError, sqlite3.DatabaseError, PipelineError):
            return {**base,"status":"common_table_unavailable","reviewed":reviewed}
        found = [r for r in found if r["frequency"] and r["frequency"]["hits"]>=MIN_HITS]
    elif earlier_forms is None:
        _frequencies(repo, state, found)
    if include_article_counts:
        _article_counts(repo, state, found)
    if _state_identity(state) != identity:
        return {**base, "status": "memory_changed"}
    def rank(row):
        count = row["frequency"] or {"papers": 0, "hits": 0}
        return (-count["hits"], -count["papers"], row["key"], row["episode_id"])
    ordered = sorted(found, key=rank)
    return {**base, "status": "partial" if incomplete else "ready", "reviewed": reviewed,
            "available": len(ordered), "targets": ordered[:limit]}


def _check_published_targets(state, receipt, completed, targets):
    """Compare the native reader to the writer's published objects, even when discovery found nothing."""
    from .memory_query import _published_generation
    from .personal_summary import _read_record
    from .util import object_sha256

    life = read_lifecycle(state)
    rid = receipt.get("receipt_id")
    closed = life.get("pending_receipts", {}).get(rid)
    if not closed:  # Older receipts did not publish writing-reuse observations.
        return
    if (closed.get("status") != "ready" or closed["binding"]["receipt_content_sha256"] != object_sha256(receipt)
            or not closed.get("publications")):
        raise ValidationError("reading practice requires the completed writer's summary publication")
    hashes = {}
    for pub in closed["publications"]:
        if not re.fullmatch(r"EN-MEMORY-[A-F0-9]{24}", pub):
            raise ValidationError("invalid reading practice publication identity")
        published = _published_generation(state.resolve(), pub, datetime.now(LOCAL_ZONE))
        writer_hash = closed["binding"].get("writer_receipt_sha256")
        if published.get("receipt_id") != rid or writer_hash and published.get("writer_receipt_sha256") != writer_hash:
            raise ValidationError("reading practice publication differs from its writer")
        hashes.update(published["summary_hashes"])
    fields = ("key", "episode_id", "package_id", "source_id", "unit_id", "form", "sense", "basis", "grammar_id")
    returned = {tuple(row.get(name) for name in fields) for row in targets}
    withdrawn = set(life.get("invalidated_episode_ids", []))
    for key, digest in hashes.items():
        if key.partition(":")[0] not in KINDS:
            continue
        record = _read_record(state / "personal-summary", {"key": key, "sha256": digest})
        if record["visibility"] != "answer_free":
            continue
        for ep in record["episodes"]:
            target = ep.get("writing_reuse")
            if not target or ep["episode_id"] in withdrawn:
                continue
            index = target["evidence_index"]
            if type(index) is not int or not 0 <= index < len(ep["evidence"]):
                raise ValidationError("reading practice evidence index changed")
            ref = ep["evidence"][index]
            pid = ref.get("package_id") or Path(ref["path"]).parent.name
            expected = (key, ep["episode_id"], pid, ep["source_id"], ep["unit_id"],
                        target["form"], target["sense"], target["basis"], target.get("grammar_id"))
            if pid in completed and expected not in returned:
                raise ValidationError("a published reading practice observation is missing or differs from its source")


def batch_readback(repo, state, receipt):
    from .sentence_evidence import PACKAGE_ID
    from .util import object_sha256
    completed = {pid for pid, outcome in receipt.get("package_dispositions", {}).items() if outcome == "completed"}
    days = {"-".join(m.groups()) for pid in completed if (m := PACKAGE_ID.fullmatch(pid))}
    if len(days) != 1:
        return None
    pool = reading_targets(repo, state, day=days.pop(), package_ids=completed)
    _check_published_targets(state, receipt, completed, pool["targets"])
    if pool.get("reviewed") or pool["status"] != "ready":
        return {k: v for k, v in pool.items() if k != "targets"} | {
            "targets_sha256": object_sha256(pool["targets"])}
    return None


def bind_variant(repo, variant, focus, *, checks=None):
    """Bind the visible Chinese cue. Optional coach checks stay outside the saved exercise."""
    if focus == "reading_judgment" or not isinstance(variant, dict):
        raise ValidationError("reading substitutions apply to sentence production")
    from .writing_common import table, check_language, MIN_HITS
    variant = dict(variant)
    reference = variant.pop("reference_en", None)
    phrases = variant.pop("phrases", [])
    lemmas = variant.pop("lemmas", {})
    material = variant.pop("theme_items", [])
    prediction = variant.pop("prediction_id", None)
    if not isinstance(phrases,list):
        raise ValidationError("备课词组应为列表")
    prompt = variant.get("prompt_zh")
    if (not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 1000
            or not re.search(r"[\u3400-\u9fff]", prompt) or contains_answer_signal(prompt)
            or any(unicodedata.name(c, "").startswith("LATIN ") for c in unicodedata.normalize("NFKC", prompt))):
        raise ValidationError("the learner-facing sentence prompt must be in Chinese")
    if set(variant) == {"episode_id", "key", "prompt_zh"}:
        requested = [{k: variant[k] for k in ("key", "episode_id")}]
    elif set(variant) == {"targets", "prompt_zh"}:
        requested = variant["targets"]
        if not isinstance(requested, list):
            raise ValidationError("list the reading expressions used in this exercise")
        for item in requested:
            if (not isinstance(item, dict) or set(item) != {"key", "episode_id", "cue_zh"}
                    or not isinstance(item["cue_zh"], str) or not re.search(r"[\u3400-\u9fff]", item["cue_zh"])
                    or item["cue_zh"] not in prompt):
                raise ValidationError("each reading substitution needs its actual Chinese wording in the prompt")
    else:
        raise ValidationError("unknown reading variant format")
    if any(not isinstance(item[k], str) or not item[k].strip()
           for item in requested for k in ("key", "episode_id")):
        raise ValidationError("invalid reading observation identity")
    pool = reading_targets(repo, repo / "intake", common_only=True,
                           episode_id=requested[0]["episode_id"] if len(requested) == 1 else None) if requested else {
                               "study_date":datetime.now(LOCAL_ZONE).date().isoformat(),"targets":[]}
    eligible = {(r["key"], r["episode_id"]): r for r in pool["targets"]}
    bound = []
    for item in requested:
        target = eligible.pop((item["key"], item["episode_id"]), None)
        if target is None:
            raise ValidationError("reading observation is repeated or unavailable for today's sentence practice")
        if re.search(r"(?<![a-z])" + re.escape(target["form"]) + r"(?![a-z])", prompt, re.I):
            raise ValidationError("the Chinese prompt discloses the intended English expression")
        row = {k: target[k] for k in ("key", "episode_id", "source_id", "unit_id", "form", "sense")}
        row["study_date"] = pool["study_date"]
        if "cue_zh" in item:
            row["cue_zh"] = item["cue_zh"]
        bound.append(row)
    focus_forms = [row["form"] for row in bound if not row["key"].startswith("syntax:")]
    template_sources = []
    with table(repo) as db:
        from . import writing_forecast, writing_themes
        if not isinstance(material, list):
            raise ValidationError("讲义词条须为列表")
        audit = []
        selected, spans = writing_themes.reference_targets(repo, db, reference, material, checks=audit) if material else ([], [])
        version = db.execute("SELECT value FROM meta WHERE name='source_version'").fetchone()[0]
        if prediction is not None:
            if not isinstance(prediction, str) or not prediction.strip():
                raise ValidationError("invalid writing prediction identity")
            forecast = writing_forecast.load(repo)
            current = forecast and forecast["directions"].get(prediction)
            if current:
                verified = writing_themes.validate_prediction_targets(repo, current, audit)
                if not version or any(row["corpus_version"] != version for row in verified):
                    raise ValidationError("预测词与写作常考表的阅读语料版次不同")
                by_id = {row["id"]:row for row in verified}
                audit = [by_id.get(row["id"], row) for row in audit]
            elif (not (repo / writing_themes.FORECASTS).is_file() or prediction not in
                  {p["id"] for p in load_json(repo / writing_themes.FORECASTS)["predictions"]}):
                raise ValidationError("预测题须对应现行讲义或已登记的旧题方向")
        if any(re.search(r"(?<![a-z])" + re.escape(item["span"]) + r"(?![a-z])", prompt, re.I) for item in selected):
            raise ValidationError("中文任务提前给出了待写的讲义表达")
        check_forms = [*phrases, *focus_forms]
        if prediction and isinstance(reference, str):
            from . import writing_templates as templates
            if (all((repo / p).is_file() for p in (templates.GUIDE, templates.FORECASTS, templates.FIRST_PASS))
                    and load_json(repo / templates.FIRST_PASS).get("large_essay_themes")):
                # A stored template can explain a phrase, but only a checked
                # printed page can exempt it from the ordinary vocabulary test.
                _, template_sources = templates.reference_blocks(repo, db, reference, prediction, check_forms)
        proof = check_language(db,reference,check_forms,lemmas,source_spans=spans)
        if not proof["ok"]:
            raise ValidationError("参考写法含未达常考门槛、未用到或须辨义的词项："+json.dumps(proof["rejected"],ensure_ascii=False))
    if checks is not None:
        checks.extend(audit)
    primary = bound[0] if bound else {"study_date":pool["study_date"]}
    if len(bound)>1:
        primary["additional_targets"] = bound[1:]
    if selected:
        primary["theme_items"] = selected
    if prediction:
        primary["prediction_id"] = prediction
    if template_sources:
        primary["template_sources"] = template_sources
    primary["vocabulary_check"] = {"source_version":version, "minimum_hits":MIN_HITS, "reference_en":reference,
                                   "words":proof["words"], "phrases":proof["phrases"]}
    return prompt.strip(), primary
