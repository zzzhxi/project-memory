"""Confirmed, resumable removal of one memory task. No task text in the journal."""

import hashlib
import io
import json
import os
import re
import stat
from datetime import date
from pathlib import Path

JOURNAL = "purge-journal.json"
MARKDOWN = ("summary", "daily_logs", "archive")
CACHE = ("index", "temp_files", "db_journals")
BUCKETS = (*MARKDOWN, "drafts", *CACHE)


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _token(plan):
    return _digest(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode())[:20]


def _check_path(hooks, path):
    if not hooks.same_resolved_path(path) or path.is_symlink():
        raise OSError(f"拒绝使用链接或不安全路径：{path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
        raise OSError(f"拒绝使用重解析点：{path}")


def _check_dirs(project, hooks):
    if not project.available():
        raise OSError("工作区不可用。")
    for path in (project.base, project.memory, project.memory / "archive", project.runtime,
                 project.runtime / JOURNAL, project.runtime / ".draft.lock",
                 project.runtime / ".index.lock", project.memory / ".append.lock"):
        _check_path(hooks, path)


def _file(project, hooks, name, bucket):
    if not isinstance(name, str):
        raise ValueError("清除清单路径异常。")
    # Even a damaged recovery manifest must not grant access to arbitrary paths.
    path = project.root / name
    if not path.is_relative_to(project.root) or path.relative_to(project.root).as_posix() != name:
        raise ValueError("清除清单路径异常。")
    if bucket == "daily_logs":
        valid = path.parent == project.memory and re.fullmatch(r"\d{4}-\d\d-\d\d\.md", path.name)
    elif bucket == "archive":
        valid = path.parent == project.memory / "archive" and path.suffix == ".md"
    elif bucket == "summary":
        valid = path == project.memory / "MEMORY.md"
    else:
        valid = path.parent == project.runtime and _runtime_kind(path.name) == bucket
    if not valid or ".." in path.parts or ":" in path.name:
        raise ValueError("清除清单超出允许范围。")
    _check_path(hooks, path)
    return path


def _runtime_kind(name):
    if name == "index.sqlite3":
        return "index"
    if name in ("index.sqlite3-wal", "index.sqlite3-shm", "index.sqlite3-journal"):
        return "db_journals"
    if re.fullmatch(r"index-[\w-]+\.tmp(?:-(?:wal|shm|journal))?", name):
        return "temp_files"
    if name.lower().endswith(".md"):
        return "drafts"
    return None


def _read(path):
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        raw = stream.read()
        after = os.fstat(stream.fileno())
    if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, len(raw)) or not os.path.samestat(after, path.lstat()):
        raise OSError(f"文件在读取期间发生变化：{path.name}")
    return raw, [after.st_dev, after.st_ino]


def _cut(raw, numbers):
    # Match the parser's CR/LF/CRLF lines, preserving even invalid UTF-8
    # outside the removed ranges, original BOM and final newline status.
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    lines = io.StringIO(raw[len(bom):].decode("utf-8", "surrogateescape"), newline="")
    drop = set(numbers)
    kept = "".join(line for n, line in enumerate(lines, 1) if n not in drop)
    return bom + kept.encode("utf-8", "surrogateescape") if kept else b""


def _identifiers(text):
    # Only keep digests in the recovery journal. A reference to a task ID
    # alone is not evidence that another draft contains a copy.
    return {_digest(word.encode()) for word in re.findall(r"[a-zA-Z0-9_]{12,}", text)
            if not word.startswith(("t_", "d_"))}


def _draft_key(hooks, title, body):
    title = hooks.HEADING_TIME.sub("", hooks.HEADING_DATE.sub("", hooks.normalize_title(title)))
    text = "\n".join(body).strip("\n")
    return {"section": _digest((title + "\n" + text).encode()), "identifiers": sorted(_identifiers(text))}


