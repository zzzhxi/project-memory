import json
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "plugins" / "project-memory"
SCRIPT = PACKAGE / "hooks" / "project_memory.py"
RECEIPT = re.compile(r"\b[a-f0-9]{32}\b")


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

    def append(self, note, receipt=None, workspace=None, cwd=None):
        args = [sys.executable, str(SCRIPT), "append", note]
        if receipt:
            args.append(receipt)
        if workspace:
            args.extend(("--workspace", str(workspace)))
        return subprocess.run(args, cwd=cwd or self.workspace, capture_output=True, check=True)

    def test_antigravity_and_codex_share_memory_in_the_mounted_workspace(self):
        self.memory.mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("共享长期约定", encoding="utf-8")
        self.append("- Codex 写入的结果")
        response = self.antigravity("SessionStart")
        text = response["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("共享长期约定", text)
        self.assertIn("Codex 写入的结果", text)
        self.assertFalse((self.child / ".workbuddy").exists())

        self.append("Antigravity 写入的结果", workspace=self.workspace, cwd=self.child)
        loaded = self.codex("SessionStart")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Antigravity 写入的结果", loaded)
        self.assertEqual(self.antigravity("SessionStart", cwd="", workspacePaths=[]), {})
        self.assertEqual(self.antigravity("SessionStart", cwd=str(self.root)), {})

    def test_antigravity_stop_continues_once_and_preserves_existing_entries(self):
        self.append("已有记录")
        start = self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=4)
        message = start["injectSteps"][0]["systemMessage"]["systemMessage"]
        receipt = RECEIPT.findall(message)[-1]
        (self.workspace / "result.txt").write_text("new work", encoding="utf-8")
        self.assertEqual(self.antigravity("PreInvocation", invocationNum=1, initialNumSteps=6), {})
        self.assertEqual(self.antigravity("Stop", fullyIdle=False, terminationReason="NO_TOOL_CALL"), {})
        stop = self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL")
        self.assertEqual(stop["decision"], "continue")
        self.assertIn(receipt, stop["reason"])
        self.append("补记", receipt, self.workspace, self.child)
        self.append("补记", receipt, self.workspace, self.child)
        self.antigravity("PreInvocation", invocationNum=2, initialNumSteps=7)
        self.assertEqual(self.antigravity(
            "Stop", fullyIdle=True, continuationActive=True, terminationReason="NO_TOOL_CALL",
        ), {})
        log = self.log.read_text(encoding="utf-8")
        self.assertIn("已有记录", log)
        self.assertEqual(log.count("补记"), 1)
        self.assertNotIn(receipt, str(self.antigravity("SessionStart")))

    def test_antigravity_allows_read_only_logged_and_cancelled_turns(self):
        self.antigravity("PreInvocation", invocationNum=0, initialNumSteps=1)
        self.assertEqual(self.antigravity("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL"), {})
        self.assertFalse(self.log.exists())

        start = self.antigravity("PreInvocation", invocationNum=9, initialNumSteps=4)
        receipt = RECEIPT.findall(start["injectSteps"][0]["systemMessage"]["systemMessage"])[-1]
        (self.workspace / "result.txt").write_text("changed", encoding="utf-8")
        self.append("已经完成", receipt)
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
        self.assertEqual(self.codex("Stop", stop_hook_active=True), {})

        self.memory.mkdir(parents=True)
        self.log.write_text(f"# Existing entry\n\n<!-- codex-turn:{receipt} -->\n", encoding="utf-8")
        self.append("duplicate", receipt)
        self.assertNotIn("duplicate", self.log.read_text(encoding="utf-8"))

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
        config_path.write_text(json.dumps(config), encoding="utf-8")
        subprocess.run(installer, check=True, capture_output=True)
        self.assertIs(json.loads(config_path.read_text())["project-memory"]["enabled"], False)


if __name__ == "__main__":
    unittest.main()
