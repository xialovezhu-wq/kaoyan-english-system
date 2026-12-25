---
name: kaoyan-english-daily-intake-curation
description: 英语科代表按提交范围正式入库。阅读按原话核词句订正和待解问题，作文从实写与订正更新个人习惯、预测主题词和阅读配词模板。验回各项摘要后，按原学习日制作带双语句图、填空和详解的黑白主动回忆册，交本机奔图实际打印。兼办其他题型、获准的学习回流及旧待办。
---

<!-- codex-local-html:begin -->
本机 Codex 展示本科 HTML 时，沿原生入口提交本轮获准内容。新建、切换和同页讲解更新都用 `present`，选中目标标签并核对本轮修订及指定区块。单独展示已登记实体用 `codex_browser.present_html(subject="english", entity_key=原生标识)`。普通 HTML 成品传 `source`。省略 `mode` 时沿用本聊天对该页的显示选择。明确选择侧栏时用 `mode="sidebar"` 在当前聊天窗口打开或切回目标页，指定更新文字可传 `expected_text`。尚待宿主呈现时按 `panel_url` 补投，验回屏幕上的本轮内容。本人明确只要链接时才用 `mode="link"`，聊天使用 `chat_url`。 本轮指定的原生交付格式、应用或显示位置优先。
<!-- codex-local-html:end -->

# 英语正式入库

**每天分两次收件。** 用户交阅读会话就完整办理这次阅读的正式入库。核对原聊天全部学习消息、附件、整篇页和已有快存，复用原包，按[原消息边界](../kaoyan-english-reading-intake/references/conversation-package-contract.md)只补缺少的单元或后续原话。Codex 链接用原聊天的 `--session-id`，明确 `--end-line` 覆盖末条实质讲评。同篇正文、题干、选项和已授权讲评都在本批范围。用 `plan-local-intake --package-id 包`（多包重复传参）走下方原事务。另一半收到后，只对这次提交的作文、新题型、完形、翻译等单元办第二批。根据原件选择本科对应入口，混合会话按实际学习段划分。重复交件按原回执接续。

阅读的个人摘要发布时，依[当天阅读用于造句](../kaoyan-english-intensive-reading/references/reading-to-writing.md)审定词、搭配和句型，随同一批发布并从作文入口验回。大作文备课从[全书主题与预测](../kaoyan-english-intensive-reading/references/large-essay-themes.md)选题，再用这些当日表达。没有合适交集也照常完成阅读收尾。第一批立即可供后半天使用，同日新增的正式单元沿旧回执累计到当天反馈。

含短写的会话按[读后短写与原句改稿](../kaoyan-english-intensive-reading/references/reading-writing-v2.md)核课题、原稿和已见帮助，再交原 writer。教学读取与私有 MCP 各自保留作答条件。

