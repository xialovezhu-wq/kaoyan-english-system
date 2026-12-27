"""Compile trusted English renderers into scope-checked in-page figure assets."""
from __future__ import annotations

from html import escape
import importlib.util
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from .answer_safety import contains_answer_signal
from .errors import ValidationError
from .exam_lexicon import contains_form
from . import exam_sense_examples
from .util import atomic_write_bytes, bytes_sha256


SENTENCE_PAYLOAD = re.compile(
    r'<script type="application/json" id="sentence-[0-9a-f]{12}-data">(.*?)</script>', re.S
)


def native_renderer(repo):
    module_path = Path(__file__).resolve().parents[1] / (
        "codex-skill-sources/kaoyan-english-intensive-reading/scripts/render_sentence_diagram.py")
    spec = importlib.util.spec_from_file_location("english_article_figure", module_path)
    renderer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(renderer)
    renderer.project_root = lambda: repo
    return renderer


def store_asset(folder, data):
    digest = bytes_sha256(data)
    path = folder / (digest + ".html")
    if not path.exists():
        atomic_write_bytes(path, data)
    return digest


def review_figure(ctx, binding, uid, review):
    renderer = native_renderer(ctx.repo)
    config = dict(source_id=binding["source_id"], question_id=uid, source_hash=binding["source_hash"],
                  unlocked_question=binding["source_id"]+"/"+uid, review=review)
    html = renderer.review_fragment(config, "english-review-"+uid, record_sha256=binding["record_sha256"])
    return store_asset(ctx.root / "figures", html.encode())


def feedback_matches(point, node_id, word):
    if point.get("node") != node_id:
        return False
    if point.get("kind") in {"structure", "omission"}:
        return (contains_form(point["span"], word["source_form"])
                and word["user_translation"] in point["quote"])
    return point["span"] == word["source_form"] and point["quote"] == word["user_translation"]


def _current_words(model):
    for node in model["nodes"]:
        for word in node.get("vocabulary", []):
            if word["evidence_kind"] == "current_translation":
                yield node, word


def _confirmed(items):
    if items is None:
        return []
    required = ("source_form", "user_translation", "context_meaning")
    if not isinstance(items, list):
        raise ValidationError("invalid_confirmed_mistakes")
    result = []
    for item in items:
        if (not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k].strip()
                for k in required + tuple(k for k in ("node", "comparison_text", "comparison_translation") if k in item))
                or ("comparison_text" in item) != ("comparison_translation" in item)):
            raise ValidationError("invalid_confirmed_mistakes")
        if item not in result:
            result.append(item)
    return result


def _pair_matches(pair, word, expected=None):
    if pair.get("target_text") != word["source_form"] or pair.get("target_translation") != word["context_meaning"]:
        return False
    if pair.get("status") == "confirmed" and (pair.get("label") != "你读成的词"
                                                or pair.get("text") == pair["target_text"]):
        return False
    if expected and (pair.get("status") != "confirmed" or pair.get("text") != expected["comparison_text"]
                     or pair.get("translation") != expected["comparison_translation"]):
        return False
    markers = pair.get("highlight")
    if (not isinstance(markers, list) or len(markers) != 2
            or not all(isinstance(pair.get(k), str) and pair[k].strip() for k in
                       ("text", "translation", "distinction", "status"))):
        return False
    return all(isinstance(mark, str) and mark.strip() and (mark in spelling or mark in meaning)
               for mark, spelling, meaning in zip(markers, (pair["target_text"], pair["text"]),
                                                   (pair["target_translation"], pair["translation"])))


def _visible_feedback(point, node_id, word, *, legacy=False):
    if not feedback_matches(point, node_id, word):
        return False
    cue = word.get("sense_cue", "")
    if point.get("kind"):
        return (word["context_meaning"] in point["correction"]
                and (cue in point.get("cue", "") or (legacy and "cue" not in point)))
    return word["context_meaning"] == point["correction"] and cue == point.get("cue", "")


