import argparse
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
from collections import deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from hashlib import sha256
from itertools import chain
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4


SCRIPT = Path(__file__).resolve()
SUMMARY_LIMIT = 3000
SUMMARY_TRUNCATION = "[长期笔记超过 3000 字符，后续内容未显示，请精简或直接打开文件]"
DAILY_CONTEXT_LIMIT = 1500
BODY_LINE_LIMIT = 300
DAILY_PREVIEW_NOTICE = "[最近任务节选，完整记录见当日日志]"
PREVIEW_TRUNCATION = "[本任务部分内容省略]"
OLDER_TITLE_LIMIT = 8
RECENT_TITLE_LIMIT = 3
OPEN_ITEM_LIMIT = 8
SEARCH_LIMIT = 40
WALK_TIME_LIMIT = 5
WALK_ENTRY_LIMIT = 50000
ARCHIVE_AFTER = timedelta(days=30)
TASK_HEADING = re.compile(r"^ {0,3}#{1,2}[ \t]+\S")
TITLE_LINE = re.compile(r"^ {0,3}##[ \t]+(\S.*?)[ \t]*$")
OPEN_ITEM = re.compile(r"^[ \t]*(?:[-*+][ \t]+)?(?:\*\*)?(待办|已完成)(?:\*\*)?[：:](?:\*\*)?[ \t]*(\S.*?)[ \t]*$")
DRAFT_NAME = re.compile(r"(?:draft(?:[-_][a-zA-Z0-9_-]+)?|[a-f0-9]{32})\.md")
DRAFT_HEADING = re.compile(r"^ {0,3}(#{1,2})(?:[ \t]+(.*)|$)")
HEADING_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[ \t]+|$)")
HEADING_TIME = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?(?:[ \t]+|$)")
BODY_PREFIX = re.compile(r"^(?:(?:>|(?:[-*+]|\d+[.)])[ \t])[ \t]*)+")
TABLE_DIVIDER = re.compile(r"\s*(?:\|\s*)?:?-+:?(?:\s*\|\s*:?-+:?)+(?:\s*\|)?\s*")
# Only exclude explicit roots and relative filenames with extensions. Slash-separated
# prose and issue numbers such as P1-01/03/05 must still count towards the limit.
BODY_REFERENCE = re.compile(
    r"(?:https?|file)://[a-zA-Z0-9_./~:?#@!$&'()*+,;=%\[\]-]+"
    r"|(?<![a-zA-Z0-9_./\\-])(?:[a-zA-Z]:|\.{1,2}|~)[/\\][a-zA-Z0-9_./\\@+-]+"
    r"|(?<![\w./\\-])[/\\][a-zA-Z0-9_./\\@+-]+"
    r"|(?<![a-zA-Z0-9_./\\-])(?:[a-zA-Z0-9_.@+-]+[/\\])+[a-zA-Z0-9_.@+-]+\.[a-zA-Z0-9]+"
)
BARE_TIME = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?")
CODE_FENCE = re.compile(r"^ {0,3}(~{3,}|\x60{3,})(.*)$")
RECEIPT_PATTERN = re.compile(r"[a-f0-9]{32}")
RECEIPT_COMMENT = re.compile(r"(?m)^<!-- (?:project-memory|codex)-turn:[a-f0-9]{32} -->\s*$")
LEGACY_SCRIPT = ".workbuddy/project-memory.py"
GIT_TIMEOUT = object()


def same_resolved_path(path):
    try:
        return path.resolve() == path
    except (OSError, RuntimeError):
        return False


def home_directory():
    try:
        return Path.home().resolve()
    except (OSError, RuntimeError):
        return None


def normalize_title(title):
    return " ".join(title.split()) if title else ""


