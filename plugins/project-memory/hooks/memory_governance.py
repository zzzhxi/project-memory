"""Memory governance, state events, curation suggestions, purge, and diagnostics (0.9.2)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path


SCHEMA_VERSION = 1

TASK_TYPES = ("decision", "fix", "convention", "todo")
TYPE_ALIASES = {
    "决策": "decision",
    "decision": "decision",
    "修复": "fix",
    "fix": "fix",
    "约定": "convention",
    "convention": "convention",
    "待办": "todo",
    "todo": "todo",
}
TYPE_LABELS_ZH = {
    "decision": "决策",
    "fix": "修复",
    "convention": "约定",
    "todo": "待办",
}
STATUS_LABELS_ZH = {
    "active": "有效",
    "superseded": "已替代",
    "invalidated": "已失效",
    "needs_review": "待核实",
}
RELATION_LABELS_ZH = {
    "supersedes": "替代",
    "references": "引用",
    "relates": "关联",
}

FENCE_LINE_RE = re.compile(r"^ {0,3}(~{3,}|\x60{3,})(.*)$")
TYPE_LINE_RE = re.compile(
    r"^[ \t]*(?:[-*+][ \t]+)?(?:\*\*)?(?:类型|type)(?:\*\*)?[：:](?:\*\*)?[ \t]*(?P<val>\S.*?)[ \t]*$",
    re.IGNORECASE,
)
GOV_PREFIX_RE = re.compile(
    r"^[ \t]*(?:[-*+][ \t]+)?(?:\*\*)?(?:治理|governance)(?:\*\*)?[：:](?:\*\*)?[ \t]*(?P<rest>.*?)[ \t]*$",
    re.IGNORECASE,
)
GOV_BASIS_SPLIT_RE = re.compile(r"[｜|；;][ \t]*(?:依据|原因|reason)[：:][ \t]*(?P<reason>.+)$", re.IGNORECASE)

VALID_TASK_ID_RE = re.compile(
    r"^(?:t_[0-9a-f]{12}|d_(?:mem|\d{8}|a[0-9a-f]{7})_[1-9]\d*_[0-9a-f]{12})$"
)

# Structured runtime/tool version claims for conflict detection (active conventions/decisions only).
VERSION_CLAIM_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-/])"
    r"(python|node\.?js|node|postgresql|postgres|mysql|redis|sqlite|golang|go|java|jdk|rust|ruby|php)"
    r"[ \t]*[vV]?(\d+(?:\.\d+){0,2})"
    r"(?![A-Za-z0-9_.\-/])",
    re.IGNORECASE,
)
SUBJECT_ALIASES = {
    "postgres": "postgresql",
    "node.js": "node",
    "nodejs": "node",
    "golang": "go",
    "jdk": "java",
}
CONVENTION_CONTEXT_HINTS = ("约定", "统一使用", "统一升级", "主库版本", "默认使用", "规范", "要求", "运行时")
HISTORY_TRANSITION_HINTS = ("替代", "升级到", "升级为", "改为", "迁移到", "原为", "旧方案", "替代旧方案")
PURGE_JOURNAL_NAME = "purge-journal.json"


def _iter_non_fenced_lines(body_lines):
    in_fence = None
    for num, line in body_lines:
        m = FENCE_LINE_RE.match(line)
        if in_fence is None:
            if m and (m[1].startswith("~") or "`" not in m[2]):
                in_fence = m[1]
                continue
            yield num, line
        else:
            if m and m[1].startswith(in_fence) and not m[2].strip(" \t"):
                in_fence = None


def _is_valid_task_id(token: str) -> bool:
    return isinstance(token, str) and bool(VALID_TASK_ID_RE.fullmatch(token.strip()))


def parse_governance_line(line: str, line_num: int):
    """Parse one non-fenced governance line. Returns None for ordinary prose, or an event/error dict."""
    m = GOV_PREFIX_RE.match(line)
    if not m:
        return None
    rest = m.group("rest").strip()
    if rest.endswith("**"):
        rest = rest[:-2].strip()
    if not rest:
        return {
            "valid": False,
            "line": line_num,
            "code": "invalid_event",
            "detail": "治理事件缺少操作、目标 ID 与依据。",
        }

    basis_match = GOV_BASIS_SPLIT_RE.search(rest)
    if not basis_match:
        return {
            "valid": False,
            "line": line_num,
            "code": "invalid_event",
            "detail": "治理事件缺少 `｜依据：<说明>`。",
        }
    reason = " ".join(basis_match.group("reason").split()).strip()
    if not reason:
        return {
            "valid": False,
            "line": line_num,
            "code": "invalid_event",
            "detail": "治理事件的依据不能为空。",
        }
    header = rest[:basis_match.start()].strip()
    tokens = header.split()
    if len(tokens) < 2:
        return {
            "valid": False,
            "line": line_num,
            "code": "invalid_event",
            "detail": "治理事件缺少操作或目标任务 ID。",
        }

    raw_op = tokens[0].casefold()
    op_map = {
        "替代": "supersede",
        "supersede": "supersede",
        "停用": "invalidate",
        "失效": "invalidate",
        "停止召回": "invalidate",
        "suppress": "invalidate",
        "invalidate": "invalidate",
        "恢复": "restore",
        "restore": "restore",
        "待核实": "needs_review",
        "needs_review": "needs_review",
        "dispute": "needs_review",
        "引用": "reference",
        "reference": "reference",
        "关联": "relate",
        "relate": "relate",
    }
    op = op_map.get(raw_op)
    if op is None:
        return {
            "valid": False,
            "line": line_num,
            "code": "invalid_event",
            "detail": f"未知的治理操作：{tokens[0]}。",
        }

    target_id = tokens[1].strip("`")
    if not _is_valid_task_id(target_id):
        return {
            "valid": False,
            "line": line_num,
            "code": "invalid_event",
            "detail": f"无效的目标任务标识：{tokens[1]}。",
        }

    replacement_id = None
    other_id = None
    tail = tokens[2:]
    if op == "supersede":
        if not tail:
            replacement_id = None  # Defaults to containing task_id at replay time
        elif len(tail) == 2 and tail[0].casefold() in ("->", "→", "替代为", "由", "by"):
            cand = tail[1].strip("`")
            if not _is_valid_task_id(cand):
                return {
                    "valid": False,
                    "line": line_num,
                    "code": "invalid_event",
                    "detail": f"无效的替代任务标识：{tail[1]}。",
                }
            replacement_id = cand
        else:
            return {
                "valid": False,
                "line": line_num,
                "code": "invalid_event",
                "detail": "替代事件格式错误，应为 `替代 <目标ID> [替代为 <新ID>]｜依据：<说明>`。",
            }
    elif op == "needs_review":
        if not tail:
            other_id = None
        elif len(tail) == 2 and tail[0].casefold() in ("关联", "冲突", "with"):
            cand = tail[1].strip("`")
            if not _is_valid_task_id(cand):
                return {
                    "valid": False,
                    "line": line_num,
                    "code": "invalid_event",
                    "detail": f"无效的关联冲突任务标识：{tail[1]}。",
                }
            other_id = cand
        else:
            return {
                "valid": False,
                "line": line_num,
                "code": "invalid_event",
                "detail": "待核实事件格式错误，应为 `待核实 <目标ID> [关联 <冲突ID>]｜依据：<说明>`。",
            }
    elif tail:
        return {
            "valid": False,
            "line": line_num,
            "code": "invalid_event",
            "detail": f"操作 {tokens[0]} 不接受额外参数：{' '.join(tail)}。",
        }

    return {
        "valid": True,
        "line": line_num,
        "op": op,
        "target_id": target_id,
        "replacement_id": replacement_id,
        "other_id": other_id,
        "reason": reason,
    }


def extract_task_governance_signals(heading_line: str | None, body_lines):
    """Extract task type, governance event records, and convention version claims from one task."""
    explicit_type = None
    events = []
    has_todo = False
    has_convention_hint = False
    has_decision_hint = False
    has_fix_hint = False
    raw_claims: dict[str, set[str]] = defaultdict(set)

    title_str = heading_line or ""
    if any(k in title_str for k in ("约定", "规范")):
        has_convention_hint = True
    if any(k in title_str for k in ("决策", "选型", "方案")):
        has_decision_hint = True
    if any(k in title_str for k in ("修复", "排查", "报错", "异常", "超时")):
        has_fix_hint = True

    for num, line in _iter_non_fenced_lines(body_lines):
        stripped = line.strip()
        if not stripped:
            continue
        if explicit_type is None and (tm := TYPE_LINE_RE.match(line)):
            val = tm.group("val").strip().rstrip("*").strip().casefold()
            if val in TYPE_ALIASES:
                explicit_type = TYPE_ALIASES[val]
            continue

        ev = parse_governance_line(line, num)
        if ev is not None:
            events.append(ev)
            continue

        if "待办：" in stripped or "待办:" in stripped:
            has_todo = True
        line_has_conv = any(k in stripped for k in CONVENTION_CONTEXT_HINTS)
        if line_has_conv:
            has_convention_hint = True
        if any(k in stripped for k in ("决策", "选型", "方案")):
            has_decision_hint = True
        if any(k in stripped for k in ("修复", "根因", "报错", "异常")):
            has_fix_hint = True

        # Extract version claims only from lines carrying convention/decision phrasing
        # (or when task explicitly declares convention/decision type).
        matches = list(VERSION_CLAIM_RE.finditer(stripped))
        if matches and (line_has_conv or has_convention_hint or explicit_type == "convention"):
            # Skip sentences that explicitly mention transitioning between two versions of the same subject
            # (e.g. "从 Python 3.10 升级到 Python 3.13") by taking only the final claimed value on that line.
            per_line: dict[str, list[str]] = defaultdict(list)
            for vm in matches:
                subj = SUBJECT_ALIASES.get(vm.group(1).casefold(), vm.group(1).casefold())
                val = vm.group(2)
                per_line[subj].append(val)
            for subj, vals in per_line.items():
                if len(set(vals)) == 1:
                    raw_claims[subj].add(vals[0])
                elif any(h in stripped for h in HISTORY_TRANSITION_HINTS):
                    raw_claims[subj].add(vals[-1])

    inferred_type = explicit_type
    if inferred_type is None:
        if has_convention_hint:
            inferred_type = "convention"
        elif has_decision_hint:
            inferred_type = "decision"
        elif has_fix_hint:
            inferred_type = "fix"
        elif has_todo:
            inferred_type = "todo"

    # Keep only unambiguous single-value claims per subject for a task
    claims = {
        subj: next(iter(vals))
        for subj, vals in sorted(raw_claims.items())
        if len(vals) == 1
    }
    return {
        "type": inferred_type,
        "type_explicit": explicit_type is not None,
        "events": events,
        "claims": claims,
    }


def is_governance_wrapper(title, body_lines, events, hooks_mod):
    """Only recognize complete, generated records, never a user's title prefix."""
    if len(events) != 1 or not events[0].get("valid"):
        return False
    ev = events[0]
    tid = ev["target_id"]
    by = ev.get("replacement_id")
    clean = hooks_mod.HEADING_TIME.sub("", hooks_mod.normalize_title(title or ""))
    lines = [(n, line) for n, line in body_lines if line.strip()]
    if len(lines) != 2 or lines[1][0] != ev["line"]:
        return False
    loc = r"(?:MEMORY\.md|(?:archive/)?[^/\\\r\n]+\.md):L[1-9]\d*"
    patterns = {
        "supersede": (f"治理更正：替代 {tid}", f"- 将 {tid}（{loc}）标记为由 {by} 替代。"),
        "invalidate": (f"停止召回：{tid}", f"- 停止默认召回 {tid}（原位置：{loc}）。"),
        "restore": (f"恢复召回：{tid}", f"- 恢复任务 {tid}（原位置：{loc}）为有效状态。"),
    }
    expected = patterns.get(ev["op"])
    return bool(expected and clean == expected[0] and re.fullmatch(expected[1], lines[0][1]))