def reading_feedback_check(model, confirmed_mistakes=None, *, _legacy_replay=False):
    """Count distinct expected corrections, including diagnoses missing from the submitted figure."""
    points = model.get("reading_feedback", [])
    words = list(_current_words(model))
    if model.get("relation_only") and not words:
        # Compact chat graphs retain their correction rows, never the article's lexical entries.
        nodes = {n["id"]: n for n in model["nodes"]}
        words = [(nodes[p["node"]], dict(source_form=p["span"], user_translation=p["quote"],
                                        context_meaning=p["correction"], sense_cue=p.get("cue", "")))
                 for p in points if not p.get("kind") and p.get("node") in nodes]
    required = _confirmed(confirmed_mistakes)
    missing = []
    for node, word in words:
        cue = word.get("sense_cue", "")
        if (not contains_form(model["sentence"], word["source_form"])
                or not contains_form(node["text"], word["source_form"])
                or (model.get("schema") and not cue.strip() and not (_legacy_replay and word.get("meanings")))
                or not any(_visible_feedback(p, node["id"], word, legacy=_legacy_replay) for p in points)):
            missing.append({"node": node["id"], "source_form": word["source_form"]})
    expected = len(words)
    for diagnosis in required:
        matches = [(n, w) for n, w in words if w["source_form"] == diagnosis["source_form"]
                   and n["id"] == diagnosis.get("node", n["id"])]
        if any(all(w[k] == diagnosis[k] for k in ("user_translation", "context_meaning"))
               and ("issue" not in diagnosis or w.get("issue") == diagnosis["issue"])
               and ("comparison_text" not in diagnosis or any(
                   _pair_matches(c, w, diagnosis) for c in n.get("comparisons", []))) for n, w in matches):
            continue
        row = {"node": diagnosis.get("node", matches[0][0]["id"] if matches else None),
               "source_form": diagnosis["source_form"]}
        if row not in missing:
            missing.append(row)
            if not matches:
                expected += 1
    status = "incomplete" if missing else ("pass" if expected else "not_applicable")
    return {"status": status, "expected": expected, "covered": expected - len(missing), "missing": missing}


def _reference_pairs(model):
    # Anchor to source occurrences, so a layout change may rename nodes without losing a referent.
    spans, offset = {}, 0
    for ident, text in model.get("aligned_text", {}).get("sentence", []):
        if ident is not None:
            spans[ident] = (text, offset)
        offset += len(text)
    endpoints = {node["id"]: spans.get(node["id"], (node["text"], None)) for node in model["nodes"]}
    result = {(endpoints[edge["from"]], endpoints[edge["to"]]) for edge in model.get("edges", [])
              if edge["kind"] == "reference"}
    for node in model["nodes"]:
        if "breakdown" in node:
            result.update((endpoints[node["id"]], pair) for pair in _reference_pairs(node["breakdown"]))
    return result


def _example_ids(entry):
    # attach() has already checked source, boundary, layout and the exact exam occurrence.
    return {(use["unit_id"], use["example"]) for use in entry.get("exam_usages", [])
            if all(isinstance(use.get(k), str) and use[k].strip() for k in exam_sense_examples.FIELDS)
            and use.get("diagram", {}).get("sentence") == use["example"]
            and use["diagram"].get("translation") == use["translation"]}


def _examples_on_both_sides(node, word, pair):
    examples = _example_ids(word)
    if not examples:
        return False
    if word["source_form"] == pair["text"]:
        return len(examples) >= 2  # Two senses may share one dictionary entry.
    entries = [*node["vocabulary"], *node.get("comparison_vocabulary", [])]
    return any(e["source_form"] == pair["text"] and _example_ids(e) for e in entries)