def _draft_ranges(hooks, raw, tid, match_key, path):
    # Only a complete draft section can be removed. A shared sentence or
    # a reference embedded in another task is never a whole-file match.
    lines = list(hooks.code_aware_lines(io.StringIO(raw.decode("utf-8-sig", "replace"), newline=None)))
    headings = [(i, m) for i, (line, kind) in enumerate(lines)
                if kind is None and (m := hooks.DRAFT_HEADING.match(line))]
    starts = [(i, m) for i, m in headings if m[1] == "#"] or headings
    if not starts:
        starts = [(0, None)]
    drop = set()
    for pos, (start, heading) in enumerate(starts):
        end = starts[pos + 1][0] if pos + 1 < len(starts) else len(lines)
        title = (heading[2] or "") if heading else ""
        body = []
        ids = set()
        receipts = set()
        for i in range(start + int(bool(heading)), end):
            line, kind = lines[i]
            if kind is None and (m := hooks.TASK_ID_COMMENT.fullmatch(line)):
                ids.add(m[1])
            elif kind is None and hooks.RECEIPT_COMMENT.fullmatch(line):
                receipts.add(i + 1)
            else:
                if kind is None and hooks.DRAFT_HEADING.match(line):
                    line = line.replace("##", "###", 1)
                body.append(line)
        exact = _draft_key(hooks, title, body)["section"] == match_key["section"]
        # A single-note receipt draft must also reproduce a distinctive
        # identifier from the target body before it qualifies as a copy.
        notes = [line.strip() for line in body if line.strip()]
        reference = (hooks.RECEIPT_PATTERN.fullmatch(path.stem) and len(starts) == 1
                     and len(notes) == 1 and notes[0].split()[-1] == tid
                     and _identifiers(notes[0]).intersection(match_key["identifiers"])
                     and re.findall(r"(?:t_[0-9a-f]{12}|d_\w+_\d+_[0-9a-f]{12})", notes[0]) == [tid])
        if ids == {tid} or (not ids and (exact or reference)):
            drop.update(set(range(start + 1, end + 1)) - receipts)
    return drop


def _markdown_ranges(hooks, gov, raw, name, bucket, target, include_summary, changed_ids):
    recall = hooks._load_memory_recall()
    tid = target["task_id"]
    try:
        fdate = date.fromisoformat(Path(name).stem).isoformat()
    except ValueError:
        fdate = None

    def parse(data):
        return recall.parse_task_bytes(hooks, data, name, fdate, MARKDOWN.index(bucket), physical=True)

    tasks = parse(raw)
    drop = set()
    kept = []
    found = False
    for task in tasks:
        if task["task_id"] == tid and name == target["rel_path"]:
            drop.update(task["line_nums"])
            found = True
            continue
        events = gov.extract_task_governance_signals(task["heading_line"], task["body_lines"])["events"]
        related = [ev for ev in events if ev.get("valid") and tid in
                   (ev["target_id"], ev["replacement_id"], ev["other_id"])]
        if related and gov.is_governance_wrapper(task["display_title"], task["body_lines"], events, hooks):
            drop.update(task["line_nums"])
            continue
        drop.update(ev["line"] for ev in related)
        kept.append(task)
    if name == target["rel_path"] and not found:
        raise ValueError("未能定位清除目标，已拒绝执行。")
    if bucket == "summary" and include_summary:
        for n, (line, kind) in enumerate(hooks.code_aware_lines(
                io.StringIO(raw.decode("utf-8-sig", "replace"), newline=None)), 1):
            if kind is None and tid in line and not hooks.RECEIPT_COMMENT.fullmatch(line):
                drop.add(n)
    if drop:
        after = parse(_cut(raw, drop))
        # Never retarget an old ID to the next identical occurrence.
        surviving = [t for t in kept if t["line_nums"] - drop]
        if len(after) != len(surviving):
            raise ValueError(f"{name} 清除会改变其他任务的分段，已拒绝执行。")
        for old, new in zip(surviving, after):
            if old["task_id"] != new["task_id"]:
                # Explicitly requested edits to a living summary may change
                # its own derived ID, never that of an untouched neighbour.
                if bucket == "summary" and include_summary and old["line_nums"] & drop and old["id_kind"] == "derived":
                    changed_ids.add(old["task_id"])
                    continue
                raise ValueError(f"{name} 清除会改变其他任务的标识 {old['task_id']}，已拒绝执行。")
    return drop


