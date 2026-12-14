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

桌面端通过 **Customizations → Hooks** 查看。也可以在已安装 `agy` 且 `python` 命令可用的环境，通过 `agy plugin install ./plugins/project-memory` 安装同一个原生插件包。每个 Antigravity 配置只选一种安装方式。

更新时运行 `git pull`，再重复原安装命令。另一个客户端可以在同一工作区直接读回已有记忆。

## 工作区行为

| 阶段 | Codex | Antigravity App |
| --- | --- | --- |
| 提供项目记忆规则与概况 | `SessionStart` 在开局、恢复及压缩后提供规则、记忆概况和读写命令。 | `SessionStart` 在新聊天开局提供规则、记忆概况和读写命令。 |
| 记录本轮基准 | `UserPromptSubmit` 记录文件状态，提示草稿格式并提供回执。 | `PreInvocation` 在一次执行的首个模型调用前记录文件状态，提示草稿格式并提供回执。 |
| 漏记时补写 | `Stop` 检测有文件变化且无本轮日志时，请助手核实并补写一次。 | `Stop` 在正常结束且后台任务已完成时做同样的检查，续跑、中断或报错时放行。 |

开局附带简短的记忆概况（是否已有长期笔记、日志篇数与最近日期、未完成事项数量以及最近 3 条任务标题），帮助助手识别与历史相关的请求。只有任务涉及项目修改、续接、未完成事项或历史时，助手才用 `read` 读取记忆正文；通用问答和简单查看指定文件可直接进行。

`read` 依次读取 `MEMORY.md`、实际存在的最近两篇日期日志（从新到旧）、再往前至多 3 篇日志的任务标题，并汇总近 30 天内未销项的 `待办：` 记录。单篇日志预览上限为 1500 字符；存在两篇近期日志时共享 3000 字符总预算，较短的一天会把剩余空间让给另一天。回查更早记录时，用内置 `search` 子命令跨平台检索长期笔记、日期日志和归档，无需额外安装 `rg`。

两个客户端只在会话开局给出完整读写命令。之后每轮提供一句格式提醒和一个 32 位回执。助手把追加命令中两处 `<回执>` 替换成同一回执，将本轮全部任务写入 `--file` 指定的 UTF-8 Markdown 草稿，再执行一次追加命令。草稿使用工作区下 `.workbuddy/.hook-state/<回执>.md` 的绝对路径，目录不存在时先创建。从子目录执行也要保留 `--workspace`。

`Stop` 找到本轮回执后会跳过文件扫描。Antigravity 请求补写时保留原回执，续跑期间不再生成第二个回执，最终空闲的 `Stop` 清理状态。若续跑中断，新回合首个调用的 `invocationNum` 为 0 且 `initialNumSteps` 变化时会重新建立基准。

长期约定保存在 `.workbuddy/memory/MEMORY.md`。用户要求记住或更正稳定约定，或本轮确认了跨会话长期有效的项目边界、关键入口、外部契约与维护规则时，助手创建或原地更新长期笔记，并在当天记录这次变更。长期笔记控制在 3000 字符内，超出时 `read` 与 `status` 都会提示截断；已有项目文档时，只留下相对路径和查阅用途。

## 日志草稿

从 0.6.0 起，每项任务必须有标题和非空正文。普通问答和简单查看无需记录。草稿直接以 `# 任务标题` 开头，每件独立任务另起一级标题。同一任务内有多项内容时分点写，简单任务可用一句话。下面是一份包含两项任务的草稿。

```markdown
# 修复空表导出超时

- 在 `src/export.py` 处理空结果，直接返回带表头的文件。
- 待办：补充大表分页导出的回归用例

### 验证

- 空表保留列名，普通报表的列顺序和数据保持一致。

# 更新部署文档

- 补充回滚命令和检查步骤。
```

插件将每项任务写成 `## HH:MM 任务标题`，按顺序追加到本地当天的 `.workbuddy/memory/YYYY-MM-DD.md`。整批只在末尾记录一次回执，重复回执不会再次追加。历史日志保持原样，开局概况仍跳过只有时间的旧标题。

- 有一级标题时，其前面只能有空行。没有一级标题时，首个非空行的 `## 标题` 可用于单任务。正文中的 `##` 小节自动改为 `###`，更深层级与围栏代码块保持原样。
- 围栏代码块必须闭合。结束围栏单独占一行，使用与开头相同的反引号或波浪号，数量至少与开头相同。缺少结束围栏时，错误提示会指出起始行。行首的行内代码按普通正文处理。
- 单任务可指定 `--title`，覆盖并移除首行的一级或二级标题，保留三级及以下小节。标题去掉开头的日期和时间后必须非空。
- 正文每行有效长度上限为 300 字符，包括单行列表项。计算时忽略缩进、引用和列表前缀、明确的 URL 和路径，跳过围栏代码块与 Markdown 表格行。`修改了./src/app中的配置` 里的路径不计入长度，`轮换/Max-Age` 按正文计数。请将长段落按事项拆行。
- 任一任务校验失败时，命令非零退出，整批不写入，也不会新建记忆目录或锁文件。按错误提示中的原始行号修改草稿，用同一回执重试。
- 追加成功后自动清理 `.workbuddy/.hook-state/<回执>.md`，从子目录用含 `..` 的相对路径指定草稿也会清理。外部文件及通过链接指向的草稿保留。
- 用 `- 待办：说明` 记录后续事项，完成后用相同说明写 `- 已完成：说明` 即可销项。

