"""Admission and simulation against isolated article and media captures."""
from copy import deepcopy
import unittest

from english_pipeline import writer
from english_pipeline.constants import MASTER_HEADER, SP_FIELDS
from english_pipeline.errors import ValidationError
from english_pipeline.review_status import append_review_status_record
from english_pipeline.util import object_sha256
from tests.english_pipeline import test_media_sources as media


ARTICLE = dict(source_kind="article", source_id="RAW-ARTICLE-A", reference_id="EXAM-READING-2020-T1",
               source_article="articles/boats.md", sentence_id="S01", source_sentence=media.SENTENCE,
               source_hash="c" * 64, answer_exposure="answer_free")


class VocabularyProvenance(unittest.TestCase):
    def setUp(self):
        self.fx = media.MediaSources()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.article, _ = self.fx.capture(ARTICLE)
        self.other, _ = self.fx.capture(dict(ARTICLE, source_id="RAW-ARTICLE-B", source_article="articles/trains.md",
                                             reference_id="EXAM-READING-2020-T2", source_hash="d" * 64,
                                             source_sentence="The next boat leaves at two."))
        self.media, _ = self.fx.capture(media.ORIGINAL)
        self.row = dict.fromkeys(MASTER_HEADER, "")
        self.row.update(item="boat", type="单词", writing_value="一般", date=media.DAY, last_seen=media.DAY,
                        source_article="boats.md", source_sentence=media.SENTENCE, appear_count=1, meaning="vessel")

    def insert(self, *refs, **changes):
        return dict(action_type="master_bank_insert", row={**self.row, **changes}, evidence_refs=list(refs))

    def simulate(self, *actions, bank=(), mastered=(), reviews=(), patterns=""):
        docs = self.fx.documents
        manifest = dict(schema_version="english_nightly_manifest_v3", study_date=media.DAY, batch_id="example",
                        package_documents=docs, package_sha256s=[r["package_sha256"] for r in docs])
        digest = object_sha256(manifest)
        proposal = dict(schema_version="english_sol_actions_v2", action_set_id="fixture", batch_id="example",
                        batch_manifest_sha256=digest, created_at=media.STAMP, formal_write_count=0,
                        formal_writeback="none", producer={"role": "sol_nightly_reviewer"}, unresolved=[],
                        actions=[dict(deepcopy(a), action_id=str(i), reason="Synthetic.") for i, a in enumerate(actions)])
        writer.validate_sol_actions(proposal, manifest, digest, repo_root=self.fx.repo)
        return writer._simulate(proposal["actions"], [], master_rows=list(bank), mastered_rows=list(mastered),
                                review_status_records=list(reviews), learning_event_records=[], sp_text=patterns,
                                study_date=media.DAY, dry_run=True)

    def test_article_identity_and_exact_sentence_must_be_supported_together(self):
        for label in ("boats.md", ARTICLE["source_article"], ARTICLE["source_id"], ARTICLE["reference_id"]):
            with self.subTest(label=label):
                self.assertEqual(self.simulate(self.insert(self.other, self.article, source_article=label))[5], 1)
        for label in (None, " ", "articles/trains.md", "trains.md", "RAW-ARTICLE-B", "EXAM-READING-2020-T2"):
            with self.subTest(label=label), self.assertRaises(ValidationError):
                self.simulate(self.insert(self.article, self.other, source_article=label))
        legacy, _ = self.fx.capture({k: v for k, v in ARTICLE.items() if k != "source_article"})
        self.assertEqual(self.simulate(self.insert(legacy, source_article="Original lesson"))[5], 1)
        with self.assertRaises(ValidationError):
            self.simulate(self.insert(legacy, source_article="RAW-ARTICLE-B"))

    def test_corrected_sentence_cannot_keep_an_unrelated_declared_article(self):
        action = dict(action_type="master_bank_update", record_id="one", evidence_refs=[self.other, self.article],
                      updates={"source_sentence": "The next boat leaves at two."})
        bank = [dict(self.row, id="one", source_article=ARTICLE["source_article"])]
        with self.assertRaises(ValidationError):
            self.simulate(action, bank=bank)
        self.assertEqual(self.simulate(dict(action, updates={"usage": "another sense"}), bank=bank)[5], 1)
        for label in ("trains.md", "articles/trains.md", "EXAM-READING-2020-T2", "Prior lesson"):
            with self.subTest(label=label):
                self.assertEqual(self.simulate(action, bank=[dict(bank[0], source_article=label)])[5], 1)

    def test_media_inserts_observe_effective_mastery_after_real_reactivation(self):
        action = self.insert(self.media, source_article="ferry.md")
        proof = [dict(item=" BOAT ", mastered_date="2031-02-02")]
        confirmed = append_review_status_record([], event_type="independent_mastery_confirmed",
            item="boat", bank_id="old", study_date="2031-02-02", source_capture_event_ids=[],
            sentence_evidence=[], reason="Synthetic.")
        for mastered, ledger in ((proof, []), ([], [confirmed])):
            with self.subTest(mastered=mastered), self.assertRaises(ValidationError):
                self.simulate(action, mastered=mastered, reviews=ledger)
        reactivate = dict(action_type="review_reactivation_append", item="boat", bank_id="old",
                          sentence_evidence=[{"text": media.SENTENCE}], evidence_refs=[self.media])
        self.assertEqual(self.simulate(reactivate, action, mastered=proof)[5], 2)
        existing = dict(action["row"], id="existing")
        self.assertEqual(self.simulate(action, bank=[existing], mastered=proof)[4][0]["result"], "skipped")
        # An ordinary article is not a media import just because it cites a supplementary clip.
        self.assertEqual(self.simulate(self.insert(self.article, self.media, source_article=ARTICLE["source_id"]),
                                       mastered=proof)[5], 1)

    def test_only_a_further_increase_on_already_counted_evidence_is_blocked(self):
        bank = [dict(self.row, id="one"), dict(self.row, id="two", item="first")]
        def update(count, *refs, key="one", **changes):
            return dict(action_type="master_bank_update", record_id=key, evidence_refs=list(refs),
                        updates=dict(appear_count=count, **changes))

        first = update(2, self.article, self.other)
        for refs in ([self.other], [self.other, self.article], [self.article, self.article]):
            with self.subTest(refs=refs), self.assertRaises(ValidationError):
                self.simulate(first, update(3, *refs), bank=bank)
        result = self.simulate(first, update(2, self.article), update(2, self.article, review_note="Revisit."),
                               update(2, self.article, key="two"), bank=bank)
        self.assertEqual([r["result"] for r in result[4]], ["would_apply", "skipped", "would_apply", "would_apply"])
        self.assertEqual(self.simulate(update(2, self.article), update(3, self.article, self.other),
                                       bank=bank)[0][0]["appear_count"], "3")
        self.assertEqual(bank[0]["appear_count"], 1)

    def test_one_citation_can_describe_multiple_uses_but_cannot_be_counted_twice(self):
        card = dict.fromkeys(SP_FIELDS, "fixture")
        card.update({"结构拆解": ["part"], "来源与示例": ["old"], "use_count": 1, "last_used": media.DAY})
        patterns = writer._render_sp_card("SP-001", card)
        merge = dict(action_type="sentence_pattern_merge", existing_sp_id="SP-001",
                     evidence_refs=[self.article], additions={"use_count_increment": 2})
        self.assertIn("**use_count**：3", self.simulate(merge, patterns=patterns)[2])
        with self.assertRaises(ValidationError):
            self.simulate(merge, merge, patterns=patterns)
        other = dict(merge, evidence_refs=[self.other])
        self.assertIn("**use_count**：5", self.simulate(merge, other, patterns=patterns)[2])
