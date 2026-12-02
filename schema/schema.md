# 英语系统数据与流程契约

## Goal

把原始证据、可学习页面、正式学习数据和操作规则分层保存，使每个结果可追溯、可验证，并避免查询或整理任务越权写入正式库。

## Success criteria

- 每项资料有明确层级和来源。
- 候选状态不会被误当成正式事实或已掌握状态。
- practice-safe 页面与受保护答案层保持隔离。
- 正式 bank、句式卡和 review 写入都能追溯到用户授权。
- 派生图、索引和缓存可以重建，且不会反向污染正式来源。
- 当前任务完成后运行对应验证并在证据不足时停止。

## Rule ownership

- prompts/codex_prompt.md 负责跨任务角色、协作方式、权限、路由、聊天输出和停止规则。
- 本文件负责层级、路径和稳定数据边界。
- schema/protected_exam_analysis.md 负责答案存储、读取和解锁。
- schema/reference_grounded_examples.md 负责系统生成例句的四层地基。
- wiki/workflows/ingest.md、query.md、lint.md 分别负责具体操作。
- 专项文件在自己的领域内拥有细节；冲突时对答案披露、来源和正式写入采用更保守的规则。

历史 handoff、validation、raw 包内旧提示和统计快照只作证据，不覆盖现行契约。

## Layer ownership

| 层级 | 路径 | 负责内容 | 边界 |
|---|---|---|---|
| raw sources | raw/ | 原文、字幕、网页清洗、NotebookLM 导出、用户原始摘录 | 保留原貌；不精翻、不替代正式判断 |
| protected evidence | raw/protected/ | 答案、出版方解析、逐页 OCR 和题号索引 | 不进入 practice-safe 页；按解锁条件最小读取 |
| reference and derived | raw/reference_sources/；raw/reference_relations/；raw/articles/exam-reading-corpus/ | PDF manifest、OCR、真题结构化语料、派生关系图 | 候选与词元重叠不等于审核结论 |
| wiki and articles | articles/；wiki/ | practice-safe 文章、精读记录、候选、主题和操作记录 | 候选不等于正式 bank；既有页面不批量覆盖 |
| intake events and projections | intake/events/；intake/segment-frontier/；intake/backlog/；intake/views/；intake/candidates/；intake/nightly/；intake/sentence-support/；intake/receipts/ | 不可变逐句事实、segment continuation 真源、canonical backlog plan/global gate、快速文档、冻结批次、恢复事务、逐句教学支持投影与 receipts | JSONL、完整 package 和 immutable plan 是真源；sentence-support/current/index.json 与 Markdown 是可重建投影；默认 backlog run 只读 |
| formal study data | bank/；review/ | 长期库、掌握排除池、句式卡和复习状态 | 只在对应正式任务中写入 |
| derived memory | intake/personal-summary/；intake/memory/；受管理知识点页面 | 按点教学摘要、来源反向依赖、当前/历史查询和检索投影 | 不复制学习事实账本；原始事件和唯一 writer 保持权威，未分类旧文本不升级成确定个人事实 |
| schema | schema/；prompts/；wiki/workflows/ | 权限、路由、字段和验证规则 | 不存学习结论，不复制多份细节真源 |

## Stable paths

