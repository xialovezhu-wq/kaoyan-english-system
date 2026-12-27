"""Course sources, dated Part B practice and readback of reviewed writing attempts."""
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
import argparse
import json
import re
import sqlite3

from .errors import PipelineError, ValidationError
from .answer_safety import contains_answer_signal
from .util import LOCAL_ZONE, bytes_sha256, file_sha256, load_json
from .writing_materials import COURSE, EDITION, edition_path, inside, lines, verified_page
from . import writing_theme_vocab as vocabulary
from . import writing_forecast

BOOK = COURSE / "主题词与主题句.json"
FORECASTS = COURSE / "大作文预测与图源.json"
SENTENCES = {"independent_sentence", "guided_sentence", "sentence_help_unknown"}
RESULTS = SENTENCES | {"fragment", "needs_work"}


def items_by_id(book):
    items = [item for group in book["groups"] for item in group["items"]]
    catalog = {item["id"]: item for item in items}
    if len(catalog) != len(items):
        raise ValidationError("讲义条目编号重复，不能合并不同练写记录")
    return catalog


def same_form(db, printed, used):
    from .writing_common import candidates
    return (printed == used or printed == "one's" and used in {"my","your","his","her","our","their","its"}
            or bool(candidates(db, printed) & candidates(db, used)))


def tokens(text):
    from .exam_lexicon import WORD, key
    return [key(m.group()) for m in WORD.finditer(text)]


def _literal_matches(text, phrase):
    """Allow sentence capitalization while retaining US/us and WHO/who distinctions."""
    expected = tokens(phrase)
    pattern = r"(?<![\w'’-])" + re.escape(phrase) + r"(?![\w'’-])"
    for match in re.finditer(pattern, text, re.I):
        if expected and tokens(match.group()) == expected:
            yield match


def _native_page(repo, digest, page):
    """A catalog entry alone never grants a common-word exemption."""
    if type(page) is not int or page < 1 or not isinstance(digest, str) or not digest:
        raise ValidationError("主题词缺少可定位的原页或版次")
    path = edition_path(repo, EDITION)
    if not path.is_file():
        return None
    catalog = load_json(path)
    if catalog.get("schema") != "english_writing_reference_edition_v1":
        return None
    sources = [k for k, row in catalog["sources"].items() if row["sha256"] == digest]
    if not sources:
        return None
    if len(sources) != 1:
        raise ValidationError("主题词的讲义来源不唯一")
    source, = sources
    try:
        bundle = Path(catalog["bundle"]).resolve(strict=True)
        index = inside(bundle, "indexes/pages.jsonl")
        before = file_sha256(index)
        checked = verified_page(repo, EDITION, source, page)
        pages = [row for row in lines(index) if row.get("source_id") == source and row.get("pdf_page") == page]
        if (len(pages) != 1 or checked["sha256"] != digest or pages[0].get("source_sha256") != digest
                or load_json(path) != catalog or file_sha256(index) != before):
            raise ValidationError("讲义原页与已核版本不符")
        row, = pages
        if not row.get("native_text_path") or not row.get("native_text_sha256"):
            return None
        raw = inside(bundle, row["native_text_path"]).read_bytes()
        if bytes_sha256(raw) != row["native_text_sha256"]:
            raise ValidationError("讲义原页文字已变")
        return " ".join(raw.decode("utf-8").split())
    except FileNotFoundError:
        return None


def validate_prediction_targets(repo, current, checked):
    """Check one current prompt. Evidence is transient and is not a learner result."""
    from .exam_lexicon import LEXICON_DB, connect, key
    from .writing_common import reading_counts, source_version
    terms = [row for row in checked if "layer" in row]
    core = [row for row in terms if row["layer"] == "core"]
    if (not 2 <= len(core) <= 3 or any(row["id"] not in current["term_ids"] for row in terms)
            or len({row["id"] for row in core}) != len(core)
            or len({key(row["span"]) for row in core}) != len(core)
            or any(not isinstance(row.get(k), str) or not row[k].strip() for row in core for k in ("en","zh"))):
        raise ValidationError("新仿题须核本方向两至三个不同的核心词及其双语原写")
    with closing(connect(repo / LEXICON_DB)) as source:
        version = source_version(source)
        counts = reading_counts(source, [key(row["span"]) for row in terms], exact=True)
    return [{**row, "reading_exact":counts[key(row["span"])], "corpus_version":version} for row in terms]


