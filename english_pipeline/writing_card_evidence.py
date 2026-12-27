"""Bind tutor-authored writing cards to the public draft, native figure and Reading A evidence."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory

from . import writing_common
from .article_figures import native_renderer, store_asset
from .errors import ValidationError
from .exam_lexicon import WORD, key
from .util import file_sha256, learner_message_spans, normalize_sentence, object_sha256, text_sha256
from .writing_materials import require

DRAFTS = {"first", "rewrite", "handout", "practice"}
SENTENCE_KINDS = {"sentence", "template", "example", "rewrite", "suggestion", "handout"}
_TEXT = {"title", "body"}
_CORRECTION = {"label", "original", "replacement", "reason"}
_CHINESE = re.compile(r"[\u3400-\u9fff]")
# A sentence boundary, not a period inside a year, common initial or abbreviation.
_STOP = re.compile(r"""[.!?]+["’”')\]]*(?=\s+["'“‘(]*[A-Za-z0-9_])""")


def chart_submission(state, notes, drafts, source):
    """Check only the learner's own post-offer draft. This permits feedback, never a score."""
    from .writing_sources import META, digest_message, read_source
    offer = state["chart_offer"]
    originals = [r["text"] for r in drafts if r["id"] == "first"] or [
        n["original_text"] for n in notes if isinstance(n, dict) and n.get("original_text")
        and n.get("kind", "sentence") == "sentence" and n.get("draft_id", "first") == "first"]
    require(originals and all(isinstance(t, str) and re.search(r"[A-Za-z]", t) for t in originals),
            "chart feedback needs the learner's own draft")
    thread = os.getenv("CODEX_THREAD_ID")
    require(thread and re.fullmatch(r"[a-fA-F0-9-]{36}", thread)
            and state["entity_key"] == "WRITING-" + object_sha256(thread)[:24],
            "wrong chart session")
    tr = read_source(None)
    require(tr.native == thread, "wrong chart conversation")
    if source is not None:
        require(isinstance(source, dict) and set(source) == {"message_id", "attachment_sha256", "checked_by", "medium"}
                and source["checked_by"] == "current_tutor" and source["medium"] in ("handwritten", "ocr", "mixed"),
                "verify the submitted original image")
    offered = datetime.fromisoformat(offer["at"].replace("Z", "+00:00"))
    for msg in reversed(tr.messages):
        if msg["role"] != "user" or msg["content"].lstrip().startswith(META):
            continue
        if datetime.fromisoformat(msg["created_at"].replace("Z", "+00:00")) <= offered:
            continue
        if source is not None:
            if msg["message_id"] != source["message_id"]:
                continue
            from .writing_sessions import attachments_for
            with TemporaryDirectory() as tmp:
                files, missing = attachments_for(tr, [dict(deepcopy(msg), attachment_refs=[])], Path(tmp))
                require(not missing and any(file_sha256(Path(f["path"])) == source["attachment_sha256"] for f in files),
                        "the verified image does not belong to this message")
        else:
            authored = learner_message_spans(msg, state["practice"]["prompt"])
            if not all(t in msg["content"] and all(
                    any(re.search(r"(?<!\w)" + re.escape(part) + r"(?!\w)", span) for span in authored)
                    for part in re.split(r"\r?\n\s*\r?\n", t) if part.strip()) for t in originals):
                continue
        return {"offer": object_sha256(offer), "message_id": msg["message_id"], "digest": digest_message(msg),
                "attachment_sha256": source and source["attachment_sha256"]}
    raise ValidationError("no matching post-offer submission for this chart")


def _one_sentence(text):
    for m in _STOP.finditer(text):
        if not re.search(r"(?:\b(?:Mr|Mrs|Ms|Dr|Prof|St|e\.g|i\.e)|(?:\b[A-Za-z]\.)+[A-Za-z])$", text[:m.start()]):
            return False
    return True


def _plain_sentence(text):
    """Plain labels, Chinese instructions and standalone vocabulary need no sentence figure."""
    chunks = re.split(r"[\u3400-\u9fff\n。！？]", text)
    return any((re.search(r"_{2,}|\[[^\]]+\]", chunk) and WORD.search(chunk)) or
               any(len(WORD.findall(run)) > 1 for run in re.findall(r"[^.!?]+[.!?]", chunk)) for chunk in chunks)


def phrase_only(row):
    """A legacy word-pair comparison has no source anchor or full sentence on either side."""
    return (isinstance(row, dict) and "offset" not in row and "reading_example" not in row and
            all(isinstance(row.get(k), str) and row[k].strip() and not _plain_sentence(row[k])
                and _one_sentence(row[k]) for k in ("original", "replacement")))


def diagram_source(original, corrections, sentence):
    """Identify a diagram of the submitted line or of exactly its ordered, non-overlapping edits."""
    if (not isinstance(corrections, list) or
            not all(isinstance(t, str) and t.strip() and _one_sentence(t) for t in (original, sentence))):
        return None
    pieces, cursor = [], 0
    for row in corrections:
        if not isinstance(row, dict):
            return None
        start, quote, replacement = (row.get(k) for k in ("offset", "original", "replacement"))
        if (type(start) is not int or start < cursor or not isinstance(quote, str) or not quote.strip()
                or not isinstance(replacement, str) or not replacement.strip() or not original.startswith(quote, start)):
            return None
        pieces.extend((original[cursor:start], replacement))
        cursor = start + len(quote)
    normalized = normalize_sentence(sentence)
    if normalized == normalize_sentence(original):
        return "original"
    if corrections and normalized == normalize_sentence("".join(pieces) + original[cursor:]):
        return "corrected"
    return None


def _offset(text, quote, offset):
    if offset is None:
        offset = text.find(quote)
        require(offset >= 0 and text.find(quote, offset + 1) == -1, "repeated or missing source needs an offset")
    require(type(offset) is int and offset >= 0 and text.startswith(quote, offset), "source span mismatch")
    return offset


def merge_drafts(spec, existing, supplied):
    drafts = {r["id"]: r for r in existing}
    if supplied is not None:
        require(isinstance(supplied, list) and 0 < len(supplied) <= len(DRAFTS), "invalid review drafts")
        seen = set()
        for row in supplied:
            require(isinstance(row, dict) and set(row) == {"id", "text"} and isinstance(row["id"], str)
                    and row["id"] in DRAFTS - seen and isinstance(row["text"], str) and row["text"].strip()
                    and len(row["text"]) <= 60000, "invalid review draft")
            ident = row["id"]
            if ident == "handout":
                require(any(row["text"] in a.get("source_quote", "") for a in spec["assets"].values()),
                        "handout text is not in the verified lesson")
            if ident in drafts and ident != "rewrite":
                require(drafts[ident] == row, "the original draft has changed")
            drafts[ident] = dict(row)
            seen.add(ident)
    return list(drafts.values())


def _bind_draft(note, drafts):
    original = note.get("original_text")
    if original is None:
        require(not ({"original_text", "draft_id", "draft_offset"} & note.keys()), "missing original text")
        return
    require(isinstance(original, str) and original.strip() and len(original) <= 12000
            and _one_sentence(original), "a review card needs exactly one original sentence")
    if drafts or "draft_id" in note or "draft_offset" in note:
        require("draft_offset" not in note or type(note["draft_offset"]) is int, "invalid draft offset")
        matches = [d for d in drafts if d["id"] == note.get("draft_id", d["id"]) and original in d["text"]]
        require(len(matches) == 1, "original text must identify one approved draft")
        note["draft_id"] = matches[0]["id"]
        note["draft_offset"] = _offset(matches[0]["text"], original, note.get("draft_offset"))
        if note["draft_id"] == "handout":
            require(note.get("kind", "handout") == "handout", "a handout is not a learner draft")
            note["kind"] = "handout"


def _words(text):
    return re.findall(r"\w+(?:['’-]\w+)*", text)


def _figure(renderer, note, directory, index):
    diagram = note.get("diagram")
    require(isinstance(diagram, dict) and "sentence" in diagram, "provide one native diagram per sentence")
    try:
        model = renderer.normalize(diagram)
        renderer.validate(model)
    except (TypeError, ValueError, KeyError) as exc:
        raise ValidationError(str(exc)) from exc
    sentence = model["sentence"]
    nodes = model["nodes"]
    chunks = [*nodes, *(p for n in nodes for p in n["parts"])]
    require(_one_sentence(sentence) and re.search(r"[A-Za-z]", sentence)
            and _CHINESE.search(model.get("translation") or "")
            and all(_CHINESE.search(r.get("translation") or "") or
                    (not re.search(r"[A-Za-z]", r["text"]) and r["text"] == r.get("translation")) for r in chunks),
            "a sentence needs its complete bilingual explanation")
    require(len(nodes) > 1 or len(WORD.findall(sentence)) <= 1 or
            not (note.get("kind") or note.get("original_text") or _plain_sentence(sentence)),
            "split a complete sentence into connected chunks")
    require(_words(sentence) == [word for n in nodes for word in _words(n["text"])]
            and all(_words(n["text"]) == [w for p in n["parts"] for w in _words(p["text"])] for n in nodes)
            and [(n["row"], n["column"]) for n in nodes] == sorted((n["row"], n["column"]) for n in nodes),
            "the diagram must cover the sentence in order")
    if len(nodes) > 1:
        endpoints = {edge[k] for edge in model["edges"] for k in ("from", "to")}
        require(endpoints == {n["id"] for n in nodes}, "each chunk needs a labelled relation")
    original = note.get("original_text")
    if original:
        require(diagram_source(original, note.get("corrections", []), sentence),
                "the figure does not belong to the source or its correction")
    if note.get("kind") == "handout" or "chunk_roles" in note:
        roles = note.get("chunk_roles")
        require(isinstance(roles, dict) and set(roles) == {n["id"] for n in nodes}
                and all(v in ("fixed", "slot") for v in roles.values()), "identify fixed and replaceable chunks")
        for node in nodes:
            label = "Fixed phrase" if roles[node["id"]] == "fixed" else "Replaceable slot"
            node["note"] = (label + " · " + node.get("note", "")).rstrip(" ·")
    _, fragment = renderer.sentence_fragment(model, directory / f"sentence-{index}.html")
    return fragment.encode()


def _bind_example(row, note, spec):
    example = row.get("reading_example")
    if example is None:
        return
    fields = {"source_id", "unit_id", "quote", "meaning_zh"}
    require(isinstance(example, dict) and set(example) == fields and
            all(isinstance(example[k], str) and example[k].strip() for k in fields)
            and _CHINESE.search(example["meaning_zh"]) and len(example["quote"]) <= 320
            and note.get("original_text") and note.get("draft_id", "first") in {"first", "rewrite"},
            "a reading example needs its meaning and the learner's original location")
    links = [r for a in spec["assets"].values() for r in a["reading_sources"]
             if r["source_id"] == example["source_id"] and r["unit_id"] == example["unit_id"]
             and r.get("visibility") == "article_language_only" and example["quote"] in r["sentence"]]
    require(links and any(re.search(r"(?<!\w)" + re.escape(v) + r"(?!\w)", example["quote"], re.I)
                          for v in (row["replacement"], row.get("core")) if v),
            "unverified reading excerpt or unrelated expression")
    example.update(reference_id=links[0]["reference_id"], paragraph_id=links[0]["paragraph_id"],
                   writing_quote=row["original"], writing_offset=note.get("draft_offset", 0) + row["offset"])


def _corrections(note, spec):
    rows = note.get("corrections", [])
    require(isinstance(rows, list) and len(rows) <= 128, "invalid corrections")
    original = note.get("original_text")
    for row in rows:
        require(isinstance(row, dict) and row.keys() - {"offset", "reading_example", "core", "candidates"} == _CORRECTION
                and all(isinstance(row[k], str) and row[k].strip() for k in _CORRECTION)
                and ("core" not in row or isinstance(row["core"], str) and row["core"].strip())
                and isinstance(row.get("candidates", []), list)
                and all(isinstance(v, str) and v.strip() for v in row.get("candidates", [])),
                "invalid correction fields")
        if original:
            require("offset" not in row or type(row["offset"]) is int, "invalid correction offset")
            row["offset"] = _offset(original, row["original"], row.get("offset"))
        else:
            require(phrase_only(row), "missing correction source")
        _bind_example(row, note, spec)
    if original:
        _ordered(rows)


def _ordered(rows):
    rows.sort(key=lambda r: r["offset"])
    require(all(a["offset"] + len(a["original"]) <= b["offset"] for a, b in zip(rows, rows[1:])),
            "overlapping correction sources")


def _identity(note):
    if note.get("original_text"):
        return ("original", note.get("draft_id"), note.get("draft_offset"), note["original_text"])
    if slot := (note.get("habit_binding") or {}).get("slot"):
        # The current approved selection owns this slot even when its wording or title changes.
        return ("template", slot)
    diagram = note.get("diagram")
    require(diagram is None or isinstance(diagram, dict) and isinstance(diagram.get("sentence"), str),
            "invalid sentence diagram")
    return (note.get("kind"), note.get("title"), diagram and diagram["sentence"])


def _template_binding(repo, note):
    from .writing_habits import template_revision
    require(isinstance(note["habit_event_id"], str) and note["habit_event_id"].strip()
            and isinstance(note.get("diagram"), dict) and isinstance(note["diagram"].get("sentence"), str),
            "a template choice needs its original event and sentence")
    return template_revision(repo, repo / "intake", note["habit_event_id"], note["diagram"]["sentence"])


def merge_notes(repo, root, directory, spec, existing, supplied, drafts, revision):
    """Keep prior approved cards in place. Each source span owns at most one sentence card."""
    renderer = None
    positions = {}
    updated = list(existing)
    if supplied == existing:
        supplied = []
    if drafts:
        for note in updated:
            if note.get("original_text") and "draft_id" not in note:
                _bind_draft(note, drafts)
                require(note["draft_id"] != "handout", "a handout must be submitted with its verified source")
                for row in note.get("corrections", []):
                    if row.get("reading_example"):
                        row["reading_example"]["writing_offset"] = note["draft_offset"] + row["offset"]
    indexes = {_identity(n): i for i, n in enumerate(updated)}
    submitted = set()
    for pos, note in enumerate(deepcopy(supplied), 1):
        require(isinstance(note, dict) and _TEXT <= note.keys() <= _TEXT | {
            "original_text", "corrections", "diagram", "kind", "draft_id", "draft_offset", "chunk_roles", "habit_event_id"}
            and all(isinstance(note[k], str) and note[k].strip() and len(note[k]) <= 12000 for k in _TEXT)
            and ("kind" not in note or isinstance(note["kind"], str) and note["kind"] in SENTENCE_KINDS),
            "invalid writing note")
        _bind_draft(note, drafts)
        _corrections(note, spec)
        if "habit_event_id" in note:
            note["habit_binding"] = _template_binding(repo, note)
        ident = _identity(note)
        require(ident not in submitted, "duplicate sentence card")
        submitted.add(ident)
        if ident in indexes and note.get("original_text"):
            previous = updated[indexes[ident]]
            touched = {r["offset"] for r in note.get("corrections", [])}
            retained = [r for r in previous.get("corrections", []) if r["offset"] not in touched]
            if retained:
                note["corrections"] = [*retained, *note.get("corrections", [])]
                _ordered(note["corrections"])
        if "draft_id" in note:
            draft = note["draft_id"]
            require(note["draft_offset"] >= positions.get(draft, 0), "review sentences must follow draft order")
            positions[draft] = note["draft_offset"] + len(note["original_text"])
        if note.get("kind") == "handout":
            require(note.get("draft_id") == "handout" and not note.get("corrections"),
                    "separate the verified handout and the practical suggestion")
        require(not any(_plain_sentence(note[k]) for k in _TEXT), "put each full example in its own figure")
        if note.keys() & {"kind", "diagram", "original_text", "chunk_roles", "habit_event_id"}:
            renderer = renderer or native_renderer(repo)
            prior = updated[indexes[ident]] if ident in indexes else {}
            if (prior.get("figure") and all(prior.get(k) == note.get(k)
                    for k in ("diagram", "chunk_roles", "corrections", "kind"))):
                note["figure"] = prior["figure"]
            else:
                output = _figure(renderer, note, directory, f"{revision}-{pos}")
                note["figure"] = store_asset(root / "figures", output)
        if ident in indexes:
            updated[indexes[ident]] = note
        else:
            indexes[ident] = len(updated)
            updated.append(note)
    for d in drafts:
        slots = [i for i, n in enumerate(updated) if n.get("draft_id") == d["id"]]
        ordered = sorted((updated[i] for i in slots), key=lambda n: n["draft_offset"])
        end = 0
        for i, row in zip(slots, ordered):
            require(row["draft_offset"] >= end, "overlapping review cards")
            end = row["draft_offset"] + len(row["original_text"])
            updated[i] = row
    for note in updated:
        if "habit_event_id" in note and _identity(note) not in submitted:
            note["habit_binding"] = _template_binding(repo, note)
    return updated


def _public_counts(record, item):
    # Do not attach private candidate sets, complete paragraphs or the original-form search.
    result = {k: item.get(k) for k in ("form", "exact", "with_word_forms", "source", "status")}
    result.update(scope=record["scope"], corpus_version=record.get("corpus_version"))
    if item.get("core"):
        result["core"] = _public_counts(record, item["core"])
    return result


def _material_terms(note):
    """Keep repeated contiguous English expressions in a bilingual teaching note in display order."""
    for field in ("title", "body"):
        text = note[field]
        if field == "title" and not _CHINESE.search(text):
            continue
        start = end = None
        for match in WORD.finditer(text):
            if end is not None and not text[end:match.start()].isspace():
                yield text[start:end]
                start = None
            if start is None:
                start = match.start()
            end = match.end()
        if start is not None:
            yield text[start:end]


def _vocabulary(repo, assets, notes):
    forms = {}
    values = [v for a in assets.values() for v in (a["lemma"], a["collocation"])]
    values.extend(v for note in notes for v in _material_terms(note))
    for value in values:
        if not 0 < len(value.strip()) <= 200:
            continue
        form = key(value)
        if " ".join(WORD.findall(form)) == form:
            forms[value] = form
    if not forms:
        return {}
    try:
        report = writing_common.reading_evidence(repo, list(forms))
    except (OSError, ValueError, sqlite3.Error, ValidationError):
        return {raw: {"status": "unavailable", "form": form, "scope": writing_common.READING_SCOPE}
                for raw, form in forms.items()}
    found = {item["form"]: _public_counts(report, item) for item in report["items"]}
    return {raw: found[form] for raw, form in forms.items()}


def _question_uses(repo, state, notes):
    """Check each learner draft once and keep excerpt offsets local when no full draft was supplied."""
    from .writing_themes import question_use_review
    target = state.get("assigned_target")
    state.pop("question_use_review", None)
    if not target or not target.get("prediction_id") or not target.get("theme_items"):
        return
    uses = []
    for draft in state.get("review_drafts", []):
        if draft["id"] in {"first", "rewrite"}:
            items = question_use_review(target, draft["text"], repo=repo)
            if items:
                uses.append({"scope": "draft", "draft_id": draft["id"],
                             "source_sha256": text_sha256(draft["text"]), "items": items})
    for index, note in enumerate(notes):
        if (note.get("original_text") and not note.get("draft_id") and not note.get("habit_event_id")
                and note.get("kind", "sentence") == "sentence"):
            items = question_use_review(target, note["original_text"], repo=repo)
            if items:
                uses.append({"scope": "excerpt", "note": index,
                             "source_sha256": text_sha256(note["original_text"]), "items": items})
    if uses:
        state["question_use_review"] = uses


def prepare_evidence(repo, state, spec, notes, turn):
    """One immutable batch per display revision. The same expression must have the same counts."""
    state["material_counts"] = _vocabulary(repo, spec["assets"], notes)
    _question_uses(repo, state, notes)
    corrections = [row for note in notes for row in note.get("corrections", [])]
    if not corrections:
        state.pop("correction_evidence", None)
        return
    result = writing_common.correction_evidence(repo, corrections, turn=turn)
    require(result.get("turn") == turn and result.get("scope") == writing_common.READING_SCOPE
            and result.get("receipt_sha256") == object_sha256({k:v for k,v in result.items() if k != "receipt_sha256"})
            and len(result["items"]) == len(corrections), "wrong correction evidence")
    by_form = {r["form"]: r for r in state["material_counts"].values()}
    for row, item in zip(corrections, result["items"]):
        require(row["original"] == item["original"] and row["replacement"] == item["replacement"],
                "correction evidence is out of order")
        if (other := by_form.get(item.get("form"))) and other.get("exact") is not None:
            require(other["corpus_version"] == result["corpus_version"] and item.get("exact") is not None
                    and all(other["exact"][k] == item["exact"][k] for k in ("hits", "texts")),
                    "reading evidence changed between material and correction")
    state["correction_evidence"] = result


def question_vocabulary(repo, target, vocabulary):
    """Only an explicitly supplied subset of the current exercise bank may be shown."""
    from .writing_templates import lookup
    prediction = (target or {}).get("prediction_id")
    require(prediction and isinstance(vocabulary, dict) and set(vocabulary) == {"revision", "items"}
            and isinstance(vocabulary["items"], list) and vocabulary["items"]
            and vocabulary["revision"] == object_sha256(vocabulary["items"]), "unbound exercise vocabulary")
    result = lookup(repo, repo / "intake", prediction=prediction)
    selection = result.get("selection")
    selected = selection.get("question_vocabulary") if isinstance(selection, dict) else None
    require(isinstance(selected, dict) and isinstance(selected.get("items"), list),
            "Reading A vocabulary is unavailable. Recheck the source before showing these words.")
    eligible = {r["id"]: r for r in selected["items"]}
    for row in vocabulary["items"]:
        require(isinstance(row, dict) and isinstance(row.get("id"), str) and eligible.pop(row["id"], None) == row,
                "unknown, changed or repeated exercise word")
    return deepcopy(vocabulary)


def verify_templates(repo, notes):
    """A review cache may survive a lesson revision, but never a superseded choice."""
    checked = {}
    for note in notes:
        if note.get("habit_event_id"):
            key = (note["habit_event_id"], note["diagram"]["sentence"])
            if key not in checked:
                checked[key] = _template_binding(repo, note)
            require(checked[key] == note.get("habit_binding"),
                    "the approved template changed since this review was prepared")


def project_notes(state):
    """Expose only verified evidence for the current replacement and the matching source span."""
    result = state.get("correction_evidence") or {}
    items = iter(result.get("items", []))
    cards = []
    feedback = any(n.get("corrections") for n in state["notes"])
    for i, note in enumerate(state["notes"]):
        card = {k: note[k] for k in ("title", "body", "figure", "kind", "original_text", "draft_id", "draft_offset")
                if k in note}
        card["id"] = "current-feedback" if i == 0 and feedback else f"note-{i}"
        if note.get("original_text") and note.get("diagram"):
            source = diagram_source(note["original_text"], note.get("corrections", []), note["diagram"]["sentence"])
            require(source, "the saved diagram no longer matches this draft and correction")
            card["diagram_source"] = source
        counts = state.get("material_counts", {})
        terms = [counts[term] for term in _material_terms(note) if term in counts]
        if terms:
            card["reading_evidence"] = terms
        if note.get("corrections"):
            card["corrections"] = []
            for row_index, row in enumerate(note["corrections"]):
                public = {k: v for k, v in row.items() if k not in {"core", "candidates"}}
                ident = [state["attempt_id"], note.get("draft_id"), note.get("draft_offset"),
                         note.get("original_text"), row.get("offset"), row["original"]]
                if not note.get("original_text"):
                    ident.extend([_identity(note), row_index])
                prefix = "rewrite-" if note.get("draft_id") == "rewrite" else ""
                public["id"] = prefix + "reason-" + object_sha256(ident)[:16]
                if item := next(items, None):
                    require(row["original"] == item["original"] and row["replacement"] == item["replacement"],
                            "correction evidence no longer matches its source")
                    public["reading_evidence"] = _public_counts(result, item)
                card["corrections"].append(public)
        cards.append(card)
    return cards


def attach_templates(state, cards):
    """Never publish a plain fallback or a partially illustrated template."""
    diagrams = [(i, normalize_sentence(n["diagram"]["sentence"])) for i, n in enumerate(state["notes"])
                if n.get("diagram") and n.get("figure") and n.get("kind") in (None, "template")]
    pending = 0
    for template in state["templates"]:
        text = normalize_sentence(template["expression"])
        for start in range(len(diagrams)):
            matched = []
            for i, sentence in diagrams[start:]:
                if not text.startswith(sentence):
                    break
                matched.append(i)
                text = text[len(sentence):].lstrip()
                if not text:
                    break
            if matched and not text:
                for part, i in enumerate(matched, 1):
                    cards[i]["template"] = {k: template[k] for k in ("asset_id", "version", "applies_when", "avoid_when")}
                    cards[i]["template"].update(part=part, total=len(matched))
                break
            text = normalize_sentence(template["expression"])
        else:
            pending += 1
    return pending
