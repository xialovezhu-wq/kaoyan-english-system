---
name: kaoyan-english-web-bundle
description: 仅在用户明确要求英语网页交接时，按指定范围生成分片 ZIP 和配套提示。
---

<!-- codex-local-html:begin -->
本机 Codex 展示本科 HTML 时，沿原生入口提交本轮获准内容。新建、切换和同页讲解更新都用 `present`，选中目标标签并核对本轮修订及指定区块。单独展示已登记实体用 `codex_browser.present_html(subject="english", entity_key=原生标识)`。普通 HTML 成品传 `source`。省略 `mode` 时沿用本聊天对该页的显示选择。明确选择侧栏时用 `mode="sidebar"` 在当前聊天窗口打开或切回目标页，指定更新文字可传 `expected_text`。尚待宿主呈现时按 `panel_url` 补投，验回屏幕上的本轮内容。本人明确只要链接时才用 `mode="link"`，聊天使用 `chat_url`。 本轮指定的原生交付格式、应用或显示位置优先。
<!-- codex-local-html:end -->

# Kaoyan English Web Bundle

路径按[当前机器路径](../kaoyan-english-intensive-reading/references/local-paths.md)定位；下列仓库相对命令在已核验的英语根目录运行，复用当前 Python。已知本轮路径时直接继续，不在普通学习回合增加环境审计。

Project E produces one immutable ZIP and prompt per part. Keep the user’s selected model and provider. Ordinary English formal intake uses the local curation entry.

## Scope

The default scope is **all English captures without a verified completed native formal/support/archive/cleanup terminal**, across every original study date, article and task. When legacy web transport has been explicitly selected, “今天打包” indicates timing; a general request to organize or formally ingest uses the local owner. A previously exported or uploaded package is still unfinished and must remain included. Preserve original study dates; do not replace them with the bundle creation date.

Exclude only verified completed packages. Formal-committed but support/archive pending packages remain visible in the bundle as already_formal so local recovery does not repeat formal writes. Missing or damaged evidence must be reported, never silently omitted or fabricated.

Use `--date YYYY-MM-DD` only when the user explicitly says to limit the captures to that date (such as “只打包今天产生的”). Add `--source-id ID` only for an explicit source restriction. Repeated `--package-id ID` values define an explicitly selected set, including an intentional re-export of completed evidence.

## Command

Run the deterministic entrypoint:

```text
python3 scripts/english_web_workflow.py bundle \
  [--date YYYY-MM-DD] \
  [--source-id ID] \
  [--package-id ID ...]
```

For the default all-unfinished request, omit all optional selectors so the command collects every pending date. Do not enumerate tasks, articles or package directories yourself to reconstruct the set.

## Partition rules and acceptance

The CLI now returns `english_web_parts_v1`, `collection_id`, `parts`, a collection manifest and exact coverage. Do not first build a giant ZIP, dump all conversations into the parent context or send the same whole set to multiple web sessions.

Group by canonical article/source first; retain chronological order within an article. Split larger articles only between complete captures. Default limits per part are 12 captures, 65536 raw UTF-8 text bytes, 8 attachments and 32 MiB raw total bytes. These are configurable planning limits, not a measured model-token guarantee; reserve context for instructions, relevant MCP history, images/PDFs and final output. If the user supplies different limits, pass the corresponding --max-packages, --max-text-bytes, --max-attachments, --max-bytes values.

Every original selected package must appear in exactly one part. Each part uses the same frozen snapshot, its own native bundle_id and exact ZIP hash, the original dates, full source/conversation/attachments, return template, contracts, and PART_PROMPT.txt. The separately returned prompt_path must match the embedded prompt bytes. Check the collection manifest and each output file.

If one capture exceeds a budget on its own, keep it intact in a dedicated ZIP and report oversized_single_capture. Do not silently trim evidence or claim this part meets the budget; explain that it needs a separate handling decision. Preserve the other valid parts. Missing/corrupt evidence stays an explicit failure, never silently excluded.

The command performs zero formal writes. It must not mark a package reviewed, accepted, mastered or consumed, and it must not start the web reviewer automatically. If it returns `NOOP`, report that no unfinished complete package exists in the requested scope, preserving any separately reported legacy evidence gaps.

## Output

Give a numbered list or table with one ZIP download link and one matching prompt-file link for every part. Include article/source, capture count and original date range when useful. Prompts must restrict each web session to its own part, use the shared pinned MCP snapshot, request an independently named return ZIP, and prohibit cross-part learning-count duplication or formal ID allocation. Provide the project link once. Never send only a collection manifest, one giant aggregate ZIP or one generic prompt for all parts.

Web sessions may run in parallel. Local returns must be applied sequentially through kaoyan-english-web-return. After one return changes the bank, reread current formal values before reviewing the next return. Match existing words/senses/SP IDs, merge evidence-supported additions, and preserve previous parts' updates; do not blindly concatenate action files or overwrite shared learning summaries. Pending archive/support stages resume their original transaction.

## 冷产物与本地热资料（2026-10-11）

新交接 ZIP、网页返回原件、审阅过程、文章完成快照和词表交接默认写入 `/Volumes/T9-Data/02_英语/网页交接与过程资料/` 下各自的产物 ID 目录。原生入口会校验 T9 挂载与 UUID、建立必要的本地目录定位链接，并在完成或保全部分结果后调用 `storage_map_root/cold_storage.py` 登记文件路径与 SHA-256；登记失败保留已经生成的原件并明确报告，不能当作学习完成。自定义 `output_dir` 同样必须通过 T9 校验，外盘不可用时不得回落本地或建立假的挂载目录。

手工产生的交接/词表/过程成品也按独立 ID 目录保存到上述英语 T9 根路径；写入前调用中央 `ensure_output_path(path, 'english')`，关闭文件后调用 `register_tree(path, subject='english', purpose='实际用途', aliases=())` 并读回登记结果。已有 `exports` 兼容链接可继续定位，但新产物仍须校验与登记；不要把大型中间文件改写到本地临时目录。

个人摘要、题卡/题图、当前学习上下文、原生查询缓存、运行依赖，以及 `web-review/holds`、locks、archive-pointers、completion 小回执与其余热 views 继续留本地。不得迁移整个 `intake`、`web-review` 或 `views`。旧完整产物保持原地址可读和幂等；确需继续写旧冷 ID 时，仅在精确目录完成复制、逐文件校验、T9 登记回执读回后改建兼容链接，保留原身份和全部内容。中断按同 ID 恢复，不新建学习身份、不重复正式 apply。

## 派生资料不改变输入证据

新 ZIP 的个人摘要区仅包含当前投影中的有界、可公开语言观察。检查 `context/personal-summary/current.json` 的覆盖状态；未包含点可能受保护、待刷新或缺失，不能据此认定没有历史。完整旧轨迹、具体答案与解析定位留在本地，不随摘要区交付。选定 Capture 原件仍按明确授权完整交接；旧冻结 ZIP 保持原字节。

新包沿原模板携带当前 API 使用与证据边界说明。按需提取稿、疑义页提示和语义候选只作带来源的辅助，不能替换完整 Capture、原图、真实对话或固定快照，也不改变包身份、日期、答案保护或本地串行审核。打包入口保持确定性，不为打包等待模型；若原件确需另行预处理，沿现有资料入口处理并保留原件，不能把上传附件的沙盒路径传成 MCP 已发布路径。旧 ZIP、已冻结队列和成功正式事务不为同步说明重封或重放。

外屏精读通过英语本机文章 URL 更新。当前入口只处理明确外发的原批次；页面打开无须创建网页交接包。
