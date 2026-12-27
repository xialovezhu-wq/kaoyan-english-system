"""Hash-addressed writing editions. The 26 corpus retains its own validation contract."""
from __future__ import annotations

import json
from io import BytesIO
import re
from pathlib import Path

from .errors import ValidationError
from .util import atomic_write_json, bytes_sha256, exclusive_lock, file_sha256, load_json

COURSE = Path("learning/writing-course-2027")
LEGACY_FAMILY = {
    "large_essay_template_candidates": ["WRITING-SRC-BIG-TEMPLATE"],
    "practical_writing_template_candidates": ["WRITING-SRC-SMALL-TEMPLATE"],
    "topic_vocabulary_candidates": ["WRITING-SRC-TOPIC-VOCAB"],
    "prompt_collection_image_heavy": ["WRITING-SRC-HISTORICAL-BIG-PROMPTS", "WRITING-SRC-HISTORICAL-SMALL-PROMPTS"],
}
EDITION = "english-writing-preprocessed-20261120"

def require(ok, message):
    if not ok:
        raise ValidationError(message)

def edition_path(repo, edition):
    require(isinstance(edition, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", edition), "invalid edition")
    return repo / COURSE / "editions" / (edition + ".json")

def inside(root, relative):
    require(isinstance(relative, (str, Path)) and bool(str(relative).strip()), "missing material locator")
    path = (root / relative).resolve()
    require(path.is_relative_to(root) and path.is_file(), "missing or escaped material file")
    return path

def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

def _prompt_asset(bundle, entry, names):
    fields = [name for name in names if name + "_path" in entry]
    require(len(fields) == 1, "missing or ambiguous prompt artifact")
    stem = fields[0]
    path = inside(bundle, entry[stem + "_path"])
    require(path.is_relative_to(bundle / "prompts") and path.stat().st_size > 0,
            "prompt artifact must be nonempty and in this bundle's prompts directory")
    raw = path.read_bytes()
    digest = bytes_sha256(raw)
    require(digest == entry.get(stem + "_sha256"), "prompt artifact hash mismatch")
    return dict(path=str(path.relative_to(bundle)), sha256=digest), raw


def _check_image(raw):
    header = raw[:12]
    require(len(raw) > 24 and (header.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"))
            or header.startswith(b"RIFF") and header[8:] == b"WEBP"), "invalid prompt image")
    try:
        from PIL import Image
    except ImportError:
        return  # The public standard-library environment still checks the envelope and content hash.
    try:
        with Image.open(BytesIO(raw)) as image:
            image.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValidationError("unreadable prompt image") from exc


def _prompt_index(bundle, manifest, pages, sources):
    index = bundle / "indexes/prompts.jsonl"
    required = {sid for sid, s in sources.items() if s["role"] == "prompt_collection_image_heavy"}
    count = manifest.get("prompt_count", manifest.get("total_prompts"))
    if not index.exists() and not required and not count:
        return {}
    rows = lines(inside(bundle, "indexes/prompts.jsonl"))
    require(count is None or type(count) is int and count == len(rows), "prompt count differs from manifest")
    checked = _checked_prompts(bundle, manifest, pages, sources, rows)
    require(required <= {row["source_id"] for row in checked.values()}, "prompt collection is missing from index")
    return checked


def _checked_prompts(bundle, manifest, pages, sources, rows):
    """Only dereference assets from the supplied prompt rows, reading each page image once."""
    locators = {(p["source_id"], p["pdf_page"]):p for p in pages}
    checked, used, images = {}, set(), set()
    for entry in rows:
        ident = entry.get("prompt_id", entry.get("id"))
        sid, page = entry.get("source_id"), entry.get("pdf_page")
        require(isinstance(ident, str) and ident.strip() and ident not in checked, "invalid or duplicate prompt ID")
        require(entry.get("bundle_id", manifest["bundle_id"]) == manifest["bundle_id"]
                and sid in sources and type(page) is int and (sid, page) in locators
                and entry.get("source_sha256") == sources[sid]["sha256"], "prompt belongs to another page or edition")
        locator = locators[sid, page]
        if "prompt_ids" in locator:
            require(ident in locator["prompt_ids"], "prompt is not listed for this physical page")
        image = inside(bundle, locator.get("page_image_path"))
        digest = locator.get("page_image_sha256")
        require(entry.get("page_image_path", locator["page_image_path"]) == locator["page_image_path"]
                and entry.get("page_image_sha256", digest) == digest, "prompt page identity mismatch")
        if (image, digest) not in images:
            raw = image.read_bytes()
            require(bytes_sha256(raw) == digest, "prompt original differs from the indexed physical page")
            _check_image(raw)
            images.add((image, digest))
        crop, crop_bytes = _prompt_asset(bundle, entry, ("crop", "crop_image", "prompt_crop", "prompt_image"))
        prompt, prompt_bytes = _prompt_asset(bundle, entry, ("prompt", "prompt_markdown", "prompt_text"))
        _check_image(crop_bytes)
        require(crop["path"] != prompt["path"] and image != bundle / crop["path"]
                and (prompt["path"],crop["path"]) not in used, "missing or reused prompt crop and text pair")
        used.add((prompt["path"], crop["path"]))
        text = prompt_bytes.decode("utf-8")
        require(text.strip() and ("prompt_text" not in entry or
                isinstance(entry["prompt_text"], str) and entry["prompt_text"].strip() and entry["prompt_text"] in text),
                "blank or mismatched prompt text")
        checked[ident] = dict(source_id=sid, pdf_page=page, page_image_sha256=digest,
                              page_image_path=locator["page_image_path"], crop=crop, prompt=prompt)
    return checked


def import_bundle(repo, bundle, verify_only=False):
    bundle = bundle.resolve(strict=True)
    manifest = load_json(bundle / "source_manifest.json")
    edition = manifest["bundle_id"]
    target = edition_path(repo, edition)
    if verify_only:
        return _verify_registered(target, bundle, manifest)
    old = load_json(repo / "raw/writing_reference/manifest.json")["sources"]
    previous = load_json(repo / COURSE / "sources.json")["sources"]
    legacy = {row["source_id"]: row for row in old}
    exact = {}
    for rows, key, pathkey in [(old, "source_id", "external_source_path"), (previous, "id", "path")]:
        for row in rows:
            original = Path(row[pathkey])
            if original.is_file() and file_sha256(original) == row["sha256"]:
                exact.setdefault(row["sha256"], []).append(row[key])
    for catalog in sorted(target.parent.glob("*.json")):
        if catalog==target:continue
        earlier=load_json(catalog)
        for sid,r in earlier["sources"].items():
            exact.setdefault(r["sha256"],[]).append(earlier["edition"]+"/"+sid)
    pages = lines(bundle / "indexes/pages.jsonl")
    issues = lines(bundle / "quality/known_errata.jsonl")
    checked = {}
    for source in manifest["sources"]:
        sid, sha = source["source_id"], source["sha256"]
        pdf = inside(bundle, source["original_pdf_path"])
        require(sid not in checked and file_sha256(pdf) == sha, "source identity mismatch")
        locators = [p for p in pages if p["source_id"] == sid]
        require(sorted(p["pdf_page"] for p in locators) == list(range(1, source["pages"] + 1)), "incomplete page coverage")
        require(all(p["source_sha256"] == sha and inside(bundle, p["page_markdown_path"]) for p in locators), "wrong page edition")
        family = [dict(source_id=i, sha256=legacy[i]["sha256"]) for i in LEGACY_FAMILY.get(source["role"], []) if i in legacy]
        checked[sid] = {
            "content_id": "sha256:" + sha, "sha256": sha, "aliases": exact.get(sha, []),
            "filename": source["uploaded_filename"], "pages": source["pages"], "role": source["role"],
            "edition_label": source["material_edition_label"], "version_label": source["version_label"],
            "related_older_editions": family, "original": source["original_pdf_path"],
            "page_index": {str(p["pdf_page"]): p["page_markdown_path"] for p in locators},
            "issues": [i for i in issues if i["source_id"] == sid],
        }
    require(len(checked) == manifest["source_count"] and len(pages) == manifest["total_pdf_pages"], "manifest count mismatch")
    for issue in issues:
        row = checked.get(issue["source_id"])
        require(row and issue.get("source_sha256", row["sha256"]) == row["sha256"]
                and all(type(n) is int and str(n) in row["page_index"]
                        for n in [*issue["affected_pages"], *issue["evidence_pages"]]),
                "erratum refers to a different edition or physical page")
    prompts = _prompt_index(bundle, manifest, pages, checked)
    catalog = dict(schema="english_writing_reference_edition_v1", edition=edition, bundle=str(bundle),
                   source_manifest_sha256=file_sha256(bundle / "source_manifest.json"), sources=checked,
                   missing_materials=manifest["missing_materials"], learner_evidence=False)
    if prompts:
        catalog.update(prompts=prompts, prompts_index_sha256=file_sha256(bundle / "indexes/prompts.jsonl"))
    registered_prompts = bool(prompts)
    with exclusive_lock(target.with_suffix(".lock")):
        if target.exists():
            prior=load_json(target)
            registered_prompts = bool(prior.get("prompts"))
            for sid,row in checked.items():
                if sid in prior["sources"]:
                    row["aliases"]=prior["sources"][sid]["aliases"]
            # Existing v1 registrations predate prompt fingerprints. Check the supplied edition without
            # claiming a historical comparison or changing the registered catalog during verification.
            comparison = catalog if "prompts" in prior else {
                k:v for k,v in catalog.items() if k not in {"prompts", "prompts_index_sha256"}}
            require(prior == comparison, "edition already registered with different identity or location")
            status = "verified_existing"
        else:
            require(not verify_only, "edition has not been registered")
            atomic_write_json(target, catalog)
            status = "registered"
    return dict(status=status, edition=edition, sources=len(checked), pages=len(pages), prompts=len(prompts),
                prompt_index_registered=registered_prompts,
                matched_content={k:r["aliases"] for k,r in checked.items() if r["aliases"]},
                formal_write_count=0)


def locate(repo, edition, source, page):
    catalog = load_json(edition_path(repo, edition))
    row = catalog["sources"][source]
    require(type(page) is int and str(page) in row["page_index"], "unknown physical page")
    return dict(edition=edition, source_id=source, sha256=row["sha256"], pdf_page=page,
                role=row["role"], filename=row["filename"],
                reference=str(Path(catalog["bundle"]) / row["page_index"][str(page)]),
                issues=[i["id"] for i in row["issues"] if page in i["affected_pages"] or page in i["evidence_pages"]])


def _verify_registered(target, bundle, manifest):
    """Check only this registered edition. No alias scan, locks or catalog updates."""
    require(target.is_file(), "edition has not been registered")
    saved = load_json(target)
    require(saved.get("schema") == "english_writing_reference_edition_v1"
            and saved["edition"] == manifest["bundle_id"] and saved["bundle"] == str(bundle)
            and saved["source_manifest_sha256"] == file_sha256(inside(bundle, "source_manifest.json")),
            "course edition or source manifest changed")
    pages = lines(inside(bundle, "indexes/pages.jsonl"))
    issues = lines(inside(bundle, "quality/known_errata.jsonl"))
    sources = saved["sources"]
    require(len(pages) == manifest["total_pdf_pages"]
            and len(sources) == len(manifest["sources"]) == manifest["source_count"]
            and set(sources) == {s["source_id"] for s in manifest["sources"]},
            "registered issue or page count changed")
    for source in manifest["sources"]:
        sid = source["source_id"]
        row = sources[sid]
        require(row["original"] == source["original_pdf_path"] and row["role"] == source["role"]
                and row["sha256"] == source["sha256"] == file_sha256(inside(bundle, row["original"]))
                and row["pages"] == source["pages"] and row["filename"] == source["uploaded_filename"],
                "registered original differs from course source")
        locators = [p for p in pages if p["source_id"] == sid]
        require(all(type(p["pdf_page"]) is int for p in locators)
                and sorted(p["pdf_page"] for p in locators) == list(range(1, source["pages"] + 1))
                and {str(p["pdf_page"]):p["page_markdown_path"] for p in locators} == row["page_index"],
                "registered physical pages changed")
        for page in locators:
            path = inside(bundle, page["page_markdown_path"])
            require(page["source_sha256"] == row["sha256"] and path.stat().st_size > 0
                    and ("page_markdown_sha256" not in page or file_sha256(path) == page["page_markdown_sha256"]),
                    "course page changed")
        require(row["issues"] == [i for i in issues if i["source_id"] == sid],
                "registered errata changed")
    for issue in issues:
        row = sources.get(issue["source_id"])
        require(row and issue.get("source_sha256", row["sha256"]) == row["sha256"]
                and all(type(n) is int and str(n) in row["page_index"]
                        for n in [*issue["affected_pages"], *issue["evidence_pages"]]),
                "erratum refers to a different edition or physical page")
    try:
        prompts = _prompt_index(bundle, manifest, pages, sources)
    except (OSError, TypeError, KeyError, ValueError) as exc:
        raise ValidationError("missing or unreadable course prompt") from exc
    registered = "prompts" in saved or "prompts_index_sha256" in saved
    if registered:
        require(saved.get("prompts") == prompts
                and saved.get("prompts_index_sha256") == file_sha256(inside(bundle, "indexes/prompts.jsonl")),
                "registered prompt index changed")
    require(load_json(target) == saved, "registration changed during verification")
    return dict(status="verified_existing", edition=saved["edition"], sources=len(sources), pages=len(pages),
                prompts=len(prompts), prompt_index_registered=registered,
                matched_content={k:r["aliases"] for k,r in sources.items() if r["aliases"]},
                formal_write_count=0)


def _page_correction(issue, row, page):
    changes = issue.get("correction") or issue.get("corrected_text") or issue.get("actual_correction")
    basis = issue.get("basis") or issue.get("evidence") or issue.get("reason")
    evidence = issue.get("evidence_pages", [])
    require(all(type(p) is int and str(p) in row["page_index"] for p in evidence),
            "erratum refers to an unknown evidence page")
    return dict(id=issue["id"], pdf_page=page, source_sha256=row["sha256"], correction=changes,
                basis=basis, evidence_pages=evidence, status="documented" if changes and (basis or evidence) else "incomplete")


def _page_prompts(bundle, manifest, catalog, locator, source, page):
    """Compare only the selected page to the registered index, when there is one."""
    row = catalog["sources"][source]
    registered = "prompts" in catalog or "prompts_index_sha256" in catalog
    refs = {k:v for k,v in catalog.get("prompts", {}).items()
            if v["source_id"] == source and v["pdf_page"] == page}
    if not refs and not locator.get("prompt_ids") and row["role"] != "prompt_collection_image_heavy":
        return registered, {}
    raw = inside(bundle, "indexes/prompts.jsonl").read_bytes()
    if registered:
        require(catalog.get("prompts_index_sha256") == bytes_sha256(raw), "registered prompt index changed")
    entries = (json.loads(line) for line in raw.splitlines() if line.strip())
    selected = [e for e in entries if e.get("source_id") == source and e.get("pdf_page") == page]
    checked = _checked_prompts(bundle, manifest, [locator], {source:row}, selected)
    if "prompt_ids" in locator:
        require(set(locator["prompt_ids"]) == set(checked), "requested page is missing a prompt")
    if registered:
        require(checked == refs, "registered prompts differ from the selected page")
    return registered, refs


def verified_page(repo, edition, source, page):
    """Verify a single physical page, keeping the explicit edition audit separate."""
    target = edition_path(repo, edition)
    catalog = load_json(target)
    require(catalog.get("schema") == "english_writing_reference_edition_v1"
            and catalog.get("edition") == edition and source in catalog["sources"], "course edition mismatch")
    row = catalog["sources"][source]
    require(type(page) is int and str(page) in row["page_index"], "unknown physical page")
    bundle = Path(catalog["bundle"]).resolve(strict=True)
    raw = inside(bundle, "source_manifest.json").read_bytes()
    require(bytes_sha256(raw) == catalog["source_manifest_sha256"], "course manifest changed")
    manifest = json.loads(raw)
    originals = [r for r in manifest["sources"] if r["source_id"] == source]
    require(manifest["bundle_id"] == edition and len(originals) == 1, "missing or ambiguous course source")
    original = originals[0]
    require(row["original"] == original["original_pdf_path"] and row["role"] == original["role"]
            and row["filename"] == original["uploaded_filename"] and row["pages"] == original["pages"]
            and 1 <= page <= original["pages"]
            and row["sha256"] == original["sha256"] == file_sha256(inside(bundle, row["original"])),
            "registered original differs from course source")
    matches = [p for p in lines(inside(bundle, "indexes/pages.jsonl"))
               if p.get("source_id") == source and p.get("pdf_page") == page]
    require(len(matches) == 1 and type(matches[0]["pdf_page"]) is int, "ambiguous physical page")
    locator = matches[0]
    require(locator["source_sha256"] == row["sha256"]
            and locator["page_markdown_path"] == row["page_index"][str(page)], "registered page changed")
    path = inside(bundle, locator["page_markdown_path"])
    content = path.read_bytes()
    require(content.strip() and ("page_markdown_sha256" not in locator
            or locator["page_markdown_sha256"] == bytes_sha256(content)), "missing or changed course page")

    def relevant(issue):
        return issue["source_id"] == source and (page in issue["affected_pages"] or page in issue["evidence_pages"])

    issues = [i for i in lines(inside(bundle, "quality/known_errata.jsonl")) if relevant(i)]
    require(issues == [i for i in row["issues"] if relevant(i)], "registered page errata changed")
    for issue in issues:
        require(issue.get("source_sha256", row["sha256"]) == row["sha256"]
                and all(type(n) is int and str(n) in row["page_index"]
                        for n in [*issue["affected_pages"], *issue["evidence_pages"]]),
                "erratum refers to a different edition or physical page")
    try:
        registered, refs = _page_prompts(bundle, manifest, catalog, locator, source, page)
    except (OSError, TypeError, KeyError, ValueError) as exc:
        raise ValidationError("missing or unreadable course prompt") from exc
    require(load_json(target) == catalog, "course registration changed during page lookup")
    result = dict(edition=edition, source_id=source, sha256=row["sha256"], pdf_page=page,
                  role=row["role"], filename=row["filename"], reference=str(path), issues=[i["id"] for i in issues],
                  prompt_index_registered=registered, formal_write_count=0)
    affected = [i for i in issues if page in i["affected_pages"]]
    if affected:
        result["corrections"] = [_page_correction(i, row, page) for i in affected]
    if refs:
        result["prompt_refs"] = refs
    return result
