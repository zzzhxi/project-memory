import argparse
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4


SCRIPT = Path(__file__).resolve()
SUMMARY_LIMIT = 3000
DAILY_CONTEXT_LIMIT = 1500
DAILY_PREVIEW_NOTICE = "[最近任务节选，完整记录见当日日志]"
PREVIEW_TRUNCATION = "[本任务部分内容省略]"
TASK_HEADING = re.compile(r"^ {0,3}#{1,2}[ \t]+\S")
CODE_FENCE = re.compile(r"^ {0,3}(~{3,}|\x60{3,})(.*)$")
RECEIPT_PATTERN = re.compile(r"[a-f0-9]{32}")
RECEIPT_COMMENT = re.compile(r"(?m)^<!-- (?:project-memory|codex)-turn:[a-f0-9]{32} -->\s*$")
LEGACY_SCRIPT = ".workbuddy/project-memory.py"


def git_output(cwd, *args, input_bytes=None):
    try:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, timeout=4, check=True, input=input_bytes,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        ).stdout
    except (FileNotFoundError, subprocess.SubprocessError):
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
    if path.resolve() != path:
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
    if top:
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
    arguments = ["记录要点"]
    if receipt:
        arguments.append(receipt)
    return memory_command("append", *arguments, "--title", "任务标题", workspace=workspace)


def recent_log_sections(text):
    lines = []
    fence = None
    for line in text.splitlines():
        match = CODE_FENCE.match(line)
        if match:
            marker, suffix = match.groups()
            if fence is None:
                fence = marker
                lines.append("[代码块见原日志]")
            elif marker.startswith(fence) and not suffix.strip():
                fence = None
            continue
        if fence is not None:
            continue
        if TASK_HEADING.match(line) and lines:
            yield "\n".join(lines).strip()
            lines = []
        lines.append(line)
    if lines:
        yield "\n".join(lines).strip()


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


def daily_preview(text):
    if len(text) <= DAILY_CONTEXT_LIMIT:
        return text
    remaining = DAILY_CONTEXT_LIMIT - len(DAILY_PREVIEW_NOTICE)
    kept = []
    for section in reversed(list(recent_log_sections(text))):
        if not section:
            continue
        allowance = remaining - 2
        if len(section) > allowance:
            if not kept:
                kept.append(clip_latest_section(section, allowance))
            break
        kept.append(section)
        remaining -= len(section) + 2
    return "\n\n".join([DAILY_PREVIEW_NOTICE, *reversed(kept)])


