# Project Memory

在本机为 Codex 或 Google Antigravity App 安装一次，之后在本地打开项目即可使用。两个客户端打开同一个工作区时，共用该项目内的 `.workbuddy/memory/`。

## 安装

需要 Python 3.10 或更新版本。使用 Git 时，插件可以定位 Git 工作树根目录。

```sh
git clone https://github.com/zzzhxi/project-memory.git
cd project-memory
```

Windows 使用下列命令。macOS 和 Linux 将 `python` 换成 `python3`。

| 客户端 | 安装命令 | 安装后 |
| --- | --- | --- |
| Codex | `python install.py codex` | 在 `/hooks` 或桌面端设置中审阅并信任三条 Hook，再开一个本地聊天。 |
| Antigravity 独立桌面端 | `python install.py antigravity` | 重启 Antigravity App，打开一个项目并新建聊天。 |

Codex 安装程序通过 CLI 安装 `project-memory@project-memory`，支持自定义 `CODEX_HOME`。如果已有早期的项目记忆插件，先在 Codex 中禁用旧安装，再审阅新插件的 Hook，以免两个版本同时运行。

Antigravity 安装程序合并 `~/.gemini/config/hooks.json`。重装时会替换整个 `project-memory` 组的处理器，保留该组的 `enabled` 和其他顶层组。**自定义 Hook 请放在独立的顶层组中**，以免更新时被覆盖。切换 Python 环境后，用新解释器重新安装即可替换旧命令。

桌面端通过 **Customizations → Hooks** 查看。也可以通过 `agy plugin install ./plugins/project-memory` 安装同一个原生插件包，但包根 `plugins/project-memory/hooks.json` 直接调用 `python ./hooks/project_memory.py`，要求全局 `PATH` 中存在可用的 `python` 命令；使用 Conda、虚拟环境或未将 `python` 加入 `PATH` 时，优先使用 `python install.py antigravity`（安装器会把当前 Python 解释器和脚本的绝对路径写入 `~/.gemini/config/hooks.json`）。每个 Antigravity 配置只选一种安装方式。

### 1.0.1 修复与升级

Markdown 无需迁移。索引升级至 schema v4，解析器仍为 v4。首次索引检索会重建旧库，也可手动运行 `reindex`。升级前请用 `doctor` 检查并处理未完成的清除事务，核对未追加的草稿。

- 索引同步检查文件身份和变化时间，`doctor` 会核对全部原文摘要。大语料召回保留中文短词、路径、标识符拆词和跨任务引用。重复任务 ID 默认不参与召回，`--include-history` 显示标识歧义，消除重复后再展开。
- Git 工作区会检查 `.workbuddy/.hook-state/` 的实际跟踪和忽略状态。发现风险时，`status` 和 `doctor` 提示核对，暂停索引写入与草稿准备，检索可直读。插件不会覆盖已有忽略规则或取消 Git 跟踪。
- 当日日志有未闭合的代码围栏时，追加会停止并报告位置。草稿正文不能手写独立的任务 ID 或回执注释，展示示例时请放进代码围栏。

### 1.0.0 正式发布与升级

1.0.0 在 0.9.3 的基础上完成三平台（Windows / macOS / Ubuntu × Python 3.10 / 3.11 / 3.13）回归、双端真机会话验收及同条件性能/召回对照（详见 [1.0.0 验收报告](docs/benchmarks/1.0.0.md)）。