def _plan(project, hooks, gov, tid, include_summary, today):
    recall = hooks._load_memory_recall()
    target = recall.resolve_task_by_id(project, hooks, tid, today=today)
    tid = target["task_id"]
    match_key = _draft_key(hooks, target["display_title"], [ln for _, ln in target["body_lines"]])
    impact = {key: [] for key in BUCKETS}
    files = []
    if summary := project.summary_file():
        files.append(("summary", summary))
    files.extend(("daily_logs", p) for _, p in sorted(project.dated_logs(today)))
    files.extend(("archive", p) for p in project.archive_files())
    if project.runtime.is_dir():
        for p in sorted(project.runtime.iterdir()):
            if kind := _runtime_kind(p.name):
                files.append((kind, p))

    warnings = []
    changed_ids = set()
    found = False
    for kind, path in files:
        rel = path.relative_to(project.root).as_posix()
        _file(project, hooks, rel, kind)
        raw, identity = _read(path)
        drop = set()
        if kind in MARKDOWN:
            name = path.relative_to(project.memory).as_posix()
            drop = _markdown_ranges(hooks, gov, raw, name, kind, target, include_summary, changed_ids)
            found |= name == target["rel_path"] and bool(drop)
            if not drop and not (kind == "summary" and tid.encode() in raw):
                continue
        elif kind == "drafts":
            drop = _draft_ranges(hooks, raw, tid, match_key, path)
            if not drop:
                if tid.encode() in raw:
                    warnings.append(rel)
                continue
        result = _cut(raw, drop) if drop else raw
        delete = kind in CACHE or (kind == "drafts" and not result.strip())
        impact[kind].append({
            "path": rel, "bytes": len(raw), "lines_to_remove": sorted(drop),
            "will_modify": bool(drop) or delete, "delete": delete,
            "_before": _digest(raw), "_after": None if delete else _digest(result), "_identity": identity,
        })
    if not found:
        raise ValueError("清除目标不在可管理的记忆文件内。")
    for old_id in changed_ids:
        if any(old_id.encode() in path.read_bytes() for kind, path in files if kind in MARKDOWN):
            raise ValueError("摘要改写会改变仍被引用的派生标识，已拒绝执行。")
    names = [item["path"] for items in impact.values() for item in items]
    tracked = hooks.git_output(project.root, "ls-files", "-z", "--", *names)
    tracked = sorted(os.fsdecode(s).replace("\\", "/") for s in tracked.split(b"\0") if s) if isinstance(tracked, bytes) else []
    return {
        "format": 1, "workspace": _digest(str(project.root).encode()), "target_id": tid,
        "include_summary": include_summary, "impact": impact, "draft_key": match_key,
        "tracked": tracked, "review": warnings,
    }, target


def _load_pending(project, hooks, tid, include_summary):
    path = project.runtime / JOURNAL
    _check_path(hooks, path)
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_bytes())
        plan = record["plan"]
        if (plan["format"] != 1 or plan["workspace"] != _digest(str(project.root).encode())
                or record["token"] != _token(plan) or set(plan["impact"]) != set(BUCKETS)
                or record["phase"] not in ("rewriting", "cleanup_incomplete", "rebuilding")):
            raise ValueError
        for kind, entries in plan["impact"].items():
            for entry in entries:
                _file(project, hooks, entry["path"], kind)
                if (not isinstance(entry.get("will_modify"), bool)
                        or not isinstance(entry.get("delete"), bool)
                        or entry["delete"] and kind in MARKDOWN
                        or not isinstance(entry["lines_to_remove"], list)):
                    raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError("存在旧版或异常清除日志，须先人工核实，禁止覆盖。") from exc
    if tid != plan["target_id"] or include_summary != plan["include_summary"]:
        raise ValueError(f"请先恢复未完成的清除 {plan['target_id']}，保持原 --include-summary 选项。")
    return record


def _save(project, hooks, record):
    _check_dirs(project, hooks)
    hooks.atomic_write(project.runtime / JOURNAL, json.dumps(record, ensure_ascii=False).encode())


def _verify(path, entry):
    raw, identity = _read(path)
    if identity != entry["_identity"] or _digest(raw) != entry["_before"]:
        raise OSError(f"{path.name} 在清除期间已变化，已保留文件，请核对。")
    return raw


def _claim_path(path, token, entry):
    return path.with_name("saved-" + _digest((token + entry["path"]).encode())[:32] + ".md")


