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

Antigravity 安装程序合并 `~/.gemini/config/hooks.json`，只更新 `project-memory` 组，并保留该组原有的启用状态。桌面端通过 **Customizations → Hooks** 查看。也可以在已安装 `agy` 且 `python` 命令可用的环境，通过 `agy plugin install ./plugins/project-memory` 安装同一个原生插件包。每个 Antigravity 配置只选一种安装方式。

更新时运行 `git pull`，再重复原安装命令。另一个客户端可以在同一工作区直接读回已有记忆。

## 工作区行为

| 阶段 | Codex | Antigravity App |
| --- | --- | --- |
| 注入项目记忆 | `SessionStart` 在开局、恢复及压缩后读取。 | `SessionStart` 在新聊天开局读取。 |
| 记录本轮基准 | `UserPromptSubmit` 记录文件状态并给出日志回执。 | `PreInvocation` 在一次执行的首个模型调用前记录文件状态并给出日志回执。 |
| 漏记时补写 | `Stop` 检测有文件变化且无本轮日志时，请助手核实并补写一次。 | `Stop` 在正常结束且后台任务已完成时做同样的检查，续跑、中断或报错时放行。 |

长期约定保存在 `.workbuddy/memory/MEMORY.md`。每日成果追加到 `.workbuddy/memory/YYYY-MM-DD.md`。启动时读取长期记忆和今天、昨天的日志。纯调研等无文件变化的成果仍按交付规则记录。回合基准存放在由 Git 忽略的 `.workbuddy/.hook-state/`。

新建日期日志以 `# YYYY-MM-DD` 开头，每项实质性工作按 `## HH:MM 任务标题` 分节。正文按实际情况写目标、改动、决策、验证和下一步。长期记忆按项目需要分节记录概况与边界、技术栈和入口、关键决策、长期维护规则或已确认的常见问题。已有项目文档时，在记忆里留下相对路径和查阅用途，详细内容以对应文档为准。

原有 WorkBuddy 日志保留原文，插件只追加新节。长日志的启动预览在原有字符预算内优先放入完整的最近任务节。遇到单节过长时，保留任务标题和靠后的记录，完整内容可按需回查。

```sh
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" append "- 验证：回归测试通过" --title "修复导出超时"
```

手动追加时，从需要记录的工作区运行该脚本，按实际位置调整脚本路径。

Codex 的 Git 项目使用当前工作树根目录。Antigravity 在已挂载项目范围内定位 Git 根，若项目只挂载了子目录，则以该子目录为边界。两个客户端打开相同的项目根目录时，读写的是同一套文件。普通目录按各客户端打开的工作区定位。无项目的 Antigravity 对话跳过记忆。

并行聊天在同一个工作树运行时，文件变化可能来自另一个聊天。补写提示会让助手先核实归属。在项目里创建空文件 `.workbuddy/memory.disabled` 可以暂停该项目的记忆操作。

Codex 可运行 `codex plugin remove project-memory@project-memory` 卸载。Antigravity 可以在 **Customizations → Hooks** 禁用全局组，或在 **Customizations → Installed** 卸载原生插件。已保存的项目 Markdown 保留在工作区。

## 执行内容

两个客户端的 Hook 都调用同一个 `project_memory.py`，只访问选定工作区的记忆文件和辅助状态，用文件元数据判断项目是否发生变化。Windows 安装程序使用 PowerShell 的编码命令处理带空格的启动路径。Codex 包内的命令调用 `hooks/run-hook.cmd`，Antigravity 全局配置使用安装时的 Python 解释器和脚本绝对路径。

[Codex Hooks 文档](https://learn.chatgpt.com/docs/hooks) · [Antigravity Hooks 文档](https://antigravity.google/docs/hooks/) · [Antigravity 插件文档](https://antigravity.google/docs/build-plugins/)