def reference_targets(repo, db, reference, requested, *, checks=None):
    """Bind actual spans, returning the original saved fields and only verified exemptions."""
    from .exam_lexicon import key
    if not isinstance(requested, list) or not isinstance(reference, str):
        raise ValidationError("讲义练句需提供词条清单及备课英文")
    book = vocabulary.apply_book(load_json(repo / BOOK), vocabulary.load_review(repo))
    catalog = items_by_id(book)
    forecast = writing_forecast.load(repo)
    ambiguous = set()
    if forecast:
        current = writing_forecast.vocabulary(forecast)
        ambiguous = set(current).intersection(catalog)
        catalog.update(current)
    bound, spans, seen, pages = [], [], set(), {}
    for entry in requested:
        if (not isinstance(entry, dict) or set(entry) != {"id", "span"}
                or not isinstance(entry["id"], str)):
            raise ValidationError("讲义目标须含词条 ID 和本句实际英文片段")
        if entry["id"] in ambiguous:
            raise ValidationError("讲义与预测词条标识冲突")
        target = catalog.get(entry["id"])
        span = entry["span"]
        if not target or entry["id"] in seen or not isinstance(span, str) or not span.strip():
            raise ValidationError("讲义目标未知、重复或缺少实际用法")
        seen.add(entry["id"])
        printed = target.get("printed_form", target["en"])
        b = tokens(span)
        if not b or (target.get("kind") != "S" and (len(span) > 200 or " ".join(b) != key(span))):
            raise ValidationError("预测词频需绑定连续的英文词块")
        matched = next((form for form in (target["en"], printed, *target.get("production_forms", []))
                        if len(tokens(form)) == len(b)
                        and all(same_form(db, x, y) for x, y in zip(tokens(form), b))), None)
        if matched is None:
            raise ValidationError("所引英文与讲义词条不符：" + entry["id"])
        matches = list(_literal_matches(reference, span))
        if not matches:
            raise ValidationError("备课英文里缺少所引词条：" + entry["id"])
        digest = target.get("source_sha256") or book["sha256"]
        locator = digest, target["page"]
        if locator not in pages:
            pages[locator] = _native_page(repo, *locator)
        page = pages[locator]
        printed_form = " ".join(printed.split())
        verified = bool(page and any(_literal_matches(page, printed_form))
                        and len(tokens(printed)) == len(b)
                        and all(same_form(db, x, y) for x, y in zip(tokens(printed), b)))
        if verified:
            spans.extend(m.span() for m in matches)
        binding = {"id": entry["id"], "span": span, "printed_form": printed,
                   "pdf_page": target["page"], "source_sha256": digest}
        if "reading_review" in target:
            binding.update(current_form=target["en"], matched_form=matched, reading_review=target["reading_review"])
        bound.append(binding)
        if checks is not None:
            row = {**binding, "source_check":"verified_page" if verified else "catalog_only"}
            if target.get("kind") == "forecast_word":
                row.update(en=target["en"], zh=target.get("zh"), layer=target.get("layer"))
            checks.append(row)
    return bound, spans


def _stored_core(repo, catalog, prediction, binding):
    """Reopen only an unchanged forecast binding from an older, layer-free exercise."""
    from .exam_lexicon import key
    from .writing_common import table

    try:
        ident = binding["id"]
        direction = catalog["directions"][prediction]
        term = catalog["terms"][ident]
        span, original = binding["span"], binding["printed_form"]
        if (term["id"] != ident or ident not in direction["term_ids"] or term.get("layer") != "core"
                or not binding.get("source_sha256") or binding["source_sha256"] != catalog["source"]["sha256"]
                or type(binding["pdf_page"]) is not int or binding["pdf_page"] != term["page"]
                or original != term.get("printed_form", term["en"])
                or not isinstance(span, str) or not span.strip() or len(span) > 200
                or " ".join(tokens(span)) != key(span)):
            return False
        used = tokens(span)
        options = [tokens(f) for f in (term["en"], original, *term.get("production_forms", []))]
        if used in options:
            return True
        with table(repo) as db:
            return any(len(form) == len(used) and all(same_form(db, a, b) for a, b in zip(form, used))
                       for form in options)
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error, PipelineError):
        return False