def _apply_entry(project, hooks, kind, entry, token):
    if not entry["will_modify"]:
        return
    path = _file(project, hooks, entry["path"], kind)
    if kind in MARKDOWN:
        _rewrite_markdown(hooks, path, entry, token)
        return
    # A draft can be edited independently of .append.lock. Claim its name
    # before the final content/identity check, just as in clean_draft.
    claim = None
    if kind == "drafts":
        claim = _claim_path(path, token, entry)
        _check_path(hooks, claim)
    if claim is None or not claim.exists():
        if not path.exists() and entry["delete"]:
            return
        if not entry["delete"] and _digest(path.read_bytes()) == entry["_after"]:
            return
        raw = _verify(path, entry)
        if claim is not None:
            path.rename(claim)
    if claim is not None:
        _check_path(hooks, claim)
        raw = _verify(claim, entry)
    if entry["delete"]:
        (claim or path).unlink()
        return
    new = _cut(raw, entry["lines_to_remove"])
    if _digest(new) != entry["_after"]:
        raise OSError(f"{path.name} 改写校验失败。")
    _check_path(hooks, path)
    if not path.exists():
        with path.open("xb") as out:
            out.write(new)
    if _digest(path.read_bytes()) != entry["_after"]:
        raise OSError(f"草稿已换稿，保留 {claim.name} 供核对。")
    _verify(claim, entry)
    claim.unlink()


def _rewrite_markdown(hooks, path, entry, token):
    # A stable, non-Markdown name lets a retry finish after either rename or
    # publication without indexing a second copy of the original.
    saved = _claim_path(path, token, entry).with_suffix(".pending")
    _check_path(hooks, saved)
    if path.exists() and _digest(path.read_bytes()) == entry["_after"]:
        if saved.exists():
            _verify(saved, entry)
            saved.unlink()
        return
    recovering = saved.exists()
    raw = _verify(saved if recovering else path, entry)
    new = _cut(raw, entry["lines_to_remove"])
    if _digest(new) != entry["_after"]:
        raise OSError(f"{path.name} 改写校验失败。")

    def claim_original():
        if not recovering:
            _check_path(hooks, path)
            _verify(path, entry)
            if saved.exists():
                raise OSError(f"发现已有备份 {saved.name}，请核对。")
            path.rename(saved)
        _check_path(hooks, saved)
        _verify(saved, entry)

    try:
        hooks.atomic_write(path, new, claim=claim_original)
    except OSError as exc:
        if saved.exists():
            _check_path(hooks, saved)
            if not path.exists():
                hooks.publish_exclusive(saved, path)
            else:
                raise OSError(f"{path.name} 已换稿，保留 {saved.name} 供核对。") from exc
        raise
    _verify(saved, entry)
    if _digest(path.read_bytes()) != entry["_after"]:
        raise OSError(f"{path.name} 已变化，保留 {saved.name} 供核对。")
    saved.unlink()


def _execute(project, hooks, record, today, *, resuming):
    plan = record["plan"]
    impact = plan["impact"]
    token = record["token"]
    preserved = []
    if record["phase"] == "rewriting":
        for kind in MARKDOWN:
            for entry in impact[kind]:
                _apply_entry(project, hooks, kind, entry, token)
        record["phase"] = "cleanup_incomplete"
        _save(project, hooks, record)
    if record["phase"] == "cleanup_incomplete":
        for kind in ("drafts", *CACHE):
            for entry in impact[kind]:
                if resuming and kind == "drafts":
                    path = _file(project, hooks, entry["path"], kind)
                    # An independently replaced draft is outside the original
                    # confirmation. Never delete it or mistake it for a copy.
                    if path.exists() and not _claim_path(path, token, entry).exists():
                        raw, identity = _read(path)
                        changed = identity != entry["_identity"] or _digest(raw) != entry["_before"]
                        if changed and not _draft_ranges(hooks, raw, plan["target_id"], plan["draft_key"], path):
                            preserved.append(entry["path"])
                            continue
                _apply_entry(project, hooks, kind, entry, token)
        record["phase"] = "rebuilding"
        _save(project, hooks, record)
    # Re-read affected files and inventory after cleanup. An unexpected
    # copy must not be deleted without review or reported as a success.
    for kind in MARKDOWN:
        for item in impact[kind]:
            if item["will_modify"]:
                path = _file(project, hooks, item["path"], kind)
                if _digest(path.read_bytes()) != item["_after"]:
                    raise OSError(f"{path.name} 已变化，清除结果待核对。")
    for path in project.runtime.iterdir():
        kind = _runtime_kind(path.name)
        if kind is None:
            continue
        _check_path(hooks, path)
        if kind == "drafts":
            if _draft_ranges(hooks, path.read_bytes(), plan["target_id"], plan["draft_key"], path):
                raise OSError(f"发现新的匹配草稿 {path.name}，请核对后恢复。")
        elif kind != "index" or not impact["index"]:
            raise OSError(f"发现额外的索引或临时文件 {path.name}，请核对后恢复。")
    rebuild = bool(impact["index"]) and project.runtime_git_safe()
    if rebuild:
        try:
            idx = hooks._load_memory_index()
            if idx is None:
                raise RuntimeError("缺少索引模块")
            idx._rebuild_index(project, hooks, today=today)
        except Exception as exc:
            raise OSError("原文已清除，索引洁净重建失败。保留清除日志，请排除故障后重试原命令。") from exc
    _check_dirs(project, hooks)
    (project.runtime / JOURNAL).unlink()
    return {
        "rewritten_markdown": [e["path"] for k in MARKDOWN for e in impact[k] if e["will_modify"]],
        "preserved_replacements": preserved,
        "removed_runtime_files": [e["path"] for k in ("drafts", *CACHE) for e in impact[k]
                                  if e["delete"] and e["path"] not in preserved],
        "index_rebuilt_clean": rebuild,
    }