def validate_sentence_revision(previous_model, model, confirmed_mistakes=None, *, kind="diagram"):
    """Preserve the same block's verified reading when amending an existing diagram."""
    required = _confirmed(confirmed_mistakes)
    if previous_model:
        if previous_model["sentence"] != model["sentence"]:
            raise ValidationError("figure_source_mismatch")
        if not _reference_pairs(previous_model) <= _reference_pairs(model):
            raise ValidationError("reading_reference_lost")
        before = list(_current_words(previous_model))
        after = list(_current_words(model))
        adding = (len(after) > len(before) or
                  len(model.get("reading_feedback", [])) > len(previous_model.get("reading_feedback", [])))
        for node, word in before:
            prior = {k: word[k] for k in ("source_form", "user_translation", "context_meaning")}
            if adding and word.get("sense_cue") and not any(
                    all(w.get(k) == val for k, val in prior.items()) and word["sense_cue"] == w.get("sense_cue")
                    for _, w in after):
                raise ValidationError("existing_reading_cue_changed")
            required.append(prior)
            for pair in node.get("comparisons", []):
                if pair.get("status") == "confirmed" and _pair_matches(pair, word):
                    required.append(dict(prior, comparison_text=pair["text"], comparison_translation=pair["translation"]))
        for point in previous_model.get("reading_feedback", []):
            if point.get("kind") and not any(
                    all(point[k] == new.get(k) for k in ("kind", "span", "quote"))
                    and (not adding or point["correction"].rstrip("。") in new["correction"])
                    for new in model.get("reading_feedback", [])):
                raise ValidationError("reading_point_lost")
    if reading_feedback_check(model, required)["missing"]:
        raise ValidationError("incomplete_reading_feedback")
    validate_word_comparisons(model, kind=kind)


def validate_word_comparisons(model, *, kind):
    """Check newly authored comparisons after source-verified exam usages are attached."""
    actual = [(n, w) for n, w in _current_words(model) if w["issue"] != "uncertain"]
    if kind != "diagram" and len(actual) > 1:
        raise ValidationError("multiple_mistakes_require_sentence_diagram")
    for node in model["nodes"]:
        for pair in node.get("comparisons", []):
            if pair.get("status") == "confirmed" and not any(
                    n is node and _pair_matches(pair, w) for n, w in actual):
                raise ValidationError("confirmed_comparison_requires_current_word")
    for node, word in actual:
        matches = [c for c in node.get("comparisons", []) if _pair_matches(c, word)]
        if word["issue"] == "form" and not matches:
            raise ValidationError("word_comparison_required")
        if kind == "word" and (not matches or not all(_examples_on_both_sides(node, word, c) for c in matches)):
            raise ValidationError("word_comparison_examples_required")


def reading_feedback(model, reading, points):
    """Bind a visible correction to a source phrase and the learner's own words."""
    if not isinstance(points, list) or len(points) > 24:
        raise ValidationError("invalid_reading_points")
    nodes = {n["id"]: n for n in model["nodes"]}
    feedback, words = [], []
    for point in points:
        if not isinstance(point, dict) or set(point) != {"node","kind","span","quote","correction"}:
            raise ValidationError("invalid_reading_point")
        if not all(isinstance(v, str) and v.strip() for v in point.values()):
            raise ValidationError("invalid_reading_point")
        node = nodes.get(point["node"])
        if (not node or point["span"] not in model["sentence"] or node["text"] not in point["span"]
                or not reading or point["quote"] not in reading["text"]):
            raise ValidationError("reading_point_evidence_mismatch")
        if (point["kind"] not in {"structure","omission"} or model.get("translation_protected")
                or node.get("translation_protected") or any(p.get("translation_protected") for p in node["parts"])
                or contains_answer_signal(point)):
            raise ValidationError("invalid_reading_point")
        feedback.append({**point, "label": "句子结构" if point["kind"] == "structure" else "漏译成分"})
    for node in model["nodes"]:
        for w in node.get("vocabulary", []):
            if w["evidence_kind"] != "current_translation":
                continue
            if (not reading or w["user_translation"] not in reading["text"]
                    or not contains_form(model["sentence"], w["source_form"])):
                # Skipping the row would still serialize the unsupported quote in vocabulary.
                raise ValidationError("reading_point_evidence_mismatch")
            words.append({k:w[k] for k in ("source_form","context_meaning","issue","user_translation")})
            covering = next((p for p in feedback if p.get("kind") and feedback_matches(p, node["id"], w)), None)
            if covering is not None:
                meaning = w["context_meaning"]
                if meaning not in covering["correction"]:
                    covering["correction"] = f'{covering["correction"].rstrip("。")}。{w["source_form"]}＝{meaning}。'
                cue = w.get("sense_cue")
                if cue:
                    covering["cue"] = "\n".join(filter(None, [covering.get("cue"), w["source_form"] + " · " + cue]))
                continue
            label = {"untranslated":"漏译限定","uncertain":"未读清","form":"词形"}.get(w["issue"])
            feedback.append({"node": node["id"], "label": label or ("词组" if " " in w["source_form"] else "词义"),
                             "span": w["source_form"], "quote": w["user_translation"],
                             "correction": w["context_meaning"], "cue": w.get("sense_cue","")})
    return feedback, words


