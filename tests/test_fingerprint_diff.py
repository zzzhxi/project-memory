import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
CANDIDATE_SCRIPT = REPO / "plugins" / "project-memory" / "hooks" / "project_memory.py"
RECEIPT_RE = re.compile(r"^[a-f0-9]{32}$")
DIAGNOSTIC_TAIL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2} (.+)$")


def load_module(script_path: Path, tag: str):
    resolved = Path(script_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Script not found: {resolved}")
    name = f"pm_diff_{tag}_{hashlib.sha256(str(resolved).encode('utf-8')).hexdigest()[:12]}"
    spec = importlib.util.spec_from_file_location(name, resolved)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_git(cwd: Path, *args: str) -> bytes:
    env = {
        **os.environ,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_AUTHOR_NAME": "Diff Test",
        "GIT_AUTHOR_EMAIL": "diff@example.invalid",
        "GIT_COMMITTER_NAME": "Diff Test",
        "GIT_COMMITTER_EMAIL": "diff@example.invalid",
    }
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        check=True,
        env=env,
    ).stdout


def write_and_advance_mtime(path: Path, content: bytes, delta_ns: int = 2_000_000_000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    prev_mtime = path.stat().st_mtime_ns if path.exists() else None
    path.write_bytes(content)
    if prev_mtime is not None:
        new_mtime = max(path.stat().st_mtime_ns, prev_mtime + delta_ns)
        os.utime(path, ns=(new_mtime, new_mtime))


def init_git_workspace(ws: Path) -> None:
    ws.mkdir(parents=True, exist_ok=True)
    (ws / ".gitignore").write_text("build/\n*.tmp\n", encoding="ascii")
    (ws / "src").mkdir(exist_ok=True)
    (ws / "src" / "app.py").write_bytes(b"print('v1')\n")
    (ws / "src" / "util.py").write_bytes(b"VALUE = 1\n")
    run_git(ws, "init", "-q")
    run_git(ws, "config", "core.autocrlf", "false")
    run_git(ws, "add", "-A")
    run_git(ws, "commit", "-q", "--no-verify", "-m", "initial")


def read_fail_open_reason(ws: Path) -> str | None:
    diag = ws / ".workbuddy" / ".hook-state" / "last-error.txt"
    if not diag.is_file():
        return None
    line = diag.read_text(encoding="ascii", errors="replace").strip()
    match = DIAGNOSTIC_TAIL_RE.fullmatch(line)
    return match.group(1) if match else line


def execute_turn(mod, ws: Path, host: str, operation, *, stop_patch=None, start_patch=None) -> dict:
    """Execute one full host turn lifecycle and return normalized comparison fields."""
    if host == "codex":
        start_event = {
            "hook_event_name": "UserPromptSubmit",
            "cwd": str(ws),
            "session_id": "diff-session",
            "turn_id": "diff-turn-1",
        }
        stop_first_event = {
            "hook_event_name": "Stop",
            "cwd": str(ws),
            "session_id": "diff-session",
            "turn_id": "diff-turn-1",
            "stop_hook_active": False,
        }
        stop_second_event = {
            **stop_first_event,
            "stop_hook_active": True,
        }
        state_key = "diff-session"
    elif host == "antigravity":
        start_event = {
            "hookEventName": "PreInvocation",
            "cwd": str(ws),
            "workspacePaths": [str(ws)],
            "conversationId": "diff-conv",
            "invocationNum": 0,
            "initialNumSteps": 1,
        }
        stop_first_event = {
            "hookEventName": "Stop",
            "cwd": str(ws),
            "workspacePaths": [str(ws)],
            "conversationId": "diff-conv",
            "fullyIdle": True,
            "continuationActive": False,
            "terminationReason": "NO_TOOL_CALL",
        }
        stop_second_event = {
            **stop_first_event,
            "continuationActive": True,
        }
        state_key = "antigravity:diff-conv"
    else:
        raise ValueError(f"Unsupported host: {host}")

    if start_patch is not None:
        with start_patch(mod):
            mod.handle_hook(start_event)
    else:
        mod.handle_hook(start_event)

    project = mod.ProjectMemory(ws)
    state_file = project.state_path(state_key)
    saved_state = project.read_state(state_file) if state_file else None
    receipt = saved_state["receipt"] if saved_state else None

    operation(ws)

    if stop_patch is not None:
        with stop_patch(mod):
            first_stop = mod.handle_hook(stop_first_event)
    else:
        first_stop = mod.handle_hook(stop_first_event)

    second_stop = mod.handle_hook(stop_second_event)
    state_cleaned = state_file is None or (
        not state_file.exists() and not state_file.with_suffix(".backup").exists()
    )
    return {
        "host": host,
        "change_detected": bool(first_stop),
        "decision": first_stop.get("decision") if first_stop else None,
        "receipt_valid": bool(receipt and RECEIPT_RE.fullmatch(receipt)),
        "receipt_in_prompt": bool(first_stop and receipt and receipt in first_stop.get("reason", "")),
        "reminder_count": int(bool(first_stop)) + int(bool(second_stop)),
        "fail_open_reason": read_fail_open_reason(ws),
        "state_cleaned": state_cleaned,
    }


class FingerprintDifferentialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("git") is None:
            raise unittest.SkipTest("Git is required for fingerprint differential tests")
        cls.candidate = load_module(CANDIDATE_SCRIPT, "candidate")
        baseline_env = os.environ.get("PM_BASELINE")
        if baseline_env:
            cls.baseline = load_module(Path(baseline_env), "baseline")
        else:
            if os.environ.get("PM_REQUIRE_BASELINE") == "1":
                raise RuntimeError("PM_REQUIRE_BASELINE=1 is set but PM_BASELINE is not provided.")
            warnings.warn(
                "PM_BASELINE is not set; FingerprintDifferentialTests is running candidate-only contract checks without B1 differential comparison.",
                UserWarning,
                stacklevel=2,
            )
            cls.baseline = None

    def assert_scenario(
        self,
        setup_fn,
        operation_fn,
        *,
        expected_change: bool,
        expected_fail_open: str | None = None,
        start_patch=None,
        stop_patch=None,
    ):
        for host in ("codex", "antigravity"):
            with self.subTest(host=host):
                with tempfile.TemporaryDirectory(prefix="pm_diff_") as tmp:
                    tmp_root = Path(tmp).resolve()
                    cand_ws = tmp_root / "candidate"
                    setup_fn(cand_ws)
                    cand_result = execute_turn(
                        self.candidate,
                        cand_ws,
                        host,
                        operation_fn,
                        start_patch=start_patch,
                        stop_patch=stop_patch,
                    )

                    expected_decision = ("block" if host == "codex" else "continue") if expected_change else None
                    self.assertEqual(cand_result["change_detected"], expected_change, cand_result)
                    self.assertEqual(cand_result["decision"], expected_decision, cand_result)
                    self.assertTrue(cand_result["receipt_valid"], cand_result)
                    self.assertEqual(cand_result["receipt_in_prompt"], expected_change, cand_result)
                    self.assertEqual(cand_result["reminder_count"], 1 if expected_change else 0, cand_result)
                    self.assertEqual(cand_result["fail_open_reason"], expected_fail_open, cand_result)
                    self.assertTrue(cand_result["state_cleaned"], cand_result)

                    if self.baseline is not None:
                        base_ws = tmp_root / "baseline"
                        setup_fn(base_ws)
                        base_result = execute_turn(
                            self.baseline,
                            base_ws,
                            host,
                            operation_fn,
                            start_patch=start_patch,
                            stop_patch=stop_patch,
                        )
                        self.assertEqual(
                            cand_result,
                            base_result,
                            f"Differential mismatch vs PM_BASELINE on host={host}",
                        )

    def test_fingerprint_diff_dirty_tracked_file_re_edited(self):
        def setup(ws: Path):
            init_git_workspace(ws)
            write_and_advance_mtime(ws / "src" / "app.py", b"print('v2 dirty before turn')\n")

        def op(ws: Path):
            write_and_advance_mtime(ws / "src" / "app.py", b"print('v3 edited again during turn')\n")

        self.assert_scenario(setup, op, expected_change=True)

    def test_fingerprint_diff_clean_tracked_file_regular_edit(self):
        self.assert_scenario(
            init_git_workspace,
            lambda ws: write_and_advance_mtime(ws / "src" / "app.py", b"print('regular unstaged edit')\n"),
            expected_change=True,
        )

    def test_fingerprint_diff_clean_file_edited_and_staged(self):
        def op(ws: Path):
            write_and_advance_mtime(ws / "src" / "app.py", b"print('edited and staged')\n")
            run_git(ws, "add", "src/app.py")

        self.assert_scenario(init_git_workspace, op, expected_change=True)

    def test_fingerprint_diff_dirty_staged_then_reverted_to_head(self):
        def setup(ws: Path):
            init_git_workspace(ws)
            write_and_advance_mtime(ws / "src" / "app.py", b"print('dirty staged before revert')\n")
            run_git(ws, "add", "src/app.py")

        def op(ws: Path):
            # Working tree changes back to HEAD while index still holds the staged edit.
            run_git(ws, "checkout", "HEAD", "--", "src/app.py")

        self.assert_scenario(setup, op, expected_change=True)

    def test_fingerprint_diff_switch_to_different_content_branch(self):
        def setup(ws: Path):
            init_git_workspace(ws)
            run_git(ws, "checkout", "-q", "-b", "other-content")
            write_and_advance_mtime(ws / "src" / "app.py", b"print('different branch content')\n")
            run_git(ws, "add", "src/app.py")
            run_git(ws, "commit", "-q", "--no-verify", "-m", "other branch commit")
            run_git(ws, "checkout", "-q", "-")

        self.assert_scenario(
            setup,
            lambda ws: run_git(ws, "checkout", "-q", "other-content"),
            expected_change=True,
        )

    def test_fingerprint_diff_edit_and_commit_restores_clean_tree(self):
        def setup(ws: Path):
            init_git_workspace(ws)

        def op(ws: Path):
            write_and_advance_mtime(ws / "src" / "app.py", b"print('v2 committed during turn')\n")
            run_git(ws, "add", "src/app.py")
            run_git(ws, "commit", "-q", "--no-verify", "-m", "commit fix")
            self.assertEqual(run_git(ws, "status", "--porcelain"), b"")

        self.assert_scenario(setup, op, expected_change=True)

    def test_fingerprint_diff_revert_dirty_file_restores_clean_tree(self):
        def setup(ws: Path):
            init_git_workspace(ws)
            write_and_advance_mtime(ws / "src" / "app.py", b"print('dirty before turn')\n")

        def op(ws: Path):
            run_git(ws, "checkout", "--", "src/app.py")
            self.assertEqual(run_git(ws, "status", "--porcelain"), b"")

        self.assert_scenario(setup, op, expected_change=True)

    def test_fingerprint_diff_untracked_file_re_edited(self):
        def setup(ws: Path):
            init_git_workspace(ws)
            write_and_advance_mtime(ws / "notes.txt", b"draft v1\n")

        def op(ws: Path):
            write_and_advance_mtime(ws / "notes.txt", b"draft v2 updated during turn\n")

        self.assert_scenario(setup, op, expected_change=True)

    def test_fingerprint_diff_staging_only_change_does_not_trigger(self):
        def setup(ws: Path):
            init_git_workspace(ws)
            write_and_advance_mtime(ws / "src" / "app.py", b"print('already dirty before turn')\n")

        def op(ws: Path):
            run_git(ws, "add", "src/app.py")

        self.assert_scenario(setup, op, expected_change=False)

    def test_fingerprint_diff_switch_to_identical_content_branch_does_not_trigger(self):
        def setup(ws: Path):
            init_git_workspace(ws)
            run_git(ws, "branch", "same-commit")
            run_git(ws, "checkout", "-q", "-b", "empty-commit-branch")
            run_git(ws, "commit", "-q", "--no-verify", "--allow-empty", "-m", "empty tree identical")
            run_git(ws, "checkout", "-q", "same-commit")

        for branch in ("same-commit", "empty-commit-branch"):
            with self.subTest(target_branch=branch):
                self.assert_scenario(
                    setup,
                    lambda ws, target=branch: run_git(ws, "checkout", "-q", target),
                    expected_change=False,
                )

    def test_fingerprint_diff_add_delete_rename_and_noop(self):
        self.assert_scenario(
            init_git_workspace,
            lambda ws: write_and_advance_mtime(ws / "src" / "added.py", b"NEW = 1\n"),
            expected_change=True,
        )
        self.assert_scenario(
            init_git_workspace,
            lambda ws: (ws / "src" / "util.py").unlink(),
            expected_change=True,
        )
        self.assert_scenario(
            init_git_workspace,
            lambda ws: run_git(ws, "mv", "src/util.py", "src/util_renamed.py"),
            expected_change=True,
        )
        self.assert_scenario(
            init_git_workspace,
            lambda ws: None,
            expected_change=False,
        )

    def test_fingerprint_diff_ignored_cache_and_memory_changes_do_not_trigger(self):
        def op(ws: Path):
            write_and_advance_mtime(ws / "build" / "out.tmp", b"ignored artifact\n")
            write_and_advance_mtime(ws / "__pycache__" / "app.cpython-313.pyc", b"\x00\x01")
            write_and_advance_mtime(ws / ".workbuddy" / "memory" / "2026-12-31.md", b"## 10:00 note\n\nok\n")

        self.assert_scenario(init_git_workspace, op, expected_change=False)

    def test_fingerprint_diff_non_git_workspace_changes_and_exclusions(self):
        def setup(ws: Path):
            (ws / "pkg").mkdir(parents=True, exist_ok=True)
            (ws / "pkg" / "a.py").write_bytes(b"a = 1\n")

        self.assert_scenario(
            setup,
            lambda ws: write_and_advance_mtime(ws / "pkg" / "a.py", b"a = 2\n"),
            expected_change=True,
        )
        self.assert_scenario(
            setup,
            lambda ws: (
                write_and_advance_mtime(ws / "__pycache__" / "a.pyc", b"cache"),
                write_and_advance_mtime(ws / ".venv" / "lib.py", b"venv"),
            ),
            expected_change=False,
        )

    def test_fingerprint_diff_fail_open_reasons_match_baseline(self):
        def make_ls_files_override(return_value):
            def patcher(mod):
                real_git_output = mod.git_output

                def wrapped(cwd, *args, **kwargs):
                    if args and args[0] == "ls-files":
                        return return_value(mod)
                    return real_git_output(cwd, *args, **kwargs)

                return patch.object(mod, "git_output", side_effect=wrapped)

            return patcher

        # 1. Baseline Git timeout -> Baseline ScanLimit
        self.assert_scenario(
            init_git_workspace,
            lambda ws: write_and_advance_mtime(ws / "src" / "app.py", b"changed\n"),
            expected_change=False,
            expected_fail_open="Baseline ScanLimit",
            start_patch=make_ls_files_override(lambda mod: mod.GIT_TIMEOUT),
        )

        # 2. StopScan Git timeout -> StopScan ScanLimit
        self.assert_scenario(
            init_git_workspace,
            lambda ws: write_and_advance_mtime(ws / "src" / "app.py", b"changed\n"),
            expected_change=False,
            expected_fail_open="StopScan ScanLimit",
            stop_patch=make_ls_files_override(lambda mod: mod.GIT_TIMEOUT),
        )

        # 3. Scan mode changed (git at start, walk at stop) -> StopScan ScanModeChanged
        self.assert_scenario(
            init_git_workspace,
            lambda ws: write_and_advance_mtime(ws / "src" / "app.py", b"changed\n"),
            expected_change=False,
            expected_fail_open="StopScan ScanModeChanged",
            stop_patch=make_ls_files_override(lambda mod: None),
        )

        # 4. Non-Git walk entry limit exceeded during StopScan -> StopScan ScanLimit
        def setup_walk(ws: Path):
            ws.mkdir(parents=True, exist_ok=True)
            for i in range(5):
                (ws / f"f{i}.txt").write_bytes(b"x")

        self.assert_scenario(
            setup_walk,
            lambda ws: write_and_advance_mtime(ws / "f0.txt", b"changed"),
            expected_change=False,
            expected_fail_open="StopScan ScanLimit",
            stop_patch=lambda mod: patch.object(mod, "WALK_ENTRY_LIMIT", 2),
        )

    def test_fingerprint_diff_harness_catches_status_only_regression(self):
        """Prove the differential harness catches both false negatives and false positives."""
        def naive_status_fingerprint(project_self):
            out = self.candidate.git_output(project_self.root, "status", "--porcelain")
            project_self._last_scan_mode = "git"
            return hashlib.sha256(out or b"").hexdigest()

        with tempfile.TemporaryDirectory(prefix="pm_diff_meta_") as tmp:
            ws = Path(tmp).resolve() / "repo"
            init_git_workspace(ws)
            write_and_advance_mtime(ws / "src" / "app.py", b"dirty before\n")
            with patch.object(self.candidate.ProjectMemory, "fingerprint", naive_status_fingerprint):
                # Re-editing an already dirty file is missed by naive git status
                reedit = execute_turn(
                    self.candidate,
                    ws,
                    "codex",
                    lambda p: write_and_advance_mtime(p / "src" / "app.py", b"dirty edited again\n"),
                )
                self.assertFalse(reedit["change_detected"])

                # Staging-only falsely triggers naive git status
                stage_only = execute_turn(
                    self.candidate,
                    ws,
                    "codex",
                    lambda p: run_git(p, "add", "src/app.py"),
                )
                self.assertTrue(stage_only["change_detected"])


if __name__ == "__main__":
    unittest.main()
