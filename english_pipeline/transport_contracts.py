"""Build the portable review references from the same contracts used locally.

Generate references from the public schemas and builder. A separate data-only
repository may provide its older template pair or use advice-only bundles.
"""
from __future__ import annotations

import json
from pathlib import Path

from scripts.build_english_web_return import (
    ACTION_FIELDS, ADVICE_SCHEMA, BUNDLE_SCHEMA, CONTRACT, COVERAGE_STATUSES, DRAFTS, EPISODE_FIELDS,
    LOCAL_FIELDS, PACKAGE_FIELDS, RETURN_SCHEMA, RETURN_VALIDATION, SUMMARY_FIELDS, VOCAB_ENUMS, VOCAB_FIELDS,
    VOCAB_REQUIRED_TEXT, WEB_DECISIONS,
)

from .constants import MASTER_HEADER, MASTERED_HEADER, MASTER_TYPES, SCHEMA_DIR, SP_FIELDS, STRONG_A_EVIDENCE
from .errors import ValidationError
from .util import canonical_bytes, normalize_item

# These are public ZIP members, never instructions for the local checkout.
REFERENCE_VERSION = "english-web-reference-v3"
ENHANCEMENT = "contracts/enhancement-deliverables.md"
_INPUTS = {
    "contracts/sentence-support.schema.json": "schema/english_pipeline/sentence-support-proposal-v1.schema.json",
    "contracts/formal-fields.json": "schema/english_pipeline/web-formal-fields.json",
    "contracts/learning-event.schema.json": "schema/english_pipeline/learning-event-v1.schema.json",
    "build_return.py": "scripts/build_english_web_return.py",
}
_OVERRIDES = {
    "WEB_INSTRUCTIONS.txt": "web-projects/english/PROJECT_INSTRUCTIONS.txt",
    ENHANCEMENT: "web-projects/english/ENHANCEMENT_DELIVERABLES.md",
}
_LEGACY = {member: "schema/web-transport/" + Path(path).name for member, path in _OVERRIDES.items()}


def _reference(**contract: object) -> bytes:
    # Keep historical filenames. Each generated member is a single JSON object.
    return canonical_bytes({"reference_version": REFERENCE_VERSION, **contract})


def frozen_vocab_history(repo: Path, commit: str) -> dict:
    """Local only. Keep the ID index and current ledger locators out of the study ZIP."""
    from .formal import read_csv
    from .learning_state import formal_versions
    from .review_status import effective_review_status, load_review_status_ledger

    before = formal_versions(repo)
    bank = read_csv(repo / "bank/master_bank.csv", MASTER_HEADER)
    mastered = read_csv(repo / "bank/mastered_items.csv", MASTERED_HEADER)
    reviews = effective_review_status(load_review_status_ledger(repo / "bank/review_exclusion_ledger.jsonl"))
    if before != formal_versions(repo):
        raise ValidationError("vocabulary sources changed during web bundle freeze")
    identities = {r["id"]: r["item"] for r in bank}
    if len(identities) != len(bank) or any(not key.strip() for key in identities):
        raise ValidationError("cannot freeze ambiguous vocabulary IDs")
    status = {}
    for proof in mastered:
        key = normalize_item(proof["item"])
        if proof["mastered_date"] >= status.get(key, {}).get("date", ""):
            status[key] = {"effective_status": "mastered", "bank_id": proof["matched_id"] or None,
                           "event_id": None, "date": proof["mastered_date"]}
    states = {"mastered_sentence_nonreport": "review_excluded", "independent_correct_use": "mastered",
              "unmastered_reactivated": "reactivated"}
    for key, review in reviews.items():
        if review["study_date"] >= status.get(key, {}).get("date", ""):
            status[key] = {"effective_status": states[review["status"]], "bank_id": review["bank_id"],
                           "event_id": review["event_id"], "date": review["study_date"]}
    return {"source_commit": commit, "bank": identities, "status": status,
            "sha256": {k: before[k] for k in ("bank/master_bank.csv", "bank/mastered_items.csv",
                                               "bank/review_exclusion_ledger.jsonl")}}