def _check_public_model(model):
    """Apply the language grant after adding history and examples, including older saved assets."""
    if contains_answer_signal(model):
        raise ValidationError("invalid_language_figure")
    protected = model.get("translation_protected")
    aligned = model.get("aligned_text", {}).get("translation", [])
    if protected and (model.get("translation") is not None or aligned or model.get("reading_feedback")):
        raise ValidationError("protected_figure_content")
    # Older exercises may withhold the full translation and one node while
    # exposing a different node's bilingual label. Preserve only those plain
    # public labels. Notes, cues and history still obey the sentence hold.
    mixed = protected and any(n.get("translation_protected") for n in model["nodes"])
    for node in model["nodes"]:
        hidden = node.get("translation_protected") or (protected and not mixed)
        parts = node.get("parts", [])
        if hidden and node.get("translation") is not None:
            raise ValidationError("protected_figure_content")
        for part in parts:
            held = hidden or part.get("translation_protected")
            if (held and part.get("translation") is not None) or ((protected or held) and part.get("sense_cue")):
                raise ValidationError("protected_figure_content")
        if protected or hidden or any(p.get("translation_protected") for p in parts):
            if (any(node.get(k) for k in ("vocabulary", "comparison_vocabulary", "comparisons", "memory_ref",
                                          "personal_observation", "breakdown", "note"))
                    or any(p.get("node") == node["id"] for p in model.get("reading_feedback", []))
                    or any(ident == node["id"] for ident, _ in aligned)):
                raise ValidationError("protected_figure_content")
        if "breakdown" in node:
            _check_public_model(node["breakdown"])
        for word in [*node.get("vocabulary", []), *node.get("comparison_vocabulary", [])]:
            for example in word.get("exam_usages", []):
                if "diagram" in example:
                    _check_public_model(example["diagram"])


