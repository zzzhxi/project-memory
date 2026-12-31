"""Evaluation harness for Project Memory 0.9.1 task recall & layered reading (R4, R7).

Measures Recall@K (macro average across answerable questions), per-category Recall@K,
first-correct-rank (MRR & mean rank), unanswerable false-positive rate, source
verifiability rate (via `expand`), dual-path (indexed vs direct) parity, and L0/L1/L2
character counts (with honest token counter status).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import tempfile
import time
from collections import defaultdict
from datetime import date
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "plugins" / "project-memory" / "hooks" / "project_memory.py"
DEFAULT_FIXTURES = REPO / "benchmarks" / "fixtures" / "recall"


def _load_hooks(script=SCRIPT):
    spec = importlib.util.spec_from_file_location("pm_eval_hooks", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _anchor_key(source: str, heading: str) -> tuple[str, str]:
    clean_heading = " ".join(heading.lstrip("# ").split())
    return (source, clean_heading)


def _result_matches_anchor(result: dict, anchor: dict) -> bool:
    if result["source"] != anchor["source"]:
        return False
    expected_title = " ".join(anchor["heading"].lstrip("# ").split())
    actual_title = " ".join(result["title"].lstrip("# ").split())
    return actual_title == expected_title


def _ablation_profiles(recall_mod):
    """R4 incremental ablation ladder: lexical baseline -> +title -> +files -> +symbols -> +todos -> +recency -> +references."""
    base = dict(recall_mod.DEFAULT_WEIGHTS)
    zeroed = {
        **base,
        "title": 0.0,
        "files": 0.0,
        "symbols": 0.0,
        "todos": 0.0,
        "recency": 0.0,
        "references": 0.0,
    }
    ladder = [
        ("1_lexical_only", dict(zeroed)),
        ("2_plus_title", {**zeroed, "title": base["title"]}),
        ("3_plus_files", {**zeroed, "title": base["title"], "files": base["files"]}),
        ("4_plus_symbols", {**zeroed, "title": base["title"], "files": base["files"], "symbols": base["symbols"]}),
        ("5_plus_todos", {
            **zeroed, "title": base["title"], "files": base["files"],
            "symbols": base["symbols"], "todos": base["todos"],
        }),
        ("6_plus_recency", {
            **zeroed, "title": base["title"], "files": base["files"],
            "symbols": base["symbols"], "todos": base["todos"], "recency": base["recency"],
        }),
        ("7_full_default", dict(base)),
    ]
    return ladder


def evaluate_split(
    fixtures_dir: Path,
    split: str,
    *,
    top_k: int = 5,
    use_index: bool = True,
    verify_dual_path: bool = True,
    verify_sources: bool = True,
    weights: dict | None = None,
    script: Path = SCRIPT,
):
    hooks = _load_hooks(script)
    recall_mod = hooks._load_memory_recall()
    manifest = json.loads((fixtures_dir / "manifest.json").read_text(encoding="utf-8"))
    ref_date = date.fromisoformat(manifest["ref_date"])
    questions = json.loads((fixtures_dir / f"{split}.json").read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory(prefix=f"pm_eval_{split}_") as tmp:
        ws = Path(tmp).resolve() / "workspace"
        mem = ws / ".workbuddy" / "memory"
        shutil.copytree(fixtures_dir / "memory", mem)
        project = hooks.ProjectMemory(ws)
        build_ms = index_bytes = None
        if use_index:
            idx = hooks._load_memory_index()
            if idx is not None:
                started = time.perf_counter()
                idx.rebuild_index(project, hooks, today=ref_date)
                build_ms = round((time.perf_counter() - started) * 1000, 3)
                index_bytes = (project.runtime / "index.sqlite3").stat().st_size

        answerable_recalls = []
        cat_recalls: dict[str, list[float]] = defaultdict(list)
        first_correct_ranks = []
        unanswerable_total = 0
        unanswerable_fp = 0
        sources_checked = 0
        sources_verified = 0
        dual_path_mismatches = 0
        l1_chars = []
        l2_chars = []
        l1_tokens_o200k = []
        l1_tokens_cl100k = []
        l2_tokens_o200k = []
        l2_tokens_cl100k = []
        failures = []

        try:
            import tiktoken as _tiktoken
            _enc_o200k = _tiktoken.get_encoding("o200k_base")
            _enc_cl100k = _tiktoken.get_encoding("cl100k_base")
            _tiktoken_ver = getattr(_tiktoken, "__version__", "unknown")
        except Exception:
            _enc_o200k = _enc_cl100k = None
            _tiktoken_ver = None

        # Measure L0 SessionStart overhead once
        ss_text = project.session_policy("eval-session")
        l0_chars = len(ss_text)
        l0_tokens_o200k = len(_enc_o200k.encode(ss_text)) if _enc_o200k else None
        l0_tokens_cl100k = len(_enc_cl100k.encode(ss_text)) if _enc_cl100k else None

        samples = []
        for q in questions:
            file_filters = [q["file_filter"]] if q.get("file_filter") else None
            started = time.perf_counter()
            payload = recall_mod.recall_tasks(
                project, hooks, q["query"],
                file_filters=file_filters,
                limit=top_k,
                use_index=use_index,
                weights=weights,
                today=ref_date,
            )
            results = payload["results"]
            l1_text = recall_mod.format_recall_text(hooks, payload, q["query"])
            samples.append({
                "id": q["id"], "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
                "results": len(results), "chars": len(l1_text),
            })
            l1_chars.append(len(l1_text))
            if _enc_o200k:
                l1_tokens_o200k.append(len(_enc_o200k.encode(l1_text)))
                l1_tokens_cl100k.append(len(_enc_cl100k.encode(l1_text)))

            if verify_dual_path:
                other = recall_mod.recall_tasks(
                    project, hooks, q["query"],
                    file_filters=file_filters,
                    limit=top_k,
                    use_index=not use_index,
                    weights=weights,
                    today=ref_date,
                )
                if [r["task_id"] for r in results] != [r["task_id"] for r in other["results"]]:
                    dual_path_mismatches += 1

            # Verify every returned source is genuinely expandable & matches authoritative Markdown
            if verify_sources:
                for r in results:
                    sources_checked += 1
                    try:
                        exp = recall_mod.expand_task(project, hooks, r["task_id"], today=ref_date)
                        if exp["source"] == r["source"] and exp["start_line"] == r["start_line"]:
                            sources_verified += 1
                        l2_text = recall_mod.format_expand_text(hooks, exp)
                        l2_chars.append(len(l2_text))
                        if _enc_o200k:
                            l2_tokens_o200k.append(len(_enc_o200k.encode(l2_text)))
                            l2_tokens_cl100k.append(len(_enc_cl100k.encode(l2_text)))
                    except Exception:
                        pass

            if q["unanswerable"]:
                unanswerable_total += 1
                if results:
                    unanswerable_fp += 1
                    failures.append({
                        "id": q["id"],
                        "category": "unanswerable",
                        "query": q["query"],
                        "got_titles": [r["title"] for r in results[:3]],
                    })
                continue

            # Roadmap 5.2 metric: distinct matched target groups in top K / total required target groups
            target_groups = q["acceptable_targets"]
            matched_groups = set()
            first_rank = None
            for rank, res in enumerate(results[:top_k], 1):
                for g_idx, group in enumerate(target_groups):
                    if any(_result_matches_anchor(res, anc) for anc in group):
                        matched_groups.add(g_idx)
                        if first_rank is None:
                            first_rank = rank
            q_recall = len(matched_groups) / len(target_groups) if target_groups else 1.0
            answerable_recalls.append(q_recall)
            cat_recalls[q["category"]].append(q_recall)
            if first_rank is not None:
                first_correct_ranks.append(first_rank)
            if q_recall < 1.0:
                failures.append({
                    "id": q["id"],
                    "category": q["category"],
                    "query": q["query"],
                    "recall": q_recall,
                    "expected": [[a["heading"] for a in grp] for grp in target_groups],
                    "got": [f"{r['source']} | {r['title']} ({r['score']})" for r in results[:top_k]],
                })

        macro_recall = sum(answerable_recalls) / len(answerable_recalls) if answerable_recalls else 0.0
        by_category = {
            cat: {
                "count": len(vals),
                "recall_at_k": round(sum(vals) / len(vals), 4),
            }
            for cat, vals in sorted(cat_recalls.items())
        }
        fp_rate = unanswerable_fp / unanswerable_total if unanswerable_total else 0.0
        source_acc = sources_verified / sources_checked if sources_checked else 1.0
        mrr = (
            sum(1.0 / r for r in first_correct_ranks) / len(answerable_recalls)
            if answerable_recalls else 0.0
        )
        mean_first_rank = (
            sum(first_correct_ranks) / len(first_correct_ranks)
            if first_correct_ranks else None
        )

        return {
            "split": split,
            "top_k": top_k,
            "use_index": use_index,
            "generator_version": manifest["generator_version"],
            "answerable_count": len(answerable_recalls),
            "macro_recall_at_k": round(macro_recall, 4),
            "by_category": by_category,
            "mrr": round(mrr, 4),
            "mean_first_correct_rank": round(mean_first_rank, 3) if mean_first_rank is not None else None,
            "unanswerable_fp": unanswerable_fp,
            "unanswerable_total": unanswerable_total,
            "unanswerable_fp_rate": round(fp_rate, 4),
            "sources_verified": sources_verified,
            "sources_checked": sources_checked,
            "source_verifiability_rate": round(source_acc, 4),
            "dual_path_mismatches": dual_path_mismatches,
            "context_chars": {
                "l0_session_start": l0_chars,
                "l1_recall_max": max(l1_chars) if l1_chars else 0,
                "l1_recall_avg": round(sum(l1_chars) / len(l1_chars), 1) if l1_chars else 0,
                "l2_expand_max": max(l2_chars) if l2_chars else 0,
                "l2_expand_avg": round(sum(l2_chars) / len(l2_chars), 1) if l2_chars else 0,
                "token_counter": (
                    f"tiktoken {_tiktoken_ver} (o200k_base, cl100k_base)"
                    if _enc_o200k
                    else "unverified (no model tokenizer installed; character counts reported only)"
                ),
                **(
                    {
                        "tokens_o200k_base": {
                            "l0_session_start": l0_tokens_o200k,
                            "l1_recall_max": max(l1_tokens_o200k) if l1_tokens_o200k else 0,
                            "l1_recall_avg": round(sum(l1_tokens_o200k) / len(l1_tokens_o200k), 1) if l1_tokens_o200k else 0,
                            "l2_expand_max": max(l2_tokens_o200k) if l2_tokens_o200k else 0,
                            "l2_expand_avg": round(sum(l2_tokens_o200k) / len(l2_tokens_o200k), 1) if l2_tokens_o200k else 0,
                        },
                        "tokens_cl100k_base": {
                            "l0_session_start": l0_tokens_cl100k,
                            "l1_recall_max": max(l1_tokens_cl100k) if l1_tokens_cl100k else 0,
                            "l1_recall_avg": round(sum(l1_tokens_cl100k) / len(l1_tokens_cl100k), 1) if l1_tokens_cl100k else 0,
                            "l2_expand_max": max(l2_tokens_cl100k) if l2_tokens_cl100k else 0,
                            "l2_expand_avg": round(sum(l2_tokens_cl100k) / len(l2_tokens_cl100k), 1) if l2_tokens_cl100k else 0,
                        },
                    }
                    if _enc_o200k
                    else {}
                ),
            },
            "failure_count": len(failures),
            "sample_failures": failures[:15],
            "cold_build_ms": build_ms,
            "index_bytes": index_bytes,
            "query_samples": samples,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES)
    parser.add_argument("--script", type=Path, default=SCRIPT, help="Path to a frozen Project Memory script.")
    parser.add_argument("--split", choices=("dev", "holdout"), required=True)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--no-index", action="store_true")
    parser.add_argument("--ablation", action="store_true", help="Run R4 incremental feature ablation ladder.")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    if args.ablation:
        recall_mod = _load_hooks(args.script.resolve())._load_memory_recall()
        ablation = {}
        for name, weights in _ablation_profiles(recall_mod):
            res = evaluate_split(
                args.fixtures, args.split, top_k=args.top_k, script=args.script.resolve(),
                use_index=not args.no_index, verify_dual_path=False, verify_sources=False, weights=weights,
            )
            ablation[name] = {
                "macro_recall_at_k": res["macro_recall_at_k"],
                "mrr": res["mrr"],
                "unanswerable_fp": f"{res['unanswerable_fp']}/{res['unanswerable_total']}",
                "unanswerable_fp_rate": res["unanswerable_fp_rate"],
                "by_category": res["by_category"],
            }
        output = {"split": args.split, "top_k": args.top_k, "ablation": ablation}
    else:
        output = evaluate_split(
            args.fixtures, args.split, top_k=args.top_k, script=args.script.resolve(),
            use_index=not args.no_index, verify_dual_path=True,
        )

    rendered = json.dumps(output, ensure_ascii=False, indent=2)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(rendered + "\n", encoding="utf-8")
    if args.report:
        output.pop("query_samples", None)
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
