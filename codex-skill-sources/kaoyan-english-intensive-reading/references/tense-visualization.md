# 完成结果与持续过程

仅在当前句或首译卡在完成点、持续区间、参照时刻，或用户明确要求时态图时调用。先按当前阶段提供能用的文字判断。用户正在首译则等首译，明确请求讲解时直接给。词义、词形和中文措辞照常走精读入口。

由当前讲解判断模式并传入原句。形式只能核对所选跨度，不能代替上下文。现有两类是已达完成结果与现在之前持续到当前附近的过程。前者的完成对象是原动词动作，写完邮件只建立写作结果。后者的终点画虚线，邮件是否写完、此刻是否还写由语境判断。居住、认识等可能延续至今的状态用文字表达其时间范围，与前两类分开。

```sh
python3 scripts/english_learning_pipeline.py render-tense-timeline \
  --input-json - --output <独立导出的绝对HTML路径>
```

配置是 `{"schema_version":"english_tense_timeline_input_v1","cases":[...]}`。通常只用当前一个 case。每个 case 给以下各项：

- `source_kind`、`source_id`、`unit_id`、`source_hash`、`sentence`、`sentence_sha256`。SHA 沿英语现有原句哈希口径。用户本轮明示的普通外来句可用 `user_provided`，此时 `source_hash` 同原句哈希。
- `span` 的 `start`、`end` 为 Unicode 码点半开区间，`text` 精确回切原句。必要背景放 `context`，文章背景须取自同一段落。
- `speech_time` 与 `reference_time` 首版均为 `now`。结果用 `focus=result`、`event_interval=before_now_to_completed_before_now`、`endpoint_status=completed`。过程用 `focus=process`、`event_interval=before_now_to_near_now`、`endpoint_status=unknown_without_context`。持续状态用 `focus=continuing_state_possible` 得文字降级。
- `visibility=answer_free`。题目语言图只在当前明确授权的题干或单项上使用，给确切 `question_id`、来源和单元。图层不收完整选项数组、受保护解析或兄弟题数据；答后解析按原逐题解锁路线。

`--examples` 是可并排切换、展开依据和重置的合成对照。真实精读使用当前句配置。精读时把原 cases 作为 kind=tense 的 data 提交到[当前文章的句内区块](article-workspace.md)。独立导出的 HTML 只传 `--output`。遇到 `text_fallback` 则按当前已核文字解释，并保留确实未知的终点。普通精读无需预先运行此命令或保存任何学习事实。用户授权封存时，已展示并封入原包的 HTML 可按实际渲染回执的配置、模板和来源哈希在包外关联。