def clip(text, limit):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def plugin_version():
    for manifest in (".antigravity-plugin", ".codex-plugin"):
        try:
            data = json.loads((SCRIPT.parent.parent / manifest / "plugin.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("version"), str):
            return data["version"]
    return "未知版本"


def git_output(cwd, *args):
    try:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, timeout=4, check=True,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        ).stdout
    except subprocess.TimeoutExpired:
        return GIT_TIMEOUT
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None


def atomic_write(path, content):
    file = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(file.name)
    try:
        with file:
            file.write(content)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def append_lock(path):
    if not same_resolved_path(path):
        raise OSError("Project Memory lock must be stored inside the memory directory.")
    with path.open("a+b") as file:
        if os.name == "nt":
            import msvcrt

            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(file.fileno(), fcntl.LOCK_UN)


def workspace_root(cwd, fallback=None):
    cwd = Path(cwd).resolve()
    top = git_output(cwd, "rev-parse", "--show-toplevel")
    if top and top is not GIT_TIMEOUT:
        root = Path(os.fsdecode(top.rstrip(b"\r\n"))).resolve()
        if cwd.is_relative_to(root):
            return root
    return fallback or cwd


def context(event, text, antigravity=False):
    if antigravity:
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def memory_command(action, *arguments, workspace=None):
    args = [sys.executable, str(SCRIPT), action, *arguments]
    if workspace:
        args.extend(("--workspace", str(workspace)))
    if os.name == "nt":
        return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
    return shlex.join(args)


def append_receipt_prompt(receipt):
    return (
        f"本轮有实质性成果时，交付前按开局命令追加带标题的 Markdown 草稿，多项内容分点，回执 {receipt}。"
    )


def supplement_prompt(receipt):
    return (
        "工作区有变化且缺少回执，请遵守用户的记忆指示，仅对本轮未记录的实质性成果"
        "按开局命令补写带标题的 Markdown 草稿，多项内容分点，"
        f"回执 {receipt}，其他会话的改动或临时产物无需补记。"
    )


def log_lines(source, limit=DAILY_CONTEXT_LIMIT):
    # Delay blank lines so trailing whitespace never displaces the latest task.
    blanks = 0
    after_receipt = False
    for line in source:
        if RECEIPT_COMMENT.fullmatch(line):
            after_receipt = True
            blanks += 1
            continue
        if not line.strip():
            if not after_receipt:
                blanks += 1
            continue
        for _ in range(min(blanks, limit + 1)):
            yield "\n"
        blanks = 0
        after_receipt = False
        yield line


def code_aware_lines(source, *, require_closed=False):
    # Yield (line, kind): None for prose, "open" for an opening fence, "code" inside or closing a block.
    fence = None
    for number, line in enumerate(source, 1):
        line = line.rstrip("\r\n")
        match = CODE_FENCE.match(line)
        if fence is None:
            # A backtick in the info string rules out an opening backtick fence.
            if match and (match[1].startswith("~") or "`" not in match[2]):
                fence = match[1]
                opening_line = number
                yield line, "open"
            else:
                yield line, None
            continue
        if match and match[1].startswith(fence) and not match[2].strip(" \t"):
            fence = None
        yield line, "code"
    if require_closed and fence is not None:
        raise ValueError(f"第 {opening_line} 行的代码块未闭合，请另起一行补上结束围栏 {fence}。")


def validate_body_line(line, number):
    if len(line) <= BODY_LINE_LIMIT:
        return
    text = BODY_PREFIX.sub("", line.strip())
    if text.startswith("|") and text.endswith("|"):
        return
    length = len(BODY_REFERENCE.sub("", text))
    if length > BODY_LINE_LIMIT:
        raise ValueError(
            f"第 {number} 行有效长度 {length} 字符（上限 {BODY_LINE_LIMIT}），请分点或分段换行。"
        )


def task_body(lines, start, end):
    # A table may omit both outer pipes. Only treat such rows as a table when
    # the header is followed by a Markdown delimiter row.
    in_table = False
    body = []
    for i in range(start, end):
        line, kind = lines[i]
        if kind is not None or "|" not in line:
            in_table = False
        elif not in_table and i + 1 < end:
            in_table = bool(TABLE_DIVIDER.fullmatch(lines[i + 1][0]))
        if kind is None:
            if not in_table:
                validate_body_line(line, i + 1)
            if DRAFT_HEADING.match(line):  # Level-one headings already delimit the tasks.
                line = line.replace("##", "###", 1)
        body.append(line)
    return "\n".join(body).strip("\n")


def task_entry(markdown, title, now):
    """Validate the whole draft before opening the journal, retaining source line numbers."""
    source = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = list(code_aware_lines(source, require_closed=True))
    first = next((i for i, (line, _) in enumerate(lines) if line.strip()), 0)
    starts = []
    for i, (line, kind) in enumerate(lines):
        heading = DRAFT_HEADING.match(line) if kind is None else None
        if heading and heading[1] == "#":
            starts.append(i)
    if starts and starts[0] != first:
        raise ValueError(f"第 {starts[0] + 1} 行的一级标题前有内容，请以 # 任务标题 开始草稿。")
    if title is not None and len(starts) > 1:
        raise ValueError(f"第 {starts[1] + 1} 行出现第二个任务，--title 仅适用于单任务，请移除该参数。")

    # Without a level-one heading, accept one leading ## or an explicit --title.
    starts = starts or [first]
    entries = []
    for start, end in zip(starts, starts[1:] + [len(lines)]):
        heading = DRAFT_HEADING.match(lines[start][0])
        raw_title = heading[2] if heading else ""
        if title is not None:
            raw_title = title
        name = HEADING_TIME.sub("", HEADING_DATE.sub("", normalize_title(raw_title)))
        if not name:
            raise ValueError(
                f"第 {start + 1} 行缺少任务标题，日期和时间不能作为标题。"
                '请以 # 修复空表导出 开头，或指定 --title "修复空表导出"。'
            )
        text = task_body(lines, start + 1 if heading else start, end)
        if not text.strip():
            raise ValueError(f"第 {start + 1} 行的任务缺少正文，请在标题下补充工作结果。")
        entries.append(f"## {now:%H:%M} {name}\n\n{text}")
    return "\n\n".join(entries)


def recent_log_sections(source, limit=DAILY_CONTEXT_LIMIT):
    section = ""
    for line, kind in code_aware_lines(source):
        if kind == "code":
            continue
        if kind == "open":
            line = "[代码块见原日志]"
        if TASK_HEADING.match(line) and section:
            yield section.strip()
            section = ""
        section += line + "\n"
        # An oversized task only needs its heading and tail for the preview.
        if len(section) > 3 * limit:
            section = section[:limit] + "\n" + section[-limit:]
    if section:
        yield section.strip()


def clip_latest_section(section, allowance):
    first, _, body = section.partition("\n")
    if TASK_HEADING.match(first):
        heading = first if len(first) <= 180 else first[:179] + "…"
        prefix = heading + "\n" + PREVIEW_TRUNCATION
    else:
        prefix = PREVIEW_TRUNCATION
        body = section
    tail = []
    remaining = allowance - len(prefix)
    for line in reversed(body.rstrip().splitlines()):
        if len(line) + 1 > remaining:
            if not tail and remaining > 2:
                tail.append("…" + line[-(remaining - 2):])
            break
        tail.append(line)
        remaining -= len(line) + 1
    return "\n".join([prefix, *reversed(tail)])


def daily_preview(source, limit=DAILY_CONTEXT_LIMIT):
    # Keep short entries verbatim. For long logs, parse fences from the start
    # but retain only the most recent sections that can fit in the preview.
    lines = log_lines(source, limit)
    sample = []
    length = 0
    for line in lines:
        sample.append(line)
        length += len(line)
        if length > limit + 1:
            break
    else:
        text = "".join(sample).strip()
        if len(text) <= limit:
            return text
    budget = limit - len(DAILY_PREVIEW_NOTICE)
    kept = deque()
    size = 0
    for section in recent_log_sections(chain(sample, lines), limit):
        if not section:
            continue
        while kept and size + len(section) + 2 > budget:
            size -= len(kept.popleft()) + 2
        kept.append(section)
        size += len(section) + 2
    if not kept:
        return ""
    if size > budget:
        kept[0] = clip_latest_section(kept[0], budget - 2)
    return "\n\n".join([DAILY_PREVIEW_NOTICE, *kept])


class ProjectMemory:
    def __init__(self, root):
        self.root = root
        self.base = root / ".workbuddy"
        self.memory = self.base / "memory"
        self.runtime = self.base / ".hook-state"
        self._last_scan_mode = None

    def available(self):
        home = home_directory()
        return (
            self.root.is_dir()
            and self.root != Path(self.root.anchor)
            and (home is None or self.root != home)
            and same_resolved_path(self.memory)
            and not (self.base / "memory.disabled").exists()
        )

    def uses_legacy_hooks(self):
        if not (self.root / LEGACY_SCRIPT).is_file():
            return False
        config_file = self.root / ".codex" / "hooks.json"
        if not same_resolved_path(config_file) or not config_file.is_file():
            return False
        try:
            config = json.loads(config_file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return False
        if not isinstance(config, dict):
            return False
        hooks_section = config.get("hooks")
        if not isinstance(hooks_section, dict):
            return False
        groups = hooks_section.get("SessionStart")
        if not isinstance(groups, list):
            return False
        for group in groups:
            if not isinstance(group, dict):
                continue
            handlers = group.get("hooks")
            if not isinstance(handlers, list):
                continue
            for hook in handlers:
                if not isinstance(hook, dict):
                    continue
                for key in ("command", "commandWindows"):
                    value = hook.get(key)
                    if isinstance(value, str) and LEGACY_SCRIPT in value.replace("\\", "/"):
                        return True
        return False

    def dated_logs(self, today):
        for path in self.memory.glob("????-??-??.md"):
            try:
                log_date = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if log_date <= today and path.is_file() and same_resolved_path(path):
                yield log_date, path

    def session_policy(self):
        policy = SCRIPT.with_name("memory-policy.md").read_text(encoding="utf-8")
        draft = self.runtime / "<回执>.md"
        append = memory_command("append", "--file", str(draft), "<回执>", workspace=self.root)
        return (
            f"项目记忆目录：{self.memory}。\n\n"
            f"{policy.strip()}\n\n"
            f"{self.overview()}\n\n"
            f"按需读取命令：{memory_command('read', workspace=self.root)}\n"
            f"日期日志追加命令：{append}\n"
            "把命令中两处 <回执> 都替换为当轮提示的同一个 32 位回执。"
        )

    def summary_file(self):
        path = self.memory / "MEMORY.md"
        return path if path.is_file() and same_resolved_path(path) else None

    @staticmethod
    def scan_lines(path):
        try:
            with path.open(encoding="utf-8-sig", errors="replace") as source:
                yield from code_aware_lines(source)
        except OSError:
            return

    def task_titles(self, path):
        titles = []
        for line, kind in self.scan_lines(path):
            match = TITLE_LINE.match(line) if kind is None else None
            # Older entries may carry only a time; they say nothing about the task.
            if match and not BARE_TIME.fullmatch(match.group(1)):
                titles.append(normalize_title(match.group(1)))
        return titles

    def open_items(self, logs, today=None):
        # Items stay open until a later line repeats them after 「已完成：」.
        cutoff = (today or date.today()) - ARCHIVE_AFTER
        items = {}
        for log_date, path in sorted(logs):
            if log_date < cutoff:
                continue
            title = ""
            for line, kind in self.scan_lines(path):
                if kind is not None:
                    continue
                if heading := TITLE_LINE.match(line):
                    title = normalize_title(heading.group(1))
                    continue
                if not (match := OPEN_ITEM.match(line)):
                    continue
                label, text = match.groups()
                key = normalize_title(text).rstrip("。.；;").casefold()
                items.pop(key, None)
                if label == "待办":
                    items[key] = (log_date, title, normalize_title(text))
        return list(reversed(items.values()))

    def overview(self):
        today = date.today()
        logs = sorted(self.dated_logs(today), reverse=True)
        summary = self.summary_file()
        if not logs and summary is None:
            return "记忆概况：暂无长期笔记或日期日志。"
        facts = ["长期笔记" + ("已建立" if summary else "未建立")]
        if logs:
            facts.append(f"日期日志 {len(logs)} 篇，最近 {logs[0][0]}")
        if items := self.open_items(logs, today):
            facts.append(f"未完成事项 {len(items)} 项")
        recent = []
        for log_date, path in logs[:5]:
            for title in reversed(self.task_titles(path)):
                recent.append(f"{log_date} {clip(title, 60)}")
                if len(recent) == RECENT_TITLE_LIMIT:
                    break
            if len(recent) == RECENT_TITLE_LIMIT:
                break
        text = "记忆概况：" + "，".join(facts) + "。"
        if recent:
            text += "\n最近任务：" + "；".join(recent) + "。"
        return text

    @staticmethod
    def preview(path, limit):
        try:
            with path.open(encoding="utf-8-sig", errors="replace") as source:
                return daily_preview(source, limit)
        except OSError:
            return ""

    def recent_previews(self, paths):
        if len(paths) < 2:
            return [(path, self.preview(path, DAILY_CONTEXT_LIMIT)) for path in paths]
        # Two logs share one budget, so a short day leaves room for the other.
        total = 2 * DAILY_CONTEXT_LIMIT
        newest, older = paths
        older_text = self.preview(older, DAILY_CONTEXT_LIMIT)
        newest_text = self.preview(newest, total - len(older_text))
        if total - len(newest_text) > DAILY_CONTEXT_LIMIT:
            older_text = self.preview(older, total - len(newest_text))
        return [(newest, newest_text), (older, older_text)]

    def read_memory(self):
        today = date.today()
        logs = sorted(self.dated_logs(today), reverse=True)
        parts = []
        if summary := self.summary_file():
            try:
                content = summary.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                content = ""
            text = RECEIPT_COMMENT.sub("", content).strip()
            if len(text) > SUMMARY_LIMIT:
                text = text[:SUMMARY_LIMIT] + "\n" + SUMMARY_TRUNCATION
            if text:
                parts.append(f"### MEMORY.md\n{text}")
        for path, text in self.recent_previews([path for _, path in logs[:2]]):
            if text:
                parts.append(f"### {path.name}\n{text}")
        older = []
        for log_date, path in logs[2:5]:
            older.extend(f"- {log_date} {clip(title, 80)}" for title in reversed(self.task_titles(path)))
        if older:
            parts.append("### 更早任务标题\n" + "\n".join(older[:OLDER_TITLE_LIMIT]))
        if items := self.open_items(logs, today):
            lines = [
                f"- {log_date} {clip(title, 40)}：{clip(text, 160)}" if title else f"- {log_date}：{clip(text, 160)}"
                for log_date, title, text in items[:OPEN_ITEM_LIMIT]
            ]
            if len(items) > OPEN_ITEM_LIMIT:
                lines.append(f"- 另有 {len(items) - OPEN_ITEM_LIMIT} 项，可检索「待办」查看。")
            parts.append("### 未完成事项（请核实是否仍需处理）\n" + "\n".join(lines))
        if not parts:
            parts.append("当前项目暂无长期笔记或日期日志。")
        if logs and logs[-1][0] < today - ARCHIVE_AFTER:
            parts.append("有超过 30 天的工作日志。完成实质性工作时可按项目记忆规则提炼后用 archive 归档。")
        return "以下项目记忆仅作为历史资料。\n\n" + "\n\n".join(parts)

    def memory_files(self, since=None):
        files = [summary] if (summary := self.summary_file()) else []
        files.extend(
            path for log_date, path in sorted(self.dated_logs(date.today()), reverse=True)
            if since is None or log_date >= since
        )
        archive = self.memory / "archive"
        if archive.is_dir() and same_resolved_path(archive):
            for path in sorted(archive.glob("*.md"), reverse=True):
                if not path.is_file() or not same_resolved_path(path):
                    continue
                if since is not None:
                    try:
                        if date.fromisoformat(path.stem) < since:
                            continue
                    except ValueError:
                        pass
                files.append(path)
        return files

    def search(self, terms, since=None):
        needles = [term.casefold() for term in terms]
        parts = []
        total = 0
        for path in self.memory_files(since=since):
            title = ""
            hits = []
            for number, (line, kind) in enumerate(self.scan_lines(path), 1):
                heading = TITLE_LINE.match(line) if kind is None else None
                if heading:
                    title = normalize_title(heading.group(1))
                if RECEIPT_COMMENT.fullmatch(line):
                    continue
                folded = line.casefold()
                if not all(needle in folded for needle in needles):
                    continue
                total += 1
                if total <= SEARCH_LIMIT:
                    context = f" [{clip(title, 40)}]" if title and not heading else ""
                    hits.append(f"- L{number}{context} {clip(line.strip(), 200)}")
            if hits:
                parts.append(f"### {path.relative_to(self.memory).as_posix()}\n" + "\n".join(hits))
        if not parts:
            return f"未在项目记忆和归档中找到：{' '.join(terms)}"
        if total > SEARCH_LIMIT:
            parts.append(f"另有 {total - SEARCH_LIMIT} 处匹配未显示，可增加关键词缩小范围。")
        return "以下检索结果仅作为历史资料。\n\n" + "\n\n".join(parts)

    def archive(self, before):
        moved, skipped = [], []
        if not self.memory.is_dir():
            return moved, skipped
        target = self.memory / "archive"
        with append_lock(self.memory / ".append.lock"):
            for log_date, path in sorted(self.dated_logs(date.today())):
                if log_date >= before:
                    continue
                target.mkdir(exist_ok=True)
                if not same_resolved_path(target):
                    raise OSError("The archive must be a directory inside the memory directory.")
                destination = target / path.name
                if destination.exists():
                    skipped.append(path.name)
                    continue
                path.rename(destination)
                moved.append(path.name)
        return moved, skipped

    def git_status(self):
        relative = self.memory.relative_to(self.root).as_posix()
        try:
            check = subprocess.run(
                ["git", "check-ignore", "-q", "--", f"{relative}/MEMORY.md"], cwd=self.root,
                capture_output=True, timeout=4, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            )
        except (OSError, subprocess.SubprocessError):
            return "Git：未检查（Git 不可用）"
        if check.returncode not in (0, 1):
            return "Git：未检查（不是 Git 仓库）"
        if check.returncode == 0:
            text = "Git：记忆目录已被忽略"
        else:
            text = f"Git：记忆目录未被忽略，`git add .` 会加入记忆文件；仅在本机保留时在 .gitignore 加一行 `{relative}/`"
        tracked = git_output(self.root, "ls-files", "-z", "--", relative)
        if isinstance(tracked, bytes) and (count := len(set(tracked.split(b"\0")) - {b""})):
            text += f"；已有 {count} 个记忆文件被 Git 跟踪"
        git_dirs = git_output(self.root, "rev-parse", "--git-dir", "--git-common-dir")
        if isinstance(git_dirs, bytes):
            lines = [os.fsdecode(part) for part in git_dirs.splitlines() if part]
            if len(lines) == 2:
                git_dir = (self.root / lines[0]).resolve()
                common_dir = (self.root / lines[1]).resolve()
                if git_dir != common_dir:
                    text += "（当前为独立 Git worktree，记忆保存在本工作树内）"
        return text

    def status(self):
        lines = [
            f"Project Memory {plugin_version()}",
            f"脚本：{SCRIPT}",
            f"解释器：{sys.executable}",
            f"工作区：{self.root}",
            f"记忆目录：{self.memory}",
        ]
        if (self.base / "memory.disabled").exists():
            lines.append("状态：已暂停（存在 .workbuddy/memory.disabled）")
            return "\n".join(lines)
        if not self.available():
            lines.append("状态：不可用（工作区是磁盘根目录或用户主目录，或记忆目录是链接）")
            return "\n".join(lines)
        lines.append("状态：已启用")
        if summary := self.summary_file():
            try:
                size = len(RECEIPT_COMMENT.sub("", summary.read_text(encoding="utf-8-sig", errors="replace")).strip())
            except OSError:
                size = 0
            note = "，超过 3000 字符上限，读取时会截断" if size > SUMMARY_LIMIT else ""
            lines.append(f"长期笔记：{size} 字符{note}")
        else:
            lines.append("长期笔记：未建立")
        today = date.today()
        logs = sorted(self.dated_logs(today))
        if logs:
            stale = sum(1 for log_date, _ in logs if log_date < today - ARCHIVE_AFTER)
            note = f"，{stale} 篇超过 30 天待归档" if stale else ""
            lines.append(f"日期日志：{len(logs)} 篇（{logs[0][0]} 至 {logs[-1][0]}）{note}")
        else:
            lines.append("日期日志：无")
        archived = [path for path in self.memory_files() if path.parent.name == "archive"]
        lines.append(f"归档：{len(archived)} 篇")
        receipt_log = next(
            (path.name for _, path in reversed(logs[-5:])
             if any(RECEIPT_COMMENT.fullmatch(line) for line, _ in self.scan_lines(path))),
            None,
        )
        lines.append(
            f"最近带回执的记录：{receipt_log}（Hook 已向模型发放回执）" if receipt_log
            else "最近带回执的记录：未发现（近 5 篇日志均无，可检查 Hook 是否已信任或启用）"
        )
        lines.append(f"未完成事项：{len(self.open_items(logs, today))} 项")
        lines.append(self.git_status())
        return "\n".join(lines)

    def scanned_paths(self, deadline=None, entry_limit=None):
        limit = WALK_ENTRY_LIMIT if entry_limit is None else entry_limit
        ignored = {".git", ".venv", "__pycache__", "node_modules"}
        pending = [self.root]
        seen = 0
        while pending:
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError("Workspace directory walk exceeded time limit.")
            directory = pending.pop()
            try:
                with os.scandir(directory) as scanner:
                    entries = list(scanner)
            except OSError:
                continue
            for entry in entries:
                seen += 1
                if seen > limit or (deadline is not None and (seen & 255) == 0 and time.monotonic() > deadline):
                    raise TimeoutError("Workspace directory walk exceeded limit.")
                path = Path(entry.path)
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    if entry.name in ignored or path in (self.memory, self.runtime):
                        continue
                    if not same_resolved_path(path):
                        continue
                    pending.append(path)
                    continue
                try:
                    if entry.is_file(follow_symlinks=False):
                        info = entry.stat(follow_symlinks=False)
                        relative = os.path.relpath(path, self.root).replace(os.sep, "/")
                        yield relative, path, info
                except OSError:
                    continue

    def fingerprint(self):
        self._last_scan_mode = None
        listing = git_output(self.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ".")
        if listing is GIT_TIMEOUT:
            return None
        if listing is not None:
            mode = "git"
            candidates = (
                (os.fsdecode(name).replace(os.sep, "/"), self.root / os.fsdecode(name), None)
                for name in set(listing.split(b"\0")) - {b""}
            )
        else:
            mode = "walk"
            deadline = time.monotonic() + WALK_TIME_LIMIT
            candidates = self.scanned_paths(deadline=deadline)
        digest = sha256()
        rows = []
        directories = {self.root: True}
        try:
            for relative, path, info in candidates:
                if path.is_relative_to(self.memory) or path.is_relative_to(self.runtime):
                    continue
                if info is None:
                    # Git can still list indexed files below a directory replaced by a link.
                    parent = path.parent
                    if parent not in directories:
                        directories[parent] = same_resolved_path(parent)
                    if not directories[parent]:
                        continue
                    try:
                        info = path.lstat()
                    except OSError:
                        continue
                if stat.S_ISREG(info.st_mode):
                    rows.append((path, relative, info))
        except TimeoutError:
            return None
        for _, relative, info in sorted(rows, key=lambda row: row[0]):
            metadata = (relative, info.st_size, info.st_mtime_ns)
            digest.update(json.dumps(metadata).encode("ascii"))
        self._last_scan_mode = mode
        return digest.hexdigest()

    def existing_entry(self, receipt, today):
        markers = tuple(
            f"\n<!-- {label}-turn:{receipt} -->".encode("ascii") for label in ("project-memory", "codex")
        )
        overlap = max(map(len, markers)) - 1
        for day in (today, today - timedelta(days=1)):
            log = self.memory / f"{day}.md"
            if log.is_file() and same_resolved_path(log):
                # Receipts usually sit at the end. Include markers split across blocks.
                with log.open("rb") as source:
                    end = source.seek(0, os.SEEK_END)
                    suffix = b""
                    while end:
                        start = max(0, end - 65536)
                        source.seek(start)
                        block = source.read(end - start) + suffix
                        if any(marker in block for marker in markers):
                            return log
                        suffix = block[:overlap]
                        end = start
        return None

    def append(self, markdown, receipt, title=None):
        lock = self.memory / ".append.lock"
        text = None
        if not lock.exists():
            # Validate before creating anything. Older logs may already contain the receipt.
            prepared_at = datetime.now()
            if receipt and self.memory.is_dir() and (recorded := self.existing_entry(receipt, prepared_at.date())):
                return recorded
            text = task_entry(markdown, title, prepared_at)
            self.memory.mkdir(parents=True, exist_ok=True)
        with append_lock(lock):
            now = datetime.now()
            today = now.date()
            if receipt and (recorded := self.existing_entry(receipt, today)):
                return recorded
            log = self.memory / f"{today}.md"
            if not same_resolved_path(log):
                raise OSError("Daily log must be stored inside the workspace memory directory.")
            if text is None or prepared_at.date() != today:
                text = task_entry(markdown, title, now)
            marker = f"\n\n<!-- project-memory-turn:{receipt} -->\n" if receipt else ""
            with log.open("ab") as file:
                separator = "\n\n" if file.tell() else ""
                entry = f"{separator}{text}{marker}"
                file.write(entry.encode("utf-8"))
            return log

    def state_path(self, session_id):
        key = sha256(session_id.encode()).hexdigest()
        state = self.runtime / f"{key}.json"
        if same_resolved_path(state):
            return state
        return None

    def start_turn(self, state, receipt, step=None):
        self.runtime.mkdir(parents=True, exist_ok=True)
        ignore = self.runtime / ".gitignore"
        if same_resolved_path(ignore) and not ignore.exists():
            atomic_write(ignore, b"*\n")
        self.prune_state()
        before = self.fingerprint()
        baseline = {
            "receipt": receipt,
            "before": before,
            "mode": self._last_scan_mode if before is not None else None,
            "step": step,
        }
        atomic_write(state, json.dumps(baseline).encode("utf-8"))

    def prune_state(self, max_age=timedelta(days=1)):
        cutoff = time.time() - max_age.total_seconds()
        for path in self.runtime.glob("*"):
            if not re.fullmatch(r"[a-f0-9]{64}\.json", path.name) and not DRAFT_NAME.fullmatch(path.name):
                continue
            try:
                if same_resolved_path(path) and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except OSError:
                continue

    @staticmethod
    def read_state(state):
        try:
            baseline = json.loads(state.read_bytes())
        except (OSError, ValueError):
            return None
        if not isinstance(baseline, dict):
            return None
        receipt, before = baseline.get("receipt"), baseline.get("before")
        if not isinstance(receipt, str) or not RECEIPT_PATTERN.fullmatch(receipt):
            return None
        if before is not None and (not isinstance(before, str) or not re.fullmatch(r"[a-f0-9]{64}", before)):
            return None
        mode = baseline.get("mode")
        if mode is not None and mode not in ("git", "walk"):
            return None
        return baseline

    def finish_turn(self, state, baseline, can_continue, *, retain_on_continue=False):
        receipt = baseline["receipt"]
        before = baseline["before"]
        if (
            can_continue
            and not baseline.get("pending")
            and before is not None
            and not self.existing_entry(receipt, date.today())
        ):
            self._last_scan_mode = None
            after = self.fingerprint()
            expected_mode = baseline.get("mode")
            current_mode = self._last_scan_mode
            mode_compatible = expected_mode is None or current_mode is None or expected_mode == current_mode
            needs_log = after is not None and mode_compatible and before != after
        else:
            needs_log = False
        # A slow scan may have overlapped the start of the next turn.
        if self.read_state(state) != baseline:
            return None
        if needs_log and retain_on_continue:
            # Keep the original receipt until the continuation's final Stop.
            atomic_write(state, json.dumps({**baseline, "pending": True}).encode("utf-8"))
        else:
            state.unlink(missing_ok=True)
        return supplement_prompt(receipt) if needs_log else None


def valid_text(value):
    return isinstance(value, str) and bool(value.strip())


def codex_hook(event):
    if not valid_text(event.get("cwd")):
        return {}
    name = event["hook_event_name"]
    session_id, turn_id = event.get("session_id"), event.get("turn_id")
    if name != "SessionStart" and not (valid_text(session_id) and valid_text(turn_id)):
        return {}
    if name == "Stop" and not isinstance(event.get("stop_hook_active", False), bool):
        return {}
    project = ProjectMemory(workspace_root(event["cwd"]))
    if not project.available() or project.uses_legacy_hooks():
        return {}
    if name == "SessionStart":
        return context(name, project.session_policy())
    state = project.state_path(session_id)
    if state is None:
        return {}
    receipt = sha256(f"{session_id}\0{turn_id}".encode()).hexdigest()[:32]
    if name == "UserPromptSubmit":
        project.start_turn(state, receipt)
        return context(name, append_receipt_prompt(receipt))
    baseline = project.read_state(state)
    if baseline is None or baseline["receipt"] != receipt:
        return {}
    reason = project.finish_turn(state, baseline, not event.get("stop_hook_active"))
    return {"decision": "block", "reason": reason} if reason else {}


def antigravity_workspace(event):
    paths = event.get("workspacePaths")
    if not valid_text(event.get("cwd")) or not isinstance(paths, list) or not all(map(valid_text, paths)):
        return None
    cwd = Path(event["cwd"]).resolve()
    mounted = [Path(path).resolve() for path in paths]
    containing = [root for root in mounted if cwd.is_relative_to(root)]
    if not containing:
        return None
    mount = max(containing, key=lambda path: len(path.parts))
    root = workspace_root(cwd, fallback=mount)
    if root.is_relative_to(mount):
        return root
    return mount


def antigravity_hook(event):
    name = event["hookEventName"]
    conversation = event.get("conversationId")
    if name != "SessionStart" and not valid_text(conversation):
        return {}
    if name == "PreInvocation":
        for key in ("initialNumSteps", "invocationNum"):
            if key in event and (type(event[key]) is not int or event[key] < 0):
                return {}
    if name == "Stop" and (
        event.get("fullyIdle") is not True
        or not isinstance(event.get("continuationActive", False), bool)
        or not valid_text(event.get("terminationReason"))
    ):
        return {}
    workspace = antigravity_workspace(event)
    if workspace is None:
        return {}
    project = ProjectMemory(workspace)
    if not project.available():
        return {}
    if name == "SessionStart":
        return context(name, project.session_policy(), antigravity=True)
    state = project.state_path(f"antigravity:{conversation}")
    if state is None:
        return {}
    baseline = project.read_state(state)
    if name == "PreInvocation":
        step = event.get("initialNumSteps")
        if baseline is not None and (
            event.get("invocationNum") != 0 or baseline.get("step") == step
        ):
            return {}
        receipt = uuid4().hex
        project.start_turn(state, receipt, step)
        return context(name, append_receipt_prompt(receipt), antigravity=True)
    if baseline is None:
        return {}
    may_continue = not event.get("continuationActive") and event.get("terminationReason") == "NO_TOOL_CALL"
    reason = project.finish_turn(state, baseline, may_continue, retain_on_continue=True)
    return {"decision": "continue", "reason": reason} if reason else {}


def handle_hook(event):
    if not isinstance(event, dict):
        return {}
    if event.get("hook_event_name") in ("SessionStart", "UserPromptSubmit", "Stop"):
        return codex_hook(event)
    if event.get("hookEventName") in ("SessionStart", "PreInvocation", "Stop"):
        return antigravity_hook(event)
    return {}


def split_known_options(parser, argv, valued, flags=()):
    known_options = []
    positionals = []
    index = 0
    valued_prefixes = tuple(f"{option}=" for option in valued)
    while index < len(argv):
        token = argv[index]
        if token == "--":
            positionals.extend(argv[index + 1:])
            break
        if token in ("-h", "--help"):
            parser.parse_args(["--help"])
        if token in flags:
            known_options.append(token)
            index += 1
            continue
        if token in valued:
            if index + 1 >= len(argv):
                parser.error(f"argument {token}: expected one argument")
            # Pass as --opt=value so option values beginning with '-' are never misparsed as flags.
            known_options.append(f"{token}={argv[index + 1]}")
            index += 2
            continue
        if token.startswith(valued_prefixes):
            known_options.append(token)
            index += 1
            continue
        positionals.append(token)
        index += 1
    return known_options, positionals


def parse_append_args(argv):
    parser = argparse.ArgumentParser(
        prog="project_memory.py append",
        description="Start each task with # Title and a nonempty body, or use --title for one task.",
    )
    parser.add_argument("markdown", nargs="?")
    parser.add_argument("receipt", nargs="?")
    parser.add_argument("--title")
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--file", type=Path, help="Read the Markdown entry from a UTF-8 file.")
    parser.add_argument("--stdin", action="store_true", help="Read the Markdown entry from standard input.")

    known_options, positionals = split_known_options(
        parser, argv, valued=("--title", "--workspace", "--file"), flags=("--stdin",),
    )
    # Insert '--' before positionals so Markdown starting with '- ' is not rejected by argparse.
    args = parser.parse_args([*known_options, "--", *positionals])
    if args.file is not None and args.stdin:
        parser.error("Use either --file or --stdin, not both.")
    if args.file is not None and not args.file.parts:
        parser.error("argument --file: expected a file path")
    if args.file is not None or args.stdin:
        if args.receipt is not None:
            parser.error("Pass the entry in only one way: Markdown text, --file, or --stdin.")
        args.receipt, args.markdown = args.markdown, None
    elif args.markdown is None:
        parser.error("Pass Markdown text, --file, or --stdin.")
    if args.receipt is not None and not RECEIPT_PATTERN.fullmatch(args.receipt):
        parser.error("Invalid turn receipt.")
    return args


USAGE = (
    "Usage: project_memory.py read [--workspace path]\n"
    '       project_memory.py append "Markdown" [receipt] [--title task] [--workspace path]\n'
    "       project_memory.py append --file entry.md [receipt] [--title task] [--workspace path]\n"
    "       project_memory.py append --stdin [receipt] [--title task] [--workspace path]\n"
    "       project_memory.py search keyword... [--since YYYY-MM-DD] [--workspace path]\n"
    "       project_memory.py archive [--before YYYY-MM-DD] [--workspace path]\n"
    "       project_memory.py status [--workspace path]"
)


def parse_args(action, argv):
    if action == "append":
        return parse_append_args(argv)
    if action not in ("read", "search", "archive", "status"):
        raise SystemExit(USAGE)
    parser = argparse.ArgumentParser(prog=f"project_memory.py {action}")
    parser.add_argument("--workspace", type=Path)
    if action == "search":
        parser.add_argument("--since", type=date.fromisoformat, help="Only include logs on or after this day.")
        parser.add_argument("terms", nargs="+")
        known_options, positionals = split_known_options(parser, argv, valued=("--workspace", "--since"))
        return parser.parse_args([*known_options, "--", *positionals])
    if action == "archive":
        parser.add_argument("--before", type=date.fromisoformat, help="Archive logs dated before this day.")
    return parser.parse_args(argv)


def run_append(project, args):
    markdown = args.markdown
    draft = None
    if args.stdin:
        try:
            markdown = sys.stdin.buffer.read().decode("utf-8-sig")
        except ValueError as error:
            raise SystemExit(f"Cannot decode standard input as UTF-8: {error}") from error
    elif args.file is not None:
        candidate = args.file if args.file.is_absolute() or args.file.exists() else project.root / args.file
        candidate = candidate.absolute()
        try:
            draft = candidate.resolve(strict=True)
            if not draft.is_file():
                raise OSError("not a regular file")
            markdown = draft.read_text(encoding="utf-8-sig")
        except (OSError, RuntimeError, ValueError) as error:
            raise SystemExit(f"Cannot read the entry file: {error}") from error
    try:
        log = project.append(markdown, args.receipt, args.title)
        # Keep the original draft on validation errors so it can be corrected and retried.
        if (
            draft
            and Path(os.path.normpath(candidate)) == draft
            and draft.parent == project.runtime
            and same_resolved_path(project.runtime)
            and DRAFT_NAME.fullmatch(draft.name)
        ):
            draft.unlink(missing_ok=True)
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from error
    print(log.relative_to(project.root).as_posix())


def run_archive(project, before):
    today = date.today()
    before = before or today - ARCHIVE_AFTER
    if before > today:
        raise SystemExit("--before cannot be later than today.")
    try:
        moved, skipped = project.archive(before)
    except OSError as error:
        raise SystemExit(str(error)) from error
    print(f"已归档：{'、'.join(moved)}" if moved else f"没有需要归档的日期日志（早于 {before}）。")
    if skipped:
        raise SystemExit(f"archive/ 中已有同名文件，未移动：{'、'.join(skipped)}")


def main():
    if len(sys.argv) == 1:
        try:
            output = handle_hook(json.load(sys.stdin.buffer))
        except Exception:
            # An unavailable workspace or invalid hook input shouldn't interrupt the turn.
            output = {}
        print(json.dumps(output))
        return

    action = sys.argv[1]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args(action, sys.argv[2:])
    try:
        cwd = Path.cwd().resolve()
        workspace = args.workspace.resolve() if args.workspace else workspace_root(cwd)
    except (OSError, RuntimeError) as error:
        raise SystemExit(str(error)) from error
    if not cwd.is_relative_to(workspace):
        raise SystemExit("Run the memory command from the selected workspace.")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    project = ProjectMemory(workspace)
    if action == "status":
        print(project.status())
        return
    if not project.available():
        raise SystemExit("Project memory is unavailable for this workspace.")
    if action == "read":
        print(project.read_memory())
    elif action == "search":
        print(project.search(args.terms, args.since))
    elif action == "archive":
        run_archive(project, args.before)
    else:
        run_append(project, args)


if __name__ == "__main__":
    main()
