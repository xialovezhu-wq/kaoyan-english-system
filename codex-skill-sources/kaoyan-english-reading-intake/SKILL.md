---
name: kaoyan-english-reading-intake
description: 用户要求保存英语阅读、翻译或作文学习单元时，按原消息边界封存完整对话与附件，返回快存回执。
---

作文短写收件沿[读后短写与原句改稿](../kaoyan-english-intensive-reading/references/reading-writing-v2.md)回到完整会话，保留资料屏原始操作、稿件版本和帮助曝光。

<!-- codex-local-html:begin -->
本机 Codex 展示本科 HTML 时，沿原生入口提交本轮获准内容。新建、切换和同页讲解更新都用 `present`，选中目标标签并核对本轮修订及指定区块。单独展示已登记实体用 `codex_browser.present_html(subject="english", entity_key=原生标识)`。普通 HTML 成品传 `source`。省略 `mode` 时沿用本聊天对该页的显示选择。明确选择侧栏时用 `mode="sidebar"` 在当前聊天窗口打开或切回目标页，指定更新文字可传 `expected_text`。尚待宿主呈现时按 `panel_url` 补投，验回屏幕上的本轮内容。本人明确只要链接时才用 `mode="link"`，聊天使用 `chat_url`。 本轮指定的原生交付格式、应用或显示位置优先。
<!-- codex-local-html:end -->

# 英语完整快速保存

<!-- t3-study-panel:begin -->
T3 默认沿本科原生整题／整篇入口把已获准内容交给全局浏览器，在绑定的 Redmi 呈现。本轮需要展示的更新选中原页并验回指定内容可见。快存继续使用原生证据和回执。仅当用户当轮明确指定 T3 侧栏时使用本机配置的 T3 学习分栏入口。
<!-- t3-study-panel:end -->

路径按[当前机器路径](../kaoyan-english-intensive-reading/references/local-paths.md)定位；下列仓库相对命令在已核验的英语根目录运行，复用当前 Python。已知本轮路径时直接继续，不在普通学习回合增加环境审计。

沿用已授权单元的来源、题号和消息起点，按 [独立学习单元保存合同](references/conversation-package-contract.md) 一次保存。正常路径不重读全套 schema、来源合同、help 或源码；缺少消息起点时只做一次 prepare，然后保存。

沿用当前模型和供应商。以用户请求到完整成功回复 10–20 秒为目标；必须通过新的真实回合验证，不能拿脚本耗时宣称端到端达标。

已收到作文课后会话或用户明确要求单次提前保存时，沿[作文每日记忆](../kaoyan-english-intensive-reading/references/writing-daily-memory.md)封存或补存真实消息，复用原包。纯保存停在快存。

## 保存范围

用户明确要求保存或已授权当前单元结束即保存时，收齐本单元原文、必要上下文、全部真实用户/助手对话和所有可用附件。包括最初理解、每次纠正、后续复述和未解决问题；不改写原话，不只保留末轮。 图内讲解所用 HTML 原件也随对应消息封存，不能只留下展示路径。普通教学不自动封包。

新作文课在课后沿[完整会话收件](../kaoyan-english-intensive-reading/references/writing-daily-memory.md)绑定课题、完整原话、附件和当时开放的资料。科代表收到正式收尾口令或会话链接再办理入库。已封存的旧随课包沿原身份续办。

