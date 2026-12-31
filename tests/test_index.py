import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "plugins" / "project-memory"
SCRIPT = PACKAGE / "hooks" / "project_memory.py"
INDEX_SCRIPT = PACKAGE / "hooks" / "memory_index.py"

SPEC = importlib.util.spec_from_file_location("project_memory_idx_test", SCRIPT)
hooks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hooks)


class ProjectMemoryIndexTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="pm_index_test_")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True)
        self.memory = self.workspace / ".workbuddy" / "memory"
        self.archive = self.memory / "archive"
        self.runtime = self.workspace / ".workbuddy" / ".hook-state"
        self.index_db = self.runtime / "index.sqlite3"

    def _seed_rich_corpus(self):
        self.memory.mkdir(parents=True, exist_ok=True)
        self.archive.mkdir(parents=True, exist_ok=True)
        today = date.today()
        yesterday = today - timedelta(days=1)
        old_day = today - timedelta(days=45)

        (self.memory / "MEMORY.md").write_bytes((
            "# 长期约定\n\n"
            "- 导出模块位于 `src/export.py`，支持 --flag-a 与 \"quoted\" 选项。\n"
            "- 德语大小写折叠样例：Straße 与 *star* 通配符字面量。\n"
            "~~~\n"
            f"<!-- project-memory-turn:{'e' * 32} -->\n"
            "~~~\n"
        ).encode("utf-8"))

        # Multi-section today log with cross-line match, >6 matching lines, bare time, legacy H1, receipts
        many_lines = "\n".join(f"- 重复命中行 {i}：导出超时 排查详情" for i in range(9))
        (self.memory / f"{today}.md").write_bytes((
            "## 09:00 修复空表导出超时\n\n"
            "- 根因在 `src/export.py`。\n"
            "- 验证分页游标正常。\n"
            f"\n<!-- project-memory-turn:{'1' * 32} -->\n\n"
            "## 11:30\n\n"
            "- 纯时间标题任务：--flag-a 与 OR NOT 关键词。\n\n"
            "# 旧式一级标题任务\n\n"
            f"{many_lines}\n"
            f"\n<!-- project-memory-turn:{'2' * 32} -->\n"
        ).encode("utf-8"))

        (self.memory / f"{yesterday}.md").write_bytes((
            "## 15:00 优化分页查询\n\n"
            "- 调整 `src/export.py` 缓存策略，避免重复导出超时。\n"
            "- 关键字：PMKEY_UNIQUE_ALPHA 与短词 锁。\n"
            f"\n<!-- codex-turn:{'3' * 32} -->\n"
        ).encode("utf-8"))

        (self.archive / f"{old_day}.md").write_bytes((
            "## 10:00 历史归档任务\n\n"
            "- 归档中的导出超时记录，含 `src/export.py` 和 PMKEY_ARCH_01。\n"
            f"\n<!-- project-memory-turn:{'4' * 32} -->\n"
        ).encode("utf-8"))

        (self.archive / "legacy-notes.md").write_bytes((
            "## 归档非日期文件\n\n"
            "- 保留在 --since 过滤中的导出超时记录。\n"
        ).encode("utf-8"))
        return today, yesterday, old_day

    def test_i1_and_i6_indexed_search_matches_direct_scan_byte_for_byte(self):
        today, yesterday, _ = self._seed_rich_corpus()
        project = hooks.ProjectMemory(self.workspace)

        # Build index first
        info = project.reindex()
        self.assertTrue(self.index_db.is_file())
        self.assertGreaterEqual(info["files"], 5)
        self.assertGreaterEqual(info["sections"], 6)

        queries = [
            (["导出超时"], None),
            (["导出超时"], yesterday),
            (["src/export.py", "分页游标"], None),
            (["--flag-a"], None),
            (['"quoted"'], None),
            (["*star*"], None),
            (["OR", "NOT"], None),
            (["STRASSE"], None),
            (["PMKEY_UNIQUE_ALPHA"], None),
            (["PMKEY_UNIQUE_ALPHA", "锁"], None),
            (["PMKEY_ARCH_01"], None),
            (["导出"], None),  # 2-char Chinese fallback
            (["锁"], None),  # 1-char Chinese fallback
            (["不存在的唯一词XYZ999"], None),
            (["1" * 32], None),  # receipt comment must NOT match
            (["e" * 32], None),  # fenced fake receipt SHOULD match verbatim
        ]
        for terms, since in queries:
            with self.subTest(terms=terms, since=since):
                direct = project.search_direct(terms, since=since)
                indexed = project.search(terms, since=since, use_index=True)
                self.assertEqual(indexed, direct)

        # Verify 40-item and 4500-char caps produce identical output and truncation counts
        bulk = self.memory / f"{today - timedelta(days=2)}.md"
        bulk_entries = [
            f"## 10:{i % 60:02d} 批量任务 {i:03d}\n\n- 公共词 BULK_CAP_TOKEN 第 {i:03d} 条详细说明 " + ("甲" * 90)
            for i in range(60)
        ]
        bulk.write_bytes(("\n\n".join(bulk_entries) + "\n").encode("utf-8"))
        self.assertEqual(
            project.search(["BULK_CAP_TOKEN"], use_index=True),
            project.search_direct(["BULK_CAP_TOKEN"]),
        )
        self.assertIn("另有", project.search(["BULK_CAP_TOKEN"], use_index=True))

    def test_i2_capability_probe_lazy_loading_and_fallback_status(self):
        self._seed_rich_corpus()
        project = hooks.ProjectMemory(self.workspace)

        # SessionStart must not create index.sqlite3
        out = hooks.handle_hook({
            "hook_event_name": "SessionStart",
            "cwd": str(self.workspace),
            "session_id": "s-lazy",
        })
        self.assertTrue(out)
        self.assertFalse(self.index_db.exists())

        # status reports unbuilt index without creating it
        st = project.status()
        self.assertIn("检索索引：", st)
        self.assertFalse(self.index_db.exists())

        # Simulate unavailable sqlite3 / FTS5 / trigram -> search falls back cleanly and status reports reason
        idx_mod = hooks._load_memory_index()
        self.assertIsNotNone(idx_mod)
        for fake_cap in (
            {"available": False, "sqlite_version": None, "reason": "sqlite3 模块不可用"},
            {"available": False, "sqlite_version": "3.45.0", "reason": "SQLite 缺少 FTS5 扩展"},
            {"available": False, "sqlite_version": "3.45.0", "reason": "FTS5 缺少 trigram 分词器"},
        ):
            with patch.object(idx_mod, "probe_capabilities", return_value=fake_cap):
                self.assertEqual(
                    project.search(["导出超时"], use_index=True),
                    project.search_direct(["导出超时"]),
                )
                self.assertIn(fake_cap["reason"], project.status())

    def test_i3_reindex_generations_receipts_table_and_locked_replace_protection(self):
        self._seed_rich_corpus()
        project = hooks.ProjectMemory(self.workspace)

        r1 = project.reindex()
        r2 = project.reindex()
        self.assertEqual(r2["generation"], r1["generation"] + 1)
        # No leftover temp files in .hook-state
        self.assertEqual(list(self.runtime.glob("index-*.tmp*")), [])

        # Verify receipts table contains only outside-fence real receipts (not fenced 'e'*32)
        conn = sqlite3.connect(self.index_db)
        try:
            receipts = {row[0] for row in conn.execute("SELECT receipt FROM receipts")}
            meta = dict(conn.execute("SELECT key, value FROM meta"))
        finally:
            conn.close()
        self.assertIn("1" * 32, receipts)
        self.assertIn("3" * 32, receipts)
        self.assertIn("4" * 32, receipts)
        self.assertNotIn("e" * 32, receipts)
        self.assertEqual(meta["complete"], "1")

        # Simulated Windows PermissionError during replace keeps existing usable DB and cleans staging file
        original_bytes = self.index_db.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError("locked by reader")):
            with self.assertRaises(OSError):
                project.reindex()
        self.assertEqual(self.index_db.read_bytes(), original_bytes)
        self.assertEqual(list(self.runtime.glob("index-*.tmp*")), [])
        self.assertEqual(project.search(["导出超时"]), project.search_direct(["导出超时"]))

    def test_i4_and_i5_incremental_sync_archive_racy_same_size_mtime_and_rollback(self):
        today, yesterday, _ = self._seed_rich_corpus()
        project = hooks.ProjectMemory(self.workspace)
        project.reindex()

        # 1. External edit + new file + deletion
        y_path = self.memory / f"{yesterday}.md"
        y_path.write_bytes(b"## 16:00 \xe6\x89\x8b\xe6\x94\xb9\xe6\x96\xb0\xe5\x86\x85\xe5\xae\xb9\n\n- \xe6\x96\xb0\xe8\xaf\x8d EXTERNAL_EDIT_901\n")
        self.assertEqual(project.search(["EXTERNAL_EDIT_901"]), project.search_direct(["EXTERNAL_EDIT_901"]))
        self.assertIn("EXTERNAL_EDIT_901", project.search(["EXTERNAL_EDIT_901"]))
        self.assertIn("未在项目记忆和归档中找到：", project.search(["PMKEY_UNIQUE_ALPHA"]))

        # 2. Same-size AND exact same-mtime edit right after indexing (racy-clean window)
        stat_before = y_path.stat()
        same_size_bytes = y_path.read_bytes().replace(b"EXTERNAL_EDIT_901", b"RACY_SAME_SZ_902!")
        self.assertEqual(len(same_size_bytes), stat_before.st_size)
        y_path.write_bytes(same_size_bytes)
        os.utime(y_path, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
        self.assertEqual(project.search(["RACY_SAME_SZ_902"]), project.search_direct(["RACY_SAME_SZ_902"]))
        self.assertIn("RACY_SAME_SZ_902", project.search(["RACY_SAME_SZ_902"]))

        # 3. Clock rollback with same size
        stat_mid = y_path.stat()
        rolled_bytes = y_path.read_bytes().replace(b"RACY_SAME_SZ_902!", b"CLOCK_BACK_SZ903!")
        self.assertEqual(len(rolled_bytes), stat_mid.st_size)
        y_path.write_bytes(rolled_bytes)
        older_ns = stat_mid.st_mtime_ns - 60_000_000_000
        os.utime(y_path, ns=(older_ns, older_ns))
        self.assertEqual(project.search(["CLOCK_BACK_SZ903"]), project.search_direct(["CLOCK_BACK_SZ903"]))
        self.assertIn("CLOCK_BACK_SZ903", project.search(["CLOCK_BACK_SZ903"]))

        # 4. Append & archive reflect immediately; index failure never fails append/archive
        project.append("# 增量追加任务\n\n- 关键词 APPEND_SYNC_904。\n", "a" * 32)
        self.assertIn("APPEND_SYNC_904", project.search(["APPEND_SYNC_904"]))
        project.archive(today)
        self.assertIn("CLOCK_BACK_SZ903", project.search(["CLOCK_BACK_SZ903"]))
        self.assertIn(f"archive/{yesterday}.md", project.search(["CLOCK_BACK_SZ903"]))

        # Broken index sync during append must not break append itself
        idx_mod = hooks._load_memory_index()
        with patch.object(idx_mod, "sync_if_exists", side_effect=OSError("disk full")):
            log, written = project.append("# 索引失败仍写入\n\n- 关键词 APPEND_SAFE_905。\n", "b" * 32)
        self.assertTrue(written)
        self.assertTrue(log.is_file())
        self.assertIn("APPEND_SAFE_905", project.search(["APPEND_SAFE_905"]))

        # 5. Incomplete rebuild marker forces clean rebuild
        conn = sqlite3.connect(self.index_db)
        try:
            conn.execute("UPDATE meta SET value = '0' WHERE key = 'complete'")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(project.search(["APPEND_SAFE_905"]), project.search_direct(["APPEND_SAFE_905"]))

    def test_i7_corrupt_db_stale_schema_lock_contention_and_parallel_ops(self):
        self._seed_rich_corpus()
        project = hooks.ProjectMemory(self.workspace)
        project.reindex()

        # 1. Corrupt/truncated DB -> search still returns exact output and recovers cleanly
        self.index_db.write_bytes(b"NOT A VALID SQLITE DATABASE" * 3)
        self.assertEqual(project.search(["导出超时"]), project.search_direct(["导出超时"]))

        # 2. Stale schema_version -> rebuilds cleanly
        project.reindex()
        conn = sqlite3.connect(self.index_db)
        try:
            conn.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(project.search(["导出超时"]), project.search_direct(["导出超时"]))

        # 3. Active exclusive lock contention -> search falls back transparently, append succeeds without blocking
        lock_conn = sqlite3.connect(self.index_db)
        try:
            lock_conn.execute("BEGIN EXCLUSIVE")
            self.assertEqual(project.search(["导出超时"]), project.search_direct(["导出超时"]))
            _, written = project.append("# 锁争用期间追加\n\n- 关键词 LOCK_CONTENTION_906。\n", "c" * 32)
            self.assertTrue(written)
        finally:
            lock_conn.rollback()
            lock_conn.close()
        self.assertIn("LOCK_CONTENTION_906", project.search(["LOCK_CONTENTION_906"]))

        # 4. Concurrent appends and searches across threads
        def worker(idx):
            if idx % 2 == 0:
                project.append(f"# 并发写入 {idx}\n\n- 标记 CONC_TOKEN_{idx:03d}。\n", f"{idx:032x}")
            else:
                res = project.search(["导出超时"])
                self.assertIn("导出超时", res)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(12)))
        for idx in range(0, 12, 2):
            self.assertIn(f"CONC_TOKEN_{idx:03d}", project.search([f"CONC_TOKEN_{idx:03d}"]))

    def test_i8_cli_no_index_reindex_and_standalone_packaged_copy(self):
        self._seed_rich_corpus()

        # Copy plugin package standalone to an isolated folder (verifying memory_index.py is packaged)
        standalone = self.root / "standalone-plugin"
        shutil.copytree(PACKAGE, standalone, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        standalone_script = standalone / "hooks" / "project_memory.py"
        self.assertTrue((standalone / "hooks" / "memory_index.py").is_file())

        # --no-index does not create index.sqlite3
        direct_out = subprocess.run(
            [sys.executable, "-B", str(standalone_script), "search", "导出超时", "--no-index", "--workspace", str(self.workspace)],
            cwd=self.workspace, capture_output=True, encoding="utf-8", check=True,
        ).stdout
        self.assertFalse(self.index_db.exists())

        # reindex builds DB and indexed search matches --no-index verbatim
        reindex_out = subprocess.run(
            [sys.executable, "-B", str(standalone_script), "reindex", "--workspace", str(self.workspace)],
            cwd=self.workspace, capture_output=True, encoding="utf-8", check=True,
        ).stdout
        self.assertIn("检索索引已重建", reindex_out)
        self.assertTrue(self.index_db.is_file())

        indexed_out = subprocess.run(
            [sys.executable, "-B", str(standalone_script), "search", "导出超时", "--workspace", str(self.workspace)],
            cwd=self.workspace, capture_output=True, encoding="utf-8", check=True,
        ).stdout
        self.assertEqual(indexed_out, direct_out)

        # PM_DISABLE_INDEX=1 forces direct scan
        env_disabled = subprocess.run(
            [sys.executable, "-B", str(standalone_script), "search", "导出超时", "--workspace", str(self.workspace)],
            cwd=self.workspace, capture_output=True, encoding="utf-8", check=True,
            env={**os.environ, "PM_DISABLE_INDEX": "1"},
        ).stdout
        self.assertEqual(env_disabled, direct_out)

    def test_review_fixes_long_path_newlines_prefix_order_null_bytes_clock_rollback_and_snapshot_error(self):
        # 1. Special Unicode/vertical newlines (\x0b, \x0c, \x85, \u2028, \u2029) & NUL bytes must match direct scan verbatim
        self.memory.mkdir(parents=True, exist_ok=True)
        self.archive.mkdir(parents=True, exist_ok=True)
        today = date.today()
        special_log = self.memory / f"{today}.md"
        special_log.write_bytes((
            "## 09:00 特殊字符与空字节\n\n"
            "- 含垂直制表符\x0b换页\x0c下一行\x85行分隔\u2028段分隔\u2029SPECIAL_NL_TOK\n"
            "- 含空字节假命中 a\x00bc\n\n"
            "## 10:00 真实命中\n\n"
            "- 真实词条 abc\n"
        ).encode("utf-8"))
        # 2. Prefix filenames in archive/ (a.md vs a.md.md) must preserve exact reverse order when ordered_ids=0
        (self.archive / "a.md").write_bytes(b"## 10:00 short\n\n- PREFIX_ORDER_TOK short\n")
        (self.archive / "a.md.md").write_bytes(b"## 10:00 long\n\n- PREFIX_ORDER_TOK long\n")

        project = hooks.ProjectMemory(self.workspace)
        project.reindex()
        self.assertEqual(project.search(["SPECIAL_NL_TOK"]), project.search_direct(["SPECIAL_NL_TOK"]))
        self.assertEqual(project.search(["abc"]), project.search_direct(["abc"]))
        self.assertNotIn("假命中", project.search(["abc"]))

        # Force ordered_ids=0 via incremental edit and verify a.md.md still precedes a.md
        (self.memory / f"{today - timedelta(days=1)}.md").write_bytes(b"## 08:00 inc\n\n- INC_FLIP_ORDER\n")
        self.assertEqual(project.search(["PREFIX_ORDER_TOK"]), project.search_direct(["PREFIX_ORDER_TOK"]))
        self.assertEqual(project.search(["PREFIX_ORDER_TOK"], since=today - timedelta(days=5)),
                         project.search_direct(["PREFIX_ORDER_TOK"], since=today - timedelta(days=5)))

        # 3. Clock rollback with exact same size AND exact same mtime_ns (now_ns < indexed_at_ns) must re-hash and detect edit
        conn = sqlite3.connect(self.index_db)
        try:
            future_ns = int((date.today().toordinal() + 1000) * 86400 * 1_000_000_000)
            conn.execute("UPDATE meta SET value = ? WHERE key = 'indexed_at_ns'", (str(future_ns),))
            conn.commit()
        finally:
            conn.close()
        st_before = (self.archive / "a.md").stat()
        replaced = (self.archive / "a.md").read_bytes().replace(b"PREFIX_ORDER_TOK", b"CLOCK_BACK_EXACT")
        self.assertEqual(len(replaced), st_before.st_size)
        (self.archive / "a.md").write_bytes(replaced)
        os.utime(self.archive / "a.md", ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
        self.assertEqual(project.search(["CLOCK_BACK_EXACT"]), project.search_direct(["CLOCK_BACK_EXACT"]))
        self.assertIn("CLOCK_BACK_EXACT", project.search(["CLOCK_BACK_EXACT"]))

        # 4. _SnapshotChanged during rebuild_index is converted into RuntimeError (not unhandled custom exception)
        idx_mod = hooks._load_memory_index()
        with patch.object(idx_mod, "_parse_file_for_index", side_effect=idx_mod._SnapshotChanged("busy.md")):
            with self.assertRaises(RuntimeError):
                project.reindex()

        # 5. Windows extended long path (\\?\) must support reindex, status, and indexed search cleanly
        if os.name == "nt":
            long_ws = self.root / ("deep_" + "a" * 55) / ("nest_" + "b" * 55) / "proj"
            long_ws.mkdir(parents=True)
            long_proj = hooks.ProjectMemory(long_ws)
            self.assertTrue(str(long_proj.root).startswith("\\\\?\\"))
            long_proj.append("# 长路径检索测试\n\n- 词条 LONG_PATH_INDEX_909。\n", None)
            info = long_proj.reindex()
            self.assertEqual(info["generation"], 1)
            info2 = long_proj.reindex()
            self.assertEqual(info2["generation"], 2)
            self.assertIn("已就绪", long_proj.status())
            self.assertEqual(long_proj.search(["LONG_PATH_INDEX_909"]), long_proj.search_direct(["LONG_PATH_INDEX_909"]))
            self.assertIn("LONG_PATH_INDEX_909", long_proj.search(["LONG_PATH_INDEX_909"]))


if __name__ == "__main__":
    unittest.main()