- articles/：文章学习页；自主练习页保持 practice-safe。
- bank/master_bank.csv：13 列长期结构化库。
- bank/mastered_items.csv：有主动正确使用证据的排除池。
- bank/sentence_patterns.md：SP 句式卡正式库。
- review/tomorrow_review.md：临时复习清单。
- review/daily_review_log.md：每日复盘日志。
- review/weekly_review.md：只在周复盘任务中更新。
- raw/protected/exam-reading-analysis/：历年阅读答案与解析受保护层。
- raw/reference_relations/writing-vocabulary-foundation/：可重建四层地基关系图。
- raw/reference_sources/exam_lexicon/current/：本机真题词频、词典义项和例句候选只读缓存；主统计按英语一／二正式分卷分别计数，旧统一卷另列。运行与范围见 `docs/exam-vocabulary.md`；原始下载、提取和检查报告留已核T9，不写个人学习状态。
- intake/packages/YYYY-MM-DD/PACKAGE_ID/：现行逐句完整会话、来源、附件、manifest 与 receipt 真源；本机正式前暂存。
- intake/events/YYYY-MM-DD/：历史 capture event 兼容证据；不可覆盖，不接收新学习，也不能补造成完整 package。
- intake/unit-captures/：当前独立学习单元的幂等绑定，只关联该次真实会话与起点、请求哈希和包号；新单元不依赖其他包或旧链。
- intake/segment-frontier/YYYY-MM-DD/THREAD_REF_SHA256.jsonl：历史 v2 的按线程 append-only continuation 真源；继续保留和兼容，不接管新独立单元。
- intake/segment-frontier/current.json：历史 v2 当前 token 投影；缺失只影响旧链恢复，不阻塞新独立包。
- intake/backlog/plans/CUTOFF_DATE/：canonical package backlog plan 与 plan SHA；默认覆盖所有不晚于 cutoff 的未可信正式终态 package。
- intake/backlog/gates/PLAN_ID/：completed、already_consumed、needs_user、failed、archive_pending 五类 global gate 快照；零 package 计划必须标记 NOOP，不得写成 COMPLETE。
- intake/legacy-package-evidence/YYYY-MM-DD/：仅用于 legacy event 显式迁移资格审计的权威完整会话证据 sidecar；普通 audit 不创建 sidecar 或 package。
- intake/views/YYYY-MM-DD/：按事件重建的快速入库 Markdown。
- intake/candidates/YYYY-MM-DD/：历史候选兼容投影；不接收新 package，不定义现行正式判断。
- intake/nightly/YYYY-MM-DD/：批次 manifest、typed actions、提交日志与可恢复事务。
- intake/sentence-support/objects/：正式 writer closeout 后生成的内容寻址逐句教学支持记录；不是真源，不替代完整会话。
- intake/sentence-support/current/index.json：单一原子 generation root；精确查询只读取当前 PASS receipt、至多 16 代确定性 pointer chain 和一个不超过 12 KiB 的 record，不扫描 Obsidian、T9 或完整索引。
- intake/sentence-support/generations/：不可变 lookup generation；普通批次只发布 touched sentence/source pointer，chain 达到上限时才压实，避免每晚重建全库。
- intake/receipts/sentence-support-preflight/YYYY-MM-DD/：formal dry-run 之后、apply 之前的不可变预检回执，绑定 exact proposal SHA、action set、manifest、current generation、completed subset 与 12 KiB record/16 KiB query 预算；writer transaction 和 closeout 必须回绑其路径与 SHA。
- intake/receipts/sentence-support/YYYY-MM-DD/：support proposal、writer closeout、前后 index SHA 和逐 package 结果的刷新回执。
- intake/receipts/capture/YYYY-MM-DD/：快速捕获与文章完成 receipt。
- intake/receipts/nightly/YYYY-MM-DD/：夜间 dry-run 与正式写入 receipt。
- intake/receipts/recovery/YYYY-MM-DD/：中断事务恢复 receipt。
- intake/personal-summary/：既有内容寻址教学摘要与明确教学偏好；普通讲解、快速保存均不写入。
- intake/memory/：可重建版本化记忆索引、反向依赖和正式收尾状态；日常运行留本机，冷审计报告按 T9 规则保存。

旧目录继续兼容。除非用户明确要求结构迁移，否则不重命名路径或字段。

## Authorization

默认只读正式学习数据的任务：

- 回答、解释、查询、诊断和计划。
- 普通 intake、候选筛选和词汇导出。
- selector、关系图构建或 verify-only。
- lint、Dashboard 汇总和第二大脑候选同步。

允许写入的任务：

