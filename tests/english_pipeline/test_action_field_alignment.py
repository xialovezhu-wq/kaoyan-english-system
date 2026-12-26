"""Keep the public proposal shapes in step with package-backed writer admission."""

import unittest
from copy import deepcopy

from english_pipeline import writer
from english_pipeline.constants import (
    MASTER_HEADER, MASTERED_HEADER, MASTER_TYPES, SCHEMA_DIR, SP_FIELDS, WRITING_VALUES,
)
from english_pipeline.errors import ValidationError
from english_pipeline.util import load_json
from tests.english_pipeline import test_formal_evidence_contract as fixture


class ActionFieldAlignment(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.FormalEvidenceTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.schema = load_json(SCHEMA_DIR / "sol-actions-v2.schema.json")
        self.web = load_json(SCHEMA_DIR / "web-formal-fields.json")
        self.rule = self.schema["properties"]["actions"]["items"]
        self.branches = {branch["properties"]["action_type"]["const"]: branch
                         for branch in self.rule["oneOf"]}

    def examples(self):
        master = dict.fromkeys(MASTER_HEADER, "")
        master.update(id=None, item="café", type="单词", writing_value="一般", source_article="sign",
                      source_sentence=fixture.SOURCE, date=fixture.DAY, last_seen=fixture.DAY, appear_count=1)
        mastered = dict.fromkeys(MASTERED_HEADER, "")
        mastered.update(item="café", mastered_date=fixture.DAY, evidence_context="sign",
                        evidence_sentence=fixture.ANSWER, proof_note="Independent.")
        pattern = dict.fromkeys(SP_FIELDS, "example")
        pattern.update({"结构拆解": ["part"], "来源与示例": [fixture.SOURCE], "use_count": 0, "last_used": fixture.DAY})
        review = dict(item="café", bank_id=None, sentence_evidence=[{"evidence_sentence": fixture.ANSWER}])
        event = dict(event_key="first", kind="answer", origin="daily", task_id=None, source_commit=None,
                     source_id="sign", unit_id="S01", bank_ids=[], sentence_pattern_ids=[], concept_ids=[],
                     observed_at=fixture.STAMP, outcome="unresolved", hint_dependence="not_observed",
                     reasoning_status="not_observed", user_response=fixture.ANSWER, reasoning="", correction="")
        payloads = {
            "master_bank_insert": dict(row=master),
            "master_bank_update": dict(record_id="bank-1", updates={"appear_count": 2}),
            "mastered_insert": dict(row=mastered, mastery_evidence_kind=fixture.TAG),
            "sentence_pattern_append": dict(fields=pattern),
            "sentence_pattern_merge": dict(existing_sp_id="SP-001", additions={"use_count_increment": 0}),
            "review_exclusion_append": review,
            "review_reactivation_append": review,
            "learning_event_append": dict(event=event),
            "skip_duplicate": dict(target="bank", item="café"),
        }
        return {kind: dict(action_id=kind, action_type=kind, reason="Synthetic.",
                           evidence_refs=[self.fx.tagged if kind == "mastered_insert" else self.fx.user], **payload)
                for kind, payload in payloads.items()}

    def validate(self, action, group="actions"):
        proposal = dict(schema_version="english_sol_actions_v2", action_set_id="draft", batch_id="fixture",
                        batch_manifest_sha256=self.fx.digest, created_at=fixture.STAMP, formal_write_count=0,
                        formal_writeback="none", producer=dict(role="sol_nightly_reviewer", model="fixture",
                        prompt_version="test"), actions=[], unresolved=[])
        proposal[group].append(deepcopy(action))
        writer.validate_sol_actions(proposal, self.fx.manifest, self.fx.digest, repo_root=self.fx.repo)

    def check_exact(self, rule, keys):
        self.assertEqual(rule["type"], "object")
        self.assertIs(rule["additionalProperties"], False)
        self.assertCountEqual(rule["required"], keys)
        self.assertEqual(set(rule["properties"]), set(keys))

    def check_mutations(self, action, group="actions", nested=None):
        self.validate(action, group)
        fields = action if nested is None else action[nested]
        for key in [*fields, "extra"]:
            candidate = dict(fields)
            if key == "extra":
                candidate[key] = "unsupported"
            else:
                del candidate[key]
            changed = candidate if nested is None else {**action, nested: candidate}
            with self.subTest(action=action["action_id"], field=key, nested=nested), self.assertRaises(ValidationError):
                self.validate(changed, group)

    def test_all_branches_bind_exactly_their_own_arguments(self):
        examples = self.examples()
        self.assertEqual(len(self.branches), len(self.rule["oneOf"]))
        self.assertEqual(self.branches.keys(), examples.keys())
        self.assertEqual(self.branches.keys(), writer.ACTION_ARGUMENTS.keys())
        self.assertEqual(writer.SAFE_ACTIONS, set(examples) - {"skip_duplicate"})
        self.assertCountEqual(self.rule["required"], writer.ACTION_BASE)
        self.assertEqual(set(self.rule["properties"]), writer.ACTION_BASE)
        self.assertIs(self.rule["unevaluatedProperties"], False)
        self.assertCountEqual(self.web["common_required"], writer.ACTION_BASE)
        for kind, action in examples.items():
            branch = self.branches[kind]
            keys = writer.ACTION_ARGUMENTS[kind]
            self.assertCountEqual(branch["required"], keys)
            self.assertEqual(set(branch["properties"]), keys | {"action_type"})
            self.assertEqual(set(action), writer.ACTION_BASE | keys)
            if kind != "mastered_insert":
                self.assertCountEqual(self.web["native_action_fields"][kind], keys)
            self.check_mutations(action)
        for value in ("unknown", "needs_user", "master_bank_update"):
            with self.subTest(discriminator=value), self.assertRaises(ValidationError):
                self.validate(dict(examples["skip_duplicate"], action_type=value))

    def test_unresolved_is_a_separate_closed_shape(self):
        rule = self.schema["properties"]["unresolved"]["items"]
        self.check_exact(rule, writer.UNRESOLVED_FIELDS)
        self.assertEqual(rule["properties"]["status"], {"const": "needs_user"})
        decision = dict(action_id="hold", status="needs_user", reason="Synthetic.", evidence_refs=[self.fx.user],
                        target="bank", item="café")
        self.check_mutations(decision, "unresolved")
        with self.assertRaises(ValidationError):
            self.validate(dict(decision, status="skip_duplicate"), "unresolved")

    def test_closed_rows_preserve_public_column_order_and_types(self):
        examples = self.examples()
        for kind, field, name, ordered in (
            ("master_bank_insert", "row", "masterRow", MASTER_HEADER),
            ("mastered_insert", "row", "masteredRow", MASTERED_HEADER),
            ("sentence_pattern_append", "fields", "spFields", SP_FIELDS),
        ):
            self.assertEqual(self.branches[kind]["properties"][field], {"$ref": f"#/$defs/{name}"})
            rule = self.schema["$defs"][name]
            self.check_exact(rule, ordered)
            self.assertEqual(rule["required"], ordered)
            self.assertEqual(self.web[kind]["row_columns" if field == "row" else "fields"], ordered)
            self.check_mutations(examples[kind], nested=field)
        master = self.schema["$defs"]["masterRow"]["properties"]
        self.assertCountEqual(master["type"]["enum"], MASTER_TYPES)
        self.assertCountEqual(master["writing_value"]["enum"], WRITING_VALUES)
        self.assertCountEqual(master["id"]["enum"], ["", None])

    def test_updates_and_merges_accept_nonempty_subsets_only(self):
        examples = self.examples()
        updates = dict(meaning="on Mondays", source_sentence=fixture.SOURCE, usage="fixture",
                       tags="reading", review_note="", appear_count=2, last_seen=fixture.DAY)
        additions = {"来源与示例": [fixture.SOURCE], "常用变体": [], "相关词汇/搭配": ["café"],
                     "use_count_increment": 0, "last_used": fixture.DAY}
        self.assertEqual(set(updates), writer.UPDATE_FIELDS)
        self.assertEqual(set(additions), {*writer.SP_MERGE_LIST_FIELDS, "use_count_increment", "last_used"})
        self.assertCountEqual(self.web["master_bank_update"]["updates_fields"], updates)
        self.assertCountEqual(self.web["sentence_pattern_merge"]["additions"], additions)
        for kind, field, name, values in (
            ("master_bank_update", "updates", "masterUpdates", updates),
            ("sentence_pattern_merge", "additions", "spAdditions", additions),
        ):
            self.assertEqual(self.branches[kind]["properties"][field], {"$ref": f"#/$defs/{name}"})
            rule = self.schema["$defs"][name]
            self.assertEqual(rule["properties"].keys(), values.keys())
            self.assertFalse(rule.get("required"))
            self.assertIs(rule["additionalProperties"], False)
            self.assertEqual(rule["minProperties"], 1)
            self.check_mutations(examples[kind], nested=field)
            for key, value in values.items():
                with self.subTest(action=kind, key=key):
                    self.validate({**examples[kind], "evidence_refs": [self.fx.source], field: {key: value}})
