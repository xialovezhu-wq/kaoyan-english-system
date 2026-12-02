# 当晚反馈

正式提交、本机读回后，在同一会话按原学习日给简报和一份本机 HTML。当天所有学习单元可查。每篇先呈现最值得读的一句：原句、完整自然译文和必要的一条线索。加粗足以判定义项、范围或句法关系的短片段。后续作答状态、旧错、词频、跨卷例句按需展开。旧点在当天实际重遇或主动查询时带回。一次收口可以包含多个原学习日；分别交付，明确补录日期。快速保存和正式提交的权限沿原流程。

使用英语仓库的 scripts/english_learning_pipeline.py。archive 或 recover 返回的 publication.evening_feedback 提供本日状态。已验证 READY 时直接交付 brief 和 page。AUTHORING_REQUIRED 时同轮完成下面的成稿。已有正式终态且用户要求当晚反馈时也可直接恢复本日。

1. 运行 prepare-evening-feedback --study-date YYYY-MM-DD。使用 scope_sha256 和全部 groups，每组按其 id、packages 和可公开的 units 备稿。取该日本地 intake/evening-feedback/YYYY-MM-DD/author.json 已有可用内容，保留仍有依据的卡，补当天其他批次与写作活动。pending 原因保留。
2. 核读各组绑定的原件，识别当日首译、上下文义、结构、后续表现。用 candidates 在本文有学习价值的实词和搭配内挑选高频项，包括已经读对的。词频是词条全义项在英一／英二正式卷的总次数；覆盖卷数与次数分列。grammar 列出本机逐项核过的三类阅读 A 构式及适用原句，其他结构按实际复核过的往年例句列范围。隐含答案、题目定位或未知转写不能纳入公开样例。
3. 写一份 english_evening_feedback_v1 对象，含 study_date、scope_sha256、reviewed_visibility="answer_free"、groups。每组含 id、title、mode。
   - reading 或 language 的 cards 每项含 unit、zh（完整译文）。可选 focus 是原句中逐字、唯一、互不重叠的关键片段数组；translation_focus 是译文内逐字且唯一的短片段。确有区分作用才写 action，一句说清本处怎么读；词性和译文已足够时省略。需要拆句才给 nodes（en、zh、role、relation），只拆能帮助读懂的关系。首张卡用本篇当日最值得回看的原句。
   - 有本人原话才加 observation，含 package_id、message（原件消息数组从零计）、quote、feedback。整篇包中用户另发首译时可用 prompt_message 精确绑定此前的原句。可选 followup 含同包较后 message、quote、stage（提示后复述／同次自改／自述理解）。跨单元独立表现走已有记忆查询。
   - terms 各项含 unit、item、form（原句词形）、pos、meaning、collocation、translation（该原句的完整译文）。按本文实际价值选单词、搭配和句型，放入可展开的专题；篇幅取决于题目和可用资料。重要误译或多义可加 other_uses，每项为 meaning、example、translation。适合写作用 writing 说明使用条件，并给 example、example_zh，标为教学例句。exam_example 须有本机词库 passage 的 locator、逐字 quote、translation；目标词形不同加 form。需要多个词典义项时沿精读词典入口。
   - patterns 含 unit、title、relation、examples，示例的 locator、quote、translation 沿同一核验。grammar_id 只用准备结果中匹配该句的构式。没有全范围计数时显示已核例句覆盖。
   - writing 的 writing 数组含 package_id、message、quote（原稿或改稿的逐字英文）、stage（原稿／改稿／提示后改稿／帮助程度未记录／自述独立完成）、feedback。自述独立须带原消息中的 independence_quote。若已有原稿教学估分，在讲评中保留该分数的教学性质、题目分值和依据；默认突出最影响成文的一处修改。可按 D1、D2 等草稿编号给实际出现在稿中的 terms。题目覆盖中仍受保护的单元用 protected。其覆盖只显示数量与已学习状态。
4. 作者输入和过程文件从第一步起写在经 storage_map check-output 核准的本批 T9 英语冷目录，完成后 register。运行 publish-evening-feedback --study-date 日期 --input-json 精确文件，再运行 resume-evening-feedback --study-date 日期。READY 应与页面哈希及同日正式回执一致。聊天简报给当天最值得回看的语言点和本机页面链接；写作迁移属于当日重点才另提。机器回执、已学包数保留在记录中；确有未完成项时报告实际影响。生成页失败后沿 resume 恢复；需要补语义就补该日作者稿。正式 writer 保持原回执身份。

正文、示例、详情和脚本数据使用相同的公开范围。旧原件不可读时给出缺口和已核状态。同日补入新单元后旧页仅作为先前覆盖，按新 scope 重出同一页。已有真实范例位于本机 review/personalized/YYYY-MM-DD/index.html。

正式收尾取得 READY 后按[纸质主动回忆](active-recall-paper.md)实际出纸。publish 与 resume 的返回值附有同日 paper_recall.plan_argv；这一步接回现有本科流程。
