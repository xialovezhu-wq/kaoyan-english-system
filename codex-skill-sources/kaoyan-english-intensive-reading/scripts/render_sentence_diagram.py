#!/usr/bin/env python3
"""Fill the reusable sentence diagram from already checked teaching data."""

import argparse
import hashlib
import html
import json
import os
import re
import sys
import tempfile
from pathlib import Path


KINDS = {"backbone", "modifier", "content", "reference", "logic"}
ALIGNMENT = {"alignment", "initial_node"}
TRANSLATION = {"translation", "translation_protected"}
QUESTION_SCHEMAS = ("english-question-diagram-v1", "english-question-diagram-v2")
COMPARISON_LABELS = {
    "confirmed": {"你读成的词"},
    "candidate": {"补充对照"},
    "recorded_form_uncertain": {"补充对照"},
    "sense": {"你的原译", "你当时的误译"},
    "usage": {"补充对照"},
}


def allowed_fields(value, fields, label):
    if not isinstance(value, dict) or set(value) - fields:
        raise ValueError(f"unsupported {label} fields")


def safe_json(data):
    return (json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)
            .replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def fill_template(template, **fields):
    return re.sub(r"__[A-Z0-9_]+__", lambda match: fields.get(match[0], match[0]), template)


def require_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be nonempty text")


def require_translation(value, label):
    protected = value.get("translation_protected", False)
    if type(protected) is not bool:
        raise ValueError(f"{label}.translation_protected must be boolean")
    if protected:
        if value.get("translation") is not None:
            raise ValueError(f"{label}: protected translation must not be included")
    else:
        require_text(value.get("translation"), f"{label}.translation")


def expand_tuple(value, fields, label, optional=()):
    """Expand positional presentation fields without inventing teaching content."""
    if not isinstance(value, list):
        return value
    count = len(fields)
    if len(value) not in ({count, count + 1} if optional else {count}):
        raise ValueError(f"{label} tuple requires {count} fields and supported optional metadata")
    result = dict(zip(fields, value[:count]))
    if len(value) == count + 1:
        extra = value[-1]
        if not isinstance(extra, dict) or set(extra) - set(optional):
            raise ValueError(f"unsupported {label} tuple metadata")
        result.update(extra)
    if result.get("translation") is None and result.get("translation_protected") is True:
        result.pop("translation", None)
    return result


