#!/usr/bin/env python3
"""Benchmark and synthetic dataset generator for Project Memory."""

import argparse
import hashlib
import importlib.util
import json
import math
import os
import platform
import random
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path


GENERATOR_VERSION = "1.0.0"
REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CANDIDATE = REPO_ROOT / "plugins" / "project-memory" / "hooks" / "project_memory.py"
DEFAULT_SEED = 812
DEFAULT_REF_DATE = date(2026, 12, 31)
SUPPORTED_SCAN_MODES = ("git_clean", "git_dirty_10", "git_untracked", "walk")
STAGE_NAMES = ("git_probe", "listing", "path_filter", "dir_check", "file_stat", "sort_digest")
FAIL_OPEN_REASONS = {"ScanLimit", "WalkLimit", "GitTimeout"}
PROCESS_STARTUP_TIMEOUT_SECONDS = 15

CHINESE_TOPICS = (
    "修复空表导出超时",
    "优化分页查询索引",
    "调整缓存失效边界",
    "核对跨端回执去重",
    "补充长路径兼容处理",
    "排查归档日志乱序",
    "重构配置加载流程",
    "修复并发锁争用问题",
    "验证非 UTF-8 管道输出",
    "梳理工作树隔离策略",
)

CODE_PATHS = (
    "src/export.py",
    "src/query/pager.py",
    "src/cache/store.py",
    "plugins/project-memory/hooks/project_memory.py",
    "tests/test_hooks.py",
    "src/config/loader.py",
    "src/worker/lock_manager.py",
    "src/archive/rotator.py",
)

