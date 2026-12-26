"""Build comparison evidence from the frozen reading material, without running lesson HTML."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path

from .errors import FormalModelReviewPending, PipelineError
from .formal_review_evidence import SECRET, _sentence_ranges, _unread, frozen_messages, message_ref
from .reading_preparation import DEFAULT_OUTPUT, query as prepared_article
from .util import bytes_sha256, file_sha256, load_json, normalize_sentence, object_sha256

FIGURE = re.compile(rb'<script type="application/json" id="sentence-[0-9a-f]{12}-data">(.*?)</script>', re.S)
JSON_STRING = re.compile(rb'"(?:[^"\\]|\\.)*"')
UNIT = re.compile(r"(?:S\d+|Q\d+(?:-(?:STEM|[ABCD]))?)\Z")
Q_NUMBER = re.compile(r"(?:第\s*(\d{1,3})\s*题|\bQ(\d{1,3})\b|(?m:^#{1,4}\s*(\d{1,3})[.．]))", re.I)
NUMBERED = re.compile(r"(?m)^(?:\s*#{1,4}\s*)?(\d{1,3})\\?[.、．][ \t]*")
UNIT_HEADING = re.compile(
    r"(?mi)^[ \t]*(?:#{1,5}[ \t]*)?(?:\*\*)?(S\d+|Q\d+(?:-(?:STEM|[ABCD]))?|第\s*[0-9一二三四五六七八九十]+\s*[句题])(?=[\s·.、：:，）)｜]|\*\*|$)"
)
ASSET_LINK = re.compile(r"\ue200visualize\ue202.*?\ue201|<image\b[^>]*>(?:</image>)?", re.S)
LEX = {"item", "source_form", "context_meaning", "user_translation", "sense_cue", "issue", "evidence_kind"}
COMPARE = {"target_text", "text", "translation", "target_translation", "status", "distinction"}
FEEDBACK = {"kind", "label", "span", "quote", "correction", "cue"}
LOCAL_HEADER = "## My request:"


def learner_request_start(text):
    if text.lstrip().startswith(("# Files mentioned by the user:", "# Applications mentioned by the user:")):
        header = re.search(rf"(?m)^{re.escape(LOCAL_HEADER)}[ \t]*$", text)
        if header:
            return header.end()
    return 0


def reading_source(identity):
    source_id = identity.get("source_id", "")
    if (
        not isinstance(source_id, str)
        or not source_id
        or source_id.startswith(("WRUNIT-", "WRCOURSE-"))
        or identity.get("writing_session")
    ):
        return False
    if re.fullmatch(r"EXAM-READING-\d{4}-T\d+", str(identity.get("reference_id", ""))):
        return True
    unit = identity.get("unit_id") or identity.get("sentence_id") or identity.get("question_id") or ""
    return bool(
        identity.get("source_sentence")
        and UNIT.fullmatch(unit)
        and identity.get("source_kind") in {"article", "question", "option", "explanation"}
    )


def _ordered_strings(obj, path=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield None, k
            yield from _ordered_strings(v, path + "/" + k.replace("~", "~0").replace("/", "~1"))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _ordered_strings(v, f"{path}/{i}")
    elif isinstance(obj, str):
        yield path, obj


class _CardText(HTMLParser):
    """Accept text inside simple, offered vocabulary cards. Never read code or attributes as content."""

    def __init__(self, text):
        super().__init__(convert_charrefs=False)
        self.text = text
        self.starts = [0] + [m.end() for m in re.finditer("\n", text)]
        self._char_pos = self._byte_pos = 0
        self.depth = 0
        self.skip = 0
        self.fragments = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "template", "noscript"):
            self.skip += 1
        if tag == "details" and not self.skip:
            self.depth += 1

    def handle_endtag(self, tag):
        if tag == "details" and self.depth:
            self.depth -= 1
        if tag in ("script", "style", "template", "noscript") and self.skip:
            self.skip -= 1

    def _byte_offset(self, pos):
        # Parser positions count characters. Count the original markup and skipped text too.
        offset = None
        if pos >= self._char_pos:
            try:
                offset = self._byte_pos + len(self.text[self._char_pos:pos].encode())
            except UnicodeEncodeError:
                pass  # Retry the full prefix below to preserve the original exception position.
        if offset is None:
            offset = len(self.text[:pos].encode())
        self._char_pos, self._byte_pos = pos, offset
        return offset

    def handle_data(self, data):
        if self.depth and not self.skip and data.strip():
            line, col = self.getpos()
            pos = self.starts[line - 1] + col
            self.fragments.append(
                (
                    f"card/text/{len(self.fragments)}",
                    data,
                    self._byte_offset(pos),
                    self._byte_offset(pos + len(data)),
                )
            )


@lru_cache(maxsize=128)
def _parse_asset(path, digest):
    raw = path.read_bytes()
    if bytes_sha256(raw) != digest:
        raise FormalModelReviewPending("reading HTML member hash changed")
    figures = []
    for n, match in enumerate(FIGURE.finditer(raw)):
        obj = json.loads(match[1])
        if obj.get("schema") != "english-sentence-diagram-v1":
            continue
        if not isinstance(obj.get("sentence"), str):
            continue
        fields = {}
        for token, (pointer, value) in zip(
            JSON_STRING.finditer(match[1]), _ordered_strings(obj), strict=True
        ):
            if pointer is None:
                continue
            if json.loads(token[0]) != value:
                raise ValueError("figure token does not match decoded field")
            fields[pointer] = (
                f"script/{n}#{pointer}",
                value,
                match.start(1) + token.start(),
                match.start(1) + token.end(),
            )
        figures.append((obj, fields))
    card = []
    if not figures and b"<details" in raw and b"<script" not in raw.lower():
        reader = _CardText(raw.decode())
        reader.feed(reader.text)
        reader.close()
        card = reader.fragments
    return figures, card


def checked_asset(package, node, *, figures_only=False):
    """Verify the member before allowing a figure scan to ignore a plain card."""
    root = Path(package["path"]).resolve(strict=True)
    rel = Path(node["path"])
    path = root / rel
    if rel.is_absolute() or ".." in rel.parts or path.resolve() != path or root not in path.parents:
        raise FormalModelReviewPending("invalid frozen attachment path")
    size = path.stat().st_size
    if size != node["bytes"]:
        raise FormalModelReviewPending("frozen attachment bytes changed")
    raw = None
    if figures_only and size <= 64 * 1024:
        with path.open("rb") as stream:
            raw = stream.read(size + 1)
        valid = len(raw) == size and bytes_sha256(raw) == node["sha256"]
    else:
        valid = file_sha256(path) == node["sha256"]
    if not valid:
        raise FormalModelReviewPending("frozen attachment bytes changed")
    # Marked sections can raise on older HTML parsers. Leave these to the normal reader.
    if raw is not None and b"<details" in raw and not re.search(rb"<(?:script|!\[)", raw, re.I):
        return None
    return path


def _fig_rows(diagram, fields, terms):
    """Keep the translation, and whole contextual groups for the selected word/structure."""
    selected = []
    hits = []

    def take(keys, dst):
        dst.extend(fields[k] for k in keys if k in fields)

    def relevant(values):
        text = " ".join(v for v in values if isinstance(v, str)).casefold()
        return any(t in text for t in terms)

    take(["/sentence", "/translation"], selected)
    for i, fb in enumerate(diagram.get("reading_feedback", [])):
        if isinstance(fb, dict):
            group = []
            take([f"/reading_feedback/{i}/" + k for k in sorted(FEEDBACK)], group)
            hits.append((relevant(fb.values()), group))

    def walk(nodes, base):
        for i, node in enumerate(nodes):
            if not isinstance(node, dict):
                continue
            stem = f"{base}/{i}"
            group = []
            take([stem + "/" + k for k in ("text", "translation", "role")], group)
            hits.append((relevant((node.get("text"),)), group))
            for label, keys in [
                ("vocabulary", LEX),
                ("comparisons", COMPARE),
                ("parts", {"text", "translation", "role", "sense_cue"}),
            ]:
                for j, part in enumerate(node.get(label, [])):
                    if not isinstance(part, dict) or (label == "parts" and "sense_cue" not in part):
                        continue
                    group = []
                    take([f"{stem}/{label}/{j}/{k}" for k in sorted(keys)], group)
                    hits.append((relevant(part.get(k) for k in keys), group))
            inner = node.get("breakdown")
            if isinstance(inner, dict):
                walk(inner.get("nodes", []), stem + "/breakdown/nodes")

    walk(diagram.get("nodes", []), "/nodes")
    matched = [g for ok, g in hits if ok]
    # If there is no exact term mapping the whole sentence teaching context is required.
    for g in matched or [g for _, g in hits]:
        selected.extend(g)
    return selected


def _visible_figure(diagram):
    """Match the relation-only inline projection to its full article counterpart."""
    nodes = [(n.get("id"), n.get("text"), n.get("translation"), n.get("role"))
             for n in diagram.get("nodes", []) if isinstance(n, dict)]
    return object_sha256([diagram["sentence"], diagram.get("translation"), nodes, diagram.get("edges", [])])


def _offered_figures(message, members, errors):
    """Older captures may attach two edits of a sentence to one stable link."""
    pins = set(re.findall(r"/english-lesson-revisions/([a-f0-9]{64})\.html", message["content"]))
    candidates = {}
    for ptr, digest, figs in members:
        for diagram, fields in figs:
            candidates.setdefault(diagram["sentence"], []).append((ptr, digest, diagram, fields))
    for variants in candidates.values():
        pinned = [v for v in variants if v[1] in pins]
        if pinned:
            visible = {_visible_figure(v[2]) for v in pinned}
            variants = [v for v in variants if v[1] in pins or
                        (v[2].get("relation_only") is not True and _visible_figure(v[2]) in visible)]
        full = {object_sha256(v[2]) for v in variants if not v[2].get("relation_only")}
        if len(full) > 1 or len({_visible_figure(v[2]) for v in variants}) > 1:
            if not pinned:
                errors.add("ambiguous_reading_figure_revision")
                continue
            # A unique visible projection does not prove which hidden notes it accompanied.
            variants = pinned
        for ptr, _, diagram, fields in variants:
            yield ptr, diagram, fields


def _chapter(text, uid, questions, *, inline=False):
    """Find real question/sentence headings, including ordered first-choice lists."""
    m = re.fullmatch(r"(Q\d+)(?:-(?:STEM|[ABCD]))?", uid or "")
    wanted = m[1] if m else uid
    heads = []
    for h in UNIT_HEADING.finditer(text):
        key = h[1].upper()
        if key.startswith("第"):
            digits = "一二三四五六七八九"
            number = key[1:-1].strip()
            if number.isdigit():
                num = int(number)
            elif re.fullmatch("[一二三四五六七八九]?十[一二三四五六七八九]?", number):
                tens, ones = number.split("十")
                num = (digits.index(tens) + 1 if tens else 1) * 10 + (digits.index(ones) + 1 if ones else 0)
            elif number in digits and len(number) == 1:
                num = digits.index(number) + 1
            else:
                continue
            key = f"Q{num}" if "题" in key else f"S{num:02}"
        heads.append((h.start(), key.split("-")[0] if m else key))
    if inline and wanted:
        pattern = r"(?:^|(?<=[。！？；\n]))[ \t]*(第\s*\d+\s*[题句]|[SQ]\d+)(?=[\s·:：，、]|我|是|选|应|说)"
        for h in re.finditer(pattern, text, re.I):
            raw = h[1].upper()
            if raw.startswith("第"):
                number = int(re.search(r"\d+", raw)[0])
                label = f"Q{number}" if raw.endswith("题") else f"S{number:02}"
            else:
                label = raw
            if (m and label.startswith("Q")) or (not m and label.startswith("S")):
                heads.append((h.start(), label))
    ents = list(NUMBERED.finditer(text))
    if m and len(ents) > 1:
        nums = [int(x[1]) for x in ents]
        for ix, h in enumerate(ents):
            line = text[h.end() :].split("\n", 1)[0]
            named = Q_NUMBER.search(line)
            qnum = next((s for s in named.groups() if s), None) if named else None
            if qnum:
                key = "Q" + qnum
            elif "Q" + str(nums[ix]) in questions:
                key = "Q" + str(nums[ix])
            elif nums == list(range(1, len(questions) + 1)) and any(
                re.search("第\\s*" + q[1:] + "\\s*题", text[e.end() :].split("\n", 1)[0])
                for e, q in zip(ents, questions)
            ):
                key = questions[ix]
            else:
                continue
            heads.append((h.start(), key))
    heads = sorted(set(heads))
    if len(set(k for _, k in heads)) < 2 or not any(k == wanted for _, k in heads):
        return [(0, len(text))] if text else []
    # The common introduction gives the attempt/help conditions for all the numbered items.
    intervals = [(0, heads[0][0])] if heads[0][0] else []
    for i, (pos, key) in enumerate(heads):
        if key == wanted:
            intervals.append((pos, heads[i + 1][0] if i + 1 < len(heads) else len(text)))
    return intervals


def _split(text, start, end, limit):
    if len(text[start:end].encode()) <= limit:
        return [(start, end)]
    chunks = []
    for match in re.finditer(r"[^\n]+(?:\n|$)", text[start:end]):
        left = start + match.start()
        right = start + match.end()
        for a, b in _sentence_ranges(text, left, right):
            if chunks and len(text[chunks[-1][0] : b].encode()) <= limit:
                chunks[-1] = (chunks[-1][0], b)
            else:
                chunks.append((a, b))
    return chunks


class ReadingEvidence:
    def __init__(self, repo, state, manifest):
        self.turn_contract = manifest.get("reading_followup_contract")
        self.packages = {r["package_id"]: r for r in manifest["package_documents"]}
        self.identities = manifest["source_snapshot"]
        self.conversations = {}
        self.units = {}
        self.assets = {}
        for p, rec in self.packages.items():
            identity = self.identities[p]
            if not reading_source(identity):
                continue
            self.conversations[p] = frozen_messages(rec)
            self.assets[p] = load_json(Path(rec["path"]) / "manifest.json")["attachments"]
            # A hot prepared article is only a locator. Its sentences must match the frozen identity.

            source = identity.get("source_sentence", "")
            try:
                current = prepared_article(
                    repo / DEFAULT_OUTPUT,
                    source_id=identity["source_id"],
                    source_hash=identity.get("source_hash"),
                    repo_root=repo,
                )
            except (PipelineError, OSError, ValueError):
                # A verified single-unit Capture has a usable original even on an older installation.
                uid = identity.get("unit_id") or identity.get("sentence_id") or identity.get("question_id")
                self.units[p] = {uid: source} if uid and UNIT.fullmatch(uid) and source else {}
                continue
            rows = current["units"]
            full = "\n\n".join(r["text"] for r in rows)
            # A whole-question Capture joins its verified stem and options with single newlines.
            question_match = any(
                q["question_id"] == identity.get("unit_id") == identity.get("question_id")
                and source == "\n".join(unit["text"] for unit in q["units"])
                for q in current.get("questions", [])
            )
            if (
                (identity.get("reference_id") and current["reference_id"] != identity["reference_id"])
                or identity.get("record_sha256") not in (None, current["record_sha256"])
                or not source
                or ("\n\n" + source + "\n\n") not in ("\n\n" + full + "\n\n")
                and source not in {r["text"] for r in current.get("paragraphs", []) if "text" in r}
                and not question_match
            ):
                self.units[p] = {}
                continue
            self.units[p] = {r["unit_id"]: r["text"] for r in rows}

    def project(self, action, item, limit):
        refs = list(action["_resolved_evidence"])
        pids = list(dict.fromkeys(r["binding"]["package_id"] for r in refs))
        if not pids or not all(p in self.units for p in pids):
            return None
        event = action.get("event", {})
        row = action.get("row", {})
        uid = event.get("unit_id")
        if uid and not UNIT.fullmatch(uid):
            uid = None
        terms = [
            v.strip().casefold()
            for v in (item, event.get("user_response", ""))
            if isinstance(v, str) and v.strip()
        ]
        text_hint = "\n".join(
            [
                row.get("source_sentence", ""),
                action.get("updates", {}).get("usage", ""),
                *action.get("additions", {}).get("来源与示例", []),
            ]
        )
        sentences = {}
        for p in pids:
            catalog = self.units[p]
            chosen = [k for k, v in catalog.items() if v and v in text_hint]
            if uid:
                chosen.extend(k for k in catalog if k == uid or k.startswith(uid + "-"))
            # Multiple occurrences of a word can be jointly cited; retain all corresponding units.
            sentences[p] = dict.fromkeys(chosen)
        att_data = {}
        errors = set()
        if any(not self.units[p] for p in pids):
            errors.add("reading_unit_catalog_unavailable")

        def attach(r):
            b = r["binding"]
            p = b["package_id"]
            v = r["value"]
            path = checked_asset(self.packages[p], v)
            if v.get("mime_type") != "text/html":
                errors.add("attachment_not_read_by_text_review")
                return
            try:
                figs, card = _parse_asset(path, v["sha256"])
            except (ValueError, TypeError, AttributeError, RecursionError):
                errors.add("invalid_reading_html")
                return
            if not figs and not card:
                errors.add("unsupported_reading_html")
                return
            att_data[(p, b["pointer"])] = (figs, card)
            known = self.units[p]
            if not sentences[p]:
                for k, s in known.items():
                    if any(d["sentence"] == s for d, _ in figs):
                        sentences[p][k] = None

        for r in refs:
            if r["binding"]["resolved_type"] == "attachment":
                attach(r)
        # Stay inside the actual turns cited. Preserve the prompt, responses, and preceding
        # teaching/answer exposure for each learner response. Never span unrelated turns by min/max.
        direct = {
            (r["binding"]["package_id"], r["value"]["sequence"] - 1)
            for r in refs
            if r["binding"]["resolved_type"] == "conversation_message"
        }
        indices = set(direct)
        for p, i in direct:
            conv = self.conversations[p]
            turn = conv[i].get("metadata", {}).get("turn_id")
            if turn:
                indices.update(
                    (p, j) for j, m in enumerate(conv) if m.get("metadata", {}).get("turn_id") == turn
                )
            if conv[i]["role"] == "user" and i and conv[i - 1]["role"] == "assistant":
                indices.add((p, i - 1))
                prev = conv[i - 1].get("metadata", {}).get("turn_id")
                if prev:
                    indices.update(
                        (p, j) for j in range(i) if conv[j].get("metadata", {}).get("turn_id") == prev
                    )
        seen = {(r["binding"]["package_id"], r["binding"]["pointer"]) for r in refs}

        def add_ref(r):
            pair = (r["binding"]["package_id"], r["binding"]["pointer"])
            if pair not in seen:
                refs.append(r)
                seen.add(pair)

        for p, i in sorted(indices - direct):
            add_ref({**message_ref(self.packages[p], i, self.conversations[p][i]), "origin": "turn_context"})
        # A visual-only reply can be an inline figure or a native article link.
        # Restrict all figure evidence (including explicitly typed refs) to the
        # cited delivery turns and the versions actually attached to them.
        offers_by_member = {}
        allowed = set()
        cited_packages = {p for p, _ in direct}
        for p, i in sorted(indices):
            ms = self.conversations[p][i]
            if ms["role"] != "assistant" or not ms.get("attachment_refs"):
                continue
            linked = ASSET_LINK.search(ms["content"]) or re.search(r"https?://127\.0\.0\.1[:/]", ms["content"])
            targets = {self.units[p][k] for k in sentences[p]}
            members = []
            for aid in ms["attachment_refs"]:
                j = next((j for j, a in enumerate(self.assets[p]) if a["attachment_id"] == aid), None)
                if j is None:
                    continue
                ptr = f"manifest.json#/attachments/{j}"
                a = self.assets[p][j]
                if (p, ptr) in att_data:
                    members.append((ptr, a["sha256"], att_data[p, ptr][0]))
                    continue
                if (p, ptr) in seen or not linked:
                    continue
                if a.get("mime_type") != "text/html":
                    continue
                path = checked_asset(self.packages[p], a)
                try:
                    figs, card = _parse_asset(path, a["sha256"])
                except (ValueError, TypeError, AttributeError, RecursionError):
                    continue
                if not any(d["sentence"] in targets for d, _ in figs):
                    continue
                binding = {
                    "package_id": p,
                    "package_sha256": self.packages[p]["package_sha256"],
                    "pointer": ptr,
                    "kind": a["role"],
                    "resolved_type": "attachment",
                    "resolved_role": a["role"],
                    "resolved_node_sha256": object_sha256(a),
                }
                add_ref({"binding": binding, "value": a, "origin": "offered_figure"})
                att_data[(p, ptr)] = (figs, card)
                members.append((ptr, a["sha256"], figs))
            for ptr, diagram, _ in _offered_figures(ms, members, errors):
                allowed.add((p, ptr, object_sha256(diagram)))
                offers_by_member.setdefault((p, ptr), set()).add(ms["sequence"])
        # Include verified neighboring article context for pronouns and back-references.
        for p in pids:
            if not sentences[p]:
                continue
            source = self.identities[p]["source_sentence"]
            ptr = "source.json#/identity/source_sentence"
            add_ref(
                {
                    "binding": {
                        "package_id": p,
                        "package_sha256": self.packages[p]["package_sha256"],
                        "pointer": ptr,
                        "kind": "source_text",
                        "resolved_type": "source_scalar",
                        "resolved_role": "source_text",
                        "resolved_node_sha256": object_sha256(source),
                    },
                    "value": source,
                    "origin": "frozen_unit_context",
                }
            )
        excerpts = []
        sources = []
        originals = set()
        for r in refs:
            b = r["binding"]
            p = b["package_id"]
            ptr = b["pointer"]
            v = r["value"]
            entry = {"binding": b, "origin": r.get("origin", "typed_evidence_ref")}
            pieces = []
            ranges = []
            why = "outside_unit_context"
            if b["resolved_type"] == "attachment":
                figs, card = att_data.get((p, ptr), ([], []))
                tar = {self.units[p][k] for k in sentences[p]}
                chosen = [pair for pair in figs if pair[0]["sentence"] in tar]
                if not chosen and figs and tar:
                    errors.add("html_sentence_outside_selected_unit")
                elif not chosen and figs:
                    if entry["origin"] == "typed_evidence_ref":
                        known = set(self.units[p].values())
                        chosen = [pair for pair in figs if pair[0]["sentence"] in known]
                        if len(chosen) != len(figs):
                            errors.add("html_sentence_outside_frozen_article")
                if chosen and p in cited_packages:
                    chosen = [pair for pair in chosen if (p, ptr, object_sha256(pair[0])) in allowed]
                    if not chosen and entry["origin"] == "typed_evidence_ref":
                        errors.add("reading_figure_outside_cited_delivery")
                for diagram, fields in chosen:
                    group = _fig_rows(diagram, fields, terms)
                    if group:
                        pieces.append(group)
                        originals.add(normalize_sentence(diagram["sentence"]))
                if card:
                    pieces.append(card)
                length = v["bytes"]
                why = "outside_selected_html_fields"
                entry.update(member_sha256=v["sha256"], member=v["path"], fields=[])
                offers = [
                    {
                        "sequence": msg["sequence"],
                        "created_at": msg.get("created_at"),
                        "turn_id": msg.get("metadata", {}).get("turn_id"),
                    }
                    for msg in self.conversations[p]
                    if msg["role"] == "assistant" and v["attachment_id"] in msg.get("attachment_refs", [])
                    and (not figs or p not in cited_packages
                         or msg["sequence"] in offers_by_member.get((p, ptr), ()))
                ]
                entry["offered_at"] = offers
                for group in pieces:
                    if any(SECRET.search(f[1]) for f in group):
                        errors.add("restricted_text")
                        continue
                    fieldmap = {f[0]: f[1] for f in group}
                    entry["fields"].extend(f[0] for f in group)
                    ranges.extend((f[2], f[3]) for f in group)
                    excerpts.append(
                        dict(
                            package_id=p,
                            pointer=ptr,
                            role="assistant_display" if offers else "attachment_reference",
                            source_sha256=v["sha256"],
                            offered_at=offers,
                            sequence=offers[0]["sequence"] if offers else None,
                            text="\n".join(k.split("#")[-1] + " = " + value for k, value in fieldmap.items()),
                        )
                    )
            else:
                is_msg = b["resolved_type"] == "conversation_message"
                text = v.get("content", "") if is_msg else str(v)
                length = len(text.encode())
                intervals = []
                if is_msg:
                    entry.update(
                        sequence=v["sequence"],
                        created_at=v.get("created_at"),
                        turn_id=v.get("metadata", {}).get("turn_id"),
                    )
                    if text.lstrip().startswith(("<environment_context>", "# AGENTS.md instructions")):
                        if entry["origin"] == "typed_evidence_ref":
                            errors.add("non_learning_message_bound")
                        why = "conversation_configuration"
                    else:
                        keys = list(sentences[p])
                        q = uid or (keys[0] if len(keys) == 1 else "")
                        questions = list(
                            dict.fromkeys(k.split("-")[0] for k in self.units[p] if k.startswith("Q"))
                        )
                        # Question headings inside a captured app window are not learner turns.
                        start = learner_request_start(text) if v.get("role") == "user" else 0
                        intervals = [(a + start, z + start) for a, z in
                                     _chapter(text[start:], q, questions, inline=bool(self.turn_contract))]
                        for mark in ASSET_LINK.finditer(text):
                            intervals = [
                                sub
                                for a, z in intervals
                                for sub in ((a, min(z, mark.start())), (max(a, mark.end()), z))
                                if sub[1] > sub[0]
                            ]
                elif ptr == "source.json#/identity/source_sentence" and sentences[p]:
                    catalog = self.units[p]
                    ordered = list(catalog)
                    for k in sentences[p]:
                        previous = ordered[ordered.index(k) - 1] if ordered.index(k) else None
                        more = [k]
                        if previous and k.startswith("S") and previous.startswith("S"):
                            more.insert(0, previous)
                        if "-" in k:
                            more.insert(0, k.split("-")[0] + "-STEM")
                        for name in more:
                            val = catalog.get(name, "")
                            pos = text.find(val)
                            if val and pos >= 0:
                                intervals.append((pos, pos + len(val)))
                                originals.add(normalize_sentence(val))
                else:
                    intervals = [(0, len(text))]
                for a, z in sorted(set(intervals)):
                    for l, h in _split(text, a, z, limit):
                        s = text[l:h]
                        if not s.strip():
                            continue
                        if len(s.encode()) > limit:
                            errors.add("unsplittable_required_sentence")
                            continue
                        if SECRET.search(s):
                            errors.add("restricted_text")
                            continue
                        span = [len(text[:l].encode()), len(text[:h].encode())]
                        ranges.append(tuple(span))
                        excerpts.append(
                            dict(
                                package_id=p,
                                pointer=ptr,
                                role=b["resolved_role"],
                                sequence=entry.get("sequence"),
                                created_at=entry.get("created_at"),
                                source_sha256=b["resolved_node_sha256"],
                                utf8_range=span,
                                text=s,
                            )
                        )
            merged = []
            for lo, hi in sorted(set(ranges)):
                if merged and lo <= merged[-1][1]:
                    merged[-1][1] = max(hi, merged[-1][1])
                else:
                    merged.append([lo, hi])
            entry.update(length_bytes=length, read_utf8_ranges=merged, unread=_unread(length, merged, why))
            sources.append(entry)
        excerpts.sort(key=lambda e: (pids.index(e["package_id"]), e.get("sequence") or 0, e["pointer"]))

        # Validate selected learner words and mandatory authored-source quotes against what was actually transmitted.
        def delivered(q, role=None):
            return any(
                (not role or e["role"] == role) and q.casefold() in e["text"].casefold() for e in excerpts
            )

        if event.get("user_response") and not delivered(event["user_response"], "user"):
            joined = {}
            for e in excerpts:
                if e["role"] == "user":
                    joined.setdefault((e["package_id"], e["pointer"]), []).append(e["text"])
            if not any(
                normalize_sentence(event["user_response"]) in normalize_sentence("".join(t))
                for t in joined.values()
            ):
                errors.add("learner_response_not_delivered")
        for q in (row.get("source_sentence"), action.get("updates", {}).get("meaning")):
            if q and not delivered(q):
                errors.add("required_action_quote_not_delivered")
        if not excerpts:
            errors.add("unresolved_without_text")
        unread = []
        for p in pids:
            selected = {i for pp, i in indices if pp == p}
            excluded = [i for i in range(len(self.conversations[p])) if i not in selected]
            for i in excluded:
                if unread and unread[-1]["package_id"] == p and unread[-1]["index_range"][1] == i:
                    unread[-1]["index_range"][1] = i + 1
                else:
                    unread.append(
                        dict(
                            package_id=p,
                            pointer="conversation.json#/messages",
                            index_range=[i, i + 1],
                            reason="outside_selected_turns",
                        )
                    )
        return excerpts, sources, sorted(errors), unread, originals, sentences
