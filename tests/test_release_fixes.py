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