- **兼容性与无迁移升级**：沿用现有 Markdown 原文格式、索引 schema v3 和解析器 v4，无需迁移 `.workbuddy/memory/`。从 0.8.x 或 0.9.0–0.9.2 升级后，旧版 `index.sqlite3` 会在下次 `search`/`recall` 时自动重建，也可手动运行 `reindex`。升级前请先处理未追加的草稿，并用 `doctor` 检查是否存在未完成的清除事务（0.9.2 旧事务日志需人工核实，不可复用旧确认口令）。
- **回退步骤**：如需回退至 0.9.3，使用相同安装入口重新安装对应版本即可；原有 Markdown、回执、草稿和恢复清单均会保留，必要时可通过 `search --no-index` / `recall --no-index` 核对原文。已确认执行的 `govern purge` 永久清除不可撤销。
- **已知边界与限制**：`govern purge` 无法清理 Git 暂存区、历史提交、远程仓库或外部备份；在 Windows 长绝对路径与 64 位会话哈希下，开局 `SessionStart` 额外上下文约 507–566 tokens（空白工作区 491 tokens），为保证命令不截断而保留完整路径。

### 从 0.9.x 升级到 0.9.3

0.9.3 修复 Python 3.10 和 3.11 加载治理模块时的语法错误，以及永久清除的范围、换稿保护和中断恢复问题。升级前请先用 `doctor` 检查是否有未完成的清除。0.9.2 的旧事务日志缺少恢复所需的文件摘要和行范围，需人工核实原文及缓存，0.9.3 会保留它并拒绝覆盖。升级后请重新预览，旧确认口令不能复用。

索引仍为 schema v3，解析器升级到 v4。下次索引检索会自动重建，无需迁移 Markdown。大语料检索会先用 FTS5 缩小范围，避免在治理过滤前截掉有效候选。`explain` 对未入选任务只列出标识与原因代码，遇到活动 WAL 时回退直读，`doctor` 会提示稍后复查。

#### 0.9.2 引入的功能

0.9.2 新增记忆治理、只读诊断与召回解释能力（同目录伴随模块 `hooks/memory_governance.py`）：

- **结构化状态事件与冲突检测**：支持任务类型（决策、修复、约定、待办）、任务关系（引用、替代、关联）与生命周期状态（有效、已替代、已失效、待核实）。状态变更以围栏外 Markdown 事件持久化，清空并重建 `index.sqlite3` 后重放得到完全一致的状态；相互矛盾但未显式替代的约定会标为 `待核实`，不按时间自动覆盖。
- **治理接入 `recall` / `expand`**：默认 `recall` 隐藏已失效记录、由已替代记录自动提升当前有效替代结论并展示替代来源；`recall --include-history` 展示完整状态与历史时间线；`search` 保留完整的历史原文检索语义。
- **预览优先的更正、停止召回与专用永久清除**：`govern supersede` / `govern suppress` / `govern restore` 默认只读预览、拒绝模糊或前缀匹配，传入 `--apply` 后追加治理事件并刷新派生缓存；面向明确永久遗忘需求的 `govern purge` 需先核对完整 7 类影响清单与 Git 边界警告，再以精确 `--confirm <TOKEN>` 执行物理清除与洁净重建（常规 `append`、`archive` 与日常流程仍严禁直接编辑日期日志）。
- **只读诊断与解释**：新增 `doctor`、`stats`、`explain` 与 `govern suggest`，严格只读、不建库、不落盘查询且不泄露原始事件、提示词或无关文件内容。索引 schema 升级至 v3，旧版 `index.sqlite3` 会在下次 `search`/`recall`/`reindex` 时自动重建。无需新增第三方依赖或迁移现有 Markdown 记忆。

在插件仓库运行 `git pull --ff-only`，再执行对应客户端的安装命令。只用 Codex 时运行 `python install.py codex` 即可。现有 Markdown 记忆无需迁移。两个客户端共用记忆目录，插件程序各自更新。

升级前先处理旧会话尚未写入的草稿。更新后新开本地聊天，旧聊天里保存的命令可能仍指向旧版缓存。请勿把旧稿交给新一轮的 `draft` 命令。

