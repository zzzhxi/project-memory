"""Regression cases for the 1.0.0 review, all using disposable projects."""

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from unittest.mock import patch

from test_governance_safety import A, B, hooks, task


class ReleaseFixTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.p = hooks.ProjectMemory(Path(temp.name).resolve())
        self.p.memory.mkdir(parents=True)
        self.log = self.p.memory / f"{date.today()}.md"
        self.log.write_bytes(task(A, "alphafoo", "update project_memory.py").encode())
        self.summary = self.p.memory / "MEMORY.md"
        self.db = self.p.runtime / "index.sqlite3"
        self.recall = hooks._load_memory_recall()

    def purge(self, token=None):
        return json.loads(self.p.govern("purge", target_id=A, reason="test", include_summary=True,
                                       confirm_token=token, as_json=True))

    def test_summary_saved_during_purge(self):
        self.summary.write_bytes(f"# Keep\nline\n- {A}\n".encode())
        token = self.purge()["confirm_token"]
        original = hooks.atomic_write

        def edit(path, data, **kwargs):
            if path == self.summary:
                with path.open("ab") as stream:
                    stream.write(b"concurrent change\n")
            original(path, data, **kwargs)

        with patch.object(hooks, "atomic_write", edit), self.assertRaises(OSError):
            self.purge(token)
        self.assertIn(b"concurrent change", self.summary.read_bytes())
        self.assertIn(A.encode(), self.log.read_bytes())

    def test_weak_draft_reference_preserved(self):
        self.p.ensure_runtime()
        draft = self.p.runtime / ("e" * 32 + ".md")
        note = f"# 下一轮计划\n- 待办：为 project_memory.py 增加回归用例，参考 {A}".encode()
        draft.write_bytes(note)
        plan = self.purge()
        self.assertFalse(plan["impact"]["drafts"])
        self.assertEqual(plan["review_drafts"], [draft.relative_to(self.p.root).as_posix()])
        self.purge(plan["confirm_token"])
        self.assertEqual(draft.read_bytes(), note)

    def test_concurrent_new_file_after_claim_is_never_overwritten(self):
        token = self.purge()["confirm_token"]
        before = self.log.read_bytes()
        publish = hooks.publish_exclusive

        def race(source, path):
            self.assertFalse(path.exists())
            path.write_bytes(b"independent save")
            publish(source, path)

        with patch.object(hooks, "publish_exclusive", race), self.assertRaisesRegex(OSError, "保留"):
            self.purge(token)
        self.assertEqual(self.log.read_bytes(), b"independent save")
        saved, = self.p.memory.glob("*.pending")
        self.assertEqual(saved.read_bytes(), before)
        self.log.rename(self.p.root / "reviewed")
        self.assertTrue(self.purge(token)["resuming"])
        self.assertFalse(saved.exists())
        self.assertNotIn(A.encode(), self.log.read_bytes())

    def test_failed_publication_restores_original(self):
        token = self.purge()["confirm_token"]
        before = self.log.read_bytes()
        publish = hooks.publish_exclusive

        def failure(source, path):
            if source.suffix != ".pending":
                raise PermissionError("failed publication")
            publish(source, path)

        with patch.object(hooks, "publish_exclusive", failure), self.assertRaises(PermissionError):
            self.purge(token)
        self.assertEqual(self.log.read_bytes(), before)
        self.assertTrue(self.purge(token)["resuming"])
        self.assertNotIn(A.encode(), self.log.read_bytes())

    def test_git_runtime_exposure_prevents_index_write(self):
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=self.p.root)

        git("init", "-q")
        (self.p.root / ".gitignore").write_bytes(b".workbuddy/memory/\n")
        self.p.runtime.mkdir()
        rule = self.p.runtime / ".gitignore"
        rule.write_bytes(b"*.json\n")
        self.assertEqual(self.p.search(["alphafoo"]), self.p.search_direct(["alphafoo"]))
        self.assertFalse(self.db.exists())
        with self.assertRaises(OSError):
            self.p.reindex()
        self.assertEqual(rule.read_bytes(), b"*.json\n")
        self.assertIn(".hook-state", self.p.status())
        self.assertEqual(json.loads(self.p.doctor(as_json=True))["git"]["status"], "runtime_exposed")
        rule.write_bytes(b"*\n")
        self.p.reindex()
        self.assertFalse(git("ls-files", "--others", "--exclude-standard", "--", ".workbuddy/"))
        git("add", "-f", "--", ".workbuddy/.hook-state/index.sqlite3")
        before = self.db.read_bytes()
        self.p.append("# New\nnew content", None)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(json.loads(self.p.doctor(as_json=True))["git"]["status"], "runtime_exposed")

    def test_large_corpus_recall_equivalence(self):
        main = task(A, "订单导出异常", "修复订单导出，处理超时。src\\export.py")
        extra = task(B, "related", f"see {A}")
        for n in (1999, 2000, 2001):
            self.log.write_bytes((main + extra + "## noise\nother\n" * (n - 2)).encode())
            self.assertEqual(self.p.reindex()["sections"], n)
            for query, files in [("订单导出超时", None), ("继续", ["src/export.py"])]:
                with self.subTest(n=n, query=query):
                    def run(use_index):
                        return self.recall.recall_tasks(self.p, hooks, query, file_filters=files,
                                                        use_index=use_index, include_explain=True)
                    indexed, direct = run(True), run(False)
                    self.assertEqual(indexed["candidate_source"], "index")
                    self.assertTrue(direct["results"])
                    self.assertEqual(indexed["results"], direct["results"])

    def test_ambiguous_suppression_stays_hidden(self):
        self.p.govern("suppress", target_id=A, reason="test", apply=True)
        archive = self.p.memory / "archive"
        archive.mkdir()
        (archive / "copy.md").write_bytes(task(A, "alphafoo", "duplicate").encode())
        for indexed in (True, False):
            payload = json.loads(self.p.explain("alphafoo", use_index=indexed, as_json=True))
            self.assertFalse(payload["results"])
            self.assertIn({"task_id": A, "reason": "ambiguous_task_id"}, payload["filtered_out"])
            history = json.loads(self.p.recall("alphafoo", use_index=indexed, include_history=True, as_json=True))
            self.assertEqual(history["results"][0]["governance"]["status"], "ambiguous")

    def test_index_detects_old_same_metadata_replacement(self):
        stamp = 1_600_000_000_000_000_000
        os.utime(self.log, ns=(stamp, stamp))
        self.p.reindex()
        other = self.p.root / "copy"
        other.write_bytes(self.log.read_bytes().replace(b"alphafoo", b"betatest"))
        os.utime(other, ns=(stamp, stamp))
        other.replace(self.log)
        self.assertEqual(json.loads(self.p.doctor(as_json=True))["index"]["state"], "stale")
        self.assertEqual(self.p.search(["alphafoo"]), self.p.search_direct(["alphafoo"]))
        self.assertEqual(self.p.search(["betatest"]), self.p.search_direct(["betatest"]))
        self.assertEqual(json.loads(self.p.doctor(as_json=True))["index"]["state"], "ready")
        self.log.write_bytes(self.log.read_bytes().replace(b"betatest", b"gammatag"))
        os.utime(self.log, ns=(stamp, stamp))
        self.assertEqual(json.loads(self.p.doctor(as_json=True))["index"]["state"], "stale")
        self.assertEqual(self.p.search(["gammatag"]), self.p.search_direct(["gammatag"]))
        self.assertEqual(json.loads(self.p.doctor(as_json=True))["index"]["state"], "ready")

    def test_bulk_metadata_matches_individual_file_checks(self):
        idx = hooks._load_memory_index()
        archive = self.p.memory / "archive"
        archive.mkdir()
        for i in range(500):
            (archive / f"导出记录-{i}.md").write_bytes(b"## hello\n" + b"a" * i)
        live = idx._collect_live_files(self.p)
        self.assertEqual(len(live), 501)
        with patch.object(idx, "_directory_snapshots", return_value=None):
            self.assertEqual(live, idx._collect_live_files(self.p))

    def test_damaged_fence_blocks_append(self):
        before = b"## old\n~~~python\nprint(1)\n"
        self.log.write_bytes(before)
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "围栏"):
                self.p.append("# ok\nnew", "f" * 32)
            self.assertEqual(self.log.read_bytes(), before)

    def test_synchronized_lock_burst(self):
        barrier = threading.Barrier(12, timeout=10)
        completed = []

        def writer(i):
            barrier.wait()
            with hooks.append_lock(self.p.memory / ".append.lock"):
                count = len(completed)
                time.sleep(0.02)
                self.assertEqual(len(completed), count)
                completed.append(i)

        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(writer, range(12)))
        self.assertCountEqual(completed, range(12))

    def test_archived_date_spelling_roundtrip(self):
        archive = self.p.memory / "archive"
        archive.mkdir()
        (archive / "20251201.md").write_bytes(b"## legacyXYZ\nlegacyXYZ issue")
        for indexed in (True, False):
            hit = self.recall.recall_tasks(self.p, hooks, "legacyXYZ", use_index=indexed)["results"][0]
            self.assertEqual(self.recall.expand_task(self.p, hooks, hit["task_id"])["source"], hit["source"])

    def test_summary_casing_agrees_with_filesystem(self):
        (self.p.memory / "memory.md").write_text("# summaryTopic\nexample", encoding="utf8")
        self.assertEqual(self.p.search(["summaryTopic"]), self.p.search_direct(["summaryTopic"]))
        if self.summary.exists():
            self.assertIn("example", self.p.search(["summaryTopic"]))

    def test_drafts_reject_reserved_metadata(self):
        before = self.log.read_bytes()
        for label in (f"project-memory-task:{A}", "project-memory-turn:" + "b"*32, "codex-turn:" + "c"*32):
            line = f"<!-- {label} -->"
            with self.assertRaises(ValueError):
                self.p.append("# normal\nbody\n# extra\n" + line, "e"*32)
            self.assertEqual(self.log.read_bytes(), before)
            hooks.task_entry("# example\n~~~\n" + line + "\n~~~", None, hooks.datetime.now())