def question_use_review(reading_target, original_text, *, repo=None):
    """Locate literal uses in this revision. Neither a hit nor a miss grades the learner."""
    if not reading_target or not reading_target.get("prediction_id"):
        return []
    terms = reading_target.get("theme_items", [])
    catalog = None
    if repo is not None and any("layer" not in term for term in terms):
        try:
            catalog = writing_forecast.load(repo)
        except (OSError, ValueError, PipelineError):
            pass
    rows = []
    for term in terms:
        if term.get("layer") != "core" and ("layer" in term or not catalog or not _stored_core(
                repo, catalog, reading_target["prediction_id"], term)):
            continue
        phrase = r"\s+".join(re.escape(word) for word in term["span"].split())
        matches = [{"offset": m.start(), "quote": m.group()} for m in
                   re.finditer(r"(?<![\w'’-])" + phrase + r"(?![\w'’-])", original_text, re.I)
                   if tokens(m.group()) == tokens(term["span"])]
        rows.append({"id":term["id"], "span":term["span"], "matched_spans":matches,
                     "status":"literal_match" if matches else "not_found"})
    return rows


def safe_results(uses):
    return [{"id": item["id"], "result": item["result"]} for item in uses]


def validate_uses(repo, event, authored, checked_image=False):
    """The author assesses meaning. Admission binds each assessment to this learner's work."""
    w = event["writing_memory"]
    uses = w["theme_uses"]
    if not isinstance(uses, list) or not uses or w["stage"] not in {"first_draft","revision","transfer"}:
        raise ValidationError("讲义和预测练写只从本人的实际作答取证")
    catalog = items_by_id(vocabulary.apply_book(load_json(repo / BOOK), vocabulary.load_review(repo)))
    forecasts = {p["id"] for p in load_json(repo / FORECASTS)["predictions"]} if (repo / FORECASTS).is_file() else set()
    forecast = writing_forecast.load(repo)
    if forecast:
        catalog.update(writing_forecast.vocabulary(forecast))
        forecasts.update(forecast["directions"])
    seen = set()
    for item in uses:
        if not isinstance(item, dict) or set(item) != {"id","result","quote"}:
            raise ValidationError("逐项填写讲义或预测 ID、练写结果与本人原句")
        ident, result, quote = item["id"], item["result"], item["quote"]
        if ident in seen or ident not in catalog and ident not in forecasts or result not in RESULTS:
            raise ValidationError("未知或重复的讲义、预测条目或作答结果")
        seen.add(ident)
        if not isinstance(quote, str) or not quote.strip() or not (checked_image or any(quote in s for s in authored)):
            raise ValidationError("练写依据必须能定位到本人原答或已核的手写附件")
        if result in SENTENCES and len(re.findall(r"[a-zA-Z]+", quote)) < 2:
            raise ValidationError("整句练写需要本人实际写出的英文句子")
        if result in SENTENCES and ident in catalog and catalog[ident]["kind"] != "S":
            from .writing_common import table
            entry = catalog[ident]
            forms = [tokens(form) for form in [entry["en"], entry.get("printed_form", entry["en"]),
                                               *entry.get("production_forms", [])]]
            written = tokens(quote)
            if written in forms:
                raise ValidationError("只写出目标词块时请记 fragment，并保留原题串句")
            windows = [(form, written[i:i + len(form)]) for form in forms if form
                       for i in range(len(written) - len(form) + 1)]
            if not windows:
                raise ValidationError("这句中尚未找到指定讲义词或搭配的实际使用：" + ident)
            if not any(form == window for form, window in windows):
                with table(repo) as db:
                    if not any(all(same_form(db, a, b) for a, b in zip(form, window)) for form, window in windows):
                        raise ValidationError("这句中尚未找到指定讲义词或搭配的实际使用：" + ident)
        proof = w.get("writing_task", {})
        if result == "independent_sentence" and (event["hint_dependence"] != "none" or w["stage"] == "revision"
                or proof and (proof.get("task_cue") != "none" or proof.get("answer_support") != "none")):
            raise ValidationError("定向提示、帮助未知或当前订正不能计作独立整句")
        if result == "guided_sentence" and event["hint_dependence"] not in {"hint","explanation"} and proof.get("task_cue") not in {"form","function"}:
            raise ValidationError("提示后用对须有本轮提示依据")


