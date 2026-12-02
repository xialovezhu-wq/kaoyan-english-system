# 点击式双语图：专用实时入口

首次出图读取一次本文件，之后在当前上下文复用。普通教学只填已经核实、获准展示的语义数据并运行现成生成器；不额外加载通用 Visualize 技能、资产源码或开发规范。修改模板、生成器或诊断显示故障时，补读[上游接口与取舍](#上游接口与取舍)。

## 生成与展示

将下面的原生 rows／edges 数据传给[整篇文章入口](article-workspace.md)的 figure（kind=diagram）。先核对原句、译义、主干、指代与本轮答案范围。--inline-root 为普通单句返回独立的本句图，图内先显示获准的完整原句和整句译文，再显示双语关系图。整篇入口在图内，词汇详情和解释区块放在整篇页。聊天最终回复原样嵌入 visualize_reference。题干／选项按精确题号和单项权限进入同页，已学内容保留。独立导出才单独使用 render_sentence_diagram.py 的 --output。

## 查库和出图共用同一份上下文

同篇普通单句优先沿[整篇入口](article-workspace.md#普通单句的准备和验回)合并读取原句、范围和本轮所需的个性化证据。独立制图确需签名上下文时，在现有可视化目录准备一次。下面示例来源、词形和目标词条的配对。

```sh
python3 scripts/english_learning_pipeline.py query-memory-context \
  --prepare-diagram /absolute/task/visualizations/sentence.context.json \
  --source-id SYN-SAMPLE-LIBRARY --unit-id S24 \
  --focus-key 'word:upend' --diagram-vocab 'upend|upended' --diagram-brief
```

已知原文身份时传同一来源的句子或语言面板 ID；只收到当前英文且没有预处理身份时用 `--diagram-text`。先排当前第一断点，再按需追加 `--key`；未知键才在该次查库用 `--query`。词典用 `--diagram-vocab '词条|原词形'`，只传当前真实词义／搭配断点。固定字面计数可加第三段 `|surface`。返回的 `sentence` 是已核原句，词典和可用义项在 `vocabulary[].reference`。

词条与记忆使用同一有界查询。正文词汇会随 `--diagram-vocab` 补查对应精确词条。优先显示本句已有观察（exact_unit），其次是同篇已核记录（same_article）。只有在正文、明确的词或词组上，才可能返回另一篇文章的公开历史（other_article），并带旧文章身份和学习日。题干与选项继续按当前题逐项限定。无唯一可核观察时照当前语境讲。

使用返回的规范键及 `latest_observation.episode_id`，在对应节点第五项加入 `"memory_ref":{"key":"返回的规范键","episode_id":"返回的观察ID"}`。图先讲本句词义和选义线索，再列历史的真实读法、纠正及与该观察严格绑定的对照。将旧语境的判断限制在旧句；当前已译对也可用语义提示。预算略去的点在 `memory.coverage.omitted_point_keys`；精简回包保留已送达的完整个人观察，签名上下文仍保留完整词典。

文章内 figure 可附 context 指向刚生成的原生上下文。上下文校验通过后复用词典结果；同一个节点的 item、source_form 和计数口径与查库参数一致。若新增另一个已授权的题目语言面板，可为它准备独立、同题同来源的上下文，渲染时重复 `--context`。上下文换版或失效时，只有实际需要的证据才按本次范围重读。

## 最小句子数据

实时默认用 rows 数组节点；每行1–6个节点，脚本分配布局，模型决定主干与修饰的语义分层。数组省去重复字段名，不删教学内容：节点为 `[id,英文,中文,角色]`，有必要补充时加第五项对象 `{note,parts,breakdown,comparisons,vocabulary,memory_ref}`。关系为 `[from,to,kind,label]`。角色用短标签，说明不在多个字段重复。原句和完整译文各写一次。

```json
{
  "sentence":"The report challenged the assumption.",
  "translation":"那份报告质疑了这一假设。",
  "rows":[[
    ["s","The report","那份报告","主语"],
    ["v","challenged","质疑了","谓语"],
    ["o","the assumption","这一假设","宾语"]
  ]],
  "edges":[
    ["s","v","backbone","主语 → 谓语"],
    ["v","o","backbone","谓语 → 宾语"]
  ]
}
```

每个实质片段在总图或点击展开区可定位，英文保留原序、标点和完整原句，中文自然通顺。先清楚呈现最小完整主干，修饰／从句另行；不为了减少字数丢失否定、情态、被动方向、并列或必要补语。复杂句可分为明确的分句行。

- ids：唯一的小写字母开头标识，可含小写字母、数字和连字符。
- breakdown：首轮按完整意义块组织。词义能在本层讲清时，用 `parts` 或 `vocabulary`。块内关系决定当前读法时，再用 `{"rows":[...],"edges":[...]}` 子图。子节点逐字按原序覆盖父块，连线说明本层关系，必要时继续拆到目标词。例句按同一结构填写。保护中的译文范围不加载双语子图。
- parts：用于已核的单词、短语义。每项用 `[英文,中文,角色]`。对明确或疑似漏译的词、最小固定词组，在最深可点节点的 part 加 `{"sense_cue":"…"}`，写[如何记住并带回原句](vocabulary-details.md#点开单词与最小词组)。相同词若已经由本层 vocabulary 展示，线索填在该词条上。旧块的有据 parts 可按原序组成一层流程。深层关系用 breakdown 明示。
- edges：from/to 指向存在的节点；kind 可为 backbone、modifier、content、reference、logic。主干沿语法关系连接，附属片段指向关联对象，指代和因果方向须核实。未知指代不强连，空泛关系不填。
- 旧对象节点、对象 parts/edges、`schema: english-sentence-diagram-v1` 与 nodes 的完整布局继续支持，也可与数组节点混用；实时不手写 row/column/span。第五项接受 note、parts、breakdown、comparisons、vocabulary、memory_ref、translation_protected。comparisons 保持下文的显式对象格式，保留证据状态。
- 沿当前句图的点选布局排版。首屏直接展开关系图，英文居中放在细圆框中，下方依次是中文、语法角色，必要时加“关系 → 对象”。灰箭头串联主干，蓝箭头从修饰或补充成分指向关联对象；窄栏重排仍保留方向。按语义分行，为跨行连线留出空隙。
- 有明确的优先观察点时可传 `"initial_node":"v"` 标出词块。单击聊天的英文词块框，由节点专属链接在 Redmi 展开对应详情。回顾整图时可在 Redmi 图内点选节点。切换片段替换详情，收起或 Esc 返回触发位置。外屏沙箱自带按钮、箭头和焦点样式，按详情实际高度扩展。维护后查看外屏真实图中的箭头，并实际触发词块、换项和收起。
- 生成器自动链接整句里唯一且不重叠的原样片段。自然译文调整了语序或措辞时，可补 `"alignment":{"translation":{"v":"质疑了"}}`。原文同形片段或需要更小范围时用 `"alignment":{"sentence":{"v":["challenged",0]}}` 的结构，第二项是从 0 起算的精确原样出现序号。显式片段必须原样出现并且互不重叠。译文有对应才连，标点、未对齐部分和整句阅读顺序仍保留。译文或部件受保护时不给受保护范围写译文定位。

当前原句在对话中时直接用。同篇已打开时走上面的整篇准备。单独查索引中的原句可用下方命令。

```sh
python3 scripts/prepare_english_readings.py query --source-id ID --unit-id S05
```

## 题干与选项切换

外屏按 [question_language 区块](article-workspace.md)传 tab、text 和下例对应项的 diagram，按题保留全部已讲项。下面 v2 是原生图数据合同。题目语言讲解使用同一图的“题干／A／B／C／D”切换，一次只展开当前项。active 为 stem 或原题标签：默认题干，用户点名某项就选该项。只讲一项时只新增该项数据，其他未讲页为 null；用户明确要整题翻译时完整覆盖所需项。只保留当前仍获准公开的旧页，复用同题路径。若撤回答案授权，用 language 数据替换该路径并引用更新后的图；授权变更只约束本轮及以后，已经发送的旧回复是历史内容。

```json
{
  "schema":"english-question-diagram-v2",
  "mode":"language",
  "source_id":"SYN-SAMPLE-LIBRARY",
  "question_id":"Q22",
  "active":"A",
  "stem":null,
  "options":[
    {"label":"A","diagram":{
      "sentence":"Questions about the timetable are still open.",
      "translation":"关于时间表的问题仍待确定。",
      "rows":[[
        ["s","Questions about the timetable","关于时间表的问题","主语"],
        ["v","are","是","系动词"],
        ["c","still open","仍待确定","表语及修饰"]
      ]]
    }},
    {"label":"B","diagram":null},
    {"label":"C","diagram":null},
    {"label":"D","diagram":null}
  ]
}
```

stem 与每个 diagram 都接受上面的 rows 格式；null 页只显示“本项尚未讲解”。v2 核对索引中的原题和选项。默认只填 active 项，整题翻译或保留已公开项时再传 `language_tabs:["stem","A","B","C","D"]` 的实际授权子集。尚未索引且用户给了原文的题，可用原 v1 语言图（只传 schema、active、stem、options）。两种语言入口均没有答案或解析字段；自由文本的语义边界仍由作者核对，包括 note、词义示例、默认展开项和折叠译文。词义本身会给出当前题的答案时，等待授权或只讲获准且不泄题的部分。点击标签不构成授权。

只记录首答时，普通回合仅确认收到，省略图命令。开发验证可用 v2 的 `mode:"record-only"`，只传 schema、mode、source_id、question_id。回执 path 为 null，既不读解析，也不生成图或保存作答。

## 答后原文证据

整篇页面在该题获得完整 review 授权后，将下例 review 载入 review_figure。独立导出原生题图时，将上例的 mode 改为 review，传 `unlocked_question:"实际 source_id/Q题号"` 和 review。只要求局部判定或仍要保留正确选项时，按授权给文字反馈，继续用 language 图。review 始终会显示已核正确选项。

```json
{
  "tab":"stem",
  "summary":"本题实际推理断点及校正。",
  "evidence":[
    {"unit_id":"S10","title":"长期预期","translation":"该完整原句的译文","explanation":"该句在本题支持的判断"},
    {"unit_id":"S11","title":"中期转折","translation":"该完整原句的译文","explanation":"转折对本题证据范围的影响"}
  ],
  "progressive":true
}
```

review 只放在指定的 tab，通常是题干；模型传本题的纠偏和证据句 ID，生成器从同篇本地索引读取原句、段落号和已核答案。不要在输入手填答案或复制整篇解析。无逐句比较需要时省略 progressive。若几句有明确主次，可用 primary_units 指定首屏必要的全部证据单元；共同决定判断的句子一起保留。证据句可用 focus 指定在其真题原句中唯一出现的重点片段。只有多处证据之间的关系确实改变推理时才设 true，按证据文字切换，每次展示一条完整原句、译文和该步的推理。复用共用 A2UI 1.0 Lit 适配器，资源或挂载不可用时用相同数据与按钮。没有时间轴、网络请求或点击解锁动作。

## 词义对照与保护

用户首译暴露的实际词义／词组偏差，按[词频与多义详情](vocabulary-details.md)填入所属节点的 `vocabulary`。点节点一次按原序展示本块的单词、词组、语境义与必要的词义用法。`parts` 补同块内的词组和中文，`vocabulary.sense_cue` 补易混义或固定搭配。主句语法角色、关系说明与相邻成分入口由关系图承担。词典先列各条合规早期例句的用法、年份卷别与位置。点击例句在原处同时展示整句英中对照、结构词块和关系箭头。点击常看词时可突出所点词，块内其余词一起显示。词条次数取本机热索引。

comparisons 仅放能解释本题真实断点的对照。原句和译文内突出决定关系。当前纠偏和旧记录如果解释同一处，只呈现一次。

```json
{
  "label":"补充对照",
  "target_text":"resist",
  "target_translation":"抵制；抗拒",
  "text":"insist",
  "translation":"坚持要求；坚持认为",
  "status":"candidate",
  "distinction":"可能混淆词，尚未确认。resist + 名词；insist on + 名词或 doing。"
}
```

- confirmed：label 为“你读成的词”，需用户明确词形证据。
- candidate 或 recorded_form_uncertain：label 为“补充对照”，保留候选或口误／转写／误认原因未定，不能写成已确认。
- sense：label 为“你当时的误译”，保留同一个英文词；误译不是正确义项。旧 label“你的原译”仍兼容。
- 每组写明 distinction。target_text/target_translation 可省略以复用节点英文与中文；提供时两者同时有值。个人摘要字段 target/target_meaning、other/other_meaning 对应这两对字段，并保留 status、distinction。
- 只有“不认识”时教词义搭配，不捏造词形混淆；已读对的词不为使用历史摘要硬加纠错。

实际错词、搭配纠偏给 `comparisons` 配 `highlight` 数组，按顺序填两侧要突出的一段，必须逐字出现在该侧英文或中文释义中。此时 `target_text` 须是同节点已有 `vocabulary.source_form`，同时填写 `target_translation`、状态和 `distinction`。不同的对照词自动按语言参考读取词频，可用 `reference_item` 指定经索引确认的归并词条。相同英文词形两义共用词条。 `status: usage` 搭配 `label: 补充对照`，用于实际用法辨析。未证实认成另一词的情况用 `candidate`。两边的例句用[相同的来源校验入口](vocabulary-details.md#真题义项与例句)传入；两侧词条都可作为 `exam_usages` 的键。带强调的对照会列在句图首屏，点开对应词块看完整双语例句与词频。

只有用户明确要求暂缓译文，或当前答案保护确实覆盖该内容时，才设 translation_protected: true 并省略 translation。该标记适用于整句、节点和 part；相应的译文与词对不能藏在其他字段、折叠区或未选标签内。一般语言讲解应正常填写中文，不用保护标记掩盖漏译。显示语言含义不授权联系正确选项。

数组节点需要保护译文时，第三项用 null，第五项必须显式设置 `{"translation_protected":true}`；parts 同理在第四项设置。单写 null 不构成授权或保护，生成器会拒绝缺失译文。成功回执若提示新数组格式，当前图直接展示，后续调用再改用数组，不为改格式重画已经成功的图。

## 上游接口与取舍

按当前 Codex 的 `skills/_shared/visual-explanations/visual-guide.md` 维护。以下是 2026-11-14 检查的上游版本与英语图应用。

- [Modern Web Guidance 源码与 README](https://github.com/GoogleChrome/modern-web-guidance-src/tree/562b5335197ad3d6bf157f5eee2722da733aebc0)及[布局指南与示例](https://github.com/GoogleChrome/modern-web-guidance-src/blob/562b5335197ad3d6bf157f5eee2722da733aebc0/guides/css/css-layout/guide.md)采用组件宽度的容器查询与窄栏默认布局。宽栏增强为网格和箭头，窄栏保留同一语义顺序及可操作关系。原文与译文各自保留自然顺序，以明确片段 ID 联动。
- [Vercel UI SDK Tabs 接口](https://github.com/vercel-labs/ui/blob/724a7d6c2d0ca1251a8eb6172462ae220c484714/apps/docs/content/docs/web-components/components/tabs.mdx)、[Roving Focus 示例](https://github.com/vercel-labs/ui/blob/724a7d6c2d0ca1251a8eb6172462ae220c484714/examples/behaviors/react/roving-focus.tsx)和[Accordion 接口](https://github.com/vercel-labs/ui/blob/724a7d6c2d0ca1251a8eb6172462ae220c484714/apps/docs/content/docs/web-components/components/accordion.mdx)提供单选、箭头键、触发器与面板关联和焦点回退的行为参考。核对 core 0.1.0-beta.2。题签和结构节点用原生按钮，行内词块用可随句换行的按钮语义，提供 Enter 和 Space；复用现有 Visualize HTML。
- [A2UI 1.0 规范](https://a2ui.org/specification/v1.0-a2ui/)、[Lit 接口](https://github.com/a2ui-project/a2ui/blob/5f6d26c48a5c61bf845cf1ef2a02a47e31e8d9ba/typescript/renderers/lit/README.md)和[消息示例](https://github.com/a2ui-project/a2ui/blob/5f6d26c48a5c61bf845cf1ef2a02a47e31e8d9ba/specification/v1_0/test/cases/contact_form_example.jsonl)区分 surface、组件和数据。共用适配器将同题已公开证据传给既有 Lit catalog，英语模板负责句子、译文和文字切换。运行版本沿用本机锁定的 Lit / Web Core 0.15.0。
