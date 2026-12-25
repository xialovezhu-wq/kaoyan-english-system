---
name: kaoyan-english-vocab-export
description: 用户要求导出不背单词 A/B/C 或完整英语词表时，按正式回执、当前复习状态和来源生成词表。
---

<!-- codex-local-html:begin -->
本机 Codex 展示本科 HTML 时，沿原生入口提交本轮获准内容。新建、切换和同页讲解更新都用 `present`，选中目标标签并核对本轮修订及指定区块。单独展示已登记实体用 `codex_browser.present_html(subject="english", entity_key=原生标识)`。普通 HTML 成品传 `source`。省略 `mode` 时沿用本聊天对该页的显示选择。明确选择侧栏时用 `mode="sidebar"` 在当前聊天窗口打开或切回目标页，指定更新文字可传 `expected_text`。尚待宿主呈现时按 `panel_url` 补投，验回屏幕上的本轮内容。本人明确只要链接时才用 `mode="link"`，聊天使用 `chat_url`。 本轮指定的原生交付格式、应用或显示位置优先。
<!-- codex-local-html:end -->

# Kaoyan English Vocab Export

路径按[当前机器路径](../kaoyan-english-intensive-reading/references/local-paths.md)定位；下列仓库相对命令在已核验的英语根目录运行，复用当前 Python。已知本轮路径时直接继续，不在普通学习回合增加环境审计。

## Role

Produce a source-backed output-only A/B/C or full BBDC list from the verified article and exact packages. The current session owns the requested output after verifying formal closure, the raw article, exact evidence and effective exclusions.

## Required reading

Read these output contracts on first use; reuse unchanged references. The current article and exact package snapshot must be read for this export:

1. references/article-completion-contract.md
2. references/abc-priority-rules.md
3. references/bbdc-export-format.md
4. references/output-template.md
5. the verified article and its package snapshot

## Workflow

1. Resolve the article in the native catalog. Whichever ID was supplied, collect
   local and pointer-verified archived packages under both the canonical `source_id`
   and its verified `reference_id`. Count each `package_id` once. Stop for source
   review if either ID overlaps another article or a matching package's `source_hash`
   differs from the registered version, even when the canonical ID is unique.
2. For a snapshot check, report its coverage and gaps, then stop. An explicitly requested
   output-only export follows references/article-completion-contract.md. Its snapshot
   proves package coverage only and grants no formal write authority.
3. For a formal-ready export, a pending package under either ID blocks the whole
   handoff. After all packages close, run `python3 scripts/english_vocab_handoff.py --source-id ID`
   with the canonical ID. Verify the exact `package_ids` and `package_sha256s` in
   `english_article_completion_receipt_v2` and the handoff's fresh `formal_version`.
   Continue in this session without switching, merging or falling back between
   the official and OpenCode providers.
4. Reopen the article and the exact package snapshot, including packages reached by
   existing exact local archive pointers. Preserve their complete conversations and
   attachments. Missing archives remain explicit gaps; do not scan T9 or replace raw
   evidence with a support summary.
5. If relevant, use `query-learning-context` for exact bank/SP IDs or an unambiguous
   English alias. It rereads current formal values and corrections, including a later
   reactivation that supersedes older mastery. Support is a bounded locator/context
   aid, not an article-completeness authority. Personal teaching hints, guided
   revisions and words present in an earlier export do not set mastery or exclusion.
6. Apply current mastery and review exclusions from the effective ledger first.
   Preserve earlier proof when a later recorded failure reactivates an item.
   Keep same-sense `master_bank` matches in the list. When deduplicating, show
   the existing bank ID and retain each occurrence's source sentence and package
   evidence. Separate a different sense only with exact article evidence.
7. Produce the A/B/C list from source-backed words, phrases and structures. Compute
   final A/B/C at article completion rather than freezing it in sentence-support.
8. Run any grounded-example or SP selector only for final selected A/B items, not in
   every sentence turn and not for C/background items.
9. Produce the requested complete BBDC output in the current task; use the four-layer
   grounding and old-word/SP rules in references/bbdc-export-format.md. Report
   formal_write_count=0 and background_processing=none.

Article completion does not append a background event, start a worker, create a candidate or wait for another model. It is a deterministic package snapshot only.

## Formal boundary

Do not write formal bank, learning events, review files or article data. Explicit cutoff curation accepts `开始英语正式入库` or `开始 YYYY-MM-DD 英语正式入库`; a separately authorized real correction/review follows the daily-curation learning-backflow contract. Article completion is not a real review result or mastery evidence.

## Output

Use references/output-template.md. Preserve source sentence, package evidence, mastered/duplicate status and grounding gaps. Do not claim article completion without a real package-backed receipt.

## Stop rules

- Active source_id missing: ask only for the smallest identifier.
- Article packages lack trusted formal, support, display or archive closure: stop at `VOCAB_HANDOFF_PENDING`; do not create or claim a formal-ready handoff.
- No verified conversation packages: report completion unsaved.
- Source sentence missing: mark needs_context.
- Validation fails: do not fabricate a list or receipt.

## 冷产物与本地热资料（2026-10-11）

新交接 ZIP、网页返回原件、审阅过程、文章完成快照和词表交接默认写入 `/Volumes/T9-Data/02_英语/网页交接与过程资料/` 下各自的产物 ID 目录。原生入口会校验 T9 挂载与 UUID、建立必要的本地目录定位链接，并在完成或保全部分结果后调用 `storage_map_root/cold_storage.py` 登记文件路径与 SHA-256；登记失败保留已经生成的原件并明确报告，不能当作学习完成。自定义 `output_dir` 同样必须通过 T9 校验，外盘不可用时不得回落本地或建立假的挂载目录。

手工产生的交接/词表/过程成品也按独立 ID 目录保存到上述英语 T9 根路径；写入前调用中央 `ensure_output_path(path, 'english')`，关闭文件后调用 `register_tree(path, subject='english', purpose='实际用途', aliases=())` 并读回登记结果。已有 `exports` 兼容链接可继续定位，但新产物仍须校验与登记；不要把大型中间文件改写到本地临时目录。

个人摘要、题卡/题图、当前学习上下文、原生查询缓存、运行依赖，以及 `web-review/holds`、locks、archive-pointers、completion 小回执与其余热 views 继续留本地。不得迁移整个 `intake`、`web-review` 或 `views`。旧完整产物保持原地址可读和幂等；确需继续写旧冷 ID 时，仅在精确目录完成复制、逐文件校验、T9 登记回执读回后改建兼容链接，保留原身份和全部内容。中断按同 ID 恢复，不新建学习身份、不重复正式 apply。

选中词义或复制模型建议只影响精读展示。词表仍依据正式回执、当前复习状态和原始依据生成。
