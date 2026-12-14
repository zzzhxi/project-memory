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
        self.assertIn("injectSteps", self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=2))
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

    def test_codex_session_commands_pin_non_git_root_from_child(self):
        policy = self.codex("SessionStart")["hookSpecificOutput"]["additionalContext"]
        start = self.codex("UserPromptSubmit")["hookSpecificOutput"]["additionalContext"]
        receipt = RECEIPT.search(start).group()
        read, append = (line.split("：", 1)[1] for line in policy.splitlines() if "--workspace" in line)
        draft = self.memory.parent / ".hook-state" / f"{receipt}.md"
        draft.write_text("# Test\nsaved", encoding="utf-8")
        append = append.replace("<回执>", receipt)
        self.assertIn(str(draft), append)
        for command_line in (append, read):
            if os.name == "nt":
                encoded = base64.b64encode(command_line.encode("utf-16le")).decode()
                args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
            else:
                args = ["sh", "-c", command_line]
            result = subprocess.run(args, cwd=self.child, check=True, capture_output=True)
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

    def test_turn_prompt_keeps_only_receipt_and_reuses_session_command(self):
        codex_start = self.codex("SessionStart")["hookSpecificOutput"]["additionalContext"]
        antigravity_start = self.antigravity("SessionStart")["injectSteps"][0]["systemMessage"]["systemMessage"]
        for policy in (codex_start, antigravity_start):
            self.assertIn("日期日志追加命令", policy)
            command = next(line for line in policy.splitlines() if "日期日志追加命令" in line)
            self.assertIn("--file", command)
            self.assertEqual(command.count("<回执>"), 2)
            self.assertIn(str(self.memory.parent / ".hook-state" / "<回执>.md"), command)

        codex_prompt = self.codex("UserPromptSubmit")["hookSpecificOutput"]["additionalContext"]
        antigravity_prompt = self.antigravity(
            "PreInvocation", invocationNum=0, initialNumSteps=1,
        )["injectSteps"][0]["systemMessage"]["systemMessage"]
        for prompt in (codex_prompt, antigravity_prompt):
            self.assertLess(len(prompt), 100)
            for word in ("标题", "草稿", "分点"):
                self.assertIn(word, prompt)
            self.assertEqual(len(RECEIPT.findall(prompt)), 1)
            self.assertNotIn("python", prompt)
            self.assertNotIn("project_memory.py", prompt)

    def test_antigravity_stop_continues_once_and_preserves_existing_entries(self):
        self.append("已有记录", title="上轮工作")
        start = self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=4)
        message = start["injectSteps"][0]["systemMessage"]["systemMessage"]
        receipt = RECEIPT.findall(message)[-1]
        (self.workspace / "result.txt").write_text("new work", encoding="utf-8")
        self.assertEqual(self.antigravity("PreInvocation", invocationNum=1, initialNumSteps=6), {})
        self.assertEqual(self.antigravity("Stop", fullyIdle=False, terminationReason="NO_TOOL_CALL"), {})
        stop = self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL")
        self.assertEqual(stop["decision"], "continue")
        self.assertIn(receipt, stop["reason"])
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
        self.assertIn("injectSteps", next_turn)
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
        receipt = RECEIPT.findall(start["injectSteps"][0]["systemMessage"]["systemMessage"])[-1]
        (self.workspace / "result.txt").write_text("changed", encoding="utf-8")
        self.append("已经完成", receipt, title="更新结果")
        self.assertEqual(self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL"), {})

        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=12)
        (self.workspace / "partial.txt").touch()
        self.assertEqual(self.antigravity("Stop", fullyIdle=True, terminationReason="USER_CANCELED"), {})
        self.assertEqual(self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL"), {})

    def test_codex_stop_still_blocks_once_and_reads_legacy_receipts(self):
        start = self.codex("UserPromptSubmit")
        receipt = RECEIPT.findall(start["hookSpecificOutput"]["additionalContext"])[-1]
        (self.workspace / "result.txt").write_text("changed", encoding="utf-8")
        stop = self.codex("Stop")
        self.assertEqual(stop["decision"], "block")
        self.assertIn(receipt, stop["reason"])
        for word in ("标题", "草稿", "分点"):
            self.assertIn(word, stop["reason"])
        self.assertEqual(self.codex("Stop", stop_hook_active=True), {})

        self.memory.mkdir(parents=True)
        self.log.write_text(f"# Existing entry\n\n<!-- codex-turn:{receipt} -->\n", encoding="utf-8")
        self.append("duplicate", receipt)
        self.assertNotIn("duplicate", self.log.read_text(encoding="utf-8"))

    def test_append_adds_timestamped_heading_and_keeps_author_markdown(self):
        self.append("整理导出流程。  \n空表也返回列名。\n", title="空表导出")
        self.append("# 追加\n\n- 补测普通报表，列顺序正确。")
        text = self.log.read_text(encoding="utf-8")
        self.assertRegex(text, r"\A## \d{2}:\d{2} 空表导出\n\n整理导出流程。  \n空表也返回列名。\n")
        self.assertRegex(
            text,
            r"\n\n## \d{2}:\d{2} 追加\n\n- 补测普通报表，列顺序正确。\Z",
        )
        self.append("## 2026-12-09 发布到生产\n\n- 正文")
        self.assertRegex(
            self.log.read_text(encoding="utf-8"),
            r"\n\n## \d{2}:\d{2} 发布到生产\n\n- 正文\Z",
        )
        self.append("## 15:00 发布到生产\n\n- 正文")
        self.assertRegex(
            self.log.read_text(encoding="utf-8"),
            r"\n\n## \d{2}:\d{2} 发布到生产\n\n- 正文\Z",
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
        self.assertRegex(
            appended,
            r"\A\n\n## \d{2}:\d{2} 兼容性检查\n\n行内参数依然可用"
            r"\n\n## \d{2}:\d{2} 确认接口\n\n- \*\*决定\*\* 沿用旧接口。\Z",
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
        excerpt = text.split(f"### {self.log.name}\n", 1)[1]
        self.assertLessEqual(len(excerpt), 1500)
        self.assertNotIn("较早任务", excerpt)
        self.assertIn("## 修改导出\n\n- 决策：拆分验证入口", excerpt)
        self.assertIn("## 核对输出\n\n- 验证：通过\n- 后续：补文档", excerpt)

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
        text = self.read().split(f"### {self.log.name}\n", 1)[1]
        self.assertLessEqual(len(text), 1500)
        self.assertIn("## Newest", text)
        self.assertIn("result", text)
        self.assertNotIn("hidden", text)
        self.assertNotIn(receipt, text)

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
                self.assertIn("additionalContext", prompt["hookSpecificOutput"])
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
            self.assertIn("injectSteps", start_output)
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

        # Scan mode mismatch (start with git, stop with directory walk) should fail open without false positive.
        mismatch_state = project.state_path("mode-mismatch")
        project.start_turn(mismatch_state, "b" * 32)
        mismatch_baseline = project.read_state(mismatch_state)
        self.assertEqual(mismatch_baseline["mode"], "git")
        with patch.object(hooks, "git_output", return_value=None):
            self.assertIsNone(project.finish_turn(mismatch_state, mismatch_baseline, True))
        self.assertFalse(mismatch_state.exists())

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
        self.assertEqual(
            hooks.task_entry("## 兼容\n## 内容\n说明\n## 验证\n通过", None, datetime(2026, 1, 1)),
            "## 00:00 兼容\n\n### 内容\n说明\n### 验证\n通过",
        )

    def test_append_batch_validation_keeps_draft_for_retry_and_skips_partial_write(self):
        prompt = self.codex("UserPromptSubmit")["hookSpecificOutput"]["additionalContext"]
        receipt = RECEIPT.search(prompt).group()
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
        )["injectSteps"][0]["systemMessage"]["systemMessage"]
        receipt = RECEIPT.search(prompt).group()
        runtime = self.workspace / ".workbuddy" / ".hook-state"
        draft = runtime / f"{receipt}.md"
        tricky = '## 修复导出转义\n\n- 参数 `"a b"` 与 `src/a.py`、`n、$HOME 原样保留。\n'
        draft.write_text(tricky, encoding="utf-8")
        (self.workspace / "changed.txt").write_text("work", encoding="utf-8")

        _, append_line = (line.split("：", 1)[1] for line in policy.splitlines() if "--workspace" in line)
        command_line = append_line.replace("<回执>", receipt)
        self.assertIn(str(draft), command_line)
        if os.name == "nt":
            encoded = base64.b64encode(command_line.encode("utf-16le")).decode()
            args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
        else:
            args = ["sh", "-c", command_line]
        subprocess.run(args, cwd=self.child, check=True, capture_output=True)

        self.assertFalse(draft.exists())
        self.assertEqual(self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL"), {})
        saved = self.log.read_text(encoding="utf-8")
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


if __name__ == "__main__":
    unittest.main()
