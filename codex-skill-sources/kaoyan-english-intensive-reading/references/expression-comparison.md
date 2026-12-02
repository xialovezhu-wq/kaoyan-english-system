# 首译与模型改写

本人明确要独立首译时只呈现获准的原句，等本人作答。普通精读直接讲所问原句。需要比较表达时，先说清本句最关键的理解，再给一至两种所需的正式、简洁或口语表达。逐项核对否定与量词的范围、时态、强弱、因果和指代。指出保留的关系；有变化则点明具体差异。

在[同一文章的原句区](article-workspace.md)分开原文、逐字首译、提示、用户实际修订及**模型改写**。收到语音转录争议，追加未核标识和用户原话；纠正时另存新引句。首译的提示情况未定时保留未定。用户只说“懂了”记作确认，未见复译就写“尚未观察到用户复译”。直接讲解可以没有首译。正文允许短对照表；只有一个断点时，用短段落就够。逐题反馈沿当前文章和题号的原权限。词条、点击和复制都不产生学习事件。

## 可复制的选择状态

当前对话已有可靠原文和作答时，直接按上文讲。只需显示比较时，在英语仓库运行 `python3 scripts/english_learning_pipeline.py expression-comparison --input-json -`。要让用户下一轮选择其中一版，生成时按[表达选择接口](expression-selection.md)加 `--save-display-receipt` 和本轮消息定位，把返回的 `chat_text` 连同可复制状态发进当前聊天。文章页使用 comparison 区块，原生表达校验产出模型建议。需要承接选择时继续在聊天发送可复制状态；当前页的点选不构成采用。每项 `copy_states` 对应一条建议，绑定来源、句号、阶段以及建议、场景和状态版本。

输入 `source` 用既有 `source_id`、`unit_id` 和已知 `source_hash`，已知分句版本时加 `record_sha256`。用户当场提供、尚未编目的原句用 `source_kind=user_provided`，在 `original_message` 中给原用户消息的 `message_id` 和逐字 `quote`。只取普通文章句；题干与选项仍由逐题入口展示。

- `stage=before_translation` 只返回原句和等待提示。
- `stage=after_translation` 的 `first_attempt` 引用真实用户消息的 ID 和原文引句。`first_attempt_hint_dependence` 沿用 `none / hint / explanation / not_observed`。有提示后修订时，`followup` 给后续用户消息 ID、引句、`status=prompted`，以及 `hint` 中间助手提示的消息 ID 和引句。只有确认时用 `acknowledgment_only`，未回复则省略 followup。
- `stage=direct_explanation` 的 `direct_request` 引用当前用户明确要求讲解的原话。先由讲题者核实授权范围和语义，再由入口校验说话人和逐字引句。
- `suggestions` 只放模型建议。每项给 `style`（正式、简洁或口语）、`text`、`meaning_relation`（preserved 或 changed）和 `basis`（本句实际保留或改变的含义）。回执将建议标为 assistant。

普通显示沿用现有会话读取参数。可承接的展示和选择使用本机当前线程及其原生会话定位。正式保存仍沿原 Capture 与 writer，个人摘要使用已有 first_attempt、correction、later_observation、hint_dependence 和 followup_status。
