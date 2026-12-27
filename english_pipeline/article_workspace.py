"""Versioned, per-article display store. Only the local tutor CLI can mutate it."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from .article_sections import LABELS, _complete_panel, new_section, prepare_block, text_only_lesson, validate_patch, visible_block
from .article_source import checked_key, originals, read_article
from .errors import PipelineError, ValidationError
from .util import object_sha256

PROTOCOL = "study-display/v1"
SERVICE_VERSION = "english-article/1.9.7"
RUNTIME = Path.home() / "Library/Application Support/KaoyanEnglishArticle"
SCOPE = ("source_version", "attempt_id", "access_epoch")
SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions(
    revision INTEGER PRIMARY KEY, attempt TEXT NOT NULL, epoch TEXT NOT NULL,
    op TEXT NOT NULL, request_hash TEXT NOT NULL, manifest TEXT NOT NULL,
    session TEXT NOT NULL, turn TEXT NOT NULL, written_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS operations ON revisions(attempt, epoch, op);
CREATE INDEX IF NOT EXISTS capture_turn ON revisions(session, turn);
CREATE TABLE IF NOT EXISTS sections(
    unit TEXT NOT NULL, revision INTEGER NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(unit, revision)
);
"""


def scope(state):
    return {k: state[k] for k in SCOPE}


def metadata(state):
    return dict(entity_key=state["entity_key"], **scope(state), revision=state["revision"],
                content_hash=object_sha256(state))


def path_for(root, key):
    return root / "articles" / (checked_key(key) + ".sqlite3")


@contextmanager
def database(root, key, *, write=False, create=False):
    path = path_for(root, key)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    elif not path.is_file():
        raise ValidationError("article_unavailable")
    mode = "rwc" if create else ("rw" if write else "ro")
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=6)
    try:
        if create:
            db.executescript(SCHEMA)
        if write:
            db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db
        db.commit()
    finally:
        db.close()


def head(db):
    row = db.execute("SELECT manifest FROM revisions ORDER BY revision DESC LIMIT 1").fetchone()
    return json.loads(row[0]) if row else None


def saved_section(db, state, uid):
    rev = state["sections"].get(uid)
    if rev is None:
        return new_section()
    row = db.execute("SELECT body FROM sections WHERE unit=? AND revision=?", (uid, rev)).fetchone()
    body = json.loads(row[0])
    if object_sha256(body) != state["section_hashes"].get(uid):
        raise ValidationError("section_integrity_failure")
    return body


def verified(repo, root, state):
    try:
        source = read_article(repo, root, state["entity_key"])
    except (OSError, PipelineError, ValueError, KeyError) as exc:
        raise ValidationError("source_changed") from exc
    if source["source_version"] != state["source_version"]:
        raise ValidationError("source_changed")
    return source


def sentence_round(repo, root, ctx, key, unit, *, prepare=None):
    """Read one verified original and the active chat's write preconditions together."""
    with database(root, key) as db:
        state = head(db)
        if not state:
            raise ValidationError("article_unavailable")
        if state["session"] != ctx.session:
            raise ValidationError("new_attempt_required")
        if unit not in state["originals"]:
            raise ValidationError("original_outside_scope")
        if not unit.startswith("S"):
            raise ValidationError("original_sentence_required")
        receipt = metadata(state)
        binding = state["binding"]
        extra = {}
        if prepare is None:
            article = verified(repo, root, state)
            source = article["sections"].get(unit)
            if source is None or "text" not in source:
                raise ValidationError("original_sentence_required")
        else:
            from .util import sentence_sha256
            # The context reader verifies the same live record and original in
            # one bounded unit query. Do not open and segment the article again.
            if (binding["source_id"] != key or object_sha256(binding) != state["source_version"]
                    or key.startswith("TEMP-")):
                raise ValidationError("diagram context requires the current indexed article")
            prepared = prepare(binding, receipt)
            scope = prepared["scope"]
            if (scope["kind"] != "article" or scope["unit_id"] != unit
                    or any(scope.get(k) != v for k, v in binding.items())):
                raise ValidationError("diagram_context_mismatch")
            source = dict(text=prepared["sentence"], text_sha256=scope["text_sha256"],
                          paragraph_id=prepared["paragraph_id"], sentence_sha256=sentence_sha256(prepared["sentence"]))
            extra = {k: prepared[k] for k in ("memory", "vocabulary", "context_path", "sense_fields") if k in prepared}
        section = saved_section(db, state, unit)
        user = ctx.current_user()
        return {
            **receipt, **extra, "binding": binding,
            "unit_id": unit, **source, "stage": section["stage"],
            "message_id": user["message_id"], "turn_id": ctx.turn_id,
        }