def _replay_key(rec, line):
    # Undated summary rules form a baseline. Within a log, physical
    # append order remains authoritative even when the local clock moves back.
    return (rec["file_date"] or "", rec["rel_path"] == "MEMORY.md",
            Path(rec["rel_path"]).name, rec["section_order"], line)


def _load_governance_inputs(project, hooks_mod, *, today=None, use_index=True, readonly=False):
    """Load lightweight governance metadata for ALL live tasks via index (when ready) or direct scan."""
    today = today or date.today()
    if use_index:
        try:
            idx = hooks_mod._load_memory_index()
            if idx is not None:
                loaded = idx.load_governance_tasks(project, hooks_mod, today=today, readonly=readonly)
                if loaded is not None:
                    return loaded
        except Exception:
            pass

    recall_mod = hooks_mod._load_memory_recall()
    if recall_mod is None:
        return []
    tasks = []
    summary_path = project.summary_file()
    if summary_path is not None:
        tasks.extend(recall_mod.parse_file_tasks(project, hooks_mod, summary_path, "MEMORY.md", None, 0))
    for log_date, path in sorted(project.dated_logs(today), reverse=True):
        tasks.extend(recall_mod.parse_file_tasks(project, hooks_mod, path, path.name, log_date.isoformat(), 1))
    for path in project.archive_files():
        try:
            fdate = date.fromisoformat(path.stem).isoformat()
        except ValueError:
            fdate = None
        tasks.extend(recall_mod.parse_file_tasks(project, hooks_mod, path, f"archive/{path.name}", fdate, 2))

    out = []
    for task in tasks:
        sig = extract_task_governance_signals(task["heading_line"], task["body_lines"])
        out.append({
            "task_id": task["task_id"],
            "id_kind": task["id_kind"],
            "explicit_ids": task["explicit_ids"],
            "rel_path": task["rel_path"],
            "file_date": task["file_date"],
            "source_rank": task["source_rank"],
            "section_order": task["section_order"],
            "start_line": task["start_line"],
            "end_line": task["end_line"],
            "display_title": task["display_title"],
            "heading_line": task["heading_line"],
            "type": sig["type"],
            "type_explicit": sig["type_explicit"],
            "events": sig["events"],
            "claims": sig["claims"],
            "wrapper": is_governance_wrapper(task["display_title"], task["body_lines"], sig["events"], hooks_mod),
        })
    return out


def evaluate_governance(project, hooks_mod, *, today=None, use_index=True, readonly=False, preloaded_tasks=None):
    """Deterministically replay all governance events and detect unresolved convention conflicts."""
    today = today or date.today()
    records = (
        preloaded_tasks
        if preloaded_tasks is not None
        else _load_governance_inputs(project, hooks_mod, today=today, use_index=use_index, readonly=readonly)
    )

    # Detect duplicate/ambiguous task IDs across live tasks (both explicit and derived IDs).
    id_counts: dict[str, int] = defaultdict(int)
    id_sources: dict[str, list[str]] = defaultdict(list)
    for rec in records:
        tid = rec["task_id"]
        id_counts[tid] += 1
        id_sources[tid].append(f"{rec['rel_path']}:L{rec['start_line']}")
        for eid in rec.get("explicit_ids", []):
            if eid != tid:
                id_counts[eid] += 1
                id_sources[eid].append(f"{rec['rel_path']}:L{rec['start_line']}")
    ambiguous_ids = {tid for tid, cnt in id_counts.items() if cnt > 1}
    for rec in records:
        if len(rec.get("explicit_ids", [])) > 1:
            for eid in rec["explicit_ids"]:
                ambiguous_ids.add(eid)

    diagnostics = []
    for aid in sorted(ambiguous_ids):
        locs = "、".join(id_sources.get(aid, [])[:4])
        diagnostics.append({
            "code": "ambiguous_task_id",
            "source": locs or "unknown",
            "line": 0,
            "source_task_id": aid,
            "target_id": aid,
            "detail": f"任务标识 {aid} 在多处重复出现（{locs}），无法作为唯一治理目标。",
        })

    tasks_state: dict[str, dict] = {}
    task_meta: dict[str, dict] = {}
    task_creation_key: dict[str, tuple] = {}
    for rec in records:
        tid = rec["task_id"]
        if tid in ambiguous_ids:
            continue
        task_meta[tid] = rec
        task_creation_key[tid] = _replay_key(rec, rec["start_line"])
        raw_title = rec["display_title"] or (rec["heading_line"] or "").lstrip("# ").strip() or "(无标题)"
        is_wrapper = rec.get("wrapper", False)
        tasks_state[tid] = {
            "task_id": tid,
            "type": rec["type"],
            "type_explicit": rec["type_explicit"],
            "is_governance_wrapper": is_wrapper,
            "status": "active",
            "superseded_by": None,
            "supersedes": [],
            "relations": [],
            "conflict_with": [],
            "conflict_reasons": [],
            "history": [],
            "suppression_reason": None,
            "rel_path": rec["rel_path"],
            "file_date": rec["file_date"],
            "start_line": rec["start_line"],
            "end_line": rec["end_line"],
            "title": raw_title,
        }

    # Collect all events with archive-invariant chronological keys
    all_events = []
    for rec in records:
        if rec["task_id"] in ambiguous_ids:
            continue
        for ev in rec["events"]:
            if not ev.get("valid"):
                diagnostics.append({
                    "code": ev.get("code", "invalid_event"),
                    "source": rec["rel_path"],
                    "line": ev.get("line", rec["start_line"]),
                    "source_task_id": rec["task_id"],
                    "detail": ev.get("detail", "治理事件格式无效。"),
                })
                continue
            all_events.append((
                _replay_key(rec, ev["line"]),
                rec,
                ev,
            ))

    all_events.sort(key=lambda item: item[0])

    def _creates_supersede_cycle(target_id: str, replacement_id: str) -> bool:
        curr = replacement_id
        visited = set()
        while curr is not None and curr not in visited:
            if curr == target_id:
                return True
            visited.add(curr)
            st = tasks_state.get(curr)
            curr = st["superseded_by"] if st else None
        return False

    # Keep unresolved review edges separate from lifecycle transitions.
    pending_reviews = defaultdict(dict)
    seen_relations = set()

    def unlink_superseder(tid):
        prev = tasks_state[tid]["superseded_by"]
        if prev is not None:
            old = tasks_state[prev]
            old["supersedes"].remove(tid)
            old["relations"] = [rel for rel in old["relations"]
                                if rel["type"] != "supersedes" or rel["target_id"] != tid]
            tasks_state[tid]["superseded_by"] = None

    def clear_review(tid):
        for peer in pending_reviews.pop(tid, {}):
            if peer:
                pending_reviews[peer].pop(tid, None)
                explicitly_resolved_pairs.add(tuple(sorted((tid, peer))))
    valid_event_count = 0
    explicitly_resolved_pairs: set[tuple[str, str]] = set()
    restored_at: dict[str, tuple] = {}

    for ev_key, rec, ev in all_events:
        op = ev["op"]
        target_id = ev["target_id"]
        source_id = rec["task_id"]
        replacement_id = ev["replacement_id"] or (source_id if op == "supersede" else None)
        other_id = ev["other_id"]
        reason = ev["reason"]
        ev_source = f"{rec['rel_path']}:L{ev['line']}"
        ev_date = rec["file_date"] or "MEMORY"

        if target_id in ambiguous_ids:
            diagnostics.append({
                "code": "ambiguous_target",
                "source": rec["rel_path"],
                "line": ev["line"],
                "source_task_id": source_id,
                "target_id": target_id,
                "detail": f"目标任务标识 {target_id} 在多处重复出现，已拒绝应用。",
            })
            continue
        if target_id not in tasks_state:
            diagnostics.append({
                "code": "missing_target",
                "source": rec["rel_path"],
                "line": ev["line"],
                "source_task_id": source_id,
                "target_id": target_id,
                "detail": f"治理事件引用的目标任务 {target_id} 不存在。",
            })
            continue

        same_task_sig = (source_id, op, target_id, replacement_id, other_id, reason)
        if op in ("reference", "relate") and same_task_sig in seen_relations:
            diagnostics.append({
                "code": "duplicate_event",
                "source": rec["rel_path"],
                "line": ev["line"],
                "source_task_id": source_id,
                "target_id": target_id,
                "detail": f"重复的治理事件（{op} {target_id}），已忽略重复应用。",
            })
            continue

        target_st = tasks_state[target_id]
        # Detect no-op duplicate transitions across tasks while allowing legitimate
        # suppress -> restore -> suppress and supersede -> restore -> supersede cycles.
        is_noop_dup = (
            (op == "supersede" and target_st["status"] == "superseded" and target_st["superseded_by"] == replacement_id)
            or (op == "invalidate" and target_st["status"] == "invalidated" and target_st["suppression_reason"] == reason)
        )
        if is_noop_dup:
            diagnostics.append({
                "code": "duplicate_event",
                "source": rec["rel_path"],
                "line": ev["line"],
                "source_task_id": source_id,
                "target_id": target_id,
                "detail": f"重复的治理事件（{op} {target_id}），目标已处于相同状态。",
            })
            continue

        history_entry = {
            "op": op,
            "date": ev_date,
            "source": ev_source,
            "source_task_id": source_id,
            "target_id": target_id,
            "replacement_id": replacement_id,
            "other_id": other_id,
            "reason": reason,
        }

        if op == "supersede":
            if replacement_id in ambiguous_ids or replacement_id not in tasks_state:
                diagnostics.append({
                    "code": "missing_replacement",
                    "source": rec["rel_path"],
                    "line": ev["line"],
                    "source_task_id": source_id,
                    "target_id": target_id,
                    "detail": f"替代任务标识 {replacement_id} 不存在或存在歧义。",
                })
                continue
            if replacement_id == target_id:
                diagnostics.append({
                    "code": "self_reference",
                    "source": rec["rel_path"],
                    "line": ev["line"],
                    "source_task_id": source_id,
                    "target_id": target_id,
                    "detail": f"任务 {target_id} 不能替代自身。",
                })
                continue
            replacement = tasks_state[replacement_id]
            if replacement["is_governance_wrapper"] or replacement["status"] == "invalidated":
                diagnostics.append({
                    "code": "inactive_replacement", "source": rec["rel_path"], "line": ev["line"],
                    "source_task_id": source_id, "target_id": target_id,
                    "detail": "已停用的任务或纯治理记录不能作为替代结论。",
                })
                continue
            if _creates_supersede_cycle(target_id, replacement_id):
                diagnostics.append({
                    "code": "supersede_cycle",
                    "source": rec["rel_path"],
                    "line": ev["line"],
                    "source_task_id": source_id,
                    "target_id": target_id,
                    "detail": f"替代关系 {replacement_id} -> {target_id} 会形成循环，已拒绝应用。",
                })
                continue

            clear_review(target_id)
            # Clear any previous superseder link if target is being re-superseded
            unlink_superseder(target_id)

            target_st["status"] = "superseded"
            target_st["superseded_by"] = replacement_id
            target_st["suppression_reason"] = None
            target_st["history"].append(history_entry)

            rep_st = tasks_state[replacement_id]
            if target_id not in rep_st["supersedes"]:
                rep_st["supersedes"].append(target_id)
            rel_rec = {"type": "supersedes", "target_id": target_id, "reason": reason, "source": ev_source}
            if rel_rec not in rep_st["relations"]:
                rep_st["relations"].append(rel_rec)
            rep_st["history"].append(history_entry)
            explicitly_resolved_pairs.add(tuple(sorted((target_id, replacement_id))))
            valid_event_count += 1

        elif op == "invalidate":
            clear_review(target_id)
            unlink_superseder(target_id)
            target_st["status"] = "invalidated"
            target_st["superseded_by"] = None
            target_st["suppression_reason"] = reason
            target_st["history"].append(history_entry)
            valid_event_count += 1

        elif op == "restore":
            unlink_superseder(target_id)
            clear_review(target_id)
            target_st["status"] = "active"
            target_st["superseded_by"] = None
            target_st["suppression_reason"] = None
            target_st["conflict_with"] = []
            target_st["conflict_reasons"] = []
            target_st["history"].append(history_entry)
            restored_at[target_id] = ev_key
            valid_event_count += 1

        elif op == "needs_review":
            if other_id is not None and (other_id in ambiguous_ids or other_id not in tasks_state or other_id == target_id):
                diagnostics.append({
                    "code": "missing_target" if other_id != target_id else "self_reference",
                    "source": rec["rel_path"],
                    "line": ev["line"],
                    "source_task_id": source_id,
                    "target_id": other_id,
                    "detail": f"待核实事件的关联任务 {other_id} 无效或不存在。",
                })
                continue
            if target_st["status"] != "active" or (other_id and tasks_state[other_id]["status"] != "active"):
                diagnostics.append({
                    "code": "inactive_review", "source": rec["rel_path"], "line": ev["line"],
                    "source_task_id": source_id, "target_id": target_id,
                    "detail": "已停用或替代的任务须先恢复才能标为待核实。",
                })
                continue
            pending_reviews[target_id][other_id] = reason
            if other_id:
                pending_reviews[other_id][target_id] = reason
            target_st["history"].append(history_entry)
            valid_event_count += 1

        elif op in ("reference", "relate"):
            if source_id == target_id or source_id not in tasks_state:
                diagnostics.append({
                    "code": "self_reference" if source_id == target_id else "ambiguous_source",
                    "source": rec["rel_path"],
                    "line": ev["line"],
                    "source_task_id": source_id,
                    "target_id": target_id,
                    "detail": f"关系事件 {op} 来源无效或指向自身。",
                })
                continue
            rel_type = "references" if op == "reference" else "relates"
            seen_relations.add(same_task_sig)
            src_st = tasks_state[source_id]
            rel_rec = {"type": rel_type, "target_id": target_id, "reason": reason, "source": ev_source}
            if rel_rec not in src_st["relations"]:
                src_st["relations"].append(rel_rec)
            target_st["history"].append(history_entry)
            valid_event_count += 1

    # Detect unresolved implicit contradictions among ACTIVE convention tasks (never auto-pick by date!)
    claims_by_subject: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for tid, st in tasks_state.items():
        if st["status"] != "active":
            continue
        rec = task_meta[tid]
        if rec["type"] != "convention":
            continue
        for subj, val in rec["claims"].items():
            claims_by_subject[subj].append((tid, val))

    for tid, peers in pending_reviews.items():
        st = tasks_state[tid]
        st["conflict_with"] = [peer for peer in peers if peer]
        st["conflict_reasons"] = list(dict.fromkeys(peers.values()))

    # Group identical claims before comparison. Sets avoid linear membership
    # checks per edge when many tasks describe the same two releases.
    seen_peers = {}
    seen_reasons = {}
    for subj, entries in sorted(claims_by_subject.items()):
        groups = defaultdict(list)
        for tid, value in entries:
            groups[value].append(tid)
        values = sorted(groups)
        for i, val_a in enumerate(values):
            for val_b in values[i + 1:]:
                reason = f"未显式替代的约定冲突（{subj}：{val_a} vs {val_b}），请核实或用 govern supersede 明确替代"
                for tid_a in groups[val_a]:
                    for tid_b in groups[val_b]:
                        if tuple(sorted((tid_a, tid_b))) in explicitly_resolved_pairs:
                            continue
                        pair_created = max(task_creation_key[tid_a], task_creation_key[tid_b])
                        if restored_at.get(tid_a, ()) > pair_created or restored_at.get(tid_b, ()) > pair_created:
                            continue
                        for left, right in ((tid_a, tid_b), (tid_b, tid_a)):
                            st = tasks_state[left]
                            if left not in seen_peers:
                                seen_peers[left] = set(st["conflict_with"])
                                seen_reasons[left] = set(st["conflict_reasons"])
                            if right not in seen_peers[left]:
                                seen_peers[left].add(right)
                                st["conflict_with"].append(right)
                            if reason not in seen_reasons[left]:
                                seen_reasons[left].add(reason)
                                st["conflict_reasons"].append(reason)
    for st in tasks_state.values():
        if st["conflict_reasons"]:
            st["status"] = "needs_review"

    return {
        "schema_version": SCHEMA_VERSION,
        "tasks": tasks_state,
        "diagnostics": diagnostics,
        "ambiguous_ids": sorted(ambiguous_ids),
        "valid_event_count": valid_event_count,
    }