在新聊天中，把开局读取命令中的 `read` 换成 `status` 或 `doctor`，保留脚本路径和 `--workspace` 参数。核对首行版本与安装包是否一致（1.0.1 显示 `Project Memory 1.0.1`）。查看治理诊断请用 `doctor`。若版本不符，检查输出中的脚本路径和安装时的 `CODEX_HOME`。直接运行源码目录里的脚本只能确认源码版本。

## 工作区行为

| 阶段 | Codex | Antigravity App |
| --- | --- | --- |
| 提供项目记忆规则与概况 | `SessionStart` 在开局、恢复及压缩后提供规则、记忆概况和读写命令。 | `SessionStart` 在新聊天开局提供规则、记忆概况和读写命令。 |
| 记录本轮基准 | `UserPromptSubmit` 静默记录文件状态和回执。 | `PreInvocation` 在一次执行的首个模型调用前静默记录文件状态和回执。 |
| 漏记时补写 | `Stop` 检测有文件变化且无本轮日志时，请助手核实并补写一次。 | `Stop` 在正常结束且后台任务已完成时做同样的检查，续跑、中断或报错时放行。 |

开局附带简短的记忆概况（是否已有长期笔记以及是否超出 3000 字符上限、日志篇数与最近日期、未完成事项数量以及最近 3 条任务标题），帮助助手识别与历史相关的请求。只有任务涉及项目修改、续接、未完成事项或历史时，助手才用 `read` 读取记忆正文；通用问答和简单查看指定文件可直接进行。

`read` 依次读取 `MEMORY.md`、实际存在的最近两篇日期日志（从新到旧）、近期截断日志中被省略的任务标题以及再往前至多 3 篇日志的任务标题，并汇总近 30 天内未销项的 `待办：` 记录（每项显示十六进制短 ID，默认 6 位，前缀冲突时自动延长到可区分的长度）。单篇日志预览上限为 1500 字符；存在两篇近期日志时共享 3000 字符总预算且优先保障最新一天：最新一篇先使用较旧一篇未用完的 1500 字符余量，只有当最新一篇完整装入而未发生截断时，其剩余预算才会让给较旧一篇（避免较旧日志反超被截断的最新日志）。近期两篇中任一篇发生截断时，其被省略的任务标题按从新到旧补充到标题索引中，便于再按标题检索。未完成事项超过 8 项时，`read` 会提示将 `read` 换成 `todos` 查看全量未完成事项；存在超过 30 天的日志时，`read` 与 `status` 会按需提示提炼并归档。

回查更早记录时，可用内置 `search` 跨平台检索，无需额外安装 `rg`。检索先按原文顺序查看长期笔记，再依次查看日期日志和归档。日志内任务从新到旧排列，和预览一样按围栏代码块外的 `#`、`##` 划分任务。多个关键词须在同一任务内全部命中，可分布在标题与不同正文行，匹配时忽略大小写。

从 0.9.0 起，当 Python 内置 SQLite 支持 FTS5 与 `trigram` 分词器时，`search` 会在 `.workbuddy/.hook-state/index.sqlite3` 按需建立并增量同步可丢弃的本地检索索引（普通会话开局不建库）；索引不可用、损坏、锁争用或遇到不支持的短词查询时自动回退原文直读，也可使用 `search --no-index` 或环境变量 `PM_DISABLE_INDEX=1` 强制直读，或用 `reindex` 手动重建索引。原文仍以 `.workbuddy/memory/` 下的 Markdown 为唯一权威来源。

结果显示任务标题和命中行，省略纯时间标签。仅标题命中时附首条摘要行。长标题和长正文行优先节选命中词附近的内容。每项最多显示 6 行正文，整个结果最多显示 40 项、4500 字符，超限时附截断提示。

