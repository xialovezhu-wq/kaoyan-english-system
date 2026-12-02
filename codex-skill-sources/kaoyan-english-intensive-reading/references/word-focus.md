# 原句上的一词多义

沿用前一轮原句或译文时，把该次原文查询的 `source_hash`、`record_sha256` 原值放入词义输入。版本变化后重新读取对应句子，再据新原文编写译义。

当用户已给中文首译，或明确请求讲解且可公开该文章句的完整译文，在[文章页](article-workspace.md)给该句追加 figure，kind=word，data 为下述原有原生词义配置。题干与选项继续用绑定当前项的面板。只问一个词、用户要求保留整句译文时，直接解释所问的词即可。

输入 schema 为 english-word-focus-v1。source_id 与 unit_id 指向实际文章和句号，translation 是核过的本句自然译文。stage 取 after_translation 或 direct_explanation。一个 vocabulary 指定 item、source_form（同形可省）。只有当前真实误译才填 user_translation 和 issue；用户主动问义项时省去这两项。用 fragment、fragment_translation 标出决定句意的双语片段；有明确对照、并列、指代或修饰对象时，可加 related，含 en、zh、relation。两处片段须在对应原文及译文中逐字、唯一出现。该图只突出与义项有关的片段，主干、从句或多节点才需要整句 rows。

出现实际错词或错搭配时，按[逐项错词对照](vocabulary-details.md#逐项错词对照)用 `comparisons` 明示两边要突出的拼写或用法，并为两边传合规的双语真题例句。词频由同一索引读取。用户没有确认自己认错的英文词形时标候选。同一句有多个实际错词或搭配时，用整句 `kind=diagram` 一次覆盖。

下面使用合成练习句演示 free 的动词义。运行时请传入自己已准备的文章和句号，并按实际证据填写个人观察。

~~~json
{
  "schema": "english-word-focus-v1",
  "source_id": "SYN-SAMPLE-LIBRARY",
  "unit_id": "S10",
  "stage": "direct_explanation",
  "translation": "这份时间表让志愿者摆脱了重复填表的工作。",
  "fragment": "frees volunteers from repetitive paperwork",
  "fragment_translation": "让志愿者摆脱重复填表的工作",
  "role": "谓语和补充成分",
  "vocabulary": {"item":"free","source_form":"frees","reviewed_sense":"release","sense_cue":"frees 后接人，from 引出摆脱的工作。"}
}
~~~

老师按原句选义。可复用讲解的义项 ID 如下。点词块时各词的本句义与历年真题义项、英汉例句及出处一次展开。实际语境更具体时用 sense_cue 或 context_meaning 覆盖通用说法。其他单词或新义同样走此入口，提供 context_meaning 和 sense_cue。历年真题例句用 exam_usages，补充教学例句用 meanings，详见[词汇详情](vocabulary-details.md)。词典频次仅说明词条出现次数。

| 词条 | 已审核的讲解示例 |
|---|---|
| free | release 使摆脱，no-fee 免费，at-liberty 可自由行事，available 有空，unrestricted 不受限制 |
| board | governing-body 管理机构，plank 木板，get-on 登上 |
| charge | accusation 指控，fee 费用，bill 收费，power 充电，responsible 负责（in charge） |
| follow | go-after 跟随，adhere 遵循，come-after 随后发生，understand 理解 |
| claim | assert 声称，statement 主张，entitlement 申领 |
| issue | topic 议题，edition 一期，publish 发布，in-dispute 争论焦点（at issue） |

只需一次工具调用，无须先查词典、打开预生成图或手抄历史。选义依据只补译文以外、能帮读者重读原句的一点。正文不重复词义标题；有关旧错只留一次，其他义项、试卷次数和来源细节在需要时查。需要当前文章与句号以外的散句或题签时用[原双语句图入口](sentence-diagram.md)。