def resolve_active_replacement(gov_state: dict, task_id: str) -> str | None:
    """Follow the superseded_by chain to the current active/needs_review replacement tip, if any."""
    tasks = gov_state["tasks"]
    curr = task_id
    visited = set()
    while curr and curr not in visited:
        visited.add(curr)
        st = tasks.get(curr)
        if not st:
            return None
        if st["status"] in ("active", "needs_review") and curr != task_id:
            return curr
        if st["status"] == "superseded" and st["superseded_by"]:
            curr = st["superseded_by"]
            continue
        return None
    return None


def build_curation_suggestions(project, hooks_mod, *, today=None, gov_state=None):
    """Strictly read-only curation & hygiene suggestions (G2). Never modifies any file."""
    today = today or date.today()
    gov_state = gov_state or evaluate_governance(project, hooks_mod, today=today, use_index=False)
    tasks = gov_state["tasks"]

    # 1. Conflicts / needs_review
    conflicts = []
    seen_conflict_pairs = set()
    for tid, st in sorted(tasks.items()):
        if st["status"] != "needs_review":
            continue
        peers = sorted(st["conflict_with"])
        key = (tid, tuple(peers)) if not peers else tuple(sorted([tid, *peers]))
        if key in seen_conflict_pairs:
            continue
        seen_conflict_pairs.add(key)
        conflicts.append({
            "task_id": tid,
            "title": st["title"],
            "source": f"{st['rel_path']}:L{st['start_line']}",
            "conflict_with": peers,
            "reasons": list(st["conflict_reasons"]),
            "suggestion": "核实后通过 `govern supersede <旧ID> --by <新ID> --reason ...` 明确替代，或用 `govern restore` 确认保留。",
        })

    # 2. MEMORY.md overflow
    summary_overflow = None
    if summary := project.summary_file():
        try:
            length = len(hooks_mod.summary_text(summary))
        except OSError:
            length = 0
        if length > hooks_mod.SUMMARY_LIMIT:
            summary_overflow = {
                "chars": length,
                "limit": hooks_mod.SUMMARY_LIMIT,
                "excess": length - hooks_mod.SUMMARY_LIMIT,
                "suggestion": "精简 .workbuddy/memory/MEMORY.md 至 3000 字符内，仅保留稳定约定与文档相对路径。",
            }

    # 3. Stale >30d logs and aged open todos
    logs = sorted(project.dated_logs(today))
    cutoff = today - hooks_mod.ARCHIVE_AFTER
    stale_logs = [
        {"date": d.isoformat(), "file": p.name}
        for d, p in logs
        if d < cutoff
    ]
    open_todos = project.open_items_with_ids(logs, today)
    aging_todos = [
        {
            "id": item_id,
            "date": log_date.isoformat(),
            "age_days": (today - log_date).days,
            "title": title,
            "text": text,
        }
        for item_id, log_date, title, text in open_todos
        if (today - log_date).days >= 14
    ]

    # 4. Mergeable records: multiple active tasks with identical normalized title on the same day
    title_groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for tid, st in sorted(tasks.items()):
        if st["status"] not in ("active", "needs_review"):
            continue
        norm_t = hooks_mod.HEADING_TIME.sub("", hooks_mod.normalize_title(st["title"])).strip().casefold()
        if not norm_t or norm_t == "(无标题)":
            continue
        if st["file_date"]:
            title_groups[(st["file_date"], norm_t)].append(st)
    merge_candidates = []
    for (fdate, _), group in sorted(title_groups.items()):
        if len(group) >= 2:
            merge_candidates.append({
                "date": fdate,
                "title": hooks_mod.HEADING_TIME.sub("", hooks_mod.normalize_title(group[0]["title"])).strip(),
                "task_ids": [g["task_id"] for g in group],
                "count": len(group),
                "suggestion": "同日多条同标题记录：可在后续汇总或确认后用 `govern supersede` 合并指向最终结论。",
            })

    return {
        "schema_version": SCHEMA_VERSION,
        "readonly": True,
        "conflicts": conflicts,
        "summary_overflow": summary_overflow,
        "stale_logs": stale_logs,
        "aging_todos": aging_todos,
        "merge_candidates": merge_candidates,
        "event_diagnostics": list(gov_state["diagnostics"]),
    }