def _references(files: dict[str, bytes]) -> dict[str, bytes]:
    from .learning_state import EVENT_FIELDS
    from .personal_summary import CONTRAST_STATUSES, PREFIXES, _FOLLOWUP_HINTS
    from .sentence_support import PROPOSAL_SCHEMA_VERSION
    from .views import _classify_candidate
    from .writer import SAFE_ACTIONS, UPDATE_FIELDS

    try:
        fields = json.loads(files["contracts/formal-fields.json"])
        actions = json.loads((SCHEMA_DIR / "sol-actions-v2.schema.json").read_bytes())
        support = json.loads(files["contracts/sentence-support.schema.json"])
        event = json.loads(files["contracts/learning-event.schema.json"])
        refs = support["$defs"]["evidenceRef"]["required"]
        record = support["$defs"]["record"]["properties"]
        native = fields["native_action_fields"]
        variants = {b["properties"]["action_type"]["const"]: b
                    for b in actions["properties"]["actions"]["items"]["oneOf"]}
        # Mastery has a separate evidence gate in the v1 field contract.
        if (support["properties"]["schema_version"]["const"] != PROPOSAL_SCHEMA_VERSION
                or set(refs) != {"package_id", "package_sha256", "pointer", "kind"}
                or set(record["record_kind"]["enum"]) != {"sentence", "protected_sidecar"}
                or set(event["required"]) != EVENT_FIELDS
                or fields["master_bank_insert"]["row_columns"] != MASTER_HEADER
                or fields["mastered_insert"]["row_columns"] != MASTERED_HEADER
                or set(fields["master_bank_update"]["updates_fields"]) != UPDATE_FIELDS
                or fields["sentence_pattern_append"]["fields"] != SP_FIELDS
                or not isinstance(native, dict)
                or (set(native) | {"mastered_insert"}) != (SAFE_ACTIONS | {"skip_duplicate"})
                or set(ACTION_FIELDS) != (SAFE_ACTIONS | {"skip_duplicate"})
                or set(variants) != set(ACTION_FIELDS)
                or any(set(variants[kind]["required"]) != set(keys) for kind, keys in ACTION_FIELDS.items())
                or any(set(required) != set(ACTION_FIELDS[kind]) for kind, required in native.items())
                or set(fields["common_required"]) != {"action_id", "action_type", "reason", "evidence_refs"}):
            raise ValidationError("web transport schemas differ from the native review contract")
        hints = event["properties"]["hint_dependence"]["enum"]
        visibility = support["$defs"]["sourceIdentity"]["properties"]["answer_exposure"]["enum"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationError("invalid web transport schema") from exc

    return {
        "WEB_INSTRUCTIONS.txt": _reference(
            contract_version=CONTRACT, input=BUNDLE_SCHEMA, output=RETURN_SCHEMA,
            scope="manifest.packages", snapshot={"pin": "source_commit", "equals": "snapshot_id"}, view="before_attempt",
            permissions={"formal_write_count": 0, "local_approval": False, "id_allocation": False,
                         "metadata_only": ["protected", "after_attempt"], "local_only": sorted(LOCAL_FIELDS),
                         "direct_requires": {"current_item_authorized": True, "allow_answer_text": True}},
            advice={"schema_version": ADVICE_SCHEMA, "preserve": PACKAGE_FIELDS, "decision": WEB_DECISIONS},
            builder="build_return.py", required="manifest.required_return_files"),
        ENHANCEMENT: _reference(
            drafts={name + "-draft.json": {"schema_version": schema, "array": field, "template": name + ".template.json"}
                    for name, schema, field in DRAFTS},
            preserve=["bundle_id", "source_commit", "package_ids"],
            package_coverage={"package_id": "each once", "status": COVERAGE_STATUSES, "reason": "nonblank string"},
            history_refs=["origin", "path", "sha256", "locator", "source_commit if study_library"],
            input_context_json_locator="JSON pointer into the cited original, e.g. #/routes/KEY"),
        "contracts/typed-actions.md": _reference(
            return_validation=RETURN_VALIDATION, action_variants=variants, **{"$defs": actions["$defs"]},
            uncertainties={"missing_fields": "each original field name",
                           "missing_transcript": "web_conversation_unavailable",
                           "null_support": "needs_context with an evidence gap"},
            transcript={"turns": "user and assistant with nonblank text or content parts",
                        "incomplete": "missing file, complete=false or truncated=true requires a gap on each item"},
            common=fields["common_required"], native="contracts/formal-fields.json#/native_action_fields",
            learning_event=fields["learning_event_append"]["schema"], evidence_refs=refs,
            pointer_kinds={"conversation.json#/messages/N": ["user_message", "assistant_message", "independent_correct_use"],
                           "source.json#/identity/source_sentence": "source_text", "manifest.json#/attachments/N": "role"},
            mastered_insert={"row": "contracts/formal-fields.json#/mastered_insert/row_columns",
                             "mastery_evidence_kind": "independent_correct_use"}, study_dates_per_action=1,
            support="contracts/sentence-support.schema.json#/$defs/record", protected_sidecar="locator only"),
        "contracts/point-personal-summary.md": _reference(
            key_prefixes=sorted(PREFIXES - {"writing_skill"}), visibility=[v for v in visibility if v != "unknown"],
            record=SUMMARY_FIELDS, episode=EPISODE_FIELDS, optional=["first_attempt_hint_dependence", "followup_status"],
            hint_dependence=hints, followup_hints={k: sorted(v) for k, v in _FOLLOWUP_HINTS.items()},
            contrast_status=sorted(CONTRAST_STATUSES), answer_bearing="protected"),
        "contracts/abc-priority-rules.md": _reference(
            A_evidence=sorted(STRONG_A_EVIDENCE),
            default_tier={kind: _classify_candidate({"candidate_type": kind}, set())[0] for kind in MASTER_TYPES},
            exclude_effective=["mastered", "review_excluded"], same_sense="reuse existing_bank_id"),
        "contracts/bbdc-export-format.md": _reference(
            fields=VOCAB_FIELDS, **VOCAB_ENUMS, generated_example=None,
            required_text=VOCAB_REQUIRED_TEXT, source_pointer="source.json#/identity/source_sentence",
            history_locators={"bank/master_bank.csv": "row:<existing_bank_id>",
                              "bank/mastered_items.csv": "row:<matched_id> or item:<item>",
                              "bank/review_exclusion_ledger.jsonl": "event:<event_id>"},
            unresolved="needs_context with export_reason. Missing local example grounding stays pending.",
            example_status={"included A/B": "pending_local_foundation", "C or excluded": "not_required"}),
        "contracts/reference-grounded-examples.md": _reference(
            local_selector="scripts/select_bbdc_foundation.py", words=[12, 28], formal_write_count=0,
            requires=["exact source_sentence", "learner wording or error", "approved/corrected pattern",
                      "approved/corrected phrase", "verified syllabus occurrence"]),
    }


def transport_files(repo: Path) -> dict[str, bytes]:
    """Read one coherent input set. Never silently downgrade a partial install."""
    files = {}
    bundle_schema = repo / "schema/english_pipeline/web-bundle-v1.schema.json"
    modern = bundle_schema.exists() or any((repo / path).exists() for path in _INPUTS.values())
    inputs = _INPUTS if modern else _LEGACY
    if modern or any((repo / path).exists() for path in _LEGACY.values()):
        for member, path in inputs.items():
            source = repo / path
            if not source.is_file() or not (data := source.read_bytes()).strip():
                raise ValidationError(f"missing web transport asset: {path}")
            files[member] = data
        if modern:
            files.update(_references(files))
    for member, path in _OVERRIDES.items():
        if (repo / path).is_file():
            files[member] = (repo / path).read_bytes()
    return files