- 当前 intake 可以写被点名的 raw、索引、practice-safe 文章页和候选区。
- 明确正式入库可以写被点名的 master_bank 条目。
- 明确句式入库可以写 sentence_patterns。
- 明确掌握维护且证据充分时可以写 mastered_items。
- 明确每日、明日或周复盘任务可以写对应 review 文件。
- “开始英语正式入库”以上海当前日为 cutoff；显式日期命令以该日为 cutoff。两者允许确定性 writer 逐日应用 plan 中通过门禁的安全 action，并复用 freeze-nightly、apply-nightly、refresh-sentence-support 和 archive-nightly，不跨日 freeze。歧义项保留 needs_user。run-backlog CLI 仍需显式 --apply --authorization PLAN_ID；默认调用和 --no-persist summary 都完全只读。
- 新正式批次只允许 english_nightly_manifest_v3；v3 必须绑定 postformal_contract_version、history scope，并要求 sentence_support closure。v2 只读兼容历史 closeout，不允许新 apply。package 只有在 writer closeout、sentence-support generation/refresh receipt、所需 personal_summary/memory_index closure、archive receipt、locator 重读、cleanup intent、archive pointer 与 cleanup receipt 全部验真后才能进入 completed 或 already_consumed。support 刷新失败保持 pending_component=support_refresh 并保留本地 package；恢复只补缺失链路，不重复 apply。历史批次不伪造新记忆回执。
- 新 capture 必须显式记录 source_kind 与 answer_exposure。只有 article/user_provided、无 question_id 且 answer_exposure=answer_free 的 sentence 才能进入普通 query；缺失、题目/选项/解析或 protected exposure 一律成为不可查询 sidecar。
- sentence-support 只缓存 package-bound 教学证据与 formal/SP ID locator，不缓存正式行的 meaning、state 或内容哈希。查询或导出需要正式值时按精确 ID 读取当前正式数据，避免旧句持有陈旧的正式语义副本。
- 记忆候选检索先按来源、单元和答案范围过滤，返回前再核对有效性。相似度不直接定义同一种错误、掌握度或答案授权；Basic Memory/QMD 只访问可重建的安全镜像，不修改原始 Capture 或正式文件。

写入正式数据前先验证来源、去重、字段和当前授权。普通生词、候选价值、系统生成例句或查询结果本身不提供写入授权。

## Reference sources

- 历年阅读 practice-safe 入口：wiki/reading/历年真题阅读总索引.md。
- 受保护答案入口：raw/protected/exam-reading-analysis/index.md。
- 大纲词汇入口：wiki/vocabulary/大纲词汇参考库.md。
- 作文审核白名单：wiki/writing/作文造句可用白名单.md。
- 四层地基关系图说明：wiki/relationships/作文-大纲词-错词关系图谱.md。

参考 ID 证明来源，不替代 master_bank ID 或 SP ID。未审核 OCR、pending、rejected 和 lexical_candidate 只用于定位。

## Task routes

- 新材料进入系统：wiki/workflows/ingest.md。
- 查询表达、句型、旧词或写作素材：wiki/workflows/query.md。
- 检查结构、来源和边界：wiki/workflows/lint.md。
- 系统生成例句：schema/reference_grounded_examples.md。
- 历年答案与解析：schema/protected_exam_analysis.md。
- 视频与 NotebookLM：schema/video_ingest_template.md。
- 完整会话 package、夜间正式编纂与 sentence-support：wiki/workflows/english-async-intake.md。

只读取当前路线需要的文件，不把所有索引和模板作为每次任务的固定前置。

## Automation boundary

可以自动执行：

- raw 登记、网页清洗、字幕分段和索引链接。
- practice-safe 语料、OCR 参考层和派生关系图的可重建输出。
- 候选提取、只读 selector、lint 报告和验证。
- 不可变完整会话 package、文章结束 A/B/C 输出、sentence-support 与只读 Dashboard 投影。
- 正式提交后的确定性 sentence-support 增量刷新和只读精确查询；刷新不调用第二个模型、不写正式数据。
- 已授权正式提交或摘要维护后的派生记忆更新、反向依赖和受管理页面刷新；失败保留 pending，不通过新模型自动填造语义。

