# Codex Project Memory

在本机安装一次。Codex 在每个本地项目启动、恢复或压缩后自动读取该项目的记忆，完成实质性工作后把摘要追加到项目日志。项目之间使用各自的文件，工作区记忆不随插件安装或发布。

## 安装

需要带插件和 Hooks 支持的 Codex CLI，以及 Python 3.10 或更新版本。Windows 使用 Python Launcher 或 PATH 上的 Python，macOS 和 Linux 使用 PATH 上的 `python3`。Git 用于识别仓库及其子目录。

```sh
git clone https://github.com/zzzhxi/codex-project-memory.git
cd codex-project-memory
python install.py
```

macOS 或 Linux 用 `python3 install.py`。安装脚本复制插件包到 Codex 的本地插件源，再通过 Codex CLI 注册并安装 `project-memory@codex-project-memory`。默认使用用户的 Codex 目录，也支持自定义 `CODEX_HOME`。私有仓库需要具有读取权限的 GitHub 账号。

在 Codex CLI 的 `/hooks`，或桌面端的 **设置 → Hooks**，审阅并信任 **Project Memory** 的三条 Hook。然后从一个本地项目打开新聊天。信任由 Codex 管理，安装脚本只注册和安装插件。安装后可以更换工作区使用同一套 Hook。

更新时在这个仓库运行 `git pull` 和 `python install.py`。如果新版 Hook 需要重新审阅，按 Codex 的提示操作。

## 工作区行为

| 事件 | 行为 |
| --- | --- |
| `SessionStart` | 注入写入规则、`MEMORY.md` 和今天、昨天的日志。新项目会先得到写入规则，首次记账时创建目录和日志。 |
| `UserPromptSubmit` | 快照当前项目的文件元数据，为本轮生成日志回执。 |
| `Stop` | 检测到项目文件变化且缺少本轮回执时，请 Codex 核实并补写一次。无文件变化的调研成果仍由 Codex 按交付规则记录。 |

Git 项目使用当前工作树的根目录。从普通目录打开项目时，使用该聊天的工作目录。每个项目独立保存 `.workbuddy/memory/MEMORY.md`、`.workbuddy/memory/YYYY-MM-DD.md` 和归档。项目已有的 Markdown 可以直接读回。回合检测使用忽略于 Git 的临时状态 `.workbuddy/.hook-state/`。项目根为用户主目录或磁盘根目录时跳过记忆操作。

如果多个聊天同时修改同一工作树，文件变化可能来自另一个聊天。补记提示会先让 Codex 核实归属。不同 Git 工作树分别存储自己的记忆。旧版项目已配置 `.workbuddy/project-memory.py` 的 Hooks 时，该项目继续使用旧版配置，避免重复注入和补记。

要暂停某个项目的插件，在项目内创建空文件 `.workbuddy/memory.disabled`。要从本机卸载，运行 `codex plugin remove project-memory@codex-project-memory`。项目已有的 Markdown 可继续由 Codex 或其他工具直接读取。

## Hook 执行内容

三个 Hook 调用随插件打包的 `project_memory.py`。Windows 配置中的 PowerShell 编码启动命令解码后如下，用于处理插件缓存路径中的空格。

```powershell
& (Join-Path $env:PLUGIN_ROOT 'hooks\run-hook.cmd'); exit $LASTEXITCODE
```

脚本仅操作当前项目的记忆文件与辅助状态，通过 Git 或文件元数据判断文件变化。项目摘要由当前 Codex 聊天生成。
