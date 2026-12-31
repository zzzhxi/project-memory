import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
BENCH_SCRIPT = REPO / "benchmarks" / "bench_memory.py"
CANDIDATE_SCRIPT = REPO / "plugins" / "project-memory" / "hooks" / "project_memory.py"


class BenchMemoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="pm_bench_test_")
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()

    def _import_bench(self):
        import importlib.util

        self.assertTrue(BENCH_SCRIPT.is_file(), f"Missing benchmark script: {BENCH_SCRIPT}")
        spec = importlib.util.spec_from_file_location("bench_memory", BENCH_SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_workspace_generator_is_deterministic_and_supports_git_and_walk_modes(self):
        bench = self._import_bench()
        dir_a = self.tmp / "w_a"
        dir_b = self.tmp / "w_b"
        manifest_a = bench.generate_workspace_dataset(dir_a, size=40, seed=812, git_repo=True, dirty_count=5, untracked_count=3)
        manifest_b = bench.generate_workspace_dataset(dir_b, size=40, seed=812, git_repo=True, dirty_count=5, untracked_count=3)

        self.assertEqual(manifest_a["seed"], 812)
        self.assertEqual(manifest_a["tracked_files"], manifest_b["tracked_files"])
        self.assertEqual(manifest_a["dirty_files"], manifest_b["dirty_files"])
        self.assertEqual(manifest_a["untracked_files"], manifest_b["untracked_files"])
        self.assertEqual(manifest_a["manifest_sha256"], manifest_b["manifest_sha256"])
        self.assertEqual(len(manifest_a["tracked_files"]), 40)
        self.assertEqual(len(manifest_a["dirty_files"]), 5)
        self.assertEqual(len(manifest_a["untracked_files"]), 3)

        status = subprocess.run(
            ["git", "status", "--porcelain", "-uall"],
            cwd=dir_a,
            capture_output=True,
            encoding="utf-8",
            check=True,
        ).stdout.splitlines()
        modified = [line for line in status if line.startswith(" M ")]
        untracked = [line for line in status if line.startswith("?? ")]
        self.assertEqual(len(modified), 5)
        self.assertEqual(len(untracked), 3)

        walk_dir = self.tmp / "w_walk"
        walk_manifest = bench.generate_workspace_dataset(walk_dir, size=25, seed=812, git_repo=False)
        self.assertFalse((walk_dir / ".git").exists())
        self.assertEqual(len(walk_manifest["tracked_files"]), 25)

    def test_memory_generator_is_deterministic_and_covers_required_edge_cases(self):
        bench = self._import_bench()
        ws_a = self.tmp / "m_a"
        ws_b = self.tmp / "m_b"
        ref_date = date(2026, 12, 31)
        manifest_a = bench.generate_memory_dataset(ws_a, task_count=150, seed=812, ref_date=ref_date, num_days=105)
        manifest_b = bench.generate_memory_dataset(ws_b, task_count=150, seed=812, ref_date=ref_date, num_days=105)

        self.assertEqual(manifest_a["manifest_sha256"], manifest_b["manifest_sha256"])
        self.assertEqual(manifest_a["task_count"], 150)
        self.assertGreaterEqual(manifest_a["daily_log_count"] + manifest_a["archive_log_count"], 100)
        self.assertGreater(manifest_a["archive_log_count"], 0)
        self.assertTrue((ws_a / ".workbuddy" / "memory" / "MEMORY.md").is_file())
        self.assertTrue(manifest_a["receipts"]["today"])
        self.assertTrue(manifest_a["receipts"]["archive"])
        self.assertTrue(manifest_a["receipts"]["miss"])
        today_log = ws_a / ".workbuddy" / "memory" / f"{ref_date.isoformat()}.md"
        today_bytes = today_log.read_bytes()
        self.assertGreater(len(today_bytes), 65536)
        self.assertNotIn(b"\r\n", today_bytes)
        self.assertNotIn(b"\r\n", (ws_a / ".workbuddy" / "memory" / "MEMORY.md").read_bytes())
        # Verify today_receipt truly straddles the 65,536-byte chunk boundary.
        token_bytes = manifest_a["receipts"]["today"].encode("ascii")
        pos = today_bytes.find(token_bytes)
        self.assertGreaterEqual(pos, 0)
        self.assertLess(pos, 65536)
        self.assertGreater(pos + len(token_bytes), 65536)

        # Verify loaded project_memory sees receipts accurately (today hit, archive hit, miss, fenced fake ignored)
        pm = bench.load_project_memory_module(CANDIDATE_SCRIPT)
        project = pm.ProjectMemory(ws_a)
        self.assertIsNotNone(project.existing_entry(manifest_a["receipts"]["today"], ref_date))
        self.assertIsNotNone(project.existing_entry(manifest_a["receipts"]["archive"], ref_date))
        self.assertIsNone(project.existing_entry(manifest_a["receipts"]["miss"], ref_date))
        self.assertIsNone(project.existing_entry(manifest_a["receipts"]["fenced_fake"], ref_date))

    def test_summarize_samples_uses_exact_ceil_percentiles_and_tracks_failures(self):
        bench = self._import_bench()
        # 20 samples: 1..20 -> ceil(0.5*20)=10th -> 10.0; ceil(0.95*20)=19th -> 19.0
        ok_summary = bench.summarize_samples([float(i) for i in range(20, 0, -1)], failures=[])
        self.assertEqual(ok_summary["count"], 20)
        self.assertEqual(ok_summary["p50_ms"], 10.0)
        self.assertEqual(ok_summary["p95_ms"], 19.0)
        self.assertEqual(ok_summary["max_ms"], 20.0)
        self.assertEqual(ok_summary["failure_count"], 0)
        self.assertEqual(ok_summary["failure_rate"], 0.0)
        self.assertTrue(ok_summary["passed"])

        fail_summary = bench.summarize_samples(
            [1.0, 2.0, 3.0],
            failures=[{"duration_ms": 5000.0, "reason": "ScanLimit"}],
        )
        self.assertEqual(fail_summary["failure_count"], 1)
        self.assertAlmostEqual(fail_summary["failure_rate"], 0.25)
        self.assertFalse(fail_summary["passed"])
        self.assertEqual(fail_summary["status"], "failed")
        self.assertEqual(len(fail_summary["failures"]), 1)

        # Over-limit fail-open passes only for expected ScanLimit/WalkLimit reasons, never crashes.
        ok_stress = bench.summarize_samples(
            [],
            failures=[{"duration_ms": 1200.0, "reason": "ScanLimit"}],
            allow_fail_open=True,
        )
        self.assertTrue(ok_stress["passed"])
        self.assertEqual(ok_stress["status"], "controlled_fail_open")

        bad_stress = bench.summarize_samples(
            [],
            failures=[{"duration_ms": 12.0, "reason": "RuntimeError"}],
            allow_fail_open=True,
        )
        self.assertFalse(bad_stress["passed"])
        self.assertEqual(bad_stress["status"], "failed")

    def test_top_two_slowest_ranks_failed_stage_and_ignores_skipped_stages(self):
        bench = self._import_bench()
        stages = {
            "git_probe": bench.summarize_samples([40.0, 42.0]),
            "listing": bench.summarize_samples(
                [],
                failures=[{"duration_ms": 1500.0, "reason": "WalkLimit"}],
                allow_fail_open=True,
            ),
            "path_filter": bench.summarize_samples(
                [], failures=[{"duration_ms": 0.0, "reason": "SkippedAfterWalkLimit"}]
            ),
            "dir_check": bench.summarize_samples(
                [], failures=[{"duration_ms": 0.0, "reason": "SkippedAfterWalkLimit"}]
            ),
            "file_stat": bench.summarize_samples(
                [], failures=[{"duration_ms": 0.0, "reason": "SkippedAfterWalkLimit"}]
            ),
            "sort_digest": bench.summarize_samples(
                [], failures=[{"duration_ms": 0.0, "reason": "SkippedAfterWalkLimit"}]
            ),
        }
        slowest = bench._top_two_slowest(stages)
        self.assertEqual(slowest[0]["stage"], "listing")
        self.assertTrue(slowest[0]["failed"])
        self.assertEqual(slowest[0]["p95_ms"], 1500.0)
        self.assertEqual(slowest[1]["stage"], "git_probe")

    def test_stage_profiling_uses_native_hook_when_available_and_catches_exceptions(self):
        bench = self._import_bench()
        ws = self.tmp / "native_ws"
        ws.mkdir()
        (ws / "a.py").write_bytes(b"x = 1\n")

        class FakeNativeProject:
            def __init__(self, root):
                self.root = root
                self._last_scan_mode = "git"

            def fingerprint(self):
                return "a" * 64

            def fingerprint_profile(self):
                return {
                    "fingerprint": "a" * 64,
                    "scan_mode": "git",
                    "stages": {
                        "git_probe": 1.5,
                        "listing": 4.2,
                        "path_filter": 0.3,
                        "dir_check": 0.8,
                        "file_stat": 1.1,
                        "sort_digest": 0.2,
                    },
                }

        class FakeNativeMod:
            ProjectMemory = FakeNativeProject

        res = bench._run_alternating_scan(
            ws, True, [("native", FakeNativeMod)], warmup=1, runs=2
        )
        self.assertEqual(res["native"]["stage_profiling"], "module_native")
        self.assertEqual(res["native"]["stages"]["listing"]["p50_ms"], 4.2)

        class CrashingProject:
            def __init__(self, root):
                self.root = root
                self._last_scan_mode = None

            def fingerprint(self):
                raise RuntimeError("boom")

        class CrashingMod:
            ProjectMemory = CrashingProject

        crash_res = bench._run_alternating_scan(
            ws, True, [("crash", CrashingMod)], warmup=0, runs=2
        )
        self.assertEqual(crash_res["crash"]["fingerprint"]["failure_count"], 2)
        self.assertFalse(crash_res["crash"]["fingerprint"]["passed"])
        self.assertEqual(crash_res["crash"]["fingerprint"]["failures"][0]["reason"], "RuntimeError")

    def test_memory_measurement_aligns_overview_with_ref_date_and_catches_errors(self):
        bench = self._import_bench()
        ws = self.tmp / "future_mem_ws"
        future_date = date(2099, 6, 15)
        manifest = bench.generate_memory_dataset(ws, task_count=30, seed=812, ref_date=future_date, num_days=10)
        pm = bench.load_project_memory_module(CANDIDATE_SCRIPT)

        overview_outputs = []
        orig_overview = pm.ProjectMemory.overview

        def spy_overview(project_self):
            out = orig_overview(project_self)
            overview_outputs.append(out)
            return out

        pm.ProjectMemory.overview = spy_overview
        sample = bench._measure_memory_and_startup_once(pm, CANDIDATE_SCRIPT, ws, manifest, future_date)
        self.assertIsNone(sample["overview"][1])
        self.assertTrue(overview_outputs)
        self.assertIn("日期日志", overview_outputs[0])
        self.assertIn("2099-06-15", overview_outputs[0])

    def test_git_untracked_is_decoupled_from_git_dirty_and_hashes_differ(self):
        bench = self._import_bench()
        both = bench.run_scan_benchmark(
            baseline_path=None,
            candidate_path=CANDIDATE_SCRIPT,
            sizes=[20],
            modes=["git_clean", "git_dirty_10", "git_untracked"],
            seed=812,
            warmup=0,
            runs=1,
            memory_tasks=20,
            memory_days=6,
            ref_date=date(2026, 12, 31),
        )
        solo = bench.run_scan_benchmark(
            baseline_path=None,
            candidate_path=CANDIDATE_SCRIPT,
            sizes=[20],
            modes=["git_untracked"],
            seed=812,
            warmup=0,
            runs=1,
            memory_tasks=20,
            memory_days=6,
            ref_date=date(2026, 12, 31),
        )
        by_mode = {g["mode"]: g for g in both["scan_groups"]}
        self.assertEqual(by_mode["git_untracked"]["dataset"]["dirty_count"], 0)
        self.assertEqual(
            by_mode["git_untracked"]["dataset"]["manifest_sha256"],
            solo["scan_groups"][0]["dataset"]["manifest_sha256"],
        )
        hashes = {
            by_mode["git_clean"]["dataset"]["manifest_sha256"],
            by_mode["git_dirty_10"]["dataset"]["manifest_sha256"],
            by_mode["git_untracked"]["dataset"]["manifest_sha256"],
        }
        self.assertEqual(len(hashes), 3)

    def test_scan_cli_runs_alternating_baseline_and_candidate_and_writes_report(self):
        bench = self._import_bench()
        report_path = self.tmp / "scan-report.json"
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(BENCH_SCRIPT),
                "scan",
                "--baseline",
                str(CANDIDATE_SCRIPT),
                "--candidate",
                str(CANDIDATE_SCRIPT),
                "--sizes",
                "30",
                "--modes",
                "git_clean",
                "git_dirty_10",
                "walk",
                "--seed",
                "812",
                "--warmup",
                "1",
                "--runs",
                "3",
                "--memory-tasks",
                "40",
                "--memory-days",
                "10",
                "--report",
                str(report_path),
            ],
            cwd=REPO,
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        self.assertTrue(report_path.is_file())
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["seed"], 812)
        self.assertEqual(report["ref_date"], bench.DEFAULT_REF_DATE.isoformat())
        self.assertEqual(report["runs"], 3)
        self.assertEqual(report["warmup"], 1)
        self.assertIn("environment", report)
        self.assertIn("sqlite_fts5", report["environment"])
        self.assertIn("sources", report)
        self.assertIn("baseline", report["sources"])
        self.assertIn("candidate", report["sources"])
        self.assertIn("scan_groups", report)

        group_keys = {(g["size"], g["mode"]) for g in report["scan_groups"]}
        self.assertEqual(group_keys, {(30, "git_clean"), (30, "git_dirty_10"), (30, "walk")})

        git_clean = next(g for g in report["scan_groups"] if g["size"] == 30 and g["mode"] == "git_clean")
        self.assertEqual(git_clean["baseline"]["stage_profiling"], "module_native")
        self.assertEqual(git_clean["candidate"]["stage_profiling"], "module_native")
        self.assertEqual(len(git_clean["baseline"]["fingerprint"]["samples_ms"]), 3)
        self.assertEqual(len(git_clean["candidate"]["fingerprint"]["samples_ms"]), 3)
        for stage in ("git_probe", "listing", "path_filter", "dir_check", "file_stat", "sort_digest"):
            self.assertIn(stage, git_clean["baseline"]["stages"])
            self.assertEqual(len(git_clean["baseline"]["stages"][stage]["samples_ms"]), 3)
        self.assertEqual(len(git_clean["baseline"]["slowest_stages"]), 2)

        for stage in ("overview", "receipt_today", "receipt_archive", "receipt_miss", "process_startup"):
            self.assertIn(stage, report["memory_and_startup"]["baseline"])
            self.assertEqual(len(report["memory_and_startup"]["baseline"][stage]["samples_ms"]), 3)

        self.assertIn("最慢", proc.stdout)

    def test_search_cli_verifies_output_parity_and_reports_build_hot_and_cli_metrics(self):
        report_path = self.tmp / "search-report.json"
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(BENCH_SCRIPT),
                "search",
                "--baseline",
                str(CANDIDATE_SCRIPT),
                "--candidate",
                str(CANDIDATE_SCRIPT),
                "--sizes",
                "120",
                "--seed",
                "812",
                "--warmup",
                "1",
                "--runs",
                "3",
                "--cli-runs",
                "2",
                "--report",
                str(report_path),
            ],
            cwd=REPO,
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        self.assertTrue(report_path.is_file())
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["benchmark"], "search")
        self.assertEqual(len(report["search_groups"]), 1)
        group = report["search_groups"][0]
        self.assertTrue(group["passed"])
        self.assertIn("cli_unique", proc.stdout)
        self.assertEqual(group["size"], 120)
        self.assertEqual(group["mismatch_count"], 0)
        self.assertGreater(group["index_size_bytes"], 0)
        self.assertGreater(group["cold_build_ms"], 0.0)
        self.assertGreater(group["incremental_update_ms"], 0.0)
        for qtype in ("unique", "common", "combined"):
            self.assertIn(qtype, group["hot_search"])
            self.assertEqual(len(group["hot_search"][qtype]["candidate"]["samples_ms"]), 3)
            self.assertEqual(len(group["hot_search"][qtype]["baseline"]["samples_ms"]), 3)
            self.assertIn("speedup_p50", group["hot_search"][qtype])
        self.assertEqual(len(group["cli_search"]["unique"]["candidate"]["samples_ms"]), 2)
        self.assertIn("speedup", proc.stdout.lower())

    def test_incremental_miss_echoing_query_is_a_failure(self):
        bench = self._import_bench()
        module = bench.load_project_memory_module(CANDIDATE_SCRIPT)
        search = module.ProjectMemory.search

        def miss(project, terms):
            if terms[0].startswith("PMKEY_INC_"):
                return "未在项目记忆和归档中找到：" + terms[0]
            return search(project, terms)

        with patch.object(bench, "load_project_memory_module", return_value=module), \
                patch.object(module.ProjectMemory, "search", miss):
            report = bench.run_search_benchmark(None, CANDIDATE_SCRIPT, sizes=[120], warmup=0, runs=1, cli_runs=0)
        group = report["search_groups"][0]
        self.assertFalse(group["passed"])
        self.assertEqual(group["mismatches"][0]["query_type"], "incremental")

    def test_search_rejects_incorrect_cli_output_even_on_success(self):
        bench = self._import_bench()
        with patch.object(bench, "_run_search_cli_once", return_value=(1.0, None, "wrong")) as cli:
            report = bench.run_search_benchmark(
                CANDIDATE_SCRIPT, CANDIDATE_SCRIPT, sizes=[120], warmup=2, runs=1, cli_runs=1,
            )
        group = report["search_groups"][0]
        self.assertEqual(cli.call_count, 6)
        self.assertEqual(len({call.args[1] for call in cli.call_args_list}), 2)
        self.assertFalse(group["passed"])
        self.assertIsNone(group["cli_search"]["unique"]["speedup_p50"])
        self.assertIsNone(group["hot_search"]["unique"]["speedup_p50"])
        with patch.object(bench, "run_search_benchmark", return_value=report):
            self.assertEqual(bench.main(["search"]), 1)
        self.assertEqual(group["mismatch_count"], 6)
        for which in ("baseline", "candidate"):
            result = group["cli_search"]["unique"][which]
            self.assertFalse(result["passed"])
            self.assertEqual(result["failures"][0]["reason"], "OutputMismatch")
            self.assertIsNone(result["p50_ms"])

    def test_release_hook_benchmark_checks_each_host_and_rejects_silent_failure(self):
        import runpy
        import shutil

        with patch.object(sys, "path", [str(BENCH_SCRIPT.parent), *sys.path]):
            benchmark = runpy.run_path(str(BENCH_SCRIPT.with_name("bench_hooks.py")))["benchmark"]
        for version in ("0.9.3", "1.0.0"):
            shutil.copytree(CANDIDATE_SCRIPT.parents[1], self.tmp / version)
        report = benchmark(self.tmp, size=8, warmup=0, runs=1)
        self.assertTrue(report["passed"], report["hosts"])
        for host, event in (("codex", "UserPromptSubmit"), ("antigravity", "PreInvocation")):
            for events in report["hosts"][host].values():
                self.assertEqual(set(events), {"SessionStart", event, "Stop"})
                self.assertTrue(all(result["count"] == 1 for result in events.values()))
        (self.tmp / "1.0.0/hooks/project_memory.py").write_text('print("{}")', encoding="utf-8")
        failed = benchmark(self.tmp, size=8, warmup=0, runs=1)
        self.assertFalse(failed["passed"])
        for host in failed["hosts"].values():
            self.assertEqual(host["1.0.0"]["SessionStart"]["failure_count"], 1)
            self.assertNotIn("Stop", host["1.0.0"])

    def test_release_question_map_rejects_ambiguous_or_missing_sources(self):
        import runpy
        import shutil

        with patch.object(sys, "path", [str(BENCH_SCRIPT.parent), *sys.path]):
            mapper = runpy.run_path(str(BENCH_SCRIPT.with_name("prepare_release.py")))["map_corpus"]
        fixtures = self.tmp / "fixtures"
        shutil.copytree(REPO / "benchmarks/fixtures/recall", fixtures)
        mapped = mapper(fixtures)
        self.assertEqual(len(mapped["questions"]), sum(mapped["manifest"]["counts"].values()))
        anchor = next(q["stale_distractors"][0] for q in mapped["questions"].values() if q["stale_distractors"])
        path = fixtures / "memory" / anchor["source"]
        raw = path.read_text(encoding="utf-8")
        self.assertEqual(raw.splitlines()[anchor["line"] - 1], anchor["heading"])
        for changed in (raw.replace(anchor["heading"], "## Missing"), raw + "\n" + anchor["heading"]):
            path.write_text(changed, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                mapper(fixtures)

    def test_release_recall_reports_one_sample_per_question(self):
        import runpy
        import shutil

        evaluate = runpy.run_path(str(BENCH_SCRIPT.with_name("eval_recall.py")))["evaluate_split"]
        fixtures = self.tmp / "fixtures"
        shutil.copytree(REPO / "benchmarks/fixtures/recall", fixtures)
        path = fixtures / "dev.json"
        subset = json.loads(path.read_bytes())[:3]
        path.write_text(json.dumps(subset), encoding="utf-8")
        script = self.tmp / "copy/hooks/project_memory.py"
        shutil.copytree(CANDIDATE_SCRIPT.parents[1], script.parents[1])
        for indexed in (True, False):
            result = evaluate(fixtures, "dev", use_index=indexed, script=script)
            self.assertEqual([s["id"] for s in result["query_samples"]], [q["id"] for q in subset])
            self.assertTrue(all(s["elapsed_ms"] > 0 for s in result["query_samples"]))
            self.assertEqual(result["index_bytes"] is not None, indexed)
            self.assertEqual(result["cold_build_ms"] is not None, indexed)
            self.assertEqual(result["dual_path_mismatches"], 0)

    def test_eval_recall_resolves_noncanonical_temp_path(self):
        import runpy
        import shutil
        from contextlib import contextmanager

        evaluate = runpy.run_path(str(BENCH_SCRIPT.with_name("eval_recall.py")))["evaluate_split"]
        fixtures = self.tmp / "fixtures_noncanon"
        shutil.copytree(REPO / "benchmarks/fixtures/recall", fixtures)
        path = fixtures / "dev.json"
        path.write_text(json.dumps(json.loads(path.read_bytes())[:1]), encoding="utf-8")
        noncanon_parent = self.tmp / "sub" / ".." / "actual_tmp"
        (self.tmp / "sub").mkdir(exist_ok=True)
        (self.tmp / "actual_tmp").mkdir(exist_ok=True)

        @contextmanager
        def fake_tempdir(*args, **kwargs):
            yield str(noncanon_parent)

        with patch("tempfile.TemporaryDirectory", side_effect=fake_tempdir):
            result = evaluate(fixtures, "dev", use_index=True, script=CANDIDATE_SCRIPT)
        self.assertEqual(result["dual_path_mismatches"], 0)
        self.assertIsNotNone(result["index_bytes"])


if __name__ == "__main__":
    unittest.main()