def require_scope(state, req):
    if any(req.get(k) != state[k] for k in SCOPE):
        raise ValidationError("scope_expired")


def require_revision(state, req):
    if type(req.get("expected_revision")) is not int or req["expected_revision"] != state["revision"]:
        raise ValidationError("revision_conflict")


def initialize(article, ctx, data, previous=None):
    uid = data.get("active_unit_id", next(iter(article["sections"])))
    allowed = originals(article, data.get("originals", []), uid)
    return {"entity_key":article["binding"]["source_id"], "binding":article["binding"],
            "source_version":article["source_version"], "attempt_id":uuid4().hex,
            "access_epoch":uuid4().hex, "session":ctx.session, "start_line":ctx.current_user()["metadata"]["rollout_line"],
            "active_unit_id":uid, "originals":allowed, "sections":{}, "section_hashes":{},
            "revision":previous["revision"] + 1 if previous else 1}


def _figure_model(root, digest):
    from .article_figures import SENTENCE_PAYLOAD, read_figure
    if not digest:
        return None
    models = SENTENCE_PAYLOAD.findall(read_figure(root, digest).decode())
    return json.loads(models[0]) if len(models) == 1 else None


def _prepare_change(ctx, state, section, change, article):
    """Check an amendment against the exact block it replaces, never a sibling tab."""
    from .article_figures import validate_sentence_revision
    role = change["role"]
    if role not in {"figure", "question_language", "vocabulary", "refresh_figure"}:
        if "confirmed_mistakes" in change:
            raise ValidationError("confirmed_mistakes_require_diagram")
        return prepare_block(ctx, state, section, change, article)
    key = change.get("block_id", role)
    if role == "question_language":
        key = f"{change.get('tab')}-{key}"
    before = next((b for b in section["blocks"] if b["id"] == key), {})
    previous = before.get("figure")
    prepare_block(ctx, state, section, change, article)
    block = next(b for b in section["blocks"] if b["id"] == key)
    current = block.get("figure")
    # A requested word is a separate teaching surface, not an amendment to
    # the full tab. Keep only the prior full digest privately so a later full
    # amendment still has to retain its earlier verified corrections.
    if role == "question_language" and block.get("point_request"):
        full = before.get("prior_full_figure") if before.get("point_request") else previous
        if full:
            block["prior_full_figure"] = full
        previous = None
    elif role == "question_language" and before.get("point_request"):
        previous = before.get("prior_full_figure")
    elif role == "vocabulary" and block.get("point_request") != before.get("point_request"):
        previous = None
    if not current and (previous or "confirmed_mistakes" in change):
        raise ValidationError("cannot_drop_current_diagram")
    if not current:
        return
    kind = ("vocabulary" if block["role"] == "vocabulary" else
            "diagram" if block["role"] == "question_language" else
            before.get("figure_kind", "diagram") if role == "refresh_figure" else change.get("kind", "diagram"))
    block["figure_kind"] = kind
    if previous == current and "confirmed_mistakes" not in change:
        return
    prior = _figure_model(ctx.root, previous)
    model = _figure_model(ctx.root, current)
    if model is not None:
        validate_sentence_revision(prior, model, change.get("confirmed_mistakes"), kind=kind)
    elif prior is not None or "confirmed_mistakes" in change or kind in {"diagram", "vocabulary", "word"}:
        raise ValidationError("current_sentence_figure_required")