**英语科代表 · 作文日终入库** 收到作文会话链接或“今天作文结束并入库”按[作文每日记忆](../kaoyan-english-intensive-reading/references/writing-daily-memory.md)的 receive --commit 补存并续至正式提交、个人摘要、索引与新读者验回。只下课先快存。大作文正式批沿同一 writer 将 theme_uses 对到本人原句、手稿、实际帮助与结果；逐条验回 theme_results、到期项目和仍待练写的讲义词或预测角度。含作文的批次逐包回看本人原话、首稿和实际改句。明确选定、改选、撤回、反复主动使用、提示后亲自采用各按原证据写入[个人作文习惯](../kaoyan-english-intensive-reading/references/writing-daily-memory.md#个人作文习惯)的 habit_choices，注明帮助及具体用法。单独的教师示范归备课资料。沿原 writer 回执更新 habits-current 和[个人模板取词库](../kaoyan-english-intensive-reading/references/large-essay-themes.md#按预测为个人模板取词)，从作文课前入口读回同一版本，并按本批场景核对实际变动。

**先按用户指定的范围收件。** 指定会话、文章或包时只取对应包。通查“开始英语正式入库”时，日期是截止日（`--cutoff-date`，默认上海当日），覆盖该日及以前尚未收口的包。明确只办该日才加 `--only-today`。单次真实作答回流按[学习回流](references/learning-backflow-contract.md)限定该事件。快存与日终编纂各有触发条件。

对 WRCOURSE- 来源沿[随课入库契约](../kaoyan-english-intensive-reading/references/writing-workspace.md)在本批 typed actions 中保留原稿、提示和真实修订。成功提交后按该契约 readback，原回执恢复未完成的后处理。

## 按原学习日编纂

在英语项目运行 `python3 scripts/english_learning_pipeline.py plan-local-intake`。**只查看**时加 `--no-persist`，已有清单则用 `run-backlog --plan <清单路径>` 预览 `would_freeze` 和 `would_resume`，到此为止。核对[清单](references/backlog-gate-contract.md)的 `plan_id`、`plan_canonical_sha256` 和逐日包范围，获准执行该清单才给 `run-backlog` 加 `--apply --authorization <plan_id>`。

暂存目录清空后，原提交仍可能缺句子支撑或记忆回执。清单核过这些欠项且范围内 `packages` 为空才报 `NOOP`。实际包数和旧事件审计中的 `user_removed` 数分开报告。按原 `study_date` 升序分日办理，逐包核对清单日期和指定范围，未决或损坏的包单列，继续处理独立项。

1. **先核已有提交。** 中断先查原事务和 journal，`recovery_required` 只恢复该事务。用 `validate-formal-receipt --writer-receipt <原回执>` 核对 `receipt_id`、`batch_id` 和包哈希。已提交的包（含 `PARTIAL` 中完成的部分）只补 `pending_component`，不重编或重跑 apply。缺 `support_refresh` 时用原 manifest、预检绑定的提案和 writer 回执刷新[句子支撑](references/sentence-support-contract.md)，核过索引版本与支撑审计再展示、归档。
2. **只冻结待编纂的包。** 用清单的 `local_review_id` 和该日 `pending` 包的精确 ID 运行 `freeze-nightly`。核读完整包、原始对话、附件与正式快照。用 `author-local-day` 依[动作合同](references/typed-actions-contract.md)编成逐包动作和句子支撑，作者判断与原始证据分别保留。
3. **新提交按批次授权。** 依[编纂与事务](references/nightly-curation-contract.md)对同一 manifest 和动作完成 dry-run 和支撑预检，获准写入后给 `apply-nightly` 传 `--support-preflight <预检回执> --apply --authorization <batch_id>`。唯一 writer 沿原 `formal.lock`、预哈希与幂等回执提交一次。

## 完成与读回

**先核整包的答案权限，再决定图片去向。** 受保护、权限不明或讲解包里的原题图也受保护。受保护的展示素材只放在 `raw/protected/conversation-assets`。仅答案安全且已绑定文章的练习素材可进入 `raw/articles/_display_assets`，其他仅归档。保持包内原件不变，页面只嵌入库内相对路径。核对展示回执和正式引用扫描，不能留下临时包或外盘绝对路径。

按[收口条件](references/backlog-gate-contract.md)分别核对已完成、已消费、待本人、失败和待归档的包，每包只计一次。归档回执与精确定位读回后，按原流程核对清理意向、指针和最终清理回执。中断就从原回执续办，分别报告本次新提交次数及尚欠的步骤。

**个人结论要能从同一篇、同一题步的本人原件读回。** 编纂时写清本人当时怎么理解或落笔、看过什么帮助、实际改了哪一点，以及下次要独立检查的动作。本人选择写法与评价教法分别取证。概览从现行摘要开始，遇到引句、稿次、冲突或后到的旧课再定点核原件。新回执按教学入口实际返回的观察、稿次与帮助条件验收。若中断，分别记下停在哪一步、哪个 writer 回执已提交、还有哪项读回待补。

作文查“最初怎么写、后来怎么改、现在用哪版”，按[正式稿次核对](references/nightly-curation-contract.md#作文稿次与个人结论)办理。三处依据各有去向才报齐全，缺哪一处就报哪一处。已入库的旧讲评后来找到同一句首稿时，按该合同在原回执下补证并核对稿次。词库整份换版时按引用的词条 ID 核新旧原行；词义、用法或本人更正有变化时沿原依据复核，已撤回的判断保留在历史中。

**阅读从本人原话反查到词句。** 按 `author-local-day` 给出的原话清单逐条核对，区分同次自改、提示后订正、看过答案后理解，以及讲过仍没分清。每个有据的后续表现都按对应的词或句法点、原学习单元和答案权限验回。遇到受保护的正文考点，依合同确认课堂锁定并在本机核原件。HTML 句图中的词义、首译引用与纠偏按当时修订进入自动比对；多题长消息按题、按句带上下文。已提交批补验走独立的只比对入口。字段、实际覆盖和恢复见[阅读自动比对与原话反查](references/reading-comparison-and-followups.md)。

**词和词组的助记摘要**。正式编纂阅读时，把本人首译、同回合实际提供的整篇 HTML 词块详情和后续原话对应起来。逐个提炼本次确有依据的词或最小词组，保留本句义、可借用的旧词或搭配、辨认线索、如何带回原句，以及是否有真实的后续运用。按[点词助记的编纂与读回](../kaoyan-english-intensive-reading/references/point-personal-summary.md#点词助记的编纂与读回)写入原有点摘要；发布后用精读的 teaching 查询按本批相关键读回这些内容。

原 writer 回执、支撑、受影响个人摘要与索引、本机教学验回、展示和归档均闭合后，按[输出合同](references/output-contract.md)回报实际结果，交付[当天反馈](references/evening-feedback.md)。缺层按[归档与恢复](references/archive-contract.md)保留原包和具体欠项。仅在用户明确要求时发布远程副本。

**正式入库后默认实际打印当天的主动回忆册。** 当天反馈 READY 后，在同一轮沿[纸质主动回忆](references/active-recall-paper.md)核当天原话、相关摘要和新收单元，制作一份可单独使用的黑白练习与详解，核对物理纸样并交奔图打印。每个完整英文句子都有英中词块、语法作用和关系箭头，每个空都能在另处按编号查到详解。作文按本人最后选定的骨架、讲义六方面和真实停点组题。首次收口打印本批，同日后续收件只补新增学习，重跑沿原打印回执。用户当次明确只看、只快存、只要 PDF 或暂缓打印时遵从当次范围。

点摘要按[既有证据字段](../kaoyan-english-intensive-reading/references/point-personal-summary.md)保留首译、提示、实际修订与未观察状态。材料辨识有疑义时再读[资料提取](references/material-preprocessing.md)。原始资料难以定位时用[机器路径](../kaoyan-english-intensive-reading/references/local-paths.md)。仅有当前任务的明确委派授权且确有需要时，才用[原生只读查询](references/native-luna-read-contract.md)。

文章页上的已讲、确认和浏览状态只描述展示进度。正式入库仍按原授权和真实单元，沿现有唯一 writer 提交。
