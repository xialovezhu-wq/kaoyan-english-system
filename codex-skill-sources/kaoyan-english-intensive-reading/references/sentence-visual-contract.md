# 句子展示与原句对照

已有当前来源和句号的普通精读，按原样保留完整英文。实际需要时突出主干和一处关键修饰，接本轮首个真实偏离及必要的改译。历史句图可解释结构，历史断点只在当前证据相合时用于提示。只问义项时给所问词与语境。

## 当前句图入口

使用已核验的英语仓库与视图输出路径：

```sh
python3 scripts/english_learning_pipeline.py query-sentence-visual \
  --source-id 实际来源ID --sentence-id 实际句号
```

只需展示已核图时，加 `--display-only` 随 `--output` 返回展示回执。本句确需比较义项或结合个人首译时，直接用[原句聚焦词义](word-focus.md)。

已知 `source_hash`、`sentence_sha256` 时一起传入。结果 `ready` 给本句已审核的关系。日常精读用这些关系和本次词义断点填[点选式双语图](sentence-diagram.md)，按[整篇入口](article-workspace.md)提交 kind=diagram 并在聊天内嵌。同一上下文已读且仍适用可复用当前点选图。明确查看库里已有的审核展示才使用 kind=reviewed。

`text_fallback` 且 reason 为 `reviewed_text_sufficient` 时，可复用已核译文、translation_focus 和 reading_cue。当前需要双处可视化时，把所问关系填成最小[双语词块图](sentence-diagram.md)，在整篇页提交并在聊天内嵌。其他 text_fallback 按实际审核状态处理。若来源未命中、过期或无法核验，使用本轮已经给出的原句和首译。题干与逐选项沿题目语言入口。

## 同次作答证据

需要原话时，在精确句图查询或 `query-sentence-support` 加 `--include-evidence`。另可用 `query-memory-context --source-id … --unit-id … --id <命中的episode_id> --include-evidence` 核对该事件。绑定的是同一个包和直接消息指针，日期、相似表达和同篇观察不提供事件身份。当前作答先于历史。

`evidence_bundle` 给出核对过的原句、首译、所受提示、修正、后续独立作答与覆盖。缺项保持 unknown。超出预算时只回精确定位与覆盖，保留原件；需要时以同一身份提高本次读取预算。普通用法对照不携带个人作答原话。提示后的修正与后续独立作答分开，只有明确的真实独立证据才支持后者。

## 按需比较原句

用户要求比较词组、有同词组反复误译的证据，或已审核记录需要区分相近用法时，调用：

```sh
python3 scripts/english_learning_pipeline.py query-concordance \
  --phrase '实际词组' --source-id 当前来源ID --sentence-id 当前句号
```

在文章内展示时用 kind=concordance、data.phrase。默认并看两句，获准的当前句命中时置顶。命中词直接在原文中加粗，点该行可看完整原句和来源。需要更多例证时用 `--limit 3` 或 `--limit 4`。义项标签须有审核依据；`insufficient` 时按实际命中讲解。