def _check_sentence_lesson(ctx, article, changes, changed):
    """A full explanation must be usable in the same commit as its grant."""
    from .article_figures import reading_feedback_check
    for uid, section in changed.items():
        if not uid.startswith("S") or section["stage"] == "before_translation":
            continue
        local = [change for change in changes if change["unit"] == uid]
        requested = any(c["role"] == "translation" or (c["role"] == "direct_request" and
                        c.get("extent", section.get("extent")) == "sentence") for c in local)
        if requested and text_only_lesson(ctx, uid, local):
            continue
        first = next((b["message_id"] for b in section["blocks"] if b["role"] == "first_attempt"), None)
        known = [w for w in section.get("words", []) if first and w["message_id"] == first]
        multiple = len({w["source_form"] for w in known if w["issue"] != "uncertain"}) > 1
        word_blocks = {c.get("block_id", "figure") for c in local
                       if c["role"] == "figure" and c.get("kind") == "word"}
        if multiple and word_blocks:
            for block in section["blocks"]:
                if block["id"] in word_blocks:
                    word_model = _figure_model(ctx.root, block["figure"])
                    if any(w["evidence_kind"] == "current_translation" for n in word_model["nodes"]
                           for w in n.get("vocabulary", ())):
                        requested = True
        if not requested:
            continue
        original = article["sections"][uid]["text"]
        submitted = {c.get("block_id", "figure") for c in local
                     if c["role"] == "figure" and c.get("kind", "diagram") == "diagram"}
        for block in reversed(section["blocks"]):
            if (block["role"] != "figure" or block.get("figure_kind", "diagram") != "diagram"
                    or (submitted and block["id"] not in submitted)
                    or not visible_block(section, block, root=ctx.root)):
                continue
            model = _figure_model(ctx.root, block.get("figure"))
            if (model and model.get("sentence") == original and _complete_panel(model)
                    and not reading_feedback_check(model, known)["missing"]):
                break
        else:
            raise ValidationError("complete_sentence_diagram_required")


def _check_context_grants(changes):
    """A permission change invalidates the old receipt regardless of block order."""
    if not any(isinstance(c, dict) and c.get("role") in ("protect", "question_request") for c in changes):
        return
    from .diagram_context import _read_context
    for change in changes:
        if isinstance(change, dict) and change.get("context"):
            if "article_receipt" in _read_context(Path(change["context"])):
                raise ValidationError("article context revision or permission changed")