完成实质性工作时，助手按需蒸馏超过 30 天的日志。确认长期笔记已合并仍有效的结论后，用 `archive` 子命令把超过 30 天的原日志移入 `.workbuddy/memory/archive/`（保留原文件名和原文，同名归档已存在时不覆盖）。回合基准存放在由 Git 忽略的 `.workbuddy/.hook-state/`。

## 手动命令

```sh
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" status
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" read
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" append --file entry.md
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" append "补充空表导出的示例，并核对列名。" --title "更新导出示例"
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" search 导出 空表 --since 2026-12-01
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" archive
```

手动读写时，从对应工作区运行脚本，并按实际位置调整脚本路径。`append` 还支持 `--stdin` 从标准输入读取 UTF-8 正文，`--title` 可以指定任务标题（优先于正文开头的标题）。`status` 用于检查版本、工作区路径、启用状态、笔记长度、最近回执、未完成事项以及 Git 忽略与 worktree 状态。

Codex 的 Git 项目使用当前工作树根目录。Antigravity 在已挂载项目范围内定位 Git 根，若项目只挂载了子目录，则以该子目录为边界。两个客户端打开相同的项目根目录时，读写的是同一套文件。普通目录按各客户端打开的工作区定位。无项目的 Antigravity 对话跳过记忆。

并行聊天在同一个工作树运行时，文件变化可能来自另一个聊天。补写提示会让助手先核实归属。在项目里创建空文件 `.workbuddy/memory.disabled` 可以暂停该项目的记忆操作。

Codex 可运行 `codex plugin remove project-memory@project-memory` 卸载。Antigravity 可以在 **Customizations → Hooks** 禁用全局组，或在 **Customizations → Installed** 卸载原生插件。已保存的项目 Markdown 保留在工作区。

## 项目记忆的 Git 忽略规则

本仓库的根 `.gitignore` 已忽略 `.workbuddy/`，包括 `.workbuddy/memory/` 下的长期笔记、日期日志和归档。普通 `git add .` 不会加入这些未跟踪文件。

在其他项目中使用插件时，如需仅在本机保留记忆，请在那个项目的根 `.gitignore` 加一行 `.workbuddy/memory/`（可用 `status` 子命令核对忽略和跟踪状态）。插件不会替项目修改记忆的忽略规则，也不会因日志已被 Git 跟踪而停止追加。

Git 忽略规则只对尚未跟踪的文件生效。旧日志若已被跟踪，依然可能随提交进入仓库。需要停止跟踪时，可在相应工作区运行 `git rm -r --cached -- .workbuddy/memory/` 并提交索引变更；本地文件会保留，已有提交历史不会改变。不要用 `git add -f` 强制添加本地记忆。

## 执行内容

两个客户端的 Hook 都调用同一个 `project_memory.py`。事件为空、工作目录无效、缺少必要的回合标识或遇到异常时，Hook 返回 `{}` 并正常退出。每轮开始只清理 `.workbuddy/.hook-state/` 下超过一天的 64 位小写十六进制回合 JSON 文件和临时 Markdown 草稿。

Git 项目用 `git ls-files` 列出文件，没有 Git 或 Git 不可用时改用目录遍历。两种方式都只用文件名、大小和修改时间判断变化，跳过链接目录和不可读条目。Git 命令超时或非 Git 目录遍历超过 5 秒 / 50000 个条目时直接放行，避免触发 Hook 超时，也会在开局和结束使用不同扫描方式时避免误报。即使 Git 索引仍保留被替换目录下的文件，也会先检查父目录。读取含非法 UTF-8 字节的笔记或日志时按替换字符容错，日报预览按行处理长日志，保留最近任务，回执从文件末尾分块查找。

Windows 安装程序使用 PowerShell 的编码命令处理带空格的启动路径。Codex 包内的命令调用 `hooks/run-hook.cmd`，Antigravity 全局配置使用安装时的 Python 解释器和脚本绝对路径。

[Codex Hooks 文档](https://learn.chatgpt.com/docs/hooks) · [Antigravity Hooks 文档](https://antigravity.google/docs/hooks/) · [Antigravity 插件文档](https://antigravity.google/docs/build-plugins/)