def compile_figure(ctx, binding, uid, src, change, *, reading=None, reading_points=None, exam_usages=None):
    kind = change.get("kind", "diagram")
    config = change.get("data", {})
    if not isinstance(config, dict) or contains_answer_signal(config):
        raise ValidationError("invalid_language_figure")
    folder = ctx.root / "figures"
    folder.mkdir(parents=True, exist_ok=True)
    original = src["text"]
    words = []
    with TemporaryDirectory(dir=folder) as temp:
        path = Path(temp) / "figure.html"
        if kind in ("diagram", "word"):
            renderer = native_renderer(ctx.repo)
            context = None
            if kind == "word":
                if any(config.get(k) != value for k,value in
                       {"source_id":binding["source_id"], "unit_id":uid, "source_hash":binding["source_hash"],
                        "record_sha256":binding["record_sha256"]}.items()):
                    raise ValidationError("word_figure_source_mismatch")
                from .word_focus import prepare_focus
                config, context = prepare_focus(ctx.repo, ctx.repo / "intake", config)
            elif change.get("context"):
                from .diagram_context import load_diagram_context
                context = load_diagram_context(ctx.repo, ctx.repo / "intake", Path(change["context"]),
                                               article_receipt=getattr(ctx, "article_receipt", None),
                                               article_root=ctx.root)
                if context["scope"]["source_id"] != binding["source_id"] or context["scope"]["unit_id"] != uid:
                    raise ValidationError("diagram_context_mismatch")
            if config.get("sentence") != original or contains_answer_signal(config):
                raise ValidationError("figure_source_mismatch")
            model = renderer.prepare_sentence(config, context=context, publishing=True, partial=True)
            feedback, words = reading_feedback(model, reading, [] if reading_points is None else reading_points)
            if kind != "word":
                renderer.require_sentence_coverage(model)
            if feedback:
                model["reading_feedback"] = feedback
                model["reading_feedback_version"] = 2
            exam_sense_examples.attach(ctx.repo, model, binding["source_id"], uid, exam_usages,
                                       prepare_example=renderer.prepare_sentence)
            _check_public_model(model)
            validate_sentence_revision(None, model, change.get("confirmed_mistakes"), kind=kind)
            _, html = renderer.render_sentence(model, folder / (uid + ".html"))
            data = html.encode()
        elif kind == "reviewed":
            from .sentence_visuals import export_result, query_sentence
            result = query_sentence(ctx.repo, ctx.repo / "intake", binding["source_id"], uid,
                                    source_hash=binding["source_hash"], sentence_hash=src["sentence_sha256"])
            if result["status"] != "ready" or result["freshness"] != "current" or result["original_sentence"] != original:
                raise ValidationError("reviewed_figure_unavailable")
            export_result(ctx.repo / "intake", result, path, None)
            data = path.read_bytes()
        elif kind == "tense":
            from .teaching_visuals import render
            cases = config["cases"]
            if not cases or any(c["source_id"] != binding["source_id"] or c["unit_id"] != uid or
                                c["sentence"] != original for c in cases):
                raise ValidationError("timeline_source_mismatch")
            result = render(ctx.repo, cases, path, None, language_context=ctx, language_request=reading)
            if result["status"] != "rendered":
                raise ValidationError("timeline_unavailable")
            data = path.read_bytes()
        elif kind == "concordance":
            from .concordance import query
            from .sentence_visuals import render_concordance
            result = query(ctx.repo, ctx.repo / "intake", config["phrase"], current=(binding["source_id"], uid),
                           limit=2)
            if result["status"] != "ready":
                raise ValidationError("concordance_unavailable")
            data = render_concordance(result)
        else:
            raise ValidationError("unknown_figure_kind")
    return store_asset(folder, data), words


def read_figure(root, digest):
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValidationError("invalid_figure_identity")
    data = (root / "figures" / (digest + ".html")).read_bytes()
    if bytes_sha256(data) != digest:
        raise ValidationError("figure_changed")
    for payload in SENTENCE_PAYLOAD.findall(data.decode()):
        _check_public_model(json.loads(payload))
    return data


# Only the corresponding template renders both sides of these cards. The
# per-payload marker lets immutable older figures keep their original scope.
_HISTORY_CARDS = "<!--reading-history-contrasts-v1-->\n"


def _history_lookup_texts(node, *, cards):
    """Match showHistory's eligibility and the fields appendComparison actually displays."""
    observation = node.get("personal_observation") or {}
    match = re.fullmatch(r"(?:word|phrase):(.+)", observation.get("key") or "")
    if not match:
        return
    term = match[1]
    words = node.get("vocabulary") or []
    if len(words) > 1 and not any(term.lower() == (word.get(key) or "").lower()
                                  for word in words for key in ("item", "source_form")):
        return
    if observation.get("scope_match") == "other_article" and not (
            observation.get("source_article") and observation.get("study_date")):
        return
    yield term
    yield from (observation.get(field) or "" for field in ("first_attempt", "correction"))
    if observation.get("followup_status") in ("prompted", "independent", "self_corrected"):
        yield observation.get("later_observation") or ""
    contrasts = observation.get("contrasts") or []
    if not cards:
        if contrasts and not observation.get("correction"):
            yield contrasts[0].get("distinction") or contrasts[0].get("target_meaning") or ""
        return
    for pair in contrasts:
        fields = (("target_text", "target_translation", "text", "translation") if pair.get("target_text")
                  else ("target", "target_meaning", "other", "other_meaning"))
        sides = [pair.get(key) for key in fields]
        if all(isinstance(value, str) and value for value in sides):
            yield from sides
            yield pair.get("distinction") or ""


