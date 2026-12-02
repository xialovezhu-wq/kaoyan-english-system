# 随课作文资料屏与正式收尾

作文当前快存、课前读取和科代表交链接收尾以[作文每日记忆](writing-daily-memory.md)为准。已有旧版整课 Capture 可复用。


契约版本为 english-read-write/1。本科入口为 scripts/english_writing.py，可通过已安装的 english_skill.py run english_writing.py 调用。

这个版本借鉴执行单已核的三种结构。Anki 的 note/cards 对应用同一语言资产分方向练习。Readest 的上下文记录对应原句、义项、来源哈希及物理页或原生句号。LanguageTool 的位置与替换结构对应绑定首稿哈希的 offset、length、原话、提示与实际改稿。上游固定提交分别为 a78c31d、86a0ad8、462361e。契约在本机执行，每个单元的 writer 回执保留版本、语言资产、来源和观察方向。

## 课程决定进度

用户按老师的课程学习。未开课时只准备资料。需要看屏时调用 preview，默认显示资料目录和待开课。课程开始或用户指定当前小节时再 open。PDF 模式沿用户实际上的课定位相应页，视频与时间缺失留空。目录、已备好的七个专题、自拟练习和视频播放结束都不能推进课次。用户另外明确要独立练习时沿原作文带练入口。

## 改写前核真题

每次给作文改句或新的替换说法前，按当轮要表达的意思，在英语仓库实际查同义候选的真题正文。用现有的作文入口把候选放在一次查询中。

```sh
python3 scripts/english_writing.py common reading \
  --item 'the original approach' \
  --item 'stick with' \
  --item 'stick with the same approach'
```

