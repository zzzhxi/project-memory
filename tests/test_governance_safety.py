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

    def test_leading_subheading_kept_in_replacement(self):
        self.change("supersede", body="## New conclusion\nchanged")
        self.assertIn(b"### New conclusion\nchanged", self.log.read_bytes())