从 0.9.1 起，接续任务、排查历史原因或定位相关代码文件时，可使用分层召回命令 `recall`（L1 摘要，返回标题、日期、来源行号、代码线索、未完成待办与 `TASK_ID`）和 `expand TASK_ID`（L2 展开，从权威 Markdown 原文核对并输出任务上下文、代码线索、治理状态与 L3 原文位置，超长时按行边界截断并标记）。`recall` 支持 `--file`、`--limit`、`--since`、`--include-history`、`--json`、`--no-index`，无充分证据时返回空列表；`expand` 在标识缺失或歧义时非零退出并提示重新检索，不会静默展开到其他任务。

### 记忆治理与诊断

所有治理状态均以围栏代码块外的 Markdown 事件为唯一持久依据，SQLite 索引仅保存派生视图，删除并重建索引后重放结果保持一致。待办销项继续沿用既有的 `待办：` / `已完成：` / `已取消：` 与 30 天窗口规则，不引入第二套待办系统。

重放时先处理无日期的基线约定，再按日期和日志内的物理顺序应用事件。因而 `MEMORY.md` 中的旧事件不会覆盖后续恢复。明确替代会解除相应冲突，恢复会清除当前替代关系并保留时间线。使用 `govern supersede --by` 时请选择有效或待核实的真实任务。通过 `--body` 新建结论时，正文不得额外夹带其他治理事件、任务标识或回执。文本版 `recall --include-history` 按字符预算显示时间线，完整事件可用 `--json` 核对。

#### 任务类型与状态事件格式

任务可选标注 `- 类型：决策|修复|约定|待办`。明确的状态与关系变更可通过 `draft → append` 或 `govern ... --apply` 追加到当日日志，未知格式或围栏代码块内的示例均按普通正文忽略；格式错误的治理行仅产生诊断，不会静默改变其他任务。

```markdown
# 升级 Python 运行时约定到 3.13

- 类型：约定
- 后端统一使用 Python 3.13。
- 治理：替代 t_101010101010｜依据：Python 3.13 性能与类型特性更完善
```

| 语法（围栏外） | 操作与状态转移 | 说明 |
| --- | --- | --- |
| `- 治理：替代 <旧ID> [替代为 <新ID>]｜依据：<说明>` | `<旧ID>` → `已替代`（`superseded`），建立 `supersedes` 关系 | 省略 `<新ID>` 时默认以当前任务为替代来源；拒绝自引用与循环替代。 |
| `- 治理：停用 <ID>｜依据：<说明>`（别名 `失效` / `停止召回`） | `<ID>` → `已失效`（`invalidated`） | 从默认 `recall` 中隐藏；**不删除原文**，`read`、`search`、`expand`、`recall --include-history` 及原文件仍可见。 |
| `- 治理：恢复 <ID>｜依据：<说明>` | `<ID>` → `有效`（`active`） | 恢复默认 `recall` 召回并清除激活中的冲突/停用状态，历史时间线保留。 |
| `- 治理：待核实 <ID> [关联 <冲突ID>]｜依据：<说明>` | `<ID>` → `待核实`（`needs_review`） | 显式标记冲突或待复核；两条未显式替代的同类约定冲突也会自动标为 `待核实`，不靠日期自动判定。 |
| `- 治理：引用 <ID>｜依据：<说明>` / `- 治理：关联 <ID>｜依据：<说明>` | 建立 `references` / `relates` 关系 | 不改变目标任务的有效状态。 |

#### 停止召回与永久清除的边界

- **停止召回（`govern suppress`）**：仅追加治理事件、将目标任务排除出默认 `recall`，**原文完整保留在 `.workbuddy/memory/` 中**，且仍可通过 `read`、`search`、`expand <TASK_ID>`、`recall --include-history` 或直接打开 Markdown 文件读取；可随时通过 `govern restore --apply` 恢复。
- **永久清除（`govern purge`）** 仅用于用户明确授权物理遗忘的记录。先核对长期笔记、日期日志、归档、草稿、SQLite 索引、临时文件及数据库日志七类影响清单，确认目标、行号和 Git 边界后才可传入 `--confirm <TOKEN>`。普通记录仍严禁直接编辑日期日志。此命令无法清理 Git 暂存区、提交历史、远程仓库或外部备份。