def apply(repo, root, ctx, data):
    from .article_source import supplied_material
    action = data.get("operation")
    key = data.get("entity_key")
    if action == "open" and "original_message" in data:
        if key:
            raise ValidationError("temporary_identity_is_derived")
        key = supplied_material(root, ctx.messages, ctx.session, data["original_message"])
    checked_key(key)
    if action not in ("open", "reset", "patch", "map_catalog") or data.get("subject", "english") != "english" or (
            data.get("protocol", PROTOCOL) != PROTOCOL):
        raise ValidationError("invalid_display_operation")
    if action == "open":
        article = read_article(repo, root, key)
        key = article["binding"]["source_id"]
    op = checked_key(data.get("operation_id"))
    signature = object_sha256(data)
    with database(root, key, write=True, create=action == "open") as db:
        state = head(db)
        if state and action == "open":
            verified(repo, root, state)
            if state["session"] != ctx.session:
                raise ValidationError("new_attempt_required")
            previous = db.execute("SELECT attempt,epoch,request_hash FROM revisions WHERE op=? ORDER BY revision DESC LIMIT 1", (op,)).fetchone()
            if previous and tuple(previous[:2]) != (state["attempt_id"],state["access_epoch"]):
                raise ValidationError("scope_expired")
            if previous and previous[2] != signature:
                raise ValidationError("operation_id_conflict")
            return {**metadata(state), "status":"resumed"}
        changed = {}
        if action == "open":
            state = initialize(article, ctx, data)
        else:
            if not state:
                raise ValidationError("article_unavailable")
            # A reset, protection or review grant rotates its own input epoch.
            # A lost reply can be recovered only while that exact write is current.
            if (data.get("access_epoch") != state["access_epoch"]
                    and state["session"] == ctx.session and state["entity_key"] == key):
                latest = db.execute(
                    "SELECT revision,attempt,epoch,session,op,request_hash "
                    "FROM revisions ORDER BY revision DESC LIMIT 1"
                ).fetchone()
                if latest == (state["revision"], state["attempt_id"], state["access_epoch"],
                              ctx.session, op, signature):
                    verified(repo, root, state)
                    return {**metadata(state), "status": "idempotent"}
            require_scope(state, data)
            if action == "reset":
                require_revision(state, data)
                article = read_article(repo, root, key)
                # A reset is an explicit rebinding, including a deliberate resegmentation.
                if data.get("new_source_version") != article["source_version"]:
                    raise ValidationError("current_source_version_required")
                state = initialize(article, ctx, data, state)
            else:
                if state["session"] != ctx.session:
                    raise ValidationError("scope_expired")
                article = verified(repo, root, state)
                prior = db.execute("SELECT request_hash, manifest FROM revisions WHERE attempt=? AND epoch=? AND op=?",
                                   (state["attempt_id"], state["access_epoch"], op)).fetchone()
                if prior:
                    if prior[0] != signature:
                        raise ValidationError("operation_id_conflict")
                    return {**metadata(json.loads(prior[1])), "status":"idempotent"}
                require_revision(state, data)
                if action == "map_catalog":
                    if not key.startswith("TEMP-"):
                        raise ValidationError("temporary_material_required")
                    target = read_article(repo,root,checked_key(data["catalog_source_id"]))
                    mapped = data.get("unit_mapping")
                    if (target["binding"]["source_id"].startswith(("TEMP-","SYN-"))
                            or target["source_version"] != data.get("catalog_source_version")
                            or not isinstance(mapped,dict) or set(mapped) != set(article["sections"])
                            or len(set(mapped.values())) != len(mapped)
                            or any(target["sections"].get(other,{}).get("text_sha256") != article["sections"][uid]["text_sha256"]
                                   for uid,other in mapped.items())):
                        raise ValidationError("explicit_verified_sentence_mapping_required")
                    state["catalog_mapping"] = {"binding":target["binding"], "units":mapped}
                    state["revision"] += 1
                else:
                    # Bind any prepared figure to the revision before this patch.
                    ctx.article_receipt = metadata(state)
                    changes = data.get("changes")
                    if not isinstance(changes, list) or not 1 <= len(changes) <= 64:
                        raise ValidationError("bounded_section_patch_required")
                    _check_context_grants(changes)
                    next_unit = data.get("active_unit_id", state["active_unit_id"])
                    allowed = originals(article, data.get("originals", []), next_unit)
                    released = list(dict.fromkeys([*state["originals"], *allowed]))
                    state["revision"] += 1
                    for change in changes:
                        uid = change["unit"]
                        if uid not in released:
                            raise ValidationError("original_outside_scope")
                        if uid not in changed:
                            changed[uid] = saved_section(db, state, uid)
                        _prepare_change(ctx, state, changed[uid], change, article)
                    validate_patch(ctx, state, article, changes, changed)
                    _check_sentence_lesson(ctx, article, changes, changed)
                    state["originals"] = released
                    tabs = [c["tab"] for c in changes if c["unit"] == next_unit and c["role"] == "question_language"]
                    if tabs:
                        tab = data.get("active_tab", "STEM" if "STEM" in tabs else tabs[0])
                        if tab not in tabs:
                            raise ValidationError("active_language_tab_outside_patch")
                        changed[next_unit].update(active_tab=tab, tab_revision=state["revision"])
                    state["active_unit_id"] = next_unit
        for uid, body in changed.items():
            body["bound_original"] = article["sections"][uid]
            db.execute("INSERT INTO sections VALUES (?,?,?)", (uid, state["revision"], json.dumps(body, ensure_ascii=False)))
            state["sections"][uid] = state["revision"]
            state["section_hashes"][uid] = object_sha256(body)
        # The single transaction publishes scope, changed sections and replay receipt together.
        db.execute("INSERT INTO revisions VALUES (?,?,?,?,?,?,?,?,?)",
                   (state["revision"], state["attempt_id"], state["access_epoch"], op, signature,
                    json.dumps(state, ensure_ascii=False), ctx.session, ctx.turn_id, time.time()))
        result = metadata(state)
    return {**result, "status":"saved", "committed_ns":time.time_ns()}


