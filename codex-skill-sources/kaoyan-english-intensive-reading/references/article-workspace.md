# 整篇精读的外屏入口

实时精读先在 Redmi 同篇标签打开并定位到本轮讲解。使用顶部「题干 / A / B / C / D」及当前项原生双语关系图。每项保留英文原文、自然译文及相应的「这次翻译要补的地方」，讲解要点沿原图补充区。一次讲多项时同补丁提交，打开时定位当前项，其余项归各自题签。聊天词块链接可直接切换同篇详情。

原句、主图词块、词块详解标题、词义对照、词典和例句里的单个英文词接原生 `lookup-word`。鼠标移到词上可见可点提示，单击立即显示词卡并朗读实际词形。维护后用同篇 HTML 实测普通原词和图中词块，确认实际调用词卡并取得语音开始或完成回执。聊天词块本身仍用于切换详情。

```sh
python3 "${CODEX_HOME:-$HOME/.codex}/skills/kaoyan-english-intensive-reading/scripts/english_skill.py" run english_article.py apply --mode present
```

此命令的标准输入是一个 JSON 对象。实时讲解用 `--mode present` 并带本聊天的 `--inline-root`。题项补丁设置 `active_unit_id`、`active_tab`，阅读页自动选中并滚到讲解区。讲多项时一次提交所问项目，每个题签各有一张双语关系图。未指定起始项时开在题干，若本轮只问选项则开在所问项。本轮讲给本人看的更新一律选中同篇标签并定位当前项。明确只需后台备课或保存时用 `update_only`。`display.chat_link` 是同篇的回看入口。

## 开始、恢复和新作答

- 已编目材料传 `{"operation":"open","entity_key":"已核原生来源或别名","active_unit_id":"S01","originals":["S01"],"operation_id":"本次开始的稳定ID"}`。已获准呈现整篇原文时用 `"originals":"article"`。返回规范来源 ID。同篇同版同一学习 attempt 的追问沿当前回执；恢复已存在的文章不会自动扩充原文权限。
- 尚未编目时用 `original_message:{"message_id":"实际用户消息ID","quote":"获准的逐字文章原文"}` 代替 entity_key。服务派生 TEMP 身份，保留原消息映射。明确归并已编目材料时，用 map_catalog 带当前 scope、expected_revision、catalog_source_id、catalog_source_version 和逐句 unit_mapping。逐句原文哈希吻合才登记映射，新文章单独按答前范围开始。消息 ID 没有出现在聊天界面时，用原生 `capture_current_english.py prepare` 的真实消息行定位（没有 Capture 写入）。当前回合可用 `english_article.py witness` 得到当前用户消息的原生 ID，不返回正文。
- `english_article.py status 实体ID` 读现有 scope 和 revision。`source 实体ID` 读当前正规来源哈希及段句号。开始新的独立作答、换学习会话或来源换版时，先 `operation=reset`，传旧回执的三个作用域字段、expected_revision、当前核得的 new_source_version 和本轮原文范围。得到新的 protected attempt 再投送；原提交仍可在其旧身份下审计。来源失配时先停止使用旧页。
- 同一操作丢回执时保留原 operation_id 和输入，不要换 ID 重放。scope_expired 先读状态和来源；revision_conflict 先读回当前版本，再核对确实要补的区块。后台生成不切页。已打开的文章页自动订阅已提交的新版本并更新原句区，断线后补读当前安全投影；正文后台追加无需手动刷新；题干和选项按上面的自动定位规则呈现。要只重试窗口呈现，用 `present --mode present` 从 stdin 传已保存回执的元数据、operation_id；只在明确前台请求时调用。

## 普通单句的准备和验回