需要明确任务授权：

- master_bank、mastered_items、sentence_patterns 和 review 写入。
- 既有正式文章学习记录的修改。
- 重复词合并、目录迁移、字段重命名或历史删除。

本地审阅者和只读协作者没有正式库写权限。审阅者提交类型化 formal action 与无写权限的 sentence-support proposal；确定性 writer 在精确批次授权、写前哈希、文件锁、提交日志和写后验证全部成立时执行正式写入。

## Stop and validation

- 来源字段缺失且会改变结果时，标为待确认并停止该写入。
- practice-safe 与受保护答案边界不清时，不写文章页答案，转 schema/protected_exam_analysis.md。
- 关系图或缓存过期时，重建并 verify-only；验证失败就停止。
- 正式写入未授权时，在候选结果处停止。
- 同一幂等键对应不同 payload、来源哈希漂移或正式文件写前哈希漂移时失败关闭，不覆盖旧事实，也不做部分无回执写入。
- writer 已提交但 sentence-support 刷新失败时，正式事实保持有效，状态为 FORMAL_COMMITTED_SUPPORT_PENDING；保留本地 package，只恢复 support，禁止重放 apply。
- writer 已提交但个人摘要或记忆索引未闭合时，状态为 FORMAL_COMMITTED_MEMORY_PENDING，按 personal_summary/memory_index 恢复；受影响的旧投影不能作为当前结论，正式事实不回滚，apply 不重放。
- 当前独立单元经过同父目录 staging 全包写入、重验、原子 rename、父目录 fsync 和 receipt v3 验证后即保存完成，返回本机回执。明确选择旧网页传输才输出原包 ZIP。重试只重开该单元，不读其他旧包。历史 v2 保留原 continuation 和 recover-segment-gate 恢复合同。
- 修改后运行当前层的最小结构、来源、哈希或零写入检查；未通过时不得声称完成。

## 当前学习状态与真实回流

`query-memory-context` 是教学和跨次历史查询入口：精确对象／点键优先，未知键时按当前范围作有界候选定位，返回适用证据、有效判断、来源、覆盖、冲突、待更新项和版本。同单元已读结果可复用；新键、已知正式更新或明确刷新才补读。`query-personal-summary` 保留兼容；`query-learning-context` 用于需要当前正式行的明确维护，不是每轮教学前置。

`as_of` 只限定学习发生时间，采用目前已核验的证据回看历史，不表示当时系统已知信息。旧记录晚导入不成为最新学习，未知时间不填造。历史视图不能把当前 teaching_hint 当作过去事实。`legacy_unclassified` 保留旧文本证据等级；结构迁移不等于语义复审。

`bank/learning_events.jsonl` 只有类型化 writer 在明确实际回流授权下创建；没有记录就保持不存在，不补造空学习历史。更正、替代或撤回须绑定具体旧对象和真实证据，并保留原件和历史；普通教学纠偏不自动撤回旧事件。来源／事件到摘要的反向依赖使受影响投影先失效再更新。正式提交、记忆更新和固定快照各自报告完成，恢复不重放 apply。

## 英语本地正式编纂与词表（2026-11-05）

普通快存使用当前会话的真实来源和本机独立 package。明确正式入库后，plan-local-intake 按原日期、包哈希、现有 hold 和实际提交状态冻结本地作者范围。author-local-day 提供完整原件定位和每包续写位置，汇编成稿后进入原生 support 预检、唯一 writer、个人摘要及归档收尾。网页导出仅用于用户明确指定的兼容任务；已收到的旧回包继续通过其原始 web_review_id 和精确 action 绑定接收。保留所有原始 Capture、原话、已有终态和可恢复事务。

词表通过 scripts/english_vocab_handoff.py --source-id ID 核对该文章全部正式终态和最新掌握情况，由当前会话直接交付。学习及正式编纂使用用户当前选定的模型。