def format_curation_suggestions_text(hooks_mod, sug: dict) -> str:
    lines = ["项目记忆只读整理建议（不会自动写入任何文件）："]
    any_item = False
    if sug["conflicts"]:
        any_item = True
        lines.append(f"\n### 待核实冲突（{len(sug['conflicts'])} 项）")
        for c in sug["conflicts"]:
            peers = "、".join(c["conflict_with"]) if c["conflict_with"] else "无"
            lines.append(f"- [{c['task_id']}] {hooks_mod.clip(c['title'], 60)}（{c['source']}，冲突对象：{peers}）")
            for r in c["reasons"][:2]:
                lines.append(f"  原因：{r}")
    if sug["summary_overflow"]:
        any_item = True
        ov = sug["summary_overflow"]
        lines.append(f"\n### 长期笔记超限")
        lines.append(f"- MEMORY.md 当前 {ov['chars']} 字符（上限 {ov['limit']}，超出 {ov['excess']}）。{ov['suggestion']}")
    if sug["stale_logs"]:
        any_item = True
        lines.append(f"\n### 超过 30 天待归档日志（{len(sug['stale_logs'])} 篇）")
        names = "、".join(item["file"] for item in sug["stale_logs"][:6])
        extra = f" 等 {len(sug['stale_logs'])} 篇" if len(sug["stale_logs"]) > 6 else ""
        lines.append(f"- {names}{extra}；提炼有效约定至 MEMORY.md 后可运行 `archive`。")
    if sug["aging_todos"]:
        any_item = True
        lines.append(f"\n### 临近超期的未完成待办（≥14 天，共 {len(sug['aging_todos'])} 项）")
        for td in sug["aging_todos"][:8]:
            lines.append(f"- [{td['id']}] {td['date']}（已过 {td['age_days']} 天）：{hooks_mod.clip(td['text'], 120)}")
    if sug["merge_candidates"]:
        any_item = True
        lines.append(f"\n### 可合并记录（{len(sug['merge_candidates'])} 组）")
        for mc in sug["merge_candidates"][:6]:
            lines.append(f"- {mc['date']} 「{hooks_mod.clip(mc['title'], 50)}」共 {mc['count']} 条（{', '.join(mc['task_ids'])}）")
    if sug["event_diagnostics"]:
        any_item = True
        lines.append(f"\n### 治理事件诊断（{len(sug['event_diagnostics'])} 项）")
        for d in sug["event_diagnostics"][:8]:
            lines.append(f"- [{d['code']}] {d['source']}:L{d['line']} {d['detail']}")
    if not any_item:
        lines.append("- 当前未发现冲突、超限、过期日志或治理异常。")
    return "\n".join(lines)


def _cleanup_stale_index_temps(project, hooks_mod):
    if not project.runtime.is_dir() or not hooks_mod.same_resolved_path(project.runtime):
        return
    idx = hooks_mod._load_memory_index()
    if idx is not None:
        idx._cleanup_stale_tmp(project.runtime)


def run_govern_state_change(
    project,
    hooks_mod,
    action: str,
    target_id: str,
    *,
    reason: str,
    by_id: str | None = None,
    title: str | None = None,
    body: str | None = None,
    apply: bool = False,
    today: date | None = None,
):
    """Preview or apply G3 governance transitions (`supersede`, `suppress`, `restore`)."""
    today = today or date.today()
    reason_clean = " ".join((reason or "").split()).strip()
    if not reason_clean:
        raise ValueError("必须通过 --reason 提供变更依据。")

    recall_mod = hooks_mod._load_memory_recall()
    if recall_mod is None:
        raise RuntimeError("任务召回模块 memory_recall.py 缺失。")

    # Strict exact-ID resolution (rejects fuzzy titles, prefixes, missing, or ambiguous IDs)
    target_task = recall_mod.resolve_task_by_id(project, hooks_mod, target_id, today=today)
    gov_before = evaluate_governance(project, hooks_mod, today=today, use_index=False)
    target_state = gov_before["tasks"].get(target_task["task_id"])
    current_status = target_state["status"] if target_state else "active"

    replacement_task = None
    if action == "supersede":
        if by_id and (title or body):
            raise ValueError("--by 与 --title/--body 不能同时指定。")
        if by_id:
            replacement_task = recall_mod.resolve_task_by_id(project, hooks_mod, by_id, today=today)
            if replacement_task["task_id"] == target_task["task_id"]:
                raise ValueError("替代任务不能与目标任务相同。")
            replacement = gov_before["tasks"].get(replacement_task["task_id"])
            if (not replacement or replacement["status"] not in ("active", "needs_review")
                    or replacement["is_governance_wrapper"]):
                raise ValueError("替代任务必须是可召回的有效任务，请先恢复或选择其他任务。")
            # Check for supersede cycle before preview/apply
            curr = replacement_task["task_id"]
            visited = set()
            while curr and curr not in visited:
                if curr == target_task["task_id"]:
                    raise ValueError(f"替代关系 {replacement_task['task_id']} -> {target_task['task_id']} 会形成循环。")
                visited.add(curr)
                st = gov_before["tasks"].get(curr)
                curr = st["superseded_by"] if st else None
            event_line = f"- 治理：替代 {target_task['task_id']} 替代为 {replacement_task['task_id']}｜依据：{reason_clean}"
            entry_title = f"治理更正：替代 {target_task['task_id']}"
            entry_body = (
                f"- 将 {target_task['task_id']}（{target_task['rel_path']}:L{target_task['start_line']}）"
                f"标记为由 {replacement_task['task_id']} 替代。\n"
                f"{event_line}"
            )
        else:
            if not body or not body.strip():
                raise ValueError("supersede 需要指定 --by <替代任务ID>，或同时提供 --body（及可选 --title）写入替代任务。")
            event_line = f"- 治理：替代 {target_task['task_id']}｜依据：{reason_clean}"
            entry_title = (title or f"更正：{target_task['display_title'] or target_task['task_id']}").strip()
            # task_entry consumes a leading ## as an alternative task title,
            # even with --title. Preserve it as an inner heading instead.
            content = body.strip()
            if content.startswith("##") and hooks_mod.DRAFT_HEADING.match(content.split("\n", 1)[0]):
                content = "#" + content
            entry_body = f"{content}\n{event_line}"
        impact_notes = [
            f"目标任务 {target_task['task_id']} 状态将从「{STATUS_LABELS_ZH.get(current_status, current_status)}」变为「已替代」。",
            "默认 `recall` 将不再直接返回旧记录，而是返回当前有效的替代结论并标注替代来源。",
            "历史原文仍完整保留在 Markdown 中，`recall --include-history`、`search`、`read` 与 `expand` 仍可追溯。",
        ]
    elif action == "suppress":
        event_line = f"- 治理：停用 {target_task['task_id']}｜依据：{reason_clean}"
        entry_title = f"停止召回：{target_task['task_id']}"
        entry_body = (
            f"- 停止默认召回 {target_task['task_id']}（原位置：{target_task['rel_path']}:L{target_task['start_line']}）。\n"
            f"{event_line}"
        )
        impact_notes = [
            f"目标任务 {target_task['task_id']} 状态将从「{STATUS_LABELS_ZH.get(current_status, current_status)}」变为「已失效（停止召回）」。",
            "停止召回不会删除 Markdown 原文：以下入口仍会显示原文——`read`（近期日志预览）、`search`（全文历史检索）、`expand <TASK_ID>`（附带已失效标记）、`recall --include-history` 以及直接读取 `.workbuddy/memory/` 文件。",
            "如需彻底清除原文、副本与缓存，请改用专用 `govern purge` 流程。",
        ]
    elif action == "restore":
        event_line = f"- 治理：恢复 {target_task['task_id']}｜依据：{reason_clean}"
        entry_title = f"恢复召回：{target_task['task_id']}"
        entry_body = (
            f"- 恢复任务 {target_task['task_id']}（原位置：{target_task['rel_path']}:L{target_task['start_line']}）为有效状态。\n"
            f"{event_line}"
        )
        impact_notes = [
            f"目标任务 {target_task['task_id']} 状态将从「{STATUS_LABELS_ZH.get(current_status, current_status)}」恢复为「有效」。",
            "恢复后默认 `recall` 重新召回该记录，原始来源可正常查询，既往变更历史保留在时间线中。",
        ]
    else:
        raise ValueError(f"不支持的治理动作：{action}")

    # Validate the generated entry during BOTH preview and apply (catches >300-char lines,
    # unclosed code fences, bare-date titles, and # heading injection inside --body).
    for body_line, kind in hooks_mod.code_aware_lines(entry_body.splitlines()):
        if kind is None and (hm := hooks_mod.DRAFT_HEADING.match(body_line)) and hm[1] == "#":
            raise ValueError("正文 --body 中不能包含一级标题 `#`，请改用 `###` 小节以免拆分为多个任务。")
    rendered = hooks_mod.task_entry(entry_body, entry_title, datetime.now(), include_task_ids=False)
    lines = rendered.split("\n")
    events = []
    for line, kind in hooks_mod.code_aware_lines(lines):
        if kind is not None:
            continue
        if hooks_mod.TASK_ID_COMMENT.fullmatch(line) or hooks_mod.RECEIPT_COMMENT.fullmatch(line):
            raise ValueError("--body 不能附加任务 ID 或回执。")
        if GOV_PREFIX_RE.match(line):
            events.append(line)
    if events != [event_line] or not parse_governance_line(event_line, 0)["valid"]:
        raise ValueError("生成的治理事件无效或 --body 附加了其他治理事件。")

    payload = {
        "schema_version": SCHEMA_VERSION,
        "mode": "applied" if apply else "preview",
        "action": action,
        "target": {
            "task_id": target_task["task_id"],
            "title": target_task["display_title"] or "(无标题)",
            "source": f"{target_task['rel_path']}:L{target_task['start_line']}-L{target_task['end_line']}",
            "previous_status": current_status,
        },
        "replacement": (
            {
                "task_id": replacement_task["task_id"],
                "title": replacement_task["display_title"] or "(无标题)",
                "source": f"{replacement_task['rel_path']}:L{replacement_task['start_line']}-L{replacement_task['end_line']}",
            }
            if replacement_task else None
        ),
        "event_line": event_line,
        "impact_notes": impact_notes,
        "applied_log": None,
        "new_status": None,
    }

    if not apply:
        return payload

    log_path, _ = project.append(entry_body, receipt=None, title=entry_title)
    gov_after = evaluate_governance(project, hooks_mod, today=today, use_index=False)
    after_st = gov_after["tasks"].get(target_task["task_id"])
    payload["applied_log"] = log_path.relative_to(project.root).as_posix()
    payload["new_status"] = after_st["status"] if after_st else None
    expected = {"supersede": "superseded", "suppress": "invalidated", "restore": "active"}[action]
    if payload["new_status"] != expected or (
        action == "supersede" and not resolve_active_replacement(gov_after, target_task["task_id"])
    ):
        raise RuntimeError("治理事件已追加，但当前状态不符合预期，请运行 govern suggest 核对。")
    return payload