def reading_lookup_texts(model, *, history_cards=False):
    """Yield the public text rendered in the figure's word lookup regions."""
    yield model["sentence"]
    for node in model["nodes"]:
        if node.get("translation_protected"):
            continue
        for part in node.get("parts", []):
            if not part.get("translation_protected"):
                yield from (part.get(field, "") for field in ("text", "translation", "sense_cue"))
        for comparison in node.get("comparisons", []):
            yield from (comparison.get(field, "") for field in
                        ("target_text", "target_translation", "text", "translation", "distinction"))
        if not (model.get("relation_only") or model.get("translation_protected")
                or any(p.get("translation_protected") for p in node.get("parts", []))):
            yield from _history_lookup_texts(node, cards=history_cards)
        for entry in [*node.get("vocabulary", []), *node.get("comparison_vocabulary", [])]:
            yield from (entry.get(field, "") for field in
                        ("source_form", "context_meaning", "user_translation", "sense_cue"))
            for use in entry.get("exam_usages", []):
                yield from (use[field] for field in ("example", "translation"))
                diagram = use.get("diagram")
                if isinstance(diagram, dict) and diagram.get("sentence") and isinstance(diagram.get("nodes"), list):
                    yield from reading_lookup_texts(diagram, history_cards=history_cards)
            for sense in entry.get("meanings", []):
                yield from (sense.get(field, "") for field in ("pos", "meaning", "cue", "example", "translation"))
            ref = entry.get("reference") or {}
            if ref.get("status") == "ready" and ref.get("counts"):
                yield ref.get("item") or entry.get("item", "")
                coverage = ref.get("coverage")
                if isinstance(coverage, dict):
                    yield from (coverage.get(key) or "" for key in ("I", "II", "legacy"))
                yield from (form["surface"] for form in ref.get("forms", []) + ref.get("ambiguous_forms", []))
        if "breakdown" in node:
            yield from reading_lookup_texts(node["breakdown"], history_cards=history_cards)


def reading_figure_has_word(figure, word):
    html = figure.decode()
    for payload in SENTENCE_PAYLOAD.finditer(html):
        cards = html.endswith(_HISTORY_CARDS, 0, payload.start())
        texts = reading_lookup_texts(json.loads(payload[1]), history_cards=cards)
        if any(word in re.findall(r"[A-Za-z]+(?:['-][A-Za-z]+)*", text.replace("’", "'"))
               for text in texts if isinstance(text, str)):
            return True
    return False


def refresh_sentence_figure(ctx, section, src, change, source_id):
    """Re-render the current block's verified language data without changing the lesson."""
    block = next((b for b in section["blocks"] if b["id"] == change.get("block_id")), None)
    if not block or not block.get("figure") or block["role"] not in {"figure","vocabulary","question_language"}:
        raise ValidationError("current_sentence_figure_required")
    old = read_figure(ctx.root, block["figure"]).decode()
    models = SENTENCE_PAYLOAD.findall(old)
    if len(models) != 1:
        raise ValidationError("current_sentence_figure_required")
    model = json.loads(models[0])
    tab = block.get("tab")
    original = src["tabs"][tab] if tab else src["text"]
    phrase = model.get("sentence")
    if (model.get("schema") != "english-sentence-diagram-v1" or not phrase
            or (phrase != original and not (block["role"] == "vocabulary" and phrase in original))):
        raise ValidationError("figure_source_mismatch")
    folder = ctx.root / "figures"
    unit = change["unit"] + ("-" + tab if tab else "")
    renderer = native_renderer(ctx.repo)
    if change.get("refresh_exam_dictionary") is True or "exam_usages" in change:
        exam_sense_examples.attach(ctx.repo, model, source_id, unit, change.get("exam_usages"),
                                   prepare_example=renderer.prepare_sentence)
    _check_public_model(model)
    _, html = renderer.render_sentence(model, folder / (unit + ".html"))
    block["figure"] = store_asset(folder, html.encode())


