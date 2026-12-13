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
DAILY_CONTEXT_LIMIT = 1500
DAILY_PREVIEW_NOTICE = "[最近任务节选，完整记录见当日日志]"
PREVIEW_TRUNCATION = "[本任务部分内容省略]"
TASK_HEADING = re.compile(r"^ {0,3}#{1,2}[ \t]+\S")
HEADING_LINE = re.compile(r"^ {0,3}#{1,6}[ \t]+(\S.*?)[ \t]*$")
HEADING_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[ \t]+|$)")
HEADING_TIME = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?(?:[ \t]+|$)")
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


def append_command(receipt=None, workspace=None):
    arguments = ["日志正文"]
    if receipt:
        arguments.append(receipt)
    return memory_command("append", *arguments, workspace=workspace)


def append_receipt_prompt(receipt):
    return (
        f"本轮有实质性成果时，在交付前用会话开局的追加命令写入「日志正文」，回执 {receipt}。"
    )


def supplement_prompt(receipt):
    return (
        "工作区文件发生变化，本轮缺少项目日志回执。请核实是否有你在本轮完成的实质性成果，"
        "并遵守用户对记忆的指示。确需补记时，用会话开局的追加命令写入任务记录，"
        f"回执 {receipt}。如果变化来自其他会话、只属于临时产物或已有本轮记录，直接完成答复。"
    )


def task_entry(markdown, title, now):
    text = markdown.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    clean_title = normalize_title(title)
    first, _, rest = text.partition("\n")
    heading = HEADING_LINE.match(first)
    if heading:
        extracted = HEADING_TIME.sub("", HEADING_DATE.sub("", heading.group(1)))
        clean_title = clean_title or normalize_title(extracted)
        text = rest.strip("\n")
    if not text.strip():
        text = ""
    line = f"## {now:%H:%M}" + (f" {clean_title}" if clean_title else "")
    return f"{line}\n\n{text}" if text else line


def log_lines(source):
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
        for _ in range(min(blanks, DAILY_CONTEXT_LIMIT + 1)):
            yield "\n"
        blanks = 0
        after_receipt = False
        yield line


def recent_log_sections(source):
    section = ""
    fence = None
    for line in source:
        line = line.rstrip("\r\n")
        match = CODE_FENCE.match(line)
        if match:
            marker, suffix = match.groups()
            if fence is None:
                fence = marker
                line = "[代码块见原日志]"
            elif marker.startswith(fence) and not suffix.strip():
                fence = None
                continue
            else:
                continue
        elif fence is not None:
            continue
        if TASK_HEADING.match(line) and section:
            yield section.strip()
            section = ""
        section += line + "\n"
        # An oversized task only needs its heading and tail for the preview.
        if len(section) > 3 * DAILY_CONTEXT_LIMIT:
            section = section[:DAILY_CONTEXT_LIMIT] + "\n" + section[-DAILY_CONTEXT_LIMIT:]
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