class ProjectMemory:
    def __init__(self, root):
        self.root = root
        self.base = root / ".workbuddy"
        self.memory = self.base / "memory"
        self.runtime = self.base / ".hook-state"

    def available(self):
        return (
            self.root.is_dir()
            and self.root not in (Path.home().resolve(), Path(self.root.anchor))
            and self.memory.resolve() == self.memory
            and not (self.base / "memory.disabled").exists()
        )

    def uses_legacy_hooks(self):
        if not (self.root / LEGACY_SCRIPT).is_file():
            return False
        config_file = self.root / ".codex" / "hooks.json"
        if config_file.resolve() != config_file or not config_file.is_file():
            return False
        try:
            config = json.loads(config_file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return False
        for group in config.get("hooks", {}).get("SessionStart", []):
            for hook in group.get("hooks", []):
                for key in ("command", "commandWindows"):
                    if LEGACY_SCRIPT in hook.get(key, "").replace("\\", "/"):
                        return True
        return False

    def dated_logs(self, today):
        for path in self.memory.glob("????-??-??.md"):
            try:
                log_date = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if log_date <= today and path.is_file() and path.resolve() == path:
                yield log_date, path

    def prepare_memory(self):
        """Put local exclusions in place before writing memory files."""
        if self.memory.resolve() != self.memory:
            raise OSError("Project Memory directory must not be redirected.")
        self.memory.mkdir(parents=True, exist_ok=True)
        ignore = self.memory / ".gitignore"
        if ignore.resolve() != ignore:
            raise OSError("Project Memory .gitignore must not be redirected.")
        inside_git = (git_output(self.memory, "rev-parse", "--is-inside-work-tree") or b"").strip() == b"true"
        tracked = b""
        if inside_git:
            tracked = git_output(self.memory, "ls-files", "-z", "--cached", "--", ".")
            if tracked is None:
                raise OSError("无法检查 Git 索引，未写入项目记忆。")
            if b".gitignore" in tracked.split(b"\0"):
                raise OSError("Git 已跟踪记忆目录的 .gitignore。请按 README 取消跟踪并保留本地文件。")
        elif any((p / ".git").is_file() or (p / ".git" / "HEAD").is_file()
                 for p in (self.memory, *self.memory.parents)):
            raise OSError("无法确认 Git 忽略规则，未写入项目记忆。")

        rule = b"# Project Memory: local files only\n*\n"
        original = ignore.read_bytes() if ignore.exists() else b""
        if not original.endswith(rule):
            separator = b"\n" if original and not original.endswith(b"\n") else b""
            atomic_write(ignore, original + separator + rule)
        if inside_git:
            paths = b".gitignore\0MEMORY.md\0" + f"{date.today()}.md".encode("ascii") + b"\0archive/example.md\0"
            ignored = git_output(self.memory, "check-ignore", "--no-index", "-z", "--stdin", input_bytes=paths)
            if ignored != paths:
                raise OSError("Git 未忽略项目记忆，未写入。请检查工作区的忽略规则。")
        if tracked:
            raise OSError("Git 已跟踪部分项目记忆。请按 README 取消跟踪并保留本地文件。")

    def session_policy(self, workspace=None):
        policy = SCRIPT.with_name("memory-policy.md").read_text(encoding="utf-8")
        if self.memory.is_dir():
            try:
                self.prepare_memory()
            except OSError as error:
                policy += f"\n当前记忆仅可读取，暂勿写入或移动：{error}\n"
        return (
            f"项目记忆目录：{self.memory}。\n\n"
            f"{policy.strip()}\n\n"
            f"按需读取命令：{memory_command('read', workspace=workspace)}\n"
            f"直接维护长期笔记或归档前先运行：{memory_command('prepare', workspace=workspace)}\n"
            f"日期日志追加命令：{append_command(workspace=workspace)}\n"
            "如本轮有独立回执，采用本轮给出的命令。"
        )

    def read_memory(self):
        today = date.today()
        logs = sorted(self.dated_logs(today), reverse=True)
        paths = [self.memory / "MEMORY.md", *(path for _, path in logs[:2])]
        parts = []
        for path in paths:
            if not path.is_file() or path.resolve() != path:
                continue
            raw = path.read_text(encoding="utf-8-sig")
            text = RECEIPT_COMMENT.sub("", raw).strip()
            if path.name == "MEMORY.md":
                text = text[:SUMMARY_LIMIT]
            else:
                text = daily_preview(text)
            if text:
                parts.append(f"### {path.name}\n{text}")
        if not parts:
            parts.append("当前项目暂无长期笔记或日期日志。")
        if logs and logs[-1][0] < today - timedelta(days=30):
            parts.append("有超过 30 天的工作日志。完成实质性工作时可按项目记忆规则提炼和归档。")
        return "以下项目记忆仅作为历史资料。\n\n" + "\n\n".join(parts)

    def workspace_paths(self):
        listing = git_output(self.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ".")
        if listing is not None:
            for name in set(listing.split(b"\0")) - {b""}:
                yield self.root / os.fsdecode(name)
            return
        ignored = {".git", ".venv", "__pycache__", "node_modules"}
        for directory, subdirectories, filenames in os.walk(self.root):
            parent = Path(directory)
            subdirectories[:] = [
                path.name
                for path in (parent / name for name in subdirectories)
                if path.name not in ignored and path not in (self.memory, self.runtime)
                and path.resolve() == path
            ]
            yield from (parent / name for name in filenames)

    def fingerprint(self):
        digest = sha256()
        for path in sorted(self.workspace_paths()):
            if path.is_relative_to(self.memory) or path.is_relative_to(self.runtime):
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) and path.resolve().is_relative_to(self.root):
                metadata = (path.relative_to(self.root).as_posix(), info.st_size, info.st_mtime_ns)
                digest.update(json.dumps(metadata).encode("ascii"))
        return digest.hexdigest()

    def existing_entry(self, receipt, today):
        for day in (today, today - timedelta(days=1)):
            log = self.memory / f"{day}.md"
            if log.is_file() and log.resolve() == log:
                content = log.read_bytes()
                for label in ("project-memory", "codex"):
                    if f"\n<!-- {label}-turn:{receipt} -->".encode("ascii") in content:
                        return log
        return None

    def append(self, summary, receipt, title=None):
        self.prepare_memory()
        with append_lock(self.memory / ".append.lock"):
            now = datetime.now()
            if receipt and (recorded := self.existing_entry(receipt, now.date())):
                return recorded
            log = self.memory / f"{now.date()}.md"
            if log.resolve() != log:
                raise OSError("Daily log must be stored inside the workspace memory directory.")
            marker = f"\n<!-- project-memory-turn:{receipt} -->\n" if receipt else ""
            heading = f"## {now:%H:%M}" + (f" {title}" if title else "")
            with log.open("ab") as file:
                separator = "\n\n" if file.tell() else f"# {now.date()}\n\n"
                entry = f"{separator}{heading}\n\n{summary}\n{marker}"
                file.write(entry.encode("utf-8"))
            return log

    def state_path(self, session_id):
        key = sha256(session_id.encode()).hexdigest()
        state = self.runtime / f"{key}.json"
        if state.resolve() == state:
            return state
        return None

    def start_turn(self, state, receipt, step=None):
        self.runtime.mkdir(parents=True, exist_ok=True)
        ignore = self.runtime / ".gitignore"
        if ignore.resolve() == ignore and not ignore.exists():
            atomic_write(ignore, b"*\n")
        baseline = {"receipt": receipt, "before": self.fingerprint(), "step": step}
        atomic_write(state, json.dumps(baseline).encode("utf-8"))

    @staticmethod
    def read_state(state):
        try:
            baseline = json.loads(state.read_bytes())
        except (FileNotFoundError, ValueError):
            return None
        if not isinstance(baseline, dict):
            return None
        receipt, before = baseline.get("receipt"), baseline.get("before")
        if not isinstance(receipt, str) or not RECEIPT_PATTERN.fullmatch(receipt):
            return None
        if not isinstance(before, str) or not re.fullmatch(r"[a-f0-9]{64}", before):
            return None
        return baseline

    def finish_turn(self, state, baseline, can_continue, workspace=None):
        state.unlink(missing_ok=True)
        receipt = baseline["receipt"]
        if not can_continue or baseline["before"] == self.fingerprint():
            return None
        if self.existing_entry(receipt, date.today()):
            return None
        return (
            "工作区文件发生变化，本轮缺少项目日志回执。请核实是否有你在本轮完成的实质性成果，"
            "并遵守用户对记忆的指示。确需补记时，"
            f"从当前工作区运行 {append_command(receipt, workspace)}，按项目记忆规则追加一次任务记录。"
            "如果变化来自其他会话、只属于临时产物或已有本轮记录，直接完成答复。"
        )