大作文按[讲义与预测练写](../kaoyan-english-intensive-reading/references/large-essay-themes.md#快存正式入库与下次选题)保留已用原图、讲义页与条目、预测角度、阅读出处及对应任务。标清备课、已展示、本人词块、首稿和改句；仅快存时交原回执。

作文单元另保留精确课程/模块/题目身份、完整题面、原始手写稿或文本、转录中的疑义、首稿教学估分及依据、用户历次改稿和助手示范稿，明确是否得到提示。已有评分原样作为对话证据保存，本技能不重新打分。题面 question/answer_free 与范文或披露答案的讲评 explanation/protected 分开；“正式写作文”本身不触发正式入库。

用 `python3 scripts/capture_current_english.py` 从原会话日志按 `--start-line` 至 `--end-line`（含两端）依次封存双方原话。真实 session 取自运行环境并核对日志，不用上下文窗口 ID，不手填对话 JSON。合成演练只用隔离的 `--repo-root`、`--state-dir` 和配套的合成 `--rollout`、`--session-id`，不接真实库。无原始会话时说明所需证据，无匹配回执不报成功。

已备文章沿用 `--source-id`、`--unit-id` 和已知的 `--source-hash`。首次导入按需查[来源合同](references/pipeline-handoff-contract.md)。按 `--image-role LINE:BLOCK:ROLE`（块从 0 起）区分原文图 `source_article_image`、题图 `question_image` 和解析图 `explanation_image`。原生入口将原件字节、角色和 SHA-256 绑定到对应消息。缺原件或非必要元数据列入 `missing_fields`，保留已有证据。

## 保护与后续

快速保存回执的 `memory_use` 是包外的调用证据。它只核本单元原日志中已有且完整的查询回执，缺项显示 unknown。时间预算不足时以原包和经授权的 ZIP 回执为准，继续教学。

显式传 `--source-kind` 与 `--answer-exposure`。正文用 article，仓外普通句用 user_provided，题干和选项保留 question、option 身份。含答案、解析或解析图时用 `explanation` 和 `protected`。保存、翻译和回看均不解锁答案，回执不复述答案。出版方答案资料按需查 schema/protected_exam_analysis.md。

未弄懂也可独立快存。新单元不等上一包，不接令牌，不读 frontier 或历史归档。相同证据重试复用原包。补充只封新消息，用 `--supplement-of` 关联不可变原包。

核对 `english_package_receipt_v3` 的 `capture_mode=independent_unit`、`status=created` 或 `idempotent_noop`、`segment_gate_status=ready` 和消息、附件数。按[回执说明](references/output-template.md)回报单元、`package_path` 或对应回执链接及实际缺项，说明仅封存、未正式入库。只有明确要求旧网页分片才加 `--review-route web` 并返回 ZIP。失败按原边界重试，ZIP 失败复用已封原包，教学可继续。无需逐文件重复读回、手工打包、刷新看板或整日审计。

formal_write_count=0、background_processing=none、model_call_count=0、mcp_call_count=0。快速保存不写 bank、学习事件、调度、个人摘要或正式题卡，也不查询、刷新或等待记忆索引、Basic Memory／QMD。已有稳定来源与单元身份随原包保存即可；不为接入记忆层新增人工标注。正式入库转 daily-intake-curation，网页返回转 web-return，当前明确要求网页分包才转 web-bundle，教学转 intensive-reading。

临时包或附件绝对路径只属于证据容器，不写入正式 Obsidian 页面。正式入库后才发布展示素材与归档。摘要走后置正式发布；用户明确要求的原件复审由摘要维护入口独立处理，不属于本 Skill。保存只保留提示、确认和作答的原始顺序，不在封包时判定这些表现。

## 仅在明确需要时回看或恢复

以下子命令用 `python3 scripts/english_learning_pipeline.py`。两者都不触发正式入库。

- **只查旧证据。** 现有资料不足且有 `raw_archive_locator` 时，按[归档回看](references/raw-archive-fallback.md)运行 `reopen-archive --package-id ID`。核 T9 卷 UUID、哨兵、定位键、安全相对路径及清单和包哈希，失败即停，不扫盘。查消息用 `--message-sequence N`（从 1 起），只返回指定的获准消息。仅点名附件时加 `--attachment-role ROLE`，只取对应元数据（`content_returned=false`），解析图、答案图仍受保护。
- **只恢复指定的 v2 旧链。** 用户明确要求时用 `recover-segment-gate --thread-ref 原值`。对照原回执核线程、目标包和 `continuation_token` 的接续关系。空链也可能返回 `PASS`。未核实或有冲突时保留原包，报告该链待恢复，不另建包、不阻塞新单元。

## 已有机器提取稿的证据边界

快速保存仍为零模型调用的原件封存，不在保存请求中启动或等待 OCR、语义检索、Decisions 疑义复核或回包预筛。此前实际使用过的机器提取稿和疑义提示只可作为派生附件，保留可取得的来源 SHA、页码与用途；不覆盖原图、用户原话、真实消息边界或原附件角色。稿件可读、未被标记或缓存命中均不证明看过原图、答案正确或本人掌握。派生附件缺失如实记缺项，不为补它延误完整原件保存；必要预处理留给已授权的后续资料/正式流程。

整篇外屏的页面更新只产生展示 revision。获准封存真实单元时仍按真实回合及附件保存，普通快存回执留在聊天；文章的当前整页不能替代原消息或单元当时的内容。