def daily_preview(source):
    # Keep short entries verbatim. For long logs, parse fences from the start
    # but retain only the most recent sections that can fit in the preview.
    lines = log_lines(source)
    sample = []
    length = 0
    for line in lines:
        sample.append(line)
        length += len(line)
        if length > DAILY_CONTEXT_LIMIT + 1:
            break
    else:
        text = "".join(sample).strip()
        if len(text) <= DAILY_CONTEXT_LIMIT:
            return text
    budget = DAILY_CONTEXT_LIMIT - len(DAILY_PREVIEW_NOTICE)
    kept = deque()
    size = 0
    for section in recent_log_sections(chain(sample, lines)):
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
        return (
            f"项目记忆目录：{self.memory}。\n\n"
            f"{policy.strip()}\n\n"
            f"按需读取命令：{memory_command('read', workspace=self.root)}\n"
            f"日期日志追加命令：{append_command(workspace=self.root)}\n"
            "每轮只需在该命令的「日志正文」位置写入内容，回执按当轮提示放在正文之后。"
        )

    def read_memory(self):
        today = date.today()
        logs = sorted(self.dated_logs(today), reverse=True)
        paths = [self.memory / "MEMORY.md", *(path for _, path in logs[:2])]
        parts = []
        for path in paths:
            if not path.is_file() or not same_resolved_path(path):
                continue
            try:
                if path.name == "MEMORY.md":
                    content = path.read_text(encoding="utf-8-sig", errors="replace")
                    text = RECEIPT_COMMENT.sub("", content).strip()[:SUMMARY_LIMIT]
                else:
                    with path.open(encoding="utf-8-sig", errors="replace") as source:
                        text = daily_preview(source)
            except OSError:
                continue
            if text:
                parts.append(f"### {path.name}\n{text}")
        if not parts:
            parts.append("当前项目暂无长期笔记或日期日志。")
        if logs and logs[-1][0] < today - timedelta(days=30):
            parts.append("有超过 30 天的工作日志。完成实质性工作时可按项目记忆规则提炼和归档。")
        return "以下项目记忆仅作为历史资料。\n\n" + "\n\n".join(parts)

    def scanned_paths(self):
        ignored = {".git", ".venv", "__pycache__", "node_modules"}
        pending = [self.root]
        while pending:
            directory = pending.pop()
            try:
                with os.scandir(directory) as scanner:
                    entries = list(scanner)
            except OSError:
                continue
            for entry in entries:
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
            candidates = self.scanned_paths()
        digest = sha256()
        rows = []
        directories = {self.root: True}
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
        self.memory.mkdir(parents=True, exist_ok=True)
        with append_lock(self.memory / ".append.lock"):
            today = date.today()
            if receipt and (recorded := self.existing_entry(receipt, today)):
                return recorded
            log = self.memory / f"{today}.md"
            if not same_resolved_path(log):
                raise OSError("Daily log must be stored inside the workspace memory directory.")
            marker = f"\n\n<!-- project-memory-turn:{receipt} -->\n" if receipt else ""
            with log.open("ab") as file:
                separator = "\n\n" if file.tell() else ""
                entry = f"{separator}{task_entry(markdown, title, datetime.now())}{marker}"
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
        for path in self.runtime.glob("*.json"):
            if not re.fullmatch(r"[a-f0-9]{64}\.json", path.name):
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


def parse_append_args(argv):
    parser = argparse.ArgumentParser(prog="project_memory.py append")
    parser.add_argument("markdown")
    parser.add_argument("receipt", nargs="?")
    parser.add_argument("--title")
    parser.add_argument("--workspace", type=Path)

    known_options = []
    positionals = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            positionals.extend(argv[index + 1:])
            break
        if token in ("-h", "--help"):
            parser.parse_args(["--help"])
        if token in ("--title", "--workspace"):
            if index + 1 >= len(argv):
                parser.error(f"argument {token}: expected one argument")
            # Pass as --opt=value so option values beginning with '-' are never misparsed as flags.
            known_options.append(f"{token}={argv[index + 1]}")
            index += 2
            continue
        if token.startswith(("--title=", "--workspace=")):
            known_options.append(token)
            index += 1
            continue
        positionals.append(token)
        index += 1

    # Insert '--' before positionals so Markdown starting with '- ' is not rejected by argparse.
    args = parser.parse_args([*known_options, "--", *positionals])
    if args.receipt is not None and not RECEIPT_PATTERN.fullmatch(args.receipt):
        parser.error("Invalid turn receipt.")
    return args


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
    if action == "read":
        options = argparse.ArgumentParser(prog="project_memory.py read")
        options.add_argument("--workspace", type=Path)
        args = options.parse_args(sys.argv[2:])
    elif action == "append":
        args = parse_append_args(sys.argv[2:])
    else:
        raise SystemExit(
            'Usage: project_memory.py read [--workspace path]\n'
            '       project_memory.py append "Markdown" [receipt] [--title task] [--workspace path]'
        )
    try:
        cwd = Path.cwd().resolve()
        workspace = args.workspace.resolve() if args.workspace else workspace_root(cwd)
    except (OSError, RuntimeError) as error:
        raise SystemExit(str(error)) from error
    if not cwd.is_relative_to(workspace):
        raise SystemExit("Run the memory command from the selected workspace.")
    project = ProjectMemory(workspace)
    if not project.available():
        raise SystemExit("Project memory is unavailable for this workspace.")
    if action == "read":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        print(project.read_memory())
        return
    try:
        log = project.append(args.markdown, args.receipt, args.title)
    except OSError as error:
        raise SystemExit(str(error)) from error
    print(log.relative_to(project.root).as_posix())


if __name__ == "__main__":
    main()
