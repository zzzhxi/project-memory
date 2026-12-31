import json
import os
import re
import stat
import sys
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from hashlib import sha256
from itertools import chain
from pathlib import Path


CACHE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
SCRIPT = Path(__file__).resolve()
SUMMARY_LIMIT = 3000
SUMMARY_TRUNCATION = "[长期笔记超过 3000 字符，后续内容未显示，请精简或直接打开文件]"
DAILY_CONTEXT_LIMIT = 1500
BODY_LINE_LIMIT = 300
DAILY_PREVIEW_NOTICE = "[最近任务节选，完整记录见当日日志]"
PREVIEW_TRUNCATION = "[本任务部分内容省略]"
OLDER_TITLE_LIMIT = 16
RECENT_TITLE_LIMIT = 3
OPEN_ITEM_LIMIT = 8
SEARCH_LIMIT = 40
SEARCH_CHAR_LIMIT = 4500
SEARCH_TASK_LINE_LIMIT = 6
WALK_TIME_LIMIT = 5
WALK_ENTRY_LIMIT = 50000
GIT_TIMEOUT_LIMIT = 4
SCAN_ALGO_FULL = "full-v2"
SCAN_ALGO_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,32}")
REPARSE_POINT_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
ARCHIVE_AFTER = timedelta(days=30)
TASK_HEADING = re.compile(r"^ {0,3}#{1,2}[ \t]+(\S.*)")
TITLE_LINE = re.compile(r"^ {0,3}##[ \t]+(\S.*?)[ \t]*$")
OPEN_ITEM = re.compile(
    r"^[ \t]*(?:[-*+][ \t]+)?"
    r"(?P<bold>\*\*)?"
    r"(?P<label>待办|已完成|已取消)"
    r"(?P<close1>\*\*)?[：:](?P<close2>\*\*)?"
    r"[ \t]*(?P<text>\S.*?)[ \t]*$"
)
TODO_ID_REF = re.compile(
    r"^\[?([0-9a-fA-F]{6,64})\]?(?:$|[\s，,。；;：:、\-—/（(【]|[.!?](?:$|\s))"
)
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
RECEIPT_COMMENT = re.compile(r"<!-- (?:project-memory|codex)-turn:([a-f0-9]{32}) -->[ \t]*")
TASK_ID_PATTERN = re.compile(r"t_[0-9a-f]{12}")
TASK_ID_COMMENT = re.compile(r"<!-- project-memory-task:(t_[0-9a-f]{12}) -->[ \t]*")
LEGACY_SCRIPT = ".workbuddy/project-memory.py"
GIT_TIMEOUT = object()
WINDOWS_MAX_PATH = 260
DIAGNOSTIC = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2} "
    r"(?:SessionStart|UserPromptSubmit|PreInvocation|Stop|Baseline|StopScan) "
    r"[A-Za-z][A-Za-z0-9_]{0,63}(?: errno=-?\d{1,10})?"
)


def filesystem_root(root):
    # Windows can reject a normal workspace path once the session hash and
    # backup suffix are appended. Keep all internal paths in the same namespace.
    if os.name != "nt" or not root.is_absolute():
        return root
    longest = root / ".workbuddy" / ".hook-state" / ("0" * 64 + ".backup")
    name = str(root)
    if name.startswith("\\\\?\\") or len(str(longest).encode("utf-16-le")) // 2 < WINDOWS_MAX_PATH:
        return root
    if name.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + name[2:])
    return Path("\\\\?\\" + name)


_MEMORY_INDEX_CACHE = {}
_MEMORY_RECALL_CACHE = {}
_MEMORY_GOVERNANCE_CACHE = {}
_MEMORY_PURGE_CACHE = {}


class _ModuleProxy:
    def __init__(self, namespace):
        self._ns = namespace

    def __getattr__(self, name):
        try:
            return self._ns[name]
        except KeyError as error:
            raise AttributeError(name) from error


def _self_module():
    return sys.modules.get(__name__) or _ModuleProxy(globals())


def _load_sibling_module(filename, prefix, cache):
    target = SCRIPT.with_name(filename)
    key = str(target)
    if key in cache:
        return cache[key]
    if not target.is_file():
        return None
    import importlib.util

    name = f"{prefix}_{sha256(key.encode('utf-8')).hexdigest()[:12]}"
    spec = importlib.util.spec_from_file_location(name, target)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    cache[key] = module
    return module


def _load_memory_index():
    return _load_sibling_module("memory_index.py", "_pm_memory_index", _MEMORY_INDEX_CACHE)


def _load_memory_recall():
    return _load_sibling_module("memory_recall.py", "_pm_memory_recall", _MEMORY_RECALL_CACHE)


def _load_memory_governance():
    return _load_sibling_module("memory_governance.py", "_pm_memory_governance", _MEMORY_GOVERNANCE_CACHE)


def _load_memory_purge():
    return _load_sibling_module("memory_purge.py", "_pm_memory_purge", _MEMORY_PURGE_CACHE)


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


def search_excerpt(text, needles, limit):
    if len(text) <= limit:
        return text
    folded = text.casefold()
    hits = [(pos, len(term)) for term in needles if (pos := folded.find(term)) >= 0]
    if not hits:
        return clip(text, limit)
    first, width = min(hits)
    last = max(pos + size for pos, size in hits)
    if last - first > limit - 2:
        last = first + width
    # A Unicode character can expand during casefold (e.g. ß -> ss).
    if len(folded) != len(text):
        offset = 0
        for index, char in enumerate(text):
            if offset <= first:
                start = index
            offset += len(char.casefold())
            if offset >= last:
                first, last = start, index + 1
                break
    if last <= limit - 1:
        return clip(text, limit)
    padding = max(0, limit - 2 - (last - first)) // 2
    start = min(first - padding, len(text) - limit + 1)
    return clip("…" + text[start:], limit)


def truncate_on_line_boundary(text, limit):
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit + 1)
    if cut > 0:
        return text[:cut].rstrip("\r\n")
    return text[:limit]


def todo_key(text):
    return normalize_title(text).rstrip("。.；;").casefold()


def todo_digest(key):
    return sha256(key.encode("utf-8")).hexdigest()


def assign_todo_ids(keys):
    # In sorted order the longest shared prefix must be with a neighbour.
    ordered = sorted((todo_digest(key), key) for key in keys)
    ids = {}
    left = 0
    for i, (digest, key) in enumerate(ordered):
        right = 0
        if i + 1 < len(ordered):
            right = len(os.path.commonprefix((digest, ordered[i + 1][0])))
        ids[key] = digest[:max(6, left + 1, right + 1)]
        left = right
    return ids


