"""A daily observation keeps the timestamp of its bound user message across midnight."""
import unittest
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory

from english_pipeline.errors import ValidationError
from english_pipeline.learning_state import validate_learning_event
from english_pipeline.packages import create_conversation_package, validate_evidence_refs


class ObservationDayTests(unittest.TestCase):
    def test_shanghai_midnight_requires_one_matching_user_message(self):
        shanghai = timezone(timedelta(hours=8))
        dates = (datetime(2024, 3, 1, tzinfo=shanghai), datetime(2025, 1, 1, tzinfo=shanghai))
        with TemporaryDirectory() as tmp:
            for midnight, minutes, micros in product(dates, (-720, 0, 345, 480, 840), (0, 1)):
                zone = timezone(timedelta(minutes=minutes))
                start = midnight - timedelta(microseconds=1)
                observed = midnight + timedelta(microseconds=micros)
                local = observed.astimezone(zone)
                stamp = local.isoformat().replace("+00:00", "Z")
                shifted = (local + timedelta(microseconds=1)).isoformat().replace("+00:00", "Z")
                earlier = start.astimezone(zone).isoformat()
                day = start.date().isoformat()
                key = f"overnight-{day}-{minutes}-{micros}"
                messages = [
                    {"role": "user", "content": "Repeated reply", "created_at": earlier},
                    {"role": "assistant", "content": "Repeated reply", "created_at": stamp},
                    {"role": "user", "content": "Repeated reply", "created_at": stamp},
                    {"role": "user", "content": "Another reply", "created_at": stamp},
                ]
                path, receipt = create_conversation_package(Path(tmp) / "intake", {
                    "capture_mode": "independent_unit", "study_date": day,
                    "occurred_at": (midnight + timedelta(seconds=1)).isoformat(),
                    "thread_ref": key, "idempotency_key": key, "segment_key": key,
                    "source": {"source_id": "SYN-READ", "source_hash": "a" * 64,
                               "source_kind": "article", "answer_exposure": "answer_free",
                               "sentence_id": "S01", "source_sentence": "The library opened."},
                    "conversation": messages,
                })
                self.assertEqual(receipt["study_date"], day)
                identity = {k: receipt[k] for k in ("package_id", "package_sha256")}
                documents = [{**identity, "path": str(path)}]
                refs = [{**identity, "pointer": f"conversation.json#/messages/{i}",
                         "kind": row["role"] + "_message"} for i, row in enumerate(messages)]
                event = {
                    "event_key": key, "kind": "review", "origin": "daily",
                    "task_id": None, "source_commit": None, "source_id": "SYN-READ", "unit_id": "S01",
                    "bank_ids": [], "sentence_pattern_ids": [], "concept_ids": [],
                    "outcome": "unresolved", "hint_dependence": "not_observed",
                    "reasoning_status": "not_observed", "user_response": "Repeated reply",
                    "reasoning": "", "correction": "",
                }
                scope = {"study_date": day, "package_documents": documents}
                # A later observation must preserve the timestamp as recorded, including its offset.
                for case, positions, when, allowed in (
                    ("before", [0], earlier, True),
                    ("after", [2], stamp, True),
                    ("among distractors", [0, 1, 2, 3], stamp, True),
                    ("old reply", [0], stamp, False),
                    ("wrong speaker", [0, 1], stamp, False),
                    ("split evidence", [0, 3], stamp, False),
                    ("shifted", [2], shifted, False),
                    ("reformatted", [2], observed.astimezone(timezone.utc).isoformat(), False),
                ):
                    with self.subTest(day=day, offset=minutes, micros=micros, case=case):
                        resolved = validate_evidence_refs([refs[i] for i in positions], documents)
                        payload = {**event, "observed_at": when}
                        if allowed:
                            result = validate_learning_event(payload, resolved, **scope)
                            self.assertEqual(result, "answer_free")
                        else:
                            with self.assertRaises(ValidationError):
                                validate_learning_event(payload, resolved, **scope)
