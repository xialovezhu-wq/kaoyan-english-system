# 考研英语学习系统

面向英语精读、翻译纠偏、词汇与句型积累的本地证据流水线。系统将一次完整学习单元的保存，与正式词库、句型库、个人摘要和复习状态的更新分开，使讲解、保存和掌握证据可以被清楚追溯。

## 运行逻辑

1. 只贴原句时直接讲解，本人提交首译后按原话纠偏，用 `query-memory-context` 一次读取涉及的词、句型或错误点。首答、提示后修正、确认理解和独立表现保留各自的证据。普通查询读取短教学上下文与最新适用观察；完整轨迹留给精确历史核查。
2. 用户明确要求保存时，`capture_current_english.py` 按会话与消息边界封存完整原句、段落或题目单元、原始附件及真实对话。独立单元不需要修复旧续传链。
3. 快速 Capture 返回独立单元 v3 回执。正式入库由本机科代表办理。明确要求网页交接时才分包，已有回包经本地审阅后按授权收口。
4. 正式处理使用 typed actions 和唯一写者：核对来源、原始日期、哈希、权限与幂等关系后，更新词库、句型库和正式学习状态。
5. 个人摘要由正式收尾或明确授权的原件复审更新。较长的轨迹继续保留全部观察。正式提交后，摘要、派生索引、归档和发布分别验回。摘要或索引失败时，从原回执恢复缺失步骤。

## 目录

| 目录 | 用途 |
|---|---|
| `english_pipeline/` | Capture、不可变包、正式写者、个人摘要、网页回流、归档与恢复 |
| `scripts/` | 当前学习单元入口、总 CLI、网页工作流、词汇导出及资料预处理 |
| `schema/english_pipeline/` | Capture、对话包、typed actions、正式事务、回执和摘要结构 |
| `codex-skill-sources/` | 精读、快速保存、网页打包、正式入库和导出技能合同 |
| `tests/`、`examples/` | 合成测试子集、无个人数据的结构示例 |

私有运行时的 `bank/`、`articles/`、`review/`、`raw/`、`intake/`、`wiki/` 保存使用者自己的资料与学习记录。仓库仅公开处理这些目录的逻辑，不附带其内容。

## 环境与入口

建议 Python 3.11 及以上。核心包主要使用标准库；部分 PDF/图像资料预处理需要 Poppler 命令行工具和 Pillow，Swift OCR 需要 macOS。Codex 会话库、外部归档、Obsidian、共享发布器和模型配置由使用者自行准备。

