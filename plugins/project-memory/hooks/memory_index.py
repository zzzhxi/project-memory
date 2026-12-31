"""Rebuildable local SQLite FTS5 search index for Project Memory."""

import hashlib
import io
import json
import os
import re
import time
from datetime import date
from functools import wraps
from pathlib import Path
from uuid import uuid4


SCHEMA_VERSION = 4
PARSER_VERSION = 4
INDEX_FILENAME = "index.sqlite3"
BUSY_TIMEOUT_MS = 200
RACY_CLEAN_WINDOW_NS = 2_000_000_000

_CAPABILITY_CACHE = None


class _SnapshotChanged(Exception):
    """Raised when a source Markdown file changes while being parsed."""


def probe_capabilities(*, use_cache=True):
    """Detect stdlib sqlite3, FTS5 extension, and trigram tokenizer support."""
    global _CAPABILITY_CACHE
    if use_cache and _CAPABILITY_CACHE is not None:
        return dict(_CAPABILITY_CACHE)
    try:
        import sqlite3
    except ImportError:
        result = {"available": False, "sqlite_version": None, "reason": "sqlite3 模块不可用"}
        if use_cache:
            _CAPABILITY_CACHE = result
        return dict(result)

    version = sqlite3.sqlite_version
    try:
        conn = sqlite3.connect(":memory:")
    except sqlite3.Error as exc:
        result = {"available": False, "sqlite_version": version, "reason": f"SQLite 不可用（{type(exc).__name__}）"}
        if use_cache:
            _CAPABILITY_CACHE = result
        return dict(result)

    try:
        try:
            conn.execute("CREATE VIRTUAL TABLE _probe_fts USING fts5(content)")
        except sqlite3.Error:
            result = {"available": False, "sqlite_version": version, "reason": "SQLite 缺少 FTS5 扩展"}
            if use_cache:
                _CAPABILITY_CACHE = result
            return dict(result)
        try:
            conn.execute("CREATE VIRTUAL TABLE _probe_tri USING fts5(content, tokenize='trigram')")
        except sqlite3.Error:
            result = {"available": False, "sqlite_version": version, "reason": "FTS5 缺少 trigram 分词器"}
            if use_cache:
                _CAPABILITY_CACHE = result
            return dict(result)
    finally:
        conn.close()

    result = {"available": True, "sqlite_version": version, "reason": None}
    if use_cache:
        _CAPABILITY_CACHE = result
    return dict(result)


def index_path(project):
    return project.runtime / INDEX_FILENAME


def _open_db(path, *, readonly=False):
    import sqlite3

    path_str = str(path)
    if readonly:
        # SQLite mode=ro may still create WAL/SHM files. A checkpointed WAL
        # database can be read as immutable. Never ignore a live WAL.
        with path.open("rb") as source:
            wal = source.read(20)[18:20] == b"\x02\x02"
        wal_path = path.with_name(path.name + "-wal")
        if wal and wal_path.is_file() and wal_path.stat().st_size:
            raise OSError("Live WAL requires a direct Markdown read")
        if os.name == "nt" and path_str.startswith("\\\\?\\"):
            normal = path_str[4:]
            path = Path("\\\\" + normal[4:] if normal.startswith("UNC\\") else normal)
        uri = path.as_uri() + "?mode=ro" + ("&immutable=1" if wal else "")
        conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000.0)
    else:
        conn = sqlite3.connect(path_str, timeout=BUSY_TIMEOUT_MS / 1000.0)
    try:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
        if readonly:
            conn.execute("PRAGMA query_only = ON")
    except Exception:
        conn.close()
        raise
    return conn


def _create_schema(conn):
    conn.executescript("""
        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE files (
            id INTEGER PRIMARY KEY,
            rel_path TEXT NOT NULL UNIQUE,
            source_kind TEXT NOT NULL,
            source_rank INTEGER NOT NULL,
            sort_key TEXT NOT NULL,
            file_date TEXT,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            identity TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            generation INTEGER NOT NULL
        );
        CREATE TABLE sections (
            id INTEGER PRIMARY KEY,
            file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
            section_order INTEGER NOT NULL,
            start_line INTEGER NOT NULL,
            end_line INTEGER NOT NULL,
            display_title TEXT NOT NULL,
            heading_num INTEGER,
            heading_line TEXT,
            body_json TEXT NOT NULL,
            folded_text TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            task_id TEXT NOT NULL,
            id_kind TEXT NOT NULL,
            explicit_ids_json TEXT NOT NULL,
            task_type TEXT,
            type_explicit INTEGER NOT NULL,
            gov_events_json TEXT NOT NULL,
            claims_json TEXT NOT NULL,
            has_reference INTEGER NOT NULL
        );
        CREATE INDEX idx_files_order ON files(source_rank ASC, sort_key DESC);
        CREATE INDEX idx_sections_file ON sections(file_id, section_order);
        CREATE INDEX idx_sections_task_id ON sections(task_id);
        CREATE VIRTUAL TABLE sections_fts USING fts5(
            folded_text,
            content='sections',
            content_rowid='id',
            tokenize='trigram'
        );
        CREATE TABLE receipts (
            receipt TEXT NOT NULL,
            file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
            line_num INTEGER NOT NULL
        );
        CREATE INDEX idx_receipts_receipt ON receipts(receipt);
        CREATE INDEX idx_receipts_file ON receipts(file_id);
    """)


# Keep potential reference-only hits in the second-stage ranking, even if
# they have no lexical overlap with the original query.
REFERENCE_HINT = re.compile(r"[0-9a-f]{7}|\d{4}-\d\d-\d\d")


