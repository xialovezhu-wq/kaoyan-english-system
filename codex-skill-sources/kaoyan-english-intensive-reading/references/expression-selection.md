# 承接本句的模型建议

本接口用于下一条真实用户消息主动贴回一项选择。讲题者从当前精读单元取得来源、句号和仍获准的翻译阶段。只收到原句时直接讲本句。有本人首译就原样保留，再按本轮实际选择比较。本人明确要先译或只要提示时，保留独立作答的机会。题干、选项和题号答案仍走逐题入口。

## 给用户可复制的对照

在本机英语工作区运行下列命令。标准输入沿用[表达对照输入](expression-comparison.md)。

```sh
python3 -B scripts/english_learning_pipeline.py expression-comparison \
  --save-display-receipt --input-json - --origin-message-id "$origin_message_id"
```

本轮用户消息已被原流程核作首译、后续修订或确认、直接请求或当场原句时，可省略 `--origin-message-id`。另起一轮要求比较已有材料时，用本轮真实消息 ID。原生 `current_unit.locate_rollout` 和 `read_messages` 可取得该 ID，记录未给显式 ID 时沿用读取器返回的线程加行号定位。

将返回的 `chat_text` 放进本轮最终聊天答复，保留原句、建议正文、含义依据及对应的 JSON 代码块。当前单元保留 `scene_ref`。用户只需复制想继续讲的一块，作为下一条消息发送。可以直接复制代码块内容，可以连同单个 JSON 围栏发送，也可以先单独写一行“我选这版”或“我选这个”。必须能在真实会话里找到生成以后发出的助手展示，才能承接选择。

每次受信生成都取得独立的场景 ID，即使重显相同文字，场景和状态版本也会更新。同一消息内有意替换已生成的展示时，追加 `--replaces-scene-ref "$previous_scene_ref"`。遇到同一消息的重复生成，程序可返回 `SCENE_REPLACED` 和当前 ID。核对本轮确实要替换该版后再生成。

## 读取用户选择

在精读入口读到主动粘贴后消费一次。以下四个 `current` 参数来自讲题者原先持有的**当前单元和本轮授权**。缺失时保留未知，禁止从粘贴内容补齐。用户无需提供这些参数。

```sh
python3 -B scripts/english_learning_pipeline.py expression-selection \
  --scene-ref "$scene_ref" --selection-message-id "$selection_message_id" \
  --current-source-kind "$source_kind" --current-source-id "$source_id" \
  --current-unit-id "$unit_id" --current-stage "$stage"
```

- `--scene-ref` 只接受程序生成的 `EN-EXPR-` 加 32 位小写十六进制 ID。省略时只看本线程的当前引用。两个命令的 `--session-id` 都可用于核对实际 `CODEX_THREAD_ID`。受信路线始终沿当前原生线程索引读回会话。
- `--selection-message-id` 省略时，由读取器取得当前实际 turn 中的最后一条用户消息。提供时必须精确相符。用户消息本身就是状态输入。另传 `--selection-json -` 时，标准输入也必须与该消息中的完整 JSON 对象相同。空白与键顺序可以不同。传文件路径返回 `SELECTION_INPUT_UNSUPPORTED`，标准输入不可读返回 `SELECTION_INPUT_UNAVAILABLE`。只发序号、确认词、引用旧消息、混贴多个状态或单纯点击，都缺少本路线所需的明确选择。
- `article` 沿现有备读索引精确取得本句，检查 `answer_free`、来源版本、句文和分句记录。索引可解析原生文章别名；缺索引时只接受可以直接定位并核对权威来源的记录。`user_provided` 还需传 `--current-original-message-id` 和 `--current-sentence-sha256`，分别取自本单元的原用户消息和原句 UTF-8 字节。工具回读逐字原句。已知当前来源版本或分句版本时还可传 `--current-source-hash` 和 `--current-record-sha256`。
- 阶段沿用 `before_translation`、`after_translation`、`direct_explanation`。首译前没有可选建议，返回 `STAGE_NOT_SELECTABLE`。消费时复核当前阶段及原先支持该阶段的用户首译或直接请求。粘贴不能扩大授权。