在仓库根目录可只读查看接口：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 scripts/capture_current_english.py --help
PYTHONDONTWRITEBYTECODE=1 python3 scripts/english_learning_pipeline.py --help
PYTHONDONTWRITEBYTECODE=1 python3 scripts/english_web_workflow.py --help
```

统一记忆默认使用本机 SQLite 和精确键。已有按点摘要时，用 `build-memory-index --enable` 构建并启用派生收尾，然后用 `query-memory-context --key word:example` 读取。明确核查旧记录用 `--view history`，受保护题目另需精确题号、对应解锁范围和文章来源。

完整运行前须准备自己的私有数据目录，显式指定 `--repo-root` 以及入口需要的状态路径、会话身份和消息边界。正式 writer 需要完整 schema 与可核验原始证据；不能将本仓库的合成示例冒充个人作答。

## 公开范围与个人数据边界

本仓库从本地学习系统单独导出，只包含通用源码、数据结构、当前工作流合同和少量合成测试。原仓库的 Git 历史没有迁入。

真实题卡、首次作答、完整对话、个人知识点摘要、复习记录、分数、调度状态、Capture 包、原始附件、书籍教材和外部归档均不公开。`examples/` 是本次专门编写的合成结构示例，不能作为真实学习证据提交。

源码中的本机用户路径已改为 `/Users/your-user`；归档磁盘 UUID 改为全零占位；原账号的私有库名称不作为默认远端。涉及 Study-Pro-Bridge、Obsidian、MarginNote、Codex 会话库和外部磁盘的集成功能需要使用者自行配置。不要把真实学习目录直接作为这个公开仓库的工作目录。

公开版未携带个人生产绑定描述符，需要在自己的隔离环境生成对应绑定；历史迁移脚本的个人修复清单已清空，保留通用实现。技能文件是工作流参考，不会自动安装或执行。原系统的旧协议保留用于理解和恢复逻辑，不能替代下文所列当前入口。

## 当前英语入口

六项 Skill 的源文件放在 `codex-skill-sources/`。阅读教学、完整快存、正式入库、词表导出、显式网页分包和已有回包各沿自己的入口办理。作文稿次用 `python3 scripts/english_writing.py memory versions` 读取。已收口讲评后来找到了同一句首稿，按[稿次核对合同](codex-skill-sources/kaoyan-english-daily-intake-curation/references/nightly-curation-contract.md#作文稿次与个人结论)在原回执下补证。受保护正文观察在本机核验，课堂保持原授权范围。

正式词表导出同时核同一篇、同一来源指纹的规范编号和旧真题编号。任何一个纳入范围的包尚未完成，导出入口会返回缺失环节。导出是派生成品。独立单元快存、词表成品及界面操作各自保留自己的回执。

公开源码沿用工作流与数据格式，机器专用值使用占位或由部署者显式配置。用户自行准备语料、课程和题图。使用归档时配置 `ENGLISH_ARCHIVE_VOLUME_UUID`、`ENGLISH_ARCHIVE_SENTINEL_SHA256` 和自己的存储映射。已核图表的哈希保存在自己的 `learning/writing-course-2027/chart-prototype-hashes.json`，由原型编号映射到验证过的 SHA-256。网页交接的项目地址可用 `ENGLISH_WEB_PROJECT_URL` 提供；通用交接模板在 `schema/web-transport/`。本仓库随附的示例均作为合成测试数据使用。

## 验证

用 Python 3.11 或更高版本在仓库根运行完整的公开检查。

~~~sh
python3 -B tests/run_public.py --workers 2
~~~

普通电脑先用两个进程。四核及以上、资源充足时可指定 `--workers 4`，定位顺序问题时用 `--workers 1`。三组 Python 测试分别发现用例，阅读与入库 Skill 即使有同名模块也不会互相覆盖。运行器会对照发现和实际执行的用例标识，检查指令与引用，并在存在 `tests/*.test.mjs` 时调用 Node.js 的测试入口。

隔离回归使用合成文章、原稿、会话与临时目录。未配置 Study-Pro-Bridge 时只有对应的一项集成检查允许跳过。其他跳过、导入失败、空测试组、漏跑或重复运行均会使检查失败。展示、打印及外部存储的实机验收取决于使用者的配置。

只想排查原有流水线或指令入口时，也可以单独运行下面的命令。

~~~sh
python3 -m unittest discover -s tests/english_pipeline
python3 scripts/verify_gpt56_prompt_stack.py
~~~

## 公开版的发布边界

本公开副本不默认向原三科完整私库上传。原账号远端已替换为 `YOUR_GITHUB_ACCOUNT` 占位，本机集成路径已替换为 `/Users/your-user`，生产共享发布器和私有运行配置没有打包进入此仓库。上面的 `--help` 命令只显示接口，不执行学习写入或上传。后续若自行接入发布器，须先明确设置自己的目标目录、远端和公开范围；公开源码仓库与真实学习数据目录应分别维护。

## 许可证

本仓库自有的应用层源码、工作流文档与合成示例采用 [MIT 许可证](LICENSE)。此授权不涵盖 Python、Pillow、FSRS、pandas、PyMuPDF、python-docx 等第三方依赖、操作系统框架、模型服务或使用者另行导入的题目、教材与个人资料；这些内容仍遵守各自的许可与使用条款。
