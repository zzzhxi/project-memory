"""Measure complete Python hook subprocesses on unchanged synthetic Git workspaces."""

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from bench_memory import collect_environment, generate_workspace_dataset, summarize_samples


def measure_turn(script, workspace, host, turn):
    runtime = workspace / ".workbuddy" / ".hook-state"
    if host == "codex":
        session = "bench"
        field, start = "hook_event_name", "UserPromptSubmit"
        payload = {"cwd": str(workspace), "session_id": session, "turn_id": str(turn)}
    else:
        session = "antigravity:bench"
        field, start = "hookEventName", "PreInvocation"
        payload = {"cwd": str(workspace), "conversationId": "bench", "workspacePaths": [str(workspace)],
                   "initialNumSteps": turn, "invocationNum": 0, "fullyIdle": True,
                   "terminationReason": "NO_TOOL_CALL"}
    state = runtime / (hashlib.sha256(session.encode()).hexdigest() + ".json")
    for event in ("SessionStart", start, "Stop"):
        data = json.dumps({**payload, field: event}).encode()
        t0 = time.perf_counter()
        try:
            proc = subprocess.run([sys.executable, "-B", str(script)], cwd=workspace, input=data,
                                  capture_output=True, timeout=10 if event == "SessionStart" else 15, check=True)
            ms = (time.perf_counter() - t0) * 1000
            result = json.loads(proc.stdout)
            if event == "SessionStart":
                text = (result["hookSpecificOutput"]["additionalContext"] if host == "codex"
                        else result["injectSteps"][0]["systemMessage"]["systemMessage"])
                ok = str(script) in text and "draft" in text and "read" in text
            elif event == start:
                baseline = json.loads(state.read_bytes())
                ok = result == {} and bool(baseline["before"]) and baseline["mode"] == "git"
            else:
                ok = result == {} and not state.exists()
            error = None if ok and not (runtime / "last-error.txt").exists() else "InvalidHookResult"
        except (subprocess.SubprocessError, OSError, KeyError, ValueError, TypeError, IndexError) as exc:
            ms = (time.perf_counter() - t0) * 1000
            error = type(exc).__name__
        yield event, ms, error
        if error:
            break


def benchmark(root, size=1000, warmup=5, runs=30, versions=("0.9.3", "1.0.0")):
    report = {"environment": collect_environment(), "size": size, "warmup": warmup, "runs": runs,
              "passed": True, "hosts": {}}
    with tempfile.TemporaryDirectory(prefix="pm_hooks_") as temp:
        workspace = Path(temp).resolve()
        report["dataset"] = generate_workspace_dataset(workspace, size)["manifest_sha256"]
        for host in ("codex", "antigravity"):
            groups = {version: {} for version in versions}
            for turn in range(warmup + runs):
                for version in versions if turn % 2 == 0 else reversed(versions):
                    script = root / version / "hooks" / "project_memory.py"
                    for event, ms, error in measure_turn(script, workspace, host, turn):
                        samples, failures = groups[version].setdefault(event, ([], []))
                        if error:
                            failures.append({"duration_ms": round(ms, 3), "reason": error, "turn": turn})
                            report["passed"] = False
                        elif turn >= warmup:
                            samples.append(ms)
            report["hosts"][host] = {
                version: {event: summarize_samples(*values) for event, values in events.items()}
                for version, events in groups.items()
            }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshots", type=Path, help="Directory produced by prepare_release.py.")
    args = parser.parse_args()
    root = args.snapshots.resolve()
    manifest = json.loads((root / "versions.json").read_bytes())
    versions = manifest["versions"]
    pair = ("1.0.0", manifest["candidate"]) if "candidate" in manifest else ("0.9.3", "1.0.0")
    for version in pair:
        for name, expected in versions[version]["files"].items():
            if hashlib.sha256((root / version / name).read_bytes()).hexdigest() != expected:
                parser.error(f"Snapshot changed for {version} {name}")
    output = benchmark(root, versions=pair)
    (root / "hook-times.json").write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    raise SystemExit(0 if output["passed"] else 1)
