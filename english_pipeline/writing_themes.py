"""Course sources, dated Part B practice and readback of reviewed writing attempts."""
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta
import argparse
import json
import re
import sqlite3

from .errors import PipelineError, ValidationError
from .answer_safety import contains_answer_signal
from .util import LOCAL_ZONE, load_json
from .writing_materials import COURSE
from . import writing_theme_vocab as vocabulary
from . import writing_forecast

BOOK = COURSE / "主题词与主题句.json"
FORECASTS = COURSE / "大作文预测与图源.json"
SENTENCES = {"independent_sentence", "guided_sentence", "sentence_help_unknown"}
RESULTS = SENTENCES | {"fragment", "needs_work"}


def items_by_id(book):
    return {item["id"]: item for group in book["groups"] for item in group["items"]}


def same_form(db, printed, used):
    from .writing_common import candidates
    return (printed == used or printed == "one's" and used in {"my","your","his","her","our","their","its"}
            or bool(candidates(db, printed) & candidates(db, used)))


def tokens(text):
    from .exam_lexicon import WORD, key
    return [key(m.group()) for m in WORD.finditer(text)]


def reference_targets(repo, db, reference, requested):
    """Bind the current writing form or the historical printed form to its actual English span."""
    if not isinstance(requested, list) or not isinstance(reference, str):
        raise ValidationError("讲义练句需提供词条清单及备课英文")
    book = vocabulary.apply_book(load_json(repo / BOOK), vocabulary.load_review(repo))
    catalog = items_by_id(book)
    forecast = writing_forecast.load(repo)
    if forecast:
        catalog.update(writing_forecast.vocabulary(forecast))
    bound, spans, seen = [], [], set()
    for entry in requested:
        if not isinstance(entry, dict) or set(entry) != {"id", "span"}:
            raise ValidationError("讲义目标须含词条 ID 和本句实际英文片段")
        target = catalog.get(entry["id"])
        span = entry["span"]
        if not target or entry["id"] in seen or not isinstance(span, str) or not span.strip():
            raise ValidationError("讲义目标未知、重复或缺少实际用法")
        seen.add(entry["id"])
        printed = target.get("printed_form", target["en"])
        b = tokens(span)
        matched = next((form for form in (target["en"], printed, *target.get("production_forms", []))
                        if len(tokens(form)) == len(b)
                        and all(same_form(db, x, y) for x, y in zip(tokens(form), b))), None)
        if matched is None:
            raise ValidationError("所引英文与讲义词条不符：" + entry["id"])
        matches = list(re.finditer(r"(?<![\w'’-])" + re.escape(span) + r"(?![\w'’-])", reference, re.I))
        if not matches:
            raise ValidationError("备课英文里缺少所引词条：" + entry["id"])
        spans.extend(m.span() for m in matches)
        binding = {"id": entry["id"], "span": span, "printed_form": printed,
                   "pdf_page": target["page"], "source_sha256": target.get("source_sha256", book["sha256"])}
        if "reading_review" in target:
            binding.update(current_form=target["en"], matched_form=matched, reading_review=target["reading_review"])
        bound.append(binding)
    return bound, spans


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
    index = (day - date.fromisoformat(rotation["from"])).days if existing else 0
    rounds = []
    for lag in [0, *(rotation or {}).get("review_after_days", [])]:
        slot = index - lag
        row = rotation["first_pass"][slot] if existing and 0 <= slot < len(rotation["first_pass"]) else {}
        angles = row.get("predictions", [])
        if latest:
            ident = writing_forecast.assigned(forecast, day - timedelta(days=lag))
            angles = [ident] if ident else []
        if row or angles:
            rounds.append({"days_since_introduction": lag, "groups": row.get("groups", []), "predictions": angles})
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