def plugin_version():
    for manifest in (".antigravity-plugin", ".codex-plugin"):
        try:
            data = json.loads((SCRIPT.parent.parent / manifest / "plugin.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("version"), str):
            return data["version"]
    return "未知版本"


def git_output(cwd, *args, timeout=GIT_TIMEOUT_LIMIT):
    import subprocess

    if timeout is not None and timeout <= 0:
        return GIT_TIMEOUT
    try:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, timeout=timeout, check=True,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        ).stdout
    except subprocess.TimeoutExpired:
        return GIT_TIMEOUT
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None


def publish_exclusive(source, destination):
    if os.name == "nt":
        source.rename(destination)  # Windows rename refuses existing destinations.
    else:
        os.link(source, destination)
        source.unlink()


def atomic_write(path, content, *, claim=None):
    from tempfile import NamedTemporaryFile

    file = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(file.name)
    try:
        with file:
            file.write(content)
        if claim is None:
            temporary.replace(path)
        else:
            # Publish only into a vacant name. An independent save after the
            # original was claimed must never be replaced by our staged copy.
            claim()
            publish_exclusive(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def append_lock(path):
    if not same_resolved_path(path):
        raise OSError("Project Memory lock must be stored inside the memory directory.")
    with path.open("a+b") as file:
        if os.name == "nt":
            import errno
            import msvcrt

            file.seek(0)
            # LK_LOCK sleeps a full second between attempts. A synchronized
            # burst can exhaust all attempts even for millisecond writes.
            deadline = time.monotonic() + 10
            while True:
                try:
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EDEADLK) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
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
    import shlex
    return shlex.join(args)


def supplement_prompt(receipt):
    return (
        "工作区有变化且缺少回执，请遵守用户的记忆指示，仅对本轮未记录的实质性成果"
        "补写带标题的 Markdown 草稿，多项内容分点，"
        f"在开局 draft 命令末尾加空格及回执 {receipt}，按返回命令写入，其他会话的改动或临时产物无需补记。"
    )


def log_lines(source, limit=DAILY_CONTEXT_LIMIT):
    # Delay blank lines so trailing whitespace never displaces the latest task.
    blanks = 0
    after_meta = False
    for line, kind in code_aware_lines(source):
        if kind is None and (RECEIPT_COMMENT.fullmatch(line) or TASK_ID_COMMENT.fullmatch(line)):
            after_meta = True
            blanks = max(blanks, 1)
            continue
        if not line.strip():
            if not after_meta:
                blanks += 1
            continue
        for _ in range(min(blanks, limit + 1)):
            yield "\n"
        blanks = 0
        after_meta = False
        yield line + "\n"


def summary_text(path):
    with path.open(encoding="utf-8-sig", errors="replace") as source:
        return "\n".join(
            line for line, kind in code_aware_lines(source)
            if kind is not None or (not RECEIPT_COMMENT.fullmatch(line) and not TASK_ID_COMMENT.fullmatch(line))
        ).strip()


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
            if TASK_ID_COMMENT.fullmatch(line) or RECEIPT_COMMENT.fullmatch(line):
                raise ValueError(f"第 {i + 1} 行含保留的任务 ID 或回执，示例请放入代码围栏。")
            if not in_table:
                validate_body_line(line, i + 1)
            if DRAFT_HEADING.match(line):  # Level-one headings already delimit the tasks.
                line = line.replace("##", "###", 1)
        body.append(line)
    return "\n".join(body).strip("\n")


def task_entry(markdown, title, now, *, include_task_ids=False):
    """Validate the whole draft before opening the journal, retaining source line numbers."""
    source = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = list(code_aware_lines(source, require_closed=True))
    first = next((i for i, (line, _) in enumerate(lines) if line.strip()), 0)
    starts = []
    h2_starts = []
    for i, (line, kind) in enumerate(lines):
        heading = DRAFT_HEADING.match(line) if kind is None else None
        if heading and heading[1] == "#":
            starts.append(i)
        elif heading and heading[1] == "##":
            h2_starts.append(i)
    if starts and starts[0] != first:
        raise ValueError(f"第 {starts[0] + 1} 行的一级标题前有内容，请以 # 任务标题 开始草稿。")
    if title is not None and len(starts) > 1:
        raise ValueError(f"第 {starts[1] + 1} 行出现第二个任务，--title 仅适用于单任务，请移除该参数。")
    if not starts and title is None and len(h2_starts) > 1:
        raise ValueError(
            f"第 {h2_starts[1] + 1} 行出现多个二级标题（##），请改用 `# 任务标题` 分隔每项独立任务，或用 `###` 表示任务内小节。"
        )

    # Without a level-one heading, accept one leading ## or an explicit --title.
    starts = starts or [first]
    entries = []
    uuid_gen = None
    if include_task_ids:
        from uuid import uuid4
        uuid_gen = uuid4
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
        if include_task_ids:
            tid = f"t_{uuid_gen().hex[:12]}"
            entries.append(f"## {now:%H:%M} {name}\n\n{text}\n\n<!-- project-memory-task:{tid} -->")
        else:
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


def section_title(section):
    first = section.partition("\n")[0]
    match = TITLE_LINE.match(first)
    if match and not BARE_TIME.fullmatch(match.group(1)):
        return normalize_title(match.group(1))
    return None


def daily_preview_with_omitted(source, limit=DAILY_CONTEXT_LIMIT):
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
            return text, False, []
    budget = limit - len(DAILY_PREVIEW_NOTICE)
    kept = deque()
    omitted = []
    size = 0
    for section in recent_log_sections(chain(sample, lines), limit):
        if not section:
            continue
        while kept and size + len(section) + 2 > budget:
            dropped = kept.popleft()
            size -= len(dropped) + 2
            if title := section_title(dropped):
                omitted.append(title)
        kept.append(section)
        size += len(section) + 2
    if not kept:
        return "", True, list(reversed(omitted))
    if size > budget:
        kept[0] = clip_latest_section(kept[0], budget - 2)
    return "\n\n".join([DAILY_PREVIEW_NOTICE, *kept]), True, list(reversed(omitted))


def daily_preview(source, limit=DAILY_CONTEXT_LIMIT):
    return daily_preview_with_omitted(source, limit)[0]


class ProjectMemory:
    def __init__(self, root):
        self.workspace = root
        self.root = filesystem_root(root)
        self.base = self.root / ".workbuddy"
        self.memory = self.base / "memory"
        self.runtime = self.base / ".hook-state"
        self._last_scan_mode = None
        self._last_scan_algo = None

    def available(self):
        home = home_directory()
        return (
            self.root.is_dir()
            and self.root != Path(self.root.anchor)
            and (home is None or self.root != filesystem_root(home))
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

    @staticmethod
    def _file_is_safe(path, info=None):
        """Fast check that a direct child file inside a verified directory is a regular non-link file."""
        if info is None:
            try:
                info = os.lstat(path)
            except OSError:
                return False
        if not stat.S_ISREG(info.st_mode):
            return False
        if os.name == "nt":
            attrs = getattr(info, "st_file_attributes", None)
            if attrs is not None and REPARSE_POINT_FLAG and (attrs & REPARSE_POINT_FLAG) == 0:
                return True
            return same_resolved_path(path)
        return True

    def dated_logs(self, today, directory=None):
        target = directory or self.memory
        if not target.is_dir() or not same_resolved_path(target):
            return
        try:
            with os.scandir(target) as scanner:
                for entry in scanner:
                    name = entry.name
                    if len(name) != 13 or not name.endswith(".md"):
                        continue
                    try:
                        log_date = date.fromisoformat(name[:-3])
                    except ValueError:
                        continue
                    if log_date > today:
                        continue
                    path = Path(entry.path)
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if self._file_is_safe(path, info):
                        yield log_date, path
        except OSError:
            return

    def session_policy(self, session=None):
        policy = SCRIPT.with_name("memory-policy.md").read_text(encoding="utf-8")
        key = sha256(session.encode()).hexdigest() if session else None
        binding = ("--session", key) if key else ()
        prepare = memory_command("draft", *binding, workspace=self.workspace)
        hint = "" if key else "\n缺少会话标识，直接用 draft 记录，不等 Stop。若收到提醒，已记录的内容无需重复。"
        return (
            f"项目记忆目录：{self.memory}。\n\n"
            f"{policy.strip()}\n\n"
            f"{self.overview()}\n\n"
            f"按需读取命令：{memory_command('read', workspace=self.workspace)}\n"
            f"草稿准备命令：{prepare}{hint}"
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

    @staticmethod
    def _parse_log_metadata_from_code_lines(code_lines):
        titles = []
        events = []
        has_receipt = False
        title = ""
        for line, kind in code_lines:
            if kind is not None:
                continue
            if not has_receipt and RECEIPT_COMMENT.fullmatch(line):
                has_receipt = True
                continue
            if heading := TITLE_LINE.match(line):
                raw_title = normalize_title(heading.group(1))
                if BARE_TIME.fullmatch(raw_title):
                    title = ""
                else:
                    title = raw_title
                    titles.append(raw_title)
                continue
            if not (match := OPEN_ITEM.match(line)):
                continue
            text = match.group("text")
            if (
                match.group("bold")
                and not (match.group("close1") or match.group("close2"))
                and text.endswith("**")
            ):
                text = text[:-2].rstrip()
            text = normalize_title(text)
            if text:
                opening = match.group("label") == "待办"
                ref = None if opening else TODO_ID_REF.match(text)
                events.append((opening, title, text, ref.group(1).lower() if ref else None))
        return titles, events, has_receipt

    def _parse_log_metadata(self, path):
        return self._parse_log_metadata_from_code_lines(self.scan_lines(path))

    def _get_log_metadata(self, path, parsed=None):
        if parsed is not None and path in parsed:
            return parsed[path]
        meta = self._parse_log_metadata(path)
        if parsed is not None:
            parsed[path] = meta
        return meta

    def task_titles(self, path):
        return self._parse_log_metadata(path)[0]

    def _todo_events(self, path):
        yield from self._parse_log_metadata(path)[1]

    def _extend_todo_history(self, sources, events, today, parsed=None):
        # Replay each ID against its own day's window. Earlier references can
        # extend the required history, including logs moved since that day.
        archive = self.memory / "archive"
        if archive.is_dir() and same_resolved_path(archive):
            for day, path in self.dated_logs(today, archive):
                sources.setdefault(day, path)
        reference_day = None
        for day in sorted(sources, reverse=True):
            if day not in events:
                if reference_day is None or reference_day - day > ARCHIVE_AFTER:
                    continue
                events[day] = list(self._get_log_metadata(sources[day], parsed)[1])
            if any(ref for *_, ref in events[day]):
                reference_day = day

    def _collect_open_items(self, logs, today=None, *, apply_cutoff=True, parsed=None):
        today = today or date.today()
        sources = dict(logs)
        visible = {day for day in sources if not apply_cutoff or day >= today - ARCHIVE_AFTER}
        events = {day: list(self._get_log_metadata(sources[day], parsed)[1]) for day in visible}
        has_refs = any(ref for entries in events.values() for *_, ref in entries)
        if has_refs:
            self._extend_todo_history(sources, events, today, parsed=parsed)
        items = {}
        buckets = defaultdict(dict)
        for day in sorted(events):
            for opening, title, text, prefix in events[day]:
                key = todo_key(text)
                if opening:
                    items.pop(key, None)
                    items[key] = (day, title, text)
                    if has_refs:
                        digest = todo_digest(key)
                        buckets[digest[:6]][key] = digest
                    continue
                if key not in items and prefix:
                    matches = [
                        candidate for candidate, digest in buckets.get(prefix[:6], {}).items()
                        if digest.startswith(prefix) and day - items[candidate][0] <= ARCHIVE_AFTER
                    ]
                    if len(matches) != 1:
                        continue
                    key = matches[0]
                if key in items:
                    del items[key]
                    if has_refs:
                        del buckets[todo_digest(key)[:6]][key]
        return {key: item for key, item in reversed(items.items()) if item[0] in visible}

    def open_items(self, logs, today=None, *, parsed=None):
        return list(self._collect_open_items(logs, today, parsed=parsed).values())

    def open_items_with_ids(self, logs, today=None, *, apply_cutoff=True, parsed=None):
        items = self._collect_open_items(logs, today, apply_cutoff=apply_cutoff, parsed=parsed)
        ids = assign_todo_ids(items)
        return [(ids[key], *item) for key, item in items.items()]

    def overview(self):
        today = date.today()
        logs = sorted(self.dated_logs(today), reverse=True)
        summary = self.summary_file()
        if not logs and summary is None:
            return "记忆概况：暂无长期笔记或日期日志。"
        summary_len = 0
        if summary:
            try:
                summary_len = len(summary_text(summary))
            except OSError:
                summary_len = 0
        facts = ["长期笔记" + ("已建立" if summary else "未建立")]
        if logs:
            facts.append(f"日期日志 {len(logs)} 篇，最近 {logs[0][0]}")
        if summary_len > SUMMARY_LIMIT:
            facts.append(f"长期笔记超限（{summary_len}/{SUMMARY_LIMIT} 字）")
        parsed = {}
        if items := self.open_items(logs, today, parsed=parsed):
            facts.append(f"未完成事项 {len(items)} 项")
        recent = []
        for log_date, path in logs[:5]:
            for title in reversed(self._get_log_metadata(path, parsed)[0]):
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
    def _read_bounded_lines(path, max_bytes=1_048_576):
        try:
            if path.stat().st_size > max_bytes:
                return None
            with path.open(encoding="utf-8-sig", errors="replace") as source:
                return source.readlines()
        except OSError:
            return []

    @classmethod
    def preview_detail(cls, path, limit, *, raw_lines=None):
        if raw_lines is not None:
            return daily_preview_with_omitted(raw_lines, limit)
        try:
            with path.open(encoding="utf-8-sig", errors="replace") as source:
                return daily_preview_with_omitted(source, limit)
        except OSError:
            return "", False, []

    @classmethod
    def preview(cls, path, limit):
        return cls.preview_detail(path, limit)[0]

    def recent_previews_detail(self, paths, *, parsed=None):
        cached_lines = {}
        for path in paths:
            raw = self._read_bounded_lines(path)
            if raw is not None:
                cached_lines[path] = raw
                if parsed is not None and path not in parsed:
                    parsed[path] = self._parse_log_metadata_from_code_lines(code_aware_lines(raw))
        if len(paths) < 2:
            return [
                (path, *self.preview_detail(path, DAILY_CONTEXT_LIMIT, raw_lines=cached_lines.get(path)))
                for path in paths
            ]
        # Two logs share one budget, with newest always having first claim on unused budget.
        # Only spill newest's surplus to older when newest fits verbatim without truncation.
        total = 2 * DAILY_CONTEXT_LIMIT
        newest, older = paths
        older_text, older_truncated, older_omitted = self.preview_detail(
            older, DAILY_CONTEXT_LIMIT, raw_lines=cached_lines.get(older)
        )
        newest_text, newest_truncated, newest_omitted = self.preview_detail(
            newest, total - len(older_text), raw_lines=cached_lines.get(newest)
        )
        if not newest_truncated and older_truncated and total - len(newest_text) > DAILY_CONTEXT_LIMIT:
            older_text, older_truncated, older_omitted = self.preview_detail(
                older, total - len(newest_text), raw_lines=cached_lines.get(older)
            )
        return [
            (newest, newest_text, newest_truncated, newest_omitted),
            (older, older_text, older_truncated, older_omitted),
        ]

    def recent_previews(self, paths):
        return [(path, text) for path, text, _, _ in self.recent_previews_detail(paths)]

    def read_memory(self):
        today = date.today()
        logs = sorted(self.dated_logs(today), reverse=True)
        parts = []
        if summary := self.summary_file():
            try:
                text = summary_text(summary)
            except OSError:
                text = ""
            if len(text) > SUMMARY_LIMIT:
                text = truncate_on_line_boundary(text, SUMMARY_LIMIT) + "\n" + SUMMARY_TRUNCATION
            if text:
                parts.append(f"### MEMORY.md\n{text}")
        parsed = {}
        recent_logs = logs[:2]
        older = []
        for (log_date, _), (path, text, _, omitted) in zip(
            recent_logs, self.recent_previews_detail([path for _, path in recent_logs], parsed=parsed)
        ):
            if text:
                parts.append(f"### {path.name}\n{text}")
            older.extend(f"- {log_date} {clip(title, 80)}" for title in omitted)
        for log_date, path in logs[2:5]:
            older.extend(f"- {log_date} {clip(title, 80)}" for title in reversed(self._get_log_metadata(path, parsed)[0]))
        if older:
            shown = older[:OLDER_TITLE_LIMIT]
            if len(older) > OLDER_TITLE_LIMIT:
                shown.append(f"- 另有 {len(older) - OLDER_TITLE_LIMIT} 条更早任务标题未显示，可用 search 检索。")
            parts.append("### 更早任务标题\n" + "\n".join(shown))
        if items := self.open_items_with_ids(logs, today, parsed=parsed):
            lines = [
                f"- [{item_id}] {log_date} {clip(title, 40)}：{clip(text, 160)}"
                if title else f"- [{item_id}] {log_date}：{clip(text, 160)}"
                for item_id, log_date, title, text in items[:OPEN_ITEM_LIMIT]
            ]
            if len(items) > OPEN_ITEM_LIMIT:
                lines.append(
                    f"- 另有 {len(items) - OPEN_ITEM_LIMIT} 项未显示，可把按需读取命令中的 read 换成 todos 查看全部。"
                )
            parts.append("### 未完成事项（请核实是否仍需处理）\n" + "\n".join(lines))
        if not parts:
            parts.append("当前项目暂无长期笔记或日期日志。")
        if logs and logs[-1][0] < today - ARCHIVE_AFTER:
            stale = sum(1 for log_date, _ in logs if log_date < today - ARCHIVE_AFTER)
            parts.append(
                f"有超过 30 天的工作日志（共 {stale} 篇）：先将仍有效的结论提炼到 MEMORY.md，"
                "再把按需读取命令中的 read 换成 archive 移入 archive/。"
            )
        return "以下项目记忆仅作为历史资料。\n\n" + "\n\n".join(parts)

    def todos(self):
        today = date.today()
        logs = sorted(self.dated_logs(today), reverse=True)
        items = self.open_items_with_ids(logs, today)
        if not items:
            return "当前项目近 30 天内暂无未完成事项。"
        lines = [
            f"- [{item_id}] {log_date} {clip(title, 40)}：{text}"
            if title else f"- [{item_id}] {log_date}：{text}"
            for item_id, log_date, title, text in items
        ]
        return (
            f"以下为近 30 天内全部未完成事项（共 {len(items)} 项，销项可写 `- 已完成：<ID>` 或 `- 已取消：<ID>`）：\n\n"
            + "\n".join(lines)
        )

    def memory_files(self, since=None):
        files = [summary] if (summary := self.summary_file()) else []
        files.extend(self.journal_files(date.today(), since))
        return files

    def archive_files(self, since=None):
        archive = self.memory / "archive"
        if not archive.is_dir() or not same_resolved_path(archive):
            return
        matched = []
        try:
            with os.scandir(archive) as scanner:
                for entry in scanner:
                    name = entry.name
                    if not name.endswith(".md"):
                        continue
                    path = Path(entry.path)
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not self._file_is_safe(path, info):
                        continue
                    if since is not None:
                        try:
                            if date.fromisoformat(name[:-3]) < since:
                                continue
                        except ValueError:
                            pass
                    matched.append((name, path))
        except OSError:
            return
        for _, path in sorted(matched, key=lambda item: item[0], reverse=True):
            yield path

    def journal_files(self, today, since=None):
        yield from (
            path for log_date, path in sorted(self.dated_logs(today), reverse=True)
            if since is None or log_date >= since
        )
        yield from self.archive_files(since)

    def _parse_search_sections(self, path):
        sections = []
        current = None
        for number, (line, kind) in enumerate(self.scan_lines(path), 1):
            if kind is None and (RECEIPT_COMMENT.fullmatch(line) or TASK_ID_COMMENT.fullmatch(line)):
                continue
            heading = TASK_HEADING.match(line) if kind is None else None
            if heading:
                raw_title = normalize_title(heading.group(1))
                display_title = "" if BARE_TIME.fullmatch(raw_title) else raw_title
                current = (display_title, number, line, [])
                sections.append(current)
                continue
            if current is None:
                current = ("", None, None, [])
                sections.append(current)
            current[3].append((number, line))
        return sections

    @staticmethod
    def _format_search_section(section, needles):
        display_title, heading_num, heading_line, body_lines = section
        all_lines = ([heading_line] if heading_line is not None else []) + [line for _, line in body_lines]
        section_folded = "\n".join(all_lines).casefold()
        if not all(needle in section_folded for needle in needles):
            return None

        matched_body = [
            (num, line) for num, line in body_lines
            if any(needle in line.casefold() for needle in needles)
        ]
        if len(matched_body) > SEARCH_TASK_LINE_LIMIT:
            chosen = {}
            covered = set()
            for num, line in matched_body:
                folded = line.casefold()
                hits = {n for n in needles if n in folded}
                if hits - covered:
                    chosen[num] = line
                    covered |= hits
                    if len(chosen) >= SEARCH_TASK_LINE_LIMIT:
                        break
            for num, line in matched_body:
                if len(chosen) >= SEARCH_TASK_LINE_LIMIT:
                    break
                chosen.setdefault(num, line)
            selected = sorted(chosen.items())
            extra_lines = len(matched_body) - len(selected)
        else:
            selected = matched_body
            extra_lines = 0

        if display_title:
            out = [f"- L{heading_num} [{search_excerpt(display_title, needles, 60)}]"]
            if not selected:
                first_body = next(((num, line) for num, line in body_lines if line.strip()), None)
                if first_body:
                    selected = [first_body]
            for num, line in selected:
                out.append(f"  - L{num} {search_excerpt(line.strip(), needles, 200)}")
            if extra_lines:
                out.append(f"  - …（本任务另有 {extra_lines} 行匹配）")
            return "\n".join(out)

        out = []
        if not selected and heading_line is not None:
            out.append(f"- L{heading_num} {clip(heading_line.strip(), 200)}")
            first_body = next(((num, line) for num, line in body_lines if line.strip()), None)
            if first_body:
                selected = [first_body]
        for num, line in selected:
            out.append(f"- L{num} {search_excerpt(line.strip(), needles, 200)}")
        if extra_lines:
            out.append(f"- …（本节另有 {extra_lines} 行匹配）")
        return "\n".join(out) if out else None

    def search_direct(self, terms, since=None):
        needles = [term.casefold() for term in terms]
        header = "以下检索结果仅作为历史资料。\n\n"
        footer_reserve = 64
        parts = []
        shown = 0
        total = 0
        used_chars = len(header)
        capped = False
        summary_path = self.summary_file()

        for path in self.memory_files(since=since):
            sections = self._parse_search_sections(path)
            if path != summary_path:
                sections.reverse()
            file_header = f"### {path.relative_to(self.memory).as_posix()}"
            file_hits = []
            for section in sections:
                formatted = self._format_search_section(section, needles)
                if formatted is None:
                    continue
                total += 1
                if capped or shown >= SEARCH_LIMIT:
                    continue
                addition = (
                    (2 if parts else 0) + len(file_header) + 1 + len(formatted)
                    if not file_hits else 1 + len(formatted)
                )
                if shown > 0 and used_chars + addition + footer_reserve > SEARCH_CHAR_LIMIT:
                    capped = True
                    continue
                file_hits.append(formatted)
                used_chars += addition
                shown += 1
            if file_hits:
                parts.append(file_header + "\n" + "\n".join(file_hits))

        if not parts:
            return f"未在项目记忆和归档中找到：{' '.join(terms)}"
        if total > shown:
            parts.append(
                f"另有 {total - shown} 处匹配未显示（已按最近优先截断），可增加关键词或用 --since 缩小范围。"
            )
        return header + "\n\n".join(parts)

    def search(self, terms, since=None, *, use_index=None):
        if use_index is None:
            use_index = os.environ.get("PM_DISABLE_INDEX") != "1"
        if use_index:
            try:
                idx = _load_memory_index()
                if idx is not None:
                    result = idx.search_indexed(self, _self_module(), terms, since=since)
                    if result is not None:
                        return result
            except Exception:
                pass
        return self.search_direct(terms, since=since)

    def reindex(self):
        idx = _load_memory_index()
        if idx is None:
            raise RuntimeError("检索索引模块 memory_index.py 缺失。")
        return idx.rebuild_index(self, _self_module())

    def recall(self, query, *, files=None, limit=5, since=None, use_index=None, as_json=False, include_history=False):
        if use_index is None:
            use_index = os.environ.get("PM_DISABLE_INDEX") != "1"
        mod = _load_memory_recall()
        if mod is None:
            raise RuntimeError("任务召回模块 memory_recall.py 缺失。")
        payload = mod.recall_tasks(
            self, _self_module(), query,
            file_filters=files, limit=limit, since=since, use_index=use_index,
            include_history=include_history,
        )
        if as_json:
            return json.dumps(payload, ensure_ascii=False, indent=2)
        return mod.format_recall_text(_self_module(), payload, query, include_history=include_history)

    def explain(self, query, *, files=None, limit=5, since=None, use_index=None, as_json=False, include_history=False):
        if use_index is None:
            use_index = os.environ.get("PM_DISABLE_INDEX") != "1"
        recall_mod = _load_memory_recall()
        gov_mod = _load_memory_governance()
        if recall_mod is None or gov_mod is None:
            raise RuntimeError("召回或治理模块缺失。")
        payload = recall_mod.recall_tasks(
            self, _self_module(), query,
            file_filters=files, limit=limit, since=since, use_index=use_index,
            include_history=include_history, include_explain=True, readonly=True,
        )
        if as_json:
            return json.dumps(payload, ensure_ascii=False, indent=2)
        return gov_mod.format_explain_text(_self_module(), payload)

    def doctor(self, *, as_json=False):
        gov_mod = _load_memory_governance()
        if gov_mod is None:
            raise RuntimeError("记忆治理模块 memory_governance.py 缺失。")
        report = gov_mod.build_doctor_report(self, _self_module())
        if as_json:
            return json.dumps(report, ensure_ascii=False, indent=2)
        return gov_mod.format_doctor_text(report)

    def stats(self, *, as_json=False):
        gov_mod = _load_memory_governance()
        if gov_mod is None:
            raise RuntimeError("记忆治理模块 memory_governance.py 缺失。")
        report = gov_mod.build_stats_report(self, _self_module())
        if as_json:
            return json.dumps(report, ensure_ascii=False, indent=2)
        return gov_mod.format_stats_text(report)

    def govern(self, subaction, *, target_id=None, reason=None, by_id=None, title=None, body=None,
               apply=False, include_summary=False, confirm_token=None, as_json=False):
        gov_mod = _load_memory_governance()
        if gov_mod is None:
            raise RuntimeError("记忆治理模块 memory_governance.py 缺失。")
        if subaction == "suggest":
            sug = gov_mod.build_curation_suggestions(self, _self_module())
            if as_json:
                return json.dumps(sug, ensure_ascii=False, indent=2)
            return gov_mod.format_curation_suggestions_text(_self_module(), sug)
        if subaction in ("supersede", "correct", "suppress", "restore"):
            norm_act = "supersede" if subaction == "correct" else subaction
            payload = gov_mod.run_govern_state_change(
                self, _self_module(), norm_act, target_id,
                reason=reason, by_id=by_id, title=title, body=body, apply=apply,
            )
            if as_json:
                return json.dumps(payload, ensure_ascii=False, indent=2)
            return gov_mod.format_govern_state_change_text(payload)
        if subaction == "purge":
            payload = gov_mod.run_govern_purge(
                self, _self_module(), target_id,
                reason=reason, include_summary=include_summary, confirm_token=confirm_token,
            )
            if as_json:
                return json.dumps(payload, ensure_ascii=False, indent=2)
            return gov_mod.format_govern_purge_text(payload)
        raise ValueError(f"不支持的 govern 子命令：{subaction}")

    def expand(self, task_id, *, as_json=False):
        mod = _load_memory_recall()
        if mod is None:
            raise RuntimeError("任务召回模块 memory_recall.py 缺失。")
        payload = mod.expand_task(self, _self_module(), task_id)
        if as_json:
            return json.dumps(payload, ensure_ascii=False, indent=2)
        return mod.format_expand_text(_self_module(), payload)

    def _sync_index_best_effort(self):
        try:
            idx = _load_memory_index()
            if idx is not None:
                idx.sync_if_exists(self, _self_module())
        except Exception:
            return

    def check_pending_purge(self):
        if (self.runtime / "purge-journal.json").exists():
            raise OSError("永久清除尚未完成，已暂停写入记忆。运行 doctor 后重试原清除命令。")

    def archive(self, before):
        moved, skipped, archived_open = [], [], []
        if not self.memory.is_dir():
            return moved, skipped, archived_open
        target = self.memory / "archive"
        with append_lock(self.memory / ".append.lock"):
            self.check_pending_purge()
            all_logs = sorted(self.dated_logs(date.today()))
            all_open = self.open_items_with_ids(all_logs, apply_cutoff=False)
            moved_dates = set()
            for log_date, path in all_logs:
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
                moved_dates.add(log_date)
            if moved_dates:
                archived_open = [item for item in all_open if item[1] in moved_dates]
        if moved:
            self._sync_index_best_effort()
        return moved, skipped, archived_open

    def runtime_git_safe(self):
        """Check both prospective outputs and files already in the Git index."""
        if not os.environ.get("GIT_DIR") and not any(
            (base / ".git").exists() for base in (self.root, *self.root.parents)
        ):
            return True
        relative = self.runtime.relative_to(self.root).as_posix()
        files = git_output(self.root, "ls-files", "-z", "--cached", "--others",
                           "--exclude-standard", "--", relative)
        if not isinstance(files, bytes) or set(files.split(b"\0")) - {b"", f"{relative}/.gitignore".encode()}:
            return False
        names = [base + suffix for base in ("index.sqlite3", "index-" + "0"*32 + ".tmp")
                 for suffix in ("", "-journal", "-wal", "-shm")]
        names.extend([".index.lock", "0"*32 + ".md", "0"*64 + ".json", "purge-journal.json"])
        probes = [f"{relative}/{name}" for name in names]
        ignored = git_output(self.root, "check-ignore", "--no-index", "--", *probes)
        return isinstance(ignored, bytes) and set(ignored.splitlines()) == {p.encode() for p in probes}

    def git_status(self):
        relative = self.memory.relative_to(self.root).as_posix()
        # A trailing slash can match "memory/*" even when a negation would
        # expose the next journal. Probe each output kind before it exists.
        daily = f"{date.today()}.md"
        probes = [
            f"{relative}/{name}".encode("ascii")
            for name in ("", "MEMORY.md", daily, f"archive/{daily}", ".append.lock")
        ]
        try:
            import subprocess
            check = subprocess.run(
                ["git", "check-ignore", "--no-index", "-z", "--stdin"], cwd=self.root,
                input=b"\0".join(probes) + b"\0",
                capture_output=True, timeout=4, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            )
        except (OSError, subprocess.SubprocessError):
            return "Git：未检查（Git 不可用）"
        if check.returncode not in (0, 1):
            return "Git：未检查（不是 Git 仓库）"
        exposed = git_output(self.root, "ls-files", "-z", "--others", "--exclude-standard", "--", relative)
        if not isinstance(exposed, bytes):
            text = "Git：无法核实未跟踪的记忆文件，请检查忽略规则"
        elif set(probes).issubset(check.stdout.split(b"\0")) and not exposed:
            text = "Git：记忆目录已被忽略"
        else:
            risk = "存在可加入 Git 的记忆文件" if exposed else "请核对新日志的忽略规则"
            text = f"Git：记忆目录未被忽略，{risk}；仅在本机保留时请在根 .gitignore 手动加入 `{relative}/`"
        tracked = git_output(self.root, "ls-files", "-z", "--", relative)
        if not isinstance(tracked, bytes):
            text += "；无法核实已跟踪文件"
        elif (count := len(set(tracked.split(b"\0")) - {b""})):
            text += f"；已有 {count} 个记忆文件被 Git 跟踪（需由用户自行处理）"
        git_dirs = git_output(self.root, "rev-parse", "--git-dir", "--git-common-dir")
        if isinstance(git_dirs, bytes):
            lines = [os.fsdecode(part) for part in git_dirs.splitlines() if part]
            if len(lines) == 2:
                git_dir = (self.root / lines[0]).resolve()
                common_dir = (self.root / lines[1]).resolve()
                if git_dir != common_dir:
                    text += "（当前为独立 Git worktree，记忆保存在本工作树内）"
        if self.runtime.exists() and not self.runtime_git_safe():
            text += "；.hook-state 有文件可被 Git 收录或无法确认忽略状态，暂停写入索引，请检查跟踪和忽略规则"
        return text

    def status(self):
        lines = [
            f"Project Memory {plugin_version()}",
            f"脚本：{SCRIPT}",
            f"解释器：{sys.executable}",
            f"工作区：{self.workspace}",
            f"记忆目录：{self.memory}",
        ]
        if (self.base / "memory.disabled").exists():
            lines.append("状态：已暂停（存在 .workbuddy/memory.disabled）")
            return "\n".join(lines)
        if not self.available():
            lines.append("状态：不可用（工作区是磁盘根目录或用户主目录，或记忆目录是链接）")
            return "\n".join(lines)
        lines.append("状态：已启用")
        diagnostic = self.runtime / "last-error.txt"
        if same_resolved_path(diagnostic) and diagnostic.is_file():
            try:
                with diagnostic.open("rb") as source:
                    detail = source.read(256).decode("ascii", errors="replace").strip()
                if DIAGNOSTIC.fullmatch(detail):
                    lines.append(f"最近一次 Hook 异常（历史）：{detail}")
            except OSError:
                lines.append("最近一次 Hook 异常：诊断文件不可读")
        if summary := self.summary_file():
            try:
                size = len(summary_text(summary))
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
        archived = list(self.archive_files())
        lines.append(f"归档：{len(archived)} 篇")
        parsed = {}
        open_list = self.open_items(logs, today, parsed=parsed)
        receipt_log = next(
            (path.name for _, path in reversed(logs[-5:])
             if self._get_log_metadata(path, parsed)[2]),
            None,
        )
        lines.append(
            f"最近带回执的记录：{receipt_log}" if receipt_log
            else "最近带回执的记录：未发现（近 5 篇日志均无，可检查 Hook 是否已信任或启用）"
        )
        lines.append(f"未完成事项：{len(open_list)} 项")
        try:
            idx = _load_memory_index()
            if idx is not None:
                lines.append(idx.index_status(self, _self_module()))
        except Exception:
            lines.append("检索索引：状态检测失败（已回退直读）")
        lines.append(self.git_status())
        return "\n".join(lines)

    @staticmethod
    def _dir_is_safe(abs_dir, info=None):
        """Fast check that a direct child of an already-verified directory is not a link/junction."""
        if info is None:
            try:
                info = os.lstat(abs_dir)
            except OSError:
                return False
        if not stat.S_ISDIR(info.st_mode):
            return False
        if os.name == "nt":
            attrs = getattr(info, "st_file_attributes", None)
            if attrs is not None and REPARSE_POINT_FLAG and (attrs & REPARSE_POINT_FLAG) == 0:
                return True
            return same_resolved_path(Path(abs_dir))
        if not stat.S_ISLNK(info.st_mode):
            return True
        return same_resolved_path(Path(abs_dir))

    @staticmethod
    def _is_excluded_rel(relative):
        norm = relative.lower() if os.name == "nt" else relative
        return (
            norm == ".workbuddy/memory"
            or norm.startswith(".workbuddy/memory/")
            or norm == ".workbuddy/.hook-state"
            or norm.startswith(".workbuddy/.hook-state/")
        )

    def scanned_paths(self, deadline=None, entry_limit=None, *, timings=None):
        limit = WALK_ENTRY_LIMIT if entry_limit is None else entry_limit
        ignored = {".git", ".venv", "node_modules"} | CACHE_DIRS
        pending = [(str(self.root), "")]
        seen = 0
        listing_s = 0.0
        filter_s = 0.0
        dir_s = 0.0
        stat_s = 0.0
        while pending:
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError("Workspace directory walk exceeded time limit.")
            directory, rel_prefix = pending.pop()
            t_scan = time.perf_counter() if timings is not None else 0.0
            try:
                with os.scandir(directory) as scanner:
                    for entry in scanner:
                        if timings is not None:
                            now_t = time.perf_counter()
                            listing_s += now_t - t_scan
                        seen += 1
                        if seen > limit or (deadline is not None and (seen & 255) == 0 and time.monotonic() > deadline):
                            raise TimeoutError("Workspace directory walk exceeded limit.")
                        t_flt = time.perf_counter() if timings is not None else 0.0
                        name = entry.name
                        relative = f"{rel_prefix}/{name}" if rel_prefix else name
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            if timings is not None:
                                t_scan = time.perf_counter()
                                filter_s += t_scan - t_flt
                            continue
                        if is_dir:
                            skip = name in ignored or self._is_excluded_rel(relative)
                            if timings is not None:
                                now_t = time.perf_counter()
                                filter_s += now_t - t_flt
                            if skip:
                                if timings is not None:
                                    t_scan = time.perf_counter()
                                continue
                            t_dir = time.perf_counter() if timings is not None else 0.0
                            try:
                                dinfo = entry.stat(follow_symlinks=False)
                            except OSError:
                                dinfo = None
                            safe = self._dir_is_safe(entry.path, dinfo)
                            if timings is not None:
                                t_scan = time.perf_counter()
                                dir_s += t_scan - t_dir
                            if safe:
                                pending.append((entry.path, relative))
                            continue
                        skip_file = self._is_excluded_rel(relative)
                        if timings is not None:
                            now_t = time.perf_counter()
                            filter_s += now_t - t_flt
                        if skip_file:
                            if timings is not None:
                                t_scan = time.perf_counter()
                            continue
                        t_st = time.perf_counter() if timings is not None else 0.0
                        try:
                            if entry.is_file(follow_symlinks=False):
                                info = entry.stat(follow_symlinks=False)
                            else:
                                info = None
                        except OSError:
                            info = None
                        if timings is not None:
                            t_scan = time.perf_counter()
                            stat_s += t_scan - t_st
                        if info is not None and stat.S_ISREG(info.st_mode):
                            yield relative, entry.path, info
            except TimeoutError:
                raise
            except OSError:
                continue
        if timings is not None:
            timings["listing"] = listing_s * 1000.0
            timings["path_filter"] = filter_s * 1000.0
            timings["dir_check"] = dir_s * 1000.0
            timings["file_stat"] = stat_s * 1000.0

    def _scan_fingerprint(self, *, profile=False):
        self._last_scan_mode = None
        self._last_scan_algo = None
        stages = {
            "git_probe": 0.0,
            "listing": 0.0,
            "path_filter": 0.0,
            "dir_check": 0.0,
            "file_stat": 0.0,
            "sort_digest": 0.0,
        } if profile else None

        deadline = time.monotonic() + WALK_TIME_LIMIT
        remaining_git = min(GIT_TIMEOUT_LIMIT, deadline - time.monotonic())
        if remaining_git <= 0:
            return (None, stages) if profile else None

        t0 = time.perf_counter() if profile else 0.0
        listing = git_output(
            self.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ".",
            timeout=remaining_git,
        )
        if profile:
            stages["listing"] = (time.perf_counter() - t0) * 1000.0
        if listing is GIT_TIMEOUT:
            return (None, stages) if profile else None
        if time.monotonic() > deadline:
            return (None, stages) if profile else None

        rows = []
        if listing is not None:
            mode = "git"
            root_str = str(self.root)
            dir_cache = {"": root_str}
            dir_s = 0.0
            filter_s = 0.0
            stat_s = 0.0

            def check_dir(parent_rel):
                nonlocal dir_s
                if parent_rel in dir_cache:
                    return dir_cache[parent_rel]
                upper_rel, _, part = parent_rel.rpartition("/")
                if part in ("", ".", "..") or part in CACHE_DIRS or self._is_excluded_rel(parent_rel):
                    dir_cache[parent_rel] = None
                    return None
                upper_abs = check_dir(upper_rel)
                if upper_abs is None:
                    dir_cache[parent_rel] = None
                    return None
                abs_dir = os.path.join(upper_abs, part)
                t_d = time.perf_counter() if profile else 0.0
                safe = self._dir_is_safe(abs_dir)
                if profile:
                    dir_s += time.perf_counter() - t_d
                result = abs_dir if safe else None
                dir_cache[parent_rel] = result
                return result

            raw_names = set(listing.split(b"\0"))
            raw_names.discard(b"")
            by_dir = defaultdict(list)
            for idx, raw_name in enumerate(raw_names):
                if (idx & 255) == 0 and idx > 0 and time.monotonic() > deadline:
                    return (None, stages) if profile else None
                t_f = time.perf_counter() if profile else 0.0
                decoded = os.fsdecode(raw_name)
                relative = decoded.replace("\\", "/") if os.sep == "\\" and "\\" in decoded else decoded
                if self._is_excluded_rel(relative):
                    if profile:
                        filter_s += time.perf_counter() - t_f
                    continue
                parent_rel, sep, filename = relative.rpartition("/")
                if profile:
                    filter_s += time.perf_counter() - t_f
                if sep:
                    parent_abs = dir_cache.get(parent_rel, False)
                    if parent_abs is False:
                        parent_abs = check_dir(parent_rel)
                    if parent_abs is None:
                        continue
                else:
                    parent_abs = root_str
                by_dir[parent_abs].append((filename, relative))

            nt_casefold = os.name == "nt"
            scanned_dirs = 0
            for parent_abs, wanted_items in by_dir.items():
                scanned_dirs += 1
                if (scanned_dirs & 63) == 0 and time.monotonic() > deadline:
                    return (None, stages) if profile else None
                t_s = time.perf_counter() if profile else 0.0
                if len(wanted_items) == 1:
                    filename, relative = wanted_items[0]
                    try:
                        info = os.lstat(os.path.join(parent_abs, filename))
                        if stat.S_ISREG(info.st_mode):
                            rows.append((relative, info.st_size, info.st_mtime_ns))
                    except OSError:
                        pass
                    if profile:
                        stat_s += time.perf_counter() - t_s
                    continue
                if nt_casefold:
                    wanted_map = {fn.lower(): (fn, rel) for fn, rel in wanted_items}
                    if len(wanted_map) != len(wanted_items):
                        for item_idx, (filename, relative) in enumerate(wanted_items):
                            if (item_idx & 255) == 0 and item_idx > 0 and time.monotonic() > deadline:
                                return (None, stages) if profile else None
                            try:
                                info = os.lstat(os.path.join(parent_abs, filename))
                                if stat.S_ISREG(info.st_mode):
                                    rows.append((relative, info.st_size, info.st_mtime_ns))
                            except OSError:
                                pass
                        if profile:
                            stat_s += time.perf_counter() - t_s
                        continue
                else:
                    wanted_map = {fn: (fn, rel) for fn, rel in wanted_items}
                remaining = len(wanted_map)
                try:
                    with os.scandir(parent_abs) as scanner:
                        for entry_idx, entry in enumerate(scanner):
                            if (entry_idx & 255) == 0 and entry_idx > 0 and time.monotonic() > deadline:
                                return (None, stages) if profile else None
                            key = entry.name.lower() if nt_casefold else entry.name
                            matched = wanted_map.pop(key, None)
                            if matched is None:
                                continue
                            _, relative = matched
                            try:
                                info = entry.stat(follow_symlinks=False)
                                if stat.S_ISREG(info.st_mode):
                                    rows.append((relative, info.st_size, info.st_mtime_ns))
                            except OSError:
                                pass
                            remaining -= 1
                            if remaining == 0:
                                break
                except OSError:
                    pass
                # Fall back to OS lstat for any unmatched names (e.g. macOS NFC/NFD or NTFS case edge).
                if wanted_map:
                    for rem_idx, (filename, relative) in enumerate(wanted_map.values()):
                        if (rem_idx & 255) == 0 and rem_idx > 0 and time.monotonic() > deadline:
                            return (None, stages) if profile else None
                        try:
                            info = os.lstat(os.path.join(parent_abs, filename))
                            if stat.S_ISREG(info.st_mode):
                                rows.append((relative, info.st_size, info.st_mtime_ns))
                        except OSError:
                            pass
                if profile:
                    stat_s += time.perf_counter() - t_s

            if profile:
                stages["path_filter"] = filter_s * 1000.0
                stages["dir_check"] = dir_s * 1000.0
                stages["file_stat"] = stat_s * 1000.0
        else:
            mode = "walk"
            try:
                for relative, _, info in self.scanned_paths(deadline=deadline, timings=stages):
                    rows.append((relative, info.st_size, info.st_mtime_ns))
            except TimeoutError:
                return (None, stages) if profile else None

        if time.monotonic() > deadline:
            return (None, stages) if profile else None

        t_sd = time.perf_counter() if profile else 0.0
        rows.sort(key=lambda row: row[0])
        digest = sha256()
        for idx, (relative, size, mtime_ns) in enumerate(rows):
            if (idx & 1023) == 0 and idx > 0 and time.monotonic() > deadline:
                return (None, stages) if profile else None
            digest.update(f"{relative}\0{size}\0{mtime_ns}\n".encode("utf-8", "surrogatepass"))
        value = digest.hexdigest()
        if profile:
            stages["sort_digest"] = (time.perf_counter() - t_sd) * 1000.0

        self._last_scan_mode = mode
        self._last_scan_algo = SCAN_ALGO_FULL
        return (value, stages) if profile else value

    def fingerprint(self):
        return self._scan_fingerprint(profile=False)

    def fingerprint_profile(self):
        t_probe = time.perf_counter()
        _ = workspace_root(self.workspace)
        probe_ms = (time.perf_counter() - t_probe) * 1000.0
        value, stages = self._scan_fingerprint(profile=True)
        stages["git_probe"] = probe_ms
        return {
            "fingerprint": value,
            "scan_mode": self._last_scan_mode,
            "scan_algo": self._last_scan_algo,
            "stages": stages,
        }

    def existing_entry(self, receipt, today):
        import io

        # Scan bytes first. Only a candidate file needs Markdown parsing from
        # its beginning to determine whether the marker is inside a fence.
        token = receipt.encode("ascii")
        for log in self.journal_files(today):
            with log.open("rb") as source:
                tail = b""
                while chunk := source.read(65536):
                    block = tail + chunk
                    if token in block:
                        source.seek(0)
                        with io.TextIOWrapper(source, encoding="utf-8-sig", errors="replace") as text:
                            for line, kind in code_aware_lines(text):
                                if kind is None and (match := RECEIPT_COMMENT.fullmatch(line)) and match[1] == receipt:
                                    return log
                        break
                    tail = block[1 - len(token):]
        return None

    def append(self, markdown, receipt, title=None):
        lock = self.memory / ".append.lock"
        text = None
        if not lock.exists():
            # Validate before creating anything. Older logs may already contain the receipt.
            prepared_at = datetime.now()
            if receipt and self.memory.is_dir() and (recorded := self.existing_entry(receipt, prepared_at.date())):
                return recorded, False
            text = task_entry(markdown, title, prepared_at, include_task_ids=True)
            self.memory.mkdir(parents=True, exist_ok=True)
        with append_lock(lock):
            self.check_pending_purge()
            now = datetime.now()
            today = now.date()
            if receipt and (recorded := self.existing_entry(receipt, today)):
                return recorded, False
            log = self.memory / f"{today}.md"
            if not same_resolved_path(log):
                raise OSError("Daily log must be stored inside the workspace memory directory.")
            if text is None or prepared_at.date() != today:
                text = task_entry(markdown, title, now, include_task_ids=True)
            if log.exists():
                with log.open(encoding="utf-8-sig", errors="replace") as source:
                    try:
                        deque(code_aware_lines(source, require_closed=True), maxlen=0)
                    except ValueError as exc:
                        raise ValueError(f"{log.name} 已有日志围栏异常，暂停追加，请核对原文。{exc}") from exc
            marker = f"\n\n<!-- project-memory-turn:{receipt} -->\n" if receipt else ""
            with log.open("ab") as file:
                separator = "\n\n" if file.tell() else ""
                entry = f"{separator}{text}{marker}"
                file.write(entry.encode("utf-8"))
        self._sync_index_best_effort()
        return log, True

    def state_path(self, session_id):
        key = sha256(session_id.encode()).hexdigest()
        state = self.runtime / f"{key}.json"
        if same_resolved_path(state):
            return state
        return None

    def ensure_runtime(self):
        self.runtime.mkdir(parents=True, exist_ok=True)
        ignore = self.runtime / ".gitignore"
        if same_resolved_path(ignore) and not ignore.exists():
            try:
                with ignore.open("xb") as stream:
                    stream.write(b"*\n")
            except FileExistsError:
                pass  # Preserve a concurrently created user rule.

    def record_error(self, stage, reason):
        # Retain one local diagnostic. Never serialize event data, paths,
        # exception messages, or a traceback into a project file.
        detail = f"{datetime.now().isoformat(timespec='seconds')} {stage} {reason}"
        path = self.runtime / "last-error.txt"
        if not DIAGNOSTIC.fullmatch(detail) or not same_resolved_path(path):
            return
        try:
            self.ensure_runtime()
            atomic_write(path, (detail + "\n").encode("ascii"))
        except OSError:
            # Diagnostics are best effort, including on a read-only workspace.
            return

    @contextmanager
    def diagnose(self, event):
        try:
            yield
        except Exception as error:
            reason = type(error).__name__
            if isinstance(error, OSError) and error.errno is not None:
                reason += f" errno={error.errno}"
            self.record_error(event, reason)
            raise

    def start_turn(self, state, receipt, step=None, *, recoverable=False, first_invocation=True):
        self.ensure_runtime()
        # Reserve this turn before the slow scan. A replay must keep the first
        # snapshot, and a superseded scan must never recreate a finished turn.
        reservation = {"receipt": receipt, "before": None, "mode": None, "algo": None, "step": step}
        lock = self.runtime / ".turn.lock"
        with append_lock(lock):
            self.prune_state()
            current = self.read_state(state)
            if current is not None:
                if current["receipt"] == receipt:
                    return
                if recoverable and (not first_invocation or current.get("step") == step):
                    return
            self.save_turn(state, reservation, recoverable)
        before = self.fingerprint()
        if before is None:
            self.record_error("Baseline", "ScanLimit")
            return
        with append_lock(lock):
            if self.read_state(state) == reservation:
                baseline = dict(reservation, before=before, mode=self._last_scan_mode, algo=self._last_scan_algo)
                self.save_turn(state, baseline, recoverable)

    @staticmethod
    def save_turn(state, baseline, recoverable):
        data = json.dumps(baseline).encode("utf-8")
        if recoverable:
            # Never restore an older execution after a partial update.
            backup = state.with_suffix(".backup")
            backup.unlink(missing_ok=True)
        atomic_write(state, data)
        if recoverable:
            atomic_write(backup, data)

    def recover_turn(self, state):
        # Only Antigravity can have further invocations before Stop.
        backup = state.with_suffix(".backup")
        if not backup.is_file() or not same_resolved_path(backup):
            return None
        with append_lock(self.runtime / ".turn.lock"):
            current = self.read_state(state)
            if current is not None:
                return current
            previous = self.read_state(backup)
            if previous is not None:
                atomic_write(state, json.dumps(previous).encode("utf-8"))
            return previous

    def prune_state(self, max_age=timedelta(days=1)):
        cutoff = time.time() - max_age.total_seconds()
        for path in self.runtime.glob("*"):
            is_state = bool(re.fullmatch(r"[a-f0-9]{64}\.(?:json|backup)", path.name))
            is_draft = path.suffix.lower() == ".md"
            if not is_state and not is_draft:
                continue
            try:
                if (
                    same_resolved_path(path)
                    and not path.is_symlink()
                    and path.is_file()
                    and (original := path.stat()).st_mtime < cutoff
                ):
                    if is_state:
                        path.unlink(missing_ok=True)
                        continue
                    # An interrupted purge may still need an old claimed
                    # draft. Also recheck its identity after waiting.
                    with append_lock(self.runtime / ".draft.lock"):
                        self.check_pending_purge()
                        current = path.lstat()
                        if (same_resolved_path(path) and os.path.samestat(original, current)
                                and current.st_mtime < cutoff):
                            path.unlink(missing_ok=True)
            except OSError:
                continue

    @staticmethod
    def read_state(state):
        try:
            baseline = json.loads(state.read_bytes())
        except (OSError, ValueError):
            return None
        if not isinstance(baseline, dict) or "before" not in baseline:
            return None
        step = baseline.get("step")
        if step is not None and (type(step) is not int or step < 0):
            return None
        if not isinstance(baseline.get("pending", False), bool):
            return None
        receipt, before = baseline.get("receipt"), baseline.get("before")
        if not isinstance(receipt, str) or not RECEIPT_PATTERN.fullmatch(receipt):
            return None
        if before is not None and (not isinstance(before, str) or not re.fullmatch(r"[a-f0-9]{64}", before)):
            return None
        mode = baseline.get("mode")
        if mode is not None and mode not in ("git", "walk"):
            return None
        algo = baseline.get("algo")
        if algo is not None and (not isinstance(algo, str) or not SCAN_ALGO_PATTERN.fullmatch(algo)):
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
            self._last_scan_algo = None
            after = self.fingerprint()
            expected_mode = baseline.get("mode")
            current_mode = self._last_scan_mode
            mode_compatible = expected_mode is None or current_mode is None or expected_mode == current_mode
            expected_algo = baseline.get("algo")
            current_algo = self._last_scan_algo
            algo_compatible = expected_algo == current_algo
            if after is None:
                self.record_error("StopScan", "ScanLimit")
            elif not mode_compatible:
                self.record_error("StopScan", "ScanModeChanged")
            elif not algo_compatible:
                self.record_error("StopScan", "ScanAlgoChanged")
            needs_log = after is not None and mode_compatible and algo_compatible and before != after
            if needs_log and self.existing_entry(receipt, date.today()):
                # An active append may have completed during a slow scan.
                needs_log = False
        else:
            needs_log = False
        # Compare and publish under the same lock as start_turn, after scanning.
        with append_lock(self.runtime / ".turn.lock"):
            if self.read_state(state) != baseline:
                return None
            if needs_log and retain_on_continue:
                self.save_turn(state, {**baseline, "pending": True}, recoverable=True)
            else:
                if retain_on_continue:
                    state.with_suffix(".backup").unlink(missing_ok=True)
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
    with project.diagnose(name):
        if name == "SessionStart":
            return context(name, project.session_policy(session_id if valid_text(session_id) else None))
        state = project.state_path(session_id)
        if state is None:
            return {}
        receipt = sha256(f"{session_id}\0{turn_id}".encode()).hexdigest()[:32]
        if name == "UserPromptSubmit":
            project.start_turn(state, receipt)
            return {}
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
    if cwd == mount:
        return mount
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
    with project.diagnose(name):
        if name == "SessionStart":
            session = f"antigravity:{conversation}" if valid_text(conversation) else None
            return context(name, project.session_policy(session), antigravity=True)
        state = project.state_path(f"antigravity:{conversation}")
        if state is None:
            return {}
        baseline = project.read_state(state)
        # A replayed first invocation still needs the original step and pending flag.
        if baseline is None:
            baseline = project.recover_turn(state)
        if name == "PreInvocation":
            step = event.get("initialNumSteps")
            if baseline is not None and (
                event.get("invocationNum") != 0 or baseline.get("step") == step
            ):
                return {}
            from uuid import uuid4
            receipt = uuid4().hex
            project.start_turn(state, receipt, step, recoverable=True, first_invocation=event.get("invocationNum") == 0)
            return {}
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
    import argparse

    parser = argparse.ArgumentParser(
        prog="project_memory.py append",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""- 草稿以 `# 任务标题` 开头，每项独立任务另起一级标题并写明结果（时间由插件补充）；多项内容分点，按需用 `###` 小节或缩进列表，简单任务可一句正文。正文每行有效长度上限 300 字符，围栏代码块必须闭合。

  ```markdown
  # 修复空表导出超时
  - 在 `src/export.py` 处理空结果并保留列名；验证空表与普通报表正常。
  # 更新部署文档
  - 补充回滚命令和检查步骤。
  ```

- 仅对跨会话未完成事项单起一行写 `- 待办：说明`（禁止记录“等待用户确认/审批/提供……”等单轮交互等待）。销项或取消写 `- 已完成：<ID>` / `- 已取消：<ID>`，复制 `read` 或 `todos` 显示的完整 ID（通常 6 位，冲突时自动延长），可附简注，也可用精确原文。
- 用户要求记住/更正稳定约定，或主要子系统架构、部署边界、外部契约与持久文档入口确立或变更时，创建或原地更新 `.workbuddy/memory/MEMORY.md` 并在当日日志简记；控制在 3000 字符内，不摘抄 `AGENTS.md`/`README.md` 等既有文档，只维护相对路径与查阅用途。
- 项目记忆仅留本地，不主动暂存、提交、推送或擅改 `.gitignore`；遵守用户的记忆意愿，不记录凭据、个人信息和原始对话。""",
        description="Start each task with # Title and a nonempty body, or use --title for one task.",
    )
    parser.add_argument(
        "--session",
        help="内联正文和 --stdin 仅限当轮立即写入，按执行时的会话状态取回执。跨轮重试请使用 draft 返回的固定命令。"
             "与 --file 同用时，文件名须与回执一致。",
    )
    parser.add_argument("markdown", nargs="?")
    parser.add_argument("receipt", nargs="?")
    parser.add_argument("--title")
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--file", type=Path, help="Read the Markdown entry from a UTF-8 file.")
    parser.add_argument("--stdin", action="store_true", help="Read the Markdown entry from standard input.")

    known_options, positionals = split_known_options(
        parser, argv, valued=("--title", "--workspace", "--file", "--session"), flags=("--stdin",),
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
    "       project_memory.py todos [--workspace path]\n"
    "       project_memory.py draft [--session hash] [receipt] [--workspace path]\n"
    '       project_memory.py append "Markdown" [receipt] [--title task] [--workspace path]\n'
    "       project_memory.py append --file entry.md [receipt] [--title task] [--workspace path]\n"
    "       project_memory.py append --stdin [receipt] [--title task] [--workspace path]\n"
    "       project_memory.py search keyword... [--since YYYY-MM-DD] [--no-index] [--workspace path]\n"
    '       project_memory.py recall "question" [--file path] [--limit N] [--since YYYY-MM-DD] [--include-history] [--json] [--no-index] [--workspace path]\n'
    '       project_memory.py explain "question" [--file path] [--limit N] [--since YYYY-MM-DD] [--include-history] [--json] [--no-index] [--workspace path]\n'
    "       project_memory.py expand TASK_ID [--json] [--workspace path]\n"
    "       project_memory.py govern suggest [--json] [--workspace path]\n"
    "       project_memory.py govern supersede TASK_ID --reason TEXT [--by TASK_ID | --body TEXT] [--title TITLE] [--apply] [--json] [--workspace path]\n"
    "       project_memory.py govern suppress TASK_ID --reason TEXT [--apply] [--json] [--workspace path]\n"
    "       project_memory.py govern restore TASK_ID --reason TEXT [--apply] [--json] [--workspace path]\n"
    "       project_memory.py govern purge TASK_ID --reason TEXT [--include-summary] [--confirm TOKEN] [--json] [--workspace path]\n"
    "       project_memory.py doctor [--json] [--workspace path]\n"
    "       project_memory.py stats [--json] [--workspace path]\n"
    "       project_memory.py reindex [--workspace path]\n"
    "       project_memory.py archive [--before YYYY-MM-DD] [--workspace path]\n"
    "       project_memory.py status [--workspace path]"
)


def parse_args(action, argv):
    import argparse

    if action == "append":
        return parse_append_args(argv)
    if action not in (
        "read", "draft", "todos", "search", "recall", "explain", "expand",
        "govern", "doctor", "stats", "reindex", "archive", "status",
    ):
        raise SystemExit(USAGE)
    parser = argparse.ArgumentParser(prog=f"project_memory.py {action}")
    parser.add_argument("--workspace", type=Path)
    if action == "draft":
        parser.add_argument("--session", help="Session hash from SessionStart.")
        parser.add_argument("receipt", nargs="?", help="Explicit Stop receipt.")
    if action == "search":
        parser.add_argument("--since", type=date.fromisoformat, help="Only include logs on or after this day.")
        parser.add_argument("--no-index", action="store_true", help="Bypass the SQLite index and scan Markdown directly.")
        parser.add_argument("terms", nargs="+")
        known_options, positionals = split_known_options(
            parser, argv, valued=("--workspace", "--since"), flags=("--no-index",),
        )
        return parser.parse_args([*known_options, "--", *positionals])
    if action in ("recall", "explain"):
        parser.add_argument("--file", dest="files", action="append", help="Filter or prioritize a relative workspace file.")
        parser.add_argument("--limit", type=int, default=5, help="Maximum number of recalled tasks (default: 5).")
        parser.add_argument("--since", type=date.fromisoformat, help="Only include logs on or after this day.")
        parser.add_argument("--include-history", action="store_true", help="Include superseded and invalidated history.")
        parser.add_argument("--json", dest="as_json", action="store_true", help="Output structured JSON.")
        parser.add_argument("--no-index", action="store_true", help="Bypass the SQLite index and scan Markdown directly.")
        parser.add_argument("query", nargs="+")
        known_options, positionals = split_known_options(
            parser, argv,
            valued=("--workspace", "--file", "--limit", "--since"),
            flags=("--include-history", "--json", "--no-index"),
        )
        args = parser.parse_args([*known_options, "--", *positionals])
        if args.limit < 1:
            parser.error("--limit must be a positive integer.")
        if not " ".join(args.query).strip():
            parser.error("query cannot be empty.")
        return args
    if action == "expand":
        parser.add_argument("--json", dest="as_json", action="store_true", help="Output structured JSON.")
        parser.add_argument("task_id", help="Full TASK_ID returned by recall.")
    if action in ("doctor", "stats"):
        parser.add_argument("--json", dest="as_json", action="store_true", help="Output structured JSON.")
    if action == "govern":
        parser.add_argument(
            "subaction",
            choices=("suggest", "supersede", "correct", "suppress", "restore", "purge"),
            help="Governance action.",
        )
        parser.add_argument("target_id", nargs="?", help="Exact full TASK_ID.")
        parser.add_argument("--reason", help="Reason / basis for governance event.")
        parser.add_argument("--by", dest="by_id", help="Existing replacement TASK_ID for supersede.")
        parser.add_argument("--title", help="New task title when supersede creates a replacement entry.")
        parser.add_argument("--body", help="New task body when supersede creates a replacement entry.")
        parser.add_argument("--apply", action="store_true", help="Execute state change (preview by default).")
        parser.add_argument("--include-summary", action="store_true", help="Also remove target lines in MEMORY.md during purge.")
        parser.add_argument("--confirm", dest="confirm_token", help="Confirmation token from purge preview.")
        parser.add_argument("--json", dest="as_json", action="store_true", help="Output structured JSON.")
        known_options, positionals = split_known_options(
            parser, argv,
            valued=("--workspace", "--reason", "--by", "--title", "--body", "--confirm"),
            flags=("--apply", "--include-summary", "--json"),
        )
        args = parser.parse_args([*known_options, "--", *positionals])
        if args.subaction != "suggest" and not args.target_id:
            parser.error(f"govern {args.subaction} requires an exact TASK_ID.")
        return args
    if action == "archive":
        parser.add_argument("--before", type=date.fromisoformat, help="Archive logs dated before this day.")
    return parser.parse_args(argv)


def turn_receipt(project, session, receipt):
    if session is not None and not re.fullmatch(r"[0-9a-f]{64}", session):
        raise SystemExit("Invalid session key.")
    if receipt is not None:
        if not RECEIPT_PATTERN.fullmatch(receipt):
            raise SystemExit("Invalid turn receipt.")
        return receipt
    if session is None:
        return None
    state = project.runtime / f"{session}.json"
    baseline = project.read_state(state) if same_resolved_path(state) else None
    if not baseline:
        raise SystemExit("No valid turn for this session. Check the SessionStart command or use the Stop receipt.")
    return baseline["receipt"]


def prepare_draft(project, args):
    from uuid import uuid4

    # Resolve once, before writing any text. Retries never look up a newer turn.
    receipt = turn_receipt(project, args.session, args.receipt) or uuid4().hex
    draft = project.runtime / f"{receipt}.md"
    if not same_resolved_path(draft):
        raise SystemExit("Unsafe draft path.")
    project.ensure_runtime()
    if not project.runtime_git_safe():
        raise SystemExit(".hook-state 未确认受 Git 忽略保护，请核对跟踪和忽略规则后再准备草稿。")
    print(memory_command("append", "--file", str(draft), receipt, workspace=project.workspace))


def clean_draft(draft, original, content):
    from uuid import uuid4

    # Move the name out of circulation before the final check. A concurrent
    # replacement must never be unlinked as if it were the file we read.
    claimed = draft.with_name(f"saved-{uuid4().hex}.md")
    try:
        if not os.path.samestat(original, draft.lstat()) or draft.read_bytes() != content:
            print("草稿已变化，保留当前文件。", file=sys.stderr)
            return
        draft.rename(claimed)
    except FileNotFoundError:
        return
    try:
        if os.path.samestat(original, claimed.lstat()) and claimed.read_bytes() == content:
            claimed.unlink()
            return
    finally:
        if claimed.exists() or claimed.is_symlink():
            print(f"草稿在清理期间变化，请核对保留的文件：{claimed}", file=sys.stderr)


def run_append(project, args):
    # Serialize reading and consuming runtime drafts with permanent purge.
    # Lock order across both paths is draft -> append -> index.
    if args.file is not None and project.runtime.is_dir() and same_resolved_path(project.runtime):
        try:
            with append_lock(project.runtime / ".draft.lock"):
                return _run_append(project, args)
        except OSError as error:
            raise SystemExit(str(error)) from error
    return _run_append(project, args)


def _run_append(project, args):
    args.receipt = turn_receipt(project, args.session, args.receipt)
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
        # A caller may supply the ordinary spelling of a long runtime path.
        # Keep receipt binding and cleanup checks in the same namespace.
        if project.root != project.workspace and candidate.is_relative_to(project.workspace):
            candidate = project.root / candidate.relative_to(project.workspace)
        try:
            draft = candidate.resolve(strict=True)
            if not draft.is_file():
                raise OSError("not a regular file")
            if args.session is not None and draft != project.runtime / f"{args.receipt}.md":
                raise ValueError("Session drafts must be prepared with the draft command.")
            if (
                draft.parent == project.runtime
                and RECEIPT_PATTERN.fullmatch(draft.stem)
                and args.receipt and draft.stem != args.receipt
            ):
                raise ValueError("Draft name does not match the turn receipt.")
            with draft.open("rb") as source:
                original = os.fstat(source.fileno())
                content = source.read()
            markdown = content.decode("utf-8-sig")
        except (OSError, RuntimeError, ValueError) as error:
            raise SystemExit(f"Cannot read the entry file: {error}") from error
    try:
        log, written = project.append(markdown, args.receipt, args.title)
        if draft and not written:
            print("回执已记录，本次未追加，已保留草稿，请核对内容。", file=sys.stderr)
        # Keep the original draft on validation errors so it can be corrected and retried.
        if (
            written and draft
            and Path(os.path.normpath(candidate)) == draft
            and not candidate.is_symlink()
            and draft.parent == project.runtime
            and same_resolved_path(project.runtime)
            and same_resolved_path(draft)
            and draft.suffix.lower() == ".md"
        ):
            try:
                clean_draft(draft, original, content)
            except OSError as error:
                print(f"日志已写入，清理草稿失败：{error}", file=sys.stderr)
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from error
    print(log.relative_to(project.root).as_posix())


def run_archive(project, before):
    today = date.today()
    before = before or today - ARCHIVE_AFTER
    if before > today:
        raise SystemExit("--before cannot be later than today.")
    try:
        moved, skipped, archived_open = project.archive(before)
    except OSError as error:
        raise SystemExit(str(error)) from error
    print(f"已归档：{'、'.join(moved)}" if moved else f"没有需要归档的日期日志（早于 {before}）。")
    if archived_open:
        print(f"警告：以下归档日志包含未完成待办（共 {len(archived_open)} 项，归档未中止）：")
        for item_id, log_date, title, text in archived_open:
            prefix = f"{log_date} {clip(title, 40)}：" if title else f"{log_date}："
            print(f"- [{item_id}] {prefix}{clip(text, 160)}")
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
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args(action, sys.argv[2:])
    try:
        cwd = Path.cwd().resolve()
        workspace = args.workspace.resolve() if args.workspace else workspace_root(cwd)
    except (OSError, RuntimeError) as error:
        raise SystemExit(str(error)) from error
    if not cwd.is_relative_to(workspace):
        raise SystemExit("Run the memory command from the selected workspace.")
    project = ProjectMemory(workspace)
    if action == "status":
        print(project.status())
        return
    if action == "doctor":
        try:
            print(project.doctor(as_json=args.as_json))
        except (OSError, RuntimeError, ValueError) as error:
            raise SystemExit(str(error)) from error
        return
    if not project.available():
        raise SystemExit("Project memory is unavailable for this workspace.")
    if action == "draft":
        try:
            prepare_draft(project, args)
        except OSError as error:
            raise SystemExit(f"Cannot prepare draft: {error}") from error
    elif action == "read":
        print(project.read_memory())
    elif action == "todos":
        print(project.todos())
    elif action == "search":
        print(project.search(args.terms, args.since, use_index=False if args.no_index else None))
    elif action == "recall":
        try:
            print(project.recall(
                " ".join(args.query),
                files=args.files,
                limit=args.limit,
                since=args.since,
                use_index=False if args.no_index else None,
                as_json=args.as_json,
                include_history=args.include_history,
            ))
        except (OSError, RuntimeError, ValueError) as error:
            raise SystemExit(str(error)) from error
    elif action == "explain":
        try:
            print(project.explain(
                " ".join(args.query),
                files=args.files,
                limit=args.limit,
                since=args.since,
                use_index=False if args.no_index else None,
                as_json=args.as_json,
                include_history=args.include_history,
            ))
        except (OSError, RuntimeError, ValueError) as error:
            raise SystemExit(str(error)) from error
    elif action == "expand":
        try:
            print(project.expand(args.task_id, as_json=args.as_json))
        except (OSError, RuntimeError, ValueError, LookupError) as error:
            raise SystemExit(str(error)) from error
    elif action == "stats":
        try:
            print(project.stats(as_json=args.as_json))
        except (OSError, RuntimeError, ValueError) as error:
            raise SystemExit(str(error)) from error
    elif action == "govern":
        try:
            print(project.govern(
                args.subaction,
                target_id=args.target_id,
                reason=args.reason,
                by_id=args.by_id,
                title=args.title,
                body=args.body,
                apply=args.apply,
                include_summary=args.include_summary,
                confirm_token=args.confirm_token,
                as_json=args.as_json,
            ))
        except (OSError, RuntimeError, ValueError, LookupError) as error:
            raise SystemExit(str(error)) from error
    elif action == "reindex":
        try:
            info = project.reindex()
        except (OSError, RuntimeError) as error:
            raise SystemExit(f"重建检索索引失败：{error}") from error
        print(f"检索索引已重建：{info['files']} 篇文件，{info['sections']} 条任务（第 {info['generation']} 代）。")
    elif action == "archive":
        run_archive(project, args.before)
    else:
        run_append(project, args)


if __name__ == "__main__":
    main()