Python 入口是 `english_pipeline.expression_comparison.resolve_selection(*, current_context, scene_ref=None, selection_message_id=None, submitted_selection=None, session_id=None)`。`current_context` 使用上述当前字段去掉 `current_` 前缀后的键名。`submitted_selection` 可省略，或传入待核对的完整对象或 JSON 文本。受信对照由函数从当前引用取得。

## 讲解与失效

只在 `status=accepted`、`reason_code=SELECTION_ACCEPTED` 时使用 `selected_suggestion` 中的 `selection_id`、`text`、`style`、`meaning_relation`、`basis`。从所选模型建议说起，指出这里保留或改变的具体含义。把实际首译、提示后用户发出的修订和所选模型表达分别归属原作者。

返回含 `source_binding`、`stage`、`scene_version`、`state_version` 及实际选择消息的 `selection_event_ref`（线程、turn、消息 ID 和行号）。未核实的字段为空。模型建议始终标为 `actor=assistant`、`learning_evidence=false`。状态必须与当前对照的一个完整 `copy_states` 精确匹配，建议文字取自受信对照。

| 返回 | 常见原因码 | 本轮处理 |
|---|---|---|
| `stale` | `SOURCE_CHANGED`、`STAGE_CHANGED`、`SCENE_REPLACED`、`DISPLAY_TURN_CHANGED` | 旧来源、授权、展示或相邻回合已变化。按当前允许的对照重新选择。 |
| `mismatch` | `SESSION_MISMATCH`、`INVALID_SCENE_REF`、`CURRENT_MESSAGE_MISMATCH`、`SELECTION_MESSAGE_MISMATCH`、`STATE_MISMATCH` | 说明是哪一项未对上；本轮只接收当前消息里的一份完整状态。 |
| `unavailable` | `TRUSTED_RECEIPT_UNAVAILABLE`、`CURRENT_CONTEXT_UNAVAILABLE`、`CURRENT_SOURCE_UNAVAILABLE`、`STAGE_MESSAGE_UNAVAILABLE`、`DISPLAY_MESSAGE_UNAVAILABLE`、`DISPLAY_MESSAGE_MISMATCH` | 缺少可核回执、来源、阶段依据或实际展示。回到本轮获准的原句或对照。 |

线程或本轮消息无法定位时另报 `CURRENT_SESSION_UNAVAILABLE`、`CURRENT_CONVERSATION_UNAVAILABLE`、`CURRENT_TURN_UNAVAILABLE` 或 `CURRENT_MESSAGE_AMBIGUOUS`。所有非 `accepted` 结果均省略建议正文并返回 `invalidate_prior_selection=true`。讲题者须停止沿用该单元已接受的旧选择。命令异常或没有有效结果时也停止沿用。可继续当前明确获准的讲解，勿将失效计成作答错误。

## 本机读写边界

只有显式保存展示的生成命令写派生资料。它在 `intake/display-assets/expression-comparisons/<session>/` 内写不可变的 `<receipt_id>.json`，保存真实起始 turn、消息定位、来源、阶段、完整对照和内容哈希；随后在同一线程锁下原子替换 `current.json`。消费端以只读方式打开已有锁、引用和回执，核对实际展示与紧接着的用户消息。缺少当前引用时直接返回，不按哈希搜回旧文件。

每个结果的 `formal_write_count` 和 `learning_event_write_count` 均为 0。调用保持原首译与提示后修订的身份，不产生 Capture、评分、掌握度或新的模型调用。同一真实消息再次只读解析仍用相同消息定位。英语 CLI 交付的是聊天文字加主动复制路线，自动点击回传在英语端未接通。