#### 清除范围与中断恢复

- 专用模块 `hooks/memory_purge.py` 与召回共用 Markdown 分段规则。只移除目标、精确识别的纯治理记录及关联事件行。默认保留普通摘要引用，`--include-summary` 额外移除长期笔记中围栏外提及目标 ID 的行。原始字节、换行及回执按行保留。遇到路径链接、任务分段变化或无关派生 ID 漂移会拒绝执行。
- 草稿仅按完整标题和正文或明确的任务标识注释识别。引用任务 ID 和相同文件名的待办会保留，列入 `review_drafts`。多任务草稿只切除命中段。请核对预览列出的保留项和手工改写的摘要。
- 确认口令绑定工作区、目标、选项和受影响文件快照。执行时依次持有草稿锁、追加锁和索引锁。改写 Markdown 时先保留原件，再独占发布。遇到并发换稿时停止，核对原路径与同目录的 `saved-*.pending`，妥善保存独立修改后再恢复。仅在原有索引存在且 Git 检查通过时洁净重建。清除跨文件分阶段执行，无法整体回滚。
- 出现占用、文件变化或重建失败时，保留 `.workbuddy/.hook-state/purge-journal.json`。事务期间暂停追加、归档、过期草稿清理和常规索引写入，仍可直读。用 `doctor` 查看阶段，排除故障后以相同任务 ID、原 `--include-summary` 选项重新预览，核对后重试原确认命令。即使目标原文已移除也可继续。若有新草稿或文件内容无法匹配原清单，请先核对变动，勿直接删除事务日志。

### 记录成果与补写

两个客户端在会话开局提供规则、概况、读取命令和草稿准备命令。每轮开始静默建立基线，Codex 的轮次钩子不再配置额外的状态提示。Antigravity 在工作目录等于挂载根时跳过 Git 根目录探测，仍会启动 Python。若长对话丢失开局命令，可新开聊天恢复。

有值得记录的成果时按以下步骤写入。

1. 运行开局给出的 `draft --session <会话哈希> --workspace <工作区>` 命令。脚本只查该会话的状态，返回完整的 `append` 命令，自动填好当轮回执和 `.workbuddy/.hook-state/<回执>.md` 的绝对路径。状态无效时拒绝准备，不按时间猜测会话。
2. 核对该路径是否已有草稿，将本轮任务合并为 UTF-8 Markdown，执行返回的命令。校验失败时修改草稿、重试原命令。跨轮重试也用原命令，避免把旧稿绑定到新回执。
3. `Stop` 找到回执后跳过扫描。工作区有变化且仍未记录时，最多提醒一次。确需补写时，在开局 `draft` 命令末尾加空格和提示中的回执，按返回命令写入。显式回执优先，允许 Codex 清理状态后重试。其他会话改动和临时产物无需记录。

开局缺少会话 ID 时可以直接运行不带会话参数的 `draft`，脚本为本次手工写入生成独立回执。此时无法保证自动去重提醒，整轮缺少 ID 时也不会触发补写。已记录的内容无需重复。

### 异常恢复与扫描范围

Codex 收到与当前回合相同的 `session_id` 和 `turn_id` 时复用原始基线。两个客户端都先在锁内登记回执，再在锁外扫描。扫描完成时仅在该回合仍处于等待扫描的状态下写回结果。新回合已经开始或结束时，旧扫描不会覆盖或恢复状态。

Antigravity 在同一轮后续调用中复用基线，并保留同会话的 `.backup` 副本。主状态丢失或损坏时，后续调用或 `Stop` 可以恢复原基线、回执和续跑标记。两份状态均丢失时只能重建基线，无法判断之前的变更。正常结束后清理两份状态。续跑中断后，当 `invocationNum` 为 0 且 `initialNumSteps` 变化时重新建立基准。