def public_blocks(section, binding, uid, *, root=None):
    """Whitelist the public projection. No client-supplied stage/grant is consulted."""
    question = uid.startswith("Q")
    if not question and section["stage"] == "before_translation":
        return []
    blocks = []
    for block in section["blocks"]:
        role = block["role"]
        if not visible_block(section, block, root=root):
            continue
        if role not in LABELS or question != (role in {"answer", "question_attempt", "question_language", "review_figure"}):
            continue
        if role in {"answer","review_figure"}:
            grant = section["grant"]
            if not grant or grant["source_binding"] != binding or grant["unit"] != uid or block["grant"] != object_sha256(grant):
                continue
        safe = {k:block[k] for k in ("id","role","actor","text","tab","hint_dependence","transcribed","reason","figure")
                if k in block}
        if role == "question_language" and block.get("point_request"):
            safe["extent"] = "point"
        safe["label"] = ("Initial reasoning" if role == "question_attempt" and not block.get("choice")
                         else LABELS[role])
        if role == "comparison":
            safe["suggestions"] = [{k:s[k] for k in ("style","text","meaning_relation","basis")} for s in block["suggestions"]]
        blocks.append(safe)
    return blocks


def project(repo, root, key, *, since=None, epoch=None, meta_only=False):
    with database(root, key) as db:
        state = head(db)
        if not state:
            raise ValidationError("article_unavailable")
        article = verified(repo, root, state)
        meta = metadata(state)
        if meta_only:
            return {**meta, "focus_anchors":state["originals"]}
        # Only a manifest in the current scope qualifies for a delta.
        old = None
        if epoch == state["access_epoch"] and since is not None and 0 <= since <= state["revision"]:
            row = db.execute("SELECT manifest FROM revisions WHERE revision=? AND epoch=?", (since, epoch)).fetchone()
            old = json.loads(row[0]) if row else None
        current_originals = set(state["originals"])
        previous_originals = set(old["originals"]) if old else set()
        changed = []
        for uid, src in article["sections"].items():
            visible = uid in current_originals
            if old and visible == (uid in previous_originals) and state["sections"].get(uid) == old["sections"].get(uid):
                continue
            # Future questions are completely absent. Unreleased sentence text has only a position.
            if uid.startswith("Q") and not visible:
                continue
            sec = saved_section(db, state, uid) if visible else new_section()
            if uid.startswith("Q") and "stage" not in sec:
                # Older question records carry a scoped grant, not a sentence stage.
                sec = {**sec, "stage": "before_translation"}
            item = dict(id=uid, paragraph_id=src.get("paragraph_id"), stage=sec["stage"],
                        blocks=public_blocks(sec, article["binding"], uid, root=root))
            if visible:
                item.update({k:src[k] for k in ("text","tabs") if k in src})
                if sec.get("active_tab") in src.get("tabs", {}):
                    item.update(active_tab=sec["active_tab"], tab_revision=sec["tab_revision"])
                point = sec["stage"] == "direct_explanation" and sec.get("extent") == "point"
                if sec.get("words") and not point and ("tabs" in src or sec["stage"] != "before_translation"):
                    item["words"] = [{k: w[k] for k in ("tab", "source_form", "context_meaning",
                                                          "user_translation", "issue")} for w in sec["words"]
                                     if w.get("tab") not in sec.get("local_tabs", {})]
            changed.append(item)
        return {**meta, "service_version":SERVICE_VERSION, "active_unit_id":state["active_unit_id"],
                "synthetic":key.startswith("SYN-"), "learning_evidence":False,
                "full":old is None, "sections":changed}