def normalize(data):
    """Expand geometry/repeated presentation fields, never infer sentence meaning."""
    if not isinstance(data, dict) or "rows" not in data:
        return data
    if "nodes" in data or data.get("schema") not in (None, "english-sentence-diagram-compact-v1"):
        raise ValueError("compact rows cannot be mixed with a full node layout")
    rows = data["rows"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("rows must contain explicit semantic rows")
    result = {k: v for k, v in data.items() if k not in {"rows", "schema"}}
    result.update(schema="english-sentence-diagram-v1", nodes=[])
    result.setdefault("edges", [])
    for row_index, row in enumerate(rows):
        if not isinstance(row, list) or not 1 <= len(row) <= 6:
            raise ValueError("each explicit row supports one to six nodes")
        column = 0
        for i, supplied in enumerate(row):
            supplied = expand_tuple(supplied, ("id", "text", "translation", "role"), "node",
                                    ("note", "parts", "breakdown", "comparisons", "vocabulary",
                                     "memory_ref", "translation_protected"))
            if not isinstance(supplied, dict):
                raise ValueError("each compact node must be an object or tuple")
            if any(k in supplied for k in ("row", "column", "span")):
                raise ValueError("compact nodes take their layout only from rows")
            span = 6 // len(row) + (i < 6 % len(row))
            node = {**supplied, "row": row_index, "column": column, "span": span}
            node.setdefault("note", "")
            if "parts" not in node:
                node["parts"] = [{k: node[k] for k in
                                  ("text", "translation", "translation_protected", "role") if k in node}]
            elif isinstance(node["parts"], list):
                node["parts"] = [expand_tuple(part, ("text", "translation", "role"), "part",
                                              ("translation_protected", "sense_cue")) for part in node["parts"]]
            result["nodes"].append(node)
            column += span
    if isinstance(result["edges"], list):
        result["edges"] = [expand_tuple(edge, ("from", "to", "kind", "label"), "edge")
                           for edge in result["edges"]]
    return result


def uses_object_rows(data):
    """Offer the shorter input to already-running callers of the original format."""
    if not isinstance(data, dict):
        return False
    if data.get("schema") in QUESTION_SCHEMAS:
        return uses_object_rows(data.get("stem")) or any(
            uses_object_rows(option.get("diagram")) for option in data.get("options", [])
            if isinstance(option, dict))
    nodes = [node for row in data.get("rows", []) for node in row]
    return bool(nodes) and all(isinstance(node, dict) for node in nodes)


def require_answer_free(data):
    """Check the complete language payload, including collapsed and generated details."""
    if "english_pipeline" not in sys.modules:
        project_root()
    from english_pipeline.answer_safety import contains_answer_signal
    if contains_answer_signal(data):
        raise ValueError("answer content is outside an ordinary language diagram")


def validate(data, *, publishing=True):
    if not isinstance(data, dict) or data.get("schema") != "english-sentence-diagram-v1":
        raise ValueError("unsupported diagram schema")
    allowed_fields(data, {"schema", "sentence", "nodes", "edges"} | TRANSLATION | ALIGNMENT, "sentence")
    require_text(data.get("sentence"), "sentence")
    require_translation(data, "sentence")
    require_answer_free(data)
    nodes = data.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise ValueError("nodes must be a nonempty list")
    ids, occupied = set(), set()
    for node in nodes:
        allowed_fields(node, {"id", "text", "role", "note", "row", "column", "span",
                              "parts", "breakdown", "comparisons", "vocabulary", "memory_ref"} | TRANSLATION, "node")
        ident = node.get("id")
        if not isinstance(ident, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", ident) or ident in ids:
            raise ValueError("node IDs must be unique lowercase identifiers")
        ids.add(ident)
        for key in ("text", "role"):
            require_text(node.get(key), f"{ident}.{key}")
        if not isinstance(node.get("note", ""), str):
            raise ValueError(f"{ident}.note must be text")
        require_translation(node, ident)
        comparisons = node.get("comparisons", [])
        if not isinstance(comparisons, list):
            raise ValueError("comparisons must be a list")
        if comparisons and (data.get("translation_protected") or node.get("translation_protected")):
            raise ValueError("protected translation cannot have comparisons")
        for comparison in comparisons:
            allowed_fields(comparison, {"label", "text", "translation", "target_text", "target_translation",
                                        "status", "distinction", "highlight", "reference_item"}, "comparison")
            if not isinstance(comparison, dict) or comparison.get("label") not in {"你的原译", "你当时的误译", "你读成的词", "补充对照"}:
                raise ValueError("invalid comparison label")
            for key in ("text", "translation"):
                require_text(comparison.get(key), f"{ident}.comparison.{key}")
            if "status" not in comparison and comparison["label"] in COMPARISON_LABELS["confirmed"]:
                raise ValueError("a confirmed comparison requires explicit status")
            if "status" in comparison:
                if (not isinstance(comparison["status"], str)
                        or comparison["label"] not in COMPARISON_LABELS.get(comparison["status"], set())):
                    raise ValueError("comparison label must preserve its evidence status")
                if comparison["status"] == "sense" and comparison.get("target_text", node["text"]) != comparison["text"]:
                    raise ValueError("sense comparisons must keep the same English word")
            if publishing or "status" in comparison:
                require_text(comparison.get("distinction"), f"{ident}.comparison.distinction")
            if "target_text" in comparison or "target_translation" in comparison:
                require_text(comparison.get("target_text"), f"{ident}.comparison.target_text")
                require_text(comparison.get("target_translation"), f"{ident}.comparison.target_translation")
            if "reference_item" in comparison:
                require_text(comparison["reference_item"], f"{ident}.comparison.reference_item")
                if "highlight" not in comparison:
                    raise ValueError("a comparison reference requires displayed highlights")
            if "highlight" in comparison:
                highlights = comparison["highlight"]
                target = comparison.get("target_text")
                if (not isinstance(highlights, list) or len(highlights) != 2
                        or "status" not in comparison or not target
                        or not in_vocabulary(node, target)):
                    raise ValueError("highlighted comparison requires an explicit status and current vocabulary target")
                sides = [(target, comparison["target_translation"]), (comparison["text"], comparison["translation"])]
                for highlight, (spelling, meaning) in zip(highlights, sides):
                    if not isinstance(highlight, str) or not highlight.strip() or (
                            highlight not in spelling and highlight not in meaning):
                        raise ValueError("comparison highlight must occur verbatim on its own side")
        row, col, span = (node.get(key) for key in ("row", "column", "span"))
        if any(type(v) is not int for v in (row, col, span)) or row < 0 or col < 0 or span < 1 or col + span > 6:
            raise ValueError(f"invalid six-column layout: {ident}")
        slots = {(row, c) for c in range(col, col + span)}
        if occupied & slots:
            raise ValueError(f"overlapping node layout: {ident}")
        occupied.update(slots)
        parts = node.get("parts")
        if not isinstance(parts, list) or not parts:
            raise ValueError(f"{ident}.parts must be a nonempty list")
        for part in parts:
            allowed_fields(part, {"text", "role", "sense_cue"} | TRANSLATION, "part")
            for key in ("text", "role"):
                require_text(part.get(key), f"{ident}.parts.{key}")
            require_translation(part, f"{ident}.parts")
            if node.get("translation_protected") and not part.get("translation_protected"):
                raise ValueError(f"{ident}: protected nodes cannot contain translated parts")
            if "sense_cue" in part:
                require_text(part["sense_cue"], f"{ident}.parts.sense_cue")
                if any(item.get("translation_protected") for item in (data, node, part)):
                    raise ValueError("protected translations cannot have a part sense cue")
        if any(part.get("translation_protected") for part in parts) and comparisons:
            raise ValueError("protected parts cannot have comparisons")
        vocabulary = node.get("vocabulary", [])
        if not isinstance(vocabulary, list):
            raise ValueError(f"{ident}.vocabulary must be a list")
        if "memory_ref" in node:
            ref = node["memory_ref"]
            allowed_fields(ref, {"key", "episode_id"}, "memory_ref")
            for field in ("key", "episode_id"):
                require_text(ref.get(field), f"{ident}.memory_ref.{field}")
        if (vocabulary or node.get("memory_ref")) and (
                data.get("translation_protected") or node.get("translation_protected")
                or any(part.get("translation_protected") for part in parts)):
            raise ValueError("protected translations cannot preload vocabulary meanings or personal observations")
        if "breakdown" in node:
            allowed_fields(node["breakdown"], {"rows", "edges"}, f"{ident}.breakdown")
            if data.get("translation_protected") or node.get("translation_protected") or any(
                    part.get("translation_protected") for part in parts):
                raise ValueError("protected translations cannot have a bilingual breakdown")
    if "initial_node" in data and (not isinstance(data["initial_node"], str) or data["initial_node"] not in ids):
        raise ValueError("initial_node must identify an existing node")
    if not isinstance(data.get("edges"), list):
        raise ValueError("edges must be a list")
    for edge in data["edges"]:
        allowed_fields(edge, {"from", "to", "kind", "label"}, "edge")
        if any(not isinstance(edge.get(key), str) or edge[key] not in ids for key in ("from", "to")):
            raise ValueError("edge endpoints must refer to existing nodes")
        if edge["from"] == edge["to"] or not isinstance(edge.get("kind"), str) or edge["kind"] not in KINDS:
            raise ValueError("invalid edge kind or self-reference")
        require_text(edge.get("label"), "edge.label")


def in_vocabulary(node, target):
    notes = node.get("vocabulary")
    return isinstance(notes, list) and any(
        isinstance(note, dict) and note.get("source_form") == target for note in notes)


def comparison_notes(node):
    """A comparison word is a reference, never a word observed in the original sentence."""
    from english_pipeline.exam_lexicon import key

    forms = {key(note["source_form"]) for note in node.get("vocabulary", [])
             if isinstance(note, dict) and isinstance(note.get("source_form"), str) and note["source_form"].strip()}
    notes = []
    for comparison in node.get("comparisons", []):
        if "highlight" not in comparison:
            continue
        form = comparison["text"]
        normalized = key(form)
        if normalized in forms:
            continue
        forms.add(normalized)
        notes.append({"item": key(comparison.get("reference_item", form)), "source_form": form,
                      "context_meaning": comparison["translation"],
                      "sense_cue": comparison["distinction"], "evidence_kind": "language_reference"})
    return notes


def compile_alignment(data):
    """Keep complete text in its original order and bind only exact, non-overlapping spans."""
    authored = data.get("alignment", {})
    allowed_fields(authored, {"sentence", "translation"}, "alignment")
    nodes = {node["id"]: node for node in data["nodes"]}
    protected_nodes = {node_id for node_id, node in nodes.items()
                       if node.get("translation_protected") or any(p.get("translation_protected") for p in node["parts"])}
    public = {key: value for key, value in data.items() if key != "alignment"}
    aligned = {}
    for field, node_field in (("sentence", "text"), ("translation", "translation")):
        if field == "translation" and data.get("translation_protected"):
            if field in authored:
                raise ValueError("protected translation cannot contain alignment spans")
            continue
        text = data[field]
        explicit = authored.get(field, {})
        allowed_fields(explicit, nodes.keys(), f"alignment.{field}")
        spans = []
        for node_id, quote in explicit.items():
            if field == "translation" and node_id in protected_nodes:
                raise ValueError("protected nodes cannot contain translation alignment")
            # A zero-based occurrence identifies repeated exact text without moving it.
            occurrence = None
            if isinstance(quote, list) and len(quote) == 2 and type(quote[1]) is int and quote[1] >= 0:
                quote, occurrence = quote
            require_text(quote, f"alignment.{field}.{node_id}")
            matches = list(re.finditer(re.escape(quote), text))
            if occurrence is None and len(matches) == 1:
                occurrence = 0
            if occurrence is None or occurrence >= len(matches):
                raise ValueError(f"alignment.{field}.{node_id} must identify one exact span")
            start, end = matches[occurrence].span()
            if any(start < other_end and other_start < end for other_start, other_end, _ in spans):
                raise ValueError(f"alignment.{field} spans overlap")
            spans.append((start, end, node_id))
        for node_id, node in nodes.items():
            quote = node.get(node_field)
            if node_id in explicit or not quote or (field == "translation" and node_id in protected_nodes):
                continue
            pattern = re.escape(quote)
            if field == "sentence":
                pattern = rf"(?<!\w){pattern}(?!\w)"
            matches = list(re.finditer(pattern, text))
            if field == "sentence" and not matches and text.startswith(quote[:1].upper() + quote[1:]):
                # Legacy panels sometimes lowercased a sentence-initial word in the node.
                matches = list(re.finditer(pattern, text, flags=re.I))
            if len(matches) == 1:
                start, end = matches[0].span()
                if not any(start < other_end and other_start < end for other_start, other_end, _ in spans):
                    spans.append((start, end, node_id))
        if spans:
            # Slice in Python so offsets have the same meaning for all Unicode text.
            chunks, cursor = [], 0
            for start, end, node_id in sorted(spans):
                if start > cursor:
                    chunks.append([None, text[cursor:start]])
                chunks.append([node_id, text[start:end]])
                cursor = end
            if cursor < len(text):
                chunks.append([None, text[cursor:]])
            aligned[field] = chunks
    if aligned:
        public["aligned_text"] = aligned
    return public


def require_sentence_coverage(data):
    """Check the English skeleton, independently of natural Chinese word order."""
    nodes = {node["id"]: node for node in data["nodes"]}
    sentence = data["sentence"]
    spans, cursor = [], 0
    for ident, text in data.get("aligned_text", {}).get("sentence", []):
        end = cursor + len(text)
        if ident is not None:
            # A smaller click anchor is valid only inside the actual source block.
            node = nodes[ident]
            form = node["text"]
            pattern = rf"(?<!\w){re.escape(form)}(?!\w)"
            matches = [m.span() for m in re.finditer(pattern, sentence, re.I)
                       if m.start() <= cursor and end <= m.end() and
                       (m.group() == form or (m.start() == 0 and m.group() == form[:1].upper() + form[1:]))]
            if len(matches) == 1:
                spans.append(matches[0])
        cursor = end
    error = "sentence nodes must cover the source words without overlap"
    if len(spans) != len(nodes):
        raise ValueError(error)
    cursor = 0
    for start, end in sorted(spans):
        gap = sentence[cursor:start]
        # Older single-noun lookup panels keep the article in the original line.
        noun_lookup = (len(nodes) == 1 and data["nodes"][0].get("vocabulary")
                       and re.fullmatch(r"\s*(?:a|an|the)\s+", gap, re.I))
        if start < cursor or (re.search(r"\w", gap) and not noun_lookup):
            raise ValueError(error)
        cursor = end
    if re.search(r"\w", sentence[cursor:]):
        raise ValueError(error)


def compile_breakdowns(data):
    """Bind each lower graph to the exact words of its parent, in source order."""
    nodes = []
    for node in data["nodes"]:
        if "breakdown" not in node:
            nodes.append(node)
            continue
        child = normalize(dict(sentence=node["text"], translation=node["translation"], **node["breakdown"]))
        validate(child)
        if len(child["nodes"]) < 2 or not child["edges"]:
            raise ValueError("a breakdown needs smaller chunks and their relations")
        cursor = 0
        for item in child["nodes"]:
            if any(field in item for field in ("vocabulary", "memory_ref", "comparisons")):
                raise ValueError("use parts for word cues within a breakdown")
            pattern = re.compile(rf"(?<![\w’'-]){re.escape(item['text'])}(?![\w’'-])")
            match = pattern.search(node["text"], cursor)
            if match is None or re.search(r"\w", node["text"][cursor:match.start()]):
                raise ValueError("breakdown must cover its parent words in order")
            cursor = match.end()
        if re.search(r"\w", node["text"][cursor:]):
            raise ValueError("breakdown must cover its parent words in order")
        nodes.append({**node, "breakdown": compile_breakdowns(child)})
    return {**data, "nodes": nodes}


def project_root():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from english_skill import discover_repo
    root = discover_repo(anchor=__file__)
    sys.path.insert(0, str(root))
    return root


def enrich_nodes(data, *, lexicon_db=None, context=None):
    notes = [note for node in data["nodes"] for note in node.get("vocabulary", [])]
    if not notes and not any(node.get("memory_ref") for node in data["nodes"]):
        return data
    project_root()
    from english_pipeline.exam_lexicon import contains_form, enrich_vocabulary, vocabulary_key, vocabulary_references

    companion_notes = {node["id"]: comparison_notes(node) for node in data["nodes"]
                       if any("highlight" in c for c in node.get("comparisons", []))}
    companions = [note for group in companion_notes.values() for note in group]
    arguments = {"db": lexicon_db} if lexicon_db is not None else {}
    if context is None:
        references = vocabulary_references([*notes, *companions], **arguments)
        points = {}
    else:
        references = {tuple(row["target"]): row["reference"] for row in context["vocabulary"]}
        points = {point["key"]: point for point in (context["memory"] or {}).get("matched", [])}
        missing = [note for note in companions if vocabulary_key(note) not in references]
        references.update(vocabulary_references(missing, **arguments))
    nodes = []
    for node in data["nodes"]:
        node = dict(node)
        if node.get("vocabulary"):
            node["vocabulary"] = enrich_vocabulary(node["vocabulary"], node_text=node["text"],
                                                    sentence=data["sentence"], translation=data.get("translation"), references=references)
        if companion_notes.get(node["id"]):
            node["comparison_vocabulary"] = [
                enrich_vocabulary([note], node_text=note["source_form"], references=references)[0]
                for note in companion_notes[node["id"]]
            ]
        ref = node.pop("memory_ref", None)
        if ref:
            point = points.get(ref["key"], {})
            episode = point.get("latest_observation") or {}
            if (point.get("visibility") != "answer_free" or (point.get("audit") or {}).get("status") != "verified"
                    or episode.get("episode_id") != ref["episode_id"]):
                raise ValueError("personal observation is outside the prepared diagram context")
            prefix, _, label = point["key"].partition(":")
            if prefix in {"word", "phrase"} and not (
                    contains_form(node["text"], label) or any(
                        target == label and reference.get("status") == "ready" and contains_form(node["text"], form)
                        for (target, form, _), reference in references.items())):
                raise ValueError("personal vocabulary observation does not match its sentence node")
            node["personal_observation"] = {"key": point["key"], "scope_match": point["scope_match"], **episode}
            contrasts = [c for c in point.get("contrasts", []) if set(c.get("source_episode_ids", [])) == {episode["episode_id"]}]
            if contrasts:
                # Keep these in the historical section. They are not current learner errors.
                node["personal_observation"]["contrasts"] = [
                    {"target_text": c["target"], "target_translation": c["target_meaning"],
                     "text": c["other"], "translation": c["other_meaning"],
                     "label": {"sense": "你当时的误译", "confirmed": "你读成的词"}.get(c["status"], "补充对照"),
                     **{k: c[k] for k in ("status", "distinction", "applies_when") if k in c}}
                    for c in contrasts[:2]]
        nodes.append(node)
    enriched = {**data, "nodes": nodes}
    focus_nodes = [n["id"] for n in nodes if n.get("personal_observation") or n.get("vocabulary")]
    if len(focus_nodes) == 1 and "initial_node" not in enriched:
        enriched["initial_node"] = focus_nodes[0]
    return enriched


def prepare_sentence(data, *, lexicon_db=None, context=None, publishing=False, partial=False):
    data = normalize(data)
    validate(data, publishing=publishing)
    if context is not None and data["sentence"] != context["sentence"]:
        raise ValueError("prepared context belongs to a different sentence")
    aligned = compile_alignment(data)
    if publishing and not partial:
        require_sentence_coverage(aligned)
    return enrich_nodes(compile_breakdowns(aligned), lexicon_db=lexicon_db, context=context)


def sentence_fragment(data, output, *, lexicon_db=None, context=None, exam_scope=None, word_focus=False):
    model = prepare_sentence(data, lexicon_db=lexicon_db, context=context, publishing=True, partial=word_focus)
    scope = exam_scope or (context or {}).get("scope", {})
    if any(n.get("vocabulary") or n.get("comparisons") for n in model["nodes"]):
        from english_pipeline.article_figures import validate_word_comparisons
        from english_pipeline.errors import PipelineError
        from english_pipeline.exam_sense_examples import attach
        try:
            if scope.get("source_id") and scope.get("unit_id"):
                attach(project_root(), model, scope["source_id"], scope["unit_id"], prepare_example=prepare_sentence)
            validate_word_comparisons(model, kind="word" if word_focus else "diagram")
        except PipelineError as exc:
            raise ValueError(str(exc)) from exc
    return render_sentence(model, output)


def render_sentence(data, output):
    require_answer_free(data)
    template = (Path(__file__).resolve().parents[1] / "assets" / "sentence-diagram.html").read_text(encoding="utf-8")
    encoded = safe_json(data)
    ident = "sentence-" + hashlib.sha256(str(output.resolve()).encode()).hexdigest()[:12]
    version = hashlib.sha256(encoded.encode()).hexdigest()[:16]
    fragment = fill_template(template, __ROOT_ID__=ident, __DATA_VERSION__=version, __SENTENCE_DATA__=encoded)
    if len(fragment.encode()) > 1_000_000:
        raise ValueError("diagram exceeds the inline 1 MB limit")
    return ident, fragment


def relation_projection(data):
    """Keep bilingual labels and branch graphs, leaving lexical study notes in the article."""
    node_fields = ("id", "text", "translation", "translation_protected", "role", "row", "column", "span")
    sentence_fields = ("schema", "sentence", "translation", "translation_protected", "aligned_text", "initial_node", "edges")
    graph = {key: data[key] for key in sentence_fields if key in data}
    graph["nodes"] = []
    for node in data["nodes"]:
        visual = {key: node[key] for key in node_fields if key in node}
        if "breakdown" in node:
            visual["breakdown"] = relation_projection(node["breakdown"])
        graph["nodes"].append(visual)
    graph["relation_only"] = True
    return graph


def render_sentence_relations(data, output, *, article_url=None, node_links=None):
    graph = relation_projection(data)
    if node_links:
        graph["node_links"] = node_links
    if article_url:
        graph["article_url"] = article_url
    return render_sentence(graph, output)


def question_mode(data):
    if data.get("schema") == "english-question-diagram-v1":
        return "language"
    mode = data.get("mode")
    identity_fields = {"schema", "mode", "source_id", "question_id"}
    panel_fields = {"stem", "options", "active", "language_tabs", "source_hash", "record_sha256"}
    if mode == "record-only":
        allowed_fields(data, identity_fields, "record-only question")
    elif mode == "language":
        allowed_fields(data, identity_fields | panel_fields, "question language")
    elif mode == "review":
        allowed_fields(data, identity_fields | panel_fields | {"unlocked_question", "review"}, "question review")
    else:
        raise ValueError("question mode must be record-only, language or review")
    source, question = data.get("source_id"), data.get("question_id")
    if (not isinstance(source, str) or not re.fullmatch(r"[A-Za-z0-9-]+", source)
            or not isinstance(question, str) or not re.fullmatch(r"Q[1-9][0-9]*", question)):
        raise ValueError("question requires an exact source_id and question_id")
    if mode == "review" and data.get("unlocked_question") != f"{source}/{question}":
        raise ValueError("review requires the matching source and explicitly unlocked question")
    return mode


def shared_a2ui_bundle():
    name = Path("_shared/visual-explanations/a2ui.bundle.js")
    beside_install = Path(__file__).resolve().parents[2] / name
    codex = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    for path in (beside_install, codex / "skills" / name):
        if path.is_file():
            return path.read_text(encoding="utf-8")
    return ""


def review_fragment(data, ident, *, record_sha256=None):
    review = data.get("review")
    allowed_fields(review, {"tab", "summary", "evidence", "progressive", "primary_units"}, "review")
    require_text(review.get("summary"), "review.summary")
    progressive = review.get("progressive", False)
    items = review.get("evidence", [])
    if (type(progressive) is not bool or not isinstance(items, list) or len(items) > 8
            or (progressive and len(items) < 2)):
        raise ValueError("progressive review requires two or more distinct source sentences (eight maximum)")

    units = []
    for item in items:
        allowed_fields(item, {"unit_id", "title", "translation", "explanation", "focus"}, "evidence")
        for key in ("unit_id", "title", "translation", "explanation"):
            require_text(item.get(key), f"evidence.{key}")
        if "focus" in item:
            require_text(item["focus"], "evidence.focus")
        units.append(item["unit_id"])
    if len(set(units)) != len(units):
        raise ValueError("each evidence step must identify a distinct source sentence from this article")
    primary = review.get("primary_units", units)
    if "primary_units" in review and (progressive or not isinstance(primary, list) or not primary or
            any(not isinstance(unit, str) or unit not in units for unit in primary) or len(set(primary)) != len(primary)):
        raise ValueError("primary_units must name the required evidence from this non-progressive review")

    repo = project_root()
    from english_pipeline.errors import PipelineError
    from english_pipeline.reading_preparation import DEFAULT_OUTPUT, query_review
    from english_pipeline.question_scope import _publishing_review, review_withdrawn
    identity = (repo.resolve(), data["source_id"], data["question_id"], data.get("source_hash"), record_sha256)
    if (_publishing_review.get() != identity
            and review_withdrawn(data["source_id"], data["question_id"], repo=repo)):
        raise ValueError("question review authorization was withdrawn")
    try:
        index = repo / DEFAULT_OUTPUT
        verified = query_review(index, repo_root=repo, source_id=data["source_id"],
                                question_id=data["question_id"], unlocked_question=data["unlocked_question"],
                                evidence_units=tuple(units), source_hash=data.get("source_hash"),
                                record_sha256=record_sha256 or data.get("record_sha256"))
    except PipelineError as exc:
        raise ValueError(str(exc)) from exc
    sentences = verified.get("source_sentences", {})
    evidence = []
    for item in items:
        unit = sentences[item["unit_id"]]
        if "focus" in item and unit["text"].count(item["focus"]) != 1:
            raise ValueError("evidence focus must identify one exact phrase in that original sentence")
        evidence.append({**item, "sentence": unit["text"], "paragraph_id": unit["paragraph_id"]})

    payload = {"answer": verified["correct_answer"], "summary": review["summary"], "evidence": evidence}
    if "primary_units" in review:
        payload["primary_units"] = primary
    bundle = shared_a2ui_bundle() if progressive else ""
    if bundle:
        payload["surface"] = {
            "version": "1.0",
            "createSurface": {
                "surfaceId": ident, "catalogId": "urn:codex:visual-explanations:1",
                "components": [
                    {"id": "root", "component": "Stack", "children": ["steps", "mechanism", "detail"]},
                    {"id": "steps", "component": "Steps"},
                    {"id": "mechanism", "component": "Mechanism"},
                    {"id": "detail", "component": "ObjectDetail"},
                ],
                "dataModel": {"scene": {"evidence": payload.pop("evidence")}},
            },
        }
    payload["progressive"] = progressive
    template = (Path(__file__).resolve().parents[1] / "assets" / "reading-evidence.html").read_text(encoding="utf-8")
    return fill_template(template, __ROOT_ID__=ident, __REVIEW_DATA__=safe_json(payload),
                         __A2UI_SCRIPT__="<script>" + bundle + "</script>" if bundle else "")


def require_source_panels(data, entries):
    """Keep v2 language panels bound to the authorized question's exact source units."""
    repo = project_root()
    from english_pipeline.errors import PipelineError
    from english_pipeline.reading_preparation import DEFAULT_OUTPUT, query
    try:
        article = query(repo / DEFAULT_OUTPUT, source_id=data["source_id"], repo_root=repo,
                        source_hash=data.get("source_hash"), record_sha256=data.get("record_sha256"))
    except PipelineError as exc:
        raise ValueError(str(exc)) from exc
    matches = [q for q in article["questions"] if q["question_id"] == data["question_id"]]
    if len(matches) != 1:
        raise ValueError("no indexed exam question at this source and question ID")
    by_tab = {}
    for unit in matches[0]["units"]:
        suffix = unit["unit_id"].removeprefix(data["question_id"] + "-")
        by_tab["stem" if suffix == "STEM" else suffix] = unit["text"]
    if [key for key, _, _ in entries] != list(by_tab):
        raise ValueError("tab labels must follow this question's source")
    for key, _, diagram in entries:
        if diagram is not None and (not isinstance(diagram, dict) or diagram.get("sentence") != by_tab[key]):
            raise ValueError(f"{key} diagram must match the authorized source unit exactly")
    return article


def question_fragment(data, output, *, lexicon_db=None, contexts=()):
    """Group authorized sentence diagrams in one native, single-panel tab set."""
    mode = question_mode(data)
    if mode == "record-only":
        raise ValueError("record-only questions do not produce a diagram")
    if data.get("schema") == "english-question-diagram-v1":
        allowed_fields(data, {"schema", "active", "stem", "options"}, "question")
        if contexts:
            raise ValueError("question context requires the source-bound diagram format")
    options = data.get("options")
    if not isinstance(options, list) or not options:
        raise ValueError("question options must be a nonempty list")
    entries = [("stem", "题干", data.get("stem"))]
    labels = set()
    for option in options:
        if not isinstance(option, dict) or set(option) - {"label", "diagram"}:
            raise ValueError("each option accepts only label and diagram")
        label = option.get("label")
        if not isinstance(label, str) or not re.fullmatch(r"[A-Z]", label) or label in labels:
            raise ValueError("option labels must be unique uppercase letters in source order")
        labels.add(label)
        entries.append((label, label, option.get("diagram")))
    active = data.get("active", "stem")
    if not isinstance(active, str) or active not in {key for key, _, _ in entries}:
        raise ValueError("active must identify the stem or an existing option")
    prepared = {}
    if data["schema"] == "english-question-diagram-v2":
        language_tabs = data.get("language_tabs", [active])
        tab_keys = {key for key, _, _ in entries}
        if (not isinstance(language_tabs, list)
                or any(not isinstance(key, str) or key not in tab_keys for key in language_tabs)):
            raise ValueError("language_tabs must name the authorized language tabs")
        if any(diagram is not None and key not in language_tabs for key, _, diagram in entries):
            raise ValueError("inactive, unauthorized language tabs must be null")
        article = require_source_panels(data, entries)
        units = {f"{data['question_id']}-{key.upper()}": key for key, _, diagram in entries if diagram is not None}
        for context in contexts:
            scope = context["scope"]
            tab_key = units.get(scope.get("unit_id"))
            if (scope["source_id"] != article["source_id"] or scope["source_hash"] != article["source_hash"]
                    or scope.get("question_id") != data["question_id"]
                    or tab_key is None or tab_key in prepared):
                raise ValueError("prepared context is outside the question's authorized panels")
            prepared[tab_key] = context
    ident = "question-" + hashlib.sha256(str(output.resolve()).encode()).hexdigest()[:12]
    review = data.get("review") if mode == "review" else None
    review_tab = None
    marker = ""
    if mode == "review":
        review_tab = review.get("tab") if isinstance(review, dict) else None
        if not isinstance(review_tab, str) or review_tab not in {key for key, _, _ in entries}:
            raise ValueError("review.tab must be the single tab for this explanation")
        from english_pipeline.question_scope import review_withdrawn
        if review_withdrawn(article["source_id"], data["question_id"], repo=project_root()):
            raise ValueError("question review authorization was withdrawn")
        marker = (f"<!--english-question-review {article['source_id']} {data['question_id']} "
                  f"{article['record_sha256']}-->\n")
    contents = []
    for key, label, diagram in entries:
        if diagram is None:
            content = "" if key == review_tab else '<p lang="zh-Hans">本项尚未讲解。</p>'
        else:
            if not isinstance(diagram, dict):
                raise ValueError("each question diagram must be a sentence object or null")
            scope = (dict(source_id=article["source_id"], unit_id=data["question_id"]+"-"+key.upper())
                     if data["schema"] == "english-question-diagram-v2" else None)
            _, content = sentence_fragment(diagram, output.with_name(output.stem + "-" + key + ".html"),
                                           lexicon_db=lexicon_db, context=prepared.get(key), exam_scope=scope)
        if key == review_tab:
            content += review_fragment(data, ident + "-evidence", record_sha256=article["record_sha256"])
        contents.append((key, label, content))
    return tabbed_fragments(contents, active, ident, marker=marker)


def tabbed_fragments(contents, active, ident, *, marker=""):
    tabs, panels = [], []
    for key, label, content in contents:
        tab_id, panel_id = ident + "-tab-" + key, ident + "-panel-" + key
        selected = key == active
        tabs.append(
            f'<button class="nav-link{" active" if selected else ""}" '
            f'id="{tab_id}" role="tab" aria-controls="{panel_id}" '
            f'aria-selected="{str(selected).lower()}" tabindex="{0 if selected else -1}" '
            f'type="button">{html.escape(label)}</button>'
        )
        panels.append(
            f'<div id="{panel_id}" role="tabpanel" aria-labelledby="{tab_id}" tabindex="0"'
            f'{"" if selected else " hidden"}>{content}</div>'
        )
    template = (Path(__file__).resolve().parents[1] / "assets" / "question-diagram.html").read_text(encoding="utf-8")
    fragment = marker + fill_template(template, __ROOT_ID__=ident, __TABS__="\n".join(tabs), __PANELS__="\n".join(panels))
    if len(fragment.encode()) > 1_000_000:
        raise ValueError("question diagram exceeds the inline 1 MB limit")
    return ident, fragment


def expand_focus(data, contexts, lexicon_db=None):
    if contexts:
        raise ValueError("word-focus prepares its own source-bound context")
    repo = project_root()
    from english_pipeline.errors import PipelineError
    from english_pipeline.word_focus import prepare_focus
    try:
        diagram, context = prepare_focus(repo, repo / "intake", data, lexicon_db=lexicon_db)
    except PipelineError as exc:
        raise ValueError(str(exc)) from exc
    return diagram, (context,)


def lesson_targets(repo, output, preview_root, fragment=None):
    from english_pipeline.errors import PipelineError
    from english_pipeline.lesson_display import display_targets
    try:
        return display_targets(output, repo=repo, preview_root=preview_root, fragment=fragment)
    except PipelineError as exc:
        raise ValueError(str(exc)) from exc


def render(data, output, *, lexicon_db=None, contexts=(), delivery=None, preview_root=None):
    focus = isinstance(data, dict) and data.get("schema") == "english-word-focus-v1"
    if focus:
        data, contexts = expand_focus(data, contexts, lexicon_db)
    if isinstance(data, dict) and data.get("schema") in QUESTION_SCHEMAS:
        if question_mode(data) == "record-only":
            return None
        ident, fragment = question_fragment(data, output, lexicon_db=lexicon_db, contexts=contexts)
    else:
        if len(contexts) > 1 or (contexts and contexts[0]["scope"].get("question_id")):
            raise ValueError("a sentence diagram requires one non-question context")
        ident, fragment = sentence_fragment(data, output, lexicon_db=lexicon_db,
                                           context=next(iter(contexts), None), word_focus=focus)
    repo = project_root()
    from english_pipeline.lesson_display import check_lesson_output
    from english_pipeline.errors import ValidationError
    try:
        check_lesson_output(output)
    except ValidationError as exc:
        raise ValueError(str(exc)) from exc
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, mode="w", encoding="utf-8", delete=False) as handle:
        pending = Path(handle.name)
        try:
            handle.write(fragment)
            handle.close()
            os.replace(pending, output)
        finally:
            pending.unlink(missing_ok=True)
    if delivery is not None:
        delivery.update(lesson_targets(repo, output, preview_root, fragment.encode("utf-8")))
        if focus:
            from english_pipeline.word_focus import teaching_brief
            delivery["word_focus"] = teaching_brief(data, contexts[0])
    return ident


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--input", help="JSON file path, or - to read JSON from standard input")
    inputs.add_argument("--reuse-lesson", action="store_true", help="Resume only the same previously published lesson, without rerendering.")
    parser.add_argument("--lesson-page", action="store_true", help="Prepare the sandboxed browser page as well as the inline visual.")
    parser.add_argument("--inline-root", type=Path, help="Current chat's visualization root; defaults to the output directory.")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--context", type=Path, action="append", default=[], metavar="FILE.context.json")
    args = parser.parse_args()
    try:
        data, record_only, root = None, False, None
        if not args.reuse_lesson:
            source = sys.stdin.read() if args.input == "-" else Path(args.input).read_text(encoding="utf-8")
            data = json.loads(source)
            record_only = isinstance(data, dict) and data.get("schema") == "english-question-diagram-v2" and data.get("mode") == "record-only"
        if not record_only and (args.lesson_page or args.reuse_lesson or args.inline_root):
            if not args.output or not args.output.is_absolute() or args.output.suffix != ".html" or args.output.is_symlink():
                raise ValueError("lesson display requires a regular absolute HTML output path")
            root = args.inline_root or args.output.parent
            if not root.is_absolute() or not args.output.resolve().is_relative_to(root.resolve()):
                raise ValueError("lesson output escapes its chat directory")
        if args.reuse_lesson:
            if args.context:
                raise ValueError("a new teaching context requires a fresh render")
            if not args.output.is_file():
                raise ValueError("the previously published lesson is missing")
            response = lesson_targets(project_root(), args.output, root)
            print(json.dumps({"path":str(args.output),"formal_write_count":0,**response},ensure_ascii=False))
            return
        if not record_only or args.output is not None:
            if args.output is None or not args.output.is_absolute() or args.output.suffix != ".html":
                parser.error("--output must be an absolute .html path")
            if args.input != "-" and Path(args.input).resolve() == args.output.resolve():
                parser.error("input and output must differ")
        contexts = []
        if args.context and not record_only:
            repo = project_root()
            from english_pipeline.diagram_context import load_diagram_context
            from english_pipeline.errors import PipelineError
            try:
                contexts = [load_diagram_context(repo, repo / "intake", path) for path in args.context]
            except PipelineError as exc:
                raise ValueError(str(exc)) from exc
        delivery = {}
        ident = render(data, args.output, contexts=contexts, delivery=delivery,
                       preview_root=root if args.lesson_page else None)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"{exc}\n")
    receipt = {"path": str(args.output) if ident else None, "root_id": ident, "formal_write_count": 0}
    if not ident:
        receipt["display_hint"] = "只确认收到首答及理由；此回合没有生成图或持久化学习记录。"
        print(json.dumps(receipt, ensure_ascii=False))
        return
    receipt.update(delivery)
    receipt["display_hint"] = "讲解用 --lesson-page。打开本聊天的 panel_url 并保留标签，在回复中内嵌 visualize_reference。"
    if uses_object_rows(data):
        receipt["next_input_hint"] = (
            "当前图已成功，直接展示。后续可省重复字段：rows 节点用 [id,英文,中文,角色,{note/parts/comparisons/vocabulary}]，"
            "末尾对象可省；parts 用 [英文,中文,角色]；edges 用 [from,to,kind,label]。旧输入继续兼容。")
    print(json.dumps(receipt, ensure_ascii=False))


if __name__ == "__main__":
    main()