Git 扫描和目录遍历都跳过 `__pycache__`、`.pytest_cache`、`.mypy_cache` 和 `.ruff_cache`，其他未忽略的生成文件仍可能触发提醒。

Windows 下，当工作区加上状态文件名或备份后达到 260 个 UTF-16 代码单元时，插件内部使用扩展路径，保留原工作区参数。请原样使用 `draft` 返回的命令，包括草稿路径的 `\\?\` 前缀。

在有效工作区内，Hook 处理异常、基线或结束扫描超限（`ScanLimit`）、扫描方式变化（`ScanModeChanged`）或扫描算法版本变化（`ScanAlgoChanged`）时，插件会尝试将最近一次诊断覆盖写入 `.workbuddy/.hook-state/last-error.txt`。运行 `status` 查看时间、阶段或事件名、异常类型及可用的错误码。文件不保存提示词、会话标识、路径、异常消息或正文。此记录是历史信息，成功后仍保留。工作区不可写、事件无效或项目已暂停时，可能没有诊断记录。

长期约定保存在 `.workbuddy/memory/MEMORY.md`。用户要求记住或更正稳定约定，或主要子系统架构、部署边界、外部契约与持久文档入口确立或变更时，助手创建或原地更新长期笔记，并在当天记录这次变更。长期笔记控制在 3000 字符内，超出时 `read` 按行边界截断（仅当单行超过 3000 字符时回退按字符截断）并附截断提示，同时开局概况与 `status` 都会提示超限；已有 `AGENTS.md`、`README.md` 等项目文档时，不重复摘抄，只留下相对路径和查阅用途。

## 日志草稿

从 0.6.0 起，每项任务必须有标题和非空正文；日期日志应始终通过 `append` 在当天文件末尾追加，不直接手工编辑历史或当日日志。普通问答、单纯查看、仅“保存报告/评审到文件”的回合及其他仓库工作无需记录，未提交的多轮评审与修复合并为精炼结论。草稿直接以 `# 任务标题` 开头，每件独立任务另起一级标题。同一任务内有多项内容时分点写，简单任务可用一句话。下面是一份包含两项任务的草稿。

```markdown
# 修复空表导出超时

- 在 `src/export.py` 处理空结果，直接返回带表头的文件。
- 待办：补充大表分页导出的回归用例

### 验证

- 空表保留列名，普通报表的列顺序和数据保持一致。

# 更新部署文档

- 补充回滚命令和检查步骤。
```

插件将每项任务写成 `## HH:MM 任务标题`，按顺序追加到本地当天的 `.workbuddy/memory/YYYY-MM-DD.md`。整批只在末尾记录一次回执，重复回执不会再次追加。去重覆盖截至当天的所有日期日志和归档中的 Markdown，兼容旧版 Codex 标记。仅识别围栏代码块外单独成行的回执注释，展示示例时请使用围栏代码块。历史日志保持原样，开局概况仍跳过只有时间的旧标题。

