import base64
import importlib.util
import json
import os
import shutil
import re
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "plugins" / "project-memory"
SCRIPT = PACKAGE / "hooks" / "project_memory.py"
RECEIPT = re.compile(r"\b[a-f0-9]{32}\b")
SPEC = importlib.util.spec_from_file_location("project_memory", SCRIPT)
hooks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hooks)


class ProjectMemoryHooks(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="project memory test ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "workspace"
        self.child = self.workspace / "child"
        self.child.mkdir(parents=True)
        self.memory = self.workspace / ".workbuddy" / "memory"
        self.log = self.memory / f"{date.today()}.md"

    def invoke(self, payload, command=None, cwd=None):
        process = subprocess.run(
            command or [sys.executable, str(SCRIPT)],
            cwd=cwd or self.workspace,
            shell=isinstance(command, str),
            input=json.dumps(payload),
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        return json.loads(process.stdout)

    def antigravity(self, event, command=None, **extra):
        return self.invoke({
            "hookEventName": event,
            "cwd": str(self.child),
            "workspacePaths": [str(self.workspace)],
            "conversationId": "conversation",
            **extra,
        }, command)

    def codex(self, event, **extra):
        return self.invoke({
            "hook_event_name": event,
            "cwd": str(self.workspace),
            "session_id": "session",
            "turn_id": "turn",
            **extra,
        })

    def append(self, note, receipt=None, workspace=None, cwd=None, title=None):
        args = [sys.executable, str(SCRIPT), "append", note]
        if receipt:
            args.append(receipt)
        if title is not None:
            args.extend(("--title", title))
        if workspace:
            args.extend(("--workspace", str(workspace)))
        return subprocess.run(args, cwd=cwd or self.workspace, capture_output=True, check=True)

    def read(self, workspace=None, cwd=None):
        args = [sys.executable, str(SCRIPT), "read"]
        if workspace:
            args.extend(("--workspace", str(workspace)))
        process = subprocess.run(
            args, cwd=cwd or self.workspace, capture_output=True, encoding="utf-8", check=True,
        )
        return process.stdout.removesuffix("\n")

    def git(self, *args, cwd=None):
        if shutil.which("git") is None:
            self.skipTest("Git is not installed")
        return subprocess.run(
            ["git", *args], cwd=cwd or self.workspace, capture_output=True, check=True,
        ).stdout

    def test_utf8_payload_is_independent_of_pipe_locale(self):
        cwd = self.workspace / "中文目录"
        cwd.mkdir()
        for event in (
            {"hook_event_name": "SessionStart"},
            {"hookEventName": "SessionStart", "workspacePaths": [str(cwd)]},
        ):
            payload = json.dumps({**event, "cwd": str(cwd)}, ensure_ascii=False).encode("utf-8")
            proc = subprocess.run(
                [sys.executable, str(SCRIPT)], input=payload, capture_output=True, check=True,
                env={**os.environ, "PYTHONIOENCODING": "cp936"},
            )
            self.assertIn("中文目录", json.dumps(json.loads(proc.stdout), ensure_ascii=False))

    def test_invalid_events_fail_open_without_creating_state(self):
        codex = {"hook_event_name": "UserPromptSubmit", "cwd": str(self.workspace),
                 "session_id": "s", "turn_id": "t"}
        ag = {"hookEventName": "PreInvocation", "cwd": str(self.child),
              "workspacePaths": [str(self.workspace)], "conversationId": "c"}
        for payload in (
            None, 1, ["hook_event_name"], "hookEventName", {}, {"hook_event_name": "SessionStart"},
            dict(codex, hook_event_name=None), dict(codex, cwd=None), dict(codex, cwd=""),
            dict(codex, cwd=8), dict(codex, session_id=1), dict(codex, turn_id=[1]),
            dict(ag, cwd=None), dict(ag, cwd=5), dict(ag, workspacePaths=None),
            dict(ag, workspacePaths=1), dict(ag, workspacePaths=str(self.workspace)),
            dict(ag, workspacePaths=[{"invalid": 1}]), dict(ag, conversationId=["c"]),
            dict(ag, invocationNum=False), dict(ag, initialNumSteps="1"),
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.invoke(payload), {})
        self.assertFalse((self.workspace / ".workbuddy").exists())

    def test_memory_disabled_skips_both_hosts_and_manual_commands(self):
        self.memory.parent.mkdir()
        (self.memory.parent / "memory.disabled").touch()
        for event in ("SessionStart", "UserPromptSubmit", "Stop"):
            self.assertEqual(self.codex(event), {})
        for event in ("SessionStart", "PreInvocation", "Stop"):
            self.assertEqual(self.antigravity(event, fullyIdle=True, terminationReason="NO_TOOL_CALL"), {})
        with self.assertRaises(subprocess.CalledProcessError):
            self.append("disabled", title="暂停写入")
        with self.assertRaises(subprocess.CalledProcessError):
            self.read()
        self.assertFalse(self.memory.exists())
        self.assertFalse((self.memory.parent / ".hook-state").exists())

    def test_partial_state_fails_open_and_next_execution_recovers(self):
        self.codex("UserPromptSubmit")
        runtime = self.workspace / ".workbuddy" / ".hook-state"
        state, = runtime.glob("*.json")
        state.write_bytes(b'{"receipt":')
        self.assertEqual(self.codex("Stop"), {})
        self.codex("UserPromptSubmit")
        self.assertIsInstance(json.loads(state.read_bytes()), dict)

        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=1)
        ag_state, = (p for p in runtime.glob("*.json") if p != state)
        ag_state.write_bytes(b'{"receipt":')
        self.assertEqual(self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=2), {})
        self.assertEqual(json.loads(ag_state.read_bytes())["step"], 2)

    def test_parallel_append_deduplicates_one_receipt_without_losing_other_notes(self):
        receipt = "a" * 32
        receipts = [receipt] * 8 + [f"{i:032x}" for i in range(8)]
        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(lambda token: self.append("note " + token, token, title="并发记录"), receipts))
        text = self.log.read_text(encoding="utf-8")
        self.assertCountEqual(re.findall(r"(?m)^note ([a-f0-9]{32})$", text), set(receipts))
        self.assertEqual(text.count(f"project-memory-turn:{receipt}"), 1)
        self.assertEqual(text.count("project-memory-turn:"), 9)

    def test_historical_receipts_survive_archive_and_keep_retry_drafts(self):
        project = hooks.ProjectMemory(self.workspace)
        today = date.today()
        self.memory.mkdir(parents=True)
        old = self.memory / f"{today - timedelta(days=65)}.md"
        receipt = "a" * 32
        old.write_text(f"## Earlier\nbody\n<!-- codex-turn:{receipt} -->\n", encoding="utf-8-sig")
        self.assertEqual(project.append("# Retry\nbody", receipt), (old, False))
        yesterday = self.memory / f"{today - timedelta(days=1)}.md"
        other = "b" * 32
        yesterday.write_bytes(f"<!-- project-memory-turn:{other} -->\r\n".encode())
        project.archive(today)
        for token, path in ((receipt, old), (other, yesterday)):
            self.assertEqual(project.append("# Retry\nbody", token), (self.memory / "archive" / path.name, False))
        project.ensure_runtime()
        draft = project.runtime / f"{receipt}.md"
        draft.write_bytes(b"# Retry\nkeep me")
        result = subprocess.run([sys.executable, str(SCRIPT), "append", "--file", str(draft), receipt],
                                cwd=self.workspace, capture_output=True, encoding="utf-8", check=True)
        self.assertIn(f"archive/{old.name}", result.stdout)
        self.assertIn("已保留草稿", result.stderr)
        self.assertTrue(draft.exists())
        self.assertFalse(self.log.exists())

    def test_receipt_examples_are_not_metadata(self):
        project = hooks.ProjectMemory(self.workspace)
        token = "3" * 32
        marker = f"<!-- project-memory-turn:{token} -->"
        example = f"# Example\n~~~md\n{marker}\n~~~\n{marker} trailing text"
        project.append(example, None)
        self.assertIsNone(project.existing_entry(token, date.today()))
        self.assertIn("最近带回执的记录：未发现", project.status())
        self.assertIn(marker + "\n~~~", project.read_memory())
        self.assertIn(marker, project.search([token]))
        self.assertEqual(project.append("# Actual\nwritten", token), (self.log, True))
        self.assertEqual(project.append("# Retry\nskip", token), (self.log, False))
        self.assertEqual(project.read_memory().count(token), 2)

    def test_receipt_crosses_scan_boundary_after_fenced_legacy_example(self):
        self.memory.mkdir(parents=True)
        project = hooks.ProjectMemory(self.workspace)
        token = "f" * 32
        marker = f"<!-- codex-turn:{token} -->"
        example = f"~~~\n{marker}\n~~~\n"
        (self.memory / "MEMORY.md").write_text(example, encoding="ascii")
        self.assertIn(marker, project.read_memory())
        prefix = (example + "## History\n").encode().ljust(65536 - 20, b"x") + b"\n"
        self.log.write_bytes(prefix + marker.encode())
        self.assertEqual(project.existing_entry(token, date.today()), self.log)
        self.assertEqual(project.append("# Retry\nskip", token), (self.log, False))

    def test_git_status_does_not_extrapolate_from_one_ignored_file(self):
        self.git("init", "-q")
        project = hooks.ProjectMemory(self.workspace)
        ignore = self.workspace / ".gitignore"
        ignore.write_text(".workbuddy/memory/MEMORY.md\n", encoding="ascii")
        self.assertNotIn("记忆目录已被忽略", project.git_status())
        ignore.write_text(".workbuddy/memory/*\n!.workbuddy/memory/*.md\n", encoding="ascii")
        self.assertIn("记忆目录未被忽略", project.git_status())
        ignore.write_text(".workbuddy/memory/MEMORY.md\n", encoding="ascii")
        project.append("# Task\nnote", None)
        self.assertIn(self.log.name.encode(), self.git("ls-files", "--others", "--exclude-standard"))
        self.assertIn("记忆目录未被忽略", project.git_status())
        self.git("add", "--", str(self.log))
        ignore.write_text(".workbuddy/memory/\n", encoding="ascii")
        status = project.git_status()
        self.assertIn("已有 1 个记忆文件被 Git 跟踪", status)
        self.assertIn("记忆目录已被忽略", status)

    def test_codex_replayed_submit_preserves_first_fingerprint(self):
        self.codex("UserPromptSubmit")
        project = hooks.ProjectMemory(self.workspace)
        state = project.state_path("session")
        first = project.read_state(state)
        (self.workspace / "result.txt").touch()
        self.codex("UserPromptSubmit")
        self.assertEqual(project.read_state(state), first)
        self.assertIn(first["receipt"], self.codex("Stop")["reason"])
        self.assertEqual(self.codex("Stop"), {})

    def test_slow_start_cannot_overwrite_newer_start_or_resurrect_after_stop(self):
        for recoverable in (False, True):
            for finish in (False, True):
                with self.subTest(recoverable=recoverable, finish=finish):
                    project = hooks.ProjectMemory(self.workspace)
                    state = project.state_path(f"overlap-{recoverable}-{finish}")
                    newer = hooks.ProjectMemory(self.workspace)

                    def overlapping_scan():
                        newer.start_turn(state, "b" * 32, step=2, recoverable=recoverable)
                        if finish:
                            newer.finish_turn(state, newer.read_state(state), False, retain_on_continue=recoverable)
                        return "1" * 64

                    with patch.object(project, "fingerprint", side_effect=overlapping_scan):
                        project.start_turn(state, "a" * 32, step=1, recoverable=recoverable)
                    if finish:
                        self.assertFalse(state.exists())
                        self.assertFalse(state.with_suffix(".backup").exists())
                    else:
                        self.assertEqual(newer.read_state(state)["receipt"], "b" * 32)
                        if recoverable:
                            self.assertEqual(state.read_bytes(), state.with_suffix(".backup").read_bytes())

    def test_hook_diagnostic_is_local_bounded_and_contains_no_event_data(self):
        project = hooks.ProjectMemory(self.workspace)
        project.ensure_runtime()
        diagnostic = project.runtime / "last-error.txt"
        # A directory where a lock file is expected forces a real OS error on both hosts.
        (project.runtime / ".turn.lock").mkdir()
        self.assertEqual(self.codex("UserPromptSubmit", prompt="private", session_id="private"), {})
        first = diagnostic.read_text(encoding="ascii")
        self.assertRegex(first, r"^\S+ UserPromptSubmit \w+Error errno=\d+\n$")
        self.assertNotIn("private", first)
        self.assertEqual(self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=1), {})
        second = diagnostic.read_text(encoding="ascii")
        self.assertRegex(second, r"^\S+ PreInvocation \w+Error errno=\d+\n$")
        self.assertNotIn("UserPromptSubmit", second)
        self.assertIn(second.strip(), project.status())
        self.assertFalse(self.memory.exists())
        self.assertNotIn(second.strip(), project.session_policy())
        # macOS temporary paths legitimately start with /private/var/...
        marker = "invalid-diagnostic-8eaa22"
        malformed = marker + "\nunexpected diagnostic payload"
        diagnostic.write_text(malformed, encoding="ascii")
        with patch.object(project, "workspace", self.workspace / "private" / "var"):
            status = project.status()
        self.assertIn("private", status)
        for line in malformed.splitlines():
            self.assertNotIn(line, status)
        self.assertNotIn("最近一次 Hook 异常（历史）", status)
        with patch.object(hooks, "atomic_write", side_effect=PermissionError(marker)):
            project.record_error("Baseline", "ScanLimit")
        self.assertEqual(diagnostic.read_text(encoding="ascii"), malformed)

    def test_long_windows_state_path_handles_both_hosts_and_draft(self):
        root = self.workspace / ("x" * max(10, 206 - len(str(self.workspace))))
        root.mkdir()
        project = hooks.ProjectMemory(root)
        for session, start, stop in (
            ("s", dict(hook_event_name="UserPromptSubmit", session_id="s", turn_id="t"),
             dict(hook_event_name="Stop", session_id="s", turn_id="t")),
            ("antigravity:c", dict(hookEventName="PreInvocation", conversationId="c", invocationNum=0,
                                  initialNumSteps=1),
             dict(hookEventName="Stop", conversationId="c", terminationReason="NO_TOOL_CALL", fullyIdle=True)),
        ):
            fields = dict(cwd=str(root), workspacePaths=[str(root)])
            state = project.state_path(session)
            self.assertGreaterEqual(len(str(state)), 260)
            self.invoke({**start, **fields}, cwd=root)
            baseline = project.read_state(state)
            self.assertIsNotNone(baseline)
            self.assertEqual(hooks.turn_receipt(project, state.stem, None), baseline["receipt"])
            command = subprocess.check_output(
                [sys.executable, str(SCRIPT), "draft", "--session", state.stem, "--workspace", str(root)],
                cwd=root, encoding="utf-8",
            ).strip()
            draft = project.runtime / (baseline["receipt"] + ".md")
            draft.write_bytes(b"# Long path\nbody")
            ordinary = root / ".workbuddy" / ".hook-state" / draft.name
            with self.assertRaisesRegex(SystemExit, "does not match"):
                hooks.run_append(project, hooks.parse_append_args(["--file", str(ordinary), "e" * 32]))
            self.assertTrue(draft.exists())
            if session.startswith("antigravity"):
                state.unlink()
                self.assertEqual(project.recover_turn(state), baseline)
            (root / "source.txt").write_text(session, encoding="utf-8")
            self.assertIn(baseline["receipt"], self.invoke({**stop, **fields}, cwd=root)["reason"])
            self.run_session_command(command, cwd=root)
            self.assertFalse(draft.exists())
            self.assertIsNotNone(project.existing_entry(baseline["receipt"], date.today()))
            self.assertEqual(self.invoke({**stop, **fields}, cwd=root), {})
            self.assertFalse(state.exists())
            self.assertFalse(state.with_suffix(".backup").exists())

    def test_nested_mount_does_not_notice_git_ignored_files_or_sibling_changes(self):
        self.git("init", "-q")
        (self.workspace / ".gitignore").write_text("generated/\n", encoding="ascii")
        generated = self.child / "generated"
        generated.mkdir()
        (generated / "file.txt").write_text("untracked artifact", encoding="ascii")
        fields = {"workspacePaths": [str(self.child)]}
        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=1, **fields)
        (generated / "file.txt").write_text("changed artifact", encoding="ascii")
        (self.workspace / "outside.txt").write_text("changed sibling", encoding="ascii")
        self.assertEqual(self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL", **fields), {})
        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=2, **fields)
        (self.child / "source.txt").write_text("new source", encoding="ascii")
        self.assertEqual(
            self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL", **fields)["decision"],
            "continue",
        )
        self.assert_nested_continuation_cleans_state(fields)

    def assert_nested_continuation_cleans_state(self, fields):
        state = hooks.ProjectMemory(self.child).state_path("antigravity:conversation")
        self.assertTrue(state.exists())
        self.assertTrue(state.with_suffix(".backup").exists())
        self.assertEqual(self.antigravity("Stop", fullyIdle=True, continuationActive=True,
                                        terminationReason="NO_TOOL_CALL", **fields), {})
        self.assertFalse(state.exists())
        self.assertFalse(state.with_suffix(".backup").exists())

    def test_memory_changes_do_not_count_as_workspace_changes(self):
        self.codex("UserPromptSubmit")
        self.append("note", title="仅更新记忆")
        self.assertEqual(self.codex("Stop"), {})

    def test_explicit_workspace_wins_over_nested_directory(self):
        self.git("init", "-q")
        nested = subprocess.run(
            [sys.executable, str(SCRIPT), "read", "--workspace", str(self.workspace)],
            cwd=self.child, capture_output=True, encoding="utf-8", check=True,
        )
        self.assertIn("暂无长期笔记或日期日志", nested.stdout)
        self.assertFalse((self.child / ".workbuddy").exists())

    def test_fingerprint_detects_nested_change_without_git(self):
        (self.child / "src").mkdir()
        target = self.child / "src" / "a.js"
        target.write_text("a", encoding="utf-8")
        fields = {"workspacePaths": [str(self.child)]}
        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=1, **fields)
        target.write_text("changed", encoding="utf-8")
        stop = self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL", **fields)
        self.assertEqual(stop["decision"], "continue")
        self.assertNotIn("project_memory.py", stop["reason"])
        self.assertRegex(stop["reason"], r"[a-f0-9]{32}")
        self.assert_nested_continuation_cleans_state(fields)

    def link_directory(self, link, outside):
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            if os.name != "nt" or subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                capture_output=True,
            ).returncode:
                self.skipTest("Creating directory links requires extra privileges")

    def test_linked_directory_outside_workspace_is_ignored(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("secret", encoding="ascii")
        self.link_directory(self.workspace / "linked", outside)
        fields = {"workspacePaths": [str(self.workspace)]}
        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=1, **fields)
        (outside / "secret.txt").write_text("changed", encoding="ascii")
        self.assertEqual(self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL", **fields), {})

    def test_git_indexed_directory_replaced_by_link_is_ignored(self):
        self.git("init", "-q")
        nested = self.child / "nested"
        nested.mkdir()
        (nested / "tracked.txt").write_bytes(b"original")
        self.git("add", "--", "child")
        outside = self.root / "outside"
        self.child.rename(outside)
        self.link_directory(self.child, outside)
        self.assertIn(b"child/nested/tracked.txt", self.git("ls-files"))
        self.codex("UserPromptSubmit")
        (outside / "nested" / "tracked.txt").write_bytes(b"changed outside")
        self.assertEqual(self.codex("Stop"), {})
        self.codex("UserPromptSubmit")
        (self.workspace / "local.txt").touch()
        self.assertEqual(self.codex("Stop")["decision"], "block")

    def test_stale_hook_state_is_pruned_on_next_turn(self):
        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=1)
        runtime = self.workspace / ".workbuddy" / ".hook-state"
        stale = runtime / ("0" * 64 + ".json")
        stale.write_text("{}", encoding="utf-8")
        old = time.time() - 2 * 24 * 3600
        os.utime(stale, (old, old))
        unrelated = [runtime / "settings.json", runtime / ("g" * 64 + ".json"), runtime / ("a" * 63 + ".json")]
        for path in unrelated:
            path.write_bytes(b"{}")
            os.utime(path, (old, old))
        fresh = runtime / ("1" * 64 + ".json")
        fresh.write_text("{}", encoding="utf-8")
        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=2)
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(all(path.exists() for path in unrelated))

    def test_repo_ignore_rule_keeps_memory_out_of_git(self):
        self.git("init", "-q")
        (self.workspace / ".gitignore").write_bytes((REPO / ".gitignore").read_bytes())
        self.append("root note", title="根目录")
        self.append("child note", workspace=self.child, cwd=self.child, title="子目录")
        for root in (self.workspace, self.child):
            memory = root / ".workbuddy" / "memory"
            (memory / "MEMORY.md").write_text("local", encoding="ascii")
            archive = memory / "archive"
            archive.mkdir()
            (archive / "2020-01-01.md").write_text("local archive", encoding="ascii")
        (self.child / "source.txt").write_text("public source", encoding="ascii")
        self.git("add", "--", ".")
        self.assertEqual(self.git("ls-files", "-z"), b".gitignore\0child/source.txt\0")

    def test_tracked_log_still_accepts_new_entries(self):
        self.git("init", "-q")
        self.memory.mkdir(parents=True)
        self.log.write_bytes(b"existing note")
        self.git("add", "--", str(self.log))
        tracked = self.git("ls-files", "--", ".workbuddy/memory/")
        rule = (REPO / ".gitignore").read_bytes()
        (self.workspace / ".gitignore").write_bytes(rule)
        self.codex("SessionStart")
        self.append("new note", title="增量记录")
        self.assertIn(b"existing note", self.log.read_bytes())
        self.assertIn(b"new note", self.log.read_bytes())
        self.assertEqual(self.git("ls-files", "--", ".workbuddy/memory/"), tracked)
        self.assertEqual((self.workspace / ".gitignore").read_bytes(), rule)
        self.assertFalse((self.memory / ".gitignore").exists())

    def test_antigravity_and_codex_share_memory_in_the_mounted_workspace(self):
        self.memory.mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("共享长期约定", encoding="utf-8")
        self.append("- Codex 写入的结果", title="共享记录")
        antigravity_policy = self.antigravity("SessionStart")["injectSteps"][0]["systemMessage"]["systemMessage"]
        codex_policy = self.codex("SessionStart")["hookSpecificOutput"]["additionalContext"]
        for policy in (antigravity_policy, codex_policy):
            self.assertIn("按需读取命令", policy)
            self.assertNotIn("共享长期约定", policy)
            self.assertNotIn("Codex 写入的结果", policy)
            self.assertEqual(policy.count("--workspace"), 2)
        text = self.read(workspace=self.workspace, cwd=self.child)
        self.assertIn("共享长期约定", text)
        self.assertIn("Codex 写入的结果", text)
        self.assertFalse((self.child / ".workbuddy").exists())

        self.append("Antigravity 写入的结果", workspace=self.workspace, cwd=self.child, title="另一端追加")
        loaded = self.read()
        self.assertIn("Codex 写入的结果", loaded)
        self.assertIn("Antigravity 写入的结果", loaded)
        self.assertEqual(self.antigravity("SessionStart", cwd="", workspacePaths=[]), {})
        self.assertEqual(self.antigravity("SessionStart", cwd=str(self.root)), {})

    def run_session_command(self, command_line, cwd=None):
        if os.name == "nt":
            encoded = base64.b64encode(command_line.encode("utf-16le")).decode()
            args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
        else:
            args = ["sh", "-c", command_line]
        return subprocess.run(args, cwd=cwd or self.child, check=True, capture_output=True)

    def prepare_command(self, policy, receipt=None):
        line = next(line for line in policy.splitlines() if line.startswith("草稿准备命令："))
        command = line.split("：", 1)[1]
        if receipt:
            command += " " + receipt
        return self.run_session_command(command).stdout.decode("utf-8").strip()

    def test_codex_session_commands_pin_non_git_root_from_child(self):
        policy = self.codex("SessionStart")["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(self.codex("UserPromptSubmit"), {})
        receipt = self.turn_receipt("session")
        read = next(line.split("：", 1)[1] for line in policy.splitlines() if line.startswith("按需读取命令："))
        append = self.prepare_command(policy)
        draft = self.memory.parent / ".hook-state" / f"{receipt}.md"
        draft.write_text("# Test\nsaved", encoding="utf-8")
        self.assertIn(str(draft), append)
        self.run_session_command(append)
        result = self.run_session_command(read)
        self.assertIn(b"saved", result.stdout)
        self.assertFalse(draft.exists())
        self.assertIn(receipt, self.log.read_text(encoding="utf-8"))
        self.assertFalse((self.child / ".workbuddy").exists())
        (self.child / "result.txt").touch()
        self.assertEqual(self.codex("Stop"), {})

    def test_read_selects_recent_dated_logs_across_gaps_and_reports_expired_logs(self):
        self.memory.mkdir(parents=True)
        summary = self.memory / "MEMORY.md"
        summary.write_text("长" * 3000 + "上限以外", encoding="utf-8")
        today = date.today()
        for days, content in ((4, "最近任务"), (12, "上一个任务"), (31, "旧任务正文"), (-1, "未来日期")):
            (self.memory / f"{today - timedelta(days=days)}.md").write_text(content, encoding="utf-8")
        archive = self.memory / "archive"
        archive.mkdir()
        (archive / f"{today}.md").write_text("归档正文", encoding="utf-8")
        (self.memory / "2026-99-01.md").write_text("无效日期", encoding="utf-8")

        text = self.read()
        self.assertLess(text.index("### MEMORY.md"), text.index("最近任务"))
        self.assertLess(text.index("最近任务"), text.index("上一个任务"))
        self.assertIn("有超过 30 天的工作日志", text)
        for excluded in ("旧任务正文", "未来日期", "归档正文", "无效日期", "上限以外"):
            self.assertNotIn(excluded, text)

        summary.write_text("手动更新后的约定", encoding="utf-8")
        self.assertIn("手动更新后的约定", self.read())

    def test_empty_memory_read_and_session_start_do_not_create_notes(self):
        self.codex("SessionStart")
        self.antigravity("SessionStart")
        self.assertIn("暂无长期笔记或日期日志", self.read())
        self.assertFalse(self.memory.exists())

    def test_cache_only_changes_and_append_during_stop_scan(self):
        project = hooks.ProjectMemory(self.workspace)
        for name in (".pytest_cache", ".ruff_cache"):
            if name == ".ruff_cache":
                self.git("init", "-q")
            self.codex("UserPromptSubmit")
            cache = self.workspace / name
            cache.mkdir()
            (cache / "temp").touch()
            self.assertEqual(self.codex("Stop"), {})

        state = project.state_path("race")
        receipt = "a" * 32
        project.start_turn(state, receipt)
        baseline = project.read_state(state)
        scan = project.fingerprint

        def concurrent_append():
            (self.workspace / "result.txt").touch()
            project.append("# Task\ndone", receipt)
            return scan()

        with patch.object(project, "fingerprint", side_effect=concurrent_append):
            self.assertIsNone(project.finish_turn(state, baseline, True))
        self.assertFalse(state.exists())

    def test_antigravity_recovers_before_and_pending_without_rescan(self):
        project = hooks.ProjectMemory(self.workspace)
        state = project.state_path("antigravity:conversation")
        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=1)
        original = project.read_state(state)
        (self.workspace / "early.txt").touch()
        state.unlink()
        self.antigravity("PreInvocation", invocationNum=1, initialNumSteps=4)
        self.assertEqual(project.read_state(state), original)
        stop = dict(fullyIdle=True, terminationReason="NO_TOOL_CALL")
        result = self.antigravity("Stop", **stop)
        self.assertIn(original["receipt"], result["reason"])
        state.write_text(json.dumps({"receipt": "a" * 32}), encoding="utf-8")
        self.antigravity("PreInvocation", invocationNum=2, initialNumSteps=5)
        self.assertTrue(project.read_state(state)["pending"])
        self.assertEqual(self.antigravity("Stop", **stop), {})
        self.assertFalse(state.exists())
        self.assertFalse(state.with_suffix(".backup").exists())

    def test_antigravity_replayed_zero_recovers_same_step_but_rotates_on_new_step(self):
        project = hooks.ProjectMemory(self.workspace)
        state = project.state_path("antigravity:conversation")
        first = dict(invocationNum=0, initialNumSteps=2)
        self.antigravity("PreInvocation", **first)
        original = project.read_state(state)
        (self.workspace / "early.txt").touch()
        state.unlink()
        self.assertEqual(self.antigravity("PreInvocation", **first), {})
        self.assertEqual(project.read_state(state), original)
        stop = self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL")
        self.assertIn(original["receipt"], stop["reason"])
        state.unlink()
        self.antigravity("PreInvocation", **first)
        self.assertEqual(project.read_state(state), dict(original, pending=True))
        state.unlink()
        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=6)
        current = project.read_state(state)
        self.assertNotEqual(current["receipt"], original["receipt"])
        self.assertFalse(current.get("pending"))
        self.assertEqual(current["step"], 6)

    def turn_receipt(self, session):
        project = hooks.ProjectMemory(self.workspace)
        return project.read_state(project.state_path(session))["receipt"]

    def test_session_append_isolated_and_explicit_stop_retry(self):
        project = hooks.ProjectMemory(self.workspace)
        self.codex("UserPromptSubmit")
        self.codex("UserPromptSubmit", session_id="second")
        (self.workspace / "result.txt").touch()

        def append(session, *extra):
            return subprocess.run(
                [sys.executable, str(SCRIPT), "append", "# Task\ndone",
                 "--session", project.state_path(session).stem, *extra],
                cwd=self.workspace, capture_output=True,
            )

        self.assertNotEqual(append("missing").returncode, 0)
        self.assertFalse(self.log.exists())
        first = self.turn_receipt("session")
        second = self.turn_receipt("second")
        self.assertEqual(append("session").returncode, 0)
        self.assertEqual(self.codex("Stop"), {})
        stop = self.codex("Stop", session_id="second")
        self.assertEqual(RECEIPT.findall(stop["reason"]), [second])
        self.assertNotEqual(append("second").returncode, 0)
        for _ in range(2):
            self.assertEqual(append("second", second).returncode, 0)
        saved = self.log.read_text(encoding="utf-8")
        self.assertEqual(saved.count(first), 1)
        self.assertEqual(saved.count(second), 1)

    def test_mounted_root_skips_git_discovery_and_recovers_missing_state(self):
        event = dict(hookEventName="PreInvocation", cwd=str(self.workspace),
                     workspacePaths=[str(self.workspace)], conversationId="root",
                     invocationNum=2, initialNumSteps=3)
        with patch.object(hooks, "workspace_root", side_effect=AssertionError("unexpected git discovery")):
            self.assertEqual(hooks.antigravity_hook(event), {})
            receipt = self.turn_receipt("antigravity:root")
            with patch.object(hooks.ProjectMemory, "fingerprint", side_effect=AssertionError("rescanned")):
                self.assertEqual(hooks.antigravity_hook(event), {})
            self.assertEqual(self.turn_receipt("antigravity:root"), receipt)

    def test_old_draft_cannot_consume_next_receipt_or_remove_new_draft(self):
        policy = self.codex("SessionStart")["hookSpecificOutput"]["additionalContext"]
        self.codex("UserPromptSubmit")
        first = self.turn_receipt("session")
        first_command = self.prepare_command(policy)
        runtime = self.memory.parent / ".hook-state"
        old = runtime / f"{first}.md"
        old.write_text("# A\nfirst", encoding="utf-8")
        self.codex("UserPromptSubmit", turn_id="B")
        second = self.turn_receipt("session")
        second_command = self.prepare_command(policy)
        new = runtime / f"{second}.md"
        new.write_bytes(b"# B\nsecond")
        (self.workspace / "new.txt").touch()
        self.run_session_command(first_command)
        self.assertFalse(old.exists())
        self.assertEqual(new.read_bytes(), b"# B\nsecond")
        saved = self.log.read_text(encoding="utf-8")
        self.assertIn(first, saved)
        self.assertNotIn(second, saved)
        stop = self.codex("Stop", turn_id="B")
        self.assertEqual(RECEIPT.findall(stop["reason"]), [second])
        self.assertEqual(self.prepare_command(policy, second), second_command)
        self.run_session_command(second_command)
        self.assertEqual(self.log.read_text(encoding="utf-8").count(second), 1)

    def test_partial_state_rejects_append_null_baseline_still_valid(self):
        project = hooks.ProjectMemory(self.workspace)
        state = project.state_path("session")
        project.runtime.mkdir(parents=True)
        receipt = "c" * 32
        draft = project.runtime / f"{receipt}.md"
        draft.write_bytes(b"# Test\nbody")
        args = ["--file", str(draft), "--session", state.stem]
        state.write_text(json.dumps({"receipt": receipt}), encoding="utf-8")
        self.assertIsNone(project.read_state(state))
        with self.assertRaisesRegex(SystemExit, "No valid turn"):
            hooks.run_append(project, hooks.parse_append_args(args))
        self.assertTrue(draft.exists())
        self.assertFalse(self.log.exists())
        state.write_text(json.dumps({"receipt": receipt, "before": None}), encoding="utf-8")
        legacy = state.with_suffix(".md")
        for path in (legacy, project.runtime / ("b" * 32 + ".md")):
            path.write_bytes(b"# Other\nunbound")
            with self.assertRaisesRegex(SystemExit, "prepared"):
                hooks.run_append(project, hooks.parse_append_args(["--file", str(path), "--session", state.stem]))
            self.assertTrue(path.exists())
        hooks.run_append(project, hooks.parse_append_args(args))
        self.assertIn(receipt, self.log.read_text(encoding="utf-8"))
        self.assertFalse(draft.exists())

    def test_no_session_id_manual_record_works_without_stop(self):
        policy = self.codex("SessionStart", session_id=None)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("不等 Stop", policy)
        command = self.prepare_command(policy)
        receipt = RECEIPT.search(command).group()
        draft = self.memory.parent / ".hook-state" / f"{receipt}.md"
        draft.write_bytes(b"# Manual\nsaved")
        self.run_session_command(command)
        self.assertIn(receipt, self.log.read_text(encoding="utf-8"))

    def test_help_uses_utf8_before_argparse_exits(self):
        for encoding in ("cp1252", "cp936"):
            with self.subTest(encoding=encoding):
                result = subprocess.check_output(
                    [sys.executable, str(SCRIPT), "append", "--help"],
                    env=dict(os.environ, PYTHONIOENCODING=encoding, PYTHONUTF8="0"),
                )
                self.assertIn("围栏代码块必须闭合", result.decode("utf-8"))

    def test_turn_hooks_are_silent_and_use_session_commands(self):
        codex_start = self.codex("SessionStart")["hookSpecificOutput"]["additionalContext"]
        antigravity_start = self.antigravity("SessionStart")["injectSteps"][0]["systemMessage"]["systemMessage"]
        for policy in (codex_start, antigravity_start):
            self.assertIn("草稿准备命令", policy)
            command = next(line for line in policy.splitlines() if "草稿准备命令" in line)
            self.assertIn("draft", command)
            self.assertIn("--session", command)
            self.assertNotIn("<回执>", command)
        self.assertEqual(self.codex("UserPromptSubmit"), {})
        self.assertEqual(self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=1), {})
        self.assertNotEqual(self.turn_receipt("session"), self.turn_receipt("antigravity:conversation"))

    def test_antigravity_stop_continues_once_and_preserves_existing_entries(self):
        self.append("已有记录", title="上轮工作")
        start = self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=4)
        self.assertEqual(start, {})
        receipt = self.turn_receipt("antigravity:conversation")

        (self.workspace / "result.txt").write_text("new work", encoding="utf-8")
        self.assertEqual(self.antigravity("PreInvocation", invocationNum=1, initialNumSteps=6), {})
        self.assertEqual(self.antigravity("Stop", fullyIdle=False, terminationReason="NO_TOOL_CALL"), {})
        stop = self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL")
        self.assertEqual(stop["decision"], "continue")
        self.assertEqual(RECEIPT.findall(stop["reason"]), [receipt])
        for word in ("标题", "草稿", "分点"):
            self.assertIn(word, stop["reason"])
        state, = (self.memory.parent / ".hook-state").glob("*.json")
        self.assertEqual(self.antigravity("PreInvocation", invocationNum=2, initialNumSteps=7), {})
        self.assertEqual(json.loads(state.read_bytes())["receipt"], receipt)
        self.append("补记", receipt, self.workspace, self.child, title="本轮工作")
        self.append("补记", receipt, self.workspace, self.child, title="本轮工作")
        self.assertEqual(self.antigravity(
            "Stop", fullyIdle=True, continuationActive=True, terminationReason="NO_TOOL_CALL",
        ), {})
        self.assertFalse(state.exists())
        log = self.log.read_text(encoding="utf-8")
        self.assertIn("已有记录", log)
        self.assertEqual(log.count("补记"), 1)
        self.assertNotIn(receipt, self.read(self.workspace, self.child))

    def test_interrupted_continuation_allows_new_step_and_never_repeats_prompt(self):
        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=1)
        (self.workspace / "one").touch()
        stop = dict(fullyIdle=True, terminationReason="NO_TOOL_CALL")
        first = self.antigravity("Stop", **stop)
        self.assertEqual(first["decision"], "continue")
        state, = (self.memory.parent / ".hook-state").glob("*.json")
        self.assertEqual(self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=1), {})
        self.assertEqual(self.antigravity("Stop", fullyIdle=False), {})
        self.assertTrue(state.exists())
        next_turn = self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=5)
        self.assertEqual(next_turn, {})
        current = json.loads(state.read_bytes())
        self.assertEqual(current["step"], 5)
        self.assertNotIn(current["receipt"], first["reason"])
        (self.workspace / "two").touch()
        self.assertIn(current["receipt"], self.antigravity("Stop", **stop)["reason"])
        self.assertEqual(self.antigravity("Stop", **stop), {})
        self.assertFalse(state.exists())

    def test_logged_stop_skips_fingerprint_and_cleans_state(self):
        project = hooks.ProjectMemory(self.workspace)
        state = project.state_path("logged")
        receipt = "a" * 32
        project.start_turn(state, receipt)
        project.append("done", receipt, title="已完成")
        (self.workspace / "changed").touch()
        with patch.object(project, "fingerprint", side_effect=AssertionError("unexpected scan")):
            self.assertIsNone(project.finish_turn(state, project.read_state(state), True))
        self.assertFalse(state.exists())

    def test_slow_stop_does_not_overwrite_a_newer_turn(self):
        project = hooks.ProjectMemory(self.workspace)
        state = project.state_path("overlap")
        project.start_turn(state, "a" * 32, step=1)
        previous = project.read_state(state)
        current = dict(previous, receipt="b" * 32, step=2)

        def overlapping_scan():
            state.write_bytes(json.dumps(current).encode())
            return "changed"

        with patch.object(project, "fingerprint", side_effect=overlapping_scan):
            self.assertIsNone(project.finish_turn(state, previous, True, retain_on_continue=True))
        self.assertEqual(project.read_state(state), current)

    def test_antigravity_allows_read_only_logged_and_cancelled_turns(self):
        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=1)
        self.assertEqual(self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL"), {})
        self.assertFalse(self.log.exists())

        start = self.antigravity("PreInvocation", invocationNum=9, initialNumSteps=4)
        self.assertEqual(start, {})
        receipt = self.turn_receipt("antigravity:conversation")
        (self.workspace / "result.txt").write_text("changed", encoding="utf-8")
        self.append("已经完成", receipt, title="更新结果")
        self.assertEqual(self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL"), {})

        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=12)
        (self.workspace / "partial.txt").touch()
        self.assertEqual(self.antigravity("Stop", fullyIdle=True, terminationReason="USER_CANCELED"), {})
        self.assertEqual(self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL"), {})

    def test_codex_stop_still_blocks_once_and_reads_legacy_receipts(self):
        start = self.codex("UserPromptSubmit")
        self.assertEqual(start, {})
        receipt = self.turn_receipt("session")
        (self.workspace / "result.txt").write_text("changed", encoding="utf-8")
        stop = self.codex("Stop")
        self.assertEqual(stop["decision"], "block")
        self.assertEqual(RECEIPT.findall(stop["reason"]), [receipt])
        for word in ("标题", "草稿", "分点"):
            self.assertIn(word, stop["reason"])
        self.assertEqual(self.codex("Stop", stop_hook_active=True), {})

        self.memory.mkdir(parents=True)
        self.log.write_text(f"# Existing entry\n\n<!-- codex-turn:{receipt} -->\n", encoding="utf-8")
        self.append("duplicate", receipt)
        self.assertNotIn("duplicate", self.log.read_text(encoding="utf-8"))

    def test_append_adds_timestamped_heading_and_keeps_author_markdown(self):
        task_tag = r"\n\n<!-- project-memory-task:t_[0-9a-f]{12} -->"
        self.append("整理导出流程。  \n空表也返回列名。\n", title="空表导出")
        self.append("# 追加\n\n- 补测普通报表，列顺序正确。")
        text = self.log.read_text(encoding="utf-8")
        self.assertRegex(text, r"\A## \d{2}:\d{2} 空表导出\n\n整理导出流程。  \n空表也返回列名。\n")
        self.assertRegex(
            text,
            rf"\n\n## \d{{2}}:\d{{2}} 追加\n\n- 补测普通报表，列顺序正确。{task_tag}\Z",
        )
        self.append("## 2026-12-09 发布到生产\n\n- 正文")
        self.assertRegex(
            self.log.read_text(encoding="utf-8"),
            rf"\n\n## \d{{2}}:\d{{2}} 发布到生产\n\n- 正文{task_tag}\Z",
        )
        self.append("## 15:00 发布到生产\n\n- 正文")
        self.assertRegex(
            self.log.read_text(encoding="utf-8"),
            rf"\n\n## \d{{2}}:\d{{2}} 发布到生产\n\n- 正文{task_tag}\Z",
        )
        before = self.log.read_bytes()
        with self.assertRaises(subprocess.CalledProcessError):
            self.append("   \n\n", title="空正文")
        self.assertEqual(self.log.read_bytes(), before)

    def test_existing_workbuddy_log_is_appended_without_rewriting_bytes(self):
        self.memory.mkdir(parents=True)
        existing = f"# {date.today()} 工作日志\r\n\r\n## 人工联调\r\n\r\n- 已检查文件。".encode("utf-8-sig")
        self.log.write_bytes(existing)

        self.append("行内参数依然可用", title="兼容性检查")
        self.append("- **决定** 沿用旧接口。", title="确认接口")
        log = self.log.read_bytes()
        self.assertTrue(log.startswith(existing))
        self.assertNotIn(f"# {date.today()}".encode(), log[len(existing):])
        appended = log[len(existing):].decode()
        task_tag = r"\n\n<!-- project-memory-task:t_[0-9a-f]{12} -->"
        self.assertRegex(
            appended,
            rf"\A\n\n## \d{{2}}:\d{{2}} 兼容性检查\n\n行内参数依然可用{task_tag}"
            rf"\n\n## \d{{2}}:\d{{2}} 确认接口\n\n- \*\*决定\*\* 沿用旧接口。{task_tag}\Z",
        )

    def test_daily_preview_keeps_recent_complete_task_sections(self):
        self.memory.mkdir(parents=True)
        self.log.write_text(
            f"# {date.today()} 工作日志\n\n"
            "## 较早任务\n\n" + "- 较早记录\n" * 220 +
            "\n## 修改导出\n\n- 决策：拆分验证入口\n"
            "\n## 核对输出\n\n- 验证：通过\n- 后续：补文档\n",
            encoding="utf-8",
        )
        text = self.read()
        excerpt, older_titles = text.split(f"### {self.log.name}\n", 1)[1].split("\n\n### 更早任务标题\n", 1)
        self.assertLessEqual(len(excerpt), 1500)
        self.assertNotIn("较早任务", excerpt)
        self.assertIn("## 修改导出\n\n- 决策：拆分验证入口", excerpt)
        self.assertIn("## 核对输出\n\n- 验证：通过\n- 后续：补文档", excerpt)
        self.assertEqual(older_titles, f"- {date.today()} 较早任务")

    def test_oversized_task_retains_title_and_tail_without_fenced_payload(self):
        self.memory.mkdir(parents=True)
        fence = "\x60" * 3
        self.log.write_text(
            f"# {date.today()}\n\n## 批量校验\n\n" + "- 执行记录\n" * 300 +
            f"\n{fence}text\n## 代码内的伪标题\n原始工具输出\n{fence}\n" +
            "\n### 验证结果\n\n- 数据总量核对通过\n",
            encoding="utf-8",
        )
        context = self.read(self.workspace, self.child)
        excerpt = context.split(f"### {self.log.name}\n", 1)[1]
        self.assertLessEqual(len(excerpt), 1500)
        self.assertIn("## 批量校验\n[本任务部分内容省略]", excerpt)
        self.assertIn("### 验证结果\n\n- 数据总量核对通过", excerpt)
        self.assertNotIn("代码内的伪标题", excerpt)
        self.assertNotIn("原始工具输出", excerpt)

    def test_large_log_preserves_latest_heading_and_split_receipts(self):
        self.memory.mkdir(parents=True)
        receipt = "b" * 32
        marker = f"\n<!-- project-memory-turn:{receipt} -->\n".encode()
        tail = b"## Newest\n" + b"body\n" * 13000
        tail += b"x" * (65536 - len(tail) - 30) + b"\nresult\n"
        prefix = b"## Old\n~~~\n" + b"## hidden\n" * 30000 + b"~~~\n"
        self.log.write_bytes(prefix + marker + tail)
        self.assertLess(len(tail), 65536)
        self.assertGreater(len(tail) + len(marker), 65536)
        self.append("duplicate", receipt)
        self.assertEqual(self.log.stat().st_size, len(prefix + marker + tail))
        excerpt, older_titles = self.read().split(f"### {self.log.name}\n", 1)[1].split("\n\n### 更早任务标题\n", 1)
        self.assertLessEqual(len(excerpt), 1500)
        self.assertIn("## Newest", excerpt)
        self.assertIn("result", excerpt)
        self.assertNotIn("hidden", excerpt)
        self.assertNotIn("hidden", older_titles)
        self.assertNotIn(receipt, excerpt)
        self.assertEqual(older_titles, f"- {date.today()} Old")

    def test_visible_log_size_excludes_receipts_and_trailing_whitespace(self):
        self.memory.mkdir(parents=True)
        notes = "".join(f"## Task {i}\n\nnote\n\n<!-- project-memory-turn:{i:032x} -->\n\n" for i in range(50))
        self.log.write_text(notes, encoding="utf-8")
        text = self.read()
        self.assertEqual(text.count("## Task "), 50)
        self.assertNotIn(hooks.DAILY_PREVIEW_NOTICE, text)
        self.assertNotIn("project-memory-turn", text)
        self.log.write_text("## Latest\n" + "data\n" * 1200 + "last line" + "\n" * 7000, encoding="utf-8")
        self.assertTrue(self.read().endswith("last line"))

    def test_codex_install_uses_custom_home_and_matches_manifests(self):
        home = self.root / "Codex home"
        had_codex_home = "CODEX_HOME" in os.environ
        previous_codex_home = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(home)
        try:
            with (
                patch.object(sys, "argv", ["install.py", "codex"]),
                patch("shutil.which", return_value="codex"),
                patch("subprocess.run") as run,
                patch("builtins.print"),
            ):
                runpy.run_path(str(REPO / "install.py"), run_name="__main__")
        finally:
            if had_codex_home:
                os.environ["CODEX_HOME"] = previous_codex_home
            else:
                os.environ.pop("CODEX_HOME", None)
        marketplace = home / "local-marketplaces" / "project-memory"
        self.assertTrue((marketplace / ".agents/plugins/marketplace.json").is_file())
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["codex", "plugin", "marketplace", "add", str(marketplace)],
            ["codex", "plugin", "add", "project-memory@project-memory"],
        ])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"]["CODEX_HOME"], str(home))
        installed = marketplace / "plugins/project-memory"
        self.assertEqual((installed / "hooks/project_memory.py").read_bytes(), SCRIPT.read_bytes())
        codex = json.loads((installed / ".codex-plugin/plugin.json").read_bytes())
        ag = json.loads((installed / ".antigravity-plugin/plugin.json").read_bytes())
        self.assertEqual(codex["version"], ag["version"])

    def test_antigravity_global_install_is_repeatable_and_preserves_other_hooks(self):
        config_dir = self.root / "Antigravity config with spaces"
        config_dir.mkdir()
        config_path = config_dir / "hooks.json"
        unrelated = {"some-other-hook": {"enabled": False, "Stop": [{"command": "existing"}]}}
        config_path.write_text(json.dumps(unrelated), encoding="utf-8-sig")
        installer = [sys.executable, str(REPO / "install.py"), "antigravity", "--config-dir", str(config_dir)]
        for _ in range(2):
            subprocess.run(installer, check=True, capture_output=True)
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(config["some-other-hook"], unrelated["some-other-hook"])
        self.assertEqual(set(config["project-memory"]), {"SessionStart", "PreInvocation", "Stop"})
        command = config["project-memory"]["SessionStart"][0]["command"]
        self.assertIn("injectSteps", self.antigravity("SessionStart", command=command))

        config["project-memory"]["enabled"] = False
        group = config["project-memory"]
        group["Stop"].append({"type": "command", "command": "extra"})
        if os.name == "nt":
            prefix, encoded = command.rsplit(" ", 1)
            decoded = base64.b64decode(encoded).decode("utf-16le")
            self.assertIn(str(config_dir / "project-memory-plugin/hooks/project_memory.py"), decoded)
            old = decoded.replace(sys.executable.replace("'", "''"), "old-python.exe")
            old_command = prefix + " " + base64.b64encode(old.encode("utf-16le")).decode()
        else:
            old_command = "old-python " + command.split(" ", 1)[1]
        self.assertNotEqual(old_command, command)
        for event in ("SessionStart", "PreInvocation", "Stop"):
            group[event][0]["command"] = old_command
        config_path.write_text(json.dumps(config), encoding="utf-8")
        subprocess.run(installer, check=True, capture_output=True)
        updated = json.loads(config_path.read_bytes())
        self.assertIs(updated["project-memory"]["enabled"], False)
        self.assertEqual(updated["some-other-hook"], unrelated["some-other-hook"])
        for event in ("SessionStart", "PreInvocation", "Stop"):
            self.assertEqual([h["command"] for h in updated["project-memory"][event]], [command])

    def test_malformed_legacy_hooks_do_not_crash_or_disable_plugin(self):
        legacy = self.workspace / ".workbuddy" / "project-memory.py"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("# legacy\n", encoding="utf-8")
        codex_hooks = self.workspace / ".codex" / "hooks.json"
        codex_hooks.parent.mkdir(parents=True)
        for config in (
            [],
            {"hooks": None},
            {"hooks": {"SessionStart": None}},
            {"hooks": {"SessionStart": [None, {"hooks": None}, {"hooks": [None, {"commandWindows": 123}]}]}},
        ):
            with self.subTest(config=config):
                codex_hooks.write_text(json.dumps(config), encoding="utf-8")
                start = self.codex("SessionStart")
                self.assertIn("additionalContext", start["hookSpecificOutput"])
                prompt = self.codex("UserPromptSubmit")
                self.assertEqual(prompt, {})
                self.assertEqual(self.codex("Stop"), {})

        valid_legacy = {
            "hooks": {
                "SessionStart": [{"hooks": [{"commandWindows": ".workbuddy\\project-memory.py"}]}],
            }
        }
        codex_hooks.write_text(json.dumps(valid_legacy), encoding="utf-8")
        self.assertEqual(self.codex("SessionStart"), {})

    def test_missing_home_environment_does_not_crash_hooks(self):
        stripped_env = {
            key: value for key, value in os.environ.items()
            if key not in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")
        }
        payloads = (
            {"hook_event_name": "SessionStart", "cwd": str(self.workspace)},
            {
                "hookEventName": "SessionStart",
                "cwd": str(self.child),
                "workspacePaths": [str(self.workspace)],
            },
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                proc = subprocess.run(
                    [sys.executable, str(SCRIPT)],
                    cwd=self.workspace,
                    input=json.dumps(payload),
                    capture_output=True,
                    encoding="utf-8",
                    env=stripped_env,
                    check=True,
                )
                output = json.loads(proc.stdout)
                self.assertTrue(output)

    def test_fingerprint_skips_unreadable_entries_and_git_timeout_fails_open(self):
        project = hooks.ProjectMemory(self.workspace)
        good_file = self.workspace / "good.txt"
        good_file.write_text("v1", encoding="utf-8")

        class UnreadableEntry:
            def __init__(self, path, *, error_on="stat"):
                self.path = str(path)
                self.name = path.name
                self._error_on = error_on

            def is_dir(self, follow_symlinks=False):
                if self._error_on == "is_dir":
                    raise PermissionError("blocked")
                return False

            def is_file(self, follow_symlinks=False):
                return True

            def stat(self, follow_symlinks=False):
                raise FileNotFoundError("vanished")

        real_scandir = os.scandir

        class FakeScanner:
            def __init__(self, items):
                self._items = items

            def __enter__(self):
                return self._items

            def __exit__(self, *exc):
                return False

        def fake_scandir(directory):
            with real_scandir(directory) as scanner:
                entries = list(scanner)
            if Path(directory) == self.workspace:
                entries.extend([
                    UnreadableEntry(self.workspace / "blocked", error_on="is_dir"),
                    UnreadableEntry(self.workspace / "vanished.txt", error_on="stat"),
                ])
            return FakeScanner(entries)

        with patch.object(hooks.os, "scandir", side_effect=fake_scandir):
            before = project.fingerprint()
            self.assertIsNotNone(before)
            good_file.write_text("v2", encoding="utf-8")
            after = project.fingerprint()
            self.assertNotEqual(before, after)

        # Git timeout during Stop should not fall back to directory walk or report false positives.
        self.git("init", "-q")
        (self.workspace / ".gitignore").write_text("ignored.txt\n", encoding="ascii")
        (self.workspace / "ignored.txt").write_text("ignored", encoding="ascii")
        self.git("add", "--", ".gitignore", "good.txt")
        state = project.state_path("timeout-stop")
        project.start_turn(state, "a" * 32)
        baseline = project.read_state(state)
        self.assertEqual(baseline["mode"], "git")
        with (
            patch.object(hooks, "git_output", return_value=hooks.GIT_TIMEOUT),
            patch.object(project, "scanned_paths", side_effect=AssertionError("unexpected walk")),
        ):
            self.assertIsNone(project.finish_turn(state, baseline, True))
        self.assertIn("StopScan ScanLimit", project.status())
        self.assertFalse(state.exists())

        # Git timeout during start_turn should store step, avoid re-running timeout in the same turn, and clean state.
        ag_state = project.state_path("antigravity:timeout-start")
        with patch.object(hooks, "git_output", return_value=hooks.GIT_TIMEOUT):
            start_output = hooks.antigravity_hook({
                "hookEventName": "PreInvocation",
                "cwd": str(self.child),
                "workspacePaths": [str(self.workspace)],
                "conversationId": "timeout-start",
                "invocationNum": 0,
                "initialNumSteps": 3,
            })
            self.assertEqual(start_output, {})
            self.assertEqual(
                hooks.antigravity_hook({
                    "hookEventName": "PreInvocation",
                    "cwd": str(self.child),
                    "workspacePaths": [str(self.workspace)],
                    "conversationId": "timeout-start",
                    "invocationNum": 1,
                    "initialNumSteps": 3,
                }),
                {},
            )
            self.assertEqual(
                hooks.antigravity_hook({
                    "hookEventName": "Stop",
                    "cwd": str(self.child),
                    "workspacePaths": [str(self.workspace)],
                    "conversationId": "timeout-start",
                    "fullyIdle": True,
                    "terminationReason": "NO_TOOL_CALL",
                }),
                {},
            )
        self.assertFalse(ag_state.exists())
        self.assertIn("Baseline ScanLimit", project.status())

        # Scan mode mismatch (start with git, stop with directory walk) should fail open without false positive.
        mismatch_state = project.state_path("mode-mismatch")
        project.start_turn(mismatch_state, "b" * 32)
        mismatch_baseline = project.read_state(mismatch_state)
        self.assertEqual(mismatch_baseline["mode"], "git")
        with patch.object(hooks, "git_output", return_value=None):
            self.assertIsNone(project.finish_turn(mismatch_state, mismatch_baseline, True))
        self.assertFalse(mismatch_state.exists())
        self.assertIn("StopScan ScanModeChanged", project.status())

    def test_append_cli_handles_help_leading_options_and_dash_markdown(self):
        for flag in ("--help", "-h"):
            with self.subTest(flag=flag):
                proc = subprocess.run(
                    [sys.executable, str(SCRIPT), "append", flag],
                    cwd=self.workspace,
                    capture_output=True,
                    encoding="utf-8",
                    check=True,
                )
                self.assertIn("usage:", proc.stdout.lower())
        self.assertFalse(self.log.exists())

        receipt_a = "a" * 32
        subprocess.run(
            [
                sys.executable, str(SCRIPT), "append",
                "--workspace", str(self.workspace),
                "--title", "- 前置短横标题",
                "- 前置选项列表正文",
                receipt_a,
            ],
            cwd=self.child,
            capture_output=True,
            check=True,
        )
        receipt_b = "b" * 32
        subprocess.run(
            [
                sys.executable, str(SCRIPT), "append",
                f"--workspace={self.workspace}",
                "--title=等号标题",
                "--",
                "--help",
                receipt_b,
            ],
            cwd=self.child,
            capture_output=True,
            check=True,
        )
        log_text = self.log.read_text(encoding="utf-8")
        self.assertIn("- 前置短横标题\n\n- 前置选项列表正文", log_text)
        self.assertIn("等号标题\n\n--help", log_text)
        self.assertIn(receipt_a, log_text)
        self.assertIn(receipt_b, log_text)

        missing = subprocess.run(
            [sys.executable, str(SCRIPT), "append", "--title", "只有标题"],
            cwd=self.workspace,
            capture_output=True,
            encoding="utf-8",
        )
        self.assertNotEqual(missing.returncode, 0)

    def test_task_entry_normalizes_crlf_bare_time_and_multiline_title(self):
        now = datetime(2026, 12, 13, 14, 30)
        self.assertEqual(hooks.task_entry("## 标题\r\n正文", None, now), "## 14:30 标题\n\n正文")
        with self.assertRaisesRegex(ValueError, "缺少正文"):
            hooks.task_entry("## 标题\r\n   ", None, now)
        for title in ("15:00", "2026-12-09", "2026-12-09 15:00", "   \t ", ""):
            with self.subTest(title=title), self.assertRaisesRegex(ValueError, "缺少任务标题"):
                hooks.task_entry(f"## {title}\n正文", None, now)
            with self.subTest(option=title), self.assertRaisesRegex(ValueError, "缺少任务标题"):
                hooks.task_entry("# 原标题\n正文", title, now)
        self.assertEqual(
            hooks.task_entry("## 15:00-16:00 复盘\n正文", None, now),
            "## 14:30 15:00-16:00 复盘\n\n正文",
        )
        self.assertEqual(hooks.task_entry("正文", "第一行\n  第二行 ", now), "## 14:30 第一行 第二行\n\n正文")
        for original in ("# 原标题\n", "## 原标题\n", ""):
            self.assertEqual(
                hooks.task_entry(original + "### 细节\n正文\n## 验证\n通过", "2026-12-10 17:30 新标题", now),
                "## 14:30 新标题\n\n### 细节\n正文\n### 验证\n通过",
            )

    def test_append_rejects_missing_titles_ambiguous_boundaries_and_empty_tasks(self):
        for text, title, message in (
            ("正文", None, "缺少任务标题"),
            ("\n\n### 内部小节\n正文", None, "第 3 行缺少任务标题"),
            ("前言\n# 任务\n正文", None, "第 2 行的一级标题前有内容"),
            ("## 任务\n正文\n# 另一项\n说明", None, "第 3 行的一级标题前有内容"),
            ("前言\n# 任务\n正文", "覆盖", "一级标题前有内容"),
            ("# 任务\n正文\n# 另一项\n说明", "覆盖", "--title"),
            ("# 任务\n正文\n#  \n说明", None, "第 3 行缺少任务标题"),
            ("# 第一项\n  \n# 第二项\n正文", None, "第 1 行的任务缺少正文"),
            ("# 第一项\n正文\n# 第二项", None, "第 3 行的任务缺少正文"),
            ("## 只有标题", "覆盖", "缺少正文"),
        ):
            with self.subTest(text=text, title=title), self.assertRaisesRegex(ValueError, message):
                hooks.task_entry(text, title, datetime.now())
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "append", "只有正文"], cwd=self.workspace,
            capture_output=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "cp936"},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--title", result.stderr)
        self.assertIn("# 修复空表导出", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.memory.exists())

        self.memory.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "缺少任务标题"):
            hooks.ProjectMemory(self.workspace).append("只有正文", "a" * 32)
        self.assertFalse((self.memory / ".append.lock").exists())

    def test_append_rejects_unclosed_fences_without_hiding_later_tasks(self):
        project = hooks.ProjectMemory(self.workspace)
        receipt = "b" * 32
        project.append("# 原记录\n" + "已有内容\n" * 320, None)
        before = self.log.read_bytes()
        prefix = "# 第一项\r\n已完成\r\n# 第二项\r\n"
        for block in ("```py", "   ~~~~md\n~~~", "```\n~~~", "```\n```说明"):
            with self.subTest(block=block):
                with self.assertRaisesRegex(ValueError, "第 4 行.*未闭合"):
                    project.append(prefix + block + "\n# 被遮挡\n" + "文" * 400, receipt)
                self.assertEqual(self.log.read_bytes(), before)
        project.append(prefix + "~~~示例 `x`\n# 示例\n~~~~\t", receipt)
        project.append("# 后续任务\n- 待办：检查结果", None)
        titles = project.task_titles(self.log)
        self.assertEqual([title.split(" ", 1)[1] for title in titles], ["原记录", "第一项", "第二项", "后续任务"])
        self.assertEqual(project.open_items([(date.today(), self.log)]), [(date.today(), titles[-1], "检查结果")])
        self.assertIn("后续任务", self.read().split("### 未完成事项")[0])

    def test_inline_backticks_at_line_start_do_not_open_a_fence(self):
        prefix = "# 第一项\n```foo``` 说明\n# 第二项\n"
        with self.assertRaisesRegex(ValueError, "第 4 行有效长度 400"):
            hooks.task_entry(prefix + "文" * 400, None, datetime.now())
        self.append(prefix + "- 待办：检查输出")
        project = hooks.ProjectMemory(self.workspace)
        titles = project.task_titles(self.log)
        self.assertEqual([title.split(" ", 1)[1] for title in titles], ["第一项", "第二项"])
        self.assertEqual(project.open_items([(date.today(), self.log)]), [(date.today(), titles[1], "检查输出")])
        self.assertEqual(len(list(hooks.recent_log_sections(self.log.read_text(encoding="utf-8").splitlines()))), 2)

    def test_append_batch_preserves_fences_and_indexes_only_real_tasks(self):
        receipt = "a" * 32
        code = "~~~~md\n# 示例\n## 伪标题\n- 待办：伪待办\n" + "码" * 350 + "\n~~~~"
        draft = (
            "\n  \n# 2026-12-14 10:30 导出\n## 修复\n- 待办：检查空表\n" + code +
            "\n# 回归\n## 验证\n- 已完成：检查空表\n- 待办：核对列名\n#### 范围\n仅限本地"
        )
        self.append(draft, receipt)
        before = self.log.read_bytes()
        self.append(draft, receipt)
        self.assertEqual(self.log.read_bytes(), before)
        saved = before.decode("utf-8")
        self.assertEqual(saved.count("project-memory-turn:"), 1)
        self.assertTrue(saved.endswith(f"<!-- project-memory-turn:{receipt} -->\n"))
        self.assertIn(code, saved)
        self.assertIn("### 修复\n- 待办", saved)
        self.assertIn("### 验证\n- 已完成", saved)
        self.assertIn("#### 范围\n仅限本地", saved)
        project = hooks.ProjectMemory(self.workspace)
        titles = project.task_titles(self.log)
        self.assertEqual([t.split(" ", 1)[1] for t in titles], ["导出", "回归"])
        self.assertEqual(titles[0][:5], titles[1][:5])
        self.assertIn(f"{titles[1]}；{date.today()} {titles[0]}", project.overview())
        self.assertEqual(project.open_items(list(project.dated_logs(date.today()))),
                         [(date.today(), titles[1], "核对列名")])
        self.assertIn(f"[{titles[1]}]", project.search(["核对列名"]))
        self.assertIn("### 验证", self.read())
        self.assertEqual(len(list(hooks.recent_log_sections(saved.splitlines()))), 2)
        with self.assertRaisesRegex(ValueError, "多个二级标题（##）"):
            hooks.task_entry("## 兼容\n## 内容\n说明\n## 验证\n通过", None, datetime(2026, 1, 1))
        self.assertEqual(
            hooks.task_entry("## 兼容\n### 内容\n说明\n### 验证\n通过", None, datetime(2026, 1, 1)),
            "## 00:00 兼容\n\n### 内容\n说明\n### 验证\n通过",
        )
        self.assertEqual(
            hooks.task_entry("## 兼容\n## 内容\n说明\n## 验证\n通过", "显式标题", datetime(2026, 1, 1)),
            "## 00:00 显式标题\n\n### 内容\n说明\n### 验证\n通过",
        )

    def test_append_batch_validation_keeps_draft_for_retry_and_skips_partial_write(self):
        self.assertEqual(self.codex("UserPromptSubmit"), {})
        receipt = self.turn_receipt("session")

        draft = self.memory.parent / ".hook-state" / f"{receipt}.md"
        self.append("# 旧记录\n原文")
        before = self.log.read_bytes()
        prefix = "\r\n# 第一项\r\n- 完成\r\n\r\n# 第二项\r\n## 验证\r\n"
        draft.write_bytes((prefix + "  > 1. " + "长" * 301).encode("utf-8-sig"))
        original = draft.read_bytes()
        args = [sys.executable, str(SCRIPT), "append", "--file", str(draft), receipt,
                "--workspace", str(self.workspace)]
        result = subprocess.run(args, cwd=self.child, capture_output=True, encoding="utf-8")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("第 7 行有效长度 301 字符（上限 300）", result.stderr)
        self.assertIn("分点", result.stderr)
        self.assertEqual(draft.read_bytes(), original)
        self.assertEqual(self.log.read_bytes(), before)
        draft.write_bytes((prefix + "- 通过").encode("utf-8"))
        subprocess.run(args, cwd=self.child, check=True, capture_output=True)
        self.assertFalse(draft.exists())
        self.assertTrue(self.log.read_bytes().startswith(before))
        saved = self.log.read_text(encoding="utf-8")
        self.assertIn("第一项\n\n- 完成", saved)
        self.assertIn("第二项\n\n### 验证\n- 通过", saved)
        self.assertEqual(saved.count(receipt), 1)
        self.assertEqual(self.codex("Stop"), {})

    def test_append_line_limit_distinguishes_references_from_slash_separated_prose(self):
        def render(body):
            return hooks.task_entry("# 记录\n- 短行\n" + body, None, datetime.now())

        for prefix in ("", "- ", "  * ", "> ", "  > 12. ", "1) ", "+ "):
            with self.subTest(prefix=prefix):
                self.assertIn(prefix + "文" * 300, render(prefix + "文" * 300))
                with self.assertRaisesRegex(ValueError, "第 3 行有效长度 301"):
                    render(prefix + "文" * 301)
        for term in ("扩展/编辑/轮换/Max-Age=0撤销与回退", "P1-01/03/05/06/07/08", "a/b/c"):
            with self.subTest(term=term), self.assertRaisesRegex(ValueError, "有效长度 301"):
                render(term + "文" * (301 - len(term)))
        for path in ("./src/app", "../src/app", "~/src/app", r"C:\Users\dev\dir", "plugins/hooks/main.py"):
            with self.subTest(adjacent=path):
                body = f"修改了{path}中的配置" + "文" * 293
                self.assertIn(body, render(body))
                with self.assertRaisesRegex(ValueError, "有效长度 301"):
                    render(body + "字")
        for path in ("https://example.test/a?b=1", "http://example.test/b", "file:///tmp/data",
                     r"C:\Users\dev\file.txt", "/opt/project/data", "./src/app", "../src/app",
                     "~/workspace/log", "plugins/project-memory/hooks/project_memory.py"):
            with self.subTest(path=path):
                self.assertIn(path, render(path + " " + "文" * 299))
                with self.assertRaisesRegex(ValueError, "有效长度 301"):
                    render(path + " " + "文" * 300)
        for body in ("| 结果 | " + "文" * 400 + " |", "字段 | 结果\n--- | ---\n行 | " + "文" * 400,
                     "```md\n# 示例\n## 原小节\n" + "文" * 400 + "\n```"):
            with self.subTest(body=body[:10]):
                self.assertIn(body, render(body))

    def test_read_tolerates_invalid_utf8_bytes(self):
        self.memory.mkdir(parents=True)
        (self.memory / "MEMORY.md").write_bytes("长期约定：".encode("utf-8") + b"\xff\xfe" + "有效内容".encode("utf-8"))
        self.log.write_bytes("## 10:00 日志标题\n\n".encode("utf-8") + b"\xff\xfe" + "正文记录".encode("utf-8"))
        text = self.read()
        self.assertIn("长期约定：", text)
        self.assertIn("有效内容", text)
        self.assertIn("日志标题", text)
        self.assertIn("正文记录", text)
        self.assertIn("\ufffd", text)

    def test_session_overview_shared_read_budget_older_titles_and_truncation_notice(self):
        empty_policy = self.codex("SessionStart")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("记忆概况：暂无长期笔记或日期日志。", empty_policy)
        self.assertFalse(self.memory.exists())

        self.memory.mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("约" * 3005, encoding="utf-8")
        today = date.today()
        (self.memory / f"{today}.md").write_text("## 18:10 今日短记录\n\n- 仅二十余字。\n", encoding="utf-8")
        long_previous = (
            "## 09:00 昨日上午任务\n\n- 保留在共享预算内：" + "甲" * 700 + "\n\n"
            "## 16:00 昨日下午任务\n\n- 下午详情：" + "乙" * 1300 + "\n"
        )
        self.assertGreater(len(long_previous), 1800)
        (self.memory / f"{today - timedelta(days=1)}.md").write_text(long_previous, encoding="utf-8")
        fence = "\x60" * 3
        (self.memory / f"{today - timedelta(days=3)}.md").write_text(
            f"## 10:00\n\n- 纯时间无标题\n\n{fence}md\n## 代码块伪标题\n{fence}\n\n## 14:20 更早有效任务\n\n- 内容\n",
            encoding="utf-8",
        )

        policy = self.codex("SessionStart")["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(policy.count("--workspace"), 2)
        self.assertIn("长期笔记已建立，日期日志 3 篇", policy)
        self.assertIn(f"{today} 18:10 今日短记录", policy)
        self.assertIn(f"{today - timedelta(days=1)} 16:00 昨日下午任务", policy)
        self.assertNotIn("代码块伪标题", policy)

        loaded = self.read()
        self.assertIn(hooks.SUMMARY_TRUNCATION, loaded)
        self.assertIn("09:00 昨日上午任务", loaded)
        self.assertIn("保留在共享预算内", loaded)
        self.assertIn("### 更早任务标题\n- " + f"{today - timedelta(days=3)} 14:20 更早有效任务", loaded)
        self.assertNotIn("代码块伪标题", loaded)
        self.assertNotIn("10:00\n", loaded.split("### 更早任务标题", 1)[1])

    def test_open_items_track_and_resolve_across_logs(self):
        self.memory.mkdir(parents=True)
        today = date.today()
        fence = "\x60" * 3
        (self.memory / f"{today - timedelta(days=35)}.md").write_text(
            "## 10:00 旧版本\n\n- 待办：超过三十天不计入\n", encoding="utf-8",
        )
        (self.memory / f"{today - timedelta(days=2)}.md").write_text(
            "## 11:00 发布检查\n\n"
            "- 待办：验证新会话 Hook 加载\n"
            "  - **待办**：补充归档冲突测试。\n"
            f"{fence}md\n- 待办：代码块示例不计入\n{fence}\n",
            encoding="utf-8",
        )
        policy = self.antigravity("SessionStart")["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("未完成事项 2 项", policy)
        before_done = self.read()
        open_section = before_done.split("### 未完成事项", 1)[1]
        self.assertIn("验证新会话 Hook 加载", open_section)
        self.assertIn("补充归档冲突测试。", open_section)
        self.assertNotIn("超过三十天不计入", open_section)
        self.assertNotIn("代码块示例不计入", open_section)

        self.append("## 核对完成\n\n- 已完成：验证新会话 Hook 加载。")
        after_done = self.read()
        self.assertNotIn("验证新会话 Hook 加载", after_done.split("### 未完成事项", 1)[1])
        self.assertIn("补充归档冲突测试。", after_done.split("### 未完成事项", 1)[1])

    def test_draft_replacement_while_append_waits_is_preserved(self):
        project = hooks.ProjectMemory(self.workspace)
        project.runtime.mkdir(parents=True)
        draft = project.runtime / "custom.md"
        original = project.append
        for mode in ("overwrite", "replace", "identical-replacement"):
            with self.subTest(mode=mode):
                draft.write_bytes(b"# A\nold")
                updated = b"# A\nold" if mode == "identical-replacement" else b"# B\nnew"

                def change_draft(*args):
                    if mode == "overwrite":
                        draft.write_bytes(updated)
                    else:
                        replacement = draft.with_suffix(".new")
                        replacement.write_bytes(updated)
                        replacement.replace(draft)
                    return original(*args)

                with patch.object(project, "append", side_effect=change_draft):
                    hooks.run_append(project, hooks.parse_append_args(["--file", str(draft)]))
                self.assertEqual(draft.read_bytes(), updated)
        self.assertNotIn(b"new", self.log.read_bytes())

    def test_replacement_at_cleanup_rename_is_kept(self):
        project = hooks.ProjectMemory(self.workspace)
        project.runtime.mkdir(parents=True)
        draft = project.runtime / "draft.md"
        draft.write_bytes(b"# A\nold")
        original_rename = Path.rename

        def swap_before_rename(path, target):
            path.write_bytes(b"# B\nnew")
            return original_rename(path, target)

        with patch.object(Path, "rename", swap_before_rename), patch("sys.stderr") as warning:
            hooks.run_append(project, hooks.parse_append_args(["--file", str(draft)]))
        preserved, = project.runtime.glob("saved-*.md")
        self.assertEqual(preserved.read_bytes(), b"# B\nnew")
        self.assertIn(str(preserved), str(warning.write.call_args_list[0].args[0]))
        self.assertIn(b"old", self.log.read_bytes())
        self.assertNotIn(b"new", self.log.read_bytes())

    def test_append_cleans_relative_runtime_draft_only_after_success(self):
        receipt = "e" * 32
        draft = self.memory.parent / ".hook-state" / f"{receipt}.md"
        draft.parent.mkdir(parents=True)
        relative = Path("..") / draft.relative_to(self.workspace)
        args = [sys.executable, str(SCRIPT), "append", "--file", str(relative), receipt,
                "--workspace", str(self.workspace)]
        draft.write_text("# 测试\n```py\n代码", encoding="utf-8")
        result = subprocess.run(args, cwd=self.child, capture_output=True, encoding="utf-8")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("第 2 行", result.stderr)
        self.assertTrue(draft.exists())
        self.assertFalse(self.memory.exists())
        draft.write_text("# 测试\n```py\n代码\n```", encoding="utf-8")
        subprocess.run(args, cwd=self.child, check=True, capture_output=True)
        self.assertFalse(draft.exists())
        self.assertEqual(self.log.read_text(encoding="utf-8").count(receipt), 1)

    def test_append_via_directory_link_keeps_runtime_draft(self):
        draft = self.memory.parent / ".hook-state" / "draft.md"
        draft.parent.mkdir(parents=True)
        draft.write_text("# 链接\n保留草稿", encoding="utf-8")
        self.link_directory(self.workspace / "alias", draft.parent)
        subprocess.run(
            [sys.executable, str(SCRIPT), "append", "--file", "../alias/draft.md", "--workspace", str(self.workspace)],
            cwd=self.child, check=True, capture_output=True,
        )
        self.assertTrue(draft.exists())
        self.assertIn("保留草稿", self.log.read_text(encoding="utf-8"))

    def test_append_file_and_stdin_preserve_quotes_backticks_and_clean_runtime_drafts(self):
        policy = self.antigravity("SessionStart")["injectSteps"][0]["systemMessage"]["systemMessage"]
        prompt = self.antigravity(
            "PreInvocation", invocationNum=0, initialNumSteps=1,
        )
        self.assertEqual(prompt, {})
        receipt = self.turn_receipt("antigravity:conversation")
        runtime = self.workspace / ".workbuddy" / ".hook-state"
        command_line = self.prepare_command(policy)
        draft = runtime / f"{receipt}.md"

        tricky = '## 修复导出转义\n\n- 参数 `"a b"` 与 `src/a.py`、`n、$HOME 原样保留。\n'
        draft.write_text(tricky, encoding="utf-8")
        (self.workspace / "changed.txt").write_text("work", encoding="utf-8")

        self.assertIn(str(draft), command_line)
        self.run_session_command(command_line)
        self.assertFalse(draft.exists())
        self.assertEqual(self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL"), {})
        saved = self.log.read_text(encoding="utf-8")
        self.assertIn(receipt, saved)
        self.assertIn('参数 `"a b"` 与 `src/a.py`、`n、$HOME 原样保留。', saved)

        external = self.root / "external-note.md"
        external.write_text("# 外部草稿\n- 外部草稿文件保留", encoding="utf-8")
        subprocess.run(
            [sys.executable, str(SCRIPT), "append", "--file", str(external), "--workspace", str(self.workspace)],
            cwd=self.child, check=True, capture_output=True,
        )
        self.assertTrue(external.exists())

        receipt_stdin = "c" * 32
        subprocess.run(
            [sys.executable, str(SCRIPT), "append", "--stdin", receipt_stdin, "--title", "标准输入"],
            cwd=self.workspace, input="通过 stdin 写入中文与 `反引号`".encode("utf-8"),
            check=True, capture_output=True,
        )
        saved = self.log.read_text(encoding="utf-8")
        self.assertIn("外部草稿文件保留", saved)
        self.assertIn("标准输入\n\n通过 stdin 写入中文与 `反引号`", saved)
        self.assertIn(receipt_stdin, saved)

        stale_draft = runtime / ("d" * 32 + ".md")
        named_draft = runtime / "draft-temp.md"
        stale_draft.write_text("stale", encoding="utf-8")
        named_draft.write_text("stale", encoding="utf-8")
        old = time.time() - 2 * 24 * 3600
        os.utime(stale_draft, (old, old))
        os.utime(named_draft, (old, old))
        self.codex("UserPromptSubmit", turn_id="next-turn")
        self.assertFalse(stale_draft.exists())
        self.assertFalse(named_draft.exists())

        for bad_args in (
            ["append", "--file", str(external), "--stdin"],
            ["append", "--stdin", "多余正文", "e" * 32],
            ["append", "--file", str(self.workspace)],
        ):
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), *bad_args], cwd=self.workspace, capture_output=True,
            )
            self.assertNotEqual(proc.returncode, 0)

    def test_search_matches_across_memory_and_archive_with_since_and_dash_terms(self):
        self.memory.mkdir(parents=True)
        today = date.today()
        receipt = "f" * 32
        (self.memory / "MEMORY.md").write_text("- 架构约定：保留 `--git-common-dir` 评估记录\n", encoding="utf-8")
        (self.memory / f"{today}.md").write_text(
            f"## 15:00 参数检索\n\n- 支持检索 `--git-common-dir` 与大小写 Hook\n\n<!-- project-memory-turn:{receipt} -->\n",
            encoding="utf-8",
        )
        archive = self.memory / "archive"
        archive.mkdir()
        old_day = today - timedelta(days=40)
        (archive / f"{old_day}.md").write_text("## 09:30 早期归档\n\n- 记录 `--git-common-dir` 历史讨论\n", encoding="utf-8")

        def run_search(*extra):
            return subprocess.run(
                [sys.executable, str(SCRIPT), "search", *extra, "--workspace", str(self.workspace)],
                cwd=self.child, capture_output=True, encoding="utf-8", check=True,
            ).stdout

        hit = run_search("--git-common-dir")
        self.assertIn("### MEMORY.md", hit)
        self.assertIn(f"### {today}.md", hit)
        self.assertIn("[15:00 参数检索]", hit)
        self.assertIn(f"### archive/{old_day}.md", hit)

        recent_only = run_search("--since", str(today - timedelta(days=5)), "--git-common-dir")
        self.assertIn("### MEMORY.md", recent_only)
        self.assertIn(f"### {today}.md", recent_only)
        self.assertNotIn(f"archive/{old_day}.md", recent_only)

        self.assertIn("未在项目记忆和归档中找到", run_search(receipt))

    def test_archive_moves_expired_logs_without_overwriting_existing_archives(self):
        self.memory.mkdir(parents=True)
        today = date.today()
        expired = today - timedelta(days=35)
        recent = today - timedelta(days=3)
        (self.memory / f"{expired}.md").write_bytes(b"expired raw bytes")
        (self.memory / f"{recent}.md").write_bytes(b"recent raw bytes")

        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "archive", "--workspace", str(self.workspace)],
            cwd=self.child, capture_output=True, encoding="utf-8", check=True,
        )
        self.assertIn(f"{expired}.md", proc.stdout)
        self.assertFalse((self.memory / f"{expired}.md").exists())
        self.assertEqual((self.memory / "archive" / f"{expired}.md").read_bytes(), b"expired raw bytes")
        self.assertTrue((self.memory / f"{recent}.md").exists())

        (self.memory / f"{expired}.md").write_bytes(b"conflicting bytes")
        conflict = subprocess.run(
            [sys.executable, str(SCRIPT), "archive"],
            cwd=self.workspace, capture_output=True, encoding="utf-8",
        )
        self.assertNotEqual(conflict.returncode, 0)
        self.assertEqual((self.memory / "archive" / f"{expired}.md").read_bytes(), b"expired raw bytes")
        self.assertEqual((self.memory / f"{expired}.md").read_bytes(), b"conflicting bytes")

    def test_status_reports_workspace_health_git_worktree_and_walk_limit_fails_open(self):
        def run_status(cwd=None, workspace=None):
            cmd = [sys.executable, str(SCRIPT), "status"]
            if workspace:
                cmd.extend(("--workspace", str(workspace)))
            return subprocess.run(
                cmd, cwd=cwd or self.workspace, capture_output=True, encoding="utf-8", check=True,
            ).stdout

        initial = run_status()
        self.assertIn("状态：已启用", initial)
        self.assertIn("长期笔记：未建立", initial)
        self.assertFalse((self.workspace / ".workbuddy").exists())

        for limit_patch in (
            patch.object(hooks, "WALK_ENTRY_LIMIT", 1),
            patch.object(hooks, "WALK_TIME_LIMIT", -1),
        ):
            (self.workspace / "a.txt").write_text("1", encoding="utf-8")
            (self.workspace / "b.txt").write_text("2", encoding="utf-8")
            project = hooks.ProjectMemory(self.workspace)
            state = project.state_path("walk-limit")
            with limit_patch:
                self.assertIsNone(project.fingerprint())
                project.start_turn(state, "a" * 32)
                (self.workspace / "a.txt").write_text("changed", encoding="utf-8")
                self.assertIsNone(project.finish_turn(state, project.read_state(state), True))
            self.assertFalse(state.exists())

        disabled = self.workspace / ".workbuddy" / "memory.disabled"
        disabled.parent.mkdir(parents=True, exist_ok=True)
        disabled.write_text("", encoding="utf-8")
        self.assertIn("状态：已暂停", run_status())
        disabled.unlink()

        self.git("init", "-q")
        self.assertIn("记忆目录未被忽略", run_status())
        (self.workspace / ".gitignore").write_text(".workbuddy/memory/\n", encoding="utf-8")
        self.assertIn("记忆目录已被忽略", run_status())

        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        self.git("add", ".gitignore")
        self.git("commit", "-q", "-m", "init")
        linked = self.root / "linked-worktree"
        self.git("worktree", "add", "-q", "-b", "wt", str(linked))
        self.addCleanup(lambda: subprocess.run(
            ["git", "worktree", "remove", "--force", str(linked)], cwd=self.workspace, capture_output=True,
        ))
        self.assertIn("独立 Git worktree", run_status(cwd=linked))

    def test_duplicate_receipt_preserves_unwritten_runtime_drafts(self):
        receipt = "d" * 32
        self.append("# 已存任务\n- 第一次写入", receipt)
        saved = self.log.read_bytes()
        runtime = self.memory.parent / ".hook-state"
        runtime.mkdir(exist_ok=True)
        for name in ("review.md", f"{receipt}.md"):
            with self.subTest(name=name):
                draft = runtime / name
                original = "# 另一项任务\n- 内容尚未写入".encode("utf-8-sig")
                draft.write_bytes(original)
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "append", "--file", str(draft), receipt],
                    cwd=self.workspace, check=True, capture_output=True, encoding="utf-8",
                )
                self.assertEqual(self.log.read_bytes(), saved)
                self.assertTrue(draft.exists())
                self.assertEqual(draft.read_bytes(), original)
                self.assertEqual(result.stdout.strip(), self.log.relative_to(self.workspace).as_posix())
                self.assertIn("未追加", result.stderr)
                self.assertIn("保留", result.stderr)
                # Exercise the early receipt check without an existing lock as well.
                (self.memory / ".append.lock").unlink(missing_ok=True)

    def test_search_legacy_h1_boundaries_and_fenced_headings(self):
        self.memory.mkdir(parents=True)
        self.log.write_text(
            "# 09:00 Alpha\n- apple\n# 10:00 Beta\n- orange\n"
            "~~~md\n# 示例\n~~~\n- pear\n## 11:00 Gamma\n- kiwi\n",
            encoding="utf-8",
        )
        project = hooks.ProjectMemory(self.workspace)
        for terms in (["apple", "orange"], ["pear", "kiwi"]):
            self.assertIn("未在项目记忆和归档中找到", project.search(terms))
        result = project.search(["Beta", "orange", "pear"])
        self.assertIn("[10:00 Beta]", result)
        self.assertIn("L4 - orange", result)
        self.assertIn("L8 - pear", result)

    def test_search_retains_match_in_clipped_title(self):
        self.memory.mkdir(parents=True)
        self.log.write_text(
            "## 09:00 " + "ß" * 80 + "Needle" + "文" * 80 + "\n- 摘要\n"
            "# 10:00 " + "文" * 90 + "Needle\n- 收尾\n- " + "文" * 240 + "BodyHit\n", encoding="utf-8",
        )
        result = hooks.ProjectMemory(self.workspace).search(["NEEDLE"])
        self.assertEqual(result.count("Needle"), 2)
        self.assertIn("L2 - 摘要", result)
        self.assertIn("L4 - 收尾", result)
        for title in re.findall(r"\[(.*)\]", result):
            self.assertLessEqual(len(title), 60)
            self.assertIn("…", title)
        self.assertIn("BodyHit", hooks.ProjectMemory(self.workspace).search(["bodyhit"]))

    def test_search_matches_cross_line_newest_first_bare_time_and_caps_output(self):
        self.memory.mkdir(parents=True)
        today = date.today()
        (self.memory / "MEMORY.md").write_text(
            "## 首节约定\n\n- 保留 Muse 首节记录\n\n"
            "## 次节约定\n\n- 保留 Muse 次节记录\n",
            encoding="utf-8",
        )
        (self.memory / f"{today}.md").write_text(
            "## 09:10 早间 Muse 排查\n\n"
            "- 仅在早间任务提及 EarlyOnly\n"
            "- 记录 Muse 初始现象\n\n"
            "## 10:30\n\n"
            "- 裸时间小节包含 BareTimeToken\n\n"
            "## 14:20 protofix1225 协议修复\n\n"
            "- 调整 NoisePool 缓冲并核对 protocol_muse.rs\n"
            "- 实测 RSS 内存稳定\n"
            "```md\n## 代码块内伪标题\n- Muse\n```\n\n"
            "## 15:54 下午 Muse 收尾\n\n"
            + "".join(f"- 第 {i} 行 Muse 详情\n" for i in range(1, 8))
            + "- 第 8 行包含 Muse 与 TailKeyword\n",
            encoding="utf-8",
        )
        archive = self.memory / "archive"
        archive.mkdir()
        archived_day = today - timedelta(days=45)
        (archive / f"{archived_day}.md").write_text(
            "## 08:00 归档早间\n\n- 归档 Muse 早期记录\n\n"
            "## 19:00 归档晚间\n\n- 归档 Muse 较新记录\n",
            encoding="utf-8",
        )

        def run_search(*extra):
            return subprocess.run(
                [sys.executable, str(SCRIPT), "search", *extra, "--workspace", str(self.workspace)],
                cwd=self.child, capture_output=True, encoding="utf-8", check=True,
            ).stdout

        # Cross-line heading + body AND match (case-insensitive) and cross-body-line AND match.
        heading_body = run_search("PROTOFIX1225", "noisepool")
        self.assertIn("[14:20 protofix1225 协议修复]", heading_body)
        self.assertIn("NoisePool", heading_body)
        self.assertNotIn("09:10 早间 Muse 排查", heading_body)

        body_body = run_search("protocol_muse.rs", "RSS")
        self.assertIn("[14:20 protofix1225 协议修复]", body_body)
        self.assertIn("protocol_muse.rs", body_body)
        self.assertIn("RSS", body_body)

        # Keywords split across different sections must not match.
        self.assertIn("未在项目记忆和归档中找到", run_search("EarlyOnly", "NoisePool"))

        # Heading-only match emits the first non-empty body line.
        heading_only = run_search("protofix1225", "协议修复")
        self.assertIn("[14:20 protofix1225 协议修复]", heading_only)
        self.assertIn("调整 NoisePool 缓冲", heading_only)

        # Bare-time section omits noisy [10:30] tag.
        bare = run_search("BareTimeToken")
        self.assertIn("裸时间小节包含 BareTimeToken", bare)
        self.assertNotIn("[10:30]", bare)

        # MEMORY.md keeps document order; dated and archived logs order newest-first.
        muse = run_search("Muse")
        self.assertLess(muse.index("[首节约定]"), muse.index("[次节约定]"))
        self.assertLess(muse.index("[15:54 下午 Muse 收尾]"), muse.index("[09:10 早间 Muse 排查]"))
        self.assertLess(muse.index("[19:00 归档晚间]"), muse.index("[08:00 归档早间]"))
        self.assertNotIn("代码块内伪标题", muse)

        # Per-section line cap covers all keywords even when one keyword appears after line 6.
        capped_lines = run_search("Muse", "TailKeyword")
        self.assertIn("TailKeyword", capped_lines)
        self.assertIn("本任务另有 2 行匹配", capped_lines)

        # SEARCH_CHAR_LIMIT caps total output and retains newest tasks first.
        big_day = today - timedelta(days=1)
        sections = [
            f"## {9 + i // 6:02d}:{(i % 6) * 10:02d} 大日志任务 {i:02d}\n\n"
            f"- CharCapNeedle 摘要 {'甲' * 180}\n"
            f"- CharCapNeedle 详情 {'乙' * 180}\n"
            for i in range(25)
        ]
        (self.memory / f"{big_day}.md").write_text("\n".join(sections), encoding="utf-8")
        char_capped = run_search("CharCapNeedle")
        self.assertLessEqual(len(char_capped), hooks.SEARCH_CHAR_LIMIT)
        self.assertIn("大日志任务 24", char_capped)
        self.assertNotIn("大日志任务 00", char_capped)
        self.assertIn("已按最近优先截断", char_capped)

        # SEARCH_LIMIT (40) caps section count and retains newest sections first.
        many_day = today - timedelta(days=2)
        short_sections = [
            f"## {8 + i // 6:02d}:{(i % 6) * 10:02d} 计数任务 {i:02d}\n\n- CountCapNeedle #{i:02d}\n"
            for i in range(45)
        ]
        (self.memory / f"{many_day}.md").write_text("\n".join(short_sections), encoding="utf-8")
        count_capped = run_search("CountCapNeedle")
        self.assertIn("计数任务 44", count_capped)
        self.assertIn("计数任务 05", count_capped)
        self.assertNotIn("计数任务 04", count_capped)
        self.assertIn("另有 5 处匹配未显示（已按最近优先截断）", count_capped)

    def test_todos_cli_short_id_closure_cancel_bold_and_collision_safety(self):
        def run_todos(cwd=None, workspace=None):
            cmd = [sys.executable, str(SCRIPT), "todos"]
            if workspace:
                cmd.extend(("--workspace", str(workspace)))
            return subprocess.run(
                cmd, cwd=cwd or self.workspace, capture_output=True, encoding="utf-8", check=True,
            ).stdout

        # Empty workspace reports no open todos without creating .workbuddy.
        self.assertIn("暂无未完成事项", run_todos())
        self.assertFalse((self.workspace / ".workbuddy").exists())

        self.memory.mkdir(parents=True)
        today = date.today()
        yesterday = today - timedelta(days=1)
        (self.memory / f"{today - timedelta(days=35)}.md").write_text(
            "## 10:00 过期任务\n\n- 待办：超过 30 天不展示\n", encoding="utf-8",
        )
        # Create 10 open items covering bold variants and closure modes.
        long_detail = "长说明" + "文" * 70
        (self.memory / f"{yesterday}.md").write_text(
            "## 10:00 待办汇总\n\n"
            "- **待办：整行加粗不应残留尾星号**\n"
            "- **待办：**标签加粗但保留 **尾部加粗**\n"
            "- **待办**：冒号外加粗保留 **内联强调**\n"
            "- **待办：包含 **重点** 的整行加粗**\n"
            "- 待办：用短ID附简注关闭\n"
            "- 待办：用短ID取消该项\n"
            "- 待办：用精确原文取消该项。\n"
            "- 待办：用兼容精确原文关闭\n"
            "- 待办：保留用于溢出列表验证一\n"
            f"- 待办：{long_detail}\n",
            encoding="utf-8",
        )

        # read() caps at 8 items with [<id>] and points overflow hint to todos.
        loaded = self.read()
        open_section = loaded.split("### 未完成事项（请核实是否仍需处理）\n", 1)[1]
        self.assertIn("另有 2 项未显示，可把按需读取命令中的 read 换成 todos 查看全部。", open_section)
        self.assertRegex(open_section, r"(?m)^- \[[0-9a-f]{6}\] ")

        # todos CLI lists all 10 items with [<id>] and full text, and parses bold lines cleanly.
        all_todos = run_todos(cwd=self.child, workspace=self.workspace)
        self.assertIn("共 10 项", all_todos)
        self.assertIn(long_detail, all_todos)
        self.assertNotIn("超过 30 天不展示", all_todos)
        self.assertIn("整行加粗不应残留尾星号\n", all_todos)
        self.assertNotIn("整行加粗不应残留尾星号**", all_todos)
        self.assertIn("标签加粗但保留 **尾部加粗**", all_todos)
        self.assertIn("冒号外加粗保留 **内联强调**", all_todos)
        self.assertIn("包含 **重点** 的整行加粗\n", all_todos)

        project = hooks.ProjectMemory(self.workspace)
        id_by_text = {
            text: item_id
            for item_id, _, _, text in project.open_items_with_ids(list(project.dated_logs(today)), today)
        }
        self.assertEqual(len(id_by_text), 10)
        close_note_id = id_by_text["用短ID附简注关闭"]
        cancel_id = id_by_text["用短ID取消该项"]
        bold_id = id_by_text["整行加粗不应残留尾星号"]

        # Close via short ID (+ trailing note, bracketed/uppercase), cancel via ID & exact text,
        # and close via legacy exact text.
        self.append(
            "# 销项与取消\n"
            f"- 已完成：{close_note_id} 已在本次回归验证通过\n"
            f"- 已取消：[{cancel_id.upper()}]，方案调整不再需要\n"
            "- 已取消：用精确原文取消该项\n"
            "- 已完成：用兼容精确原文关闭。\n"
            f"- **已完成：{bold_id}**\n"
            f"- 已完成：{id_by_text['保留用于溢出列表验证一']}xyz_not_boundary\n"
        )
        after_todos = run_todos()
        self.assertIn("共 5 项", after_todos)
        for closed in (
            "用短ID附简注关闭",
            "用短ID取消该项",
            "用精确原文取消该项",
            "用兼容精确原文关闭",
            "整行加粗不应残留尾星号",
        ):
            self.assertNotIn(closed, after_todos)
        # Non-boundary suffix after ID must not falsely close an item.
        self.assertIn("保留用于溢出列表验证一", after_todos)

        # Prefix collision safety: assign_todo_ids extends colliding IDs and ambiguous prefix refuses to close.
        collision_dir = self.root / "collision-ws"
        collision_mem = collision_dir / ".workbuddy" / "memory"
        collision_mem.mkdir(parents=True)
        log_path = collision_mem / f"{today}.md"
        log_path.write_text(
            "## 10:00 冲突测试\n\n"
            "- 待办：冲突项甲\n"
            "- 待办：冲突项乙\n"
            "- 待办：无冲突项\n",
            encoding="utf-8",
        )
        real_sha256 = hooks.sha256

        class FakeDigest:
            def __init__(self, hex_value):
                self._hex = hex_value

            def hexdigest(self):
                return self._hex

        def colliding_sha256(data):
            decoded = data.decode("utf-8")
            if decoded == hooks.todo_key("冲突项甲"):
                return FakeDigest("abcdef1" + "0" * 57)
            if decoded == hooks.todo_key("冲突项乙"):
                return FakeDigest("abcdef2" + "0" * 57)
            if decoded == hooks.todo_key("无冲突项"):
                return FakeDigest("1234569" + "0" * 57)
            return real_sha256(data)

        collision_project = hooks.ProjectMemory(collision_dir)
        with patch.object(hooks, "sha256", side_effect=colliding_sha256):
            items = collision_project.open_items_with_ids([(today, log_path)], today)
            ids = {text: item_id for item_id, _, _, text in items}
            self.assertEqual(ids["冲突项甲"], "abcdef1")
            self.assertEqual(ids["冲突项乙"], "abcdef2")
            self.assertEqual(ids["无冲突项"], "123456")

            # Ambiguous 6-char prefix refuses to close either colliding item.
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write("\n## 11:00 模糊销项\n\n- 已完成：abcdef\n")
            after_ambiguous = collision_project.open_items_with_ids([(today, log_path)], today)
            self.assertEqual({text for _, _, _, text in after_ambiguous}, {"冲突项甲", "冲突项乙", "无冲突项"})

            # Unique 7-char prefix closes only the matching item.
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write("\n## 12:00 精确销项\n\n- 已完成：abcdef1 已确认\n")
            after_unique = collision_project.open_items_with_ids([(today, log_path)], today)
            self.assertEqual({text for _, _, _, text in after_unique}, {"冲突项乙", "无冲突项"})

    def test_ambiguous_todo_closure_stays_ambiguous_after_expiry_and_archive(self):
        self.memory.mkdir(parents=True)
        today = date.today()
        yesterday = today - timedelta(days=1)
        old = yesterday - timedelta(days=30)
        first = self.memory / f"{old}.md"
        first.write_text("- 待办：甲\n", encoding="utf-8")
        second = self.memory / f"{yesterday}.md"
        second.write_text("- 待办：乙\n- 已完成：abcdef\n", encoding="utf-8")
        project = hooks.ProjectMemory(self.workspace)

        def remaining(day):
            return [text for _, _, text in project.open_items(project.dated_logs(day), day)]

        digests = {"甲": "abcdef1" + "0" * 57, "乙": "abcdef2" + "0" * 57}
        with patch.object(hooks, "todo_digest", side_effect=digests.__getitem__):
            self.assertEqual(remaining(yesterday), ["乙", "甲"])
            self.assertEqual(remaining(today), ["乙"])
            moved, _, warnings = project.archive(today - timedelta(days=30))
            self.assertEqual(moved, [first.name])
            self.assertEqual([item[-1] for item in warnings], ["甲"])
            self.assertEqual(remaining(today), ["乙"])
            self.assertIn("[abcdef]", project.todos())
            # A new reference today is genuinely unambiguous.
            self.log.write_text("- 已取消：abcdef\n", encoding="utf-8")
            self.assertEqual(remaining(today), [])

    def test_todo_overview_skips_id_assignment_and_large_list_has_unique_ids(self):
        self.memory.mkdir(parents=True)
        self.log.write_text("".join(f"- 待办：任务 {i}\n" for i in range(8000)), encoding="utf-8")
        project = hooks.ProjectMemory(self.workspace)
        with patch.object(hooks, "assign_todo_ids", side_effect=AssertionError("count needs no IDs")):
            self.assertIn("未完成事项 8000 项", project.overview())
            self.assertIn("未完成事项：8000 项", project.status())
        ids = re.findall(r"(?m)^- \[([a-f0-9]{6,})\]", project.todos())
        self.assertEqual(len(ids), 8000)
        self.assertEqual(len(set(ids)), 8000)

    def test_read_budget_fairness_and_omitted_recent_titles_ordering(self):
        self.memory.mkdir(parents=True)
        today = date.today()
        yesterday = today - timedelta(days=1)
        older_day = today - timedelta(days=3)
        newest_log = self.memory / f"{today}.md"
        older_log = self.memory / f"{yesterday}.md"

        # Case 1: Both logs exceed 1500 -> older never exceeds 1500; newest gets remaining shared budget,
        # and omitted titles from logs[0], logs[1], logs[2] appear newest-first in ### 更早任务标题.
        newest_log.write_text(
            "## 09:00 今日一\n\n- " + "甲" * 750 + "\n\n"
            "## 10:00 今日二\n\n- " + "乙" * 750 + "\n\n"
            "## 14:00 今日三\n\n- " + "丙" * 750 + "\n\n"
            "## 16:00 今日四\n\n- " + "丁" * 750 + "\n",
            encoding="utf-8",
        )
        older_log.write_text(
            "## 08:00 昨日一\n\n- " + "戊" * 800 + "\n\n"
            "## 11:00 昨日二\n\n- " + "己" * 800 + "\n\n"
            "## 17:00 昨日三\n\n- " + "庚" * 800 + "\n",
            encoding="utf-8",
        )
        (self.memory / f"{older_day}.md").write_text(
            "## 10:00 三天前\n\n- 内容\n", encoding="utf-8",
        )

        project = hooks.ProjectMemory(self.workspace)
        details = project.recent_previews_detail([newest_log, older_log])
        (_, new_text, new_trunc, new_omitted), (_, old_text, old_trunc, old_omitted) = details
        self.assertTrue(new_trunc)
        self.assertTrue(old_trunc)
        self.assertLessEqual(len(old_text), hooks.DAILY_CONTEXT_LIMIT)
        self.assertLessEqual(len(new_text) + len(old_text), 2 * hooks.DAILY_CONTEXT_LIMIT)
        self.assertEqual(new_omitted, ["10:00 今日二", "09:00 今日一"])
        self.assertEqual(old_omitted, ["11:00 昨日二", "08:00 昨日一"])

        loaded = self.read()
        titles_block = loaded.split("### 更早任务标题\n", 1)[1].splitlines()
        self.assertEqual(titles_block, [
            f"- {today} 10:00 今日二",
            f"- {today} 09:00 今日一",
            f"- {yesterday} 11:00 昨日二",
            f"- {yesterday} 08:00 昨日一",
            f"- {older_day} 10:00 三天前",
        ])

        # Case 2: Small older log -> newest claims older's unused budget (> 1500 chars).
        older_log.write_text("## 17:00 昨日简短\n\n- 只有二十字。\n", encoding="utf-8")
        details = project.recent_previews_detail([newest_log, older_log])
        (_, new_text, _, _), (_, old_text, old_trunc, _) = details
        self.assertFalse(old_trunc)
        self.assertGreater(len(new_text), hooks.DAILY_CONTEXT_LIMIT)
        self.assertLessEqual(len(new_text) + len(old_text), 2 * hooks.DAILY_CONTEXT_LIMIT)
        self.assertIn("10:00 今日二", new_text)
        self.assertIn("14:00 今日三", new_text)
        self.assertIn("16:00 今日四", new_text)

        # Case 3: Small newest log fitting verbatim -> older expands past 1500 to claim unused budget.
        newest_log.write_text("## 18:00 今日简短\n\n- 极短摘要。\n", encoding="utf-8")
        older_log.write_text(
            "## 08:00 昨日一\n\n- " + "戊" * 800 + "\n\n"
            "## 11:00 昨日二\n\n- " + "己" * 800 + "\n\n"
            "## 17:00 昨日三\n\n- " + "庚" * 800 + "\n",
            encoding="utf-8",
        )
        details = project.recent_previews_detail([newest_log, older_log])
        (_, new_text, new_trunc, _), (_, old_text, _, _) = details
        self.assertFalse(new_trunc)
        self.assertGreater(len(old_text), hooks.DAILY_CONTEXT_LIMIT)
        self.assertLessEqual(len(new_text) + len(old_text), 2 * hooks.DAILY_CONTEXT_LIMIT)
        self.assertIn("08:00 昨日一", old_text)
        self.assertIn("17:00 昨日三", old_text)

        # Case 4: Omitted titles + logs[2:5] exceeding OLDER_TITLE_LIMIT (16) emit overflow hint.
        newest_log.write_text(
            "".join(f"## {8 + i // 6:02d}:{(i % 6) * 10:02d} 溢出任务 {i:02d}\n\n- {'长' * 200}\n\n" for i in range(25)),
            encoding="utf-8",
        )
        overflow = self.read().split("### 更早任务标题\n", 1)[1].splitlines()
        self.assertEqual(len(overflow), hooks.OLDER_TITLE_LIMIT + 1)
        self.assertRegex(overflow[-1], r"^- 另有 \d+ 条更早任务标题未显示，可用 search 检索。$")

    def test_custom_runtime_markdown_drafts_cleaned_safely(self):
        runtime = self.workspace / ".workbuddy" / ".hook-state"
        runtime.mkdir(parents=True)

        # run_append deletes custom-named regular .md draft inside .hook-state/ only after success.
        custom = runtime / "lumavision-review-r6-20261223.md"
        custom.write_text("# 评审汇总\n```py\n未闭合", encoding="utf-8")
        failed = subprocess.run(
            [sys.executable, str(SCRIPT), "append", "--file", str(custom), "--workspace", str(self.workspace)],
            cwd=self.workspace, capture_output=True, encoding="utf-8",
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertTrue(custom.exists())

        custom.write_text("# 评审汇总\n- 合并 R6 结论。", encoding="utf-8")
        subprocess.run(
            [sys.executable, str(SCRIPT), "append", "--file", str(custom), "--workspace", str(self.workspace)],
            cwd=self.workspace, capture_output=True, encoding="utf-8", check=True,
        )
        self.assertFalse(custom.exists())
        self.assertIn("合并 R6 结论。", self.log.read_text(encoding="utf-8"))

        # run_append refuses to delete non-.md inside .hook-state/ or .md outside .hook-state/.
        non_md = runtime / "keep-note.txt"
        non_md.write_text("# 保留非MD\n- 内容保留", encoding="utf-8")
        outside_md = self.workspace / "outside-draft.md"
        outside_md.write_text("# 外部草稿\n- 外部文件不被删除", encoding="utf-8")
        for target in (non_md, outside_md):
            subprocess.run(
                [sys.executable, str(SCRIPT), "append", "--file", str(target), "--workspace", str(self.workspace)],
                cwd=self.workspace, capture_output=True, encoding="utf-8", check=True,
            )
            self.assertTrue(target.exists())

        # prune_state cleans stale custom .md under .hook-state/ while keeping fresh drafts,
        # non-.md files, and any files outside .hook-state/.
        stale_custom = runtime / "lumavision-review-r6-20261223.md"
        fresh_custom = runtime / "fresh-custom-draft.md"
        stale_txt = runtime / "notes.txt"
        stale_outside = self.workspace / "stale-outside.md"
        old = time.time() - 2 * 24 * 3600
        for path in (stale_custom, fresh_custom, stale_txt, stale_outside):
            path.write_text("draft", encoding="utf-8")
        for path in (stale_custom, stale_txt, stale_outside):
            os.utime(path, (old, old))

        # Also test symlinked .md inside .hook-state/ pointing outside when OS permits file symlinks.
        symlink_target = self.root / "linked-outside.md"
        symlink_target.write_text("# 链接目标\n- 不可删除", encoding="utf-8")
        os.utime(symlink_target, (old, old))
        symlink_draft = runtime / "linked-draft.md"
        created_symlink = False
        try:
            symlink_draft.symlink_to(symlink_target)
            created_symlink = True
        except (OSError, NotImplementedError):
            created_symlink = False

        if created_symlink:
            subprocess.run(
                [sys.executable, str(SCRIPT), "append", "--file", str(symlink_draft), "--workspace", str(self.workspace)],
                cwd=self.workspace, capture_output=True, encoding="utf-8", check=True,
            )
            self.assertTrue(symlink_draft.exists())
            self.assertTrue(symlink_target.exists())

        hooks.ProjectMemory(self.workspace).prune_state()
        self.assertFalse(stale_custom.exists())
        self.assertTrue(fresh_custom.exists())
        self.assertTrue(stale_txt.exists())
        self.assertTrue(stale_outside.exists())
        if created_symlink:
            self.assertTrue(symlink_draft.exists())
            self.assertTrue(symlink_target.exists())

    def test_actionable_hints_concise_policy_and_matching_release_manifests(self):
        # Manifests match 0.9.3 and match plugin_version().
        codex_manifest = json.loads((PACKAGE / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        ag_manifest = json.loads((PACKAGE / ".antigravity-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(codex_manifest["version"], "0.9.3")
        self.assertEqual(ag_manifest["version"], "0.9.3")
        self.assertEqual(hooks.plugin_version(), "0.9.3")

        # memory-policy.md stays concise and encodes core 0.9.3 rules.
        policy = (PACKAGE / "hooks" / "memory-policy.md").read_text(encoding="utf-8").strip()
        self.assertLessEqual(len(policy), 300)
        for phrase in (
            "todos",
            "search",
            "严禁直接编辑日期日志",
            "清除须授权并预览",
            "append --help",
            "MEMORY.md",
            "不主动暂存",
        ):
            self.assertIn(phrase, policy)

        help_text = subprocess.check_output([sys.executable, str(SCRIPT), "append", "--help"], encoding="utf-8")
        for phrase in ("已取消：", "已完成：", "3000", "300 字符", "围栏"):
            self.assertIn(phrase, help_text)

        # read() >30-day archive actionable hint includes count and steps.
        self.memory.mkdir(parents=True)
        today = date.today()
        (self.memory / f"{today - timedelta(days=35)}.md").write_text("## 10:00 旧任务一\n\n- 正文\n", encoding="utf-8")
        (self.memory / f"{today - timedelta(days=40)}.md").write_text("## 10:00 旧任务二\n\n- 正文\n", encoding="utf-8")
        loaded = self.read()
        self.assertIn(
            "有超过 30 天的工作日志（共 2 篇）：先将仍有效的结论提炼到 MEMORY.md，"
            "再把按需读取命令中的 read 换成 archive 移入 archive/。",
            loaded,
        )

        # status() .gitignore hint and tracked-file notice without modifying .gitignore.
        self.git("init", "-q")
        status_out = subprocess.run(
            [sys.executable, str(SCRIPT), "status", "--workspace", str(self.workspace)],
            cwd=self.child, capture_output=True, encoding="utf-8", check=True,
        ).stdout
        self.assertIn("Project Memory 0.9.3", status_out)
        self.assertIn("仅在本机保留时请在根 .gitignore 手动加入 `.workbuddy/memory/`", status_out)
        self.assertFalse((self.workspace / ".gitignore").exists())

        tracked_log = self.memory / f"{today}.md"
        tracked_log.write_text("## 10:00 被跟踪\n\n- 内容\n", encoding="utf-8")
        self.git("add", "--", str(tracked_log))
        tracked_status = subprocess.run(
            [sys.executable, str(SCRIPT), "status"],
            cwd=self.workspace, capture_output=True, encoding="utf-8", check=True,
        ).stdout
        self.assertIn("已有 1 个记忆文件被 Git 跟踪（需由用户自行处理）", tracked_status)

    def test_memory_line_boundary_truncation_and_overview_overflow_warning(self):
        self.memory.mkdir(parents=True)
        summary = self.memory / "MEMORY.md"
        # Multi-line MEMORY.md crossing 3000 chars mid-line truncates on the preceding newline.
        lines = [f"- 规则行 {i:03d}：{'甲' * 90}" for i in range(35)]
        content = "\n".join(lines)
        self.assertGreater(len(content), hooks.SUMMARY_LIMIT)
        summary.write_text(content, encoding="utf-8")

        loaded = self.read()
        memory_block = loaded.split("### MEMORY.md\n", 1)[1]
        body, notice = memory_block.rsplit("\n", 1)
        self.assertEqual(notice, hooks.SUMMARY_TRUNCATION)
        self.assertLessEqual(len(body), hooks.SUMMARY_LIMIT)
        # Last preserved line must be complete (not sliced mid-line).
        self.assertIn(body.splitlines()[-1], lines)

        project = hooks.ProjectMemory(self.workspace)
        overview = project.overview()
        self.assertIn(f"长期笔记超限（{len(content)}/{hooks.SUMMARY_LIMIT} 字）", overview)
        status_out = project.status()
        self.assertIn("超过 3000 字符上限，读取时会截断", status_out)

        # Single-line >3000 falls back to character slice.
        single = "单" * 3050
        summary.write_text(single, encoding="utf-8")
        loaded_single = self.read().split("### MEMORY.md\n", 1)[1]
        single_body, single_notice = loaded_single.rsplit("\n", 1)
        self.assertEqual(len(single_body), hooks.SUMMARY_LIMIT)
        self.assertEqual(single_notice, hooks.SUMMARY_TRUNCATION)

        # Within 3000 chars: no overflow warning.
        summary.write_text("- 精简约定\n", encoding="utf-8")
        self.assertNotIn("长期笔记超限", project.overview())

    def test_archive_warns_non_blocking_for_unclosed_todos_in_moved_logs(self):
        self.memory.mkdir(parents=True)
        today = date.today()
        expired = today - timedelta(days=35)
        recent = today - timedelta(days=3)
        (self.memory / f"{expired}.md").write_text(
            "## 10:00 早期规划\n\n"
            "- 待办：已在后续日志关闭的旧项\n"
            "- 待办：归档时仍未关闭的遗留项\n",
            encoding="utf-8",
        )
        (self.memory / f"{recent}.md").write_text(
            "## 14:00 近期推进\n\n"
            "- 已完成：已在后续日志关闭的旧项\n"
            "- 待办：近期仍在跟进的事项\n",
            encoding="utf-8",
        )

        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "archive", "--workspace", str(self.workspace)],
            cwd=self.child, capture_output=True, encoding="utf-8", check=True,
        )
        self.assertIn(f"已归档：{expired}.md", proc.stdout)
        self.assertFalse((self.memory / f"{expired}.md").exists())
        self.assertTrue((self.memory / "archive" / f"{expired}.md").is_file())
        self.assertTrue((self.memory / f"{recent}.md").is_file())
        self.assertIn("警告：以下归档日志包含未完成待办（共 1 项，归档未中止）：", proc.stdout)
        self.assertRegex(proc.stdout, r"- \[[0-9a-f]{6}\] " + re.escape(f"{expired} 10:00 早期规划：归档时仍未关闭的遗留项"))
        self.assertNotIn("已在后续日志关闭的旧项", proc.stdout)
        self.assertNotIn("近期仍在跟进的事项", proc.stdout)

        # Expired log with no open todos archives cleanly without warning.
        clean_expired = today - timedelta(days=40)
        (self.memory / f"{clean_expired}.md").write_text("## 09:00 已完结\n\n- 全部完成\n", encoding="utf-8")
        clean_proc = subprocess.run(
            [sys.executable, str(SCRIPT), "archive"],
            cwd=self.workspace, capture_output=True, encoding="utf-8", check=True,
        )
        self.assertIn(f"已归档：{clean_expired}.md", clean_proc.stdout)
        self.assertNotIn("警告：", clean_proc.stdout)

    def test_multi_h2_without_h1_rejected_while_single_h2_and_explicit_title_allowed(self):
        now = datetime(2026, 12, 25, 16, 0)
        # Multiple ## outside fences without # or --title raises ValueError and CLI refuses to write.
        multi_h2 = "## 任务一\n\n- 完成一\n\n## 任务二\n\n- 完成二\n"
        with self.assertRaisesRegex(ValueError, r"第 5 行出现多个二级标题（##）"):
            hooks.task_entry(multi_h2, None, now)
        failed = subprocess.run(
            [sys.executable, str(SCRIPT), "append", multi_h2],
            cwd=self.workspace, capture_output=True, encoding="utf-8",
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("多个二级标题（##）", failed.stderr)
        self.assertFalse(self.log.exists())

        # Single ## with fenced ## and ### subsections remains valid without --title.
        single_h2 = "## 单任务\n\n### 细节\n- 说明\n```md\n## 代码示例伪标题\n```\n"
        rendered = hooks.task_entry(single_h2, None, now)
        self.assertIn("## 16:00 单任务\n\n### 细节", rendered)
        self.assertIn("## 代码示例伪标题", rendered)

        # Explicit --title allows multiple ## inside body and demotes them to ###.
        with_title = hooks.task_entry(multi_h2, "主任务标题", now)
        self.assertEqual(
            with_title,
            "## 16:00 主任务标题\n\n- 完成一\n\n### 任务二\n\n- 完成二",
        )

    def test_fingerprint_deadline_propagates_to_git_aborts_mid_scan_and_streams_scandir(self):
        self.git("init", "-q")
        for i in range(600):
            (self.workspace / f"f_{i:04d}.txt").write_bytes(b"ok\n")
        self.git("add", "-A")
        project = hooks.ProjectMemory(self.workspace)

        # 1. Remaining time is passed to git_output; expired budget fails open without spawning git.
        seen_timeouts = []
        real_git_output = hooks.git_output

        def spy_git_output(cwd, *args, **kwargs):
            seen_timeouts.append(kwargs.get("timeout"))
            return real_git_output(cwd, *args, **kwargs)

        with patch.object(hooks, "git_output", side_effect=spy_git_output):
            self.assertIsNotNone(project.fingerprint())
        self.assertTrue(seen_timeouts and seen_timeouts[0] is not None and 0 < seen_timeouts[0] <= 4)

        with patch.object(hooks, "WALK_TIME_LIMIT", -1):
            self.assertIsNone(project.fingerprint())

        # 2. Deadline expiring mid-scan after git ls-files must abort cleanly (never return partial hash).
        ticks = iter([100.0, 100.1, 100.2, 200.0, 200.0, 200.0])

        def fake_monotonic():
            return next(ticks, 200.0)

        with patch.object(hooks.time, "monotonic", side_effect=fake_monotonic):
            self.assertIsNone(project.fingerprint())

        # 3. Non-Git scandir streams entries and stops immediately at WALK_ENTRY_LIMIT without materializing all entries.
        walk_root = self.root / "stream_ws"
        walk_root.mkdir()
        walk_project = hooks.ProjectMemory(walk_root)
        yielded = 0

        class FakeEntry:
            def __init__(self, idx):
                self.name = f"e_{idx}.txt"
                self.path = str(walk_root / self.name)

            def is_dir(self, follow_symlinks=False):
                return False

            def is_file(self, follow_symlinks=False):
                return True

            def stat(self, follow_symlinks=False):
                raise FileNotFoundError

        class LazyScanner:
            def __enter__(self):
                return self._gen()

            def __exit__(self, *exc):
                return False

            def _gen(self):
                nonlocal yielded
                for idx in range(10000):
                    yielded += 1
                    yield FakeEntry(idx)

        with (
            patch.object(hooks, "WALK_ENTRY_LIMIT", 5),
            patch.object(hooks.os, "scandir", return_value=LazyScanner()),
        ):
            with self.assertRaises(TimeoutError):
                list(walk_project.scanned_paths(deadline=time.monotonic() + 5))
        self.assertLessEqual(yielded, 10)

    def test_turn_state_records_scan_algo_and_fails_open_on_legacy_or_algo_mismatch(self):
        self.git("init", "-q")
        (self.workspace / "a.txt").write_bytes(b"v1\n")
        self.git("add", "a.txt")
        project = hooks.ProjectMemory(self.workspace)

        state = project.state_path("algo-check")
        project.start_turn(state, "c" * 32)
        baseline = project.read_state(state)
        self.assertEqual(baseline["mode"], "git")
        self.assertIsInstance(baseline.get("algo"), str)
        self.assertTrue(baseline["algo"])

        # Legacy 0.8.1 state without "algo" field must still parse, fail open safely, and clean state.
        legacy_state = project.state_path("legacy-081")
        project.ensure_runtime()
        legacy_payload = {"receipt": "d" * 32, "before": "0" * 64, "mode": "git", "step": None}
        legacy_state.write_text(json.dumps(legacy_payload), encoding="utf-8")
        loaded_legacy = project.read_state(legacy_state)
        self.assertIsNotNone(loaded_legacy)
        self.assertIsNone(project.finish_turn(legacy_state, loaded_legacy, True))
        self.assertFalse(legacy_state.exists())
        self.assertIn("StopScan ScanAlgoChanged", project.status())

        # Unknown future algo string must still parse in read_state, fail open with ScanAlgoChanged, and clean state.
        future_state = project.state_path("future-algo")
        future_state.write_text(json.dumps({**legacy_payload, "algo": "future-v3"}), encoding="utf-8")
        loaded_future = project.read_state(future_state)
        self.assertIsNotNone(loaded_future)
        self.assertEqual(loaded_future["algo"], "future-v3")
        self.assertIsNone(project.finish_turn(future_state, loaded_future, True))
        self.assertFalse(future_state.exists())
        self.assertIn("StopScan ScanAlgoChanged", project.status())

        # Invalid algo type or malformed string in state JSON is rejected cleanly.
        bad_state = project.state_path("bad-algo")
        bad_state.write_text(json.dumps({**legacy_payload, "algo": 123}), encoding="utf-8")
        self.assertIsNone(project.read_state(bad_state))
        bad_state.write_text(json.dumps({**legacy_payload, "algo": "bad algo\n"}), encoding="utf-8")
        self.assertIsNone(project.read_state(bad_state))

    def test_fingerprint_profile_matches_fingerprint_and_reports_native_stages(self):
        self.git("init", "-q")
        (self.workspace / "a.py").write_bytes(b"x = 1\n")
        self.git("add", "a.py")
        project = hooks.ProjectMemory(self.workspace)

        expected = project.fingerprint()
        profile = project.fingerprint_profile()
        self.assertEqual(profile["fingerprint"], expected)
        self.assertEqual(profile["scan_mode"], "git")
        for stage in ("git_probe", "listing", "path_filter", "dir_check", "file_stat", "sort_digest"):
            self.assertIn(stage, profile["stages"])
            self.assertGreaterEqual(profile["stages"][stage], 0.0)

    def test_overview_read_and_status_open_each_daily_log_at_most_once(self):
        self.memory.mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# 长期笔记\n\n- 约定：单次遍历。\n", encoding="utf-8")
        today = date.today()
        logs = []
        for offset in range(6):
            day = today - timedelta(days=offset)
            log = self.memory / f"{day}.md"
            extra = ("\n" + "- 填充内容 " + ("x" * 120)) * (25 if offset == 1 else 2)
            log.write_text(
                f"## 10:0{offset} 任务 {offset}\n\n"
                f"- 说明 {offset}{extra}\n"
                f"- 待办：跟进事项 {offset}\n\n"
                f"<!-- project-memory-turn:{'a' * 31}{offset} -->\n",
                encoding="utf-8",
            )
            logs.append(log)
        project = hooks.ProjectMemory(self.workspace)

        def count_opens(fn):
            counts = {}
            real_open = Path.open

            def counting_open(path_self, *args, **kwargs):
                if path_self.parent == self.memory and path_self.suffix == ".md":
                    counts[path_self.name] = counts.get(path_self.name, 0) + 1
                return real_open(path_self, *args, **kwargs)

            with patch.object(Path, "open", counting_open):
                result = fn()
            return result, counts

        overview_text, overview_opens = count_opens(project.overview)
        self.assertIn("未完成事项 6 项", overview_text)
        self.assertIn("任务 0", overview_text)
        for log in logs:
            self.assertEqual(overview_opens.get(log.name, 0), 1, f"overview opened {log.name} != 1: {overview_opens}")

        read_text, read_opens = count_opens(project.read_memory)
        self.assertIn("未完成事项", read_text)
        self.assertIn("更早任务标题", read_text)
        for log in logs:
            self.assertEqual(read_opens.get(log.name, 0), 1, f"read_memory opened {log.name} != 1: {read_opens}")

        status_text, status_opens = count_opens(project.status)
        self.assertIn("最近带回执的记录：", status_text)
        self.assertIn("未完成事项：6 项", status_text)
        for log in logs:
            self.assertEqual(status_opens.get(log.name, 0), 1, f"status opened {log.name} != 1: {status_opens}")

    def test_fingerprint_handles_surrogate_filenames_and_scandir_normalization_fallback(self):
        project = hooks.ProjectMemory(self.workspace)

        # 1. Surrogateescape / lone-surrogate filenames must hash cleanly without UnicodeEncodeError.
        fake_stat = os.stat(self.workspace)
        with (
            patch.object(hooks, "git_output", return_value=None),
            patch.object(
                project,
                "scanned_paths",
                return_value=iter([("bad_\udc80_name.txt", str(self.workspace / "x"), os.stat_result((
                    0o100644, 0, 0, 1, 0, 0, 12, 0, 0, 0
                )))]),
            ),
        ):
            fp = project.fingerprint()
            self.assertIsNotNone(fp)
            self.assertEqual(len(fp), 64)

        # 2. When scandir entry names differ by normalization (e.g. macOS NFC vs NFD), unmatched items fall back to lstat.
        self.git("init", "-q")
        sub = self.workspace / "sub"
        sub.mkdir()
        f1 = sub / "alpha.txt"
        f2 = sub / "cafe.txt"
        f1.write_bytes(b"v1\n")
        f2.write_bytes(b"v1\n")
        self.git("add", "-A")
        real_scandir = os.scandir

        class RenamedEntry:
            def __init__(self, wrapped, fake_name):
                self._wrapped = wrapped
                self.name = fake_name
                self.path = wrapped.path

            def stat(self, follow_symlinks=False):
                return self._wrapped.stat(follow_symlinks=follow_symlinks)

        class NormalizationMismatchScanner:
            def __init__(self, directory):
                self._dir = directory
                self._inner = real_scandir(directory)

            def __enter__(self):
                entries = list(self._inner.__enter__())
                if Path(self._dir) == sub:
                    return [
                        RenamedEntry(e, "cafe_nfd_mismatch.txt") if e.name == "cafe.txt" else e
                        for e in entries
                    ]
                return entries

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

        with patch.object(hooks.os, "scandir", side_effect=NormalizationMismatchScanner):
            before = project.fingerprint()
            f2.write_bytes(b"v2 changed content\n")
            after = project.fingerprint()
            self.assertIsNotNone(before)
            self.assertIsNotNone(after)
            self.assertNotEqual(before, after)


if __name__ == "__main__":
    unittest.main()