def format_govern_state_change_text(payload: dict) -> str:
    mode_zh = "已执行" if payload["mode"] == "applied" else "预览模式（未写入任何文件，确认后请追加 --apply 执行）"
    lines = [
        f"治理操作：{payload['action']}（{mode_zh}）",
        f"目标任务：{payload['target']['task_id']} | {payload['target']['title']} | {payload['target']['source']}",
        f"原状态：{STATUS_LABELS_ZH.get(payload['target']['previous_status'], payload['target']['previous_status'])}",
    ]
    if payload["replacement"]:
        rep = payload["replacement"]
        lines.append(f"替代任务：{rep['task_id']} | {rep['title']} | {rep['source']}")
    lines.append(f"计划写入事件：{payload['event_line']}")
    lines.append("影响范围：")
    for note in payload["impact_notes"]:
        lines.append(f"- {note}")
    if payload["mode"] == "applied":
        lines.append(f"写入日志：{payload['applied_log']}")
        lines.append(f"最新状态：{STATUS_LABELS_ZH.get(payload['new_status'], payload['new_status'])}")
    return "\n".join(lines)


def _parse_file_blocks_for_purge(hooks_mod, path: Path):
    """Parse exact 1-based non-receipt line sets per task block, matching memory_recall.parse_file_tasks 1:1."""
    raw_bytes = path.read_bytes()
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    # Use StringIO(newline="") so line splits strictly match newline=None (\r\n, \n, \r only — never \u2028/\f/\v)
    # while preserving original line endings byte-for-byte.
    raw_lines = io.StringIO(text, newline="").readlines()
    stream = io.StringIO(text, newline=None)

    blocks = []
    current = None
    for number, (line, kind) in enumerate(hooks_mod.code_aware_lines(stream), 1):
        if kind is None and hooks_mod.RECEIPT_COMMENT.fullmatch(line):
            # Receipt comments belong to the turn batch, NEVER to any excised task block;
            # keep `current` unchanged to match parse_file_tasks 1:1.
            continue
        if kind is None and (tmatch := hooks_mod.TASK_ID_COMMENT.fullmatch(line)):
            if current is None:
                current = {"heading_line": None, "body_lines": [], "explicit_ids": [], "line_nums": set()}
                blocks.append(current)
            current["explicit_ids"].append(tmatch.group(1))
            current["line_nums"].add(number)
            continue
        heading = hooks_mod.TASK_HEADING.match(line) if kind is None else None
        if heading:
            current = {"heading_line": line, "body_lines": [], "explicit_ids": [], "line_nums": {number}}
            blocks.append(current)
            continue
        if current is None:
            current = {"heading_line": None, "body_lines": [], "explicit_ids": [], "line_nums": set()}
            blocks.append(current)
        current["body_lines"].append((number, line))
        current["line_nums"].add(number)

    recall_mod = hooks_mod._load_memory_recall()
    rel_name = path.name
    if rel_name == "MEMORY.md":
        rel_path = "MEMORY.md"
        fdate = None
    elif path.parent.name == "archive":
        rel_path = f"archive/{rel_name}"
        try:
            fdate = date.fromisoformat(path.stem).isoformat()
        except ValueError:
            fdate = None
    else:
        rel_path = rel_name
        try:
            fdate = date.fromisoformat(path.stem).isoformat()
        except ValueError:
            fdate = None
    scope = recall_mod.file_scope_tag(rel_path, fdate)
    occ_counts: dict[str, int] = defaultdict(int)

    enriched = []
    for blk in blocks:
        if blk["heading_line"] is None and not any(ln.strip() for _, ln in blk["body_lines"]):
            continue
        unique_explicit = list(dict.fromkeys(blk["explicit_ids"]))
        if len(unique_explicit) == 1:
            blk_id = unique_explicit[0]
        else:
            canon = recall_mod._canonical_section_text(blk["heading_line"], blk["body_lines"])
            digest = hashlib.sha256(canon.encode("utf-8", "surrogatepass")).hexdigest()[:12]
            occ_counts[digest] += 1
            blk_id = f"d_{scope}_{occ_counts[digest]}_{digest}"
        blk["task_id"] = blk_id
        blk["unique_explicit"] = unique_explicit
        enriched.append(blk)
    return raw_lines, enriched


def _find_task_excision_range(hooks_mod, path: Path, target_task_id: str, is_explicit: bool):
    """Return raw_lines and 0-based line indices to excise for target_task_id, preserving turn receipts."""
    raw_lines, blocks = _parse_file_blocks_for_purge(hooks_mod, path)
    remove_indices: set[int] = set()
    for blk in blocks:
        matched = (target_task_id in blk["unique_explicit"]) if is_explicit else (blk["task_id"] == target_task_id)
        if matched:
            for num in blk["line_nums"]:
                remove_indices.add(num - 1)
    return raw_lines, remove_indices


def _rewrite_markdown_excluding_lines(raw_lines: list[str], remove_indices: set[int]) -> bytes:
    """Excise only remove_indices and tidy boundary blanks adjacent to removals without touching unrelated sections."""
    if not remove_indices:
        return "".join(raw_lines).encode("utf-8")
    kept_pairs = [(idx, line) for idx, line in enumerate(raw_lines) if idx not in remove_indices]
    # Remove leading blank lines ONLY if lines before the first kept line were excised.
    while kept_pairs and not kept_pairs[0][1].strip() and kept_pairs[0][0] > 0 and any(
        r < kept_pairs[0][0] for r in remove_indices
    ):
        kept_pairs.pop(0)
    # Remove trailing blank lines ONLY if lines after the last kept line were excised.
    while kept_pairs and not kept_pairs[-1][1].strip() and any(
        r > kept_pairs[-1][0] for r in remove_indices
    ):
        kept_pairs.pop()

    # Collapse extra blank lines ONLY across a seam where lines were removed in between.
    cleaned = []
    for pos, (orig_idx, line) in enumerate(kept_pairs):
        if cleaned and not line.strip():
            prev_orig_idx, prev_line = cleaned[-1]
            crossed_seam = any(prev_orig_idx < r < orig_idx for r in remove_indices)
            if crossed_seam and not prev_line.strip():
                continue
        cleaned.append((orig_idx, line))

    out_lines = [line for _, line in cleaned]
    if out_lines and not out_lines[-1].endswith(("\n", "\r")):
        out_lines[-1] += "\n"
    return "".join(out_lines).encode("utf-8")


def _check_git_tracked_paths(project, hooks_mod, rel_paths: list[str]) -> list[str]:
    if not rel_paths:
        return []
    tracked_raw = hooks_mod.git_output(project.root, "ls-files", "-z", "--", *rel_paths)
    if not isinstance(tracked_raw, bytes):
        return []
    return sorted(
        os.fsdecode(part).replace("\\", "/")
        for part in tracked_raw.split(b"\0")
        if part
    )


def _build_purge_plan(project, hooks_mod, target_id: str, *, include_summary: bool = False, today: date | None = None):
    today = today or date.today()
    recall_mod = hooks_mod._load_memory_recall()
    if recall_mod is None:
        raise RuntimeError("任务召回模块 memory_recall.py 缺失。")

    target_task = recall_mod.resolve_task_by_id(project, hooks_mod, target_id, today=today)
    tid = target_task["task_id"]
    is_explicit = target_task["id_kind"] == "explicit"

    # Extract distinctive body snippets for matching un-appended drafts in .hook-state
    body_tokens = [tid]
    for _, line in _iter_non_fenced_lines(target_task["body_lines"]):
        stripped = line.strip()
        if len(stripped) >= 12 and not stripped.startswith("- 治理："):
            body_tokens.append(stripped)
            if len(body_tokens) >= 4:
                break

    daily_hits = []
    archive_hits = []
    summary_hits = []
    file_hashes = []
    workspace_rel_paths = []

    wrapper_title_re = re.compile(r"^(?:治理更正|停止召回|恢复召回)：")

    def inspect_markdown(path: Path, rel_mem: str, bucket: list, is_summary_file: bool = False):
        raw_bytes = path.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest()
        is_target_file = rel_mem == target_task["rel_path"]
        raw_lines, blocks = _parse_file_blocks_for_purge(hooks_mod, path)
        remove_indices: set[int] = set()
        if is_target_file:
            for blk in blocks:
                matched = (tid in blk["unique_explicit"]) if is_explicit else (blk["task_id"] == tid)
                if matched:
                    for num in blk["line_nums"]:
                        remove_indices.add(num - 1)
            if not remove_indices:
                raise RuntimeError(f"无法在 {rel_mem} 中唯一定位目标任务 {tid} 的物理行范围，已中止清除。")

        # Remove whole pure governance wrapper blocks that exclusively target tid (I4)
        for blk in blocks:
            if not blk["heading_line"]:
                continue
            raw_t = hooks_mod.TASK_HEADING.match(blk["heading_line"])
            clean_t = hooks_mod.HEADING_TIME.sub("", hooks_mod.normalize_title(raw_t.group(1))).strip() if raw_t else ""
            if wrapper_title_re.match(clean_t):
                sig = extract_task_governance_signals(blk["heading_line"], blk["body_lines"])
                valid_evs = [e for e in sig["events"] if e.get("valid")]
                if valid_evs and all(e["target_id"] == tid for e in valid_evs):
                    for num in blk["line_nums"]:
                        remove_indices.add(num - 1)

        # Also remove non-fenced governance event lines targeting tid (and for summary with --include-summary, lines mentioning tid)
        stream = io.StringIO(raw_bytes.decode("utf-8-sig", errors="replace"), newline=None)
        for num, (line, kind) in enumerate(hooks_mod.code_aware_lines(stream), 1):
            if kind is not None:
                continue
            ev = parse_governance_line(line, num)
            if ev and ev.get("valid") and (ev["target_id"] == tid or ev["replacement_id"] == tid or ev["other_id"] == tid):
                remove_indices.add(num - 1)
            elif is_summary_file and include_summary and tid in line:
                remove_indices.add(num - 1)

        if remove_indices or (is_summary_file and tid in raw_bytes.decode("utf-8-sig", errors="replace")):
            ws_rel = path.relative_to(project.root).as_posix()
            entry = {
                "path": ws_rel,
                "memory_rel": rel_mem,
                "is_target_file": is_target_file,
                "lines_to_remove": sorted(idx + 1 for idx in remove_indices),
                "will_modify": bool(remove_indices),
                "note": (
                    "将物理移除目标任务段落并保留无关任务与回执"
                    if is_target_file
                    else (
                        "将移除引用目标标识的治理包装项或行（MEMORY.md 仅自动清理含目标 ID 的行，手动提炼摘要请人工核对）"
                        if remove_indices
                        else "提及目标标识（需加 --include-summary 同步清理含目标 ID 的长期笔记行；手动提炼摘要请人工核对）"
                    )
                ),
                "_abs_path": path,
                "_raw_lines": raw_lines,
                "_remove_indices": remove_indices,
            }
            bucket.append(entry)
            file_hashes.append((ws_rel, sha, sorted(remove_indices)))
            workspace_rel_paths.append(ws_rel)

    if summary := project.summary_file():
        inspect_markdown(summary, "MEMORY.md", summary_hits, is_summary_file=True)
    for _, path in sorted(project.dated_logs(today), reverse=True):
        inspect_markdown(path, path.name, daily_hits)
    for path in project.archive_files():
        inspect_markdown(path, f"archive/{path.name}", archive_hits)

    # Scan drafts (including saved-*.md matched by content only!), index, temp files, and SQLite journals
    draft_hits = []
    index_hits = []
    temp_hits = []
    journal_hits = []
    if project.runtime.is_dir() and hooks_mod.same_resolved_path(project.runtime):
        for child in sorted(project.runtime.iterdir(), key=lambda p: p.name):
            name = child.name
            if child.is_symlink() or not child.is_file():
                continue
            ws_rel = child.relative_to(project.root).as_posix()
            st_size = child.stat().st_size
            if name == "index.sqlite3":
                index_hits.append({"path": ws_rel, "bytes": st_size, "_abs_path": child})
                file_hashes.append((ws_rel, str(st_size), []))
            elif name in ("index.sqlite3-wal", "index.sqlite3-shm", "index.sqlite3-journal"):
                journal_hits.append({"path": ws_rel, "bytes": st_size, "_abs_path": child})
                file_hashes.append((ws_rel, str(st_size), []))
            elif name.startswith("index-") and ".tmp" in name:
                temp_hits.append({"path": ws_rel, "bytes": st_size, "_abs_path": child})
                file_hashes.append((ws_rel, str(st_size), []))
            elif child.suffix.lower() == ".md":
                try:
                    dtext = child.read_text(encoding="utf-8-sig", errors="replace")
                except OSError:
                    continue
                if any(tok in dtext for tok in body_tokens):
                    draft_hits.append({"path": ws_rel, "bytes": st_size, "_abs_path": child})
                    file_hashes.append((ws_rel, hashlib.sha256(dtext.encode("utf-8")).hexdigest(), []))

    git_tracked = _check_git_tracked_paths(project, hooks_mod, workspace_rel_paths)
    token_material = json.dumps(
        {"target_id": tid, "include_summary": include_summary, "files": file_hashes},
        ensure_ascii=False,
        sort_keys=True,
    )
    confirm_token = hashlib.sha256(token_material.encode("utf-8")).hexdigest()[:12]

    return {
        "target_task": target_task,
        "daily_hits": daily_hits,
        "archive_hits": archive_hits,
        "summary_hits": summary_hits,
        "draft_hits": draft_hits,
        "index_hits": index_hits,
        "temp_hits": temp_hits,
        "journal_hits": journal_hits,
        "git_tracked": git_tracked,
        "confirm_token": confirm_token,
    }


