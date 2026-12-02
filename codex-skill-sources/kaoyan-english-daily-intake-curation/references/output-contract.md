# Daily Curation Output Contract

Keep labels in plain text and preserve the structured fields and status values
below in the receipts. For routine chat delivery, give the result, the actionable reading point, the page link and any issue that actually affects coverage; include detailed receipt fields when requested. When the active chat rules allow emphasis, reserve it for a key outcome
or required action in prose outside the structured result.

```text
本次结果

cutoff_date：
selection：through_cutoff / only_today / package_subset
plan_id：
plan_canonical_sha256：
状态：COMPLETE / PARTIAL / FORMAL_COMMITTED_SUPPORT_PENDING / FORMAL_COMMITTED_MEMORY_PENDING / FORMAL_COMMITTED_ARCHIVE_PENDING / NOOP / FAILED
daily batches：按原 study_date 升序
package_count：
package_sha256s：

正式处理

safe actions：
needs_user：
writer status：
writer receipt：
formal prehash compare-and-swap：
formal posthashes：

Sentence support

proposal：PASS / PENDING / FAILED / NOOP_NO_PACKAGES
preflight receipt：
refresh receipt：
support audit：PASS / PENDING / FAILED
history_complete_through：
latest_refresh_study_date：
coverage_status：complete / partial / legacy_support_not_required
updated / unchanged / excluded：

教学记忆

personal_summary：PASS / PENDING / FAILED / NOT_REQUIRED
memory_index：PASS / PENDING / FAILED / NOT_REQUIRED
writer receipt binding：
summary version / covered keys：
memory generation / coverage：
memory receipt：
pending_component：formal_transaction / personal_summary / memory_index / none

formal_transaction 表示原事务尚未确认，先走 recover-nightly；不能把它报告成正式已提交或由 recover-memory-closeout 直接清除。

归档

archive root：configured / missing
archive verify：PASS / PENDING / FAILED
Obsidian path receipt：PASS / PENDING / FAILED
display asset closure：PASS / PENDING / FAILED
pending_component：support_refresh / display_assets / archive / locator / cleanup / none
local packages：retained / cleaned

Global gate

completed：
already_consumed：
needs_user：
failed：
archive_pending：

Legacy reachability

eligible-for-explicit-migration：
needs_user：
migration_performed：false

Administrative retirement

user_removed：
actionable_event_count：
retirement receipt：
source events/receipts preserved：PASS / FAILED

待你判断

只列会改变未决动作的最小问题。
```

Formal writer success with incomplete sentence-support refresh is
FORMAL_COMMITTED_SUPPORT_PENDING, not COMPLETE. Resume support only and never rerun
apply. Formal writer and support success with incomplete archive or locator receipt is FORMAL_COMMITTED_ARCHIVE_PENDING. Never claim local cleanup without support, archive, locator and cleanup receipts.

Formal writer success with required personal-summary or memory-index closure
missing is FORMAL_COMMITTED_MEMORY_PENDING. Report the exact pending component and
the still-valid formal commit separately. Resume only that component; neither an
early PUBLISHED snapshot nor unchanged bank rows prove teaching memory completion.

When package_count is zero, report NOOP for the plan, execution and global gate. Still report the full legacy reachability and Administrative retirement sections, including user_removed; do not call an empty package set COMPLETE.

completed and already_consumed require verified writer closeout, sentence-support closure, required personal-summary/memory-index closure, display asset closure, archive receipt, exact locator/retrieval_keys reread, cleanup intent, archive-pointer and cleanup receipt. If any member is absent or drifts, report its precise pending component and preserve the no-reapply boundary. Historical closeouts retain their original completion contract; NOT_REQUIRED must have that basis, not serve as a bypass for a new batch.

Default dry-run reports would_freeze and would_resume and must leave the state tree byte-identical. --no-archive cannot place a package in completed.

`user_removed` is a separate administrative legacy terminal. Report it separately;
never include it under completed, already_consumed, package_count or migration.


When a memory-use observation was reviewed, report the evidenced disposition only
when it matters to the current review. Keep delivered evidence, adoption and
learning outcomes distinct. Unknown remains unknown. Treat the private diagnostic
receipt as independent of formal commit, archive and remote publication status.


每日正式处理结束，依[当晚反馈](evening-feedback.md)交付已核验页面链接和一条最值得复习的阅读关系。首次出页和独立恢复均沿原学习日。

当天反馈就绪后执行[纸质主动回忆](active-recall-paper.md)。回报按当日真实作品更新的摘要、纸册覆盖、答案位置、PDF 和本机打印结果。正式回执与 CUPS 作业分别保留；打印异常沿同一纸样恢复。
