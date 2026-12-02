# 作文课后交会话与个人摘要

**默认在课后收件。** “今天学作文”由原 intensive-reading 的 start-today 读取正式偏好、有效作文点和已关联英语词句，按已排课程与真实停点开始。大作文先查[主题词、预测与跨日复练](large-essay-themes.md)，再从[当天阅读](reading-to-writing.md)取贴题用法。普通教学、资料屏开关、页面更新和读点击只使用上课所需状态。首稿、提问、反馈和改稿留在原生聊天。学习期间仅用户当次明确要求“先保存这份原稿”时提前保存。已有快存仍归同一原始消息与作答。

## 个人作文习惯

课前和讲评直接取英语库 `intake/writing-sessions/habits-current.json`，用 `memory habits --query 排序` 等关键词筛选场景。追查该习惯的原话时加 --evidence，仅读命中的依据。需要个人旧错时从原生 query-memory-context 按知识点或历史单元查询 SQLite，首稿、反馈和实际修订按命中的原件定位。Markdown 仅作已有展示副本。它按单词、词组、模板和其他写作习惯，列出写什么、本人选用的形式和适用条件。每日作文摘要保留稿件和表现；通用 `teaching-preferences.md` 只管怎样教。复用既有选择时按具体义项、词性、句子功能和体裁判断。课前可用 `english_writing.py memory habits` 查看整页当前条目。独立作答按原有答案权限呈现题面。

收到本人明确的“记住、以后就用”时，可在当轮用 `memory choose --input -` 落到这份摘要。输入为 `{"choices":[...]}`，本聊天自动绑定真实会话，另一聊天用原 `--link`。每项填写 `kind`（word、phrase、template、usage；委托选练用 coached，实际练用用 practiced）、稳定的中文 `slot`（具体使用场景）、`expression`、`usage` 和 `confirmation`。原话锚点含 `message_id` 和逐字 `quote`，重复引文加实际字符 `offset`。本人说“这个、候选一、这两个”时另填 `reference`，绑定所指的英文或候选原消息。包内正式复核沿同形字段，跨包定位再加 `package_id`。按本人点名的场景逐项查原话。本人请教练选且随后练过的，列“本人委托选练”；有实际首稿或订正支撑的常用表达，列“实际练用与订正”，注明提示和仍要核对的部分。这两类不要求本人再说一遍“记住”。只在讲义出现的候选按资料说明。批改时本人固定选择优先。用户把已选形式换掉时沿同一 kind 和 slot 写新选择；保留并用的多个表达时写清当前组合。明确撤回用 `action=withdraw` 和本人原话。选择事件不计成绩。

每个学习日正式办理作文入库，都在同一份《个人作文习惯》上累计。先逐场核读当天本人原话、原稿、订正和实际采纳的写法，按真实会话清点本人选定、改选或撤回的词、搭配和模板，以及本人反复使用或亲自订正后愿意继续使用的常用表达。把前者归入本人选择，把实际练用的词句按证据归入「实际练用与订正」，注明有无提示。仅在教练示范或讲义中出现的表达留作资料。新选的写法增补到对应场景，已有选择按本次证据复核，明确改选才替换。单次误写保留在每日作文反馈中，后续改稿优先用习惯摘要纠正该处。coverage 会带入已即时记住、且确认原话命中本包的选择。再按原消息逐项清点本次真正选定、改选和撤回的写法，填入已有 `writing_review.habit_choices`。纯选择消息标 `habit_choice`。若单元仅有这次选择，原 writer 用适用作文点的 `stage=preference`、`outcome=unresolved` 记录选择事实，计作品与掌握时沿原作答证据口径。同一消息另有作品观察时按其作品证据处理，并保留选择引句。确无新选择填空列表。已有即时记录沿同一原消息对账。原 writer 提交后，只对 completed 的作文包更新专用摘要，核对本机课前读取和该批 `writing_habits` 回执。迟到的旧课按本人作出选择的时间归位。发布或验回失败沿原回执补后处理。旧 WRCOURSE 原课包可在原作者稿附 coverage 返回的 legacy-writing-habits/1 审阅，沿用 habit_choices 字段；需辨认旧宿主时填可与包清单哈希核对的原 Codex 会话 ID。

作文正式提交前，回看本批逐条对话中的首稿、本人改句和反馈前后的帮助，提炼可跨题复用的写法。明确选择和改选沿原 kind、slot 审阅。反复使用与提示后亲自写出的订正进 practiced，在 usage 写明哪次、练到了词块还是整句及实际帮助。只有讲义或教练给出的写法留在备课资料。按原句核预测方向、讲义词及阅读常见部分。能明确用于某个场景时，在原 habit_choices 加可选的 applies_to，列对应的预测 ID 或讲义词条 ID，在 usage 说明怎么用。这个关联供下次取词。本人实际写过哪个主题，仍按 theme_uses 单独取证。

作文 writer 完成后，与 habits-current 同步更新 templates-current 及《个人作文模板》。沿原批的新读者验回 writing_habits.template_bank。用 `themes bank --query 场景` 对照本次实际增加、更新或撤回的写法，再按相关预测核自己的表达和阅读配词。回看旧对话是为更新当前模板，旧的选择、作答和帮助证据保留原时间。阅读批继续审 writing_reuse，作文取词按原篇、原单元和当前有效版本读取。

## 下课与收件