1. **合并准备。** 复用已核同篇原句、范围和上一份有效回执。同篇已打开且已知句号时，缺少原句、范围或本轮消息 ID 就用一次 `english_article.py prepare-sentence ENTITY S01`，同时返回原句、学习阶段、版本和真实消息 ID。断点已知时，把需要的精确 `--key word:词条` 合在该次读取。只有必须复用已核词典或历史观察时才加 `--diagram-vocab '词条|原词形'` 和 `--context`，再把返回的 `context_path` 交给图。断点须见原句才能确定时，先给一句已核纠偏，再按实际缺项定点查一次。真实误译用本轮消息的逐字摘录，保留原有换行和标点。
2. **写最小完整句图。** 新句一次补齐 `first_attempt` 或 `direct_request`、决定理解的双语主图和必要的解释。词汇纠偏写在所属节点的 `vocabulary`，结构偏差写 `reading_points`。普通新句首轮复用已有、已核的合适对照，现场另查并绘制的旧例留到确需展开时补。已有图的同句局部追问用原 `unit` 和 `--block-id`，只补本轮解释或词义。原图关系需要纠正时才更新对应图块。
3. **一次提交并用同份回执交付。** 实时教学用 `apply --mode present --inline-root …`。让提交命令优先在同一次调用等完，可把命令等待时长设为约 5 秒。仍返回会话 ID 时，沿该会话取回原回执。核对返回修订及 `rendered`、`placed` 和 `reading_feedback_check` 后直接发回 `visualize_reference`。纠偏 `pass` 表示提交的词条都已显示原词、原译和语境义，`not_applicable` 适用于本轮没有首译词条。只有 `incomplete` 或展示、定位失败时按回执补查具体缺项；语义完整性在提交前核对。

## 一轮补丁

维护词块交互后更新已打开的学习页，在同一 scope 的 patch 中按 unit 和当前完整 block_id 提交 role=refresh_figure。入口仅从现有句图取回已经核过的展示数据，使用新版模板重绘；保留已有读法、词义、授权范围和原版回执。正常讲新句沿下方教学入口。

用户要求更新已讲词的历年义项时，给这一次 refresh_figure 增加 refresh_exam_dictionary=true。可随 change 传经本机原句核过的 exam_usages。新提交的词块直接使用同一真题词典。

可视化讲解用同一次 apply 提交语义图并取回聊天图。CHAT_VISUAL_DIR 取本聊天环境给出的可视化目录绝对路径。

```sh
python3 "${CODEX_HOME:-$HOME/.codex}/skills/kaoyan-english-intensive-reading/scripts/english_skill.py" run english_article.py apply --mode present --inline-root "$CHAT_VISUAL_DIR"
```

所有阅读精读讲解的聊天最终回复只放回执中的 visualize_reference。图内依次显示获准的完整原句、整句译文以及关系图，保留双语词块、语法角色和关系箭头。同篇入口也在图内。完整讲解和词块详情留在同篇页。按本轮需要把拆读步骤、判断、依据和辨析一并作为 explanation 或 structure 区块提交；可用空行分段和句内粗体。普通句按 active_unit_id 选图；同句有多张图时用 --block-id 选本轮的双语关系图。题目按 STEM/A/B/C/D 保留已讲标签。只讲一项就提交该项；一次讲多项可用补丁的 active_tab 指定首次选中项，默认选题干或本次第一项。回看时 --tab 可指定聊天图中的标签。外屏题签就在图上方。“本篇词语”可点原词跳回原句或选项，并展开相应词块。

页面已经 `saved` 但切页、渲染或定位失败时，保持原 revision。用原回执调用 `present --mode present` 补投。若登记实例不在线，先经全局登记入口检查恢复条件，成功后补投该版本。实例仍不可用时如实说明已保存、已服务、实际渲染和定位四项状态，并保留本轮同范围的讲解。

```json
{
  "operation":"patch","operation_id":"r1-s01","entity_key":"返回的实体ID",
  "source_version":"返回值","attempt_id":"返回值","access_epoch":"返回值","expected_revision":1,
  "active_unit_id":"S01",
  "changes":[
    {"unit":"S01","role":"first_attempt","evidence":{"message_id":"本轮真实ID","quote":"逐字首译"}},
    {"unit":"S01","role":"explanation","block_id":"purpose","text":"本轮已核的目的关系"},
    {"unit":"S01","role":"figure","kind":"diagram","data":{"sentence":"此处填已核英文原句","translation":"自然译文","rows":[[["focus","与原句一致的重点片段","本句义","语法角色"]]]}}
  ]
}
```

