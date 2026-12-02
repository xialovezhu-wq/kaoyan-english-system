# 当前机器路径

英语 skill 的仓库命令以当前已核验的英语仓库为工作目录，使用 `python3 scripts/...`。不固定用户名、`/usr/local/bin/python3`、桌面资料位置或旧电脑的仓库绝对地址。已知道本轮根目录且入口可用时直接复用，不在普通精读或快速保存前例行检查环境。

未知根目录、换机或路径报错时，从当前安装的 `kaoyan-english-intensive-reading/scripts/english_skill.py` 定位。默认安装示例：

```sh
python3 "${CODEX_HOME:-$HOME/.codex}/skills/kaoyan-english-intensive-reading/scripts/english_skill.py" paths
```

实际载入的 skill 目录优先于默认安装示例；不得把 `~` 或环境变量作为未展开的文件工具路径传入。定位顺序为显式 `--repo`／`KAOYAN_ENGLISH_PROJECT_ROOT`（兼容 `KAOYAN_ENGLISH_ROOT`）、当前工作区及 skill 源目录的祖先、Obsidian 已登记的英语库、当前用户的 `Documents/kaoyan-english`。用入口文件和正式库标记确认身份；多个候选时不猜，不建空库，不扫描全盘。显式路径失效时报告该配置，不偷偷改用另一份库。

`paths` 返回仓库、状态、当前 Python、skill、Study-Pro-Bridge、资料定位表、作文课程和资料原件根目录。`bridge_root`、`bridge_python`、`storage_map_root` 等是结果中的实际地址；引用它们时使用返回值，不把键名直接当成可执行命令。配套项目优先从英语仓库同级定位，随后才看当前用户的 Documents。只有非标准位置需要可选的 `STUDY_BRIDGE_ROOT`、`STUDY_STORAGE_MAP_ROOT`；本机默认无需用户配置。可选的 `ENGLISH_EXAM_SOURCE_ROOT`、`ENGLISH_WRITING_SOURCE_ROOT`、`ENGLISH_MEMORY_RUNTIME_ROOT` 允许指定已存在的资料／检索运行目录；否则使用当前用户目录，原生记忆后端也尊重 `XDG_DATA_HOME`。

定位后可直接把工具的 cwd 设为返回的 `repo_root`，或用同一 bootstrap 的 `run 脚本名 原参数...`。它复用当前 Python 并进入正确仓库，不新增写者或学习流程。Bridge 命令用 `bridge 相对脚本 原参数...`，复用 Bridge 自己可用的虚拟环境；虚拟环境不可用时使用当前 Python，缺失依赖须按实际错误报告，不能声称处理成功。例如当前版本验回：

```sh
python3 "${CODEX_HOME:-$HOME/.codex}/skills/kaoyan-english-intensive-reading/scripts/english_skill.py" bridge study_publication.py verify-current --subject english
```

只有换机审计或确有资料访问故障时运行 `check`。它只读取资源、核对原始 PDF 可打开、检查 T9 身份；不正式入库、保存对话、重建索引、调用模型或打开应用。普通教学不新增这一前置步骤。

T9 的挂载名、UUID、sentinel 和学科相对目录属于现有归档合同，保留中央校验，不随意替换为本地目录或另一块同名盘。历史包、回执和 manifest 中的原始绝对路径也保留为来源证据；遇到旧地址不可读，使用已定位 `storage_map_root/storage_map.py path` 查询同一原件，而不是改写历史证据或重新生成学习记录。