CODE_SYMBOLS = (
    "export_empty_sheet",
    "build_page_cursor",
    "invalidate_cache_entry",
    "ProjectMemory.fingerprint",
    "existing_entry",
    "daily_preview_with_omitted",
    "assign_todo_ids",
    "atomic_write",
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def load_project_memory_module(script_path: Path, tag: str = "pm"):
    resolved = Path(script_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Project Memory script not found: {resolved}")
    module_name = f"pm_bench_{tag}_{hashlib.sha256(str(resolved).encode('utf-8')).hexdigest()[:12]}"
    spec = importlib.util.spec_from_file_location(module_name, resolved)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load module spec from {resolved}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def detect_sqlite_fts5() -> dict:
    info = {
        "sqlite_version": sqlite3.sqlite_version,
        "fts5": False,
        "fts5_trigram": False,
    }
    try:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE t_fts USING fts5(content)")
            info["fts5"] = True
            conn.execute("CREATE VIRTUAL TABLE t_tri USING fts5(content, tokenize='trigram')")
            info["fts5_trigram"] = True
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return info


def collect_environment() -> dict:
    try:
        git_version = subprocess.run(
            ["git", "--version"],
            capture_output=True,
            encoding="utf-8",
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        git_version = "unavailable"
    sqlite_info = detect_sqlite_fts5()
    return {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "generator_version": GENERATOR_VERSION,
        "os": platform.system(),
        "os_release": platform.release(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "python_version": platform.python_version(),
        "python_executable": sys.executable,
        "git_version": git_version,
        "sqlite_version": sqlite_info["sqlite_version"],
        "sqlite_fts5": sqlite_info["fts5"],
        "sqlite_fts5_trigram": sqlite_info["fts5_trigram"],
    }


def percentile_ceil(sorted_values: list[float], fraction: float) -> float:
    index = max(1, math.ceil(fraction * len(sorted_values))) - 1
    return sorted_values[min(index, len(sorted_values) - 1)]


def summarize_samples(
    samples_ms: list[float],
    failures: list[dict] | None = None,
    *,
    allow_fail_open: bool = False,
) -> dict:
    failures = list(failures or [])
    total = len(samples_ms) + len(failures)
    failure_count = len(failures)
    failure_rate = (failure_count / total) if total else 0.0
    if samples_ms:
        ordered = sorted(samples_ms)
        p50 = round(percentile_ceil(ordered, 0.50), 3)
        p95 = round(percentile_ceil(ordered, 0.95), 3)
        maximum = round(ordered[-1], 3)
        minimum = round(ordered[0], 3)
        mean = round(sum(ordered) / len(ordered), 3)
    else:
        p50 = p95 = maximum = minimum = mean = None

    if total == 0:
        status = "failed"
        passed = False
    elif failure_count == 0:
        status = "passed"
        passed = True
    elif allow_fail_open and all(item.get("reason") in FAIL_OPEN_REASONS for item in failures):
        status = "controlled_fail_open"
        passed = True
    else:
        status = "failed"
        passed = False

    return {
        "count": len(samples_ms),
        "total_attempts": total,
        "min_ms": minimum,
        "p50_ms": p50,
        "p95_ms": p95,
        "max_ms": maximum,
        "mean_ms": mean,
        "failure_count": failure_count,
        "failure_rate": round(failure_rate, 6),
        "status": status,
        "passed": passed,
        "samples_ms": [round(val, 3) for val in samples_ms],
        "failures": failures,
    }


def _git_run(cwd: Path, *args: str) -> bytes:
    env = {
        **os.environ,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_AUTHOR_NAME": "PM Bench",
        "GIT_AUTHOR_EMAIL": "bench@example.invalid",
        "GIT_COMMITTER_NAME": "PM Bench",
        "GIT_COMMITTER_EMAIL": "bench@example.invalid",
    }
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        check=True,
        env=env,
    ).stdout


def _workspace_relative_paths(size: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    top_buckets = max(1, min(50, int(math.sqrt(max(1, size)) / 2) + 1))
    sub_buckets = max(1, min(20, max(1, size // (top_buckets * 5)) + 1))
    extensions = (".py", ".ts", ".json", ".md", ".txt")
    paths = []
    for i in range(size):
        top = f"pkg_{i % top_buckets:02d}"
        sub = f"mod_{(i // top_buckets) % sub_buckets:02d}"
        ext = extensions[rng.randrange(len(extensions))]
        paths.append(f"{top}/{sub}/file_{i:06d}{ext}")
    return sorted(paths)


def _write_deterministic_file(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def _state_manifest_sha256(base_sha256: str, dirty_files: list[str], untracked_files: list[str]) -> str:
    digest = hashlib.sha256()
    digest.update(base_sha256.encode("ascii"))
    for rel in sorted(dirty_files):
        digest.update(b"\0dirty:" + rel.encode("utf-8"))
    for rel in sorted(untracked_files):
        digest.update(b"\0untracked:" + rel.encode("utf-8"))
    return digest.hexdigest()


def _count_walk_entries(tracked_files: list[str], untracked_files: list[str], include_ignored_cache: bool, git_repo: bool) -> int:
    dirs: set[str] = set()
    for rel in (*tracked_files, *untracked_files):
        parts = rel.split("/")[:-1]
        for depth in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:depth]))
    extra = 0
    if include_ignored_cache:
        # __pycache__ directory itself is seen by scandir before being skipped.
        extra += 1
        if git_repo:
            extra += 3  # .gitignore, build_ignored, build_ignored/artifact.tmp
    return len(tracked_files) + len(untracked_files) + len(dirs) + extra


def apply_workspace_dirty_files(root: Path, tracked_files: list[str], dirty_count: int, seed: int) -> list[str]:
    if dirty_count <= 0 or not tracked_files:
        return []
    rng = random.Random(seed + 1009)
    count = min(dirty_count, len(tracked_files))
    chosen = sorted(rng.sample(tracked_files, count))
    for rel in chosen:
        target = root / rel
        original = target.read_bytes()
        updated = original + f"\n# dirty seed={seed} rel={rel}\n".encode("utf-8")
        target.write_bytes(updated)
    return chosen


def apply_workspace_untracked_files(root: Path, untracked_count: int, seed: int) -> list[str]:
    if untracked_count <= 0:
        return []
    created = []
    for i in range(untracked_count):
        rel = f"scratch_untracked/item_{i:04d}.txt"
        payload = f"untracked seed={seed} idx={i}\n".encode("utf-8")
        _write_deterministic_file(root / rel, payload)
        created.append(rel)
    return sorted(created)


def generate_workspace_dataset(
    root: Path,
    size: int,
    seed: int = DEFAULT_SEED,
    *,
    git_repo: bool = True,
    dirty_count: int = 0,
    untracked_count: int = 0,
    include_ignored_cache: bool = True,
) -> dict:
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    tracked_files = _workspace_relative_paths(size, seed)
    base_hash = hashlib.sha256()

    for idx, rel in enumerate(tracked_files):
        payload = f"# file={rel}\nseed={seed}\nindex={idx}\n".encode("utf-8")
        _write_deterministic_file(root / rel, payload)
        base_hash.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(payload).digest())

    if include_ignored_cache:
        _write_deterministic_file(root / "__pycache__" / "ignored_cache.pyc", b"\x00cached\n")
        if git_repo:
            _write_deterministic_file(root / ".gitignore", b"build_ignored/\n*.tmp\n")
            _write_deterministic_file(root / "build_ignored" / "artifact.tmp", b"ignored artifact\n")

    if git_repo:
        _git_run(root, "init", "-q")
        _git_run(root, "config", "core.autocrlf", "false")
        _git_run(root, "config", "gc.auto", "0")
        _git_run(root, "add", "-A")
        _git_run(root, "commit", "-q", "--no-verify", "-m", f"bench seed {seed} size {size}")

    dirty_files = apply_workspace_dirty_files(root, tracked_files, dirty_count, seed)
    untracked_files = apply_workspace_untracked_files(root, untracked_count, seed)
    base_sha256 = base_hash.hexdigest()
    manifest_sha256 = _state_manifest_sha256(base_sha256, dirty_files, untracked_files)
    total_entries = _count_walk_entries(tracked_files, untracked_files, include_ignored_cache, git_repo)

    return {
        "generator_version": GENERATOR_VERSION,
        "seed": seed,
        "size": size,
        "git_repo": git_repo,
        "tracked_files": tracked_files,
        "dirty_files": dirty_files,
        "untracked_files": untracked_files,
        "total_entries": total_entries,
        "base_manifest_sha256": base_sha256,
        "manifest_sha256": manifest_sha256,
    }


def _pad_entry_so_receipt_crosses_chunk(prefix_text: str, receipt: str, chunk_boundary: int = 65536) -> str:
    """Pad entry lines so the 32-hex receipt token strictly straddles chunk_boundary."""
    marker_prefix = "<!-- project-memory-turn:"
    marker_suffix = " -->"
    # Aim for the receipt token to start 16 bytes before chunk_boundary (ends 16 bytes after).
    target_marker_offset = chunk_boundary - 16 - len(marker_prefix)
    body = prefix_text
    current_bytes = len((body + "\n\n").encode("utf-8"))
    if current_bytes < target_marker_offset:
        pad_lines = []
        remaining = target_marker_offset - current_bytes
        line_template = "- chunk-pad " + ("x" * 100)
        line_step = len(line_template) + 1  # + "\n"
        while remaining > line_step + 24:
            pad_lines.append(line_template)
            remaining -= line_step
        if remaining > 1:
            # One extra "\n" separates body from the first pad line; adjust exact byte count.
            exact_chars = max(0, remaining - len("- pad ") - 1)
            pad_lines.append("- pad " + ("y" * exact_chars))
        if pad_lines:
            body = body + "\n" + "\n".join(pad_lines)
    # Fine-tune if off by a few bytes due to boundary arithmetic.
    actual_offset = len((body + "\n\n").encode("utf-8"))
    delta = target_marker_offset - actual_offset
    if delta > 0:
        body = body + ("z" * delta)
    return f"{body}\n\n{marker_prefix}{receipt}{marker_suffix}"


def generate_memory_dataset(
    workspace: Path,
    task_count: int = 1000,
    seed: int = DEFAULT_SEED,
    *,
    ref_date: date = DEFAULT_REF_DATE,
    num_days: int = 105,
) -> dict:
    workspace = Path(workspace).resolve()
    memory_dir = workspace / ".workbuddy" / "memory"
    archive_dir = memory_dir / "archive"
    memory_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)

    rng = random.Random(seed + 4242)
    actual_days = max(2, num_days)
    active_days = min(30, max(1, actual_days // 3))
    archive_days = actual_days - active_days

    fenced_fake_receipt = hashlib.sha256(f"fenced-fake-{seed}".encode("ascii")).hexdigest()[:32]
    summary_content = (
        "# 合成项目长期笔记\n\n"
        "- 导出模块入口：`src/export.py`，分页查询入口：`src/query/pager.py`。\n"
        "- 稳定约定：Python 3.13 运行回归测试，所有临时产物仅写入独立临时目录。\n"
        "- 围栏示例验证：\n"
        "~~~markdown\n"
        f"<!-- project-memory-turn:{fenced_fake_receipt} -->\n"
        "~~~\n"
    )
    (memory_dir / "MEMORY.md").write_bytes(summary_content.encode("utf-8"))

    day_entries: dict[date, list[str]] = {
        ref_date - timedelta(days=offset): [] for offset in range(actual_days)
    }
    ordered_days = sorted(day_entries.keys())
    today_receipt = hashlib.sha256(f"today-receipt-{seed}".encode("ascii")).hexdigest()[:32]
    archive_receipt = hashlib.sha256(f"archive-receipt-{seed}".encode("ascii")).hexdigest()[:32]
    miss_receipt = hashlib.sha256(f"miss-receipt-{seed}".encode("ascii")).hexdigest()[:32]

    open_todos = []
    for idx in range(task_count):
        if idx == 0:
            day = ref_date
        elif idx == 1:
            day = ordered_days[0]
        else:
            day = ordered_days[rng.randrange(actual_days)]

        topic = CHINESE_TOPICS[idx % len(CHINESE_TOPICS)]
        code_path = CODE_PATHS[rng.randrange(len(CODE_PATHS))]
        symbol = CODE_SYMBOLS[rng.randrange(len(CODE_SYMBOLS))]
        unique_token = f"PMKEY_{seed}_{idx:06d}"
        hour = 9 + (idx % 12)
        minute = (idx * 7) % 60

        if idx % 29 == 5:
            heading = f"# {topic}"
        elif idx % 31 == 7:
            heading = f"## {hour:02d}:{minute:02d}"
        else:
            heading = f"## {hour:02d}:{minute:02d} {topic}"

        lines = [
            heading,
            "",
            f"- 标识 `{unique_token}`，涉及 `{code_path}` 中的 `{symbol}`，已完成基线核对与验证。",
        ]
        if idx % 17 == 0:
            long_ref = f"https://example.invalid/tasks/{seed}/{idx}/" + ("segment/" * 12) + "report.html"
            lines.append(f"- 参考长链接与定位记录：{long_ref}，状态正常。")
        if idx % 19 == 0:
            lines.append("```python")
            lines.append(f"## 假标题 {unique_token}")
            lines.append(f"<!-- project-memory-turn:{fenced_fake_receipt} -->")
            lines.append("```")
        if idx % 23 == 0 and day >= ref_date - timedelta(days=25):
            todo_text = f"复核 {code_path} 的边界回归 {idx}"
            lines.append(f"- 待办：{todo_text}")
            if idx % 46 == 0:
                lines.append(f"- 已完成：{todo_text}")
            else:
                open_todos.append(todo_text)

        if idx == 0:
            entry_text = _pad_entry_so_receipt_crosses_chunk("\n".join(lines), today_receipt)
            day_entries[day].append(entry_text)
            continue
        if idx == 1:
            lines.append("")
            lines.append(f"<!-- codex-turn:{archive_receipt} -->")
        elif idx % 5 == 0:
            receipt = hashlib.sha256(f"task-{seed}-{idx}".encode("ascii")).hexdigest()[:32]
            lines.append("")
            lines.append(f"<!-- project-memory-turn:{receipt} -->")

        day_entries[day].append("\n".join(lines))

    archive_cutoff = ref_date - timedelta(days=active_days)
    daily_files = []
    archive_files = []
    manifest_hash = hashlib.sha256()
    manifest_hash.update(b"MEMORY.md\0" + sha256_file(memory_dir / "MEMORY.md").encode("ascii"))

    for day in ordered_days:
        entries = day_entries[day]
        if not entries:
            entries = [f"## 10:00 日常巡检 {day}\n\n- 合成占位记录，保持日志跨度稳定。"]
        content = "\n\n".join(entries) + "\n"
        if day <= archive_cutoff and archive_days > 0:
            target = archive_dir / f"{day.isoformat()}.md"
            archive_files.append(f"archive/{target.name}")
        else:
            target = memory_dir / f"{day.isoformat()}.md"
            daily_files.append(target.name)
        target.write_bytes(content.encode("utf-8"))
        rel = target.relative_to(memory_dir).as_posix()
        manifest_hash.update(rel.encode("utf-8") + b"\0" + sha256_file(target).encode("ascii"))

    return {
        "generator_version": GENERATOR_VERSION,
        "seed": seed,
        "ref_date": ref_date.isoformat(),
        "task_count": task_count,
        "daily_log_count": len(daily_files),
        "archive_log_count": len(archive_files),
        "open_todo_count": len(open_todos),
        "receipts": {
            "today": today_receipt,
            "archive": archive_receipt,
            "miss": miss_receipt,
            "fenced_fake": fenced_fake_receipt,
        },
        "manifest_sha256": manifest_hash.hexdigest(),
    }


def _measure_fingerprint_once(mod, workspace: Path) -> tuple[float | None, dict | None, str | None]:
    """Measure one clean end-to-end fingerprint() call without interleaved stage scans."""
    t0 = time.perf_counter()
    try:
        project = mod.ProjectMemory(workspace)
        fp_value = project.fingerprint()
        dur_ms = (time.perf_counter() - t0) * 1000.0
        scan_mode = getattr(project, "_last_scan_mode", None)
    except Exception as exc:
        dur_ms = (time.perf_counter() - t0) * 1000.0
        return None, {"duration_ms": round(dur_ms, 3), "reason": type(exc).__name__}, None
    if fp_value is None:
        return None, {"duration_ms": round(dur_ms, 3), "reason": "ScanLimit"}, scan_mode
    return dur_ms, None, scan_mode


def _measure_stages_once(mod, workspace: Path, is_git: bool) -> tuple[str, dict[str, tuple[float | None, dict | None]]]:
    """Measure segmented stages via native module hook if present, else reference 0.8.1 model."""
    try:
        project = mod.ProjectMemory(workspace)
    except Exception as exc:
        err = {"duration_ms": 0.0, "reason": type(exc).__name__}
        return "reference_081_model", {name: (None, err) for name in STAGE_NAMES}

    if hasattr(project, "fingerprint_profile"):
        t0 = time.perf_counter()
        try:
            profile = project.fingerprint_profile()
            raw_stages = profile.get("stages", {}) if isinstance(profile, dict) else {}
            stages = {}
            for name in STAGE_NAMES:
                val = raw_stages.get(name)
                if isinstance(val, (int, float)):
                    stages[name] = (float(val), None)
                elif isinstance(val, dict) and "reason" in val:
                    stages[name] = (None, val)
                else:
                    stages[name] = (0.0, None)
            return "module_native", stages
        except Exception as exc:
            dur = (time.perf_counter() - t0) * 1000.0
            err = {"duration_ms": round(dur, 3), "reason": type(exc).__name__}
            return "module_native", {name: (None, err) for name in STAGE_NAMES}

    stages: dict[str, tuple[float | None, dict | None]] = {}

    t0 = time.perf_counter()
    try:
        _ = mod.workspace_root(workspace)
        stages["git_probe"] = ((time.perf_counter() - t0) * 1000.0, None)
    except Exception as exc:
        dur = (time.perf_counter() - t0) * 1000.0
        stages["git_probe"] = (None, {"duration_ms": round(dur, 3), "reason": type(exc).__name__})

    if is_git:
        t0 = time.perf_counter()
        try:
            listing = mod.git_output(
                project.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "."
            )
        except Exception as exc:
            dur = (time.perf_counter() - t0) * 1000.0
            stages["listing"] = (None, {"duration_ms": round(dur, 3), "reason": type(exc).__name__})
            for downstream in ("path_filter", "dir_check", "file_stat", "sort_digest"):
                stages[downstream] = (None, {"duration_ms": 0.0, "reason": "SkippedAfterListingFailure"})
            return "reference_081_model", stages

        if listing is mod.GIT_TIMEOUT or listing is None:
            dur = (time.perf_counter() - t0) * 1000.0
            reason = "GitTimeout" if listing is mod.GIT_TIMEOUT else "GitUnavailable"
            stages["listing"] = (None, {"duration_ms": round(dur, 3), "reason": reason})
            for downstream in ("path_filter", "dir_check", "file_stat", "sort_digest"):
                stages[downstream] = (None, {"duration_ms": 0.0, "reason": "SkippedAfterListingFailure"})
            return "reference_081_model", stages

        raw_names = set(listing.split(b"\0")) - {b""}
        stages["listing"] = ((time.perf_counter() - t0) * 1000.0, None)

        # Mirror 0.8.1's exact candidate construction (including two fsdecode calls).
        t0 = time.perf_counter()
        candidates = []
        for name in raw_names:
            relative = os.fsdecode(name).replace(os.sep, "/")
            path = project.root / os.fsdecode(name)
            if any(part in mod.CACHE_DIRS for part in relative.split("/")[:-1]):
                continue
            if path.is_relative_to(project.memory) or path.is_relative_to(project.runtime):
                continue
            candidates.append((relative, path))
        stages["path_filter"] = ((time.perf_counter() - t0) * 1000.0, None)

        t0 = time.perf_counter()
        directories = {project.root: True}
        valid_candidates = []
        for relative, path in candidates:
            parent = path.parent
            if parent not in directories:
                directories[parent] = mod.same_resolved_path(parent)
            if directories[parent]:
                valid_candidates.append((relative, path))
        stages["dir_check"] = ((time.perf_counter() - t0) * 1000.0, None)

        t0 = time.perf_counter()
        rows = []
        for relative, path in valid_candidates:
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                rows.append((path, relative, info))
        stages["file_stat"] = ((time.perf_counter() - t0) * 1000.0, None)

        t0 = time.perf_counter()
        digest = hashlib.sha256()
        for _, relative, info in sorted(rows, key=lambda row: row[0]):
            metadata = (relative, info.st_size, info.st_mtime_ns)
            digest.update(json.dumps(metadata).encode("ascii"))
        _ = digest.hexdigest()
        stages["sort_digest"] = ((time.perf_counter() - t0) * 1000.0, None)
        return "reference_081_model", stages

    # Non-Git walk reference model
    deadline = time.monotonic() + getattr(mod, "WALK_TIME_LIMIT", 5)
    ignored = {".git", ".venv", "node_modules"} | getattr(mod, "CACHE_DIRS", set())
    limit = getattr(mod, "WALK_ENTRY_LIMIT", 50000)
    pending = [project.root]
    seen = 0
    listing_s = 0.0
    path_filter_s = 0.0
    dir_check_s = 0.0
    file_stat_s = 0.0
    rows = []
    walk_failed = None
    t_walk_start = time.perf_counter()
    while pending:
        if time.monotonic() > deadline:
            walk_failed = "WalkLimit"
            break
        directory = pending.pop()
        t_s = time.perf_counter()
        try:
            with os.scandir(directory) as scanner:
                entries = list(scanner)
        except OSError:
            listing_s += time.perf_counter() - t_s
            continue
        listing_s += time.perf_counter() - t_s
        for entry in entries:
            seen += 1
            if seen > limit or ((seen & 255) == 0 and time.monotonic() > deadline):
                walk_failed = "WalkLimit"
                break
            t_p = time.perf_counter()
            path = Path(entry.path)
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                path_filter_s += time.perf_counter() - t_p
                continue
            if is_dir:
                skip_dir = entry.name in ignored or path in (project.memory, project.runtime)
                path_filter_s += time.perf_counter() - t_p
                if skip_dir:
                    continue
                t_d = time.perf_counter()
                ok_dir = mod.same_resolved_path(path)
                dir_check_s += time.perf_counter() - t_d
                if ok_dir:
                    pending.append(path)
                continue
            path_filter_s += time.perf_counter() - t_p
            t_f = time.perf_counter()
            try:
                if entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    is_reg = stat.S_ISREG(info.st_mode)
                else:
                    info = None
                    is_reg = False
            except OSError:
                info = None
                is_reg = False
            file_stat_s += time.perf_counter() - t_f
            if is_reg:
                t_p2 = time.perf_counter()
                relative = os.path.relpath(path, project.root).replace(os.sep, "/")
                if not (path.is_relative_to(project.memory) or path.is_relative_to(project.runtime)):
                    rows.append((path, relative, info))
                path_filter_s += time.perf_counter() - t_p2
        if walk_failed:
            break

    if walk_failed:
        dur = (time.perf_counter() - t_walk_start) * 1000.0
        stages["listing"] = (None, {"duration_ms": round(dur, 3), "reason": walk_failed})
        for downstream in ("path_filter", "dir_check", "file_stat", "sort_digest"):
            stages[downstream] = (None, {"duration_ms": 0.0, "reason": "SkippedAfterWalkLimit"})
        return "reference_081_model", stages

    stages["listing"] = (listing_s * 1000.0, None)
    stages["path_filter"] = (path_filter_s * 1000.0, None)
    stages["dir_check"] = (dir_check_s * 1000.0, None)
    stages["file_stat"] = (file_stat_s * 1000.0, None)

    t0 = time.perf_counter()
    digest = hashlib.sha256()
    for _, relative, info in sorted(rows, key=lambda row: row[0]):
        metadata = (relative, info.st_size, info.st_mtime_ns)
        digest.update(json.dumps(metadata).encode("ascii"))
    _ = digest.hexdigest()
    stages["sort_digest"] = ((time.perf_counter() - t0) * 1000.0, None)
    return "reference_081_model", stages


def _measure_memory_and_startup_once(mod, script_path: Path, workspace: Path, mem_manifest: dict, ref_date: date) -> dict:
    project = mod.ProjectMemory(workspace)
    results = {}

    # Align ProjectMemory.overview()'s date.today() with the dataset's fixed ref_date.
    class _FixedDate(date):
        @classmethod
        def today(cls):
            return ref_date

    orig_date = getattr(mod, "date", None)
    t0 = time.perf_counter()
    try:
        if orig_date is not None:
            mod.date = _FixedDate
        _ = project.overview()
        results["overview"] = ((time.perf_counter() - t0) * 1000.0, None)
    except Exception as exc:
        dur = (time.perf_counter() - t0) * 1000.0
        results["overview"] = (None, {"duration_ms": round(dur, 3), "reason": type(exc).__name__})
    finally:
        if orig_date is not None:
            mod.date = orig_date

    for label, expect_hit in (("today", True), ("archive", True), ("miss", False)):
        token = mem_manifest["receipts"][label]
        t0 = time.perf_counter()
        try:
            found = project.existing_entry(token, ref_date)
            dur = (time.perf_counter() - t0) * 1000.0
            ok = (found is not None) if expect_hit else (found is None)
            failure = None if ok else {"duration_ms": round(dur, 3), "reason": f"UnexpectedReceiptResult:{label}"}
            results[f"receipt_{label}"] = (None if failure else dur, failure)
        except Exception as exc:
            dur = (time.perf_counter() - t0) * 1000.0
            results[f"receipt_{label}"] = (None, {"duration_ms": round(dur, 3), "reason": type(exc).__name__})

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [sys.executable, "-B", str(script_path)],
            cwd=workspace,
            input=b"{}",
            capture_output=True,
            timeout=PROCESS_STARTUP_TIMEOUT_SECONDS,
        )
        dur = (time.perf_counter() - t0) * 1000.0
        if proc.returncode != 0:
            results["process_startup"] = (
                None,
                {"duration_ms": round(dur, 3), "reason": f"ExitCode:{proc.returncode}"},
            )
        else:
            results["process_startup"] = (dur, None)
    except subprocess.TimeoutExpired:
        dur = (time.perf_counter() - t0) * 1000.0
        results["process_startup"] = (None, {"duration_ms": round(dur, 3), "reason": "ProcessTimeout"})
    except OSError as exc:
        dur = (time.perf_counter() - t0) * 1000.0
        results["process_startup"] = (None, {"duration_ms": round(dur, 3), "reason": type(exc).__name__})

    return results


def _top_two_slowest(stage_summaries: dict[str, dict]) -> list[dict]:
    ranked = []
    for name, summary in stage_summaries.items():
        if summary["p95_ms"] is not None:
            ranked.append((summary["p95_ms"], summary["p50_ms"] or 0.0, False, name))
            continue
        non_skipped = [
            float(item["duration_ms"])
            for item in summary.get("failures", [])
            if not str(item.get("reason", "")).startswith("SkippedAfter")
            and item.get("duration_ms") is not None
        ]
        if non_skipped:
            ordered = sorted(non_skipped)
            fail_p95 = round(percentile_ceil(ordered, 0.95), 3)
            fail_p50 = round(percentile_ceil(ordered, 0.50), 3)
            ranked.append((fail_p95, fail_p50, True, name))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [
        {
            "stage": name,
            "p50_ms": p50,
            "p95_ms": p95,
            "failed": is_failed,
        }
        for p95, p50, is_failed, name in ranked[:2]
    ]


def _empty_scan_accumulator() -> dict:
    return {
        "fingerprint": ([], []),
        "scan_modes": [],
        "stage_profiling": None,
        "stages": {name: ([], []) for name in STAGE_NAMES},
    }


def _finalize_scan_accumulator(acc: dict, *, allow_fail_open: bool = False) -> dict:
    stage_summaries = {
        name: summarize_samples(samples, fails, allow_fail_open=allow_fail_open)
        for name, (samples, fails) in acc["stages"].items()
    }
    return {
        "fingerprint": summarize_samples(*acc["fingerprint"], allow_fail_open=allow_fail_open),
        "scan_modes": sorted({m for m in acc["scan_modes"] if m is not None}),
        "stage_profiling": acc["stage_profiling"] or "reference_081_model",
        "stages": stage_summaries,
        "slowest_stages": _top_two_slowest(stage_summaries),
    }


def _run_alternating_scan(
    workspace: Path,
    is_git: bool,
    targets: list[tuple[str, object]],
    *,
    warmup: int,
    runs: int,
    allow_fail_open_by_label: dict[str, bool] | None = None,
    progress_label: str = "",
) -> dict:
    allow_map = allow_fail_open_by_label or {}
    accumulators = {label: _empty_scan_accumulator() for label, _ in targets}

    # Phase 1: Pure end-to-end fingerprint() sampling (no interleaved stage scans).
    for _ in range(warmup):
        for _, mod in targets:
            _measure_fingerprint_once(mod, workspace)

    for run_index in range(runs):
        order = targets if run_index % 2 == 0 else list(reversed(targets))
        for label, mod in order:
            ms, fail, scan_mode = _measure_fingerprint_once(mod, workspace)
            if fail is not None:
                accumulators[label]["fingerprint"][1].append(fail)
            else:
                accumulators[label]["fingerprint"][0].append(ms)
            accumulators[label]["scan_modes"].append(scan_mode)

    # Phase 2: Decoupled segmented stage profiling.
    stage_warmup = min(warmup, 2)
    for _ in range(stage_warmup):
        for _, mod in targets:
            _measure_stages_once(mod, workspace, is_git)

    for run_index in range(runs):
        order = targets if run_index % 2 == 0 else list(reversed(targets))
        for label, mod in order:
            profiling_kind, stages = _measure_stages_once(mod, workspace, is_git)
            accumulators[label]["stage_profiling"] = profiling_kind
            for name, (stage_ms, stage_fail) in stages.items():
                if stage_fail is not None:
                    accumulators[label]["stages"][name][1].append(stage_fail)
                else:
                    accumulators[label]["stages"][name][0].append(stage_ms)

    result = {
        label: _finalize_scan_accumulator(acc, allow_fail_open=allow_map.get(label, False))
        for label, acc in accumulators.items()
    }
    if progress_label:
        parts = []
        for label, summary in result.items():
            fp = summary["fingerprint"]
            parts.append(f"{label} P50={fp['p50_ms']} P95={fp['p95_ms']} fail={fp['failure_count']}")
        print(f"[bench] {progress_label}: " + " | ".join(parts), file=sys.stderr, flush=True)
    return result


def run_scan_benchmark(
    baseline_path: Path | None,
    candidate_path: Path,
    *,
    sizes: list[int],
    modes: list[str],
    seed: int = DEFAULT_SEED,
    warmup: int = 5,
    runs: int = 30,
    memory_tasks: int = 1000,
    memory_days: int = 105,
    ref_date: date = DEFAULT_REF_DATE,
) -> dict:
    candidate_path = Path(candidate_path).resolve()
    candidate_mod = load_project_memory_module(candidate_path, tag="candidate")
    sources = {
        "candidate": {
            "path": str(candidate_path),
            "sha256": sha256_file(candidate_path),
            "version": candidate_mod.plugin_version(),
        }
    }
    targets: list[tuple[str, object, Path]] = []
    if baseline_path is not None:
        baseline_resolved = Path(baseline_path).resolve()
        baseline_mod = load_project_memory_module(baseline_resolved, tag="baseline")
        sources["baseline"] = {
            "path": str(baseline_resolved),
            "sha256": sha256_file(baseline_resolved),
            "version": baseline_mod.plugin_version(),
        }
        targets.append(("baseline", baseline_mod, baseline_resolved))
    targets.append(("candidate", candidate_mod, candidate_path))
    mod_targets = [(label, mod) for label, mod, _ in targets]

    scan_groups = []
    with tempfile.TemporaryDirectory(prefix="pm_bench_run_") as tmp_dir:
        tmp_root = Path(tmp_dir).resolve()

        for size in sizes:
            git_modes = [m for m in modes if m.startswith("git_")]
            if git_modes:
                git_ws = tmp_root / f"w_git_{size}"
                manifest = generate_workspace_dataset(
                    git_ws, size=size, seed=seed, git_repo=True, dirty_count=0, untracked_count=0
                )
                base_sha = manifest["base_manifest_sha256"]

                if "git_clean" in git_modes:
                    res = _run_alternating_scan(
                        git_ws, True, mod_targets, warmup=warmup, runs=runs,
                        progress_label=f"size={size} mode=git_clean",
                    )
                    scan_groups.append({
                        "size": size,
                        "mode": "git_clean",
                        "dataset": {
                            "tracked_count": len(manifest["tracked_files"]),
                            "dirty_count": 0,
                            "untracked_count": 0,
                            "manifest_sha256": _state_manifest_sha256(base_sha, [], []),
                        },
                        **res,
                    })

                if "git_dirty_10" in git_modes:
                    dirty_applied = apply_workspace_dirty_files(git_ws, manifest["tracked_files"], 10, seed)
                    res = _run_alternating_scan(
                        git_ws, True, mod_targets, warmup=warmup, runs=runs,
                        progress_label=f"size={size} mode=git_dirty_10",
                    )
                    scan_groups.append({
                        "size": size,
                        "mode": "git_dirty_10",
                        "dataset": {
                            "tracked_count": len(manifest["tracked_files"]),
                            "dirty_count": len(dirty_applied),
                            "untracked_count": 0,
                            "manifest_sha256": _state_manifest_sha256(base_sha, dirty_applied, []),
                        },
                        **res,
                    })
                    # Restore clean tracked state so git_untracked is never coupled to git_dirty_10.
                    if "git_untracked" in git_modes:
                        _git_run(git_ws, "checkout", "--", ".")

                if "git_untracked" in git_modes:
                    untracked_applied = apply_workspace_untracked_files(git_ws, min(100, max(10, size // 100)), seed)
                    res = _run_alternating_scan(
                        git_ws, True, mod_targets, warmup=warmup, runs=runs,
                        progress_label=f"size={size} mode=git_untracked",
                    )
                    scan_groups.append({
                        "size": size,
                        "mode": "git_untracked",
                        "dataset": {
                            "tracked_count": len(manifest["tracked_files"]),
                            "dirty_count": 0,
                            "untracked_count": len(untracked_applied),
                            "manifest_sha256": _state_manifest_sha256(base_sha, [], untracked_applied),
                        },
                        **res,
                    })

            if "walk" in modes:
                walk_ws = tmp_root / f"w_walk_{size}"
                manifest = generate_workspace_dataset(walk_ws, size=size, seed=seed, git_repo=False)
                total_entries = manifest["total_entries"]
                allow_map = {
                    label: total_entries > getattr(mod, "WALK_ENTRY_LIMIT", 50000)
                    for label, mod in mod_targets
                }
                res = _run_alternating_scan(
                    walk_ws,
                    False,
                    mod_targets,
                    warmup=warmup,
                    runs=runs,
                    allow_fail_open_by_label=allow_map,
                    progress_label=f"size={size} mode=walk",
                )
                scan_groups.append({
                    "size": size,
                    "mode": "walk",
                    "stress_over_limit": any(allow_map.values()),
                    "dataset": {
                        "tracked_count": len(manifest["tracked_files"]),
                        "total_entries": total_entries,
                        "manifest_sha256": manifest["manifest_sha256"],
                    },
                    **res,
                })

        # Memory (overview + receipts) and process startup benchmark
        mem_ws = tmp_root / "m_workspace"
        mem_manifest = generate_memory_dataset(
            mem_ws, task_count=memory_tasks, seed=seed, ref_date=ref_date, num_days=memory_days
        )
        mem_keys = ("overview", "receipt_today", "receipt_archive", "receipt_miss", "process_startup")
        mem_acc = {label: {k: ([], []) for k in mem_keys} for label, _, _ in targets}
        for _ in range(warmup):
            for _, mod, script in targets:
                _measure_memory_and_startup_once(mod, script, mem_ws, mem_manifest, ref_date)
        for run_index in range(runs):
            order = targets if run_index % 2 == 0 else list(reversed(targets))
            for label, mod, script in order:
                sample = _measure_memory_and_startup_once(mod, script, mem_ws, mem_manifest, ref_date)
                for key, (ms, fail) in sample.items():
                    if fail is not None:
                        mem_acc[label][key][1].append(fail)
                    else:
                        mem_acc[label][key][0].append(ms)

        memory_and_startup = {
            "dataset": mem_manifest,
            **{
                label: {
                    key: summarize_samples(samples, fails)
                    for key, (samples, fails) in acc.items()
                }
                for label, acc in mem_acc.items()
            },
        }

    return {
        "benchmark": "scan",
        "seed": seed,
        "ref_date": ref_date.isoformat(),
        "warmup": warmup,
        "runs": runs,
        "sizes": sizes,
        "modes": modes,
        "environment": collect_environment(),
        "sources": sources,
        "scan_groups": scan_groups,
        "memory_and_startup": memory_and_startup,
    }


def format_scan_summary(report: dict) -> str:
    lines = [
        f"Project Memory Scan Benchmark (seed={report['seed']}, ref_date={report['ref_date']}, warmup={report['warmup']}, runs={report['runs']})",
        f"环境: {report['environment']['platform']} | Python {report['environment']['python_version']} | {report['environment']['git_version']}",
        "",
        "| 规模 | 模式 | 对象 | 扫描模式 | fingerprint P50/P95 (ms) | 状态/失败率 | 最慢两个环节 (P95 ms) |",
        "|---:|---|---|---|---|---:|---|",
    ]
    labels = [k for k in ("baseline", "candidate") if k in report["sources"]]
    for group in report["scan_groups"]:
        mode_label = f"{group['mode']} [over-limit]" if group.get("stress_over_limit") else group["mode"]
        for label in labels:
            entry = group[label]
            fp = entry["fingerprint"]
            scan_modes = ",".join(entry.get("scan_modes", [])) or "-"
            if fp["p50_ms"] is not None:
                fp_str = f"{fp['p50_ms']} / {fp['p95_ms']}"
            elif fp["failures"]:
                fail_durs = sorted(float(item["duration_ms"]) for item in fp["failures"] if item.get("duration_ms") is not None)
                fp_str = f"FAIL ({round(percentile_ceil(fail_durs, 0.95), 1)}ms)" if fail_durs else "FAIL"
            else:
                fp_str = "FAIL"
            status_str = f"{fp['status']} ({fp['failure_rate'] * 100:.1f}%)"
            slow_str = ", ".join(
                f"{item['stage']}={item['p95_ms']}" + (" [fail]" if item.get("failed") else "")
                for item in entry["slowest_stages"]
            )
            lines.append(
                f"| {group['size']} | {mode_label} | {label} | {scan_modes} | {fp_str} | {status_str} | {slow_str} |"
            )

    lines.extend([
        "",
        "记忆概况、回执与进程启动 (P50 / P95 ms):",
    ])
    mem = report["memory_and_startup"]
    for label in labels:
        parts = []
        for key in ("overview", "receipt_today", "receipt_archive", "receipt_miss", "process_startup"):
            s = mem[label][key]
            suffix = f" [fail={s['failure_count']}]" if s["failure_count"] else ""
            parts.append(f"{key}={s['p50_ms']}/{s['p95_ms']}{suffix}")
        lines.append(f"- {label}: " + ", ".join(parts))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bench_memory.py", description="Project Memory benchmark runner.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    scan = subparsers.add_parser("scan", help="Run workspace scan, overview, receipt, and startup benchmarks.")
    scan.add_argument("--baseline", type=Path, help="Path to baseline project_memory.py snapshot.")
    scan.add_argument("--candidate", type=Path, default=DEFAULT_CANDIDATE, help="Path to candidate project_memory.py.")
    scan.add_argument("--sizes", type=int, nargs="+", default=[1000, 10000], help="Workspace file counts.")
    scan.add_argument(
        "--modes",
        nargs="+",
        choices=SUPPORTED_SCAN_MODES,
        default=["git_clean", "git_dirty_10", "walk"],
        help="Workspace scan modes.",
    )
    scan.add_argument("--seed", type=int, default=DEFAULT_SEED)
    scan.add_argument("--warmup", type=int, default=5)
    scan.add_argument("--runs", type=int, default=30)
    scan.add_argument("--memory-tasks", type=int, default=1000)
    scan.add_argument("--memory-days", type=int, default=105)
    scan.add_argument("--ref-date", type=date.fromisoformat, default=DEFAULT_REF_DATE)
    scan.add_argument("--report", type=Path, help="Path to write full JSON benchmark report.")
    return parser


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "scan":
        report = run_scan_benchmark(
            baseline_path=args.baseline,
            candidate_path=args.candidate,
            sizes=args.sizes,
            modes=args.modes,
            seed=args.seed,
            warmup=args.warmup,
            runs=args.runs,
            memory_tasks=args.memory_tasks,
            memory_days=args.memory_days,
            ref_date=args.ref_date,
        )
        if args.report:
            report_path = args.report.resolve()
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_bytes((json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        print(format_scan_summary(report))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
