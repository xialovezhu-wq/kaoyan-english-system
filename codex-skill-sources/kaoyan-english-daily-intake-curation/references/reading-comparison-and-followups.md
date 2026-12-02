# 阅读的自动比对与本人原话反查

## 看清实际比到了什么

正式审阅使用冻结包里的原聊天和同回合 HTML。句图抽取原句、译文、语境义、首译引用、纠偏和辨析。图内的 user_translation 仍是讲解所引的文字，本人证据要回到 user 消息。原件哈希、图内字段和 UTF-8 范围保存在逐项回执里。按题号挑出长消息的对应段落，同时保留公共前言、必要的前句、该回合提示与答后讲解。有指代时读回先行项，有否定或条件时保留完整关系。

回报区分原动作数、实际收到候选比较的动作数、收到比较但关系仍未定的动作、未送达动作及原因。模型结果辅助正式作者判断。哈希或正式写入成功只能证明相应的绑定与提交。

已提交批次补验时，在英语仓库运行：

```sh
python3 scripts/english_learning_pipeline.py review-uncompared --writer-receipt 原正式写入回执
```

入口只取原模型回执中未送达的动作，在原事务的**写入前快照**上比较，另发补验回执。原动作稿在其他获准位置时用 `--actions` 指定相同哈希的文件。达到单轮请求额度时，科代表在当前任务沿原命令续办，复用已完成的请求，直到本次可比项处理完。服务端结果不明时先核对原请求，保留已完成的覆盖。原正式词库、学习事件、掌握记录和 writer 回执沿原身份保留。

## 从本人发言走到具体词句

新阅读批次的 `author-local-day` 返回 `reading_turn_review.path`。按它列出的每条原话阅读，逐个标出这次确实改读了哪个词或句子关系，哪些地方听过仍疑惑。文件去重相同消息，保留包身份和原序。历史句图提供的候选是提示；尤其留意同条发言中别的改口、部分读对但仍漏掉的限定、只复述屏幕标签的情况。完整原话与附件可从该行回到冻结包。首次成稿按原会话作判断，不能只从已写好的词卡倒推覆盖。

在本批 POINTS 根对象加 `reading_turn_review`，包含原清单的 `source_sha256` 与 `turns`。每个 `turn` 使用清单中的原标识。需要从对应词句查出的每一项，在 `observations` 中写：

- `key`、`episode_id`、`unit_id` 指向本次正式点摘要中的实际观察。`source_form` 取该原句或选项中的连续英文。`quote` 逐字引本人这次说出的部分。
- `result` 取 `corrected`、`still_unclear` 或 `partial`。`stage` 取 `before_help`、`self_correction`、`after_hint`、`after_explanation` 或 `after_answer`。同一条里改口也保留先后原话。看答案后理解时，加 `answer_evidence`，内含公布答案的 `package_id`、`locator` 和逐字 `quote`。
- 点摘要的 episode 同步写 `reading_outcome` 和 `reading_stage`，在 `later_observation` 中保留本人的原话。`followup_evidence_index` 指向对应的原用户消息，`evidence` 还要能找到真实首译和有过的提示。已有 `followup_status`、`hint_dependence` 与这一经历一致。仍没分清时写具体犹疑，讲评给出的译法留在 `correction`。
- 每项 `candidates` 列对应的候选 ID。未自动提名的真实断点同样要写，可留空数组。原话只是同词异义、引用界面文字或没有再就该点作答时，在该 turn 的 `excluded_candidates` 中给 `id` 和具体 `reason`。真实说过的犹疑归入 still_unclear。同一候选归一次。
- 整条没有后续表现时给 `disposition` 和 `reason`。disposition 可用 `first_reading`、`request`、`interface`、`no_later_reading`、`quoted_material`、`uncertain`。同一条涉及多个词时，继续逐词判断。

只提交了部分包时，用 `prepare-reading-followups --writer-receipt 原正式回执` 取得已完成子集的清单。用原 `publish-personal-summaries` 发布。缺原话、错挂键、漏列相关候选或混淆已见答案的阶段会返回具体问题。沿原稿修正后续办个人摘要。最终本机质量回执的 `reading_followups` 会按文章、题句、点键和观察编号验证实际教学入口返回的原话、结果、帮助阶段。受保护题目只在该题授权下验回。有些正文词句的考点还含受保护历史，课堂查询会返回 protected。对这种正文句，保留课堂锁定，再由原回执在本机核实同篇同句、同一观察、本人原话和帮助阶段。reading_followups.withheld_sentence_links_checked 单列已这样核过的条数，计入 links_checked。回报时区分课堂直接读回和受保护原件核验。
