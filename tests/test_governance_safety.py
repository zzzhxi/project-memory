"""Regression cases for 0.9.3. All destructive operations use synthetic workspaces."""

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from test_governance import hooks


A, B, C = ("t_" + char * 12 for char in "abc")


def task(tid, title, body):
    return f"## {title}\n\n{body}\n\n<!-- project-memory-task:{tid} -->\n\n"


class GovernanceSafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.p = hooks.ProjectMemory(self.root / "project")
        self.p.memory.mkdir(parents=True)
        self.log = self.p.memory / f"{date.today()}.md"
        self.log.write_bytes((task(A, "alphafoo", "short") + task(B, "betafoo", "keep")).encode())
        self.gov = hooks._load_memory_governance()
        self.journal = self.p.runtime / "purge-journal.json"
        self.draft = self.p.runtime / ("d" * 32 + ".md")

    def purge(self, tid=A, token=None, **kwargs):
        return self.gov.run_govern_purge(self.p, hooks, tid, reason="test", confirm_token=token, **kwargs)

    def apply(self, tid=A, **kwargs):
        return self.purge(tid, self.purge(tid, **kwargs)["confirm_token"], **kwargs)

    def states(self, indexed=False):
        return self.gov.evaluate_governance(self.p, hooks, use_index=indexed)["tasks"]

    def change(self, action, tid=A, **kwargs):
        return self.gov.run_govern_state_change(self.p, hooks, action, tid, reason="test", apply=True, **kwargs)

    def test_runtime_redirect_after_preview(self):
        outside = self.root / "independent"
        outside.mkdir()
        marker = outside / self.journal.name
        marker.write_bytes(b"must survive")
        token = self.purge()["confirm_token"]
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(self.p.runtime))
        else:
            self.p.runtime.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            self.purge(token=token)
        self.assertEqual(marker.read_bytes(), b"must survive")
        self.assertIn(A, self.log.read_text(encoding="utf8"))

    def test_shared_line_is_not_a_draft_match(self):
        self.p.ensure_runtime()
        common = "All tests pass on Windows."
        self.log.write_bytes(task(A, "taskA", common).encode())
        self.draft.write_bytes(("# taskB\n" + common + "\nkeep other work").encode())
        original = self.draft.read_bytes()
        self.assertFalse(self.purge()["impact"]["drafts"])
        self.apply()
        self.assertEqual(self.draft.read_bytes(), original)

    def test_short_and_multitask_drafts(self):
        self.p.ensure_runtime()
        original = b"# alphafoo\r\n\r\nshort\r\n"
        self.draft.write_bytes(original)
        multi = self.p.runtime / "saved-multi.md"
        keep = b"# second\nuntouched"
        multi.write_bytes(original + keep)
        self.apply()
        self.assertFalse(self.draft.exists())
        self.assertEqual(multi.read_bytes(), keep)

    def test_mixed_wrapper_and_non_utf8_bytes(self):
        other = task(B, "治理更正：人工复核", f"- 待办：检查\n- 治理：停用 {A}｜依据：test")
        keep = other.encode() + b"\xff\rkeep\x0b\nno trailing newline"
        bom = b"\xef\xbb\xbf"
        self.log.write_bytes(bom + task(A, "alpha", "short").encode() + keep)
        self.assertIn(B, [x["task_id"] for x in json.loads(self.p.recall("人工复核", as_json=True))["results"]])
        self.apply()
        expected = keep.replace(f"- 治理：停用 {A}｜依据：test\n".encode(), b"")
        self.assertEqual(self.log.read_bytes(), bom + expected)

    def test_derived_id_drift_refused_before_write(self):
        self.log.write_bytes(b"## legacy\nbody\n\n" * 2)
        first, second = self.states()
        self.change("suppress", second)
        before = self.log.read_bytes()
        with self.assertRaisesRegex(ValueError, "标识"):
            self.purge(first)
        self.assertEqual(before, self.log.read_bytes())
        self.assertEqual(self.states()[second]["status"], "invalidated")

    def test_draft_replacement_during_cleanup_is_preserved(self):
        self.p.ensure_runtime()
        self.draft.write_bytes(b"# alphafoo\nshort")
        original = hooks.atomic_write

        def replace_draft(path, content, **kwargs):
            original(path, content, **kwargs)
            if path == self.log:
                self.draft.write_bytes(b"# new\nindependent work")

        with patch.object(hooks, "atomic_write", replace_draft):
            with self.assertRaises(OSError):
                self.apply()
        self.assertEqual(self.draft.read_bytes(), b"# new\nindependent work")
        self.assertTrue(self.journal.exists())
        with self.assertRaises(OSError):
            self.p.append("# other\nkeep", None)
        with self.assertRaises(OSError):
            self.p.archive(date.today())
        result = self.apply()
        self.assertTrue(result["applied_summary"]["preserved_replacements"])
        self.assertEqual(self.draft.read_bytes(), b"# new\nindependent work")
        self.assertFalse(self.journal.exists())

    def test_interrupted_cleanup_resumes_even_when_target_is_gone(self):
        self.p.reindex()
        token = self.purge()["confirm_token"]
        unlink = Path.unlink

        def fail(path, *args, **kwargs):
            if path.name == "index.sqlite3":
                raise PermissionError("locked")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail):
            with self.assertRaises(OSError):
                self.purge(token=token)
        before = self.journal.read_bytes()
        self.assertNotIn(b"alphafoo", before)
        with self.assertRaises(ValueError):
            self.apply(B)
        self.assertEqual(before, self.journal.read_bytes())
        self.assertNotIn(A, self.states())
        self.assertEqual(self.purge()["confirm_token"], token)
        result = self.purge(token=token)
        self.assertTrue(result["resuming"])
        self.assertFalse(self.journal.exists())
        self.assertTrue(result["applied_summary"]["index_rebuilt_clean"])
        self.assertNotIn(b"alphafoo", (self.p.runtime / "index.sqlite3").read_bytes())

    def test_mid_rewrite_crash_and_rebuild_failure_are_recoverable(self):
        self.p.reindex()
        summary = self.p.memory / "MEMORY.md"
        summary.write_bytes(f"# Notes\nkeep\n- {A}\n".encode())
        token = self.purge(include_summary=True)["confirm_token"]
        write = hooks.atomic_write

        def fail(path, data, **kwargs):
            if path == self.log:
                raise PermissionError("locked")
            write(path, data, **kwargs)

        with patch.object(hooks, "atomic_write", fail), self.assertRaises(OSError):
            self.purge(token=token, include_summary=True)
        self.assertNotIn(A.encode(), summary.read_bytes())
        self.assertIn(A.encode(), self.log.read_bytes())
        with patch.object(hooks._load_memory_index(), "_rebuild_index", side_effect=RuntimeError("disk full")):
            with self.assertRaisesRegex(OSError, "重建失败"):
                self.purge(token=token, include_summary=True)
        self.assertEqual(json.loads(self.journal.read_bytes())["phase"], "rebuilding")
        self.purge(token=token, include_summary=True)
        self.assertFalse(self.journal.exists())

    def test_index_publication_cannot_race_markdown_rewrite(self):
        write = hooks.atomic_write
        attempted = []

        def competing_rebuild(path, data, **kwargs):
            if path == self.log:
                attempted.append(True)
                with self.assertRaises(OSError):
                    self.p.reindex()
            write(path, data, **kwargs)

        with patch.object(hooks, "atomic_write", competing_rebuild):
            self.apply()
        self.assertTrue(attempted)
        self.assertFalse((self.p.runtime / "index.sqlite3").exists())

    def test_legacy_or_corrupt_journals_are_never_overwritten(self):
        self.p.ensure_runtime()
        for original in [b"bad", b'{"phase":"cleanup_incomplete"}']:
            self.journal.write_bytes(original)
            with self.assertRaises(ValueError):
                self.apply()
            self.assertEqual(original, self.journal.read_bytes())

    def test_summary_baseline_restore_and_same_source_resuppression(self):
        summary = self.p.memory / "MEMORY.md"
        summary.write_bytes(f"# Rule\n- 治理：停用 {A}｜依据：expired".encode())
        self.assertEqual(self.change("restore")["new_status"], "active")
        self.log.write_bytes((task(A, "A", "test") + task(B, "B",
            f"- 治理：停用 {A}｜依据：old\n- 治理：恢复 {A}｜依据：new\n- 治理：停用 {A}｜依据：old")).encode())
        for indexed in (False, True):
            self.assertEqual(self.states(indexed)[A]["status"], "invalidated")

    def test_supersede_resolves_only_its_conflicts(self):
        self.log.write_bytes(self.log.read_bytes() + task(C, "review",
            f"- 治理：待核实 {A} 关联 {B}｜依据：conflict").encode())
        self.assertEqual(self.states()[B]["status"], "needs_review")
        self.change("supersede", by_id=B)
        for indexed in (True, False):
            state = self.states(indexed)
            self.assertEqual(state[A]["status"], "superseded")
            self.assertEqual(state[B]["status"], "active")
            self.assertEqual(state[B]["conflict_with"], [])
            self.assertEqual(state[B]["conflict_reasons"], [])

    def test_preview_and_apply_reject_hidden_events_and_inactive_replacement(self):
        self.change("suppress", B)
        original = self.log.read_bytes()
        for apply in (False, True):
            for opts in ({"by_id": B}, {"body": f"ok\n- 治理：恢复 {B}｜依据：another"},
                         {"body": f"ok\n<!-- project-memory-task:{C} -->"}):
                with self.assertRaises(ValueError):
                    self.gov.run_govern_state_change(self.p, hooks, "supersede", A,
                                                     reason="update", apply=apply, **opts)
        self.assertEqual(self.log.read_bytes(), original)

    def test_history_and_rejected_candidate_privacy(self):
        self.p.govern("suppress", target_id=A, reason="private_basis_31", apply=True)
        for as_json in (False, True):
            out = self.p.explain("betafoo", as_json=as_json)
            self.assertNotIn("alphafoo", out)
            self.assertNotIn("private_basis_31", out)
        history = self.p.recall("alphafoo", include_history=True)
        self.assertIn("治理时间线", history)
        self.assertIn("private_basis_31", history)

    def test_wal_diagnostics_leave_no_sidecars(self):
        self.p.reindex()
        conn = sqlite3.connect(self.p.runtime / "index.sqlite3")
        try:
            self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        finally:
            conn.close()
        before = {f.name: f.read_bytes() for f in self.p.runtime.iterdir()}
        self.assertEqual(json.loads(self.p.doctor(as_json=True))["index"]["state"], "ready")
        self.assertIn("alphafoo", self.p.explain("alphafoo"))
        self.assertEqual(before, {f.name: f.read_bytes() for f in self.p.runtime.iterdir()})

    def test_governance_precedes_candidate_limit(self):
        corpus = "".join(task(f"t_{i:012x}", "alphafoo",
            f"alphafoo\n- 治理：停用 t_{i:012x}｜依据：expired") for i in range(610))
        corpus += task(A, "alphafoo", "alphafoo " + "filler " * 50)
        corpus += "".join(task(f"t_{i:012x}", "noise", "other") for i in range(1000, 2400))
        self.log.write_bytes(corpus.encode())
        self.p.reindex()
        for indexed in (True, False):
            out = json.loads(self.p.explain("alphafoo", use_index=indexed, as_json=True))
            self.assertEqual(out["candidate_source"], "index" if indexed else "direct")
            self.assertEqual([item["task_id"] for item in out["results"]], [A])

    def test_index_manifest_binds_contents_not_size(self):
        self.p.ensure_runtime()
        db = self.p.runtime / "index.sqlite3"
        db.write_bytes(b"one")
        token = self.purge()["confirm_token"]
        db.write_bytes(b"two")
        with self.assertRaises(ValueError):
            self.purge(token=token)
        self.assertEqual(db.read_bytes(), b"two")
        self.assertIn(A.encode(), self.log.read_bytes())

    def test_active_wal_uses_direct_read_and_skips_diagnostic_open(self):
        self.p.reindex()
        conn = sqlite3.connect(self.p.runtime / "index.sqlite3")
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("UPDATE meta SET value='20' WHERE key='generation'")
            conn.commit()
            self.assertEqual(json.loads(self.p.doctor(as_json=True))["index"]["state"], "wal_pending")
            self.assertEqual(json.loads(self.p.explain("alphafoo", as_json=True))["candidate_source"], "direct")
        finally:
            conn.close()

    def test_restore_removes_stale_relation_but_keeps_history(self):
        self.change("supersede", by_id=B)
        self.change("restore")
        state = self.states()
        self.assertEqual(state[B]["relations"], [])
        self.assertEqual(state[B]["supersedes"], [])
        self.assertEqual(state[B]["history"][0]["op"], "supersede")

    def test_competing_reindex_finishes_before_confirmation_is_checked(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        original = hooks._load_memory_index()._parse_file_for_index
        started, release, waiting = Event(), Event(), Event()
        original_lock = hooks.append_lock

        def watch_lock(path):
            if started.is_set() and path.name == ".index.lock":
                waiting.set()
            return original_lock(path)

        def hold_snapshot(*args):
            data = original(*args)
            started.set()
            self.assertTrue(release.wait(10))
            return data

        token = self.purge()["confirm_token"]
        purge = hooks._load_memory_purge()
        plan = purge._plan

        def check_snapshot(*args):
            self.assertTrue(release.is_set(), "confirmation must wait for index publication")
            return plan(*args)

        with (patch.object(hooks._load_memory_index(), "_parse_file_for_index", hold_snapshot),
              patch.object(purge, "_plan", check_snapshot)):
            with ThreadPoolExecutor(2) as pool:
                rebuilding = pool.submit(self.p.reindex)
                self.assertTrue(started.wait(10))
                with patch.object(hooks, "append_lock", watch_lock):
                    clearing = pool.submit(self.purge, A, token)
                    try:
                        self.assertTrue(waiting.wait(5))
                        self.assertFalse(clearing.done())
                    finally:
                        release.set()
                rebuilding.result(timeout=15)
                with self.assertRaises(ValueError):
                    clearing.result(timeout=15)
        self.assertIn(A.encode(), self.log.read_bytes())
        self.apply()
        self.assertNotIn(b"alphafoo", (self.p.runtime / "index.sqlite3").read_bytes())

    def test_unrelated_single_note_reference_and_temp_backup_are_kept(self):
        self.p.ensure_runtime()
        note = f"# unrelated\n- follow up on {A}".encode()
        self.draft.write_bytes(note)
        backup = self.p.runtime / "index-extra.tmp.backup"
        backup.write_bytes(b"keep")
        os.utime(backup, (1, 1))
        self.p.reindex()
        preview = self.purge()
        self.assertEqual(preview["review_drafts"], [self.draft.relative_to(self.p.root).as_posix()])
        self.assertFalse(preview["impact"]["drafts"])
        self.apply()
        self.assertEqual(self.draft.read_bytes(), note)
        self.assertEqual(backup.read_bytes(), b"keep")

    def test_timestamp_and_inner_headings_match_append_format(self):
        self.p.ensure_runtime()
        self.draft.write_bytes(b"# 2026-12-31 09:10 alphafoo\n## Heading\nshort")
        self.log.write_bytes(task(A, "11:00 alphafoo", "### Heading\nshort").encode())
        self.apply()
        self.assertFalse(self.draft.exists())

    def test_leading_subheading_kept_in_replacement(self):
        self.change("supersede", body="## New conclusion\nchanged")
        self.assertIn(b"### New conclusion\nchanged", self.log.read_bytes())

    def test_pending_recovery_prevents_pruning_claimed_draft(self):
        self.p.ensure_runtime()
        claimed = self.p.runtime / ("saved-" + "a" * 32 + ".md")
        claimed.write_bytes(b"# claimed\npreserve")
        os.utime(claimed, (1, 1))
        self.journal.write_bytes(b'{"phase":"cleanup_incomplete"}')
        self.p.prune_state()
        self.assertEqual(claimed.read_bytes(), b"# claimed\npreserve")
        self.assertIn("人工核对", json.loads(self.p.doctor(as_json=True))["incomplete_purge_journal"]["recovery"])