def node_links(page, unit, figure, model, article_url):
    if not article_url:
        return {}
    from .article_present import display_home, manifest
    argv = (manifest(display_home()) or {}).get("link_argv")
    if not argv:
        return {}
    targets = {node["id"]: f"diagram:{unit}:{figure}:{node['id']}" for node in model["nodes"]}
    result = subprocess.run([*argv, "diagram-links", page["entity_key"], page["access_epoch"]],
                            input=json.dumps(list(targets.values())), text=True,
                            capture_output=True, timeout=8)
    if result.returncode:
        return {}  # An older display installation still provides the article link.
    urls = json.loads(result.stdout)
    return {node: urls[target] for node, target in targets.items()}


def _chat_graph(renderer, model, links, *, article_url=None):
    """Expose verified correction rows beside the graph, leaving the full glossary in the reader."""
    graph = renderer.relation_projection(model)
    if model.get("reading_feedback"):
        fields = ("node", "kind", "span", "quote", "correction", "label", "cue")
        graph["reading_feedback"] = [{k: point[k] for k in fields if k in point}
                                     for point in model["reading_feedback"]]
    if links:
        graph["node_links"] = links
    if article_url:
        graph["article_url"] = article_url
    return graph


def _saved_feedback_check(model):
    """Keep old signed corrections readable without claiming they contained new cues."""
    checked = reading_feedback_check(model)
    if not checked["missing"] or "reading_feedback_version" in model:
        return checked
    # Prior releases allowed a meaning list instead of a cue, or a structural
    # row without a separate cue. Source, quote and correction remain required.
    legacy = reading_feedback_check(model, _legacy_replay=True)
    if legacy["missing"]:
        return checked
    return {**legacy, "policy": "legacy_saved_feedback"}


def _serialized_checks(fragment, panels):
    """Check the final serialized panels against their source vocabulary, including merged rows."""
    payloads = SENTENCE_PAYLOAD.findall(fragment)
    if len(payloads) != len(panels):
        raise ValidationError("inline_feedback_mismatch")
    checks = {}
    for (key, (model, graph)), payload in zip(panels.items(), payloads):
        delivered = json.loads(payload)
        if delivered != graph or delivered.get("reading_feedback", []) != model.get("reading_feedback", []):
            raise ValidationError("inline_feedback_mismatch")
        checks[key] = _saved_feedback_check({**model, "reading_feedback": delivered.get("reading_feedback", [])})
    return checks