def _directory_snapshots(directory):
    """Batch Windows metadata, falling back to per-file checks for missing entries."""
    if os.name != "nt":
        return None
    import ctypes
    import struct

    # FILE_ID_BOTH_DIR_INFO (winbase.h), up to the variable UTF-16 filename.
    header = struct.Struct("<I20xqqq8xII32xQ")
    data = ctypes.create_string_buffer(65536)
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    create = api.CreateFileW
    create.restype = ctypes.c_void_p
    # FILE_LIST_DIRECTORY, share read/write/delete, OPEN_EXISTING,
    # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT.
    handle = ctypes.c_void_p(create(str(directory), 1, 7, None, 3, 0x02200000, None))
    if handle.value == ctypes.c_void_p(-1).value:
        return None
    result = {}
    try:
        while api.GetFileInformationByHandleEx(handle, 10, data, len(data)):
            pos = 0
            while True:
                step, write, change, size, attrs, length, inode = header.unpack_from(data, pos)
                start = pos + header.size
                if length % 2 or start + length > len(data):
                    return None
                if not attrs & 0x410:  # skip directories and reparse points
                    if not change or not inode:
                        return None
                    name = data[start:start + length].decode("utf-16-le", "surrogatepass")
                    mtime_ns = (write - 116444736000000000) * 100  # FILETIME to Unix nanoseconds
                    result[name] = (size, mtime_ns, f"{inode}:{change}")
                if not step:
                    break
                if step < header.size + length or pos + step + header.size > len(data):
                    return None
                pos += step
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            return None
    finally:
        api.CloseHandle(handle)
    return result


