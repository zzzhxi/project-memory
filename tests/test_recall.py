import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "plugins" / "project-memory"
SCRIPT = PACKAGE / "hooks" / "project_memory.py"
FIXTURES_DIR = REPO / "benchmarks" / "fixtures" / "recall"

SPEC = importlib.util.spec_from_file_location("project_memory_recall_test", SCRIPT)
hooks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hooks)


class ProjectMemoryRecallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="pm_recall_test_")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True)
        self.memory = self.workspace / ".workbuddy" / "memory"
        self.archive = self.memory / "archive"
        self.runtime = self.workspace / ".workbuddy" / ".hook-state"

    def _run_cli(self, *args, env_extra=None, check=True, script=SCRIPT):
        env = dict(os.environ)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, "-B", str(script), *args, "--workspace", str(self.workspace)],
            cwd=self.workspace,
            capture_output=True,
            encoding="utf-8",
            env=env,
            check=check,
        )

    def test_r1_frozen_recall_fixtures_cover_requirements_and_disjoint_splits(self):
        manifest = json.loads((FIXTURES_DIR / "manifest.json").read_text(encoding="utf-8"))
        dev = json.loads((FIXTURES_DIR / "dev.json").read_text(encoding="utf-8"))
        holdout = json.loads((FIXTURES_DIR / "holdout.json").read_text(encoding="utf-8"))

        dev_families = {q["family"] for q in dev if not q["unanswerable"]}
        holdout_families = {q["family"] for q in holdout if not q["unanswerable"]}
        self.assertTrue(dev_families)
        self.assertTrue(holdout_families)
        self.assertTrue(dev_families.isdisjoint(holdout_families))

        self.assertGreaterEqual(manifest["counts"]["dev_answerable"], 100)
        self.assertGreaterEqual(manifest["counts"]["holdout_answerable"], 100)
        self.assertGreaterEqual(
            manifest["counts"]["dev_unanswerable"] + manifest["counts"]["holdout_unanswerable"], 30
        )

        cat_counts = {}
        corpus_root = FIXTURES_DIR / "memory"
        for q in dev + holdout:
            if q["unanswerable"]:
                self.assertEqual(q["acceptable_targets"], [])
                continue
            cat_counts[q["category"]] = cat_counts.get(q["category"], 0) + 1
            for group in q["acceptable_targets"]:
                for anchor in group:
                    src = corpus_root / anchor["source"]
                    self.assertTrue(src.is_file(), f"Missing fixture source {anchor['source']}")
                    self.assertIn(anchor["heading"], src.read_text(encoding="utf-8"))

        for required_cat in (
            "continuation", "cause", "decision", "error_location", "file_location", "decision_conflict"
        ):
            self.assertGreaterEqual(cat_counts.get(required_cat, 0), 20)

    def test_r2_explicit_and_derived_task_ids_survive_archive_and_detect_edits_or_ambiguity(self):
        project = hooks.ProjectMemory(self.workspace)
        today = date.today()
        old_day = today - timedelta(days=40)

        # 1. Newly appended multi-task draft gets distinct explicit t_<12hex> IDs,
        # hidden from read/search while fenced examples remain untouched.
        draft = (
            "# 修复导出超时\n"
            "- 在 `src/export.py` 改用游标分页 `CursorPaginator`。\n"
            "- 待办：补充分页边界测试。\n"
            "# 更新导出监控\n"
            "- 增加超时指标告警。\n"
        )
        receipt = "a" * 32
        log_path, written = project.append(draft, receipt)
        self.assertTrue(written)
        raw_log = log_path.read_text(encoding="utf-8")
        explicit_ids = re.findall(r"<!-- project-memory-task:(t_[0-9a-f]{12}) -->", raw_log)
        self.assertEqual(len(explicit_ids), 2)
        self.assertEqual(len(set(explicit_ids)), 2)
        self.assertTrue(raw_log.endswith(f"<!-- project-memory-turn:{receipt} -->\n"))
        self.assertNotIn("project-memory-task", project.read_memory())
        self.assertNotIn("project-memory-task", project.search(["CursorPaginator"]))

        # Explicit ID resolves via expand across reindex and body edits
        project.reindex()
        exp1 = json.loads(self._run_cli("expand", explicit_ids[0], "--json").stdout)
        self.assertEqual(exp1["schema_version"], 1)
        self.assertEqual(exp1["task_id"], explicit_ids[0])
        self.assertEqual(exp1["id_kind"], "explicit")
        self.assertIn("CursorPaginator", exp1["content"])

        # Edit body of explicit-ID task: still resolves uniquely
        log_path.write_text(raw_log.replace("游标分页", "流式游标分页"), encoding="utf-8")
        exp1_edited = json.loads(self._run_cli("expand", explicit_ids[0], "--json").stdout)
        self.assertIn("流式游标分页", exp1_edited["content"])

        # Duplicate explicit ID manually injected -> expand must reject as ambiguous
        dup_log = self.memory / f"{today - timedelta(days=1)}.md"
        dup_log.write_text(
            f"## 11:00 重复标识任务\n\n- 冲突内容。\n\n<!-- project-memory-task:{explicit_ids[1]} -->\n",
            encoding="utf-8",
        )
        ambig = self._run_cli("expand", explicit_ids[1], check=False)
        self.assertNotEqual(ambig.returncode, 0)
        self.assertTrue(ambig.stderr.strip())

        # 2. Legacy logs without explicit comments get derived IDs that:
        #    - distinguish two identical tasks in the same file (_1_ vs _2_)
        #    - stay identical across archive move
        #    - fail safely (never expand to another task) after manual edit
        legacy_log = self.memory / f"{old_day}.md"
        legacy_log.write_text(
            "## 09:00 旧日志重复任务\n\n- 关键词 LEGACY_DUP_88。\n\n"
            "## 09:00 旧日志重复任务\n\n- 关键词 LEGACY_DUP_88。\n",
            encoding="utf-8",
        )
        recalled = json.loads(self._run_cli("recall", "LEGACY_DUP_88", "--limit", "5", "--json").stdout)
        self.assertEqual(len(recalled["results"]), 2)
        id_a, id_b = recalled["results"][0]["task_id"], recalled["results"][1]["task_id"]
        self.assertNotEqual(id_a, id_b)
        self.assertTrue(id_a.startswith(f"d_{old_day.strftime('%Y%m%d')}_"))
        self.assertTrue(id_b.startswith(f"d_{old_day.strftime('%Y%m%d')}_"))

        # Archive old_day -> both derived IDs still resolve to archive/<old_day>.md
        project.archive(today - timedelta(days=30))
        exp_arch = json.loads(self._run_cli("expand", id_a, "--json").stdout)
        self.assertEqual(exp_arch["source"], f"archive/{old_day}.md")
        self.assertEqual(exp_arch["id_kind"], "derived")

        # Edit archived legacy task -> old derived ID must NOT silently expand to another task
        arch_path = self.archive / f"{old_day}.md"
        arch_path.write_text(
            arch_path.read_text(encoding="utf-8").replace("LEGACY_DUP_88", "LEGACY_EDITED_99", 1),
            encoding="utf-8",
        )
        missing = self._run_cli("expand", id_a, check=False)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("recall", missing.stderr)

    def test_r3_code_clues_renames_same_name_files_missing_files_same_symbols_and_boundary(self):
        self.memory.mkdir(parents=True)
        today = date.today()
        # Create real workspace files (and leave one deliberately missing + one unrelated file)
        (self.workspace / "src" / "export").mkdir(parents=True)
        (self.workspace / "src" / "export" / "csv_exporter.py").write_text("def process(): pass\n", encoding="utf-8")
        (self.workspace / "services" / "alpha").mkdir(parents=True)
        (self.workspace / "services" / "alpha" / "config.py").write_text("def process(): pass\n", encoding="utf-8")
        (self.workspace / "services" / "beta").mkdir(parents=True)
        (self.workspace / "services" / "beta" / "config.py").write_text("def process(): pass\n", encoding="utf-8")
        (self.workspace / "src" / "unrelated_secret.py").write_text("# never scanned\n", encoding="utf-8")

        (self.memory / f"{today}.md").write_text(
            "## 10:00 重构导出并迁移路径\n\n"
            "- 将 `src/legacy/old_export.py` -> `src/export/csv_exporter.py`，移除 `src/removed/ghost.py`。\n"
            "- 忽略外部路径 `/etc/passwd`、`C:\\Windows\\win.ini`、`../outside/secret.py`、`~/private.py` 与 https://example.com/a.py。\n"
            "- 修改 `CursorPaginator` 和 `process()`，运行 `tests/test_export.py::test_empty_export`，提交 `a1b2c3d`。\n"
            "- 附注提及 `bare_helper.py`。\n\n"
            "## 11:00 调整 Alpha 配置处理\n\n"
            "- 修改 `services/alpha/config.py` 中的 `process()` 函数以加载超时参数。\n\n"
            "## 12:00 调整 Beta 配置处理\n\n"
            "- 修改 `services/beta/config.py` 中的 `process()` 函数以修复重试上限。\n",
            encoding="utf-8",
        )

        # 1. Inspect extracted clues on rename + missing + external boundary
        rec = json.loads(self._run_cli("recall", "重构导出", "--json").stdout)
        self.assertGreaterEqual(len(rec["results"]), 1)
        top = rec["results"][0]
        exp = json.loads(self._run_cli("expand", top["task_id"], "--json").stdout)
        clues = exp["code_clues"]
        explicit_paths = {item["path"]: item["exists"] for item in clues["explicit"]["files"]}
        self.assertEqual(explicit_paths.get("src/export/csv_exporter.py"), True)
        self.assertEqual(explicit_paths.get("src/legacy/old_export.py"), False)
        self.assertEqual(explicit_paths.get("src/removed/ghost.py"), False)
        # External / URL / unrelated workspace paths must NEVER appear
        all_paths = set(explicit_paths) | set(clues["inferred"]["files"])
        for forbidden in ("/etc/passwd", "C:/Windows/win.ini", "../outside/secret.py", "~/private.py", "src/unrelated_secret.py"):
            self.assertNotIn(forbidden, all_paths)
        self.assertIn("CursorPaginator", clues["explicit"]["symbols"])
        self.assertIn("process", clues["explicit"]["symbols"])
        self.assertIn("tests/test_export.py::test_empty_export", clues["explicit"]["tests"])
        self.assertIn("a1b2c3d", clues["explicit"]["commits"])
        self.assertIn(
            {"from": "src/legacy/old_export.py", "to": "src/export/csv_exporter.py"},
            clues["inferred"]["renames"],
        )
        self.assertIn("bare_helper.py", clues["inferred"]["files"])

        # 2. Same-name files + same-name function disambiguation via --file
        alpha_res = json.loads(self._run_cli("recall", "process", "--file", "services/alpha/config.py", "--json").stdout)
        beta_res = json.loads(self._run_cli("recall", "process", "--file", "services/beta/config.py", "--json").stdout)
        self.assertEqual(len(alpha_res["results"]), 1)
        self.assertIn("Alpha", alpha_res["results"][0]["title"])
        self.assertEqual(len(beta_res["results"]), 1)
        self.assertIn("Beta", beta_res["results"][0]["title"])

        # 3. Missing file still recallable via --file
        ghost_res = json.loads(self._run_cli("recall", "导出", "--file", "src/removed/ghost.py", "--json").stdout)
        self.assertEqual(len(ghost_res["results"]), 1)
        self.assertIn("重构导出", ghost_res["results"][0]["title"])

    def test_r4_r5_recall_ranking_dual_path_unanswerable_budgets_and_errors(self):
        self.memory.mkdir(parents=True)
        self.archive.mkdir(parents=True)
        today = date.today()
        old_day = today - timedelta(days=50)

        (self.archive / f"{old_day}.md").write_text(
            "## 10:00 确立导出分页初期方案\n\n"
            "- 初期决定在 `src/export.py` 使用 OFFSET/LIMIT 分页导出 CSV。\n",
            encoding="utf-8",
        )
        (self.memory / f"{today - timedelta(days=2)}.md").write_text(
            "## 14:00 排查导出超时根因\n\n"
            "- 大表深分页时 OFFSET 500000 全扫描导致 30 秒超时，报错 `QueryTimeoutError`。\n"
            "- 检查 `src/export.py` 后确认需要改用主键游标。\n",
            encoding="utf-8",
        )
        long_body = "\n".join(f"- 详细验证日志第 {i:02d} 条：验证中文与 English 混合长内容 " + ("测试详情" * 25) for i in range(45))
        (self.memory / f"{today}.md").write_text(
            "## 16:00 修复导出超时并切换游标分页\n\n"
            "- 替代旧的 OFFSET/LIMIT 方案，在 `src/export.py` 实现 `CursorPaginator` 流式导出。\n"
            "- 验证结果：`tests/test_export.py::test_empty_export` 通过。\n"
            "- 待办：接着做分页边界与空表表头测试。\n"
            f"{long_body}\n",
            encoding="utf-8",
        )

        # Natural Chinese continuation query
        idx_json = json.loads(self._run_cli("recall", "继续上次的导出超时修复", "--limit", "5", "--json").stdout)
        dir_json = json.loads(
            self._run_cli("recall", "继续上次的导出超时修复", "--limit", "5", "--json", "--no-index").stdout
        )
        self.assertEqual(idx_json["schema_version"], 1)
        self.assertEqual([r["task_id"] for r in idx_json["results"]], [r["task_id"] for r in dir_json["results"]])
        self.assertIn("修复导出超时", idx_json["results"][0]["title"])
        # Preserves distinct tasks from different dates on the same topic
        self.assertGreaterEqual(len(idx_json["results"]), 2)
        self.assertEqual(len({r["task_id"] for r in idx_json["results"]}), len(idx_json["results"]))

        # Cause query surfaces root-cause task
        cause_json = json.loads(self._run_cli("recall", "上次导出超时的原因", "--limit", "3", "--json").stdout)
        self.assertTrue(any("根因" in r["title"] for r in cause_json["results"][:2]))

        # Unanswerable query returns empty results cleanly (exit 0)
        empty_json = json.loads(self._run_cli("recall", "Kubernetes Helm Chart 升级回滚的原因", "--json").stdout)
        self.assertEqual(empty_json, {"schema_version": 1, "results": [], "truncated": False})

        # L1 text output includes required fields and enforces deterministic char budget
        l1_text = self._run_cli(
            "recall", "继续上次的导出超时修复", "--limit", "5",
            env_extra={"PYTHONIOENCODING": "cp936"},
        ).stdout
        self.assertLessEqual(len(l1_text), 2200)
        self.assertIn(idx_json["results"][0]["task_id"], l1_text)
        self.assertIn(f"{today}.md", l1_text)
        self.assertIn("expand", l1_text)

        # L2 expand enforces budget, marks truncation, and retains header/clues/todos/L3 source first
        top_id = idx_json["results"][0]["task_id"]
        l2_text = self._run_cli("expand", top_id).stdout
        self.assertLessEqual(len(l2_text), 5200)
        self.assertIn(top_id, l2_text)
        self.assertIn("src/export.py", l2_text)
        self.assertIn("截断", l2_text)
        l2_json = json.loads(self._run_cli("expand", top_id, "--json").stdout)
        self.assertTrue(l2_json["truncated"])
        self.assertTrue(l2_json["open_todos"])
        self.assertTrue(l2_json["verification"])

        # Invalid arguments return non-zero exit with concise hint
        bad_limit = self._run_cli("recall", "导出", "--limit", "0", check=False)
        self.assertNotEqual(bad_limit.returncode, 0)
        bad_query = self._run_cli("recall", "   ", check=False)
        self.assertNotEqual(bad_query.returncode, 0)
        bad_id = self._run_cli("expand", "not-a-valid-id", check=False)
        self.assertNotEqual(bad_id.returncode, 0)

        # Direct cross-task reference by date links superseding decision alongside initial decision
        ref_log = self.memory / f"{today - timedelta(days=1)}.md"
        ref_log.write_text(
            f"## 18:00 修订分页默认策略\n\n"
            f"- 替代此前 `{old_day}` 确立的旧方案，统一改为流式游标。\n",
            encoding="utf-8",
        )
        linked = json.loads(self._run_cli("recall", "OFFSET/LIMIT 初期方案 冲突", "--limit", "5", "--json").stdout)
        linked_titles = [r["title"] for r in linked["results"]]
        self.assertTrue(any("初期方案" in t for t in linked_titles))
        self.assertTrue(any("修订分页默认策略" in t for t in linked_titles))

    def test_r6_r7_policy_budget_session_start_and_standalone_package(self):
        policy = (PACKAGE / "hooks" / "memory-policy.md").read_text(encoding="utf-8").strip()
        self.assertLessEqual(len(policy), 300)
        for token in ("read", "recall", "expand", "search", "todos", "status"):
            self.assertIn(token, policy)

        # SessionStart keeps only 2 commands and never creates index.sqlite3
        self.memory.mkdir(parents=True)
        out = hooks.handle_hook({
            "hook_event_name": "SessionStart",
            "cwd": str(self.workspace),
            "session_id": "s-r6",
        })
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("按需读取命令：", ctx)
        self.assertIn("草稿准备命令：", ctx)
        self.assertFalse((self.runtime / "index.sqlite3").exists())

        # Standalone packaged copy includes memory_recall.py and works end-to-end
        standalone = self.root / "standalone"
        shutil.copytree(PACKAGE, standalone, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        standalone_script = standalone / "hooks" / "project_memory.py"
        self.assertTrue((standalone / "hooks" / "memory_recall.py").is_file())
        (self.memory / f"{date.today()}.md").write_text(
            "## 09:00 独立包召回验证\n\n- 修改 `src/demo/app.py` 的 `run_demo`，测试通过。\n",
            encoding="utf-8",
        )
        res = json.loads(self._run_cli("recall", "run_demo", "--json", script=standalone_script).stdout)
        self.assertEqual(len(res["results"]), 1)
        exp = json.loads(self._run_cli("expand", res["results"][0]["task_id"], "--json", script=standalone_script).stdout)
        self.assertIn("独立包召回验证", exp["title"])

    def test_review_fixes_security_budgets_todos_fences_and_edge_cases(self):
        project = hooks.ProjectMemory(self.workspace)
        today = date.today()
        old_day = today - timedelta(days=5)
        self.memory.mkdir(parents=True)
        self.archive.mkdir(parents=True)

        # Create real dot-dir file and a directory (not file) matching a path-like name
        (self.workspace / ".github" / "workflows").mkdir(parents=True)
        (self.workspace / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
        (self.workspace / "src" / "export.py").mkdir(parents=True)  # directory, NOT a regular file!

        # Many open todos + long body to stress L2 EXPAND_CHAR_LIMIT (4500) & truncation notice preservation
        many_todos = "\n".join(f"- 待办：核对第 {i:02d} 项导出回归边界条件与配置项详情" for i in range(25))
        long_lines = "\n".join(f"- 正文详情第 {i:02d} 行：" + ("验证日志内容" * 20) for i in range(40))
        (self.memory / f"{today}.md").write_text(
            "## 10:00 审查回归压力任务\n\n"
            "- 修改 `.github/workflows/ci.yml`，分支 `release/0.9.1`，目录 `src/export.py`。\n"
            "- 忽略带空格外部路径 `C:\\Program Files\\Vendor\\src\\secret.py` 与 `/Users/John Doe/app/leak.py`。\n"
            "- 参考https://example.com/docs，修改src/real/handler.py。\n"
            "```text\n"
            "- 验证：围栏内伪造 PASS 结果不应提取\n"
            "- 围栏内伪关键词 FENCED_NOISE_TOKEN\n"
            "```\n"
            f"{many_todos}\n"
            f"{long_lines}\n\n"
            "## 11:00 同日同名任务\n\n"
            "- 待办：第一条同名任务的待办。\n\n"
            "## 11:00 同日同名任务\n\n"
            "- 待办：第二条同名任务的待办。\n\n"
            "## 12:00 含重复显式标识任务\n\n"
            "- 手工合并的异常记录。\n\n"
            "<!-- project-memory-task:t_111111111111 -->\n"
            "<!-- project-memory-task:t_222222222222 -->\n",
            encoding="utf-8",
        )
        # Same-date archive file must NOT inherit daily open todos
        (self.archive / f"{today}.md").write_text(
            "## 11:00 同日同名任务\n\n- 归档同名副本 ARCHIVE_COPY_99。\n",
            encoding="utf-8",
        )
        # Unrelated task mentioning old_day must NOT be injected by raw date substring when topic doesn't overlap
        (self.memory / f"{old_day}.md").write_text(
            "## 09:00 导出游标分页方案\n\n- 使用 OFFSET 500000 与 LIMIT 测试导出。\n\n"
            "## 10:00 无关行政排期\n\n"
            f"- 备注：计划在 {old_day} 之后整理团队周报与会议室预定。\n",
            encoding="utf-8",
        )

        # Finding #3: invalid/external --file must fail non-zero instead of silently disabling filter
        for bad_file in ("/etc/passwd", "../outside/secret.py", ".workbuddy/.hook-state/x.md"):
            bad_res = self._run_cli("recall", "导出", "--file", bad_file, check=False)
            self.assertNotEqual(bad_res.returncode, 0, f"Expected error for --file {bad_file}")

        # Finding #4: external paths with spaces must not leak; URL must not swallow following relative path;
        # dot-dir paths extracted; release/0.9.1 not treated as file; directory reports exists=False.
        rec = json.loads(self._run_cli("recall", "审查回归压力任务", "--json").stdout)
        top_id = rec["results"][0]["task_id"]
        exp_json = json.loads(self._run_cli("expand", top_id, "--json").stdout)
        exp_files = {item["path"]: item["exists"] for item in exp_json["code_clues"]["explicit"]["files"]}
        self.assertEqual(exp_files.get(".github/workflows/ci.yml"), True)
        self.assertIn("src/real/handler.py", exp_files)
        self.assertEqual(exp_files.get("src/export.py"), False)  # it's a directory, not a file
        self.assertNotIn("release/0.9.1", exp_files)
        for p in exp_files:
            self.assertNotIn("secret.py", p)
            self.assertNotIn("leak.py", p)
        # Finding #11: fenced PASS line must NOT be extracted as verification
        self.assertFalse(any("围栏内伪造" in v for v in exp_json["verification"]))

        # Finding #2: L2 format_expand_text strictly <= 4500 chars AND preserves truncation notice
        exp_text = self._run_cli("expand", top_id).stdout
        self.assertLessEqual(len(exp_text), 4500)
        self.assertIn("截断", exp_text)

        # Finding #6: multi-explicit-ID section must reject expanding either raw explicit ID
        multi_res = self._run_cli("expand", "t_111111111111", check=False)
        self.assertNotEqual(multi_res.returncode, 0)

        # Finding #7: same-day duplicate titles get ONLY their own open todos, and archive gets none
        dup_rec = json.loads(self._run_cli("recall", "同日同名任务", "--limit", "5", "--json").stdout)
        by_src_line = {(r["source"], r["start_line"]): r["open_todos"] for r in dup_rec["results"]}
        daily_entries = [todos for (src, _), todos in by_src_line.items() if src == f"{today}.md"]
        self.assertEqual(len(daily_entries), 2)
        self.assertEqual(len(daily_entries[0]), 1)
        self.assertEqual(len(daily_entries[1]), 1)
        self.assertNotEqual(daily_entries[0][0]["text"], daily_entries[1][0]["text"])
        arch_entries = [todos for (src, _), todos in by_src_line.items() if src.startswith("archive/")]
        for todos in arch_entries:
            self.assertEqual(todos, [])

        # Finding #5 & #8: slash-composite query OFFSET/LIMIT matches separate OFFSET & LIMIT,
        # and unrelated task mentioning the same date is NOT injected via raw date substring
        slash_rec = json.loads(self._run_cli("recall", "OFFSET/LIMIT 导出分页", "--limit", "5", "--json").stdout)
        titles = [r["title"] for r in slash_rec["results"]]
        self.assertTrue(any("导出游标分页方案" in t for t in titles))
        self.assertFalse(any("无关行政排期" in t for t in titles))

        # Finding #9: L1 recall text strictly <= 1800 chars even with high --limit
        l1_big = self._run_cli("recall", "任务", "--limit", "20").stdout
        self.assertLessEqual(len(l1_big), 1800)

        # Finding #10: log_lines does not emit triple blank lines between appended batches
        project.append("# 批一\n- 正文一", "a" * 32)
        project.append("# 批二\n- 正文二", "b" * 32)
        with (self.memory / f"{today}.md").open(encoding="utf-8") as handle:
            rendered = "".join(hooks.log_lines(handle))
        self.assertNotIn("\n\n\n", rendered)


if __name__ == "__main__":
    unittest.main()