def scheduled(plan, day, forecast=None):
    rotation = plan.get("large_essay_themes")
    latest = writing_forecast.assigned(forecast, day)
    existing = rotation and rotation["from"] <= day.isoformat() <= plan["end"]
    if not existing and not latest:
        return None
    start = date.fromisoformat(rotation["from"]) if rotation else None
    rounds = []
    for lag in [0, *(rotation or {}).get("review_after_days", [])]:
        if type(lag) is not int or lag < 0:
            raise ValidationError("复习间隔须是非负整数")
        original = day - timedelta(days=lag)
        slot = (original - start).days if start else -1
        row = (rotation["first_pass"][slot] if rotation and original.isoformat() <= plan["end"]
               and 0 <= slot < len(rotation["first_pass"]) else {})
        angles = row.get("predictions", [])
        legacy = []
        if latest:
            ident = writing_forecast.assigned(forecast, original)
            if lag and not ident:
                legacy = angles
            angles = [ident] if ident else []
        if row or angles:
            rounds.append({"days_since_introduction": lag, "groups": row.get("groups", []), "predictions": angles,
                           **({"legacy_review":legacy} if legacy else {})})
    result = {"date": day.isoformat(), "rounds": rounds, "coach_entry": "themes day"}
    if latest:
        result.update(edition=forecast["edition"], primary_prediction=latest, parts=["A", "B"])
    return result


def verified_uses(state, day):
    """Read only published, current writing episodes. Old episodes carry no syllabus credit."""
    from .memory_lifecycle import read_lifecycle
    from .memory_query import _state_identity
    from .memory_store import open_memory_projection
    identity = _state_identity(state)
    life = read_lifecycle(state)
    if life.get("global_pending") or any(k.startswith("writing_skill:") for k in life["pending_keys"]):
        return "pending", []
    rows = []
    try:
        db, _ = open_memory_projection(state)
        with closing(db):
            for r in db.execute("""
                SELECT p.point_key, p.summary_sha256, e.episode_id, e.episode_json
                FROM episodes e JOIN points p USING(point_key)
                WHERE p.point_key LIKE 'writing_skill:%' AND p.answer_safe=1
                  AND p.visibility='answer_free' AND json_extract(p.audit_json,'$.status')='verified'
                  AND json_type(e.episode_json,'$.theme_results')='array'
                  AND json_extract(e.episode_json,'$.study_date') <= ?
                ORDER BY e.occurred_at, e.episode_id
            """, (day.isoformat(),)):
                if r["episode_id"] in life["invalidated_episode_ids"]:
                    continue
                if (r["point_key"] in life["invalidated_summary_keys"] and
                        life["accepted_summary_hashes"].get(r["point_key"]) != r["summary_sha256"]):
                    continue
                ep = json.loads(r["episode_json"])
                for item in ep["theme_results"]:
                    rows.append({**item, "day": ep["study_date"], "attempt": ep["attempt_id"],
                                 "episode_id": r["episode_id"]})
    except (OSError, ValueError, PipelineError, sqlite3.Error):
        return "unavailable", []
    return ("ready", rows) if identity == _state_identity(state) else ("pending", [])


def progress(identifiers, rows, day):
    by_item = defaultdict(list)
    for row in rows:
        by_item[row["id"]].append(row)
    result = {}
    for key in identifiers:
        history = by_item[key]
        good_days = sorted({r["day"] for r in history if r["result"] in SENTENCES})
        last = history[-1] if history else None
        due = None
        if last:
            gap = (1, 2, 4, 7)[min(max(len(good_days) - 1, 0), 3)] if last["result"] in SENTENCES else 1
            due = date.fromisoformat(last["day"]) + timedelta(days=gap)
        result[key] = {"last_result": last["result"] if last else None,
                       "last_practiced": last["day"] if last else None,
                       "sentence_days": len(good_days), "attempts": len({r["attempt"] for r in history}),
                       "next_review": due.isoformat() if due else None,
                       "due": bool(due and due <= day),
                       "used_today": bool(good_days and good_days[-1] == day.isoformat())}
    return result


