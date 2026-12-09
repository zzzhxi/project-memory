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
| 提供项目记忆规则 | `SessionStart` 在开局、恢复及压缩后提供规则和读写命令。 | `SessionStart` 在新聊天开局提供规则和读写命令。 |
| 记录本轮基准 | `UserPromptSubmit` 记录文件状态并给出日志回执。 | `PreInvocation` 在一次执行的首个模型调用前记录文件状态并给出日志回执。 |
| 漏记时补写 | `Stop` 检测有文件变化且无本轮日志时，请助手核实并补写一次。 | `Stop` 在正常结束且后台任务已完成时做同样的检查，续跑、中断或报错时放行。 |

只有任务涉及项目修改、续接或历史时，助手才用 `read` 读取记忆正文。通用问答和简单查看指定文件可直接进行。读取顺序是 `MEMORY.md`，然后是实际存在的最近两篇日期日志，从新到旧。即便几天没有记日志，也能找到上次工作的记录。回查早期问题时，用 `rg --hidden` 按日期或关键词搜索对应记忆和归档。

长期约定保存在 `.workbuddy/memory/MEMORY.md`。用户要求记住或更正稳定约定时，助手创建或原地更新长期笔记，并在当天记录这次决定。长期笔记控制在 3000 字符内，适合记录项目边界、关键入口、稳定决策和已确认的维护规则。已有项目文档时，留下相对路径和查阅用途。

有跨会话价值的交付、排障或决策追加到 `.workbuddy/memory/YYYY-MM-DD.md`。新文件以日期作标题，每项工作按 `## HH:MM 任务标题` 分节。交付写产出、关键入口、验证和遗留项，排障写症状、已排除的原因、可疑环节和下一步。普通问答和简单查看不写日志。每篇日志预览至多 1500 字符，优先保留最近的完整任务节。

完成实质性工作时，助手按需蒸馏超过 30 天的日志。确认长期笔记已合并仍有效的结论后，再把原日志移入 `.workbuddy/memory/archive/`。日期日志始终保留原文。回合基准存放在由 Git 忽略的 `.workbuddy/.hook-state/`。

```sh
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" read
python "/path/to/project-memory/plugins/project-memory/hooks/project_memory.py" append "- 验证：回归测试通过" --title "修复导出超时"
```

手动读写时，从对应工作区运行脚本，并按实际位置调整脚本路径。

Codex 的 Git 项目使用当前工作树根目录。Antigravity 在已挂载项目范围内定位 Git 根，若项目只挂载了子目录，则以该子目录为边界。两个客户端打开相同的项目根目录时，读写的是同一套文件。普通目录按各客户端打开的工作区定位。无项目的 Antigravity 对话跳过记忆。

并行聊天在同一个工作树运行时，文件变化可能来自另一个聊天。补写提示会让助手先核实归属。在项目里创建空文件 `.workbuddy/memory.disabled` 可以暂停该项目的记忆操作。

Codex 可运行 `codex plugin remove project-memory@project-memory` 卸载。Antigravity 可以在 **Customizations → Hooks** 禁用全局组，或在 **Customizations → Installed** 卸载原生插件。已保存的项目 Markdown 保留在工作区。

## 本地记忆不进入 Git

`.workbuddy/memory/` 只留在本机，包括 `MEMORY.md`、日期日志、`archive/` 和辅助文件。两个客户端仍然在同一个工作区共享这份本地记忆。首次追加会在该目录内写入忽略规则，让普通 `git add .` 跳过整个记忆内容；打开已有记忆的项目时也会补上规则。不会修改项目根的 `.gitignore`。

直接编辑长期笔记或整理归档之前，从对应工作区运行 Hook 给出的 `prepare` 命令。若需要给团队再加一层保护，可以在项目根的 `.gitignore` 加一行 `.workbuddy/memory/`（也覆盖只挂载子目录的情况）。请勿使用 `git add -f` 添加记忆。

如果旧版本的记忆已经被暂存或跟踪，忽略规则不会自动解除跟踪，新版会停止追加并保留本地文件。在记忆所在工作区运行以下命令，先核对列表，再只从 Git 索引移除，不删除磁盘文件：

```sh
git ls-files -- .workbuddy/memory/
git rm -r --cached -- .workbuddy/memory/
```

提交前查看 `git diff --cached --name-status -- .workbuddy/memory/`：旧文件应仅显示删除，不应出现新增或修改。提交这次删除只会停止后续跟踪；此前已经提交或推送的内容仍在 Git 历史里，插件不会改写历史。

## 执行内容

两个客户端的 Hook 都调用同一个 `project_memory.py`，只访问选定工作区的记忆文件和辅助状态，用文件元数据判断项目是否发生变化。Windows 安装程序使用 PowerShell 的编码命令处理带空格的启动路径。Codex 包内的命令调用 `hooks/run-hook.cmd`，Antigravity 全局配置使用安装时的 Python 解释器和脚本绝对路径。

[Codex Hooks 文档](https://learn.chatgpt.com/docs/hooks) · [Antigravity Hooks 文档](https://antigravity.google/docs/hooks/) · [Antigravity 插件文档](https://antigravity.google/docs/build-plugins/)
