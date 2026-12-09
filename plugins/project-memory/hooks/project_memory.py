import json
import os
import re
import shlex
import stat
import subprocess
import sys
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path


SCRIPT = Path(__file__).resolve()
SUMMARY_LIMIT = 3000
DAILY_CONTEXT_LIMIT = 1500
RECEIPT_PATTERN = re.compile(r"[a-f0-9]{32}")
RECEIPT_COMMENT = re.compile(r"(?m)^<!-- codex-turn:[a-f0-9]{32} -->\s*$")
LEGACY_SCRIPT = ".workbuddy/project-memory.py"


def git_output(cwd, *args):
    try:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, timeout=4, check=True,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        ).stdout
    except (FileNotFoundError, subprocess.SubprocessError):
        return None


def workspace_root(cwd):
    cwd = Path(cwd).resolve()
    top = git_output(cwd, "rev-parse", "--show-toplevel")
    if top:
        root = Path(os.fsdecode(top.rstrip(b"\r\n"))).resolve()
        if cwd.is_relative_to(root):
            return root
    return cwd


def context(event, text):
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def append_command(receipt=None):
    args = [sys.executable, str(SCRIPT), "append", "摘要"]
    if receipt:
        args.append(receipt)
    if os.name == "nt":
        return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
    return shlex.join(args)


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

    def expired_log_exists(self, today):
        cutoff = today - timedelta(days=30)
        for path in self.memory.glob("????-??-??.md"):
            try:
                log_date = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if log_date < cutoff and path.is_file() and path.resolve() == path:
                return True
        return False

    def session_context(self):
        today = date.today()
        policy = SCRIPT.with_name("memory-policy.md").read_text(encoding="utf-8")
        parts = [
            f"项目记忆目录：{self.memory}。工作区日期：{today}。\n\n"
            f"{policy.strip()}\n\n"
            f"从当前工作区调用追加命令 {append_command()}。如本轮有独立回执，采用本轮给出的命令。"
        ]
        if self.expired_log_exists(today):
            parts.append("有超过 30 天的工作日志。完成实质性工作时可按项目记忆规则提炼和归档。")
        for name in ("MEMORY.md", f"{today - timedelta(days=1)}.md", f"{today}.md"):
            path = self.memory / name
            if not path.is_file() or path.resolve() != path:
                continue
            raw = path.read_text(encoding="utf-8-sig")
            text = RECEIPT_COMMENT.sub("", raw).strip()
            if name == "MEMORY.md":
                text = text[:SUMMARY_LIMIT]
            elif len(text) > DAILY_CONTEXT_LIMIT:
                text = "[当日日志尾部]\n" + text[-DAILY_CONTEXT_LIMIT:]
            if text:
                parts.append(f"### {name}\n{text}")
        return context("SessionStart", "\n\n".join(parts))

    def workspace_paths(self):
        if (self.root / ".git").exists():
            listing = git_output(self.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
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
        marker = f"\n<!-- codex-turn:{receipt} -->".encode("ascii")
        for day in (today, today - timedelta(days=1)):
            log = self.memory / f"{day}.md"
            if log.is_file() and log.resolve() == log and marker in log.read_bytes():
                return log
        return None

    def append(self, summary, receipt):
        now = datetime.now()
        if receipt and (recorded := self.existing_entry(receipt, now.date())):
            return recorded
        log = self.memory / f"{now.date()}.md"
        if log.resolve() != log:
            raise OSError("Daily log must be stored inside the workspace memory directory.")
        self.memory.mkdir(parents=True, exist_ok=True)
        marker = f"\n<!-- codex-turn:{receipt} -->\n" if receipt else ""
        with log.open("ab") as file:
            separator = "\n\n" if file.tell() else ""
            entry = f"{separator}## {now:%H:%M}\n\n{summary}\n{marker}"
            file.write(entry.encode("utf-8"))
        return log

    def turn_hook(self, event):
        name = event["hook_event_name"]
        session_id, turn_id = event.get("session_id"), event.get("turn_id")
        if not session_id or not turn_id or self.runtime.resolve() != self.runtime:
            return {}
        key = sha256(session_id.encode()).hexdigest()
        receipt = sha256(f"{session_id}\0{turn_id}".encode()).hexdigest()[:32]
        state = self.runtime / f"{key}.json"
        if state.resolve() != state:
            return {}
        if name == "UserPromptSubmit":
            self.runtime.mkdir(parents=True, exist_ok=True)
            ignore = self.runtime / ".gitignore"
            if ignore.resolve() == ignore and not ignore.exists():
                ignore.write_text("*\n", encoding="ascii")
            state.write_text(json.dumps({"receipt": receipt, "before": self.fingerprint()}), encoding="utf-8")
            return context(name, f"本轮有实质性成果时，在交付前从当前工作区运行 {append_command(receipt)}。")

        try:
            baseline = json.loads(state.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if baseline["receipt"] != receipt:
            return {}
        state.unlink(missing_ok=True)
        if event.get("stop_hook_active") or self.existing_entry(receipt, date.today()):
            return {}
        if baseline["before"] == self.fingerprint():
            return {}
        return {
            "decision": "block",
            "reason": (
                "工作区文件发生变化，本轮缺少项目日志回执。请核实是否有你在本轮完成的实质性成果，"
                "并遵守用户对记忆的指示。确需补记时，"
                f"从当前工作区运行 {append_command(receipt)} 追加一次简短摘要，然后交付。"
                "如果变化来自其他会话、只属于临时产物或已有本轮记录，直接完成答复。"
            ),
        }


def handle_hook(event):
    project = ProjectMemory(workspace_root(event["cwd"]))
    if not project.available() or project.uses_legacy_hooks():
        return {}
    name = event["hook_event_name"]
    if name == "SessionStart":
        return project.session_context()
    if name in ("UserPromptSubmit", "Stop"):
        return project.turn_hook(event)
    return {}


def main():
    if len(sys.argv) == 1:
        try:
            output = handle_hook(json.load(sys.stdin))
        except PermissionError:
            # A read-only workspace can still continue the turn.
            output = {}
        print(json.dumps(output))
        return

    if sys.argv[1] != "append" or len(sys.argv) not in (3, 4) or not sys.argv[2].strip():
        raise SystemExit('Usage: project_memory.py [append "summary" [receipt]]')
    receipt = sys.argv[3] if len(sys.argv) == 4 else None
    if receipt is not None and not RECEIPT_PATTERN.fullmatch(receipt):
        raise SystemExit("Invalid Codex turn receipt.")
    project = ProjectMemory(workspace_root(Path.cwd()))
    if not project.available():
        raise SystemExit("Project memory is unavailable for this workspace.")
    log = project.append(sys.argv[2].strip(), receipt)
    print(log.relative_to(project.root).as_posix())


if __name__ == "__main__":
    main()