一个回合同步补多句时，各 change 写自己的 unit，最后的 active_unit_id 指向当前讲解句。仅定位用 focus。回看追问用原 unit，已有模型区块取同一 block_id 更正或补充，新知识点取新 block_id。同一作用域里的其他句不重建。开启新原文范围时附 originals 数组。先逐项人工检查所写语义只回应当前获准句／词，服务再按角色、阶段和来源裁剪输出。

- 原文来自原生备读；答前只显示获准原文。first_attempt 从当前学习 attempt 的真实用户消息取逐字引句，保留错误。提示依赖默认为 not_observed。明确知道是转录时传 transcribed=true；后来用户指出转录存疑时追加 transcript_note 和实际引句。修正转录用 revision 与 reason=transcription_correction，保留旧文字。
- 直接讲解先提交 direct_request 和真实 evidence，extent 取 point 或 sentence。只问词义时用 role=vocabulary、text 和 diagram；diagram.sentence 填所问词或词组在原句中的精确片段，translation 和 rows 只解释该片段。explanation、translation、hint、structure、vocabulary 是助手撰写的当前区块。revision 的 reason=prompted 还须提交中间实际助手提示的 hint 消息 ID 和引句。acknowledgment 记录用户的实际确认，“懂了”不能充当复译。
- comparison 的 suggestions 沿 [表达对照](expression-comparison.md) 原合同，服务用原 source、首译和原生校验生成。需要下一轮选择时沿 expression-selection 的真实聊天回执。生成建议不会登记学习表现。
- 结构图用 figure，kind=diagram，data 传[双语句图](sentence-diagram.md)的 rows／edges。已审核句图用 kind=reviewed；kind=word 用原 word-focus 配置；kind=tense 用当前 cases；kind=concordance 用当前短语。简短讲解也可只画相关词块与语法关系。
- 词语在所属节点的 vocabulary 填 source_form、context_meaning、user_translation（逐字摘录）、issue 和 sense_cue。系统从首译或当前题项语言请求核对原话，在同句图和全篇“本篇词语”保留对应关系。补前一轮漏图或承接后续复译时，给 change 增加 reading_evidence（原读法的 message_id 和 quote），本轮展示请求的 evidence 仍引用当前用户。只讲词义、没有真实误译或疑问读法时用 language_reference。
- 确有结构误读或成分漏译时，在同一个 change 的 reading_points 传 node（现有图节点 ID）、kind（structure 或 omission）、span（包含该词块的原文片段）、quote（真实译法的逐字摘录）和 correction（应补的关系及理由）。这五项按本轮 reading_evidence 或首译核对，在图旁直接显示。词汇对照自动取已经核对的 vocabulary。单纯点过词块或尚未给出译文的句子保持原证据范围。
- 题目用原生 Q 号。语言追问传 question_language、tab、当前请求的 evidence、该项的 text 和 diagram。逐项首译、词义确认和“没读懂”均可用真实引句；只记录首答时走 question_attempt。核对答案前先确认同篇的当前题，刚从正文切回时沿现有 focus 入口定位到该题。完整答案仍须同篇同题明示授权，使用 question_request、unlocked_question、完整请求的 evidence 和对应 permission。完整 review 获准后沿原 review_figure 入口。收紧保护时用 protect 撤销本题旧范围。
- 用户用「A. 什么空白的许诺」这样带选项字母的中文短译逐项求助时，仍走 question_language。每项引用带字母的原样短译作为 evidence，把本轮获准讲解的题干与选项一次提交。成功后聊天只交付内嵌图，同篇稳定链接位于图内。
- 仅当请求完整保存真实学习单元时调用原 Capture；原对话、原图和已提供给该单元的页面修订按原边界封存。正式入库沿唯一 writer。显示 revision、打开状态、复制和浏览均不写评分、掌握或学习事件。

分开读取回执的 saved／served／rendered／placed。只有实机检查通过才说已在 Redmi 显示。需要暂时停止外屏调用时用 `english_article.py disable`，仍可给同一安全链接。恢复投送用 enable。