- 有一级标题时，其前面只能有空行，正文中的 `##` 小节自动改为 `###`。没有一级标题时，仅单个首行 `## 标题` 可用于单任务；缺少一级标题但包含多个 `##` 标题时命令会报错，要求每项独立任务改用 `# 任务标题`。更深层级与围栏代码块保持原样。
- 围栏代码块必须闭合。结束围栏单独占一行，使用与开头相同的反引号或波浪号，数量至少与开头相同。缺少结束围栏时，错误提示会指出起始行。行首的行内代码按普通正文处理。
- 单任务可指定 `--title`，覆盖并移除首行的一级或二级标题，保留三级及以下小节。标题去掉开头的日期和时间后必须非空。
- 正文每行有效长度上限为 300 字符，包括单行列表项。计算时忽略缩进、引用和列表前缀、明确的 URL 和路径，跳过围栏代码块与 Markdown 表格行。`修改了./src/app中的配置` 里的路径不计入长度，`轮换/Max-Age` 按正文计数。请将长段落按事项拆行。
- 任一任务校验失败时，命令非零退出，整批不写入，也不会新建记忆目录或锁文件。按错误提示中的原始行号修改草稿，用同一回执重试。
- 只有实际写入日志后，才会自动清理直接位于 `.workbuddy/.hook-state/` 下的常规非符号链接 `.md` 草稿文件（不限于 `<回执>.md`，从子目录用含 `..` 的相对路径指定也会清理）。清理前核对文件身份和内容。若写入期间换过草稿，保留新稿。若恰好在清理改名时发生替换，按提示核对同目录下的 `saved-<随机标识>.md`。重复回执仍返回成功并输出原日志路径，使用 `--file` 时保留草稿并在标准错误中提示未追加。请及时核对，过期草稿仍按一天的规则清理。外部文件及通过链接指向的草稿保留。
- 仅对跨会话未完成事项单起一行写 `- 待办：说明`（不记录“等待用户确认/审批/提供……”等单轮交互等待；也兼容加粗格式 `- **待办：说明**`）。完成或取消时，复制 `read` 或 `todos` 显示的完整 ID，写 `- 已完成：<ID>` 或 `- 已取消：<ID>`，ID 后可用空格分隔简注。也可写 `- 已完成：说明` 或 `- 已取消：说明` 精确匹配原文。
- ID 按销项记录当日近 30 天内、该行之前仍未完成的事项匹配。前缀对应多项时不销项，即使其中一项之后过期或移入归档，旧记录也不会自动生效。必要时会回查归档以还原当时的候选项，已归档事项不会重新列入 `todos`。

当存在超过 30 天的日志时，`read` 和 `status` 会按需提示提炼并归档。确认长期笔记已合并仍有效的结论后，用 `archive` 子命令把超过 30 天的原日志移入 `.workbuddy/memory/archive/`（保留原文件名和原文，同名归档已存在时不覆盖）；如果被归档的日志中仍有未销项的 `待办：`，`archive` 会打印非阻塞提醒列出这些条目，但不会阻止归档。回合基准存放在由 Git 忽略的 `.workbuddy/.hook-state/`。

## 手动命令

需要查看草稿格式、批量任务示例和待办销项规则时，运行 `append --help`。仅运行 `draft` 会返回追加命令，不会写入日志。

```sh
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" status
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" read
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" todos
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" append --file entry.md
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" append "补充空表导出的示例，并核对列名。" --title "更新导出示例"
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" search 导出 空表 --since 2026-12-01
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" search 导出 空表 --no-index
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" recall "上次导出超时的原因" --limit 5
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" recall "Python 版本约定" --include-history
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" recall "接着做分页测试" --file src/export.py --limit 3 --json
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" expand TASK_ID
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" explain "导出超时"
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" doctor
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" stats
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" govern suggest
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" govern supersede OLD_TASK_ID --by NEW_TASK_ID --reason "升级约定" [--apply]
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" govern suppress TASK_ID --reason "停止默认召回" [--apply]
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" govern restore TASK_ID --reason "重新启用" [--apply]
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" govern purge TASK_ID --reason "永久遗忘" [--include-summary] [--confirm TOKEN]
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" reindex
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" archive
```

手工追加内联正文或 `--stdin` 时，单独使用 `--session` 会绑定执行时的当前轮次，仅限当轮立即写入。延迟执行或跨轮重试请用 `draft` 返回的固定命令。既无回执也无会话参数的手工追加不会抵消任何会话的提醒。

手动读写时，从对应工作区运行脚本，并按实际位置调整脚本路径。`todos` 列出近 30 天内全部未完成事项及其 `[<ID>]`、日期和内容；`append` 还支持 `--stdin` 从标准输入读取 UTF-8 正文，`--title` 可以指定任务标题（优先于正文开头的标题）。`status` 用于检查版本、工作区路径、启用状态、笔记长度与超限提示、最近回执、未完成事项以及 Git 忽略与 worktree 状态。