def image_by_number(images, number):
    """Modern image IDs are independent of order. Only an entirely unnumbered edition is positional."""
    if (type(number) is not int or number < 1 or not isinstance(images, list)
            or not all(isinstance(row, dict) for row in images)):
        return None
    if not any("number" in row for row in images):
        return images[number - 1] if number <= len(images) else None
    indexed = {}
    for row in images:
        ident = row.get("number")
        if type(ident) is not int or ident < 1 or ident in indexed:
            return None
        indexed[ident] = row
    return indexed.get(number)


def _materials(angle, materials):
    """Resolve only links explicitly assigned to this angle, never a neighboring topic's image."""
    def locator_only(row):
        if isinstance(row, str):
            return row if row.strip() and not contains_answer_signal(row) else None
        if (not isinstance(row, dict) or row.get("answer_exposure") not in (None, "answer_free")
                or row.get("visibility") in ("protected", "hidden_until_review", "protected_reference_only")):
            return None
        # This projection identifies a source. It never carries a model answer,
        # a permission record, or an embedded lesson from the source catalog.
        fields = ("source_id", "image", "url", "source_url", "sha256", "pdf_page",
                  "source_pdf_page", "year", "title", "form", "credit")
        link = {k:row[k] for k in fields if type(row.get(k)) in (str, int) and not contains_answer_signal(row[k])}
        return link if any(isinstance(link.get(k), str) and link[k].strip()
                           for k in ("source_id", "image", "url", "source_url")) else None

    def assigned(field, locator, catalog):
        if locator not in angle:
            return locator_only(angle.get(field))
        rows, ident = materials.get(catalog), angle[locator]
        if isinstance(rows, dict) and isinstance(ident, str) and ident.strip():
            return locator_only(rows.get(ident))
        return None

    image = angle.get("screenshot")
    if "image_number" in angle:
        record = image_by_number(materials.get("images"), angle["image_number"])
        image = (locator_only(record) or {}).get("image")
    linked = {"screenshot": locator_only(image) if isinstance(image, str) else None,
              "recent_exam": assigned("recent_exam", "model_question", "exam_models"),
              "real_example": assigned("real_example", "case", "cases")}
    return {**linked, "material_status": {k:"linked" if v else "unavailable" for k, v in linked.items()}}


def _prior_materials(out, rotation, introduced, legacy, materials, observed, status):
    """Keep fixed review dates and unfinished work separate from the current assignment."""
    outstanding = [k for k in introduced if not observed[k]["last_result"] or observed[k]["due"]] if status == "ready" else None
    out["legacy_outstanding_predictions"] = outstanding
    due = dict.fromkeys(k for row in rotation["rounds"] for k in row.get("legacy_review", []))
    due.update(dict.fromkeys(outstanding or []))
    available, unavailable = [], []
    for ident in due:
        row = legacy.get(ident)
        if (not row or not isinstance(row.get("title"), str) or not row["title"].strip()
                or row.get("answer_exposure") not in (None, "answer_free")
                or row.get("visibility") in ("protected", "hidden_until_review", "protected_reference_only")
                or contains_answer_signal(row.get("title"))):
            unavailable.append(ident)
            continue
        locators = {k:row[k] for k in ("image_number", "model_question", "case")
                    if type(row.get(k)) in (int, str) and not contains_answer_signal(row[k])}
        available.append({"id":ident, "title":row["title"], **locators, **_materials(row, materials),
                          "practice":observed.get(ident)})
    out["legacy_review_materials"] = available
    if unavailable:
        out["legacy_unavailable_predictions"] = unavailable
        out["legacy_review_status"] = "partial" if available else "unavailable"


