"""Bind a local article vocabulary export to its complete evidence and trusted formal closures."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .cold_storage import cold_artifacts, cold_directory, guard_write
from .archive import VolumeContract, resolve_archived_package_from_pointer
from .article_completion import article_pointer, article_pointers, completion_matches
from .backlog import (_local_package_record, _open_transactions_by_package,
                      _trusted_consumed_pointer)
from .constants import MASTERED_HEADER, MASTER_HEADER
from .errors import IdempotencyConflict, SourceHashMismatch, ValidationError
from .formal import read_csv
from .learning_state import formal_versions
from .packages import complete_article_packages, validate_conversation_package, validate_evidence_refs
from .review_status import (effective_mastered_ids, effective_mastered_norms,
                            effective_review_status, load_review_status_ledger)
from .sources import (package_article_binding as _source_binding, package_article_ids,
                      package_belongs_to_article, validate_binding)
from .util import (canonical_bytes, atomic_write_json, file_sha256, learner_message_spans,
                   load_json, normalize_item, object_sha256, sentence_sha256, text_sha256)
from .vocab_choices import Observation, Reference, Submission, SupportCitation, rank


SCHEMA = "english_vocab_formal_handoff_v2"
LEGACY_SCHEMA = "english_vocab_formal_handoff_v1"
TASK_ENTRY = {
    "task_kind": "current_session_vocab_export",
    "model": "current_session_model",
    "provider_override": False,
    "validator": ["scripts/english_vocab_handoff.py", "--rank-handoff", "HANDOFF", "--submission", "SUBMISSION"],
}


def _closed_source(repo: Path, state: Path, source_id: str, archive_contract: VolumeContract | None,
                   *, expected_source_hash: str | None = None):
    binding = _source_binding(repo, source_id)
    # An article change can also invalidate display-asset closure. Report the source drift first.
    if expected_source_hash is not None and binding["source_hash"] != expected_source_hash:
        raise SourceHashMismatch("English source changed after the vocabulary handoff")
    names = package_article_ids(binding)
    rows: list[dict[str, Any]] = []
    roots: dict[str, Path] = {}
    open_transactions = _open_transactions_by_package(state)
    for root in sorted((state / "packages").glob("*/*")):
        if not root.is_dir():
            continue
        manifest = validate_conversation_package(root)
        if not package_belongs_to_article(manifest["source_identity"], binding):
            continue
        record = _local_package_record(state, root, open_transactions)
        rows.append({"package_id": manifest["package_id"],
                     "package_sha256": manifest["package_canonical_sha256"],
                     "study_date": manifest["study_date"],
                     "review_route": manifest.get("source_identity", {}).get("review_route") or "legacy_unspecified",
                     "closure_status": record["status"], "closure_reason": record["reason"],
                     "pending_component": record.get("pending_component"),
                     "evidence_location": "local"})
        roots[manifest["package_id"]] = root
    for pointer_path in article_pointers(state):
        package_id = pointer_path.stem
        if package_id in roots:
            continue
        pointer = article_pointer(state, repo, pointer_path, names)
        if pointer is None:
            continue
        digest = str(pointer.get("package_sha256", ""))
        consumed = _trusted_consumed_pointer(state, pointer_path.parent.name, package_id, digest)
        if consumed is None:
            rows.append({"package_id": package_id, "package_sha256": digest,
                         "study_date": pointer_path.parent.name, "review_route": "unknown_archived",
                         "closure_status": "archive_incomplete",
                         "closure_reason": "trusted archive/formal/support closure did not revalidate",
                         "pending_component": "trusted_archive_closure",
                         "evidence_location": "archive_pointer"})
            continue
        from .archive import verify_volume_contract
        volume = verify_volume_contract(archive_contract or VolumeContract())
        root = resolve_archived_package_from_pointer(
            state, repo, study_date=pointer_path.parent.name, package_id=package_id,
            expected_package_sha256=digest,
        )
        root.relative_to(volume["subject_root"])
        manifest = validate_conversation_package(root)
        if (not package_belongs_to_article(manifest["source_identity"], binding)
                or manifest["package_canonical_sha256"] != digest):
            raise ValidationError("archived vocab handoff package differs from its source binding")
        rows.append({"package_id": package_id, "package_sha256": digest,
                     "study_date": manifest["study_date"],
                     "review_route": manifest.get("source_identity", {}).get("review_route") or "legacy_unspecified",
                     "closure_status": "already_consumed", "closure_reason": "trusted_archive_cleanup",
                     "pending_component": None,
                     "evidence_location": "verified_archive"})
        roots[package_id] = root
    rows.sort(key=lambda row: (row["study_date"], row["package_id"]))
    if not rows:
        raise ValidationError("VOCAB_HANDOFF_PENDING: no exact conversation packages for this source")
    incomplete = [row for row in rows if row["closure_status"] != "already_consumed"]
    if incomplete:
        detail = ", ".join(
            f"{row['package_id']}:{row['closure_status']}"
            + (f"/{row['pending_component']}" if row.get("pending_component") else "")
            for row in incomplete
        )
        raise ValidationError(f"VOCAB_HANDOFF_PENDING: formal/support/archive closure incomplete: {detail}")
    return binding, rows, roots


def _formal_context(repo: Path) -> dict[str, Any]:
    versions = formal_versions(repo)
    bank = read_csv(repo / "bank/master_bank.csv", MASTER_HEADER)
    mastered = read_csv(repo / "bank/mastered_items.csv", MASTERED_HEADER)
    review_path = repo / "bank/review_exclusion_ledger.jsonl"
    reviews = load_review_status_ledger(review_path)
    if formal_versions(repo) != versions:
        raise ValidationError("formal sources changed while building vocab handoff")
    mastered_norms = effective_mastered_norms(mastered, reviews)
    mastered_ids = effective_mastered_ids(mastered, reviews)
    current_review = effective_review_status(reviews)
    review_excluded = {
        item for item, row in current_review.items()
        if row["status"] in {"mastered_sentence_nonreport", "independent_correct_use"}
    }
    return {
        "formal_version": object_sha256(versions),
        "formal_source_hashes": versions,
        "master_bank_rows": bank,
        "current_mastered_items": sorted(mastered_norms),
        "current_mastered_ids": sorted(mastered_ids),
        "current_review_status": current_review,
        "current_output_exclusions": sorted(mastered_norms | review_excluded),
    }


def _completion_key(source_id: str, rows: list[dict]) -> str:
    pairs = [{k: row[k] for k in ("package_id", "package_sha256")} for row in rows]
    return "vocab-handoff:" + source_id + ":" + object_sha256(pairs)


def _handoff_id(core: dict) -> str:
    return "EN-VOCAB-HANDOFF-" + object_sha256(core)[:24].upper()


def _handoff_core(binding: dict, rows: list[dict], completion: dict, formal: dict) -> dict:
    return {
        "schema_version": SCHEMA, "source_id": binding["source_id"],
        "source_hash": binding["source_hash"], "source_article": binding["source_article"],
        "article_completion_receipt": {**completion, "status": "verified"},
        "packages": rows, "required_web_package_count": sum(r["review_route"] == "web" for r in rows),
        "required_package_count": len(rows),
        "legacy_evidence": [row for row in rows if row["review_route"] == "legacy_unspecified"],
        "formal_context": formal, "task_entry": TASK_ENTRY,
        "formal_write_count": 0, "background_processing": "none",
    }


@cold_artifacts("vocab-handoff")
def create_vocab_handoff(repo_root: Path, state_dir: Path, *, source_id: str,
                         output_dir: Path | None = None,
                         archive_contract: VolumeContract | None = None) -> dict[str, Any]:
    repo = repo_root.resolve(strict=True)
    state = state_dir.resolve()
    binding, rows, _ = _closed_source(repo, state, source_id, archive_contract)
    source_id = binding["source_id"]
    completion = complete_article_packages(
        state, source_id=source_id, idempotency_key=_completion_key(source_id, rows),
        repo_root=repo, archive_contract=archive_contract,
    )
    if not completion_matches(completion, rows, binding):
        raise ValidationError("article completion does not bind the exact gated package set")
    formal = _formal_context(repo)
    core = _handoff_core(binding, rows, completion, formal)
    handoff_id = _handoff_id(core)
    receipt = {**core, "handoff_id": handoff_id}
    legacy_target = state / "vocab-handoffs" / source_id / f"{handoff_id}.json"
    if output_dir is None and legacy_target.is_file():
        target = legacy_target
    else:
        destination = cold_directory(output_dir or state / "vocab-handoffs" / source_id / handoff_id,
                                     "vocab-handoffs", handoff_id, explicit=output_dir is not None)
        target = destination / f"{handoff_id}.json"
    if target.exists():
        if load_json(target) != receipt:
            raise IdempotencyConflict("vocab handoff receipt differs at its deterministic identity")
        status = "idempotent_noop"
    else:
        guard_write(target, canonical_bytes(receipt))
        atomic_write_json(target, receipt)
        status = "created"
    return {"status": status, "handoff_id": handoff_id, "handoff_path": str(target),
            "article_snapshot_path": completion["export_json"],
            "completion_receipt_path": str(
                state / "receipts" / "completion" / completion["study_date"]
                / f"{completion['receipt_id']}.json"
            ),
            "next_action": "continue_vocab_export_in_current_session",
            "required_package_count": len(rows),
            "package_count": len(rows), "required_web_package_count": core["required_web_package_count"],
            "formal_version": formal["formal_version"], "formal_write_count": 0}


def _frozen_documents(state: Path, receipt: dict, binding: dict, rows: list[dict], roots: dict) -> dict:
    """Verify the original completion without calling the snapshot writer or repairing its files."""
    day = rows[-1]["study_date"]
    digest = object_sha256({"source_id": receipt.get("source_id"),
                            "idempotency_key": _completion_key(binding["source_id"], rows),
                            "package_sha256s": [r["package_sha256"] for r in rows]})
    rid = f"EN-COMPLETE-{day.replace('-', '')}-{digest[:16].upper()}"
    path = state / "receipts/completion" / day / (rid + ".json")
    stored = load_json(path) if path.is_file() and not path.is_symlink() else None
    if (not completion_matches(stored, rows, binding) or stored.get("status") != "created"
            or stored.get("study_date") != day or stored.get("receipt_id") != rid
            or stored.get("completion_id") != rid
            or canonical_bytes({**stored, "status": "verified"}) != canonical_bytes(receipt)):
        raise ValidationError("vocabulary completion receipt changed")
    try:
        snapshot = load_json(Path(stored["export_json"]))
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise ValidationError("vocabulary completion snapshot unavailable") from exc
    docs = snapshot.get("package_documents")
    if (snapshot.get("schema_version") != "english_article_package_snapshot_v1"
            or snapshot.get("completion_id") != rid or snapshot.get("source_id") != stored["source_id"]
            or snapshot.get("study_date") != day or type(snapshot.get("package_count")) is not int
            or snapshot["package_count"] != len(rows) or snapshot.get("background_processing") != "none"
            or type(snapshot.get("formal_write_count")) is not int or snapshot["formal_write_count"] != 0
            or not isinstance(docs, list) or len(docs) != len(rows)):
        raise ValidationError("vocabulary completion snapshot changed")
    result = {}
    for row, doc in zip(rows, docs, strict=True):
        pid = row["package_id"]
        root = roots[pid]
        if (not isinstance(doc, dict) or doc.get("package_id") != pid or doc.get("path") != str(root)
                or doc.get("package_sha256") != row["package_sha256"]
                or any(doc.get(name + "_sha256") != file_sha256(root / (name + ".json"))
                       for name in ("manifest", "conversation", "source"))):
            raise ValidationError("vocabulary snapshot package changed")
        result[pid] = doc
    return result


def _episode_versions(state: Path, docs: dict) -> dict:
    """A recapture of the same learner message can replace its earlier copy. Another attempt cannot."""
    from .formal_review_evidence import frozen_messages
    from .memory_store import read_lifecycle
    from .personal_summary import observation_time
    from .sentence_evidence import withdrawn_packages

    lifecycle = read_lifecycle(state)
    if lifecycle.get("global_pending"):
        raise ValidationError("learner evidence is pending review")
    withdrawn = withdrawn_packages(lifecycle)
    versions, latest = {}, {}
    for pid, doc in docs.items():
        if pid in withdrawn:
            continue
        manifest = load_json(Path(doc["path"]) / "manifest.json")
        source = manifest["source_identity"]
        unit = source.get("sentence_id") or source.get("unit_id")
        if (not isinstance(unit, str) or source.get("question_id") or source.get("answer_exposure") != "answer_free"
                or source.get("source_kind") in ("question", "option", "explanation")):
            continue
        thread = manifest.get("thread_ref_sha256")
        captured = observation_time(manifest.get("created_at"))
        for index, message in enumerate(frozen_messages(doc)):
            if message.get("role") != "user":
                continue
            # Without an exact origin, neither the same sentence nor a matching quote identifies a turn.
            origin = (pid, index)
            mid = message.get("message_id")
            line = (message.get("metadata") or {}).get("rollout_line")
            if thread and isinstance(mid, str) and mid.strip():
                origin = (thread, unit, "id", mid)
            elif thread and type(line) is int and line > 0:
                origin = (thread, unit, "line", line)
            versions[pid, index] = (origin, captured)
            latest[origin] = max(latest.get(origin, captured), captured)
    return {key: (origin, stamp, latest[origin]) for key, (origin, stamp) in versions.items()}


def _current_message(versions: dict, obs: Observation) -> tuple[str, int]:
    key = (obs.package_id, obs.message)
    if key not in versions or versions[key][1] != versions[key][2]:
        raise ValidationError("cite the current frozen learner message for this episode")
    return key


def _support_provenance(state: Path, citation: SupportCitation, obs: Observation,
                        docs: dict, versions: dict, records: dict) -> dict:
    from .sentence_support import query_sentence_support

    if not isinstance(citation, dict) or citation.keys() != SupportCitation.__annotations__.keys():
        raise ValidationError("invalid sentence-support citation")
    ref = citation["evidence_ref"]
    fields = ("package_id", "package_sha256", "pointer", "kind")
    if (not isinstance(ref, dict) or not all(isinstance(ref.get(k), str) for k in fields)
            or ref["package_id"] not in docs):
        raise ValidationError("sentence-support evidence is outside this handoff")
    pid = ref["package_id"]
    doc = docs[pid]
    source = load_json(Path(doc["path"]) / "source.json")["identity"]
    if (source.get("sentence_id") != obs.unit or source.get("source_sentence") != obs.sentence
            or source.get("answer_exposure") != "answer_free" or source.get("question_id")):
        raise ValidationError("sentence-support evidence is for a different article sentence")
    sid = source["source_id"]
    if (sid, obs.unit) not in records:
        result = query_sentence_support(state, source_id=sid, sentence_id=obs.unit,
                                        source_hash=source["source_hash"], sentence_sha256_value=sentence_sha256(obs.sentence))
        if result.get("status") != "ready" or len(result["records"]) != 1:
            raise ValidationError("no current answer-free sentence support for this article sentence")
        records[sid, obs.unit] = result["records"][0]
    entry = records[sid, obs.unit]
    record = entry["record"]
    if (record.get("status") != "ready" or record.get("answer_safe") is not True
            or record.get("record_kind") != "sentence" or citation["support_key"] != record["support_key"]
            or not any(normalize_item(row["item"]) == normalize_item(obs.item) and ref in row["evidence_refs"]
                       for row in record["vocabulary_candidates"])):
        raise ValidationError("sentence-support evidence is not bound to this vocabulary candidate")
    resolved, = validate_evidence_refs([{k: ref[k] for k in fields}], [doc])
    if resolved["binding"] != ref:
        raise ValidationError("sentence-support evidence no longer resolves to its frozen node")

    key = _current_message(versions, obs)
    if ref["resolved_role"] == "user":
        original = (pid, int(ref["pointer"].rsplit("/", 1)[1]))
        if original != key and (original not in versions or versions[original][0] != versions[key][0]
                                or versions[original][1] >= versions[key][1]):
            raise ValidationError("older sentence support can only route to a newer copy of the same learner message")
    elif pid != obs.package_id or ref["kind"] not in {"source_text", "assistant_message"}:
        raise ValidationError("contextual support must accompany learner evidence in the same package")
    return {"support_key": record["support_key"], "record_sha256": entry["record_sha256"],
            "evidence_ref": resolved["binding"], "role": "verified" if pid == obs.package_id else "routing"}


def _separate_provenance(result: dict, provenance: dict) -> None:
    """Keep generated text and free-form reviewer fields separate from private evidence."""
    private = set()
    for audit in provenance.values():
        if "support_key" in audit:
            private.update((audit["support_key"], audit["record_sha256"], audit["evidence_ref"]["resolved_node_sha256"]))
        if "example" in audit:
            proof = audit["example"]
            private.update((proof["target_sha256"], proof["example_sha256"], proof["selector_evidence_sha256"],
                            proof["evidence_ref"]["resolved_node_sha256"]))
    # Match actual identifiers, including control characters in native support keys.
    encoded = [canonical_bytes(value)[1:-1] for value in private]

    def exposed(data):
        visible = canonical_bytes(data)
        return any(value in visible for value in encoded)

    for item in result["items"]:
        for row in item["occurrences"]:
            if "generated_example" in row and exposed(row["generated_example"]):
                name = row["id"]
                del row["generated_example"], provenance[name]["example"]
                if not provenance[name]:
                    del provenance[name]
                result["example_checks"][name] = {"status": "reference_gap", "errors": ["private_example_metadata"]}
    if exposed(result["items"]):
        raise ValidationError("keep internal provenance separate from learner-facing vocabulary")
    if provenance:
        result["internal_provenance"] = provenance


def rank_handoff(repo: Path, state: Path, handoff_path: Path, submission: Submission,
                 *, archive_contract: VolumeContract | None = None) -> dict:
    """Recheck a reviewer-supplied selection against the current source and closed packages."""
    from .archive import _protected_message_content, _protected_message_sequences
    from .formal_review_evidence import frozen_messages, message_ref
    from .memory_query import _state_identity
    from .reading_preparation import _article_record
    from .sentence_support import current_index_sha256

    saved = load_json(handoff_path)
    key = saved.pop("handoff_id", None)
    if (not isinstance(submission, dict) or submission.keys() != Submission.__annotations__.keys()
            or submission["handoff_id"] != key or key != _handoff_id(saved)
            or saved.get("schema_version") not in (SCHEMA, LEGACY_SCHEMA)
            or not isinstance(saved.get("source_id"), str)
            or not isinstance(saved.get("source_hash"), str)
            or not isinstance(saved.get("formal_context"), dict)
            or not isinstance(saved.get("article_completion_receipt"), dict)):
        raise ValidationError("invalid vocabulary handoff or submission")
    repo, state = repo.resolve(strict=True), state.resolve(strict=True)
    binding, rows, roots = _closed_source(repo, state, saved["source_id"], archive_contract,
                                         expected_source_hash=saved["source_hash"])
    current = _formal_context(repo)
    expected = _handoff_core(binding, rows, saved["article_completion_receipt"], current)
    if saved["schema_version"] == LEGACY_SCHEMA:
        # v1 prose is opaque historical data. It never supplies an executable entry or an exclusion.
        policy = saved["formal_context"].get("matching_policy")
        if not isinstance(policy, dict) or not isinstance(saved.get("task_entry"), dict):
            raise ValidationError("invalid legacy vocabulary handoff")
        expected.update(schema_version=LEGACY_SCHEMA, task_entry=saved["task_entry"],
                        formal_context={**current, "matching_policy": policy})
    if _handoff_id(expected) != key:
        raise ValidationError("vocabulary handoff changed")
    docs = _frozen_documents(state, saved["article_completion_receipt"], binding, rows, roots)
    sentences = {u["unit_id"]: u["text"] for u in _article_record(repo, binding)["units"] if u["kind"] == "article"}
    refs = submission["observations"]
    if not isinstance(refs, dict) or not refs:
        raise ValidationError("missing vocabulary observations")
    evidence, observations, provenance, records = {}, {}, {}, {}
    versions = None
    support_index = None
    for name, ref in refs.items():
        if (not isinstance(name, str) or not name.strip() or not isinstance(ref, dict)
                or not Reference.__required_keys__ <= ref.keys() <= Reference.__annotations__.keys()
                or not all(isinstance(ref[k], str) and ref[k].strip() for k in ("item", "package_id", "quote"))
                or ref["package_id"] not in docs):
            raise ValidationError("invalid vocabulary evidence reference")
        pid, index = ref["package_id"], ref["message"]
        if pid not in evidence:
            messages = frozen_messages(docs[pid])
            attachments = load_json(roots[pid] / "manifest.json").get("attachments", [])
            evidence[pid] = (load_json(roots[pid] / "source.json")["identity"], messages,
                             _protected_message_sequences(messages, attachments))
        source, messages, protected = evidence[pid]
        unit = source.get("sentence_id") or source.get("unit_id")
        sentence = sentences.get(unit) if isinstance(unit, str) else None
        if (not sentence or source.get("source_sentence") != sentence or source.get("question_id")
                or source.get("source_article") not in (None, binding["source_article"])
                or source.get("source_kind") in ("question", "option", "explanation")
                or source.get("answer_exposure") != "answer_free" or not package_belongs_to_article(source, binding)
                or type(index) is not int or not 0 <= index < len(messages)
                or messages[index]["sequence"] in protected or _protected_message_content(messages[index])
                or (messages[index].get("metadata") or {}).get("example_only") is True
                or (messages[index].get("metadata") or {}).get("learning_evidence") is False
                or not any(ref["quote"] in text for text in learner_message_spans(messages[index], sentence))):
            raise ValidationError("vocabulary evidence must match the learner and article sentence")
        obs = Observation(item=ref["item"], package_id=pid, message=index, quote=ref["quote"],
                          unit=unit, sentence=sentence, package_sha256=docs[pid]["package_sha256"])
        observations[name] = obs
        if "support" in ref:
            if versions is None:
                support_index = current_index_sha256(state)
                initial = _state_identity(state)
                versions = _episode_versions(state, docs)
            provenance[name] = _support_provenance(state, ref["support"], obs, docs, versions, records)
    result = rank(observations, submission["choices"], current)
    examples = {name: choice for name, choice in submission["choices"].items() if "example" in choice}
    if examples:
        from .candidates import check_handoff_example

        if versions is None:
            initial = _state_identity(state)
            versions = _episode_versions(state, docs)
        rows_by_id = {row["id"]: row for item in result["items"] for row in item["occurrences"]}
        checks = {}
        for name, choice in examples.items():
            obs = observations[name]
            pid, index = _current_message(versions, obs)
            checked = check_handoff_example(repo, state, docs[pid], obs, choice, source_article=binding["source_article"])
            checks[name] = {field: checked[field] for field in ("status", "errors", "degradation_path") if field in checked}
            if checked["status"] != "passed":
                continue
            card, proof = checked["card"], checked["provenance"]
            if (checked["errors"] or card["example"] != choice["example"]["example"]
                    or proof["example_sha256"] != text_sha256(card["example"])
                    or proof["evidence_ref"] != message_ref(docs[pid], index, evidence[pid][1][index])["binding"]):
                checks[name] = {"status": "reference_gap", "errors": ["unbound_example_evidence"]}
                continue
            rows_by_id[name]["generated_example"] = card
            provenance.setdefault(name, {})["example"] = proof
        result["example_checks"] = checks
    # Direct examples use the frozen message and lifecycle. Only an explicit
    # support citation also depends on the sentence-support projection.
    if records and current_index_sha256(state) != support_index:
        raise ValidationError("sentence support changed during vocabulary validation")
    if versions is not None and _state_identity(state) != initial:
        raise ValidationError("learner evidence changed during vocabulary validation")
    if provenance:
        _separate_provenance(result, provenance)
    validate_binding(repo, binding)
    if formal_versions(repo) != current["formal_source_hashes"]:
        raise ValidationError("formal sources changed during vocabulary validation")
    return {"handoff_id": key, "source_id": binding["source_id"], "source_hash": binding["source_hash"],
            "formal_version": current["formal_version"], **result}