def run(project, hooks, gov, tid, *, reason, include_summary=False, confirm_token=None, today=None):
    today = today or date.today()
    reason = " ".join((reason or "").split())
    if not reason or not gov._is_valid_task_id(tid):
        raise ValueError("永久清除必须提供完整任务标识与 --reason。")
    tid = tid.strip()
    _check_dirs(project, hooks)
    if confirm_token is None:
        return _process(project, hooks, gov, tid, reason, include_summary, None, today)
    # Never inventory an index generation while it is being built. The
    # authoritative plan and its token are both evaluated under these locks.
    project.ensure_runtime()
    with (
        hooks.append_lock(project.runtime / ".draft.lock"),
        hooks.append_lock(project.memory / ".append.lock"),
        hooks.append_lock(project.runtime / ".index.lock"),
    ):
        _check_dirs(project, hooks)
        return _process(project, hooks, gov, tid, reason, include_summary, confirm_token, today)


def _process(project, hooks, gov, tid, reason, include_summary, confirm_token, today):
    pending = _load_pending(project, hooks, tid, include_summary)
    if pending:
        plan = pending["plan"]
        title, source = "恢复未完成的清除", JOURNAL
    else:
        plan, target = _plan(project, hooks, gov, tid, include_summary, today)
        title = target["display_title"] or "(无标题)"
        source = f"{target['rel_path']}:L{target['start_line']}-L{target['end_line']}"
    token = _token(plan)
    tracked = plan["tracked"]
    warning = ("以下文件受 Git 跟踪：" + "、".join(tracked) + "。" if tracked else "")
    payload = {
        "schema_version": 1, "mode": "preview", "action": "purge", "reason": reason,
        "include_summary": include_summary, "target": {"task_id": tid, "title": title, "source": source},
        "confirm_token": token, "resuming": bool(pending),
        "impact": {k: [{f: v for f, v in e.items() if not f.startswith("_")} for e in entries]
                   for k, entries in plan["impact"].items()},
        "review_drafts": plan["review"],
        "git_tracked_files": tracked,
        "git_boundary_warning": warning + "仅清除列明的本地内容，无法清除 Git 暂存区、历史提交、远程仓库和外部备份。请核对手动提炼的摘要及未匹配的草稿。",
        "recovery_protocol": "中断时请保留 purge-journal.json，排除故障后用同一任务、选项与原确认口令重试。",
    }
    if confirm_token is None:
        return payload
    if confirm_token.strip() != token:
        raise ValueError("永久清除确认口令不匹配或文件已变化，请重新预览。")
    record = pending
    if not record:
        record = {"phase": "rewriting", "target_id": tid, "plan": plan, "token": token}
        _save(project, hooks, record)
    payload["applied_summary"] = _execute(project, hooks, record, today, resuming=bool(pending))
    payload["mode"] = "applied"
    return payload
