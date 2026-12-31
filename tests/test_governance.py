import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock


REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "plugins" / "project-memory"
SCRIPT = PACKAGE / "hooks" / "project_memory.py"


def load_hooks():
    spec = importlib.util.spec_from_file_location("pm_gov_hooks", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hooks = load_hooks()


class ProjectMemoryGovernanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.memory = self.workspace / ".workbuddy" / "memory"
        self.runtime = self.workspace / ".workbuddy" / ".hook-state"

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, *args, check=False, env_extra=None, cwd=None):
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            cwd=cwd or self.workspace,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=check,
        )

    def git(self, *args):
        subprocess.run(
            ["git", *args],
            cwd=self.workspace,
            capture_output=True,
            check=True,
        )

    def write_log(self, rel_path: str, content: str):
        target = self.memory / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def test_g1_governance_parser_transitions_diagnostics_and_replay_invariance(self):
        today = date(2026, 12, 31)
        # Task A (old Python 3.10), Task B (Python 3.13 supersedes A), Task C & D (cycle),
        # Task E (same title as A, untouched because events use exact ID), fenced & malformed events.
        self.write_log(
            "2026-12-01.md",
            "## 09:00 Python 版本约定\n\n"
            "- 类型：约定\n"
            "- 统一使用 Python 3.10 运行后端脚本。\n\n"
            "<!-- project-memory-task:t_aaaaaaaaaaaa -->\n\n"
            "## 10:00 Python 版本约定\n\n"
            "- 同标题无关记录：验证本地虚拟环境目录结构。\n\n"
            "<!-- project-memory-task:t_eeeeeeeeeeee -->\n\n"
            "## 11:00 缓存策略 A\n\n"
            "- 类型：决策\n"
            "- 采用本地 LRU 缓存。\n"
            "- 治理：替代 t_dddddddddddd｜依据：尝试回指后续节点形成环\n\n"
            "<!-- project-memory-task:t_cccccccccccc -->\n",
        )
        self.write_log(
            "2026-12-10.md",
            "## 14:00 升级 Python 运行时到 3.13\n\n"
            "- 类型：约定\n"
            "- 统一升级到 Python 3.13，替代旧版本要求。\n"
            "- 治理：替代 t_aaaaaaaaaaaa｜依据：升级为 Python 3.13\n"
            "- 治理：替代 t_aaaaaaaaaaaa｜依据：升级为 Python 3.13\n"
            "- 治理：引用 t_eeeeeeeeeeee｜依据：保留虚拟环境检查说明\n"
            "- 治理：替代 t_999999999999｜依据：目标不存在\n"
            "- 治理：替代 t_bbbbbbbbbbbb｜依据：自引用非法\n"
            "- 治理：未知操作 t_aaaaaaaaaaaa｜依据：非法事件\n"
            "普通正文提到治理二字但不符合前缀，不应产生诊断。\n\n"
            "```markdown\n"
            "- 治理：停用 t_bbbbbbbbbbbb｜依据：围栏内示例不得生效\n"
            "```\n\n"
            "<!-- project-memory-task:t_bbbbbbbbbbbb -->\n\n"
            "## 15:00 缓存策略 B\n\n"
            "- 类型：决策\n"
            "- 改为分片缓存。\n"
            "- 治理：替代 t_cccccccccccc｜依据：分片替代 LRU\n\n"
            "<!-- project-memory-task:t_dddddddddddd -->\n",
        )

        gov = hooks._load_memory_governance()
        self.assertIsNotNone(gov)
        project = hooks.ProjectMemory(self.workspace)
        state1 = gov.evaluate_governance(project, hooks, today=today, use_index=False)

        # A is superseded by B; B is active & supersedes A; E (same title!) remains active & referenced.
        self.assertEqual(state1["tasks"]["t_aaaaaaaaaaaa"]["status"], "superseded")
        self.assertEqual(state1["tasks"]["t_aaaaaaaaaaaa"]["superseded_by"], "t_bbbbbbbbbbbb")
        self.assertEqual(state1["tasks"]["t_bbbbbbbbbbbb"]["status"], "active")
        self.assertIn("t_aaaaaaaaaaaa", state1["tasks"]["t_bbbbbbbbbbbb"]["supersedes"])
        self.assertEqual(state1["tasks"]["t_eeeeeeeeeeee"]["status"], "active")
        self.assertEqual(state1["tasks"]["t_aaaaaaaaaaaa"]["type"], "convention")

        # Diagnostics captured without silently corrupting other tasks.
        diag_codes = {d["code"] for d in state1["diagnostics"]}
        self.assertIn("duplicate_event", diag_codes)
        self.assertIn("missing_target", diag_codes)
        self.assertIn("self_reference", diag_codes)
        self.assertIn("invalid_event", diag_codes)
        self.assertIn("supersede_cycle", diag_codes)
        # Cycle did not hide both C and D: at least one active tip remains.
        self.assertIn("active", {state1["tasks"]["t_cccccccccccc"]["status"], state1["tasks"]["t_dddddddddddd"]["status"]})

        # Archive 2026-12-01.md, rebuild index, drop index, re-evaluate -> identical governance status!
        (self.memory / "archive").mkdir()
        (self.memory / "2026-12-01.md").rename(self.memory / "archive" / "2026-12-01.md")
        project.reindex()
        state_indexed = gov.evaluate_governance(project, hooks, today=today, use_index=True)
        (self.runtime / "index.sqlite3").unlink()
        state_replayed = gov.evaluate_governance(project, hooks, today=today, use_index=False)

        for tid in ("t_aaaaaaaaaaaa", "t_bbbbbbbbbbbb", "t_cccccccccccc", "t_dddddddddddd", "t_eeeeeeeeeeee"):
            self.assertEqual(state1["tasks"][tid]["status"], state_indexed["tasks"][tid]["status"])
            self.assertEqual(state1["tasks"][tid]["superseded_by"], state_indexed["tasks"][tid]["superseded_by"])
            self.assertEqual(state1["tasks"][tid]["status"], state_replayed["tasks"][tid]["status"])

    def test_g2_recall_expand_search_conflicts_and_readonly_suggestions(self):
        today = date.today()
        old_day = today - timedelta(days=35)
        recent_day = today - timedelta(days=2)

        # Case 1: Explicit supersede (Python 3.10 -> Python 3.13)
        self.write_log(
            f"{old_day}.md",
            "## 10:00 项目 Python 版本约定\n\n"
            "- 类型：约定\n"
            "- 约定：后端统一使用 Python 3.10。\n"
            "- 待办：核对超过 30 天的旧依赖清单\n\n"
            "<!-- project-memory-task:t_101010101010 -->\n",
        )
        self.write_log(
            f"{recent_day}.md",
            "## 11:00 更新 Python 运行时约定为 3.13\n\n"
            "- 类型：约定\n"
            "- 约定：后端统一使用 Python 3.13。\n"
            "- 治理：替代 t_101010101010｜依据：Python 3.13 性能与类型特性更完善\n\n"
            "<!-- project-memory-task:t_131313131313 -->\n\n"
            "## 12:00 数据库端口约定\n\n"
            "- 类型：约定\n"
            "- 约定：PostgreSQL 14 作为主库版本。\n\n"
            "<!-- project-memory-task:t_141414141414 -->\n\n"
            "## 13:00 数据库端口约定\n\n"
            "- 类型：约定\n"
            "- 约定：PostgreSQL 16 作为主库版本。\n\n"
            "<!-- project-memory-task:t_161616161616 -->\n",
        )
        # Oversized MEMORY.md for curation suggestions
        self.write_log("MEMORY.md", "# 长期笔记\n\n" + ("- 约定行：" + "甲" * 90 + "\n") * 36)

        # Default recall for Python convention returns active Python 3.13 and shows superseded source, NOT 3.10.
        res_default = self.run_cli("recall", "Python 版本约定", "--json", check=True)
        payload_default = json.loads(res_default.stdout)
        ids_default = [r["task_id"] for r in payload_default["results"]]
        self.assertIn("t_131313131313", ids_default)
        self.assertNotIn("t_101010101010", ids_default)
        py_hit = next(r for r in payload_default["results"] if r["task_id"] == "t_131313131313")
        self.assertEqual(py_hit["governance"]["status"], "active")
        self.assertIn("t_101010101010", py_hit["governance"]["supersedes"])

        # Recall with --include-history shows both Python 3.13 and superseded Python 3.10 with timeline.
        res_hist = self.run_cli("recall", "Python 版本约定", "--include-history", "--json", check=True)
        payload_hist = json.loads(res_hist.stdout)
        ids_hist = [r["task_id"] for r in payload_hist["results"]]
        self.assertIn("t_131313131313", ids_hist)
        self.assertIn("t_101010101010", ids_hist)
        old_hit = next(r for r in payload_hist["results"] if r["task_id"] == "t_101010101010")
        self.assertEqual(old_hit["governance"]["status"], "superseded")
        self.assertEqual(old_hit["governance"]["superseded_by"], "t_131313131313")

        # Contradictory PostgreSQL 14 vs 16 with NO explicit supersede -> BOTH marked needs_review!
        res_conflict = self.run_cli("recall", "PostgreSQL 主库版本约定", "--json", check=True)
        payload_conflict = json.loads(res_conflict.stdout)
        by_id = {r["task_id"]: r for r in payload_conflict["results"]}
        self.assertIn("t_141414141414", by_id)
        self.assertIn("t_161616161616", by_id)
        self.assertEqual(by_id["t_141414141414"]["governance"]["status"], "needs_review")
        self.assertEqual(by_id["t_161616161616"]["governance"]["status"], "needs_review")
        self.assertIn("t_161616161616", by_id["t_141414141414"]["governance"]["conflict_with"])

        # Dual-path parity: indexed vs --no-index match identically.
        res_noindex = self.run_cli("recall", "Python 版本约定", "--no-index", "--json", check=True)
        self.assertEqual(
            [r["task_id"] for r in json.loads(res_noindex.stdout)["results"]],
            ids_default,
        )

        # expand shows governance metadata clearly; search still returns historical Python 3.10 verbatim!
        exp_old = self.run_cli("expand", "t_101010101010", check=True).stdout
        self.assertIn("已替代", exp_old)
        self.assertIn("t_131313131313", exp_old)
        search_old = self.run_cli("search", "Python", "3.10", check=True).stdout
        self.assertIn("Python 3.10", search_old)

        # Read-only curation suggestions detect conflicts, summary overflow, stale >30d logs, mergeable titles.
        before_files = sorted(p.relative_to(self.workspace).as_posix() for p in self.workspace.rglob("*"))
        sug_res = self.run_cli("govern", "suggest", "--json", check=True)
        sug = json.loads(sug_res.stdout)
        self.assertTrue(sug["conflicts"])
        self.assertTrue(sug["summary_overflow"])
        self.assertTrue(sug["stale_logs"])
        self.assertTrue(sug["merge_candidates"])
        after_files = sorted(p.relative_to(self.workspace).as_posix() for p in self.workspace.rglob("*"))
        self.assertEqual(before_files, after_files)

    def test_g3_govern_preview_apply_suppress_restore_and_reject_fuzzy(self):
        today = date.today()
        self.write_log(
            f"{today}.md",
            "## 09:00 旧部署端口说明\n\n"
            "- 类型：约定\n"
            "- 测试环境端口使用 8080。\n\n"
            "<!-- project-memory-task:t_222222222222 -->\n",
        )

        # Reject fuzzy title and prefix IDs.
        bad_fuzzy = self.run_cli("govern", "suppress", "旧部署端口说明", "--reason", "测试")
        self.assertNotEqual(bad_fuzzy.returncode, 0)
        bad_prefix = self.run_cli("govern", "suppress", "t_222222", "--reason", "测试")
        self.assertNotEqual(bad_prefix.returncode, 0)

        # Default suppress is preview-only: writes nothing, states original Markdown & read paths remain visible.
        orig_bytes = (self.memory / f"{today}.md").read_bytes()
        prev = self.run_cli("govern", "suppress", "t_222222222222", "--reason", "端口已废弃", check=True)
        self.assertIn("预览", prev.stdout)
        self.assertIn("原文", prev.stdout)
        self.assertIn("search", prev.stdout)
        self.assertIn("read", prev.stdout)
        self.assertEqual((self.memory / f"{today}.md").read_bytes(), orig_bytes)
        self.assertFalse((self.memory / ".append.lock").exists())

        # Apply suppress -> excluded from default recall, still visible in search / read / expand / --include-history.
        self.run_cli("govern", "suppress", "t_222222222222", "--reason", "端口已废弃", "--apply", check=True)
        recalled_after = json.loads(self.run_cli("recall", "测试环境端口 8080", "--json", check=True).stdout)
        self.assertNotIn("t_222222222222", [r["task_id"] for r in recalled_after["results"]])
        self.assertIn("8080", self.run_cli("search", "8080", check=True).stdout)
        self.assertIn("8080", self.run_cli("read", check=True).stdout)
        self.assertIn("已失效", self.run_cli("expand", "t_222222222222", check=True).stdout)

        # Rebuilding index preserves suppression!
        self.run_cli("reindex", check=True)
        recalled_reindexed = json.loads(self.run_cli("recall", "测试环境端口 8080", "--json", check=True).stdout)
        self.assertNotIn("t_222222222222", [r["task_id"] for r in recalled_reindexed["results"]])

        # Restore with preview then --apply -> recallable again (cancel/suppress then reopen)!
        self.run_cli("govern", "restore", "t_222222222222", "--reason", "测试环境重新启用 8080", "--apply", check=True)
        recalled_restored = json.loads(self.run_cli("recall", "测试环境端口 8080", "--json", check=True).stdout)
        self.assertIn("t_222222222222", [r["task_id"] for r in recalled_restored["results"]])

    def test_g4_permanent_purge_manifest_confirm_cleanup_and_receipt_preservation(self):
        today = date.today()
        receipt = "a" * 32
        secret_token = "SECRET_PURGE_TOKEN_99421"
        self.git("init", "-q")

        self.write_log(
            f"{today}.md",
            "## 09:00 保留的常规任务\n\n"
            "- 修复分页排序问题。\n\n"
            "<!-- project-memory-task:t_333333333333 -->\n\n"
            "## 09:30 需要永久遗忘的误记记录\n\n"
            f"- 误记内容包含 {secret_token}，需要彻底清除。\n\n"
            "<!-- project-memory-task:t_444444444444 -->\n\n"
            f"<!-- project-memory-turn:{receipt} -->\n",
        )
        self.write_log("MEMORY.md", f"# 长期笔记\n\n- 常规架构说明。\n- 历史误记索引 t_444444444444 ({secret_token})。\n")
        self.git("add", "--", f".workbuddy/memory/{today}.md")

        # Build index and create matching draft + stale tmp + fake wal/shm files in .hook-state
        self.run_cli("reindex", check=True)
        self.runtime.mkdir(parents=True, exist_ok=True)
        draft_file = self.runtime / ("b" * 32 + ".md")
        draft_file.write_text(f"# 草稿\n\n- 包含 {secret_token} 与 t_444444444444\n"
                              "<!-- project-memory-task:t_444444444444 -->\n", encoding="utf-8")
        unrelated_draft = self.runtime / ("c" * 32 + ".md")
        unrelated_draft.write_text("# 无关草稿\n\n- 保留此草稿。\n", encoding="utf-8")
        tmp_idx = self.runtime / "index-stale.tmp"
        tmp_idx.write_bytes(b"stale")
        wal_file = self.runtime / "index.sqlite3-wal"
        wal_file.write_bytes(b"wal")

        # Step 1: Preview without --include-summary generates Impact Manifest + Git tracking warning.
        prev_no_sum = self.run_cli("govern", "purge", "t_444444444444", "--reason", "用户要求永久遗忘", "--json", check=True)
        manifest_no_sum = json.loads(prev_no_sum.stdout)
        self.assertEqual(manifest_no_sum["mode"], "preview")
        self.assertTrue(manifest_no_sum["confirm_token"])
        self.assertTrue(manifest_no_sum["git_tracked_files"])
        self.assertIn("git_boundary_warning", manifest_no_sum)
        self.assertIn("daily_logs", manifest_no_sum["impact"])
        self.assertIn("summary", manifest_no_sum["impact"])
        self.assertIn("drafts", manifest_no_sum["impact"])
        self.assertIn("index", manifest_no_sum["impact"])
        self.assertIn("temp_files", manifest_no_sum["impact"])
        self.assertIn("db_journals", manifest_no_sum["impact"])
        self.assertIn(secret_token, (self.memory / f"{today}.md").read_text(encoding="utf-8"))

        # Wrong confirm token AND scope-escalated token (--include-summary not previewed) are both rejected.
        bad = self.run_cli("govern", "purge", "t_444444444444", "--reason", "test", "--confirm", "000000000000")
        self.assertNotEqual(bad.returncode, 0)
        escalated = self.run_cli(
            "govern", "purge", "t_444444444444",
            "--reason", "用户要求永久遗忘",
            "--include-summary",
            "--confirm", manifest_no_sum["confirm_token"],
        )
        self.assertNotEqual(escalated.returncode, 0)

        # Step 2: Preview WITH --include-summary, then execute with matching confirm token.
        prev = self.run_cli(
            "govern", "purge", "t_444444444444",
            "--reason", "用户要求永久遗忘",
            "--include-summary",
            "--json",
            check=True,
        )
        manifest = json.loads(prev.stdout)
        self.assertTrue(manifest["impact"]["summary"][0]["will_modify"])
        exec_res = self.run_cli(
            "govern", "purge", "t_444444444444",
            "--reason", "用户要求永久遗忘",
            "--include-summary",
            "--confirm", manifest["confirm_token"],
            "--json",
            check=True,
        )
        exec_data = json.loads(exec_res.stdout)
        self.assertEqual(exec_data["mode"], "applied")

        # Verify: target content gone everywhere; unrelated task & turn receipt preserved; reindex does not revive!
        log_text = (self.memory / f"{today}.md").read_text(encoding="utf-8")
        self.assertNotIn(secret_token, log_text)
        self.assertNotIn("t_444444444444", log_text)
        self.assertIn("保留的常规任务", log_text)
        self.assertIn("t_333333333333", log_text)
        self.assertIn(f"<!-- project-memory-turn:{receipt} -->", log_text)
        self.assertNotIn(secret_token, (self.memory / "MEMORY.md").read_text(encoding="utf-8"))
        self.assertFalse(draft_file.exists())
        self.assertTrue(unrelated_draft.exists())
        self.assertFalse(tmp_idx.exists())
        self.assertFalse(wal_file.exists())
        self.assertFalse((self.runtime / "purge-journal.json").exists())

        self.assertNotIn(secret_token, self.run_cli("read", check=True).stdout)
        self.assertIn("未在项目记忆和归档中找到", self.run_cli("search", secret_token, check=True).stdout)
        self.assertIn("未在项目记忆和归档中找到", self.run_cli("search", secret_token, "--no-index", check=True).stdout)
        self.assertEqual(json.loads(self.run_cli("recall", secret_token, "--include-history", "--json", check=True).stdout)["results"], [])
        self.assertNotEqual(self.run_cli("expand", "t_444444444444").returncode, 0)
        # Raw-byte check across entire .workbuddy/ tree (including SQLite index!) confirms zero residue.
        for p in (self.workspace / ".workbuddy").rglob("*"):
            if p.is_file():
                self.assertNotIn(secret_token.encode("utf-8"), p.read_bytes(), f"Residue found in {p}")

        # Reindex does not resurrect purged content.
        self.run_cli("reindex", check=True)
        self.assertIn("未在项目记忆和归档中找到", self.run_cli("search", secret_token, check=True).stdout)

    def test_g5_readonly_doctor_stats_explain_privacy_and_fault_distinction(self):
        today = date.today()
        # Empty workspace: doctor & stats & explain must NOT create .workbuddy or index.sqlite3!
        doc_empty = self.run_cli("doctor", "--json", check=True)
        doc_data = json.loads(doc_empty.stdout)
        self.assertFalse((self.workspace / ".workbuddy").exists())
        self.assertIn("不代表客户端已信任", doc_data["honesty_note"])
        self.assertEqual(doc_data["git"]["status"], "not_git_or_unavailable")

        # Disabled workspace distinguished clearly.
        (self.workspace / ".workbuddy").mkdir()
        (self.workspace / ".workbuddy" / "memory.disabled").write_text("", encoding="utf-8")
        doc_disabled = json.loads(self.run_cli("doctor", "--json", check=True).stdout)
        self.assertEqual(doc_disabled["workspace_state"], "disabled")
        (self.workspace / ".workbuddy" / "memory.disabled").unlink()

        # Populate tasks, suppress one, corrupt index, add ScanLimit diagnostic.
        self.write_log(
            f"{today}.md",
            "## 10:00 导出超时修复\n\n"
            "- 在 `src/export.py` 修复大表导出超时。\n"
            "- 待办：补充分页压测\n\n"
            "<!-- project-memory-task:t_555555555555 -->\n\n"
            "## 11:00 废弃的导出方案\n\n"
            "- 旧的导出超时临时绕过方案。\n\n"
            "<!-- project-memory-task:t_666666666666 -->\n",
        )
        self.run_cli("govern", "suppress", "t_666666666666", "--reason", "已废弃", "--apply", check=True)
        self.run_cli("reindex", check=True)

        # Stats reports counts & index size.
        st_data = json.loads(self.run_cli("stats", "--json", check=True).stdout)
        self.assertEqual(st_data["daily_logs"]["count"], 1)
        self.assertGreaterEqual(st_data["tasks"]["total"], 3)
        self.assertEqual(st_data["tasks"]["by_status"]["invalidated"], 1)
        self.assertEqual(st_data["todos"]["open_count"], 1)
        self.assertGreater(st_data["index"]["bytes"], 0)

        # Explain shows matched fields, score breakdown, and filter reasons without persisting query!
        unique_query = "导出超时 src/export.py UNIQUE_NEVER_PERSIST_771"
        exp_res = self.run_cli("explain", unique_query, "--json", check=True)
        exp_data = json.loads(exp_res.stdout)
        self.assertTrue(exp_data["results"])
        self.assertEqual(exp_data["results"][0]["task_id"], "t_555555555555")
        self.assertIn("score_breakdown", exp_data["results"][0])
        self.assertIn("matched_fields", exp_data["results"][0])
        self.assertTrue(
            any(item["reason"] == "governance_invalidated" for item in exp_data["filtered_out"])
        )
        # Verify query was NOT persisted anywhere in .workbuddy
        for p in (self.workspace / ".workbuddy").rglob("*"):
            if p.is_file():
                self.assertNotIn(b"UNIQUE_NEVER_PERSIST_771", p.read_bytes())

        # Corrupt index + ScanLimit diagnostic + incomplete purge journal detected by doctor (still read-only!).
        (self.runtime / "index.sqlite3").write_bytes(b"corrupted-not-sqlite")
        (self.runtime / "last-error.txt").write_text("2026-12-31T12:00:00 StopScan ScanLimit\n", encoding="utf-8")
        (self.runtime / "purge-journal.json").write_text(json.dumps({"target_id": "t_444444444444", "phase": "rewriting"}), encoding="utf-8")
        # Unrelated secret file in workspace must never leak into doctor output.
        (self.workspace / "secret.env").write_text("API_KEY=DO_NOT_LEAK_XYZ", encoding="utf-8")
        doc_fault = self.run_cli("doctor", check=True).stdout
        self.assertIn("已损坏", doc_fault)
        self.assertIn("ScanLimit", doc_fault)
        self.assertIn("purge-journal.json", doc_fault)
        self.assertNotIn("DO_NOT_LEAK_XYZ", doc_fault)

    def test_g6_non_utf8_pipe_and_standalone_packaged_copy(self):
        today = date.today()
        self.write_log(
            f"{today}.md",
            "## 10:00 中文治理诊断测试\n\n- 校验非 UTF-8 管道输出与独立打包副本。\n\n<!-- project-memory-task:t_777777777777 -->\n",
        )
        # Non-UTF-8 pipe encoding check
        for cmd in (["doctor"], ["stats"], ["explain", "中文治理诊断"]):
            res = self.run_cli(*cmd, env_extra={"PYTHONIOENCODING": "gbk"}, check=True)
            self.assertTrue(res.stdout.strip())

        # Standalone packaged copy works independently outside repo
        pkg_copy = self.root / "standalone-pkg"
        shutil.copytree(PACKAGE, pkg_copy, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.assertTrue((pkg_copy / "hooks" / "memory_governance.py").is_file())
        copied_script = pkg_copy / "hooks" / "project_memory.py"
        out = subprocess.run(
            [sys.executable, "-B", str(copied_script), "doctor", "--workspace", str(self.workspace)],
            cwd=self.workspace,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout
        self.assertIn("Project Memory 1.0.1", out)

    def test_g3_g5_additional_edge_cases_supersede_derived_id_stale_and_missing_fts5(self):
        today = date.today()
        # Legacy task without explicit task ID (uses derived ID d_...)
        self.write_log(
            f"{today - timedelta(days=5)}.md",
            "## 09:00 旧日志格式约定\n\n"
            "- 类型：约定\n"
            "- 约定：前端使用 Node 18 运行构建脚本。\n",
        )
        recalled = json.loads(self.run_cli("recall", "Node 18 构建脚本", "--json", check=True).stdout)
        self.assertEqual(len(recalled["results"]), 1)
        derived_id = recalled["results"][0]["task_id"]
        self.assertTrue(derived_id.startswith("d_"))

        # govern supersede creating a brand-new replacement entry via --title & --body (preview then --apply)
        prev = self.run_cli(
            "govern", "supersede", derived_id,
            "--title", "升级前端构建运行时到 Node 20",
            "--body", "- 约定：前端统一使用 Node 20 运行构建脚本。",
            "--reason", "Node 18 EOL",
            "--json",
            check=True,
        )
        self.assertEqual(json.loads(prev.stdout)["mode"], "preview")
        self.assertFalse((self.memory / f"{today}.md").exists())

        applied = self.run_cli(
            "govern", "supersede", derived_id,
            "--title", "升级前端构建运行时到 Node 20",
            "--body", "- 约定：前端统一使用 Node 20 运行构建脚本。",
            "--reason", "Node 18 EOL",
            "--apply",
            "--json",
            check=True,
        )
        self.assertEqual(json.loads(applied.stdout)["new_status"], "superseded")

        # Asking about the OLD Node 18 convention promotes the active Node 20 replacement!
        after = json.loads(self.run_cli("recall", "Node 18 构建脚本", "--json", check=True).stdout)
        ids_after = [r["task_id"] for r in after["results"]]
        self.assertNotIn(derived_id, ids_after)
        self.assertTrue(any("Node 20" in r["title"] for r in after["results"]))
        self.assertIn(derived_id, after["results"][0]["governance"]["supersedes"])

        # Doctor detects stale index after editing a file without mutating DB
        self.run_cli("reindex", check=True)
        (self.memory / f"{today - timedelta(days=3)}.md").write_text(
            "## 10:00 新增未索引日志\n\n- 校验过期检测。\n", encoding="utf-8"
        )
        doc_stale = json.loads(self.run_cli("doctor", "--json", check=True).stdout)
        self.assertEqual(doc_stale["index"]["state"], "stale")
        self.assertIn("新增 1 篇", doc_stale["index"]["stale_reason"])

        # Doctor distinguishes missing FTS5 capability cleanly in-process
        project = hooks.ProjectMemory(self.workspace)
        idx = hooks._load_memory_index()
        gov = hooks._load_memory_governance()
        with mock.patch.object(
            idx, "probe_capabilities",
            return_value={"available": False, "sqlite_version": "3.45.0", "reason": "SQLite 缺少 FTS5 扩展"},
        ):
            doc_no_fts = gov.build_doctor_report(project, hooks, today=today)
        self.assertEqual(doc_no_fts["index"]["state"], "capability_unavailable")
        self.assertIn("FTS5", doc_no_fts["index"]["reason"])

    def test_review_fixes_c1_to_c4_and_i1_to_i8(self):
        today = date.today()
        project = hooks.ProjectMemory(self.workspace)
        gov = hooks._load_memory_governance()

        # C1: govern restore MUST resolve implicit convention conflicts (PostgreSQL 14 vs 16).
        self.write_log(
            f"{today - timedelta(days=2)}.md",
            "## 10:00 主库版本约定 A\n\n"
            "- 类型：约定\n"
            "- 约定：主库使用 PostgreSQL 14。\n\n"
            "<!-- project-memory-task:t_c11111111111 -->\n\n"
            "## 11:00 主库版本约定 B\n\n"
            "- 类型：约定\n"
            "- 约定：分析库使用 PostgreSQL 16。\n\n"
            "<!-- project-memory-task:t_c22222222222 -->\n",
        )
        before_c1 = gov.evaluate_governance(project, hooks, today=today, use_index=False)
        self.assertEqual(before_c1["tasks"]["t_c11111111111"]["status"], "needs_review")
        self.run_cli("govern", "restore", "t_c11111111111", "--reason", "确认主库与分析库并存", "--apply", check=True)
        after_c1 = gov.evaluate_governance(project, hooks, today=today, use_index=False)
        self.assertEqual(after_c1["tasks"]["t_c11111111111"]["status"], "active")
        self.assertEqual(after_c1["tasks"]["t_c22222222222"]["status"], "active")

        # I1: suppress -> restore -> suppress with SAME reason must succeed on the second suppress!
        self.run_cli("govern", "suppress", "t_c22222222222", "--reason", "临时停用", "--apply", check=True)
        self.assertEqual(
            gov.evaluate_governance(project, hooks, today=today, use_index=False)["tasks"]["t_c22222222222"]["status"],
            "invalidated",
        )
        self.run_cli("govern", "restore", "t_c22222222222", "--reason", "临时恢复", "--apply", check=True)
        self.assertEqual(
            gov.evaluate_governance(project, hooks, today=today, use_index=False)["tasks"]["t_c22222222222"]["status"],
            "active",
        )
        res_re_sup = json.loads(
            self.run_cli("govern", "suppress", "t_c22222222222", "--reason", "临时停用", "--apply", "--json", check=True).stdout
        )
        self.assertEqual(res_re_sup["new_status"], "invalidated")

        # I2: Governance wrapper tasks (停止召回：/恢复召回：/治理更正：) must NOT pollute default recall!
        recalled_c1 = json.loads(self.run_cli("recall", "PostgreSQL 14 主库", "--json", check=True).stdout)
        for item in recalled_c1["results"]:
            self.assertFalse(item["title"].startswith(("治理更正：", "停止召回：", "恢复召回：")), item["title"])

        # I6: Preview must validate draft (reject >300 chars or # heading injection in --body before --apply).
        bad_inject = self.run_cli(
            "govern", "supersede", "t_c11111111111",
            "--title", "合法标题",
            "--body", "- 第一段\n# 注入的第二任务\n- 注入正文",
            "--reason", "测试注入",
        )
        self.assertNotEqual(bad_inject.returncode, 0)
        bad_long = self.run_cli(
            "govern", "suppress", "t_c11111111111",
            "--reason", "超长依据" + ("甲" * 310),
        )
        self.assertNotEqual(bad_long.returncode, 0)

        # I7: explain must NOT list promoted active replacement in BOTH results and filtered_out!
        self.write_log(
            f"{today - timedelta(days=4)}.md",
            "## 09:00 旧构建工具约定\n\n"
            "- 类型：约定\n"
            "- 约定：构建使用 Ruby 3.1。\n\n"
            "<!-- project-memory-task:t_d11111111111 -->\n\n"
            "## 10:00 新构建工具约定\n\n"
            "- 类型：约定\n"
            "- 约定：构建改用 Ruby 3.3。\n"
            "- 治理：替代 t_d11111111111｜依据：升级 Ruby 运行时\n\n"
            "<!-- project-memory-task:t_d22222222222 -->\n",
        )
        exp_i7 = json.loads(self.run_cli("explain", "Ruby 3.1 构建", "--json", check=True).stdout)
        res_ids_i7 = {r["task_id"] for r in exp_i7["results"]}
        flt_ids_i7 = {f["task_id"] for f in exp_i7["filtered_out"]}
        self.assertIn("t_d22222222222", res_ids_i7)
        self.assertNotIn("t_d22222222222", flt_ids_i7)

        # I5: Duplicate derived ID across daily & archive produces ambiguous_task_id diagnostic.
        dup_text = "## 09:00 同日重复归档任务\n\n- 完全相同的历史内容。\n"
        self.write_log(f"{today - timedelta(days=40)}.md", dup_text)
        self.write_log(f"archive/{today - timedelta(days=40)}.md", dup_text)
        gov_i5 = gov.evaluate_governance(project, hooks, today=today, use_index=False)
        self.assertTrue(any(d["code"] == "ambiguous_task_id" for d in gov_i5["diagnostics"]))

        # C3 + C4 + I4: Purge preserves double blank lines & derived ID of unrelated tasks (even with \u2028 line sep!),
        # preserves unrelated saved-*.md drafts, and removes pure wrapper tasks referencing the purged ID!
        purge_day = today - timedelta(days=3)
        receipt = "d" * 32
        keep_block = (
            "## 09:00 保留的含代码双空行任务\n\n"
            "- 含 Unicode 分隔符 \u2028 的正文行。\n\n"
            "```python\n"
            "def a():\n"
            "    return 1\n\n\n"
            "def b():\n"
            "    return 2\n"
            "```\n"
        )
        purge_log = self.write_log(
            f"{purge_day}.md",
            keep_block + "\n"
            "## 10:00 待永久删除任务\n\n"
            "- 包含绝密口令 PURGE_C3C4_SECRET。\n\n"
            "<!-- project-memory-task:t_f44444444444 -->\n\n"
            f"<!-- project-memory-turn:{receipt} -->\n",
        )
        recall_mod = hooks._load_memory_recall()
        keep_id_before = [
            t["task_id"] for t in recall_mod.parse_file_tasks(project, hooks, purge_log, purge_log.name, purge_day.isoformat(), 1)
            if "保留的含代码双空行任务" in t["display_title"]
        ][0]
        # Suppress t_f44444444444 first so a wrapper task exists referencing it (tests I4 wrapper cleanup)
        self.run_cli("govern", "suppress", "t_f44444444444", "--reason", "先停用再清除", "--apply", check=True)
        # Create an unrelated saved-*.md draft that MUST NOT be deleted (I4)
        self.runtime.mkdir(parents=True, exist_ok=True)
        unrelated_saved = self.runtime / "saved-unrelated123.md"
        unrelated_saved.write_text("# 无关保留草稿\n\n- 不要误删我。\n", encoding="utf-8")

        prev_c4 = json.loads(
            self.run_cli("govern", "purge", "t_f44444444444", "--reason", "彻底清除", "--json", check=True).stdout
        )
        self.run_cli(
            "govern", "purge", "t_f44444444444", "--reason", "彻底清除",
            "--confirm", prev_c4["confirm_token"], "--json", check=True,
        )
        rewritten = purge_log.read_text(encoding="utf-8")
        self.assertIn("def a():\n    return 1\n\n\ndef b():", rewritten)
        self.assertIn(f"<!-- project-memory-turn:{receipt} -->", rewritten)
        self.assertNotIn("PURGE_C3C4_SECRET", rewritten)
        self.assertTrue(unrelated_saved.exists())
        # Derived ID of unrelated task MUST remain unchanged!
        keep_id_after = [
            t["task_id"] for t in recall_mod.parse_file_tasks(project, hooks, purge_log, purge_log.name, purge_day.isoformat(), 1)
            if "保留的含代码双空行任务" in t["display_title"]
        ][0]
        self.assertEqual(keep_id_before, keep_id_after)
        # Wrapper task referencing t_f44444444444 must also be completely gone from search!
        self.assertIn("未在项目记忆和归档中找到", self.run_cli("search", "t_f44444444444", check=True).stdout)

        # C2: If unlinking index.sqlite3 fails during purge (e.g. locked on Windows), purge MUST fail non-zero
        # and KEEP purge-journal.json with phase="cleanup_incomplete"!
        self.write_log(
            f"{today - timedelta(days=6)}.md",
            "## 09:00 模拟占锁清除任务\n\n- 敏感内容 LOCK_TEST_999。\n\n<!-- project-memory-task:t_e55555555555 -->\n",
        )
        self.run_cli("reindex", check=True)
        prev_c2 = gov.run_govern_purge(project, hooks, "t_e55555555555", reason="测试占锁", today=today)
        orig_unlink = Path.unlink

        def fail_index_unlink(path_self, *a, **kw):
            if path_self.name == "index.sqlite3":
                raise PermissionError("simulated lock")
            return orig_unlink(path_self, *a, **kw)

        with mock.patch.object(Path, "unlink", autospec=True, side_effect=fail_index_unlink):
            with self.assertRaises(OSError):
                gov.run_govern_purge(
                    project, hooks, "t_e55555555555",
                    reason="测试占锁", confirm_token=prev_c2["confirm_token"], today=today,
                )
        pj = self.runtime / "purge-journal.json"
        self.assertTrue(pj.is_file())
        self.assertEqual(json.loads(pj.read_text(encoding="utf-8"))["phase"], "cleanup_incomplete")
        pj.unlink(missing_ok=True)

        # I8: Readonly index check catches racy-clean same-size same-mtime modification!
        racy_log = self.write_log(f"{today - timedelta(days=7)}.md", "## 09:00 竞争测试\n\n- 关键词 RACY_ALPHA。\n")
        self.run_cli("reindex", check=True)
        st_before = racy_log.stat()
        racy_log.write_text("## 09:00 竞争测试\n\n- 关键词 RACY_BETAA。\n", encoding="utf-8")
        os.utime(racy_log, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
        doc_racy = gov.build_doctor_report(project, hooks, today=today)
        self.assertEqual(doc_racy["index"]["state"], "stale")
        exp_racy = json.loads(self.run_cli("explain", "RACY_BETAA", "--json", check=True).stdout)
        self.assertTrue(exp_racy["results"])


if __name__ == "__main__":
    unittest.main()