def article_inline(repo, root, receipt, directory, *, unit=None, tab=None, block_id=None, article_url=None):
    from .article_workspace import project
    from .lesson_display import inline_revision

    page = project(repo, root, receipt["entity_key"])
    if page["content_hash"] != receipt["content_hash"]:
        raise ValidationError("inline_revision_changed")
    uid = unit or page["active_unit_id"]
    section = next((s for s in page["sections"] if s["id"] == uid), None)
    if not section:
        raise ValidationError("inline_unit_outside_scope")
    figures = [b for b in section["blocks"] if b.get("figure")]
    if "tabs" in section:
        link = (f'<p><a href="{escape(article_url, quote=True)}" target="_blank" rel="noopener">打开同篇精读页</a></p>'
                if article_url else "")
        review = next((b for b in figures if b["id"] == block_id and b["role"] == "review_figure"), None)
        if review:
            data = read_figure(root, review["figure"]) + link.encode()
            return {**inline_revision(directory, data, title=uid + " · 原文定位"), "reading_feedback_required": False}
        # This is the language view. Answer and review blocks have separate grants.
        per_tab = {b["tab"]: b for b in figures if b["role"] == "question_language"}
        if not per_tab:
            raise ValidationError("inline_language_figure_unavailable")
        active = tab or section.get("active_tab") or ("STEM" if "STEM" in per_tab else next(iter(per_tab)))
        if active not in per_tab:
            raise ValidationError("inline_language_figure_unavailable")
        if block_id:
            selected = next((b for b in figures if b["id"] == active + "-" + block_id
                             and b["role"] == "question_language"), None)
            if selected is None:
                raise ValidationError("inline_language_figure_unavailable")
            per_tab[active] = selected
        panels, sources = [], {}
        renderer = native_renderer(repo)
        for key in ("STEM", "A", "B", "C", "D"):
            if key not in section["tabs"]:
                continue
            html = "<p>本项尚未讲解。</p>"
            if key in per_tab:
                figure = per_tab[key]["figure"]
                models = SENTENCE_PAYLOAD.findall(read_figure(root, figure).decode())
                if len(models) != 1:
                    raise ValidationError("inline_language_figure_unavailable")
                model = json.loads(models[0])
                original, phrase = section["tabs"][key], model.get("sentence")
                if per_tab[key].get("extent") == "point":
                    matches = bool(isinstance(phrase, str) and phrase.strip() and phrase != original
                                   and re.search(r"(?<![A-Za-z])" + re.escape(phrase) + r"(?![A-Za-z])", original))
                else:
                    matches = phrase == original
                if (not matches or not model.get("nodes")
                        or not (model.get("translation") or model.get("translation_protected"))):
                    raise ValidationError("figure_source_mismatch")
                graph = _chat_graph(renderer, model, node_links(page, uid, figure, model, article_url))
                sources[key] = (model, graph)
                _, html = renderer.render_sentence(graph, directory / (uid + "-" + key + ".html"))
            panels.append((key, "题干" if key == "STEM" else key, html))
        _, fragment = renderer.tabbed_fragments(panels, active, "question-" + page["content_hash"][:16])
        fragment += link
        checks = _serialized_checks(fragment, sources)
        result = inline_revision(directory, fragment.encode(), title=uid + " · 双语讲解")
        return {**result, "reading_feedback_required": True, "reading_feedback_by_tab": checks,
                "reading_feedback_check": checks[active]}
    else:
        selected = next((b for b in reversed(figures) if not block_id or b["id"] == block_id), None)
        if not selected:
            raise ValidationError("inline_sentence_figure_unavailable")
        data = read_figure(root, selected["figure"])
        models = SENTENCE_PAYLOAD.findall(data.decode())
        if len(models) == 1:
            model = json.loads(models[0])
            renderer = native_renderer(repo)
            links = node_links(page, uid, selected["figure"], model, article_url)
            graph = _chat_graph(renderer, model, links, article_url=article_url)
            _, fragment = renderer.render_sentence(graph, directory / (uid + "-relations.html"))
            # The chat graph omits word details. Bind it to the exact article
            # revision and sentence whose full figure was offered in the reader.
            binding = f"<!--english-article {page['content_hash']} {uid}-->\n"
            fragment = binding + fragment
            checks = _serialized_checks(fragment, {uid: (model, graph)})
            return {**inline_revision(directory, fragment.encode(), title=uid + " · 本句关系图"),
                    "reading_feedback_required": True, "reading_feedback_check": checks[uid]}
        # Reviewed sentence and tense assets on existing pages use the native document wrapper.
        if data.lstrip().lower().startswith(b"<!doctype html>"):
            _, body, tail = data.partition(b"<body>")
            content, end, _ = tail.rpartition(b"</body>")
            if not body or not end:
                raise ValidationError("inline_document_body_unavailable")
            data = content
    return {**inline_revision(directory, data, title=uid + " · 双语讲解"), "reading_feedback_required": False}
