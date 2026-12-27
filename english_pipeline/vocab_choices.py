"""Validate explicit article vocabulary decisions without inferring a sense or a grade."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypedDict

from .answer_safety import contains_answer_signal
from .errors import ValidationError
from .review_status import exact_item_occurrences
from .util import normalize_item


class _LearnerReference(TypedDict):
    item: str
    package_id: str
    message: int
    quote: str


class SupportCitation(TypedDict):
    """The ready record key and one complete binding from its vocabulary candidate."""
    support_key: str
    evidence_ref: dict[str, str]


class Reference(_LearnerReference, total=False):
    support: SupportCitation


class _RankChoice(TypedDict):
    priority: Literal["A", "B", "C", "exclude", "needs_context", "duplicate"]
    occurrence: int | None
    meaning: str
    bank_id: str | None
    review_note: str


class Choice(_RankChoice, total=False):
    # The handoff rechecks a proposal only after all ranking and exclusion decisions pass.
    example: dict


class Submission(TypedDict):
    handoff_id: str
    observations: dict[str, Reference]
    choices: dict[str, Choice]


@dataclass(frozen=True)
class Observation:
    item: str
    sentence: str
    package_id: str
    package_sha256: str
    unit: str
    message: int
    quote: str


def rank(observations: dict[str, Observation], choices: dict[str, Choice], formal: dict) -> dict:
    """Group identical declared senses while retaining each verified occurrence."""
    if not observations or not isinstance(choices, dict) or choices.keys() != observations.keys():
        raise ValidationError("vocabulary choices must cover the observations exactly")
    excluded = set(formal["current_output_exclusions"])
    mastered = set(formal["current_mastered_ids"])
    bank = {}
    senses = {}
    for row in formal["master_bank_rows"]:
        identity, term = row["id"], normalize_item(row["item"])
        if not identity.strip() or identity in bank:
            raise ValidationError("ambiguous vocabulary bank ID")
        bank[identity] = term
        senses.setdefault((term, row["meaning"].strip()), set()).add(identity)
        if identity in mastered:
            excluded.add(term)

    groups, omitted, duplicates, used = {}, {}, {}, set()
    for key, obs in observations.items():
        choice = choices[key]
        if not isinstance(choice, dict) or not Choice.__required_keys__ <= choice.keys() <= Choice.__annotations__.keys():
            raise ValidationError("invalid vocabulary choice fields")
        priority, index, bank_id = choice["priority"], choice["occurrence"], choice["bank_id"]
        if "example" in choice and (priority not in ("A", "B") or not isinstance(choice["example"], dict)):
            raise ValidationError("only selected A/B vocabulary can carry a generated example proposal")
        meaning, note = choice["meaning"], choice["review_note"]
        if not isinstance(meaning, str) or not isinstance(note, str):
            raise ValidationError("vocabulary meaning and review note must be text")
        term = normalize_item(obs.item)
        origin = (obs.package_id, obs.message, obs.unit, term)
        matches = exact_item_occurrences(obs.sentence, obs.item)
        if priority in ("exclude", "needs_context", "duplicate"):
            if index is not None or bank_id is not None or meaning or note:
                raise ValidationError("omitted vocabulary cannot carry a proposed entry")
            if priority == "exclude" and (term not in excluded or not matches):
                raise ValidationError("no current exclusion for this article item")
            if priority == "duplicate":
                duplicates[key] = origin
            omitted[key] = priority
            continue
        if priority not in ("A", "B", "C") or term in excluded:
            raise ValidationError("ineligible vocabulary priority or excluded item")
        if type(index) is not int or not 0 <= index < len(matches) or (origin, index) in used:
            raise ValidationError("missing or repeated source occurrence")
        if not meaning.strip() or not note.strip() or contains_answer_signal([meaning, note]):
            raise ValidationError("vocabulary meaning and note require answer-free text")
        sense = (term, meaning.strip())
        if bank_id is not None and (not isinstance(bank_id, str) or bank.get(bank_id) != term):
            raise ValidationError("vocabulary bank ID does not match the item")
        if sense in senses and bank_id not in senses[sense]:
            raise ValidationError("reuse the existing vocabulary bank ID for this sense")
        entry = groups.setdefault(sense, dict(item=obs.item, meaning=meaning, bank_id=bank_id,
                                              priority=priority, occurrences=[]))
        if (entry["bank_id"], entry["priority"]) != (bank_id, priority):
            raise ValidationError("conflicting choices for one article sense")
        used.add((origin, index))
        match = matches[index]
        entry["occurrences"].append(dict(
            id=key, source_sentence=obs.sentence, unit=obs.unit, review_note=note,
            start=match["start"], end=match["end"], occurrence=index,
            evidence_ref=dict(package_id=obs.package_id, package_sha256=obs.package_sha256,
                              pointer=f"conversation.json#/messages/{obs.message}", kind="user_message"),
        ))
    if not set(duplicates.values()).issubset({origin for origin, _ in used}):
        raise ValidationError("duplicate must cite an accepted occurrence in the same message")
    return dict(items=list(groups.values()), omitted=omitted, formal_write_count=0, background_processing="none")