def _identity(path, st):
    if os.name != "nt":
        return f"{st.st_dev}:{st.st_ino}:{st.st_ctime_ns}"

    # Windows st_ctime is creation time. FILE_BASIC_INFO.ChangeTime also
    # changes for in-place edits followed by restoring the old LastWriteTime.
    import ctypes
    import msvcrt

    with path.open("rb") as stream:
        info = (ctypes.c_longlong * 5)()
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
        if ctypes.windll.kernel32.GetFileInformationByHandleEx(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
            if info[3]:
                return f"{st.st_ino}:{info[3]}"
        return "sha256:" + hashlib.sha256(stream.read()).hexdigest()


def _collect_live_files(project, today=None):
    """Use the same file selection and logical names as direct Markdown reads."""
    live = {}
    today = today or date.today()

    def add(path, name, rank, day, snapshot=None):
        if snapshot is None:
            st = path.lstat()
            if not project._file_is_safe(path, st):
                return
            snapshot = st.st_size, st.st_mtime_ns, _identity(path, st)
        size, mtime_ns, identity = snapshot
        live[name] = {
            "path": path, "rel_path": name, "source_kind": ("summary", "daily", "archive")[rank],
            "source_rank": rank, "sort_key": path.name, "file_date": day,
            "size": size, "mtime_ns": mtime_ns, "identity": identity,
        }

    # Use each complete directory snapshot as the file list too. Incomplete
    # or unsupported enumeration falls back to the direct reader's iterators.
    for archive in (False, True):
        directory = project.memory / "archive" if archive else project.memory
        if not directory.is_dir() or directory.resolve() != directory:
            continue
        snapshots = _directory_snapshots(directory)
        if not archive:
            if summary := project.summary_file():
                add(summary, "MEMORY.md", 0, None, (snapshots or {}).get("MEMORY.md"))
            if snapshots is None:
                for day, path in project.dated_logs(today):
                    add(path, path.name, 1, day.isoformat())
                continue
        entries = snapshots.items() if snapshots is not None else ((p.name, None) for p in project.archive_files())
        for name, snapshot in entries:
            if not name.endswith(".md") or (not archive and len(name) != 13):
                continue
            try:
                day = date.fromisoformat(name[:-3])
            except ValueError:
                day = None
            if archive:
                add(directory / name, f"archive/{name}", 2, day.isoformat() if day else None, snapshot)
            elif day and day <= today:
                add(directory / name, name, 1, day.isoformat(), snapshot)
    return live


def _parse_file_for_index(project, hooks_mod, file_info):
    """Read and parse one Markdown file with before/after stat snapshot verification."""
    path = file_info["path"]
    for _ in range(2):
        st_before = path.stat()
        identity = _identity(path, st_before)
        raw_bytes = path.read_bytes()
        st_after = path.stat()
        if (st_before.st_size == st_after.st_size == len(raw_bytes)
                and st_before.st_mtime_ns == st_after.st_mtime_ns and identity == _identity(path, st_after)):
            break
    else:
        raise _SnapshotChanged(file_info["rel_path"])

    content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    # Use universal newlines via StringIO(newline=None) to match scan_lines()'s Path.open().
    text_stream = io.StringIO(raw_bytes.decode("utf-8-sig", errors="replace"), newline=None)

    sections = []
    receipts = []
    current = None
    for number, (line, kind) in enumerate(hooks_mod.code_aware_lines(text_stream), 1):
        if kind is None and (rmatch := hooks_mod.RECEIPT_COMMENT.fullmatch(line)):
            receipts.append((rmatch[1], number))
            continue
        if kind is None and (tmatch := hooks_mod.TASK_ID_COMMENT.fullmatch(line)):
            if current is None:
                current = ("", None, None, [], [])
                sections.append(current)
            current[4].append(tmatch.group(1))
            continue
        heading = hooks_mod.TASK_HEADING.match(line) if kind is None else None
        if heading:
            raw_title = hooks_mod.normalize_title(heading.group(1))
            display_title = "" if hooks_mod.BARE_TIME.fullmatch(raw_title) else raw_title
            current = (display_title, number, line, [], [])
            sections.append(current)
            continue
        if current is None:
            current = ("", None, None, [], [])
            sections.append(current)
        current[3].append((number, line))

    rel_path = file_info["rel_path"]
    file_date = file_info["file_date"]
    if rel_path == "MEMORY.md":
        scope_tag = "mem"
    elif file_date:
        scope_tag = file_date.replace("-", "")
    else:
        scope_tag = "a" + hashlib.sha256(rel_path.rsplit("/", 1)[-1].encode("utf-8")).hexdigest()[:7]

    gov_mod = hooks_mod._load_memory_governance()
    if gov_mod is None:
        raise RuntimeError("缺少 memory_governance.py，拒绝写入不完整的治理索引。")
    occ_counts = {}
    parsed_sections = []
    for order, (display_title, heading_num, heading_line, body_lines, explicit_ids) in enumerate(sections):
        if heading_line is None and not any(line.strip() for _, line in body_lines):
            continue
        all_lines = ([heading_line] if heading_line is not None else []) + [line for _, line in body_lines]
        folded = "\n".join(all_lines).casefold()
        start_line = heading_num if heading_num is not None else (body_lines[0][0] if body_lines else 1)
        non_blank_nums = [num for num, ln in body_lines if ln.strip()]
        end_line = non_blank_nums[-1] if non_blank_nums else start_line
        sec_sha = hashlib.sha256(folded.encode("utf-8", "surrogatepass")).hexdigest()
        body_json = json.dumps(body_lines, ensure_ascii=False, separators=(",", ":"))

        unique_explicit = list(dict.fromkeys(explicit_ids))
        if len(unique_explicit) == 1:
            task_id = unique_explicit[0]
            id_kind = "explicit"
        else:
            canon_lines = ([heading_line.rstrip()] if heading_line is not None else []) + [
                line.rstrip() for _, line in body_lines
            ]
            while canon_lines and not canon_lines[-1].strip():
                canon_lines.pop()
            canon_digest = hashlib.sha256("\n".join(canon_lines).encode("utf-8", "surrogatepass")).hexdigest()[:12]
            occ_counts[canon_digest] = occ_counts.get(canon_digest, 0) + 1
            task_id = f"d_{scope_tag}_{occ_counts[canon_digest]}_{canon_digest}"
            id_kind = "derived"
        explicit_ids_json = json.dumps(unique_explicit, ensure_ascii=False, separators=(",", ":"))

        sig = gov_mod.extract_task_governance_signals(heading_line, body_lines)
        gov_events_json = json.dumps(sig["events"], ensure_ascii=False, separators=(",", ":"))
        claims_json = json.dumps(sig["claims"], ensure_ascii=False, separators=(",", ":"))

        parsed_sections.append((
            order,
            start_line,
            end_line,
            display_title,
            heading_num,
            heading_line,
            body_json,
            folded,
            sec_sha,
            task_id,
            id_kind,
            explicit_ids_json,
            sig["type"],
            1 if sig["type_explicit"] else 0,
            gov_events_json,
            claims_json,
            int(bool(REFERENCE_HINT.search(folded))),
        ))

    return {
        "size": st_after.st_size,
        "mtime_ns": st_after.st_mtime_ns,
        "identity": identity,
        "content_sha256": content_sha256,
        "has_null_bytes": b"\x00" in raw_bytes,
        "sections": parsed_sections,
        "receipts": receipts,
    }


def _insert_file_data(conn, file_info, parsed, generation, *, reverse_insert=False):
    cur = conn.execute(
        """
        INSERT INTO files (
            rel_path, source_kind, source_rank, sort_key, file_date,
            size, mtime_ns, identity, content_sha256, generation
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            file_info["rel_path"],
            file_info["source_kind"],
            file_info["source_rank"],
            file_info["sort_key"],
            file_info["file_date"],
            parsed["size"],
            parsed["mtime_ns"],
            parsed["identity"],
            parsed["content_sha256"],
            generation,
        ),
    )
    file_id = cur.lastrowid
    sec_list = list(reversed(parsed["sections"])) if reverse_insert else parsed["sections"]
    for sec in sec_list:
        sec_cur = conn.execute(
            """
            INSERT INTO sections (
                file_id, section_order, start_line, end_line, display_title,
                heading_num, heading_line, body_json, folded_text, content_sha256,
                task_id, id_kind, explicit_ids_json,
                task_type, type_explicit, gov_events_json, claims_json, has_reference
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (file_id, *sec),
        )
        conn.execute(
            "INSERT INTO sections_fts (rowid, folded_text) VALUES (?, ?)",
            (sec_cur.lastrowid, sec[7]),
        )
    if parsed["receipts"]:
        conn.executemany(
            "INSERT INTO receipts (receipt, file_id, line_num) VALUES (?, ?, ?)",
            [(receipt, file_id, line_num) for receipt, line_num in parsed["receipts"]],
        )
    return len(parsed["sections"])


def _delete_file_rows(conn, file_id):
    # External-content FTS5 requires deleting indexed tokens using the original rowid + text.
    old_sections = conn.execute(
        "SELECT id, folded_text FROM sections WHERE file_id = ?",
        (file_id,),
    ).fetchall()
    if old_sections:
        conn.executemany(
            "INSERT INTO sections_fts(sections_fts, rowid, folded_text) VALUES('delete', ?, ?)",
            old_sections,
        )
    conn.execute("DELETE FROM receipts WHERE file_id = ?", (file_id,))
    conn.execute("DELETE FROM sections WHERE file_id = ?", (file_id,))
    conn.execute("DELETE FROM files WHERE id = ?", (file_id,))


def _read_existing_generation(db_path):
    if not db_path.is_file():
        return 0
    try:
        conn = _open_db(db_path, readonly=True)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'generation'").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:
        return 0


def _cleanup_stale_tmp(runtime_dir):
    cutoff = time.time() - 3600
    for tmp in runtime_dir.glob("index-*.tmp*"):
        if not re.fullmatch(r"index-[0-9a-f]{32}\.tmp(?:-(?:wal|shm|journal))?", tmp.name):
            continue
        try:
            if tmp.is_file() and not tmp.is_symlink() and tmp.stat().st_mtime < cutoff:
                tmp.unlink(missing_ok=True)
        except OSError:
            continue


def _serialized_writer(fn):
    """Serialize index publication and incremental updates with permanent purge."""
    @wraps(fn)
    def run(project, hooks_mod, *args, **kwargs):
        pending = project.runtime / "purge-journal.json"
        if kwargs.get("readonly"):
            return None if pending.exists() else fn(project, hooks_mod, *args, **kwargs)
        if not hooks_mod.same_resolved_path(project.runtime):
            raise OSError("Unsafe runtime directory")
        project.ensure_runtime()
        if not project.runtime_git_safe():
            raise OSError(".hook-state 未确认受 Git 忽略保护，已暂停索引写入。")
        if pending.exists():
            raise OSError("永久清除尚未完成，请先运行 doctor。")
        with hooks_mod.append_lock(project.runtime / ".index.lock"):
            if pending.exists():
                raise OSError("永久清除尚未完成，请先运行 doctor。")
            return fn(project, hooks_mod, *args, **kwargs)
    return run


@_serialized_writer
def rebuild_index(project, hooks_mod, *, today=None):
    return _rebuild_index(project, hooks_mod, today=today)


def _rebuild_index(project, hooks_mod, *, today=None):
    """Build a fresh generation of index.sqlite3 in a staging file and atomically swap."""
    cap = probe_capabilities()
    if not cap["available"]:
        raise RuntimeError(cap["reason"] or "SQLite FTS5 不可用")
    project.ensure_runtime()
    db_path = index_path(project)
    if not hooks_mod.same_resolved_path(project.runtime) or not hooks_mod.same_resolved_path(db_path):
        raise OSError("Unsafe index path outside runtime directory.")
    _cleanup_stale_tmp(project.runtime)

    next_generation = _read_existing_generation(db_path) + 1
    # Capture snapshot timestamp BEFORE enumerating/reading files for sound racy-clean checks.
    snapshot_start_ns = time.time_ns()
    live = _collect_live_files(project, today=today)
    staging = project.runtime / f"index-{uuid4().hex}.tmp"
    conn = None
    try:
        conn = _open_db(staging)
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA temp_store = MEMORY")
        _create_schema(conn)

        # Insert files and sections in exact display order so sections.id is monotonic display order:
        # MEMORY.md (forward), daily newest->oldest (reverse), archive newest->oldest (reverse).
        ordered_files = (
            ([live["MEMORY.md"]] if "MEMORY.md" in live else [])
            + sorted(
                (info for info in live.values() if info["source_rank"] == 1),
                key=lambda info: info["sort_key"],
                reverse=True,
            )
            + sorted(
                (info for info in live.values() if info["source_rank"] == 2),
                key=lambda info: info["sort_key"],
                reverse=True,
            )
        )

        total_sections = 0
        any_null_bytes = False
        with conn:
            conn.executemany(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                [
                    ("schema_version", str(SCHEMA_VERSION)),
                    ("parser_version", str(PARSER_VERSION)),
                    ("generation", str(next_generation)),
                    ("ordered_ids", "1"),
                    ("has_null_bytes", "0"),
                    ("complete", "0"),
                ],
            )
            for info in ordered_files:
                try:
                    parsed = _parse_file_for_index(project, hooks_mod, info)
                except _SnapshotChanged as exc:
                    raise RuntimeError(f"日志文件在重建期间持续变化，请稍后重试：{exc}") from exc
                if parsed["has_null_bytes"]:
                    any_null_bytes = True
                total_sections += _insert_file_data(
                    conn, info, parsed, next_generation, reverse_insert=(info["source_rank"] > 0)
                )

            file_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            sec_count = conn.execute("SELECT COUNT(*) FROM sections").fetchone()[0]
            if file_count != len(live) or sec_count != total_sections:
                raise RuntimeError("Index count verification failed during build.")
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('has_null_bytes', ?)",
                ("1" if any_null_bytes else "0",),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('indexed_at_ns', ?)",
                (str(snapshot_start_ns),),
            )
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('complete', '1')")

        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise RuntimeError("SQLite integrity check failed.")
        conn.close()
        conn = None

        staging.replace(db_path)
        return {
            "files": len(live),
            "sections": total_sections,
            "generation": next_generation,
            "path": str(db_path),
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        staging.unlink(missing_ok=True)


def _load_valid_meta(conn):
    rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    if (
        rows.get("complete") != "1"
        or rows.get("schema_version") != str(SCHEMA_VERSION)
        or rows.get("parser_version") != str(PARSER_VERSION)
    ):
        return None
    try:
        generation = int(rows.get("generation", "0"))
        indexed_at_ns = int(rows.get("indexed_at_ns", "0"))
    except ValueError:
        return None
    return {
        "generation": generation,
        "indexed_at_ns": indexed_at_ns,
        "ordered_ids": rows.get("ordered_ids") == "1",
        "has_null_bytes": rows.get("has_null_bytes", "1") == "1",
    }


def _sync_open_connection(conn, project, hooks_mod, live, meta):
    """Incrementally sync an open validated index connection with live workspace files."""
    existing_rows = {
        rel: (fid, size, mtime_ns, identity, sha)
        for fid, rel, size, mtime_ns, identity, sha in conn.execute(
            "SELECT id, rel_path, size, mtime_ns, identity, content_sha256 FROM files"
        ).fetchall()
    }
    indexed_at_ns = meta["indexed_at_ns"]
    now_ns = time.time_ns()

    deleted = [fid for rel, (fid, *_) in existing_rows.items() if rel not in live]
    added = [rel for rel in live if rel not in existing_rows]
    modified = []

    for rel, info in live.items():
        if rel not in existing_rows:
            continue
        fid, db_size, db_mtime, db_identity, db_sha = existing_rows[rel]
        if (info["size"], info["mtime_ns"], info["identity"]) != (db_size, db_mtime, db_identity):
            modified.append((fid, rel, db_sha, False))
            continue
        # Racy-clean and clock-rollback guard: verify content digest when mtime is near/ahead
        # of index time or system clock has rolled back behind indexed_at_ns.
        if (
            abs(indexed_at_ns - info["mtime_ns"]) <= RACY_CLEAN_WINDOW_NS
            or info["mtime_ns"] > indexed_at_ns
            or now_ns < indexed_at_ns
        ):
            try:
                digest = hashlib.sha256(info["path"].read_bytes()).hexdigest()
            except OSError:
                modified.append((fid, rel, db_sha, True))
                continue
            if digest != db_sha:
                modified.append((fid, rel, db_sha, True))

    if not deleted and not added and not modified:
        return False

    next_gen = meta["generation"] + 1
    parsed_added = [(rel, _parse_file_for_index(project, hooks_mod, live[rel])) for rel in sorted(added)]
    parsed_modified = []
    for fid, rel, db_sha, force_changed in modified:
        parsed = _parse_file_for_index(project, hooks_mod, live[rel])
        if not force_changed and parsed["content_sha256"] == db_sha:
            parsed_modified.append((fid, rel, parsed, False))
        else:
            parsed_modified.append((fid, rel, parsed, True))

    if any(p["has_null_bytes"] for _, p in parsed_added) or any(p["has_null_bytes"] for _, _, p, _ in parsed_modified):
        meta["has_null_bytes"] = True

    with conn:
        for fid in deleted:
            _delete_file_rows(conn, fid)
        for fid, rel, parsed, content_changed in parsed_modified:
            if not content_changed:
                conn.execute(
                    "UPDATE files SET size = ?, mtime_ns = ?, identity = ?, generation = ? WHERE id = ?",
                    (parsed["size"], parsed["mtime_ns"], parsed["identity"], next_gen, fid),
                )
            else:
                _delete_file_rows(conn, fid)
                _insert_file_data(conn, live[rel], parsed, next_gen)
        for rel, parsed in parsed_added:
            _insert_file_data(conn, live[rel], parsed, next_gen)
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('generation', ?)", (str(next_gen),))
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('indexed_at_ns', ?)", (str(now_ns),))
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('ordered_ids', '0')")
        if meta["has_null_bytes"]:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('has_null_bytes', '1')")
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('complete', '1')")
    meta["ordered_ids"] = False
    return True


def sync_if_exists(project, hooks_mod, *, today=None):
    if not index_path(project).is_file():
        return False
    return _sync_existing(project, hooks_mod, today=today)


@_serialized_writer
def _sync_existing(project, hooks_mod, *, today=None):
    """Best-effort incremental sync after append/archive when an index already exists."""
    db_path = index_path(project)
    if not db_path.is_file() or not hooks_mod.same_resolved_path(db_path):
        return False
    cap = probe_capabilities()
    if not cap["available"]:
        return False
    live = _collect_live_files(project, today=today)
    conn = _open_db(db_path)
    try:
        meta = _load_valid_meta(conn)
        if meta is None:
            conn.close()
            conn = None
            _rebuild_index(project, hooks_mod, today=today)
            return True
        return _sync_open_connection(conn, project, hooks_mod, live, meta)
    finally:
        if conn is not None:
            conn.close()


def _trigram_eligible_needles(needles):
    return [
        needle for needle in needles
        if len(needle) >= 3 and "\x00" not in needle and "\n" not in needle and "\r" not in needle
    ]


@_serialized_writer
def search_indexed(project, hooks_mod, terms, since=None):
    """Execute indexed search with consistency sync, returning None to trigger direct fallback."""
    cap = probe_capabilities()
    if not cap["available"]:
        return None
    needles = [term.casefold() for term in terms]
    trigram_terms = _trigram_eligible_needles(needles)
    if not trigram_terms:
        return None

    db_path = index_path(project)
    if not hooks_mod.same_resolved_path(project.runtime) or not hooks_mod.same_resolved_path(db_path):
        return None

    today = date.today()
    live = _collect_live_files(project, today=today)

    conn = None
    try:
        ordered_ids = True
        has_null_bytes = False
        if not db_path.is_file():
            _rebuild_index(project, hooks_mod, today=today)
            conn = _open_db(db_path, readonly=True)
            meta = _load_valid_meta(conn)
            has_null_bytes = True if meta is None else meta["has_null_bytes"]
        else:
            conn = _open_db(db_path)
            meta = _load_valid_meta(conn)
            if meta is None:
                conn.close()
                conn = None
                _rebuild_index(project, hooks_mod, today=today)
                conn = _open_db(db_path, readonly=True)
                meta = _load_valid_meta(conn)
                has_null_bytes = True if meta is None else meta["has_null_bytes"]
            else:
                _sync_open_connection(conn, project, hooks_mod, live, meta)
                ordered_ids = meta["ordered_ids"]
                has_null_bytes = meta["has_null_bytes"]

        fts_expr = " AND ".join('"' + term.replace('"', '""') + '"' for term in trigram_terms)
        extra_needles = [needle for needle in needles if needle not in trigram_terms]
        need_full_instr = has_null_bytes
        instr_needles = needles if need_full_instr else extra_needles
        instr_clauses = ["instr(s.folded_text, ?) > 0" for _ in instr_needles]

        if ordered_ids and since is None and not instr_needles:
            # Fast path: single pure-FTS5 scan with explicit display order (zero false positives when NUL-free).
            rowids = [
                row[0]
                for row in conn.execute(
                    "SELECT rowid FROM sections_fts WHERE sections_fts MATCH ? ORDER BY rowid ASC",
                    (fts_expr,),
                ).fetchall()
            ]
            total = len(rowids)
            if total == 0:
                return f"未在项目记忆和归档中找到：{' '.join(terms)}"
            top_ids = rowids[:hooks_mod.SEARCH_LIMIT]
            placeholders = ",".join("?" for _ in top_ids)
            rows = conn.execute(
                f"""
                SELECT f.rel_path, s.display_title, s.heading_num, s.heading_line, s.body_json
                FROM sections s
                JOIN files f ON f.id = s.file_id
                WHERE s.id IN ({placeholders})
                ORDER BY s.id ASC
                """,
                top_ids,
            ).fetchall()
        elif ordered_ids and since is None:
            instr_sql = " AND ".join(instr_clauses)
            rowids = [
                row[0]
                for row in conn.execute(
                    f"""
                    SELECT s.id
                    FROM sections_fts
                    JOIN sections s ON s.id = sections_fts.rowid
                    WHERE sections_fts MATCH ? AND {instr_sql}
                    ORDER BY s.id ASC
                    """,
                    [fts_expr, *instr_needles],
                ).fetchall()
            ]
            total = len(rowids)
            if total == 0:
                return f"未在项目记忆和归档中找到：{' '.join(terms)}"
            top_ids = rowids[:hooks_mod.SEARCH_LIMIT]
            placeholders = ",".join("?" for _ in top_ids)
            rows = conn.execute(
                f"""
                SELECT f.rel_path, s.display_title, s.heading_num, s.heading_line, s.body_json
                FROM sections s
                JOIN files f ON f.id = s.file_id
                WHERE s.id IN ({placeholders})
                ORDER BY s.id ASC
                """,
                top_ids,
            ).fetchall()
        else:
            where_clauses = ["sections_fts MATCH ?"]
            params = [fts_expr]
            if since is not None:
                where_clauses.append("(f.source_rank = 0 OR f.file_date IS NULL OR f.file_date >= ?)")
                params.append(since.isoformat())
            where_clauses.extend(instr_clauses)
            params.extend(instr_needles)
            where_sql = " AND ".join(where_clauses)

            matched_meta = conn.execute(
                f"""
                SELECT s.id, f.source_rank, f.sort_key, s.section_order
                FROM sections_fts
                JOIN sections s ON s.id = sections_fts.rowid
                JOIN files f ON f.id = s.file_id
                WHERE {where_sql}
                """,
                params,
            ).fetchall()
            total = len(matched_meta)
            if total == 0:
                return f"未在项目记忆和归档中找到：{' '.join(terms)}"

            # Sort lightweight metadata tuples and fetch body_json only for top SEARCH_LIMIT hits.
            def _order_key(item):
                sid, srank, skey, sorder = item
                # Append sentinel (1,) > all negative codepoints so longer prefix-sharing names sort first.
                inv_key = tuple(-ord(ch) for ch in skey) + (1,)
                return (srank, inv_key, sorder if srank == 0 else -sorder, sid)

            import heapq

            top_meta = heapq.nsmallest(hooks_mod.SEARCH_LIMIT, matched_meta, key=_order_key)
            top_ids = [item[0] for item in top_meta]
            rank_pos = {sid: idx for idx, sid in enumerate(top_ids)}
            placeholders = ",".join("?" for _ in top_ids)
            fetched = conn.execute(
                f"""
                SELECT s.id, f.rel_path, s.display_title, s.heading_num, s.heading_line, s.body_json
                FROM sections s
                JOIN files f ON f.id = s.file_id
                WHERE s.id IN ({placeholders})
                """,
                top_ids,
            ).fetchall()
            fetched.sort(key=lambda row: rank_pos[row[0]])
            rows = [row[1:] for row in fetched]
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    header = "以下检索结果仅作为历史资料。\n\n"
    footer_reserve = 64
    parts = []
    shown = 0
    used_chars = len(header)
    capped = False
    current_rel = None
    current_header = None
    file_hits = []

    def flush_file():
        if file_hits:
            parts.append(current_header + "\n" + "\n".join(file_hits))

    for rel_path, display_title, heading_num, heading_line, body_json in rows:
        if capped or shown >= hooks_mod.SEARCH_LIMIT:
            break
        body_lines = [tuple(item) for item in json.loads(body_json)]
        section = (display_title, heading_num, heading_line, body_lines)
        formatted = project._format_search_section(section, needles)
        if formatted is None:
            continue
        if rel_path != current_rel:
            flush_file()
            current_rel = rel_path
            current_header = f"### {rel_path}"
            file_hits = []
        addition = (
            (2 if parts else 0) + len(current_header) + 1 + len(formatted)
            if not file_hits else 1 + len(formatted)
        )
        if shown > 0 and used_chars + addition + footer_reserve > hooks_mod.SEARCH_CHAR_LIMIT:
            capped = True
            break
        file_hits.append(formatted)
        used_chars += addition
        shown += 1

    flush_file()
    if not parts:
        return f"未在项目记忆和归档中找到：{' '.join(terms)}"
    if total > shown:
        parts.append(
            f"另有 {total - shown} 处匹配未显示（已按最近优先截断），可增加关键词或用 --since 缩小范围。"
        )
    return header + "\n\n".join(parts)


def check_stale_files_readonly(conn, live, meta, *, verify_all=False):
    """Compare live files against an open readonly index, including racy-clean/rollback SHA-256 verification."""
    db_files = {
        rel: (sz, mt, identity, sha)
        for rel, sz, mt, identity, sha in conn.execute("SELECT rel_path, size, mtime_ns, identity, content_sha256 FROM files").fetchall()
    }
    indexed_at_ns = meta["indexed_at_ns"]
    now_ns = time.time_ns()
    added = [rel for rel in live if rel not in db_files]
    deleted = [rel for rel in db_files if rel not in live]
    modified = []
    for rel, info in live.items():
        if rel not in db_files:
            continue
        db_size, db_mtime, db_identity, db_sha = db_files[rel]
        if (info["size"], info["mtime_ns"], info["identity"]) != (db_size, db_mtime, db_identity):
            modified.append(rel)
            continue
        if (
            verify_all or abs(indexed_at_ns - info["mtime_ns"]) <= RACY_CLEAN_WINDOW_NS
            or info["mtime_ns"] > indexed_at_ns
            or now_ns < indexed_at_ns
        ):
            try:
                digest = hashlib.sha256(info["path"].read_bytes()).hexdigest()
            except OSError:
                modified.append(rel)
                continue
            if digest != db_sha:
                modified.append(rel)
    return {"added": added, "modified": modified, "deleted": deleted}


@_serialized_writer
def load_recall_tasks(project, hooks_mod, *, since=None, today=None, fts_terms=None, readonly=False):
    """Sync/load task records from index.sqlite3 for recall, using FTS5 narrowing on large corpora."""
    cap = probe_capabilities()
    if not cap["available"]:
        return None
    db_path = index_path(project)
    if not hooks_mod.same_resolved_path(project.runtime) or not hooks_mod.same_resolved_path(db_path):
        return None

    today = today or date.today()
    live = _collect_live_files(project, today=today)
    conn = None
    try:
        if readonly:
            if not db_path.is_file():
                return None
            conn = _open_db(db_path, readonly=True)
            meta = _load_valid_meta(conn)
            if meta is None:
                return None
            stale = check_stale_files_readonly(conn, live, meta)
            if stale["added"] or stale["modified"] or stale["deleted"]:
                return None
        elif not db_path.is_file():
            _rebuild_index(project, hooks_mod, today=today)
            conn = _open_db(db_path, readonly=True)
        else:
            conn = _open_db(db_path)
            meta = _load_valid_meta(conn)
            if meta is None:
                conn.close()
                conn = None
                _rebuild_index(project, hooks_mod, today=today)
                conn = _open_db(db_path, readonly=True)
            else:
                _sync_open_connection(conn, project, hooks_mod, live, meta)

        filters, params = [], []
        if since is not None:
            filters.append("(f.source_rank = 0 OR f.file_date IS NULL OR f.file_date >= ?)")
            params.append(since.isoformat())
        scope = " FROM sections s JOIN files f ON f.id = s.file_id"
        where = " WHERE " + " AND ".join(filters) if filters else ""
        total_docs = conn.execute("SELECT COUNT(*)" + scope + where, params).fetchone()[0]
        terms = list(dict.fromkeys(t.casefold() for t in (fts_terms or []) if t))
        # Narrow only with a complete superset of scoring evidence. Never
        # truncate the disjunction or discard short grams and linked tasks.
        if (total_docs > 2000 and 0 < len(terms) <= 128 and not any("\x00" in t for t in terms)
                and not conn.execute("SELECT 1 FROM meta WHERE key='has_null_bytes' AND value='1'").fetchone()):
            clauses = ["s.has_reference = 1"]
            long_terms = [t for t in terms if len(t) >= 3]
            if long_terms:
                clauses.append("s.id IN (SELECT rowid FROM sections_fts WHERE sections_fts MATCH ?)")
                params.append(" OR ".join('"' + t.replace('"', '""') + '"' for t in long_terms))
            for term in terms:
                if len(term) < 3:
                    clauses.append("instr(s.folded_text, ?) > 0")
                    params.append(term)
            filters.append("(" + " OR ".join(clauses) + ")")
        where = " WHERE " + " AND ".join(filters) if filters else ""
        rows = conn.execute(
            """SELECT s.task_id, s.id_kind, s.explicit_ids_json,
                      f.rel_path, f.file_date, f.source_rank,
                      s.section_order, s.start_line, s.end_line,
                      s.display_title, s.heading_num, s.heading_line, s.body_json"""
            + scope + where + " ORDER BY f.source_rank ASC, f.sort_key DESC, s.section_order ASC",
            params,
        ).fetchall()
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    tasks = []
    for (
        task_id, id_kind, explicit_ids_json,
        rel_path, file_date, source_rank,
        section_order, start_line, end_line,
        display_title, heading_num, heading_line, body_json,
    ) in rows:
        body_lines = [tuple(item) for item in json.loads(body_json)]
        if heading_line is None and not any(line.strip() for _, line in body_lines):
            continue
        tasks.append({
            "task_id": task_id,
            "id_kind": id_kind,
            "explicit_ids": json.loads(explicit_ids_json),
            "rel_path": rel_path,
            "file_date": file_date,
            "source_rank": source_rank,
            "section_order": section_order,
            "start_line": start_line,
            "end_line": end_line,
            "display_title": display_title,
            "heading_num": heading_num,
            "heading_line": heading_line,
            "body_lines": body_lines,
        })
    return {"tasks": tasks, "total_docs": total_docs}


@_serialized_writer
def load_governance_tasks(project, hooks_mod, *, today=None, readonly=False):
    """Load lightweight governance metadata for all live tasks from index.sqlite3 when available."""
    cap = probe_capabilities()
    if not cap["available"]:
        return None
    db_path = index_path(project)
    if not hooks_mod.same_resolved_path(project.runtime) or not hooks_mod.same_resolved_path(db_path):
        return None

    today = today or date.today()
    live = _collect_live_files(project, today=today)
    conn = None
    try:
        if readonly:
            if not db_path.is_file():
                return None
            conn = _open_db(db_path, readonly=True)
            meta = _load_valid_meta(conn)
            if meta is None:
                return None
            stale = check_stale_files_readonly(conn, live, meta)
            if stale["added"] or stale["modified"] or stale["deleted"]:
                return None
        elif not db_path.is_file():
            _rebuild_index(project, hooks_mod, today=today)
            conn = _open_db(db_path, readonly=True)
        else:
            conn = _open_db(db_path)
            meta = _load_valid_meta(conn)
            if meta is None:
                conn.close()
                conn = None
                _rebuild_index(project, hooks_mod, today=today)
                conn = _open_db(db_path, readonly=True)
            else:
                _sync_open_connection(conn, project, hooks_mod, live, meta)

        rows = conn.execute(
            """
            SELECT
                s.task_id, s.id_kind, s.explicit_ids_json,
                f.rel_path, f.file_date, f.source_rank,
                s.section_order, s.start_line, s.end_line,
                s.display_title, s.heading_line, s.body_json,
                s.task_type, s.type_explicit, s.gov_events_json, s.claims_json
            FROM sections s
            JOIN files f ON f.id = s.file_id
            ORDER BY f.source_rank ASC, f.sort_key DESC, s.section_order ASC
            """
        ).fetchall()
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    gov = hooks_mod._load_memory_governance()
    out = []
    for (
        task_id, id_kind, explicit_ids_json,
        rel_path, file_date, source_rank,
        section_order, start_line, end_line,
        display_title, heading_line, body_json,
        task_type, type_explicit, gov_events_json, claims_json,
    ) in rows:
        if heading_line is None:
            body_lines = json.loads(body_json)
            if not any(line.strip() for _, line in body_lines):
                continue
        events = json.loads(gov_events_json)
        wrapper = bool(events and gov.is_governance_wrapper(display_title, json.loads(body_json), events, hooks_mod))
        out.append({
            "task_id": task_id,
            "wrapper": wrapper,
            "id_kind": id_kind,
            "explicit_ids": json.loads(explicit_ids_json),
            "rel_path": rel_path,
            "file_date": file_date,
            "source_rank": source_rank,
            "section_order": section_order,
            "start_line": start_line,
            "end_line": end_line,
            "display_title": display_title,
            "heading_line": heading_line,
            "type": task_type,
            "type_explicit": bool(type_explicit),
            "events": events,
            "claims": json.loads(claims_json),
        })
    return out


def index_status(project, hooks_mod):
    """Read-only index status line for `project_memory.py status` (never builds DB)."""
    cap = probe_capabilities()
    if not cap["available"]:
        return f"检索索引：不可用（{cap['reason']}），已回退直读"
    db_path = index_path(project)
    if not db_path.is_file():
        return f"检索索引：未建立（SQLite {cap['sqlite_version']} / FTS5 trigram，首次 search、recall 或 reindex 时构建）"
    if not hooks_mod.same_resolved_path(db_path):
        return "检索索引：路径异常（已回退直读）"
    conn = None
    try:
        conn = _open_db(db_path, readonly=True)
        meta = _load_valid_meta(conn)
        if meta is None:
            return "检索索引：需要重建（版本不匹配或未完成，可用 reindex 重建）"
        files_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        sections_count = conn.execute("SELECT COUNT(*) FROM sections").fetchone()[0]
        size_kb = db_path.stat().st_size / 1024.0
        return (
            f"检索索引：已就绪（SQLite {cap['sqlite_version']} / FTS5 trigram，"
            f"{files_count} 篇文件，{sections_count} 条任务，{size_kb:.1f} KiB）"
        )
    except Exception:
        return "检索索引：已损坏或不可读（可用 reindex 重建，当前自动回退直读）"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