def _strip_internal_fields(items: list[dict]) -> list[dict]:
    return [{k: v for k, v in item.items() if not k.startswith("_")} for item in items]


def run_govern_purge(
    project,
    hooks_mod,
    target_id: str,
    *,
    reason: str,
    include_summary: bool = False,
    confirm_token: str | None = None,
    today: date | None = None,
):
    """G4 dedicated permanent purge workflow: preview impact manifest by default, execute only with valid confirm token."""
    today = today or date.today()
    reason_clean = " ".join((reason or "").split()).strip()
    if not reason_clean:
        raise ValueError("永久清除必须通过 --reason 提供依据。")

    plan = _build_purge_plan(project, hooks_mod, target_id, include_summary=include_summary, today=today)
    target = plan["target_task"]

    if plan["git_tracked"]:
        git_warning = (
            f"警告：以下受影响文件已被 Git 跟踪（{', '.join(plan['git_tracked'])}）。"
            "本地永久清除仅删除当前工作树与本地索引中的内容，无法改写已有 Git 提交历史、远程仓库或外部备份；"
            "如需清理 Git 历史，请按团队流程单独处理。"
        )
    else:
        git_warning = (
            "边界说明：永久清除覆盖本工作区的 Markdown 原文、草稿、SQLite 索引、临时文件与数据库日志，"
            "但无法清理外部备份、独立同步副本或历史上曾提交过的 Git 记录。"
        )

    recovery_design = (
        "中断恢复：执行前在 `.workbuddy/.hook-state/purge-journal.json` 记录操作清单，每个 Markdown 文件采用同目录原子替换；"
        "若中途异常中断，`doctor` 会检出未完成日志并提示重新执行预览/清除及 `reindex`。"
    )

    payload = {
        "schema_version": SCHEMA_VERSION,
        "mode": "preview",
        "action": "purge",
        "reason": reason_clean,
        "include_summary": include_summary,
        "target": {
            "task_id": target["task_id"],
            "title": target["display_title"] or "(无标题)",
            "source": f"{target['rel_path']}:L{target['start_line']}-L{target['end_line']}",
        },
        "confirm_token": plan["confirm_token"],
        "impact": {
            "summary": _strip_internal_fields(plan["summary_hits"]),
            "daily_logs": _strip_internal_fields(plan["daily_hits"]),
            "archive": _strip_internal_fields(plan["archive_hits"]),
            "drafts": _strip_internal_fields(plan["draft_hits"]),
            "index": _strip_internal_fields(plan["index_hits"]),
            "temp_files": _strip_internal_fields(plan["temp_hits"]),
            "db_journals": _strip_internal_fields(plan["journal_hits"]),
        },
        "git_tracked_files": plan["git_tracked"],
        "git_boundary_warning": git_warning,
        "recovery_protocol": recovery_design,
    }

    if confirm_token is None:
        return payload

    if confirm_token.strip() != plan["confirm_token"]:
        raise ValueError(
            "永久清除确认口令不匹配（或工作区文件在预览后已变化），已拒绝执行。"
            "请先不带 --confirm 重新运行预览并核对影响清单。"
        )

    # Execute permanent purge inside append_lock with crash-recovery journal & atomic rewrites.
    project.memory.mkdir(parents=True, exist_ok=True)
    project.ensure_runtime()
    journal_path = project.runtime / PURGE_JOURNAL_NAME
    had_index = bool(plan["index_hits"])

    with hooks_mod.append_lock(project.memory / ".append.lock"):
        # Re-verify inside lock so concurrent edits cannot be silently overwritten.
        locked_plan = _build_purge_plan(project, hooks_mod, target_id, include_summary=include_summary, today=today)
        if locked_plan["confirm_token"] != plan["confirm_token"]:
            raise ValueError("锁定期间工作区记忆发生变化，已中止永久清除，请重新预览。")

        journal_data = {
            "target_id": target["task_id"],
            "phase": "rewriting",
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "affected_markdown": [
                item["path"]
                for item in (*locked_plan["summary_hits"], *locked_plan["daily_hits"], *locked_plan["archive_hits"])
                if item["will_modify"]
            ],
        }
        hooks_mod.atomic_write(journal_path, json.dumps(journal_data, ensure_ascii=False, indent=2).encode("utf-8"))

        rewritten_files = []
        for entry in (*locked_plan["summary_hits"], *locked_plan["daily_hits"], *locked_plan["archive_hits"]):
            if not entry["will_modify"]:
                continue
            abs_path: Path = entry["_abs_path"]
            if not hooks_mod.same_resolved_path(abs_path):
                raise OSError(f"拒绝改写非安全路径：{abs_path}")
            new_bytes = _rewrite_markdown_excluding_lines(entry["_raw_lines"], entry["_remove_indices"])
            hooks_mod.atomic_write(abs_path, new_bytes)
            rewritten_files.append(entry["path"])

        journal_data["phase"] = "cleaning_runtime"
        hooks_mod.atomic_write(journal_path, json.dumps(journal_data, ensure_ascii=False, indent=2).encode("utf-8"))

        removed_runtime = []
        failed_runtime = []
        for entry in (*locked_plan["draft_hits"], *locked_plan["index_hits"], *locked_plan["temp_hits"], *locked_plan["journal_hits"]):
            abs_path = entry["_abs_path"]
            try:
                if abs_path.is_file() and not abs_path.is_symlink() and hooks_mod.same_resolved_path(abs_path):
                    abs_path.unlink(missing_ok=True)
                    removed_runtime.append(entry["path"])
            except OSError:
                failed_runtime.append(entry["path"])

        rebuilt_index = False
        if had_index and not failed_runtime:
            try:
                idx = hooks_mod._load_memory_index()
                if idx is not None:
                    idx.rebuild_index(project, hooks_mod, today=today)
                    rebuilt_index = True
            except Exception:
                rebuilt_index = False

        # Never silently declare permanent purge complete if any cache/index/draft could not be cleared!
        stale_index_remains = had_index and not rebuilt_index and (project.runtime / "index.sqlite3").exists()
        if failed_runtime or stale_index_remains:
            remaining = list(dict.fromkeys([
                *failed_runtime,
                *([] if not stale_index_remains else [".workbuddy/.hook-state/index.sqlite3"]),
            ]))
            journal_data["phase"] = "cleanup_incomplete"
            journal_data["remaining_files"] = remaining
            hooks_mod.atomic_write(journal_path, json.dumps(journal_data, ensure_ascii=False, indent=2).encode("utf-8"))
            raise OSError(
                f"永久清除已改写 Markdown，但以下缓存/草稿/索引未能清理（可能被其他进程占用）：{', '.join(remaining)}。"
                "已保留 purge-journal.json，请关闭占用进程后运行 `reindex` 或重新核对清理。"
            )

        journal_path.unlink(missing_ok=True)

    payload["mode"] = "applied"
    payload["applied_summary"] = {
        "rewritten_markdown": rewritten_files,
        "removed_runtime_files": removed_runtime,
        "index_rebuilt_clean": rebuilt_index,
    }
    return payload


def format_govern_purge_text(payload: dict) -> str:
    mode_zh = (
        "已执行永久清除"
        if payload["mode"] == "applied"
        else f"影响清单预览（未修改任何文件；确认后请传入 --confirm {payload['confirm_token']}）"
    )
    lines = [
        f"永久遗忘流程：{mode_zh}",
        f"目标任务：{payload['target']['task_id']} | {payload['target']['title']} | {payload['target']['source']}",
        f"依据：{payload['reason']}",
        "",
        "### 影响清单",
    ]
    labels = [
        ("summary", "长期笔记 (MEMORY.md)"),
        ("daily_logs", "日期日志"),
        ("archive", "归档日志"),
        ("drafts", "未清理草稿"),
        ("index", "SQLite 索引"),
        ("temp_files", "临时文件"),
        ("db_journals", "数据库日志 (WAL/SHM/Journal)"),
    ]
    for key, label in labels:
        items = payload["impact"][key]
        if not items:
            lines.append(f"- {label}：无")
        else:
            desc = "；".join(
                f"{it['path']}" + (f"（行 {it['lines_to_remove']}）" if it.get("lines_to_remove") else "")
                for it in items
            )
            lines.append(f"- {label}（{len(items)} 项）：{desc}")
    lines.append("")
    lines.append(payload["git_boundary_warning"])
    lines.append(payload["recovery_protocol"])
    if payload["mode"] == "applied":
        summary = payload["applied_summary"]
        lines.append(
            f"\n执行结果：已改写 {len(summary['rewritten_markdown'])} 篇 Markdown，"
            f"清理 {len(summary['removed_runtime_files'])} 个缓存/草稿/日志文件，"
            f"索引洁净重建={'是' if summary['index_rebuilt_clean'] else '否'}。"
        )
    return "\n".join(lines)