def _today_submissions(state, day):
    """Private, day-bounded recovery from Capture. No theme credit or grading is inferred."""
    from .packages import validate_conversation_package
    from .util import learner_message_spans, object_sha256, parse_iso_date
    from .writing_sessions import SCHEMA
    from .writing_sources import digest_message
    result = {"status":"ready", "study_date":day.isoformat(), "items":[], "formal_write_count":0}
    journals = {}
    for root in sorted((state / "packages" / day.isoformat()).glob("EN-PKG-*")):
        try:
            source = load_json(root / "source.json")["identity"]
            binding = source.get("writing_session", {})
            if binding.get("schema") != SCHEMA:
                continue
            manifest = validate_conversation_package(root)
            if (manifest["study_date"] != day.isoformat() or manifest["package_id"] != root.name
                    or manifest["source_identity"] != source):
                raise ValidationError("作文作答与本地学习日或原包不符")
            task = binding["task"]
            # A checkpoint can classify a previously sealed message without resealing it.
            journal_id = object_sha256(binding["host"] + ":" + binding["session_id"])
            journal = state / "writing-sessions" / journal_id / "session.json"
            if journal_id not in journals:
                journals[journal_id] = load_json(journal) if journal.is_file() else {}
            book = journals[journal_id]
            capture = next((c for c in book.get("captures", []) if c["package_id"] == root.name and
                            c["sha256"] == manifest["package_canonical_sha256"] and
                            c["attempt_id"] == binding["attempt_id"]), None)
            for index, message in enumerate(load_json(root / "conversation.json")["messages"]):
                mid = message["message_id"]
                mark = binding.get("observed_stages", {}).get(mid, {})
                if not mark and capture:
                    current = book.get("annotations", {}).get(mid, {})
                    if current and current.get("original_sha256") == capture["messages"].get(mid):
                        mark = current
                if mark.get("stage") not in {"first_draft","revision","transfer"}:
                    continue
                version = binding.get("message_versions", {}).get(mid, {})
                at = version.get("source_updated_at") or message["created_at"]
                if (message["role"] != "user" or digest_message(message) != mark["original_sha256"]
                        or parse_iso_date(at) != day.isoformat()):
                    raise ValidationError("本日原答的作者、版本或日期待核")
                authored = list(learner_message_spans(message, task["prompt"]))
                if not authored and not message.get("attachment_refs"):
                    continue
                result["items"].append({"package_id":root.name, "package_sha256":manifest["package_canonical_sha256"],
                    "attempt_id":binding["attempt_id"], "task_id":task["task_id"], "prompt":task["prompt"],
                    "message_id":mid, "pointer":f"conversation.json#/messages/{index}", "at":at,
                    "original_sha256":mark["original_sha256"], "stage":mark["stage"], "authored":authored,
                    "attachment_refs":message.get("attachment_refs", [])})
        except (OSError, ValueError, KeyError, TypeError, PipelineError):
            result["status"] = "partial"
    result["items"].sort(key=lambda r:datetime.fromisoformat(r["at"].replace("Z","+00:00")))
    if not result["items"] and result["status"] == "ready":
        result["status"] = "no_verified_submission"
    return result