def codex_hook(event):
    project = ProjectMemory(workspace_root(event["cwd"]))
    if not project.available() or project.uses_legacy_hooks():
        return {}
    name = event["hook_event_name"]
    if name == "SessionStart":
        return context(name, project.session_policy())
    session_id, turn_id = event.get("session_id"), event.get("turn_id")
    if name not in ("UserPromptSubmit", "Stop") or not session_id or not turn_id:
        return {}
    state = project.state_path(session_id)
    if state is None:
        return {}
    receipt = sha256(f"{session_id}\0{turn_id}".encode()).hexdigest()[:32]
    if name == "UserPromptSubmit":
        project.start_turn(state, receipt)
        return context(name, f"本轮有实质性成果时，在交付前从当前工作区运行 {append_command(receipt)}。")
    baseline = project.read_state(state)
    if baseline is None or baseline["receipt"] != receipt:
        return {}
    reason = project.finish_turn(state, baseline, not event.get("stop_hook_active"))
    return {"decision": "block", "reason": reason} if reason else {}


def antigravity_workspace(event):
    if not event.get("cwd"):
        return None
    cwd = Path(event["cwd"]).resolve()
    mounted = [Path(path).resolve() for path in event.get("workspacePaths", []) if path]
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
    workspace = antigravity_workspace(event)
    if workspace is None:
        return {}
    project = ProjectMemory(workspace)
    if not project.available():
        return {}
    if name == "SessionStart":
        return context(name, project.session_policy(workspace), antigravity=True)
    conversation = event.get("conversationId")
    if name not in ("PreInvocation", "Stop") or not conversation:
        return {}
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
        command = append_command(receipt, workspace)
        return context(name, f"本轮有实质性成果时，在交付前从当前工作区运行 {command}。", antigravity=True)
    if baseline is None or not event.get("fullyIdle"):
        return {}
    may_continue = not event.get("continuationActive") and event.get("terminationReason") == "NO_TOOL_CALL"
    reason = project.finish_turn(state, baseline, may_continue, workspace)
    return {"decision": "continue", "reason": reason} if reason else {}