def coach_day(repo, state, day, *, detailed=False, group_id=None):
    review = vocabulary.load_review(repo)
    book = vocabulary.apply_book(load_json(repo / BOOK), review)
    forecast = writing_forecast.load(repo)
    latest = writing_forecast.assigned(forecast, day)
    # A current edition may be installed without the former screenshot book
    # or its practice calendar. Never synthesize missing legacy assignments.
    legacy, calendar = repo / FORECASTS, repo / COURSE / "考前逐日计划.json"
    materials = load_json(legacy) if legacy.is_file() or not latest else {"predictions": []}
    plan = load_json(calendar) if calendar.is_file() or not latest else {}
    syllabus = plan.get("large_essay_themes") or {}
    rotation = scheduled(plan, day, forecast)
    groups = {g["id"]: g for g in book["groups"]}
    targets = items_by_id(book)
    predictions = forecast["directions"] if latest else {r["id"]: r for r in materials["predictions"]}
    forecast_words = {}
    if latest:
        forecast_words = writing_forecast.vocabulary(forecast)
    status, rows = verified_uses(state, day)
    observed = progress([*targets, *predictions, *forecast_words], rows, day) if status == "ready" else {}
    if group_id:
        if group_id not in groups:
            raise ValidationError("未知讲义组：" + group_id)
        g = groups[group_id]
        return {**g, "progress_status": status, "items": [{**i, "practice": observed.get(i["id"])} for i in g["items"]]}
    out = {"date": day.isoformat(), "source_rows": sum(book["row_counts"].values()),
           "practice_items": len(targets), "prediction_angles": len(predictions),
           "progress_status": status, "schedule": rotation}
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
    if templates.enabled(repo, state) and legacy.is_file() and syllabus:
        bank = templates.prepare(repo, state)
        selections = templates.selected_angles(repo, state, bank, angles, day.isoformat(), forecast=forecast, observed=observed)
        for a in selections:
            a["themes"] = [t for t in a["themes"] if form_keys[t["id"]].isdisjoint(used_forms)]
            if "theme_words" in a:
                a["theme_words"] = a["themes"]
        out["template_bank"] = {**templates.overview(repo, state, bank), "selections": selections}
        if latest:
            out["template_bank"].update(angles=len(predictions), coach_entry="themes bank --prediction " + latest)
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
            item["practice"] = observed.get(item["id"])
            item.update(_materials(item, materials))
    else:
        out["prediction_materials"] = [{**predictions[k], "practice": observed.get(k),
            **_materials(predictions[k], materials)} for k in angles]
    start = date.fromisoformat(syllabus["from"]) if syllabus else day
    scheduled_before = syllabus.get("first_pass", [])[:max(0, (day - start).days)]
    earlier = {s for slot in scheduled_before for s in slot["groups"] + slot["predictions"]}
    if latest:
        elapsed = (day - date.fromisoformat(forecast["effective_from"])).days
        earlier.update(forecast["rotation"][:elapsed])
    backlog = {}
    for g in groups.values():
        selected = []
        overdue = []
        for item in g["items"]:
            if not form_keys[item["id"]].isdisjoint(used_forms):
                continue
            p = observed.get(item["id"])
            if p and (p["due"] or (g["id"] in earlier and not p["last_result"])):
                overdue.append(item["id"])
            if g["id"] in assigned and (p is None or not p["used_today"] and (not p["last_result"] or p["due"] or not p["sentence_days"])):
                selected.append(item)
        if selected:
            entry = next(e for e in out["groups"] if e["id"] == g["id"])
            entry["candidates"] = sorted(selected, key=lambda i: (i["kind"] != "E", i["id"]))
        if overdue:
            backlog[g["id"]] = overdue
    out["outstanding_items"] = backlog if observed else None
    out["outstanding_predictions"] = [k for k in predictions if k in earlier and
        (not observed[k]["last_result"] or observed[k]["due"])] if observed else None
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
    args = parser.parse_args(argv)
    if args.command == "bank":
        from .writing_templates import lookup
        return lookup(repo, repo / "intake", prediction=args.prediction, query=args.query)
    day = args.date or datetime.now(LOCAL_ZONE).date()
    return coach_day(repo, repo / "intake", day, detailed=args.command == "day", group_id=getattr(args, "group_id", None))