def coach_day(repo, state, day, *, detailed=False, group_id=None):
    review = vocabulary.load_review(repo)
    book = vocabulary.apply_book(load_json(repo / BOOK), review)
    forecast = writing_forecast.load(repo)
    latest = writing_forecast.assigned(forecast, day)
    # A current edition may be installed without the former screenshot book
    # or its practice calendar. Never synthesize missing legacy assignments.
    legacy_path, calendar = repo / FORECASTS, repo / COURSE / "考前逐日计划.json"
    materials = load_json(legacy_path) if legacy_path.is_file() or not latest else {"predictions": []}
    plan = load_json(calendar) if calendar.is_file() or not latest else {}
    syllabus = plan.get("large_essay_themes") or {}
    rotation = scheduled(plan, day, forecast)
    groups = {g["id"]: g for g in book["groups"]}
    targets = items_by_id(book)
    legacy = {r["id"]: r for r in materials.get("predictions", [])}
    first_pass = syllabus.get("first_pass", [])
    if len(targets) != sum(len(g["items"]) for g in book["groups"]):
        raise ValidationError("讲义条目编号重复，不能合并不同练写记录")
    if syllabus:
        group_ids = {gid for slot in first_pass for gid in slot["groups"]}
        angle_ids = {pid for slot in first_pass for pid in slot["predictions"]}
        if (len(groups) != len(book["groups"]) or group_ids != set(groups)
                or len(legacy) != len(materials.get("predictions", []))
                or (legacy_path.is_file() and angle_ids != set(legacy))):
            raise ValidationError("作文轮练与已登记的讲义组、原预测方向不符")
    start = date.fromisoformat(syllabus["from"]) if syllabus else day
    # A calendar slot from the switch date onwards introduced the new topic.
    # A displaced legacy ID on that date must never become overdue.
    switch = date.fromisoformat(forecast["effective_from"]) if latest else day
    last = date.fromisoformat(plan["end"]) if syllabus else day
    past = first_pass[:max(0, min((day - start).days, (last - start).days + 1))]
    introduced = dict.fromkeys(pid for slot in past[:max(0, (switch - start).days)] for pid in slot["predictions"])
    predictions = forecast["directions"] if latest else legacy
    forecast_words = {}
    if latest:
        forecast_words = writing_forecast.vocabulary(forecast)
    status, rows = verified_uses(state, day)
    if latest and status == "ready":
        # A verified pre-switch attempt remains evidence even if the old calendar is offline.
        for row in rows:
            if row["id"] in legacy and row["day"] < forecast["effective_from"]:
                introduced.setdefault(row["id"], None)
    if latest and set(introduced).intersection(predictions):
        raise ValidationError("新旧预测方向编号重叠，无法核实练写归属")
    observed = progress([*targets, *predictions, *forecast_words, *introduced], rows, day) if status == "ready" else {}
    if group_id:
        if group_id not in groups:
            raise ValidationError("未知讲义组：" + group_id)
        g = groups[group_id]
        return {**g, "progress_status": status, "items": [{**i, "practice": observed.get(i["id"])} for i in g["items"]]}
    out = {"date": day.isoformat(), "source_rows": sum(book["row_counts"].values()),
           "practice_items": len(targets), "prediction_angles": len(predictions),
           "progress_status": status, "schedule": rotation}
    if detailed:
        out["today_submissions"] = _today_submissions(state, day)
    if observed:
        out["whole_sentence_items"] = sum(bool(observed[k]["sentence_days"]) for k in targets)
        out["whole_sentence_angles"] = sum(bool(observed[k]["sentence_days"]) for k in predictions)
    if not rotation:
        return out
    assigned = list(dict.fromkeys(k for r in rotation["rounds"] for k in r["groups"]))
    angles = list(dict.fromkeys(k for r in rotation["rounds"] for k in r["predictions"]))
    out["groups"] = [{"id": k, "topic": groups[k]["topic"]} for k in assigned]
    out["predictions"] = [{"id": k, "title": predictions[k]["title"]} for k in angles]
    if latest:
        out["forecast"] = {"edition": forecast["edition"], "primary": latest, "source": forecast["source"],
                           "counts": forecast["counts"], "scope": "日常仿写 A、B；原题独立作答依原题"}
    if not detailed:
        return out
    from .reading_to_writing import reading_targets
    out["reading_today"] = reading_targets(repo, state, day=day.isoformat(), common_only=True)
    # A printed expression may recur in several topics. Keep its per-topic evidence, but rotate it out today.
    form_keys = {k: {(tuple(tokens(t["en"])), t["zh"]),
                     (tuple(tokens(t.get("printed_form", t["en"]))), t.get("printed_zh", t["zh"]))}
                 for k, t in (targets | forecast_words).items()}
    used_forms = {f for k in form_keys if observed.get(k, {}).get("used_today") for f in form_keys[k]}
    from . import writing_templates as templates
    if templates.enabled(repo, state) and legacy_path.is_file() and syllabus and (repo / templates.GUIDE).is_file():
        bank = templates.preview(repo, state)
        selections = templates.selected_angles(repo, state, bank, angles, day.isoformat(),
                                                forecast=forecast if latest else None, observed=observed)
        for a in selections:
            a["themes"] = [t for t in a["themes"] if form_keys[t["id"]].isdisjoint(used_forms)]
            if "theme_words" in a:
                a["theme_words"] = a["themes"]
            if "handout_themes" in a:
                a["handout_themes"] = [t for t in a["handout_themes"] if form_keys[t["id"]].isdisjoint(used_forms)]
            a["question_vocabulary"] = templates.question_vocabulary(a, handout=targets.values())
        overview = templates.overview(repo, state, bank, include_forecast=bool(latest))
        out["template_bank"] = {**{k:v for k,v in overview.items() if k not in ("path", "reader")},
                                "selections": selections, "storage":"preview"}
        if latest:
            out["template_bank"].update(angles=len(predictions), coach_entry="themes bank --prediction " + latest)
    elif templates.enabled(repo, state):
        out["template_bank_status"] = "unavailable"
    example = syllabus.get("guided_examples", {}).get(day.isoformat())
    if not latest and example and all(form_keys[t["id"]].isdisjoint(used_forms) for t in example["reading_variant"]["theme_items"]):
        out["prepared_exercise"] = example
    if latest:
        if "template_bank" in out:
            out["prediction_materials"] = [
                {**predictions[item["id"]], **{k:item[k] for k in ("theme_words", "scene_words", "source", "use", "formats")}}
                for item in out["template_bank"]["selections"]]
        else:
            out["prediction_materials"] = writing_forecast.selections(repo, forecast, angles, observed)
        for item in out["prediction_materials"]:
            item["theme_words"] = [t for t in item["theme_words"] if form_keys[t["id"]].isdisjoint(used_forms)]
            if "template_bank" not in out:
                item["question_vocabulary"] = templates.question_vocabulary(item, handout=targets.values())
            item["practice"] = observed.get(item["id"])
            item.update(_materials(item, materials))
        _prior_materials(out, rotation, introduced, legacy, materials, observed, status)
    else:
        out["prediction_materials"] = [{**predictions[k], "practice": observed.get(k),
            **_materials(predictions[k], materials)} for k in angles]
    earlier_groups = {gid for slot in past for gid in slot["groups"]}
    earlier = set(introduced)
    if latest:
        earlier = set(forecast["rotation"][:(day - switch).days])
    backlog, deferred = {}, {}
    for g in groups.values():
        selected = []
        overdue = []
        for item in g["items"]:
            p = observed.get(item["id"])
            if p and (p["due"] or (g["id"] in earlier_groups and not p["last_result"])):
                overdue.append(item["id"])
            if not form_keys[item["id"]].isdisjoint(used_forms):
                if p and not p["used_today"] and (p["due"] or not p["last_result"]) and (
                        g["id"] in assigned or g["id"] in earlier_groups):
                    deferred.setdefault(g["id"], []).append(item["id"])
                continue
            if g["id"] in assigned and (p is None or not p["used_today"] and (not p["last_result"] or p["due"] or not p["sentence_days"])):
                selected.append(item)
        if selected:
            entry = next(e for e in out["groups"] if e["id"] == g["id"])
            entry["candidates"] = sorted(selected, key=lambda i: (i["kind"] != "E", i["id"]))
        if overdue:
            backlog[g["id"]] = overdue
    out["outstanding_items"] = backlog if status == "ready" else None
    out["deferred_today"] = deferred if status == "ready" else None
    out["outstanding_predictions"] = [k for k in predictions if k in earlier and
        (not observed[k]["last_result"] or observed[k]["due"])] if status == "ready" else None
    return out