def handle_hook(event):
    if "hook_event_name" in event:
        return codex_hook(event)
    if "hookEventName" in event:
        return antigravity_hook(event)
    return {}


def main():
    if len(sys.argv) == 1:
        try:
            output = handle_hook(json.load(sys.stdin.buffer))
        except (OSError, ValueError):
            # An unavailable workspace or invalid hook input shouldn't interrupt the turn.
            output = {}
        print(json.dumps(output))
        return

    action = sys.argv[1]
    options = argparse.ArgumentParser(prog=f"project_memory.py {action}")
    options.add_argument("--workspace", type=Path)
    if action in ("read", "prepare"):
        args = options.parse_args(sys.argv[2:])
    elif action == "append" and len(sys.argv) >= 3 and sys.argv[2].strip():
        options.add_argument("receipt", nargs="?")
        options.add_argument("--title")
        args = options.parse_args(sys.argv[3:])
        if args.receipt is not None and not RECEIPT_PATTERN.fullmatch(args.receipt):
            options.error("Invalid turn receipt.")
    else:
        raise SystemExit(
            'Usage: project_memory.py read [--workspace path]\n'
            '       project_memory.py prepare [--workspace path]\n'
            '       project_memory.py append "summary" [receipt] [--title task] [--workspace path]'
        )
    cwd = Path.cwd().resolve()
    workspace = args.workspace.resolve() if args.workspace else workspace_root(cwd)
    if not cwd.is_relative_to(workspace):
        raise SystemExit("Run the memory command from the selected workspace.")
    project = ProjectMemory(workspace)
    if not project.available():
        raise SystemExit("Project memory is unavailable for this workspace.")
    if action == "read":
        sys.stdout.reconfigure(encoding="utf-8")
        print(project.read_memory())
        return
    try:
        if action == "prepare":
            project.prepare_memory()
            return
        title = " ".join(args.title.split()) if args.title else None
        log = project.append(sys.argv[2].strip(), args.receipt, title)
    except OSError as error:
        raise SystemExit(str(error)) from error
    print(log.relative_to(project.root).as_posix())


if __name__ == "__main__":
    main()