def _inspect_index_readonly(project, hooks_mod, *, today=None):
    """Strictly read-only deep inspection of index.sqlite3 capability, version, integrity, and staleness."""
    today = today or date.today()
    idx = hooks_mod._load_memory_index()
    if idx is None:
        return {
            "state": "module_missing",
            "available": False,
            "sqlite_version": None,
            "schema_version": None,
            "parser_version": None,
            "generation": None,
            "bytes": 0,
            "stale_reason": None,
            "recovery": "确认插件包内 hooks/memory_index.py 完整。",
        }

    cap = idx.probe_capabilities(use_cache=False)
    if not cap["available"]:
        return {
            "state": "capability_unavailable",
            "available": False,
            "sqlite_version": cap["sqlite_version"],
            "reason": cap["reason"],
            "schema_version": None,
            "parser_version": None,
            "generation": None,
            "bytes": 0,
            "stale_reason": None,
            "recovery": "当前 Python SQLite 缺少 FTS5/trigram，已自动回退直读；升级含 FTS5 trigram 的 Python 后可启用索引。",
        }

    db_path = idx.index_path(project)
    if not db_path.is_file():
        return {
            "state": "not_built",
            "available": True,
            "sqlite_version": cap["sqlite_version"],
            "schema_version": idx.SCHEMA_VERSION,
            "parser_version": idx.PARSER_VERSION,
            "generation": 0,
            "bytes": 0,
            "stale_reason": None,
            "recovery": "首次运行 search、recall 或手动执行 reindex 时会自动建立索引。",
        }
    if not hooks_mod.same_resolved_path(db_path):
        return {
            "state": "unsafe_path",
            "available": False,
            "sqlite_version": cap["sqlite_version"],
            "bytes": 0,
            "stale_reason": "索引路径包含非法链接",
            "recovery": "移除 .workbuddy/.hook-state/index.sqlite3 链接后重新运行 reindex。",
        }

    size_bytes = 0
    try:
        size_bytes = db_path.stat().st_size
    except OSError:
        pass

    wal = db_path.with_name(db_path.name + "-wal")
    if wal.is_file() and wal.stat().st_size:
        return {
            "state": "wal_pending", "available": True, "bytes": size_bytes,
            "sqlite_version": cap["sqlite_version"],
            "recovery": "有未合并的 WAL，暂不打开索引。待写入结束后再次检查。",
        }
    conn = None
    try:
        conn = idx._open_db(db_path, readonly=True)
        qcheck = conn.execute("PRAGMA quick_check").fetchone()
        if not qcheck or qcheck[0] != "ok":
            return {
                "state": "corrupt",
                "available": True,
                "sqlite_version": cap["sqlite_version"],
                "bytes": size_bytes,
                "stale_reason": "SQLite 完整性校验失败",
                "recovery": "运行 `reindex` 重建索引；期间可正常使用 `--no-index` 直读。",
            }
        rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        schema_v = rows.get("schema_version")
        parser_v = rows.get("parser_version")
        complete = rows.get("complete")
        generation = int(rows.get("generation", "0")) if rows.get("generation", "").isdigit() else None

        if complete != "1":
            return {
                "state": "incomplete",
                "available": True,
                "sqlite_version": cap["sqlite_version"],
                "schema_version": schema_v,
                "parser_version": parser_v,
                "generation": generation,
                "bytes": size_bytes,
                "stale_reason": "索引构建未完成（complete != 1）",
                "recovery": "运行 `reindex` 重新生成索引。",
            }
        if schema_v != str(idx.SCHEMA_VERSION) or parser_v != str(idx.PARSER_VERSION):
            return {
                "state": "schema_outdated",
                "available": True,
                "sqlite_version": cap["sqlite_version"],
                "schema_version": schema_v,
                "expected_schema_version": str(idx.SCHEMA_VERSION),
                "parser_version": parser_v,
                "generation": generation,
                "bytes": size_bytes,
                "stale_reason": f"索引版本过期（当前 schema={schema_v}/parser={parser_v}，需要 {idx.SCHEMA_VERSION}/{idx.PARSER_VERSION}）",
                "recovery": "运行 `reindex`（或下次 search/recall 将自动重建）。",
            }

        # Compare indexed files with live files (including racy-clean/rollback SHA-256 check) without mutating DB
        live = idx._collect_live_files(project, today=today)
        meta = idx._load_valid_meta(conn)
        stale = idx.check_stale_files_readonly(conn, live, meta)
        db_file_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        stale_parts = []
        if stale["added"]:
            stale_parts.append(f"新增 {len(stale['added'])} 篇")
        if stale["modified"]:
            stale_parts.append(f"修改 {len(stale['modified'])} 篇")
        if stale["deleted"]:
            stale_parts.append(f"删除 {len(stale['deleted'])} 篇")
        stale_reason = "、".join(stale_parts) if stale_parts else None
        return {
            "state": "stale" if stale_reason else "ready",
            "available": True,
            "sqlite_version": cap["sqlite_version"],
            "schema_version": schema_v,
            "parser_version": parser_v,
            "generation": generation,
            "indexed_files": db_file_count,
            "bytes": size_bytes,
            "stale_reason": stale_reason,
            "recovery": "下次 search/recall 将增量同步，或运行 `reindex` 立即刷新。" if stale_reason else None,
        }
    except Exception as exc:
        return {
            "state": "corrupt",
            "available": True,
            "sqlite_version": cap["sqlite_version"],
            "bytes": size_bytes,
            "stale_reason": f"索引已损坏或不可读（{type(exc).__name__}）",
            "recovery": "运行 `reindex` 重建索引；期间不影响 Markdown 原文读取。",
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def build_doctor_report(project, hooks_mod, *, today=None):
    """Strictly read-only diagnostic report (G5). Never creates dirs/files or leaks sensitive data."""
    today = today or date.today()
    disabled = (project.base / "memory.disabled").exists()
    available = project.available()
    workspace_state = "disabled" if disabled else ("enabled" if available else "unavailable")

    git_line = project.git_status() if available else "Git：未检查（工作区未启用）"
    if "不是 Git 仓库" in git_line or "Git 不可用" in git_line:
        git_code = "not_git_or_unavailable"
    elif "记忆目录已被忽略" in git_line:
        git_code = "ignored"
    elif "记忆目录未被忽略" in git_line:
        git_code = "unignored"
    else:
        git_code = "unknown"

    # Read-only writability check across deepest existing memory/base/root dir and runtime dir (never creates probe files)
    def _dir_writable(path: Path) -> bool:
        if not os.access(path, os.W_OK):
            return False
        if os.name == "nt":
            try:
                attrs = getattr(path.stat(), "st_file_attributes", 0)
                ro_flag = getattr(os.stat_result, "FILE_ATTRIBUTE_READONLY", 0x1)
                if attrs & ro_flag and path == project.memory:
                    return False
            except OSError:
                return False
        return True

    writable_targets = []
    for candidate in (project.memory, project.base, project.root):
        if candidate.exists():
            writable_targets.append(candidate)
            break
    if project.runtime.exists():
        writable_targets.append(project.runtime)
    is_writable = all(_dir_writable(p) for p in writable_targets) if writable_targets else False
    extended_path = os.name == "nt" and str(project.root).startswith("\\\\?\\")

    # Last sanitized hook diagnostic (strictly validated against hooks_mod.DIAGNOSTIC regex!)
    last_error = None
    last_error_recovery = None
    diag_file = project.runtime / "last-error.txt"
    if hooks_mod.same_resolved_path(diag_file) and diag_file.is_file():
        try:
            raw = diag_file.read_bytes()[:256].decode("ascii", errors="replace").strip()
            if hooks_mod.DIAGNOSTIC.fullmatch(raw):
                last_error = raw
                if "ScanLimit" in raw:
                    last_error_recovery = "上次扫描触及超时或条目上限已安全放行，大仓库属正常保护行为。"
                elif "ScanModeChanged" in raw or "ScanAlgoChanged" in raw:
                    last_error_recovery = "扫描方式或算法版本切换期间已安全放行，下轮自动恢复基线。"
                else:
                    last_error_recovery = "检查工作区目录权限、磁盘空间及插件版本是否一致。"
        except OSError:
            last_error = "诊断文件不可读"

    # Incomplete purge journal check
    purge_journal = None
    pj_path = project.runtime / PURGE_JOURNAL_NAME
    if hooks_mod.same_resolved_path(pj_path) and pj_path.is_file():
        try:
            pj = json.loads(pj_path.read_text(encoding="utf-8"))
            purge_journal = {
                "file": PURGE_JOURNAL_NAME,
                "target_id": pj.get("target_id") if isinstance(pj, dict) else None,
                "phase": pj.get("phase") if isinstance(pj, dict) else None,
                "recovery": "检测到上次永久清除未正常收尾：核对目标内容后可重新运行 `govern purge` 或 `reindex` 并清理遗留日志。",
            }
        except (OSError, ValueError):
            purge_journal = {
                "file": PURGE_JOURNAL_NAME,
                "target_id": None,
                "phase": "unreadable",
                "recovery": "检测到损坏的 purge-journal.json，请核对记忆目录后运行 `reindex`。",
            }

    idx_info = _inspect_index_readonly(project, hooks_mod, today=today) if available else {
        "state": "skipped",
        "available": False,
        "recovery": None,
    }
    legacy_conflict = project.uses_legacy_hooks() if available else False
    gov_state = evaluate_governance(project, hooks_mod, today=today, use_index=False) if available else None
    suggestions = build_curation_suggestions(project, hooks_mod, today=today, gov_state=gov_state) if available else None

    return {
        "schema_version": SCHEMA_VERSION,
        "version": hooks_mod.plugin_version(),
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "workspace_state": workspace_state,
        "readonly_workspace": not is_writable,
        "windows_extended_path": extended_path,
        "legacy_hooks_conflict": legacy_conflict,
        "git": {"status": git_code, "detail": git_line},
        "last_hook_diagnostic": {"detail": last_error, "recovery": last_error_recovery},
        "incomplete_purge_journal": purge_journal,
        "index": idx_info,
        "governance": (
            {
                "valid_events": gov_state["valid_event_count"],
                "diagnostics_count": len(gov_state["diagnostics"]),
                "conflicts_count": len(suggestions["conflicts"]),
                "summary_overflow": bool(suggestions["summary_overflow"]),
                "stale_logs_count": len(suggestions["stale_logs"]),
                "merge_candidates_count": len(suggestions["merge_candidates"]),
            }
            if gov_state and suggestions else None
        ),
        "honesty_note": "doctor 仅报告本机可观察状态；文件或配置存在不代表客户端已信任或实际执行 Hook。",
    }


def format_doctor_text(report: dict) -> str:
    state_map = {
        "enabled": "已启用",
        "disabled": "已暂停（存在 .workbuddy/memory.disabled）",
        "unavailable": "不可用（磁盘根目录、主目录或记忆目录为链接）",
    }
    lines = [
        f"Project Memory {report['version']} 诊断报告（只读）",
        f"Python：{report['python']}",
        f"工作区状态：{state_map.get(report['workspace_state'], report['workspace_state'])}",
        f"目录可写：{'否（只读或权限受限）' if report['readonly_workspace'] else '是'}",
        "Windows 扩展长路径：" + ("已启用 (\\\\?\\)" if report["windows_extended_path"] else "未触发"),
        report["git"]["detail"],
    ]
    if report["legacy_hooks_conflict"]:
        lines.append("旧版冲突：检测到仓库内旧版 .codex/hooks.json 与 .workbuddy/project-memory.py，当前插件 Hook 会跳过执行。")
    diag = report["last_hook_diagnostic"]
    if diag["detail"]:
        lines.append(f"最近一次 Hook 异常（历史）：{diag['detail']}")
        if diag["recovery"]:
            lines.append(f"  建议：{diag['recovery']}")
    if pj := report["incomplete_purge_journal"]:
        lines.append(f"中断恢复告警：存在未完成的 {pj['file']}（phase={pj['phase']}，target={pj['target_id']}）")
        lines.append(f"  建议：{pj['recovery']}")

    idx = report["index"]
    idx_labels = {
        "ready": "已就绪",
        "wal_pending": "存在 WAL，已跳过检查",
        "stale": "已过期",
        "not_built": "未建立",
        "corrupt": "已损坏",
        "incomplete": "未完成构建",
        "schema_outdated": "版本过期",
        "capability_unavailable": "能力不可用（已回退直读）",
        "module_missing": "模块缺失",
        "unsafe_path": "路径异常",
        "skipped": "未检查",
    }
    idx_summary = f"检索索引：{idx_labels.get(idx['state'], idx['state'])}"
    if idx.get("sqlite_version"):
        idx_summary += f"（SQLite {idx['sqlite_version']}"
        if idx.get("schema_version"):
            idx_summary += f"，schema v{idx['schema_version']}"
        if idx.get("generation"):
            idx_summary += f"，第 {idx['generation']} 代"
        idx_summary += "）"
    lines.append(idx_summary)
    if idx.get("stale_reason"):
        lines.append(f"  原因：{idx['stale_reason']}")
    if idx.get("reason"):
        lines.append(f"  原因：{idx['reason']}")
    if idx.get("recovery"):
        lines.append(f"  恢复建议：{idx['recovery']}")

    if gov := report["governance"]:
        lines.append(
            f"治理概况：有效事件 {gov['valid_events']} 条，事件诊断 {gov['diagnostics_count']} 项，"
            f"待核实冲突 {gov['conflicts_count']} 项，超期日志 {gov['stale_logs_count']} 篇，"
            f"可合并组 {gov['merge_candidates_count']} 组"
            + ("，长期笔记超限" if gov["summary_overflow"] else "")
        )
        if gov["conflicts_count"] or gov["diagnostics_count"] or gov["summary_overflow"] or gov["stale_logs_count"]:
            lines.append("  整理建议：运行 `govern suggest` 查看详细只读整理清单。")

    lines.append(f"说明：{report['honesty_note']}")
    return "\n".join(lines)


def build_stats_report(project, hooks_mod, *, today=None):
    """Strictly read-only statistics report (G5)."""
    today = today or date.today()
    summary_path = project.summary_file()
    summary_bytes = summary_path.stat().st_size if summary_path else 0
    summary_chars = 0
    if summary_path:
        try:
            summary_chars = len(hooks_mod.summary_text(summary_path))
        except OSError:
            summary_chars = 0

    logs = sorted(project.dated_logs(today))
    daily_bytes = sum(p.stat().st_size for _, p in logs if p.is_file())
    cutoff = today - hooks_mod.ARCHIVE_AFTER
    stale_daily = sum(1 for d, _ in logs if d < cutoff)

    archives = list(project.archive_files())
    archive_bytes = sum(p.stat().st_size for p in archives if p.is_file())

    open_todos = project.open_items_with_ids(logs, today)
    gov_state = evaluate_governance(project, hooks_mod, today=today, use_index=False)
    tasks_map = gov_state["tasks"]
    by_status = {k: 0 for k in STATUS_LABELS_ZH}
    by_type = {k: 0 for k in TASK_TYPES}
    by_type["unclassified"] = 0
    for st in tasks_map.values():
        by_status[st["status"]] = by_status.get(st["status"], 0) + 1
        t = st["type"]
        if t in by_type:
            by_type[t] += 1
        else:
            by_type["unclassified"] += 1

    # Index + journal disk usage (read-only)
    idx_bytes = 0
    idx_exists = False
    if project.runtime.is_dir():
        for name in ("index.sqlite3", "index.sqlite3-wal", "index.sqlite3-shm", "index.sqlite3-journal"):
            p = project.runtime / name
            if p.is_file() and not p.is_symlink():
                try:
                    idx_bytes += p.stat().st_size
                    if name == "index.sqlite3":
                        idx_exists = True
                except OSError:
                    pass

    total_md_bytes = summary_bytes + daily_bytes + archive_bytes
    return {
        "schema_version": SCHEMA_VERSION,
        "version": hooks_mod.plugin_version(),
        "summary": {
            "exists": summary_path is not None,
            "chars": summary_chars,
            "limit": hooks_mod.SUMMARY_LIMIT,
            "bytes": summary_bytes,
        },
        "daily_logs": {
            "count": len(logs),
            "oldest": logs[0][0].isoformat() if logs else None,
            "newest": logs[-1][0].isoformat() if logs else None,
            "stale_over_30d": stale_daily,
            "bytes": daily_bytes,
        },
        "archive": {
            "count": len(archives),
            "bytes": archive_bytes,
        },
        "tasks": {
            "total": len(tasks_map),
            "by_status": by_status,
            "by_type": by_type,
        },
        "todos": {
            "open_count": len(open_todos),
            "window_days": hooks_mod.ARCHIVE_AFTER.days,
        },
        "governance": {
            "valid_events": gov_state["valid_event_count"],
            "diagnostics": len(gov_state["diagnostics"]),
        },
        "storage": {
            "markdown_bytes": total_md_bytes,
            "markdown_kib": round(total_md_bytes / 1024.0, 2),
        },
        "index": {
            "exists": idx_exists,
            "bytes": idx_bytes,
            "kib": round(idx_bytes / 1024.0, 2),
        },
    }


def format_stats_text(report: dict) -> str:
    s = report["summary"]
    d = report["daily_logs"]
    a = report["archive"]
    t = report["tasks"]
    bs = t["by_status"]
    lines = [
        f"Project Memory {report['version']} 统计概览（只读）",
        (
            f"长期笔记：{s['chars']}/{s['limit']} 字符（{s['bytes'] / 1024.0:.1f} KiB）"
            if s["exists"] else "长期笔记：未建立"
        ),
        (
            f"日期日志：{d['count']} 篇（{d['oldest']} 至 {d['newest']}，{d['bytes'] / 1024.0:.1f} KiB"
            + (f"，其中 {d['stale_over_30d']} 篇超过 30 天" if d["stale_over_30d"] else "")
            + "）"
            if d["count"] else "日期日志：0 篇"
        ),
        f"归档日志：{a['count']} 篇（{a['bytes'] / 1024.0:.1f} KiB）",
        (
            f"任务总数：{t['total']} 条（有效 {bs['active']}、已替代 {bs['superseded']}、"
            f"已失效 {bs['invalidated']}、待核实 {bs['needs_review']}）"
        ),
        f"未完成待办：{report['todos']['open_count']} 项（近 {report['todos']['window_days']} 天）",
        f"治理事件：有效 {report['governance']['valid_events']} 条，诊断 {report['governance']['diagnostics']} 项",
        f"Markdown 原文体积：{report['storage']['markdown_kib']:.2f} KiB（{report['storage']['markdown_bytes']} B）",
        (
            f"索引占用：{report['index']['kib']:.2f} KiB（{report['index']['bytes']} B）"
            if report["index"]["exists"] else "索引占用：未建立（0 B）"
        ),
    ]
    return "\n".join(lines)


def format_explain_text(hooks_mod, payload: dict) -> str:
    q = payload["query_analysis"]
    lines = [
        f"召回解释（只读，不落盘查询）：「{hooks_mod.clip(q['raw'], 80)}」",
        f"候选来源：{payload['candidate_source']}（语料总任务 {payload['total_corpus_docs']}，参与评估 {payload['evaluated_docs']}）",
        f"识别意图：{', '.join(sorted(q['intents'])) or '无'}；关键实体：{', '.join(q['strict_entities']) or '无'}；中文主题词：{', '.join(q['cjk_spans']) or '无'}",
    ]
    if payload["results"]:
        lines.append(f"\n### 命中与排序贡献（共 {len(payload['results'])} 条）")
        for idx, item in enumerate(payload["results"], 1):
            sb = item["score_breakdown"]
            gov = item["governance"]
            st_zh = STATUS_LABELS_ZH.get(gov["status"], gov["status"])
            lines.append(
                f"{idx}. [{item['date']}] {hooks_mod.clip(item['title'], 52)} | {item['source']}:L{item['start_line']} | "
                f"ID: {item['task_id']} | 状态: {st_zh} | 总分: {sb['total']:.4f}"
            )
            lines.append(f"   命中字段：{', '.join(item['matched_fields']) or '无'}")
            lines.append(
                f"   分项：词法={sb['lexical']:.3f} 标题={sb['title']:.3f} 文件={sb['files']:.3f} "
                f"符号={sb['symbols']:.3f} 待办={sb['todos']:.3f} 时效={sb['recency']:.3f} "
                f"引用={sb['references']:.3f} 跨任务加权={sb['cross_ref_boost']:.3f}"
            )
            if item.get("promoted_from"):
                lines.append(f"   替代提升来源：{', '.join(item['promoted_from'])}")
    else:
        lines.append("\n### 命中与排序贡献\n- 无满足证据门槛的命中任务。")

    if payload["filtered_out"]:
        lines.append(f"\n### 过滤与去重原因（共 {len(payload['filtered_out'])} 条，展示前 10 条）")
        for fitem in payload["filtered_out"][:10]:
            lines.append(f"- [{fitem['reason']}] {fitem['task_id']}")
    return "\n".join(lines)