“今天作文结束并入库”，或用户在英语科代表的作文日终入口粘贴学习会话链接，授权本课正式收尾。只说下课时可先按完整课节封存，用同一入口的 --capture-only。课后还有实质讲评就先发送讲评，待原文落盘；会话最后的事务状态单独简报。

以下是英语教练和科代表的内部操作，用户只要交链接或说下课口令。命令入口为英语项目 `python3 scripts/english_writing.py memory`。

1. 本聊天运行 `receive --commit`，收另一聊天则运行 `receive --link 完整链接 --commit`。先核绑定的宿主、会话、全文与附件。Codex 从本机实际日志取原文，T3 核本机环境与原生绑定。ChatGPT 分享须取得完整当前分支；私有或缺原件的分享可以用 `--export 原始JSON或ZIP`。缺的若只是附件，只索取相应附件或含它的原始导出。待补时保留已取得原件。
2. 收到 `scope_review_required`，科代表在本任务用 `inspect --link 链接 --full` 核读整场原始消息，长课用 --limit 和 --offset 连续读至 eof，清点消息与原附件；自行划定课节，用 `receive --link 链接 --units 文件 --commit` 续办。文件为 units 数组。有本机资料屏的课可用 first、last 和返回的 display_attempt_id 取回当时的课件、来源与展示阶段。其他新单元传 first、last、task_id、prompt、origin；题图或课件传 attachments。既有单元复用返回的 attempt_id 和这次的 last。逐条辨别原稿、追问、实际修订等；stages 可绑定消息 ID 与 first_draft、question、revision、adoption、transfer、preference 或 acknowledgment。另一题的迁移需核前一份作品，可以传前次 attempt_id、包含该作品的 package_id 或同批上一课节的 transfer_from_first。原话摘要、OCR 和助手示范均保留出处。手写及转写的判断须绑定实际可核的原件。只在用户明确要求提前保存时，才用 `begin --save-now --input 文件` 或 `checkpoint --save-now`。
3. 按宿主、会话和原消息 ID 复用已封存内容。新消息走补充包；同一消息文本或附件改变时另封版本，保留前一包、原句及字节哈希。旧导出重交仍沿其已存版本。作答次数按真实作品的 attempt 去重；快存包、反馈和稿件版本分别计数。缺可靠修改时间时保留原件和时间不确定性。课后待审观察带原消息身份和哈希，正式采用再写技能点。
4. `author_required` 是科代表的待办。按原 sources_path 核全文、附件及当前英语正式资料。运行 `coverage --package-id 包`，对每条原消息填 observed、feedback、reference、no_new_point 或 unresolved 和具体依据；候选逐条 accepted、declined 或 held，并附依据。真正有价值的反馈用 `feedback --package-id 包 --input 文件` 核对后放入 writing_review.feedback_reviews。输入 point_key、original、feedback、revision、result、reason。每个引句填 package_id、message_id 和 quote；重复的引句加精确字符 offset。手写引句改用已核的 attachment_sha256 和 checked_original。result 只取 addressed、partial、missed、no_revision；没有实际改句时 revision 填 null。单纯示范可以标为 reference。
5. 用 `action --input 文件` 生成真实用户观察的原生 typed action。按证据传 package_id、message_id、point_key、stage、outcome、hint_dependence、finding、next_check，酌情补 method、feedback、shared_keys 和正式 ID。可用 submission 区分提交文本、手写、语音转写、OCR 与复制。经提示改对记为提示后修订。开放新情境的判定沿[短写证据合同](reading-writing-v2.md)，把题面、相邻指令、资料屏、答案帮助、首次提交和目标结果核齐。旧记录缺项留待核。大作文逐项核对讲义和预测 ID，在同一动作填 [theme_uses 和本人作答证据](large-essay-themes.md#快存正式入库与下次选题)。从本批 theme_results 和下次练习入口核回。新词、搭配及句法沿原动作编写，相应共享词句摘要走 writing_review.shared_memory。原资料与点击只作参考证据。
6. 按原 author-local-day 文档把动作、支撑和 writing_review 放入本次 decisions_dir。支撑可从 writing_author.protected_support(package_root) 生成。继续同一 receive --commit，完成原有语义审阅、dry-run、支撑预检、唯一 writer、按原学习日归档及新读者验回。超时或后处理失败按原回执补欠项。课堂晚到的新消息单独补办。仅保存时停在 capture-only。

## 查看与下次开课

查某次作品的具体判断，用 `context --phase after_attempt --key 技能点 --source 来源 --unit 课节` 读该次作答和下一次检查。问首稿、改稿和现在选哪版时，按[科代表的稿次核对](../../kaoyan-english-daily-intake-curation/references/nightly-curation-contract.md#作文稿次与个人结论)读取原句、改句和本人确认。只找到了其中几项，就逐项给出能核实的内容。若获准把后来找回的同一句首稿补进已收口的讲评，沿同一稿次合同的原回执补证入口办理。

本机英语库 `wiki/writing/个人作文学习摘要.md` 链接各日 `wiki/writing/每日作文摘要/YYYY-MM-DD.md`。日期页可查看反馈所指原句、助手原话、本人实际改句、是否解决及原因。课前统一查询只给已核教学信息；缺正式作文观察或有派生欠项时，recent_captures 可以定位今、昨已有原包，标明快存状态。题面保护随本次任务。仅在需要时按 `context --key writing_skill:reader_action` 或 --shared、--source、--unit 追到具体已授权记录。
