# Project Memory 0.8.2 至 1.0.0 执行计划

**第一项工作是固定 0.8.1 基线，建立能同时发现漏记和性能退化的测试。** 完成后依次交付工作区扫描、可重建索引、任务召回和记忆治理，最后以跨客户端接续任务验收 1.0.0。

本文是执行清单。方框表示尚待完成，验收后填入证据再勾选。除明确标为现有入口的内容外，新文件名、命令、阈值及工期均为计划，开发时可根据实测修订并记录原因。

## 1. 路线与起点

| 阶段 | 交付结果 | 前置条件 | 预估投入 |
|---|---|---|---:|
| [0.8.1 收尾](#baseline) | 可复测的基线和发布状态 | 当前工作区 | 单列验收 |
| [0.8.2](#v082) | 大仓库扫描提速，保留变更检测和超时保护 | 固定基线 | 3～5 人日 |
| [0.9.0](#v090) | SQLite 增量索引，兼容原有搜索并支持回退 | 性能工具和对照样本 | 4～6 人日 |
| [0.9.1](#v091) | 按任务召回，按需展开原文，提供代码线索 | 索引与直读双路径 | 4～6 人日 |
| [0.9.2](#v092) | 识别失效信息，支持更正、遗忘与诊断 | 可追溯的任务标识 | 4～6 人日 |
| [0.9.3](#v093) | 修复治理、清除与跨平台兼容性问题 | 0.9.2 复审 | 单列验收 |
| [1.0.0](#v100) | 三平台回归、双端实机验收、同条件竞品对照 | 前四个阶段通过 | 3～5 人日 |

预计剩余 **18～28 人日**，未计入 0.8.1 发布等待、设备准备、外部工具安装授权和性能目标未达标时的返工。完成第一轮基准后重新估算。各阶段按表内编号依次执行，跨版本共用[测量规则](#metrics)和[发布清单](#release)。

<a id="baseline"></a>

### 0.8.1 基线与发布收尾

制定计划时，工作区位于 `release/0.8.1`，两个插件清单均为 0.8.1。分支起点 `3661f2a` 对应 0.8.0，0.8.1 的六个文件仍为本地修改。直接取这个提交做对照会漏掉全部修复。

上一轮 Windows 普通环境回归 85/85 通过，双端配置命令已在临时项目模拟通过。0.8.1 已修复全历史回执去重、围栏误判、Git 忽略误报、同轮重放、并发覆盖和长路径问题，并加入本地异常诊断。保留这些用例作为后续版本的回归基线。

**现在即可运行**，在仓库根目录使用 PowerShell。若 `python` 不可用，改用本机 Python 3.10 或更高版本的解释器。

```powershell
git status --short --branch
git rev-parse HEAD
git diff --stat HEAD
git diff --check HEAD
python -B -m unittest discover -s tests -v
python -B plugins/project-memory/hooks/project_memory.py status
```

- [x] **B1 固定版本**。2026-12-31 已于 `release/0.8.1`（`HEAD=3661f2a` + 6 个本地修改）核验 `python -B -m unittest discover -s tests -v`（85/85 通过）、`git diff --check HEAD` 及 `status`（`Project Memory 0.8.1`，Python 3.13.13，Git 2.55.0.windows.2），并在仓库外持久目录保存 0.8.1 插件包 7 文件副本与 SHA-256 清单（`project_memory.py` = `f9ec31e8...`），复制前后校验一致。保留工作区与暂存区，未混入私人记忆。
- [x] **B2 补齐发布证据**。2026-12-31 已将 0.8.1 提交至 `release/0.8.1`（`74db031`）、快进合并 `main` 并推送 `origin/main`；本机 Codex（`0.8.1` 缓存）与 Antigravity（原生插件目录）7 文件 SHA-256 校验一致、`status` 均显示 `0.8.1`，临时工作区双端模拟事件链均 PASS；0.8.1 后经 0.8.2–0.9.3 连续迭代，真机新开本地聊天验收已由 1.0.0（V7）双端实机确认收口。
- [x] **B3 确认比较对象**。已同步导出 `3661f2a`（0.8.0，7 文件，`project_memory.py` = `0aa5dd95...`）固定快照；`benchmarks/bench_memory.py` 与 `tests/test_fingerprint_diff.py` 均通过路径参数/`PM_BASELINE` 加载指定源码，不切换工作树分支。

### B1、B3 可直接运行的快照命令

在 0.8.1 工作区根执行一次。脚本从工作区读取未提交的 0.8.1 文件，从本地提交读取 0.8.0 文件。只复制该版本清单内的插件文件，不切换分支、不写入仓库。保留输出目录供后续比较；若快照跨越系统临时目录的清理周期，应另存到仓库外的持久目录。

```powershell
$env:PM_REPORTS = Join-Path ([IO.Path]::GetTempPath()) ("pm-bench-" + [guid]::NewGuid())
@'
from pathlib import Path
import hashlib, json, os, platform, subprocess

def git(*args):
    return subprocess.check_output(["git", *args])

base = Path(os.environ["PM_REPORTS"])
base.mkdir()
package = "plugins/project-memory"
for version, ref in [("0.8.1", None), ("0.8.0", "3661f2a")]:
    paths = (git("ls-files", "-z", "--", package) if ref is None else
             git("ls-tree", "-r", "-z", "--name-only", ref, "--", package))
    target = base / version
    hashes = {}
    for name in sorted(filter(None, paths.decode("utf-8").split("\0"))):
        src = Path(name)
        data = src.read_bytes() if ref is None else git("show", f"{ref}:{name}")
        dest = target / src.relative_to(package)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        if data != dest.read_bytes():
            raise RuntimeError(name)
        hashes[name] = hashlib.sha256(data).hexdigest()
    for host in [".codex-plugin", ".antigravity-plugin"]:
        if json.loads((target / host / "plugin.json").read_bytes())["version"] != version:
            raise RuntimeError(f"Unexpected version in {host}")
    report = dict(version=version, head=git("rev-parse", ref or "HEAD").decode().strip(),
                  source=ref or "working tree", python=platform.python_version(),
                  git=git("--version").decode().strip(), files=hashes)
    (base / f"{version}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(version, len(hashes), target)
'@ | python -B -
if ($LASTEXITCODE -ne 0) { throw "快照失败，请核对版本与文件清单" }
$env:PM_BASELINE = Join-Path $env:PM_REPORTS "0.8.1/hooks/project_memory.py"
$env:PM_ORIGINAL = Join-Path $env:PM_REPORTS "0.8.0/hooks/project_memory.py"
$pm = (Resolve-Path "plugins/project-memory/hooks/project_memory.py").Path
```

当前两个快照各应有 7 个插件文件。若清单发生变化，先核对未跟踪的新模块和安装包实际内容，再使用快照。后续命令默认沿用当前 PowerShell 会话。重开终端后，将 `$env:PM_REPORTS` 设为原目录，重新执行上面最后三行。

### 全程保持的约束

1. `.workbuddy/memory/MEMORY.md`、每日 Markdown 和 `archive/` 是记忆原文。原有格式无需迁移。索引可丢弃，任何缓存损坏都不得覆盖原文或改变回执去重结果。
2. Codex 与 Antigravity 仅在同一工作区根共享数据。保留 Git worktree、挂载子目录、无项目对话、链接目录、禁用标记和旧版 Hook 的现有边界。
3. 保持开局按需读取、轮次开始静默、补写最多一次。回执在扫描前登记，旧扫描不能覆盖新回合。沿用 `draft` 返回的固定命令重试，禁止将旧正文绑定到新回合。
4. 默认不增加生产依赖、后台服务、网络传输、原始聊天存档或额外模型调用。新增生产依赖需先核查适用性、维护状态和许可证并单独获准。语义模型留待词法检索评测后决策。
5. 仅在临时工作区制造测试数据、故障和大规模文件。测试产物、数据库、查询正文和真实日志均不进入 Git。不得修改用户项目的忽略规则。

<a id="metrics"></a>

## 2. 测量规则与验收门槛

### 2.1 先确定怎样算快、怎样算正确

| 指标 | 目标 | 判定方式 |
|---|---:|---|
| 万文件 Git 项目基线扫描 | P95 ≤ 500 ms | 已跟踪文件为主，分别测干净工作树和 10 个已修改文件。两组单独达标，统计完整有效的 `fingerprint()` |
| 10 万条任务的热检索 | P95 ≤ 50 ms | 固定快照、已建索引、进程内查询，含候选筛选、精确复核和结果格式化。按唯一词、常用词、组合词分组报告 |
| 大规模唯一关键词热检索 | 相对 0.8.0 ≥ 100 倍 | 同机同数据同查询集，以原始中位耗时除以新版中位耗时。先验证输出一致，另报相对 0.8.1 的结果 |
| 完整 CLI 与 Hook 墙钟时间 | 单独报告 P50、P95、最大值 | 包括进程启动、工作区定位、索引一致性检查及输出。相对上版 P95 退化超过 10% 时复测并定位，不能用内核数据替代 |
| 中文任务 Recall@5 | ≥ 95% | 使用冻结的留出集，按问题求召回率再取平均。无答案问题另计误报 |
| 正常开局额外上下文 | ≤ 500 tokens | 两端分别计入规则、概况、路径和完整命令。极长路径另列，命令不得截断 |
| 兼容性与数据完整性 | 固定用例零差异、零丢失、零重复 | 对照直读结果、原文件字节、回执数量、提醒次数和待办集合。超时放行单列 |
| 默认新增生产依赖与额外模型调用 | 均为 0 | 无网络、无模型密钥环境完成默认流程，核对依赖和调用记录 |

前期探索中，1 万条合成任务的特定查询曾测得进程内约 170 倍、含启动的 CLI 约 1.6 倍。样本少，且原型未包含完整更新流程。这些数字只用于选择实验方向。**尚无与 Memsearch 的同机实测结果。**

### 2.2 固定测试数据

| 数据组 | 构造方式 | 必测变化 |
|---|---|---|
| W 工作区 | 1 千、1 万、10 万个文件，Git 已跟踪、未跟踪、非 Git 分开 | 无变化、常规修改、脏文件再改、增删改名、暂存、提交、切换分支、缓存与忽略项 |
| M 记忆 | 1 千、1 万、10 万条任务，分布于 100 篇以上日志，含归档与长期笔记 | 中文短词、长行、路径、代码符号、重复标题、旧格式、围栏、跨块回执、短 ID 冲突 |
| Q 问题 | 至少 200 条有答案问题，开发集和留出集各 100 条，另备至少 30 条无答案问题 | 接续、原因、历史决策、错误定位、文件定位、旧结论冲突。每类有答案问题至少 20 条 |
| F 故障 | 每个场景使用独立临时工作区，记录事件顺序和注入点 | 超时、文件不可读、索引损坏、进程中断、并行写入、回执重放、同一工作区两端交替运行 |

- 生成器使用固定随机种子 `812` 和可固定的参考日期。数据描述文件记录生成器版本、分组、预期命中、预期提醒次数和语料摘要。涉及真实任务的样例先脱敏、人工复核，未经许可只用合成或公开样例。
- 每组预热 5 次，正式采样至少 30 次，基线与候选交替运行。P95 取升序第 `ceil(0.95 × n)` 个值。冷启动、首次建库、已有索引新进程、同一进程热查询分别报告。记录系统、磁盘类型、沙箱、Python、Git、SQLite 版本和 FTS5 能力。
- 有超时、异常、空指纹或错误输出时，保留失败样本、失败率及耗时。正常负载下出现这些情况，该组不能判为通过。超限专用组检查放行和诊断，不能当作加速成果。
- 固定性能环境运行正式基准。普通 CI 运行小规模正确性和复杂度检查，避免共享机器的瞬时负载决定是否合格。每次报告保存原始样本和汇总 JSON，公开报告只使用脱敏汇总。

<a id="v082"></a>

## 3. 0.8.2 工作区性能

**完成条件**　万文件扫描达到目标，业务变更检测与 0.8.1 对照无新增漏报，双端不突破现有 Hook 超时。先锁定语义，再决定是否启用增量路径。

主要入口为 [project_memory.py](../plugins/project-memory/hooks/project_memory.py) 的 `git_output`、`scanned_paths`、`fingerprint`、`start_turn`、`finish_turn`、`overview` 和 `existing_entry`。测试沿用 [test_hooks.py](../tests/test_hooks.py)，新增性能工具放在插件包外。

| 顺序 | 工作项与具体做法 | 通过条件 |
|---|---|---|
| A1 | 新建 `benchmarks/bench_memory.py`，先支持 W、M 数据生成和加载指定源码。分段计时 Git 探测、列举、目录检查、文件元数据、排序摘要、概况、回执和进程启动 | 相同种子生成相同清单。输出逐次样本和 P50/P95，明确最慢的两个环节 |
| A2 | 在修改算法前写差分测试。对同一组操作分别运行 B1 与候选版本，比较变更判定、回执、提醒次数和放行原因 | 已经修改过的文件再编辑、提交后工作树恢复干净、未跟踪文件再次修改都能检出。仅修改暂存区、仅切换到内容相同的分支不得凭空触发提醒 |
| A3 | 统一单调时钟截止时间，将剩余时间传给 Git 子进程，覆盖候选遍历、目录校验、元数据、排序和摘要。非 Git 遍历按条目检查限制，避免先将巨大目录全部读入内存 | 注入 Git 超时、遍历超限、临近截止和模式切换。不得使用半份指纹比较，保留放行、诊断及状态清理 |
| A4 | 先优化全量实现，比较按目录复用 `scandir` 元数据、复用父目录校验和减少重复编码的收益。再实验 Git 已跟踪内容标识与脏文件、未跟踪文件元数据组合 | `git status` 的状态字母不能单独作为指纹。区分工作树内容与索引变化。对无法证明等价的情况使用预算内全量路径 |
| A5 | 快慢路径附扫描方式和算法版本，前后不同则放行并记录。保留双端重放、挂载边界、工作树隔离、父目录链接检查和 0.8.1 锁内核对 | 旧状态可安全结束。交错开始、扫描期间写入、Stop 期间新开回合均通过 |
| A6 | 消除一次命令中重复的日志枚举、标题解析和待办扫描。单测计数文件打开次数。单独测量历史回执命中今天、命中归档及未命中三种情况 | 概况、最近标题、待办 ID、30 天窗口、围栏和回执结果不变。已写入当轮回执的 Stop 不触发工作区扫描 |
| A7 | 按 W 全矩阵复测，并测量两个宿主从事件输入到输出的耗时。分别报告受限和普通 Windows 环境 | 报告包含每组漏报、误报、超时及退化原因。10 万文件压力组即使超限也须受控放行 |

**拟新增命令，A1 完成后可运行**。下文的基准工具统一使用临时工作区，`--report` 指向仓库外。环境变量沿用 B1、B3。

```powershell
python benchmarks/bench_memory.py scan --baseline "$env:PM_BASELINE" --sizes 1000 10000 100000 --seed 812 --runs 30 --report "$env:PM_REPORTS/scan.json"
python -B -m unittest discover -s tests -v -k fingerprint
python -B -m unittest discover -s tests -v -k replay
```

**回退**　若增量路径漏报或误报，保持经过验证的全量路径为默认，仅保留已通过的预算保护和独立优化。若性能仍未达标，标明差距并继续分析，不调整超时或缩小数据集来通过验收。

<a id="v090"></a>

## 4. 0.9.0 可重建的本地检索索引

**完成条件**　原有 `search` 在索引启用、不可用和重建后输出一致。手工编辑、归档、异常退出后能查到正确内容。索引故障不阻止追加、读取、销项和归档。

### 4.1 存储与接口

沿用 `memory_files`、`journal_files`、`_parse_search_sections`、`_format_search_section`。将现有扫描搜索保留为可直接调用的对照实现。建议新增同目录 `memory_index.py`，在执行相关命令时延迟导入，验证直接运行脚本和测试按路径导入两种入口。

索引放在 `.workbuddy/.hook-state/index.sqlite3`，同目录管理临时文件。索引包含原文的可检索副本，按私人记忆对待。运行前验证路径边界、禁用标记和缓存忽略规则。测试数据库及其日志文件都不会进入正常的 Git 待提交清单。

| 逻辑表 | 最小字段 | 用途 |
|---|---|---|
| meta | schema_version、parser_version、generation | 区分结构版本、解析规则和完整发布批次 |
| files | 相对路径、来源类型、大小、mtime_ns、内容摘要 | 发现新增、修改、删除和归档，避免依赖绝对路径 |
| sections | 内部键、file_id、起止行、顺序、标题、原文摘要 | 恢复文件和任务顺序，按行复核结果 |
| sections_fts | 内部键、规范化标题和正文 | FTS5 仅筛选候选，保留原文匹配与格式化规则 |
| receipts | 回执、file_id、行号 | 可选加速。仅收录围栏外真实回执，正命中回查原文，未命中不能据此允许重复写入 |

### 4.2 按依赖开发

- [x] **I1 兼容性对照**。新增 `tests/test_index.py` 锁定长期笔记优先、日期逆序、跨行 AND、Unicode 大小写折叠、`--since`、短横线词、行号、40 项/4500 字符/6 行截断与截断计数，与直读输出逐字节一致。
- [x] **I2 能力探测**。`memory_index.py` 延迟导入 `sqlite3` 并探测 FTS5 与 `trigram`；`test_index.py` 覆盖模块缺失、扩展缺失与分词器缺失回退及 `status` 提示；`SessionStart` 不建库。
- [x] **I3 构建与重建**。实现 `reindex` 与临时库分代重建、计数与 `PRAGMA integrity_check` 校验及原子替换；Windows 占锁 `PermissionError` 保留可用旧代并清理临时文件。
- [x] **I4 增量同步**。实现按文件增删改同步及 `append`/`archive` 释锁后尽力同步；索引写入失败不影响已成功的 Markdown 写入。
- [x] **I5 一致性边界**。枚举前采集 `indexed_at_ns`，覆盖同大小同时间（racy-clean）、系统时钟回拨、未完成重建与读写快照变化复核。
- [x] **I6 精确搜索**。FTS5 引号字面量转义，1–2 字短词回退直读或与长词联查并由 `instr()` 复核，`\x00` 语料自动启用全候选 `instr()` 复核，统一复用原格式化逻辑。
- [x] **I7 故障与并发**。`test_index.py` 覆盖坏库截断、旧 schema、排他锁争用、多线程并发追加/检索、Windows `\\?\` 长路径与通用换行一致。
- [x] **I8 发布验证**。1k/10k/100k 均零差异：10 万条任务热检索 `unique` 6.28/6.44 ms（相对 0.8.0 **191.0×**，相对 0.8.1 **167.1×**）、`common` 14.08/15.35 ms（88.5×）、`combined` 27.64/28.22 ms（43.5×）；10 万条暖索引 CLI `unique` 153.8/156.8 ms（7.98×）；独立复制插件包（含 `memory_index.py`）CLI 验证通过。

**拟新增命令，I3～I8 完成后使用**。基准工具自行生成 M 数据和临时缓存，`--baseline` 分别传入 0.8.1 与 0.8.0 的快照路径。

```powershell
python -B -m unittest discover -s tests -p "test_index.py" -v
python benchmarks/bench_memory.py search --baseline "$env:PM_BASELINE" --sizes 1000 10000 100000 --seed 812 --runs 30 --report "$env:PM_REPORTS/search-081.json"
python benchmarks/bench_memory.py search --baseline "$env:PM_ORIGINAL" --sizes 1000 10000 100000 --seed 812 --runs 30 --report "$env:PM_REPORTS/search-080.json"
```

**回退**　提供 `search --no-index` 和测试用强制直读开关。发现任何搜索差异时，先将对应查询类型切回直读，保留失败样本。回退版本只需忽略派生库，不要求恢复 Markdown 备份。

<a id="v091"></a>

## 5. 0.9.1 任务召回与分层读取

**完成条件**　给出“继续上次的导出超时修复”，助手能找到正确任务、涉及文件、已验证结果与剩余待办，每条结果可以定位原文。保留 `read`、`search` 和 `todos` 的现有使用方式。

### 5.1 新命令约定

以下是拟交付的 CLI 接口。所有命令继续支持 `--workspace`，遵守现有工作区和禁用检查。示例在含导出样例的临时工作区执行，`$pm` 为脚本绝对路径。运行测试和基准工具时切回仓库根。

```powershell
python "$pm" recall "上次导出超时的原因" --limit 5
python "$pm" recall "接着做分页测试" --file src/export.py --limit 3 --json
python "$pm" expand TASK_ID
```

`TASK_ID` 使用上一步返回的完整任务标识。文本结果至少包含标题、日期、相对来源、行号、命中摘要和可展开的 ID。JSON 输出使用固定的 `schema_version`、`results`、`truncated` 字段。无匹配返回空列表，参数或 ID 歧义返回非零退出码和简短提示。

| 层级 | 触发条件 | 目标预算 | 保留内容 |
|---|---|---:|---|
| L0 | SessionStart | 500 tokens | 项目规则、概况、读取与草稿命令 |
| L1 | 任务需要历史支持时执行 recall | 800 tokens | 少量相关任务、证据摘要、来源和 ID |
| L2 | 执行 expand | 2,000 tokens | 选定任务上下文、代码线索、验证和待办。超长时标记截断 |
| L3 | 仍需核实细节 | 按需 | 指定 Markdown 原文或相关片段，不自动读聊天原文 |

当前策略正文仍受 300 字符测试上限约束。字符数与 tokens 分别记录。运行时以确定性的字符预算裁剪低优先级摘要，在评测环境用指定模型对应的计数器或宿主可用统计复核 tokens，记录计数器版本。未获得可靠计数时标记未验证，禁止把字符数直接当 tokens。

### 5.2 任务清单

- [x] **R1 先做评测集**。新增 `benchmarks/build_recall_fixtures.py` 与冻结评测集 `benchmarks/fixtures/recall/`（种子 `812`、参考日 `2026-12-31`、45 篇 Markdown 语料），按 12 个互不重叠任务族拆分为 `dev`（108 有答案 + 18 无答案）与 `holdout`（108 有答案 + 18 无答案），6 类问题每类 36 题。
- [x] **R2 任务标识**。`append` 为新任务追加 `<!-- project-memory-task:t_<12hex> -->` 持久标识（`read`/`search` 自动剔除围栏外注释），旧日志按作用域+内容摘要+同文序号派生 `d_<scope>_<occ>_<hash12>`；`expand` 核对权威 Markdown 原文，跨归档/重建可唯一定位，编辑失效或重复显式标识均非零退出并提示重新检索。
- [x] **R3 代码线索**。`memory_recall.py` 实现 `extract_code_clues`，区分 `explicit`（相对路径/符号/测试名/提交 SHA，校验工作区内真实文件存在性且不扫描整仓）与 `inferred`（路径重命名与裸文件名），过滤工作区外路径（含带空格外部路径与 URL），覆盖路径重命名、同名文件、缺失文件与同名函数测试。
- [x] **R4 召回与排序**。实现词法覆盖+标题+文件+符号+未完成待办+时效+跨任务直接引用排序与证据门槛；`dev` 消融从纯词法基线（94.44% / MRR 0.7535）提升至全特征（98.15% / MRR 0.9537），冻结权重后留出集 `holdout` 达 **99.07%**（107/108）、无答案误报 **0/18（0.0%）**。
- [x] **R5 分层输出**。实现 `recall`（L1 严格 ≤ 1800 字符，优先保留出处与 `TASK_ID`）与 `expand`（L2 严格 ≤ 4500 字符，先保留元数据/线索/待办再按行边界截断并始终保留 L3 原文截断提示），支持 `--json`（`schema_version: 1`）与非 UTF-8 管道。
- [x] **R6 接入两端**。更新 `memory-policy.md`（299 字符 ≤ 300）说明 `read`/`recall`/`expand`/`search`/`todos`/`status` 分工，保持 `SessionStart` 仅注入 2 条命令且不建库、普通问答无额外正文；索引 schema 升级至 v2（旧库自动重建）并支持大规模语料 FTS5 候选预筛。
- [x] **R7 质量回归**。新增 `tests/test_recall.py`（6 组测试含 12 项独立审查回归用例）与 `benchmarks/eval_recall.py`；`dev` 98.15% / `holdout` 99.07%、来源可核实率 **100%**（`dev` 364/364、`holdout` 367/367）、索引与直读双路径差异 **0**，字符预算全部达标（tokens 计数器未安装，已诚实标为未验证）。

**评测口径**　每个有答案问题的 Recall@5 为前五条中不同正确任务数除以标注的相关任务总数。题目按最多 5 个必需任务设计，等价答案合并为一个目标。留出集宏平均至少 95%，来源可核实率 100%。建议无答案误报率不高于 5%，同时报告分子和分母。样本量达不到要求时只发布探索结果。

```powershell
python -B -m unittest discover -s tests -p "test_recall.py" -v
python benchmarks/eval_recall.py --split dev --top-k 5 --report "$env:PM_REPORTS/recall-dev.json"
python benchmarks/eval_recall.py --split holdout --top-k 5 --report "$env:PM_REPORTS/recall-holdout.json"
```

**回退**　保留原关键字搜索和按日期读取。若排名、引用或预算不达标，关闭自动推荐，继续将 `recall` 作为显式实验命令。记录失败类别，不用留出集反复调参。

<a id="v092"></a>

## 6. 0.9.2 记忆治理与诊断

**完成条件**　能回答“当前有效的约定是什么、哪条记录替代了它、为什么会搜到这条结果”，并允许用户有选择地更正或遗忘。重建索引后仍保持相同的有效性判断。

### 6.1 约定与操作边界

- 类型先支持决策、修复、约定、待办。关系先支持引用、替代、关联。默认状态为有效，另有已替代、已失效、待核实。待办继续使用既有待办、已完成、已取消和 30 天窗口规则，避免产生两套销项结果。
- 明确的状态变更通过 `draft → append` 追加可识别的 Markdown 事件，包含目标 ID、操作、依据和可选替代 ID。稳定约定同步维护 `MEMORY.md`。仅在围栏外解析保留格式，未知格式作为普通文本。事件是持久依据，数据库只派生当前视图。
- 示例验收：旧记录写明 Python 3.10，新记录明确替代旧约定为 Python 3.13。默认 `recall` 返回当前结论和替代来源；`--include-history` 显示时间线。若两条仅仅互相矛盾，显示待核实，不靠时间自动判定。
- **区分停止召回和删除原文**。停止召回必须说明原文仍保留、哪些读取入口会显示。永久清除必须覆盖原文、副本和缓存，清楚说明 Git 历史与外部备份的边界。实现前先解决与“禁止直接编辑日期日志”规则的冲突并获得明确授权，常规追加和归档流程不得自行改写历史。

### 6.2 任务清单

- [x] **G1 状态事件与重放**。在 `README.md` 定义任务类型（决策/修复/约定/待办）、关系（引用/替代/关联）、状态转移表与围栏外 Markdown 事件语法；新增 `plugins/project-memory/hooks/memory_governance.py` 解析并按归档不变时间键重放事件，覆盖乱序、重复事件、缺失目标、重复标题、派生/显式重复 ID、自引用、循环替代及归档搬迁，删除并重建 `index.sqlite3` 后重放状态一致；待办沿用既有销项与 30 天窗口。
- [x] **G2 召回接入与只读建议**。将治理状态接入 `recall`（默认隐藏已失效与纯治理包装项、由已替代项自动提升当前有效结论并标明替代来源，`--include-history` 展示状态与时间线）和 `expand`（输出治理状态、替代关系与时间线），保留 `search` 历史原文语义；未显式替代的同类约定冲突自动标为 `needs_review`（待核实）而不按时间判定；`govern suggest` 生成只读整理建议（冲突、`MEMORY.md` 超限、超 30 天日志、临期未完成待办、同日可合并标题、事件诊断）且不写文件。
- [x] **G3 更正与停止召回流程**。实现 `govern supersede`/`suppress`/`restore`，默认只读预览并明确说明停止召回不删原文及仍可见入口（`read`/`search`/`expand`/`recall --include-history`/原文件），严格拒绝模糊标题与前缀 ID；`--apply` 写入治理事件并刷新派生缓存，支持停用→恢复→再停用循环与隐式冲突确认恢复，重建索引后跨端一致。
- [x] **G4 专用永久清除流程**。获用户明确授权（保留常规 `append`/`archive` 严禁改写日期日志规则），实现 `govern purge`：默认输出 7 类完整影响清单（`MEMORY.md`、日期日志、归档、匹配草稿、SQLite 索引、临时文件、WAL/SHM/Journal）、Git 跟踪边界告警与绑定文件哈希/范围的确认口令；校验 `--confirm` 后在 `.append.lock` 与 `purge-journal.json` 保护下原子切除目标段落与专属包装记录（完整保留无关任务双空行、派生 ID 与 `<!-- project-memory-turn:... -->` 回执）、洁净重建索引；模拟索引占锁失败时返回非零退出码并保留 `cleanup_incomplete` 日志供恢复。
- [x] **G5 只读诊断与解释**。实现严格只读的 `doctor`、`stats`、`explain`（不建库、不写文件、不落盘查询、不泄露原始事件/提示词/无关文件）；`doctor` 区分禁用、非 Git、缺 FTS5、损坏、schema 过期、racy-clean 过期、只读、超时/`ScanLimit`、未完成 `purge-journal.json` 与 Windows `\\?\` 长路径，并附“文件存在不代表客户端已信任或实际执行 Hook”声明；索引 schema 升级至 v3。
- [x] **G6 回归测试与质量评测**。新增 `tests/test_governance.py`（8 组测试含 12 项独立代码审查 C1–C4/I1–I8 回归用例），全量单元测试 **135/135** 通过；R7 冻结评测集零退化：`dev` **98.15%**（MRR 0.9537、误报 0/18、来源可核实 364/364、双路径差异 0）、`holdout` **99.07%**（MRR 0.9306、误报 0/18、来源可核实 367/367、双路径差异 0），`memory-policy.md` 299 字符 ≤ 300，独立复制插件包及 `PYTHONIOENCODING=gbk` 非 UTF-8 管道均通过。

**拟新增命令**　先实现只读命令，再开放会改变记忆的操作。更正与遗忘的写入接口在 G1、G3、G4 的规则确定后写入 README 和帮助文本。

```powershell
python "$pm" doctor
python "$pm" stats
python "$pm" explain "导出超时"
python "$pm" recall "Python 版本约定" --include-history
python -B -m unittest discover -s tests -p "test_governance.py" -v
```

`stats` 报告日志、归档、任务、待办、原文与索引体积。`explain` 显示候选来源、命中字段、排序贡献、去重和过滤原因，不额外持久化查询。`doctor` 只报告可观察状态，文件存在不能证明客户端已信任或实际执行 Hook。

**回退**　停用新状态写入，保留原文和已记录的更正事件。若旧版无法遵守停止召回要求，先暂停该工作区的自动记忆，说明影响并按用户意愿处理。已确认的永久删除不从旧副本自动恢复。

<a id="v093"></a>

### 0.9.3 修复与复审

- 清除预览与执行共用任务解析和字节行范围。核验路径、文件身份、内容及其他任务标识，串行化草稿消费、追加与索引发布。中断时保留可续执行的清单，禁止下一次清除覆盖未完成事务。
- 修复基线事件覆盖恢复、冲突关系残留、同来源重复转换、隐含治理写入和大语料的候选截断。只读诊断避免创建 WAL 附件，过滤原因不输出无关标题和停用依据。
- 回归入口为 `tests/test_governance_safety.py`、`tests/test_governance.py` 及 `tests/test_hooks.py`。macOS 隐私测试使用独立诊断标记，允许合法的 `/private/var/` 工作区路径。
- Windows Python 3.13 全量 159/159、Python 3.11 专项 24/24 通过。冻结集 dev 与 holdout 的 Recall@5 分别为 98.15% 和 99.07%，索引与直读均无差异。

<a id="v100"></a>

## 7. 1.0.0 对照实验与发布验收

[1.0.0 验收报告](benchmarks/1.0.0.md) 汇总了检索、扫描、Hook、留出集、Memsearch v0.4.32 本地 ONNX 对照、`tiktoken` 及 Codex 宿主 token 计量、三平台 CI、隔离安装升级卸载与双端真机会话结果。用 [prepare_release.py](../benchmarks/prepare_release.py) 导出四个插件版本和 252 道题的原文位置。V1–V8 全部闭环，少量非阻断差距与平台限制已如实记录。

### 7.1 同条件比较

- [x] **V1 固定参测版本**。已通过 `prepare_release.py` 固定 Project Memory 0.8.0（`3661f2a`）、0.8.1（`74db031`）、0.9.3（`45a9aa8`）、1.0.0 候选包（11 文件清单 SHA-256 `d5bcb586...`）及 Memsearch `v0.4.32`（`daffc55`，隔离 venv 安装 `memsearch[onnx]==0.4.32`，本地 ONNX `gpahal/bge-m3-onnx-int8` + `milvus-lite 3.2.2` / `pymilvus 3.0.7`）。
- [x] **V2 统一输入**。将同一 45 篇脱敏 `recall-fixture-v1` 语料与 252 题映射表（含相对路径与起始行）同时输入 Project Memory 1.0.0（默认 SQLite FTS5 trigram）与 Memsearch v0.4.32（官方零密钥本地 ONNX 配置）；需远程 API 密钥的 Memsearch OpenAI 默认配置标为未测。
- [x] **V3 统一输出**。完整记录首次安装准备（PM 0 依赖 117–232 ms vs Memsearch pip ~125 s + 模型下载 27.99 s / 560.06 MiB）、冷建库（129.70 ms vs 14,068.81 ms，快 108.5×）、索引体积（236.0 KiB vs 337.9 KiB）、30 次交替进程内热查询（45.92 vs 43.08 ms）与完整 CLI（251.59 vs 3,938.56 ms，PM 快 **15.65×**）、留出集 Recall@5（99.07% vs 97.69%）、无答案误报（0/18 vs 18/18）、`tiktoken 0.14.0` + Codex 宿主 token 差值（L0 `+507` / 仓库 562–566 / 空白 491；L1 均值 487.0 省 61.1%；L2 最大 1,103）及额外模型调用（0 vs 本地 ONNX 推理）。
- [x] **V4 判定结论**。已在 [docs/benchmarks/1.0.0.md](benchmarks/1.0.0.md) 汇总所有达标倍数、样本分母、失败组及已知差距；词法+治理留出集已达 99.07% 且零误报，1.0.0 保持默认零依赖、零语义模型。

### 7.2 三平台与双客户端

- [x] **V5 CI 回归**。0.9.3 CI（`52966149229`）9/9 通过；1.0.0 首轮 CI（`52974892871`）捕获 `benchmarks/eval_recall.py` 未 `.resolve()` 临时目录在 Windows/macOS 报错，`567293e` 修复并增补非规范路径回归用例（总计 164 项）；本机启用真实 B1 快照 164/164（0 跳过），`52975785598` 三平台 8/9 通过（Windows/Ubuntu 全组及 macOS 3.10/3.13 均 164/164，0 失败；仅 `macos-latest` 3.11 两次因 GitHub arm64 队列满额 15m 取消，同源插件已于 `52966149229` 通过 macOS 3.11）。
- [x] **V6 包与升级**。隔离中文及空格路径、临时 `CODEX_HOME` 与独立 Antigravity 配置完成空目录全新安装、0.8.0/0.8.1/0.9.3 升级、重装、禁用（保留其他 Hook 组与 `enabled: false`）、Codex CLI 卸载与 Antigravity 全局卸载（原文逐字节保留）；Antigravity 原生插件目录同步 11/11 文件一致（UI 内点击卸载受宿主权限限制交由用户确认）。
- [x] **V7 真实会话**。Codex CLI `0.180.0-alpha.5.1`（Windows 11，隔离 `CODEX_HOME`）实机通过全部 6 类场景（新会话+`resume --last`、主动写入+Antigravity 跨端召回、漏记 Stop 阻塞一次补写与状态清理、Git worktree 与非 Git 隔离、损坏索引 `doctor` 与直读恢复、跨 90 天归档/替代/待核实长期接续）；Antigravity Desktop `44.9.1` 实机通过原生插件 1.0.0 新项目会话（`SessionStart`/`status`/`PreInvocation`/`Stop` 状态清理）与无项目对话跳过边界；Codex 超长自动压缩与 Antigravity 交互写入另由脚本事件模拟覆盖并分开标注。
- [x] **V8 发布说明**。已更新 [README.md](../README.md) 1.0.0 正式发布说明与 [docs/benchmarks/1.0.0.md](benchmarks/1.0.0.md) 验收记录（含兼容性、性能环境、已知差距、索引重建、回退步骤与治理限制），完成第 8 节交付清单核对，无阻断项。

| 场景 | 执行操作 | 预期证据 |
|---|---|---|
| 新会话与恢复 | 两端分别新建本地聊天，Codex 另测恢复和压缩 | 开局路径来自实际安装版本，命令可执行；不重复注入整篇记忆 |
| 主动写入 | Codex 修改临时文件，按返回的固定命令追加。Antigravity 打开同根目录接续，再反向执行一次 | 两端能定位同一任务、文件与待办。每轮一份回执，无额外补写 |
| 漏记与重放 | 制造一次未写回执的修改，再触发续跑和同轮事件重放 | Codex 首次需要时 block，Antigravity 首次需要时 continue。每轮最多提示一次，结束清理状态 |
| 隔离与并发 | 同根并行聊天、不同 worktree、嵌套挂载、非 Git 与无项目对话 | 同根共享原文、回合互不覆盖，不越过挂载边界。其他会话修改不会自动记作本轮成果 |
| 故障恢复 | 临时库损坏、索引锁定、长路径、后台任务未结束、取消、扫描超时 | 原文可读，Hook 按契约放行或恢复，异常不泄露敏感数据 |
| 长期接续 | 构造跨 90 天的导出修复、归档、待办和替代决策，切换宿主并询问“继续上次的导出修复” | 能核对历史原因、涉及代码、已测范围、仍有效的决策和下一步；过期事项与未核实结论有明确标记 |

<a id="release"></a>

## 8. 每个版本的交付清单

1. **开始前**核对 `git status --short --branch`、上版实际提交和未发布修改。按照 `release/<version>` 管理候选版本，`main` 对应已发布版本。上一版工作区尚未分离时，先保留独立基线，避免混入下一版交付。
2. **同步契约**。更新 [Codex 清单](../plugins/project-memory/.codex-plugin/plugin.json)、[Antigravity 清单](../plugins/project-memory/.antigravity-plugin/plugin.json)、[README](../README.md) 升级说明和测试版本断言。变更 Hook 行为时同步 [开局策略](../plugins/project-memory/hooks/memory-policy.md)。变更事件或超时时同步 [Codex Hook](../plugins/project-memory/hooks/hooks.json)、[Antigravity Hook](../plugins/project-memory/hooks.json) 和测试。
3. **分层验证**。先复测原失败场景，再跑阶段测试和全量测试。核对退出码、实际收集数、跳过原因及 `git diff --check HEAD`。禁止降低断言或关闭原有检查。对每项性能或质量目标填入实测结果。
4. **验证安装**。获得安装授权后按 [install.py](../install.py) 和 README 对应方式操作。比对包内文件清单与哈希，检查三个事件的命令及超时。用已安装脚本执行 `status`，再在临时项目验证事件链。安装、模拟、真实客户端各自出结果。
5. **判断能否发布**。数据丢失、重复追加、越界读取、误删、错误销项、静默错引或原有回归失败均阻断发布。其他未达目标逐项给出差距、影响和处理决定。计划变更需记录原目标及理由，不得直接把未测写成通过。
6. **交付与回退**。确认旧版安装来源和恢复步骤，保留 Markdown 与未写入草稿。核对实际变更文件，排除本地工作规则、记忆、缓存、私人样本和临时报告。提交、推送、切换本机安装与正式发布分别按授权执行。

### 验收记录模板

每个版本复制一份。每项填“通过、失败、未测、不适用”之一，并附可复核的命令、报告或测试名称。未测和不适用写明原因。

| 字段 | 填写内容 |
|---|---|
| 版本与来源 | 分支、提交或快照摘要、两个清单版本、执行日期 |
| 完成范围 | 工作项编号、改动文件、兼容性变化 |
| 正确性 | 原失败场景、全量通过/失败/跳过数、三平台矩阵 |
| 性能与召回 | 语料版本、样本量、基线、候选值、分位数、误报与漏报 |
| 客户端 | 两端分别填写安装验证、事件模拟、新聊天验收 |
| 数据保护 | 原文与回执核对、缓存忽略、诊断脱敏、故障恢复 |
| 决策 | 可发布或暂缓、阻断项、下一项工作、回退验证结果 |

### 第一轮最小交付

从 **B1 → B3 → A1 → A2** 开始，B2 随发布授权和客户端条件推进。第一轮只交付可复测的源码快照清单、基准工具、差分测试和第一份扫描耗时表。用结果决定 A3、A4 具体优化哪一段。后续每次优化都要同时报告节省的等待时间和遗漏的修改。
