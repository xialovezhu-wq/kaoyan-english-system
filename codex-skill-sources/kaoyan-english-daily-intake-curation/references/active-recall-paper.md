# 正式入库后的纸质主动回忆

正式批和当天教学反馈完成后，本轮继续制作并实际打印一份黑白资料。核对本批正式包、当日教学入口与原会话，明确本人选定、已撤回、反复主动使用、提示后改对、教练示范和仍待完整作答的部分。全天一次交件合并出一份。同日分批收件按尚未打印的包补充。只有快存、只读、既有回执恢复、明确暂缓等情形按实际授权办理。

1. 英语仓库运行 `python3 scripts/english_recall_paper.py plan --day YYYY-MM-DD`。AUTHOR_PAPER 带回当日有效范围、writer 回执和可收录的包。PRINTED 复用原作业。RESUME_PRINT 先接原目录。核真实学习日和显示权限；受保护的真题答案仅在本人当次已解锁的范围内使用。
2. 用当天来源和个人摘要编题。先画总关系，用中文线索、英文局部挖空、整句或整段默写要求主动产出。把打印题面必需的图、数据、单位、分母和限制印在同一份材料内。正文依英文原序分块，每框对齐英文、本句义、语法作用；常用词的本句义放在对应词块旁。用明确的箭头标主谓、修饰、指代、并列或因果。每个完整英文例句均有全句、自然译文和句图。纸前留够手写空间，纸后逐号给解、关键用法、可接受变体及与本人原写有关的区别。多次修改同一意思时，共用准确句图，在旁边点出实际改动。只读过的写法标明示范。
3. 作文先查 `english_writing.py memory habits`、`themes bank` 和适用场景的阅读正文用例。按最后确认的选择编册。练过六大方面时，按讲义原栏回忆名称、具体作用及进一步目的，三星优先；每个候选的真题原样频次与组写身份沿原科口径。让未完成的作文留作纸上自测，给出明确标为参考的独立答案。
4. 作者稿和纸样从第一步起放在用 storage_map check-output 核过的 T9 英语冷目录。脚本 `english_pipeline/recall_booklet.py` 负责 A4 排版。作者 JSON 含 `title, series, study_date, scope_sha256, coverage, terms, sentences, glossary, pages`。coverage 逐包指向正文题解编号。terms 每项含 zh、en、help（词旁义及详解）。sentences 每项含 name、zh、rows、relation、why、focus、edges；rows 按行排列英中角色三元组，可追加逐词义覆盖字典。edges 用从 1 开始的词块编号。glossary 提供词形的语境义。pages 每页含 title、part、note、blocks；使用 tree、chart、question／written_key、sentence_quiz／diagrams、term_quiz／term_key 及 label、note。使用当天已获准的内容编写作者稿，字段以本机纸样生成器为准。一般短课依内容收短，无须套用范例的篇幅。
5. 先读本机安装的 pantum-print Skill及其 print_pdf.py context 的同机记录。运行 `python3 scripts/english_recall_paper.py prepare --day 日期 --content 作者稿.json --workdir 已核冷目录 --pdf-python 已安装ReportLab的Python绝对路径`。Codex 内置工作区 Python 可从 load_workspace_dependencies 获取。用返回目录的 sheet 和 read 核最终纸向、四边、字、箭头、空格与详解；黑字和实线强调须在纸面可辨。如在提交前需要调整，按下方的纸样更正规则办理。
6. 看过纸样后运行 `python3 scripts/english_recall_paper.py submit --day 日期 --wait 45`。未终结沿 `status --day 日期 --wait 45` 续查。热回执为 `intake/evening-feedback/日期/paper-recall.json`，内含正式范围、PDF、准备目录及作业号。重复请求先看本回执与原生 job.json；身份未明时先查原作业。CUPS completed、面数、纸张数和实物确认分别报告。归档时用 storage_map register 登记本批冷产物并读回。

纸样需要更正时，修正作者稿，再对同日 prepare 加 `--replace-proof`。该选项仅适用于尚无送印记录的原纸样。看新目录的实际栅格后送印；已有作业时沿原作业核实。学科摘要或打印后处理异常均沿原正式回执恢复。