1. 先保留本人原句中写准的部分。对需要改的部分，查本人已用说法、合适的真题候选和实际要写的整组。语法改写也查改动所涉及的句型片段或搭配。
2. 读回 `source_paragraphs` 的真实正文，核对意义、语法位置和语体。候选只要保住关键信息和本题关系，就按开头的[同义替换规则](../SKILL.md#顶格规则--作文同义替换按英一阅读频次选)选同用法中频次最高的一项。先比整组原样次数，再看可归并词形的同用法次数和覆盖篇数。把词形总命中数和同义用例次数分开。
3. 改句卡注明采用表达的原样次数和至少一处可对照的年份、篇号、段落，含词形变化的次数另标。标作「真题常见」至少要有同义用例 3 次、覆盖 2 篇。整组原样未命中时，按同用法次数选择已核实的最高频核心搭配，再接本题对象。分别注明核心出处和整组 0 次。正文暂不可用时按实际状态写「未核实」。

例如描述“沿用原有办法”时，在使用者的已登记阅读语料中核对表达与语境。分别给出连续词组的原样频次、可归并词形的频次及来源。

### 模板等价核对与阅读复盘

在主题词、六大方面和预测练句中，用 `themes bank` 返回的现行表达和正文出处制作词卡。原文语义相近而范围更窄时，把适用条件写在同一张卡上。

选模板时以本人当前要表达的意思作比较单位，例如结尾总括、补充另一方的措施、说明具体结果、报出两项的占比。同一个中文功能可对应多个候选，选择一个主背版即可。全套复核从活动模板和实际课件取清单，逐项记录采用、保留或限条件使用，并说明判断依据。

用上述 `common reading` 查原块、候选、最后真正采用的整组及它的核心搭配。加 `--all-contexts` 会返回全部命中段落。判断「常见」看当前义项和位置是否至少 3 次且覆盖至少 2 篇；低于该口径的写作「真题有原例」。序列词另核是否句首并列、是否同段成对。原样计数、含词形变化的计数、组成词计数、同功能命中分别标示；带空位的整句属于按题组写，只给能够连续核对的固定部分报原样次数。材料语料保持英一阅读 A 正文，作文题图的卷年另列。

把真题短片段、该处中文意思、本人作文里的对应位置放在同一张学习卡。优先取能够唤起本人已有阅读的原文。来源尚未学过时当作新接触；同一词组若在原文中是另一义，作为读法对照。用户要看可替换词时，聊天给词块、中文和精确频次，完整新模板及例句仍走双屏。已获准的改选沿相同 kind 和 slot 写入《个人作文习惯》，注明教练据真题筛选；核回课前入口后作为后续备课依据。

## 作文资料竖屏

### 双屏讲解与订正

每轮进入作文讲解先应用 [Skill 顶格规则](../SKILL.md#顶格规则--作文讲解默认双屏联动)。用当前作文、原稿版本和本轮授权内容绑定下列两页。

- **Redmi 27 NU 主稿页。** 充分使用宽屏，左侧约六成是紧凑的句图，右侧约四成固定显示完整原稿，两栏可独立滚动。缩短图行、卡片之间的留白，给长词块留足宽度，保留英文、中文、语法角色、箭头和可点击关系。右栏完整呈现原始段落与标点，只有实际错处加红色下划线。原稿版本明确标示，可在首稿和重写之间切换。没有本人原稿时，明确标示已获准的练习材料或讲义原文。
- **实体右侧 F27B51U PRO 订正页。** 当前选中项依次显示原写、改成什么、为什么这样改。点 Redmi 右栏的红线，由同一纠错标识定位左栏对应句图，同时把精确的原写、改法和原因交给实体右屏。只移动左栏阅读区，固定右栏原稿和其滚动位置，保留主屏焦点。用同一份讲评更新左右页面。
- **Codex 聊天与题图。** 聊天给中文任务、必要的中英词条和简短判断。完整英文原句、改句、示范与组句拆解在获准的两页呈现。出新题或换题图时，用 `open_in_codex` 的 `placement="right"` 在当前聊天侧栏选中实际题图并读回可见内容。排队时先定位当前聊天并显示面板，直到本题图可见或取得具体失败原因。OpenDisplay 横屏沿用聊天与打字。

**写入和关联。** 先沿原生作文入口提交本轮数据。多句讲评按原稿顺序逐句提交。每个已讲的句子（含写对的句子）占一项 `notes[]`，用 `notes[].diagram` 保存[双语句图的 rows 与 edges](sentence-diagram.md#最小句子数据)，并提交 `title` 和短 `body`。从当前原生回执按句取 figure。嵌入同一 HTML 时，每一处的图根和数据脚本必须有本页唯一且成对的 ID。已有资产的 ID 重复时，沿原入口重生成，或在嵌入时按卡片同步改名。用 `original_text` 保留原文，用 `corrections` 逐处绑定原写、正解与理由。重复片段用从零起算的 Unicode 码点 `offset` 定位。每条理由帮助本人看清实际错误和下一次自查的线索，同时保留写对的部分。两页用当前课节、原稿版本、句图和同一个纠错标识关联。复用现有句图与同源订正，右页从该份原稿讲评读取当前说明。同题后续补充沿原页更新两处，保持当前阅读位置和输入焦点。发布前核实原稿及句图均来自本轮获准范围。

**显示和验回。** 经 `codex_browser` 或 `ready.json` 的登记入口复用当前作文的两页标签和已登记屏幕。第一次呈现、换稿或变更联动时，在实际页面点选不同句的红线，核实 Redmi 左栏定位到正确句图、右栏原文滚动位置保持、实体右屏的三项文字对应；只有一处错时点该处。日常补讲检查本轮改动和既有选中项。页面保存、服务、实际渲染及屏幕放置按证据分别判断。两页已保存但有一屏不可用时，以当前可读的页面和已获准讲解继续，并说明具体设备或窗口状态。

验证双屏时，使用本机授权的主稿页和订正页。用 `scripts/english_writing_review.py start 主稿HTML 订正HTML` 恢复同一对页面，核对逐句双语图、原稿定位、错处联动与点击发音。

### 作文随课材料与显示恢复

普通随课资料仍可用 `english_writing.py resume` 或登记实体入口恢复。需摆放聊天窗时使用已核实的 `--chat-title` 或整数 `--chat-id`，同名时两者都传。该课已绑定播放器时可用 `--video-id`。遇到窗口占用时先从 `writing_argv status` 核对实体与目标屏，再恢复当前作文本课的两页。普通随课的摆放回执可用 `checks.rendered`、`checks.placed`、`on_screen` 和 `display_id` 核验实际屏幕；双屏纠错按上段回读联动。

### 模板与例句逐句展示

作文双屏上的英文点击处下方显示英一阅读 A 正文的原样次数和命中年份。点词块里的一个词时，同时列该词和整块的次数，逐年分别列出实际命中次数。查义和朗读继续沿原入口。

给本人看作文模板、示范、整句订正或多句例子时，每句用一张原生双语句图，按本人确认的版式从上到下展示。

1. 顶部显示完整英文句或带空位的完整模板，然后给整句中文意思。题目仍由本人实写时保留模板空位。
2. 图中各英文词块按原句顺序排，每个词块下面对齐中文和本句语法作用。用带方向的箭头标出搭配、修饰、并列、指代或承接。保留原生点击、查义与朗读。
3. 一段里的模板逐句编号。例子的连续两句各自显示并注明它们属于同一个理由。中文练习指令与词表用原有方式配在相应图下。更新后逐句检查实际打开的原课页。每张卡内有且只有本句的完整英文和中文，各显示一次，下面有属于本句的词块和箭头。多句讲评同时核对第二句至末句已渲染，点后续句红线验回相应左栏句图和实体右屏。

**单击一个英文词，同时查义和朗读。** 作文 HTML 的讲解正文、双语句图、原稿、逐项对照和已展开理由中的英文都可点，保留所点词形。全部沿作文页的 `lookup-word` 调用本机 `selectionTranslator.studyWord`。原稿下划线按上文联动两页。对照栏、句图和说明里的英文词继续沿已接入的原生查词朗读能力。点一次即在鼠标旁打开原有词卡，空间允许时显示在词下方，并按既有语音偏好朗读一次。词卡显示中文释义和可用词性，Esc 收起。查询限定在当前卡片的公开内容及当前授权版本。批改版式变更、用户反馈异常或修复后，在同一实际页面实点受影响位置，尤其是原句和修改栏。核对弹卡、中文释义、朗读状态与下划线解释；涉及嵌入句图时也点句图中的词。物理出声以实际听取为准。日常同版讲解沿用已经核实的交互。

## 2026 年考前日程

日期、当天任务和整篇起写日取英语库 `learning/writing-course-2027/考前逐日计划.json`。用 `scripts/english_writing.py today` 按上海日期读取。跟课按大作文 1–11 节、小作文 1–7 节的顺序。用 study_course 续课堂，resume_course 和 last_bookmark 只用来定位视频。本人明确说看完或暂停时才按原话写观看书签。

“开始今天的英语”先读 first_task、readings、reading_count 和 reading_question_count。单篇走原整篇入口，两篇按序各收五题首答和逐题授权。仅要求计划时直接给当日任务。开始当天作文用 start-today，已有当前课作答就从真实断点接，按 practice_target 在老师本节的结构内练习。

writing_day 表示课堂日历。视频按本人实际学到的课节续接。本人明确说看完整套大作文或小作文时，用现有 bookmark 分别对相应末节 B11 或 S07 传 watched、--playlist-complete 和本人完成原话。若同一句确认两套都已看完，可对两套复用这句。仅看完一节时只记该节书签。逐节已有看完记录也可核实整套完成。

本轮 essay_start_rule 为 after_course。两套视频都实际学完以后，start-today 首次取出整篇题面才确定 practice_starts。若结课当天想开始，可以当天开练。结课前的 today 和 start-today 均接作文课。正式实写从 2026 英一开始，再按开练日后的日程取 2025、2024、2023 英一及后续体裁。每次先独立交大、小作文两份完整初稿，再批改。明确回到旧练习时用 resume。

三个专项统一用 2023–2026 英语一。按题面核过的 Part B 为 2026/2025/2023 段落排序、2024 人物观点匹配。视频取 2026 年 B 站实际投稿，区分发布年、示范年、练习年与实际观看。today 返回深链、观看区间、before/after 和确切题目。2026 使用经过 SHA 核验的本机英语一资料索引与分题型原卷页；只取当前题设。完形取英语一 Section I 第 1–20 题，新题型取 Section II Part B 第 41–45 题，翻译只取 Part C 当日标出的划线题号；核原题、题图、段落和必要上下文，答前只显示当前获准内容。2025 年阅读使用本机英语一原卷与现有词库的该年 Part A 篇号做来源核对。教练负责查题，用户只需一句开场白。方法视频的时段是学习计划，不写成真实播放时点。

## 查材料并打开当前课

讲义中的例句保留在资料屏。随课讲解后出新作文题，按[讲义轮练与预测情境](large-essay-themes.md)绑定讲义待练词和预测方向，用近年真题图式编写新题面。可核照片和事例用于新情境或论据。先交付完整题面，再给本轮一项写作任务。当天阅读贴题表达沿[当天阅读用于造句](reading-to-writing.md#中译英练习时)加入。在同一次 guided 更新中用 `reading_variant` 提交讲义词条、预测角度与私下备课句。小作文沿用对应的交际任务。图表自拟题同轮附 `training_chart`，发回执的 `prompt_zh`。只更新讲义会得到资料页，尚未生成个性化练习。逐点教练已开点时沿原点出题。

先查 status。新包位置见 learning/writing-course-2027/editions，以 page PDF01 22 这样的命令取得指定物理页的原件哈希、页入口和勘误。具体题面走同版包 indexes/prompts.jsonl 和 prompts/，核原图、裁片与题面是否完整。PDF03/04 含范文，PDF01/02/05 也含教学例。分别标记原件、原生抽取、机器 OCR、教师示范、自拟教学例、资料勘误。当前登记的自动校验仅负责身份与索引；勘误按命中的物理页读回。原页有勘误时记录实际页码与修正依据。

open 从 stdin 读一个真实课程小节对象。必填 course、section、lesson_id（稳定字母数字 ID）、goal、task_profile、source_id。PDF 来源再给 source_sha256 和 pdf_page。仅有实际课程视频文件时用 video_material 的 path 和 sha256；可传已核视频片段及预先编好的 points。只有本人转述时直接用下面的 reported_video 入口。当前 task_profile 为 kaoyan_i_chart、kaoyan_i_argument 或 kaoyan_i_practical。可带 prompt、assets、asset_ids、video。课程信息缺失就留在待开课。首次确认的 PDF 原页可传 page_permission=lesson_page；含范文的整页与已获准示范绑定，明确允许该带练范文时用 worked_example。答前只给已核的纯题面。切换已存在的真实单元带 --revision 当前版本。

每个 asset 保留 lemma、sense、collocation、function、register，可带 usage、restriction、production_forms（经核的屈折形式）、source_quote（原生文本）和 readings。reading 的四个定位字段为 source_id、unit_id、source_hash、sentence_sha256。入口核对原生文章正文、句号、字节版本和已记录的学习接触。找不到匹配就留空。优先以 asset_ids 复用 learning/writing-course-2027/shared-language-assets.json。普通阅读需要精确回链时用 links --source-id 来源 --unit 句号；写作反查用 links --asset-id 词义标识。两边能力观察分别回读。关联只涉及获准的正文语言。

每一作文回合先用 events 读本会话当前课和版本的操作，只对已经读到的 action_id 调 ack。点击求解释只表示用户需要解释。打开、固定、复制或 ACK 都不计作答。聊天给本轮要点，资料页累积必要来源、讲解和修订。update --revision N 从 stdin 收 stage 与 notes 数组，每条 note 为 title、body。course 用于跟课，attempt 用于独立产出，guided 用于已获准提示，review 用于获准回看。进入独立练习清除所有整页授权；换情境可用 practice 对象传 phase=transfer 和新的 prompt，同时在聊天给出同一道任务。新旧任务分别取证。两次课之间用 resume 读原位置，实际同一任务的接触与提示保留在原始消息和各版页面记录中。

截图随课收到学生的英文后，按当轮问题先读《个人作文习惯》和六大方面。给出改句前按[改写前核真题](#改写前核真题)找有同义原例的写法，保留原句已写对的部分。依据本轮与同题已有作答，按讲解 Skill 的两种结尾在**聊天**里收口。句型已达到本课目标时，即便要顺带纠正一处抄数错误，也明确告知可以进入下一点。若本轮练的是准确描述图中数据，而数据仍错，就给一道含正确图意的中文短句让学生写英文，等实际改句再判断。资料页更新回执只报告显示状态，过关判断由教练依据作答给出。

## 视频逐点

正常入口为已安装精读 Skill 的 `scripts/english_skill.py run english_writing.py point`。随课日用 start-today 接原点，明确续练用 resume 接原点。需要跨聊天接续时，point resume 传原 workspace 与 attempt-id；开始另一份练习用新的 practice_id。已知点引用原课程 lesson_id 和哈希，只有用户转述时用 reported_video 的真实消息与准确引文，原视频未核的时间留空。真实阅读题沿原文章、题号、句哈希和授权页回跳。继续开放评估时沿原入口作答。两套视频学完、开始正式实写时提供当天的新题面，原练习保留可续。

point start 从 stdin 读 lesson_id、lesson_point_id、point_version、rubric_version、practice_id、source、goal、target_kind、target_skill_id、criteria、qualified_variants、counterexamples、question；每项 criteria 有 description、required、evidence（meaning、written_form 或 reading_judgment）。源可用 registered_lesson 和 lesson_sha256，或 reported_video 与 link、message_id、sha256、excerpt。创建时可传当前 revision。资料不足则请学生继续视频并提供实际点，不凭课名编题。

原消息绑定使用 UTF-8 原样文本 SHA-256。point delivered 需带真实助手消息、question_id 和当时 revision/attempt_id/action_id；资料屏渲染的题由页面确认。聊天收到消息可直接运行 point turn --latest，程序以同一聊天真实助手问题和当前用户消息核对送达并返回 apply_request。对明确定位的消息也可用 point turn（message 带 link、message_id、sha256），让当前教练按[逐点合同](guided-course-points.md)同时判条件与下一动作。point apply 在原绑定和 packet_sha256 上写 decision；一个动作 ID 用于同一操作重试。advance 时在聊天明确放行到下一点。中译英仍需练习时，聊天给已核的反馈和一道针对当前缺口的中文题，等本人写英文。确认已发的讲评或示范用 feedback-seen。当前点过关或本人跳过后，point next 按已冻结的课程顺序开下一点；下一点未知时请本人继续视频。point query --point-id 精确读正式观察，point read 读本课 pending 状态。point feature --set off 在本机持久关闭逐点教学，--set on 恢复。单次教练进程也可用 KAOYAN_ENGLISH_GUIDED_POINTS=off。关闭后沿 V2 上课，历史记录仍可读。

## 每个完成单元的处理

课后收到会话或正式下课口令时，沿[每日记忆](writing-daily-memory.md)核读全课原稿、追问、修订和换题。确认本课末轮讲评和原稿附件已封存；“今天作文结束并入库”或向英语科代表交会话链接后，沿同一批原生正式收尾。已有 WRCOURSE- 整课包及其既有回执继续适用下列随课读写契约。

正式录入使用 learning_event_append；source_id=WRCOURSE- 开头的观察必须带 writing 字段。字段见 schema/english_pipeline/learning-event-v1.schema.json。冻结的 lesson JSON 要以 other_attachment 指针引用。每个本人观察引用原用户消息并沿用实际时间。w.package_id、message_index 和 response_sha256 对应原包、从 0 起的消息索引和原样作答字节。event_key 按 contract:package_id:message_index:direction:asset_id 组成。task_prompt 保留本轮练习原话。phase 区分 first_draft、revision、transfer、recognition。direction 单独标 reading_recognition、writing_production 或 paraphrase_or_summary。双向翻译、口语、听力已预留。IELTS 课程及评分待用户另行选择。

具体纠错保留 issue.offset、length、quote、category、message；位置按原样作答 Unicode 码点从 0 起计，尾端不含。替换或批改必须跟随同版 response_sha256。hint、model_suggestion 逐字绑定助手消息，实际修订另建本人消息观察。没有证据填空或 null。matched_text 绑定本人真实用到的词句；换了另一种正确表达就按该表达或功能记，原词义下的独立使用仍待观察。作者应检查原稿与已看资料、复制和示范的关系。一个词库词条可以关联多个义项和练习方向，只沿既有 bank/SP 身份和 13 列词库入库。

模板变更要有真实的正确产出、expression、slots、applies_when、avoid_when 和 reason。模板记录依提示情况并引用原事件。未形成模板时 template_change=null。受保护作文支撑写 protected_sidecar，按本科句子支撑合同保留原件。writer 完成后，原生个人摘要和索引继续原流程；作文模块、方向观察和历次模板差异从正式事件派生。执行 readback --writer-receipt 原回执核对本 Capture、writer、派生版本及当前授权的资料屏。收尾状态非 VERIFIED_CURRENT 时补原组件；writer 已提交只修后置阶段。复习需求按具体方向回读，已有计划按本科入口去重。真实课程首个闭环完成前不批量生成练习或个人模板。