Codex 的 Git 项目使用当前工作树根目录。Antigravity 在已挂载项目范围内定位 Git 根，若项目只挂载了子目录，则以该子目录为边界。两个客户端打开相同的项目根目录时，读写的是同一套文件。普通目录按各客户端打开的工作区定位。无项目的 Antigravity 对话跳过记忆。

并行聊天在同一个工作树运行时，文件变化可能来自另一个聊天。补写提示会让助手先核实归属。在项目里创建空文件 `.workbuddy/memory.disabled` 可以暂停该项目的记忆操作。

Codex 可运行 `codex plugin remove project-memory@project-memory` 卸载。Antigravity 可以在 **Customizations → Hooks** 禁用全局组，或在 **Customizations → Installed** 卸载原生插件。已保存的项目 Markdown 保留在工作区。

## 项目记忆的 Git 忽略规则

本仓库的根 `.gitignore` 已忽略 `.workbuddy/`，包括 `.workbuddy/memory/` 下的长期笔记、日期日志和归档。普通 `git add .` 不会加入这些未跟踪文件。

在其他项目中使用插件时，如需仅在本机保留记忆，请在那个项目的根 `.gitignore` 加一行 `.workbuddy/memory/`（可用 `status` 子命令核对忽略和跟踪状态）。插件不会替项目修改记忆的忽略规则，也不会因日志已被 Git 跟踪而停止追加。

`status` 同时核对记忆目录、长期笔记、当日日志、归档示例路径和追加锁的忽略规则，检查现有未忽略文件，并单独列出已跟踪文件数量。仅忽略 `MEMORY.md` 不代表日期日志也被忽略。针对特定未来日期的例外规则，请另行核对。

Git 忽略规则只对尚未跟踪的文件生效。旧日志若已被跟踪，依然可能随提交进入仓库。需要停止跟踪时，可在相应工作区运行 `git rm -r --cached -- .workbuddy/memory/` 并提交索引变更；本地文件会保留，已有提交历史不会改变。不要用 `git add -f` 强制添加本地记忆。

## 执行内容

两个客户端的 Hook 都调用同一个 `project_memory.py`。事件为空、工作目录无效、缺少必要的回合标识或遇到异常时，Hook 返回 `{}` 并正常退出。每轮开始只清理 `.workbuddy/.hook-state/` 下超过一天的 64 位小写十六进制命名的回合 JSON 文件和恢复副本，以及直接位于该目录下的常规非符号链接 `.md` 草稿文件。

Git 项目用 `git ls-files` 列出文件，没有 Git 或 Git 不可用时改用目录遍历。两种方式都只用文件名、大小和修改时间判断变化，跳过链接目录和不可读条目。Git 命令超时或非 Git 目录遍历超过 5 秒 / 50000 个条目时直接放行，避免触发 Hook 超时，也会在开局和结束使用不同扫描方式时避免误报。即使 Git 索引仍保留被替换目录下的文件，也会先检查父目录。读取含非法 UTF-8 字节的笔记或日志时按替换字符容错，日报预览按行处理长日志，保留最近任务，回执按文件分块筛查，只对命中候选回执的文件从头解析围栏。

Windows 安装程序使用 PowerShell 的编码命令处理带空格的启动路径。Codex 包内的命令调用 `hooks/run-hook.cmd`，Antigravity 全局配置使用安装时的 Python 解释器和脚本绝对路径（原生插件包根的 `hooks.json` 则直接调用 `PATH` 上的 `python`）。

[Codex Hooks 文档](https://learn.chatgpt.com/docs/hooks) · [Antigravity Hooks 文档](https://antigravity.google/docs/hooks/) · [Antigravity 插件文档](https://antigravity.google/docs/build-plugins/)
