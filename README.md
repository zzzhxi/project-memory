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
| 提供项目记忆规则 | `SessionStart` 在开局、恢复及压缩后提供规则和读写命令。 | `SessionStart` 在新聊天开局提供规则和读写命令。 |
| 记录本轮基准 | `UserPromptSubmit` 记录文件状态，本轮提示只带一个日志回执。 | `PreInvocation` 在一次执行的首个模型调用前记录文件状态，本轮提示只带一个日志回执。 |
| 漏记时补写 | `Stop` 检测有文件变化且无本轮日志时，请助手核实并补写一次。 | `Stop` 在正常结束且后台任务已完成时做同样的检查，续跑、中断或报错时放行。 |

只有任务涉及项目修改、续接或历史时，助手才用 `read` 读取记忆正文。通用问答和简单查看指定文件可直接进行。读取顺序是 `MEMORY.md`，然后是实际存在的最近两篇日期日志，从新到旧。即便几天没有记日志，也能找到上次工作的记录。回查早期问题时，用 `rg --hidden` 按日期或关键词搜索对应记忆和归档。

完整的读取和追加命令只在会话开局给出一次。之后每轮只注入一句提示和 32 位回执，正文写入开局给出的追加命令，回执放在正文之后。这样每轮上下文不重复携带 Python 和脚本路径。

两端的开局命令都用 `--workspace` 固定项目根目录。从子目录执行时保留这个参数。手动追加并带回执时，参数顺序为 `append "日志正文" 回执 --workspace "工作区路径"`。

`Stop` 找到本轮回执后会跳过文件扫描。Antigravity 请求补写时保留原回执，续跑期间不再生成第二个回执，最终空闲的 `Stop` 清理状态。若续跑中断，新回合首个调用的 `invocationNum` 为 0 且 `initialNumSteps` 变化时会重新建立基准。

长期约定保存在 `.workbuddy/memory/MEMORY.md`。用户要求记住或更正稳定约定时，助手创建或原地更新长期笔记，并在当天记录这次决定。长期笔记控制在 3000 字符内，适合记录项目边界、关键入口、稳定决策和已确认的维护规则。已有项目文档时，留下相对路径和查阅用途。

有跨会话价值的内容只追加到按本地日期命名的 `.workbuddy/memory/YYYY-MM-DD.md`。正文使用自由 Markdown，一次追加就是一条任务。插件在正文前补 `## HH:MM`：正文开头已有标题时取其中的文字作为任务标题，没有标题时只保留时间。同一条任务内部的后续小节用 `###`。普通问答和简单查看不写日志。每篇日志的读取预览至多 1500 字符，优先显示最近内容。

```markdown
## 14:32 修复空表导出超时

- 导出流程收到空结果后没有结束。在 `src/export.py` 加入空结果处理，直接返回带表头的文件。
- 空表导出的文件包含表头，普通报表的列顺序和数据保持一致。

### 追加

补充空表导出的示例，并核对示例中的列名与实际输出一致。
```

完成实质性工作时，助手按需蒸馏超过 30 天的日志。确认长期笔记已合并仍有效的结论后，再把原日志移入 `.workbuddy/memory/archive/`。日期日志始终保留原文。回合基准存放在由 Git 忽略的 `.workbuddy/.hook-state/`。

```sh
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" read
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" append "补充空表导出的示例，并核对列名。"
```

手动读写时，从对应工作区运行脚本，并按实际位置调整脚本路径。`--title` 可以指定任务标题，优先于正文开头的标题。

Codex 的 Git 项目使用当前工作树根目录。Antigravity 在已挂载项目范围内定位 Git 根，若项目只挂载了子目录，则以该子目录为边界。两个客户端打开相同的项目根目录时，读写的是同一套文件。普通目录按各客户端打开的工作区定位。无项目的 Antigravity 对话跳过记忆。

并行聊天在同一个工作树运行时，文件变化可能来自另一个聊天。补写提示会让助手先核实归属。在项目里创建空文件 `.workbuddy/memory.disabled` 可以暂停该项目的记忆操作。

Codex 可运行 `codex plugin remove project-memory@project-memory` 卸载。Antigravity 可以在 **Customizations → Hooks** 禁用全局组，或在 **Customizations → Installed** 卸载原生插件。已保存的项目 Markdown 保留在工作区。

## 项目记忆的 Git 忽略规则

本仓库的根 `.gitignore` 已忽略 `.workbuddy/`，包括 `.workbuddy/memory/` 下的长期笔记、日期日志和归档。普通 `git add .` 不会加入这些未跟踪文件。

在其他项目中使用插件时，如需仅在本机保留记忆，请在那个项目的根 `.gitignore` 加一行 `.workbuddy/memory/`。插件不会替项目修改记忆的忽略规则，也不会因日志已被 Git 跟踪而停止追加。

Git 忽略规则只对尚未跟踪的文件生效。旧日志若已被跟踪，依然可能随提交进入仓库。需要停止跟踪时，可在相应工作区运行 `git rm -r --cached -- .workbuddy/memory/` 并提交索引变更；本地文件会保留，已有提交历史不会改变。不要用 `git add -f` 强制添加本地记忆。

## 执行内容

两个客户端的 Hook 都调用同一个 `project_memory.py`。事件为空、工作目录无效、缺少必要的回合标识或遇到异常时，Hook 返回 `{}` 并正常退出。每轮开始只清理 `.workbuddy/.hook-state/` 下超过一天、以 64 位小写十六进制字符串命名的回合 JSON 文件。

Git 项目用 `git ls-files` 列出文件，没有 Git 或 Git 不可用时改用目录遍历。两种方式都只用文件名、大小和修改时间判断变化，跳过链接目录和不可读条目。Git 命令超时时直接放行，不降级为全盘遍历，也会在开局和结束使用不同扫描方式时避免误报。即使 Git 索引仍保留被替换目录下的文件，也会先检查父目录。读取含非法 UTF-8 字节的笔记或日志时按替换字符容错，日报预览按行处理长日志，保留最近任务，回执从文件末尾分块查找。

Windows 安装程序使用 PowerShell 的编码命令处理带空格的启动路径。Codex 包内的命令调用 `hooks/run-hook.cmd`，Antigravity 全局配置使用安装时的 Python 解释器和脚本绝对路径。

[Codex Hooks 文档](https://learn.chatgpt.com/docs/hooks) · [Antigravity Hooks 文档](https://antigravity.google/docs/hooks/) · [Antigravity 插件文档](https://antigravity.google/docs/build-plugins/)