def main(repo, argv):
    parser = argparse.ArgumentParser(description="大作文讲义、预测与实际练写")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("day", "status", "group"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--date", type=date.fromisoformat)
        if name == "group":
            cmd.add_argument("group_id")
    bank = sub.add_parser("bank", help="按预测或原句场景查个人表达、讲义词和阅读正文依据")
    group = bank.add_mutually_exclusive_group()
    group.add_argument("--prediction")
    group.add_argument("--query")
    bank.add_argument("--trial", type=json.loads, default=argparse.SUPPRESS, help="个人模板试套 JSON")
    bank.add_argument("--candidates", type=json.loads, default=argparse.SUPPRESS, help="同义同位置的候选及逐处核读 JSON")
    bank.add_argument("--rewrite", type=json.loads, default=argparse.SUPPRESS, help="旧题复写原图与词项依据 JSON")
    args = parser.parse_args(argv)
    if args.command == "bank":
        from .writing_templates import lookup
        extra = {k:vars(args)[k] for k in ("trial","candidates","rewrite") if k in vars(args)}
        return lookup(repo, repo / "intake", prediction=args.prediction, query=args.query, **extra)
    day = args.date or datetime.now(LOCAL_ZONE).date()
    return coach_day(repo, repo / "intake", day, detailed=args.command == "day", group_id=getattr(args, "group_id", None))
