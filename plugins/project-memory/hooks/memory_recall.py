"""Task-level recall, persistent task IDs, code-clue extraction, and layered expand (0.9.1)."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import posixpath
import re
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path, PurePosixPath


SCHEMA_VERSION = 1
RECALL_CHAR_LIMIT = 1800
EXPAND_CHAR_LIMIT = 4500

EXPLICIT_TASK_ID_RE = re.compile(r"^t_[0-9a-f]{12}$")
DERIVED_TASK_ID_RE = re.compile(r"^d_(?:mem|\d{8}|a[0-9a-f]{7})_[1-9]\d*_[0-9a-f]{12}$")
VALID_TASK_ID_RE = re.compile(
    r"^(?:t_[0-9a-f]{12}|d_(?:mem|\d{8}|a[0-9a-f]{7})_[1-9]\d*_[0-9a-f]{12})$"
)

# Code-clue patterns
URL_RE = re.compile(r"(?:https?|file|ftp)://[a-zA-Z0-9_./~:?#@!$&'()*+,;=%\[\]-]+", re.IGNORECASE)
BACKTICK_EXTERNAL_RE = re.compile(r"`(?:[A-Za-z]:[/\\]|\\\\|~[/\\]|/|\.{2}[/\\])[^`\r\n]+`")
EXTERNAL_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_./\\-])(?:[A-Za-z]:[/\\]|\\\\|~[/\\]|/|\.{2}[/\\])[A-Za-z0-9_./\\@+\-]+)"
)
TEST_NODE_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])"
    r"((?:[A-Za-z0-9_.@+\-]+[/\\])+(?:test_[A-Za-z0-9_]+|[A-Za-z0-9_]+_(?:test|spec))\.[A-Za-z0-9]+"
    r"(?:::[A-Za-z_][A-Za-z0-9_]*)+)"
)
REL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\:~-])"
    r"(?:\.[/\\])?"
    r"((?:[A-Za-z0-9_.@+\-]+[/\\])+[A-Za-z0-9_.@+\-]+\.[A-Za-z0-9]{1,12})"
    r"(?![A-Za-z0-9_./\\-])"
)
BARE_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\:~-])"
    r"([A-Za-z0-9_][A-Za-z0-9_.\-]*\."
    r"(?:py|js|ts|tsx|jsx|go|rs|java|kt|rb|php|cs|cpp|cc|c|h|hpp|sql|sh|ps1|cmd|json|yaml|yml|toml|md))"
    r"(?![A-Za-z0-9_./\\-])"
)
RENAME_RE = re.compile(
    r"`?((?:[A-Za-z0-9_.@+\-]+[/\\])+[A-Za-z0-9_.@+\-]+\.[A-Za-z0-9]{1,12})`?"
    r"\s*(?:->|→|=>|重命名为|迁移到|改为|renamed?\s+to|moved?\s+to)\s*"
    r"`?((?:[A-Za-z0-9_.@+\-]+[/\\])+[A-Za-z0-9_.@+\-]+\.[A-Za-z0-9]{1,12})`?",
    re.IGNORECASE,
)
BACKTICK_RE = re.compile(r"`([^`\r\n]{2,120})`")
CALL_SYMBOL_RE = re.compile(r"(?<![A-Za-z0-9_./\\-])([A-Za-z_][A-Za-z0-9_]{2,60})\(\)")
CAMEL_OR_SNAKE_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])"
    r"([A-Z][a-z]+[A-Z][A-Za-z0-9]*|[a-z][a-z0-9]*(?:_[a-z0-9]+)+|test_[A-Za-z0-9_]+)"
    r"(?![A-Za-z0-9_./\\-])"
)
COMMIT_CONTEXT_RE = re.compile(
    r"(?:commit|提交|sha|rev|基线|版本|HEAD[=:]?)\s*[`（(\[]?([0-9a-f]{7,40})[`）)\]]?",
    re.IGNORECASE,
)
BACKTICK_COMMIT_RE = re.compile(r"`([0-9a-f]{7,40})`")
TEST_FUNC_RE = re.compile(r"(?<![A-Za-z0-9_])(test_[A-Za-z0-9_]{2,80})(?![A-Za-z0-9_])")
TEST_FILE_NAME_RE = re.compile(r"(?:^|/)(?:test_[^/]+|[^/]+_(?:test|spec)\.[A-Za-z0-9]+)$", re.IGNORECASE)

# Query tokenization & Chinese intent/discourse handling
ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-/]*")
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

INTENT_PHRASES = {
    "continuation": ("继续", "接着", "接续", "下一步", "还没做", "未完成", "尚未完成", "待办", "还剩", "收尾"),
    "cause": ("原因", "为什么", "为何", "根因", "怎么回事", "导致", "排查", "触发", "引起"),
    "decision": ("决策", "选型", "为什么选", "约定", "方案", "权衡", "最终确定", "改用"),
    "conflict": ("冲突", "旧方案", "新方案", "替代", "废止", "改过", "演变", "以哪个为准", "弃用", "旧结论"),
    "error": ("报错", "异常", "错误", "失败", "崩溃", "溢出", "告警", "哪里报", "记录在哪里", "修复了什么"),
    "file": ("哪个文件", "哪些代码文件", "代码文件", "测试文件", "文件里", "路径", "入口", "替换到了哪里", "代码位置"),
}

# Pure discourse/question scaffolding words removed when building CJK topic spans
# (INTENT_PHRASES runs BEFORE this stripping so intent signals are fully preserved.)
CJK_STOP_PHRASES = sorted(
    (
        "为什么", "怎么回事", "是什么", "是不是", "以哪个为准", "哪些代码文件", "代码文件",
        "测试文件", "文件里", "记录在哪里", "在哪里", "在哪个", "哪个文件", "有哪些",
        "修复了什么", "还剩什么", "做什么", "有什么", "替换到了哪里", "到了哪里",
        "验证了哪些用例", "验证通过", "尚未完成", "接着做", "继续做", "继续上次",
        "最终确定的", "最终确定", "技术选型", "架构方案", "架构决策", "决策演变",
        "替代旧方案", "替代方案", "初期方案", "旧方案", "新方案", "旧文件", "线上异常",
        "上次的", "上次", "之前", "当时", "现在", "目前", "已经", "最新的", "最新",
        "请问", "帮我", "看看", "查一下", "一下", "什么", "怎么", "哪里", "哪个",
        "哪些", "如何", "到底", "是否", "没有", "还有", "还剩", "下一步", "继续",
        "接着", "接续", "为什么选", "为何", "原因", "根因", "提到了", "提到",
        "修改过", "涉及", "问题", "记录", "用例", "模块", "系统", "层的", "里的",
        "中的", "选型", "约定", "方案", "决策", "冲突", "演变", "替代", "改过",
        "修复", "收尾", "排查", "报错", "异常", "测试", "配置", "进展", "结论",
    ),
    key=len,
    reverse=True,
)
CJK_STOP_CHARS = set("的了吗呢啊吧呀和与或是在把被对给从到为有不没做用改写看这那它他她")
ENGLISH_STOP_WORDS = frozenset({
    "the", "and", "for", "why", "how", "did", "was", "were", "are", "with", "from",
    "this", "that", "what", "when", "where", "which", "not", "exit", "into", "all",
    "can", "has", "have", "had", "does", "use", "using", "used", "via", "code",
})
FENCE_LINE_RE = re.compile(r"^ {0,3}(~{3,}|\x60{3,})(.*)$")

VERIFICATION_HINTS = ("验证", "通过", "测试", "回归", "压测", "PASS", "零差异", "稳定在", "耗时")
CAUSE_HINTS = ("根因", "原因", "导致", "报错", "异常", "触发", "排查")
DECISION_HINTS = ("决策", "方案", "约定", "替代", "改用", "弃用", "废止", "废除", "修订")
CONFLICT_HINTS = ("替代", "旧方案", "初期方案", "初期决策", "当前决策", "修订", "废止", "废除", "弃用", "改为", "改用")

DEFAULT_WEIGHTS = {
    "lexical": 1.00,
    "title": 0.45,
    "files": 0.65,
    "symbols": 0.70,
    "todos": 0.35,
    "recency": 0.14,
    "references": 0.30,
    "min_coverage": 0.34,
    "min_score": 0.28,
    "max_top_ratio": 0.24,
}


def is_valid_task_id(task_id: str) -> bool:
    return isinstance(task_id, str) and bool(VALID_TASK_ID_RE.fullmatch(task_id.strip()))


def normalize_rel_path(raw: str) -> str | None:
    """Normalize a candidate relative path; return None if external, absolute, or escaping workspace."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip().strip("`'\"").rstrip(".,;:!?)]}）】，。；：")
    if not cleaned:
        return None
    if URL_RE.match(cleaned):
        return None
    if cleaned.startswith(("/", "\\", "~")) or re.match(r"^[A-Za-z]:", cleaned):
        return None
    posix = cleaned.replace("\\", "/")
    while posix.startswith("./"):
        posix = posix[2:]
    norm = posixpath.normpath(posix)
    if norm in ("", ".") or norm == ".." or norm.startswith("../") or norm.startswith("/"):
        return None
    if norm.lower().startswith(".workbuddy/.hook-state"):
        return None
    return norm


def _file_exists_in_workspace(project, rel_path: str) -> bool:
    """Safely check whether one specific relative file exists inside project.root (never scans repo)."""
    norm = normalize_rel_path(rel_path)
    if not norm:
        return False
    parts = PurePosixPath(norm).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        return False
    target = project.root.joinpath(*parts)
    try:
        if not target.is_file():
            return False
        resolved = target.resolve()
        return resolved.is_relative_to(project.root.resolve())
    except (OSError, RuntimeError):
        return False


def _iter_non_fenced_lines(body_lines: list[tuple[int, str]]):
    """Yield (line_num, line) outside fenced code blocks."""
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


def _canonical_section_text(heading_line: str | None, body_lines: list[tuple[int, str]]) -> str:
    lines = []
    if heading_line is not None:
        lines.append(heading_line.rstrip())
    lines.extend(line.rstrip() for _, line in body_lines)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def file_scope_tag(rel_path: str, file_date: str | None) -> str:
    if rel_path == "MEMORY.md":
        return "mem"
    if file_date:
        return file_date.replace("-", "")
    name = rel_path.rsplit("/", 1)[-1]
    return "a" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:7]


def derive_task_id(scope_tag: str, occurrence: int, canonical_text: str) -> str:
    digest = hashlib.sha256(canonical_text.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    return f"d_{scope_tag}_{occurrence}_{digest}"


def parse_file_tasks(project, hooks_mod, path: Path, rel_path: str, file_date: str | None, source_rank: int):
    """Parse one authoritative Markdown file into task records with persistent or derived task IDs."""
    try:
        raw_bytes = path.read_bytes()
    except OSError:
        return []
    return parse_task_bytes(hooks_mod, raw_bytes, rel_path, file_date, source_rank)


def parse_task_bytes(hooks_mod, raw_bytes, rel_path, file_date, source_rank, *, physical=False):
    """Use one snapshot for task identity and optional physical excision ranges."""
    id_lines = defaultdict(list)
    text_stream = io.StringIO(raw_bytes.decode("utf-8-sig", errors="replace"), newline=None)

    raw_sections = []
    current = None
    for number, (line, kind) in enumerate(hooks_mod.code_aware_lines(text_stream), 1):
        if kind is None and hooks_mod.RECEIPT_COMMENT.fullmatch(line):
            continue
        if kind is None and (tmatch := hooks_mod.TASK_ID_COMMENT.fullmatch(line)):
            if current is None:
                current = ["", None, None, [], []]
                raw_sections.append(current)
            current[4].append(tmatch.group(1))
            if physical:
                id_lines[len(raw_sections) - 1].append(number)
            continue
        heading = hooks_mod.TASK_HEADING.match(line) if kind is None else None
        if heading:
            raw_title = hooks_mod.normalize_title(heading.group(1))
            display_title = "" if hooks_mod.BARE_TIME.fullmatch(raw_title) else raw_title
            current = [display_title, number, line, [], []]
            raw_sections.append(current)
            continue
        if current is None:
            current = ["", None, None, [], []]
            raw_sections.append(current)
        current[3].append((number, line))

    scope = file_scope_tag(rel_path, file_date)
    occ_counts: dict[str, int] = defaultdict(int)
    tasks = []
    for order, (display_title, heading_num, heading_line, body_lines, explicit_ids) in enumerate(raw_sections):
        # Skip purely empty preamble before first heading
        if heading_line is None and not any(line.strip() for _, line in body_lines):
            continue
        start_line = heading_num if heading_num is not None else (body_lines[0][0] if body_lines else 1)
        # Exclude trailing blank lines from reported end_line
        non_blank = [num for num, ln in body_lines if ln.strip()]
        end_line = non_blank[-1] if non_blank else start_line
        canonical = _canonical_section_text(heading_line, body_lines)

        unique_explicit = list(dict.fromkeys(explicit_ids))
        if len(unique_explicit) == 1:
            task_id = unique_explicit[0]
            id_kind = "explicit"
        else:
            digest = hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()[:12]
            occ_counts[digest] += 1
            task_id = f"d_{scope}_{occ_counts[digest]}_{digest}"
            id_kind = "derived"

        tasks.append({
            "task_id": task_id,
            "id_kind": id_kind,
            "explicit_ids": unique_explicit,
            "rel_path": rel_path,
            "file_date": file_date,
            "source_rank": source_rank,
            "section_order": order,
            "start_line": start_line,
            "end_line": end_line,
            "display_title": display_title,
            "heading_num": heading_num,
            "heading_line": heading_line,
            "body_lines": body_lines,
        })
        if physical:
            nums = set(id_lines[order])
            if heading_num is not None:
                nums.add(heading_num)
            nums.update(num for num, _ in body_lines)
            tasks[-1]["line_nums"] = nums
    return tasks


def extract_code_clues(project, heading_line: str | None, body_lines: list[tuple[int, str]], *, check_exists: bool = False):
    """Extract explicit and inferred code clues from task text, filtering out external paths."""
    explicit_files: list[str] = []
    explicit_files_set: set[str] = set()
    inferred_files: list[str] = []
    inferred_files_set: set[str] = set()
    renames: list[dict[str, str]] = []
    renames_seen: set[tuple[str, str]] = set()
    symbols: list[str] = []
    symbols_set: set[str] = set()
    tests: list[str] = []
    tests_set: set[str] = set()
    commits: list[str] = []
    commits_set: set[str] = set()

    def add_explicit_file(raw: str):
        norm = normalize_rel_path(raw)
        if not norm:
            return
        # Reject version/branch tokens like release/0.9.1 whose extension has no ASCII letter
        tail = norm.rsplit("/", 1)[-1]
        if "." in tail:
            ext = tail.rsplit(".", 1)[-1]
            if not any(ch.isalpha() for ch in ext):
                return
        if norm not in explicit_files_set:
            explicit_files_set.add(norm)
            explicit_files.append(norm)
            if TEST_FILE_NAME_RE.search(norm) and norm not in tests_set:
                tests_set.add(norm)
                tests.append(norm)

    def add_symbol(name: str):
        if not name or name in symbols_set:
            return
        if EXPLICIT_TASK_ID_RE.fullmatch(name) or re.fullmatch(r"[0-9a-f]{7,40}", name):
            return
        if name.upper() in ("UTF", "BOM", "PDF", "CSV", "SQL", "HTTP", "HTTPS", "JSON", "YAML", "HTML", "XML", "API", "CLI", "CPU", "TTL", "UTC", "LRU", "ACL", "OOM"):
            return
        symbols_set.add(name)
        symbols.append(name)

    def add_test(name: str):
        if name and name not in tests_set:
            tests_set.add(name)
            tests.append(name)

    def add_commit(sha: str):
        low = sha.lower()
        # Require at least one hex letter a-f so pure dates/numbers like 20261231 are not treated as commits,
        # and exclude 32-char turn receipts.
        if len(low) == 32 or not any(ch in "abcdef" for ch in low):
            return
        if low not in commits_set:
            commits_set.add(low)
            commits.append(low)

    # Process lines while skipping fenced code blocks so fake examples in docs aren't treated as real clues.
    lines_to_scan = []
    if heading_line:
        lines_to_scan.append(heading_line)
    for _, line in _iter_non_fenced_lines(body_lines):
        lines_to_scan.append(line)

    for raw_line in lines_to_scan:
        # Strip URLs and external paths (including backticked external paths with spaces) first
        # so suffixes of external paths are NEVER re-matched as relative paths or bare filenames.
        sanitized = URL_RE.sub(" ", raw_line)
        sanitized = BACKTICK_EXTERNAL_RE.sub(" ", sanitized)
        sanitized = EXTERNAL_PATH_RE.sub(" ", sanitized)

        # 1. Explicit renames
        for rm in RENAME_RE.finditer(sanitized):
            src_n = normalize_rel_path(rm.group(1))
            dst_n = normalize_rel_path(rm.group(2))
            if src_n and dst_n and src_n != dst_n:
                add_explicit_file(src_n)
                add_explicit_file(dst_n)
                if (src_n, dst_n) not in renames_seen:
                    renames_seen.add((src_n, dst_n))
                    renames.append({"from": src_n, "to": dst_n})

        # 2. Pytest node IDs (tests/test_x.py::test_fn)
        for tm in TEST_NODE_RE.finditer(sanitized):
            node = tm.group(1).replace("\\", "/")
            file_part = node.split("::", 1)[0]
            norm_f = normalize_rel_path(file_part)
            if norm_f:
                add_explicit_file(norm_f)
                add_test(norm_f + "::" + node.split("::", 1)[1])

        # 3. Relative file paths with directory separator
        for fm in REL_PATH_RE.finditer(sanitized):
            add_explicit_file(fm.group(1))

        # 4. Commits in explicit commit contexts
        for cm in COMMIT_CONTEXT_RE.finditer(sanitized):
            add_commit(cm.group(1))

        # 5. Backticked spans for commits, symbols, tests, and bare filenames
        for bm in BACKTICK_RE.finditer(sanitized):
            span = bm.group(1).strip()
            if not span or " " in span or span.startswith("-"):
                continue
            if re.fullmatch(r"[0-9a-f]{7,40}", span):
                add_commit(span)
                continue
            if "::" in span and TEST_NODE_RE.fullmatch(span):
                continue
            if "/" in span or "\\" in span:
                norm = normalize_rel_path(span)
                if norm and "." in norm.rsplit("/", 1)[-1]:
                    add_explicit_file(norm)
                continue
            if BARE_FILE_RE.fullmatch(span):
                if span not in ("MEMORY.md", "README.md", "AGENTS.md") and not any(
                    f.endswith("/" + span) or f == span for f in explicit_files_set
                ):
                    if span not in inferred_files_set:
                        inferred_files_set.add(span)
                        inferred_files.append(span)
                continue
            # Function call like process() or module.fn()
            clean_sym = span[:-2] if span.endswith("()") else span
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{2,60}", clean_sym):
                if clean_sym.startswith("test_"):
                    add_test(clean_sym)
                else:
                    add_symbol(clean_sym)

        # 6. Plain-text function calls `foo()`, CamelCase/snake_case symbols, and test_xxx names
        for cm in CALL_SYMBOL_RE.finditer(sanitized):
            sym = cm.group(1)
            if sym.startswith("test_"):
                add_test(sym)
            else:
                add_symbol(sym)
        for tf in TEST_FUNC_RE.finditer(sanitized):
            add_test(tf.group(1))
        for sm in CAMEL_OR_SNAKE_RE.finditer(sanitized):
            tok = sm.group(1)
            if tok.startswith("test_"):
                add_test(tok)
            else:
                add_symbol(tok)

    # Filter out bare inferred filenames that already appeared as explicit relative paths later in the task
    inferred_files = [
        fn for fn in inferred_files
        if not any(f.endswith("/" + fn) or f == fn for f in explicit_files_set)
    ]

    if check_exists and project is not None:
        files_out = [{"path": p, "exists": _file_exists_in_workspace(project, p)} for p in explicit_files]
    else:
        files_out = explicit_files

    return {
        "explicit": {
            "files": files_out,
            "symbols": symbols,
            "tests": tests,
            "commits": commits,
        },
        "inferred": {
            "files": inferred_files,
            "renames": renames,
        },
    }


def _extract_verification_lines(body_lines: list[tuple[int, str]]) -> list[str]:
    out = []
    for _, line in _iter_non_fenced_lines(body_lines):
        stripped = line.strip()
        if not stripped:
            continue
        if any(h in stripped for h in VERIFICATION_HINTS):
            out.append(stripped.lstrip("-*+ ").strip())
            if len(out) >= 3:
                break
    return out


def _split_identifier_parts(token: str) -> list[str]:
    """Split camelCase and snake_case identifiers into lowercase sub-tokens."""
    parts = []
    for chunk in re.split(r"[_\-./:]+", token):
        if not chunk:
            continue
        camel = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", chunk).split()
        for sub in camel:
            low = sub.casefold()
            if len(low) >= 2:
                parts.append(low)
    return parts


def _cjk_ngrams(text: str) -> list[str]:
    grams = []
    for run in CJK_RUN_RE.findall(text):
        n = len(run)
        if n == 1:
            if run not in CJK_STOP_CHARS:
                grams.append(run)
        else:
            for i in range(n - 1):
                grams.append(run[i:i + 2])
            for i in range(n - 2):
                grams.append(run[i:i + 3])
    return grams


def _tokenize_document(text: str) -> Counter:
    counts: Counter = Counter()
    for m in ASCII_TOKEN_RE.finditer(text):
        raw = m.group(0)
        low = raw.casefold()
        if len(low) >= 2:
            counts[low] += 1
        for sub in _split_identifier_parts(raw):
            if sub != low:
                counts[sub] += 1
    for g in _cjk_ngrams(text):
        counts[g] += 1
    return counts


def _normalize_cli_file_filter(raw: str, project=None) -> str:
    """Validate and normalize one --file argument; reject external or unsafe paths."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("无效的 --file 参数：路径不能为空。")
    cleaned = raw.strip()
    if project is not None:
        candidate = Path(cleaned)
        if candidate.is_absolute():
            try:
                resolved = candidate.resolve()
                root_resolved = project.root.resolve()
                if resolved.is_relative_to(root_resolved):
                    rel = resolved.relative_to(root_resolved).as_posix()
                    norm = normalize_rel_path(rel)
                    if norm:
                        return norm
            except (OSError, RuntimeError):
                pass
            raise ValueError(f"无效的 --file 路径（必须在工作区内）：{raw}")
    norm = normalize_rel_path(cleaned)
    if not norm:
        raise ValueError(f"无效的工作区相对路径：{raw}")
    return norm


def analyze_query(query: str, file_filters: list[str] | None = None, *, project=None):
    """Parse natural Chinese/English query into intents, topic tokens, and explicit file/symbol hints."""
    q_clean = " ".join(query.split()).strip()
    q_lower = q_clean.casefold()

    intents = {
        name for name, phrases in INTENT_PHRASES.items()
        if any(p in q_clean for p in phrases)
    }

    # Explicit file hints from --file (strictly validated; never silently dropped) and inline query paths
    norm_filters = [_normalize_cli_file_filter(f, project=project) for f in (file_filters or [])]

    inline_files = []
    sanitized_q = URL_RE.sub(" ", q_clean)
    sanitized_q = BACKTICK_EXTERNAL_RE.sub(" ", sanitized_q)
    for fm in REL_PATH_RE.finditer(sanitized_q):
        nf = normalize_rel_path(fm.group(1))
        if nf and "." in nf.rsplit("/", 1)[-1] and any(c.isalpha() for c in nf.rsplit(".", 1)[-1]):
            if nf not in inline_files:
                inline_files.append(nf)

    # Extract English / code / technical tokens (high precision)
    ascii_tokens: list[str] = []
    ascii_seen: set[str] = set()
    symbol_hints: set[str] = set()
    for m in ASCII_TOKEN_RE.finditer(sanitized_q):
        raw = m.group(0)
        low = raw.casefold()
        if len(low) >= 2 and low not in ascii_seen:
            ascii_seen.add(low)
            ascii_tokens.append(low)
        if (
            "_" in raw
            or re.search(r"[a-z][A-Z]", raw)
            or re.fullmatch(r"[0-9a-f]{7,40}", low) and any(c in "abcdef" for c in low)
            or raw.endswith("()")
        ):
            symbol_hints.add(low.rstrip("()"))
        for sub in _split_identifier_parts(raw):
            if sub not in ascii_seen:
                ascii_seen.add(sub)
                ascii_tokens.append(sub)

    # Strip discourse & intent scaffolding from CJK text to isolate true topic terms
    cjk_cleaned = q_clean
    for phrase in CJK_STOP_PHRASES:
        cjk_cleaned = cjk_cleaned.replace(phrase, " ")
    cjk_spans = []
    for run in CJK_RUN_RE.findall(cjk_cleaned):
        trimmed = "".join(ch if ch not in CJK_STOP_CHARS else " " for ch in run)
        for seg in trimmed.split():
            if len(seg) >= 2:
                cjk_spans.append(seg)

    # Fallback: if everything was stripped (e.g. a very short query like "原因"), keep raw CJK runs
    if not cjk_spans and not ascii_tokens and not norm_filters:
        cjk_spans = [run for run in CJK_RUN_RE.findall(q_clean) if run]

    cjk_terms: list[str] = []
    cjk_seen: set[str] = set()
    for span in cjk_spans:
        for g in _cjk_ngrams(span):
            if g not in cjk_seen:
                cjk_seen.add(g)
                cjk_terms.append(g)

    # High-signal ASCII / code entities (excluding English stop words; splitting non-file slash composites like OFFSET/LIMIT)
    strict_entities = []
    inline_files_low = {f.casefold() for f in inline_files}
    for m in ASCII_TOKEN_RE.finditer(sanitized_q):
        raw = m.group(0).rstrip(".,;:!?()")
        low = raw.casefold()
        if len(low) < 2 or re.fullmatch(r"\d+", low) or low in ENGLISH_STOP_WORDS:
            continue
        if "/" in low and low not in inline_files_low and "." not in low.rsplit("/", 1)[-1]:
            for part in low.split("/"):
                if len(part) >= 2 and not re.fullmatch(r"\d+", part) and part not in ENGLISH_STOP_WORDS:
                    if part not in strict_entities:
                        strict_entities.append(part)
        else:
            if low not in strict_entities:
                strict_entities.append(low)

    return {
        "raw": q_clean,
        "lower": q_lower,
        "intents": intents,
        "file_filters": norm_filters,
        "inline_files": inline_files,
        "ascii_tokens": ascii_tokens,
        "strict_entities": strict_entities,
        "symbol_hints": symbol_hints,
        "cjk_spans": cjk_spans,
        "cjk_terms": cjk_terms,
    }


def _match_file_filter(file_filter: str, task_files: list[str], inferred_files: list[str], renames: list[dict[str, str]]) -> bool:
    target = file_filter.casefold()
    candidates = [f.casefold() for f in task_files]
    for r in renames:
        candidates.append(r["from"].casefold())
        candidates.append(r["to"].casefold())
    if "/" in target:
        return any(c == target or c.endswith("/" + target) for c in candidates)
    # Bare filename filter matches exact basename of explicit files or inferred bare filenames
    if any(c == target or c.endswith("/" + target) for c in candidates):
        return True
    return any(f.casefold() == target for f in inferred_files)


def _load_all_tasks(project, hooks_mod, *, since=None, use_index=True, today=None, fts_terms=None, readonly=False):
    """Load task records via SQLite index when enabled/available, else via direct Markdown scan."""
    today = today or date.today()
    if use_index:
        try:
            idx = hooks_mod._load_memory_index()
            if idx is not None:
                loaded = idx.load_recall_tasks(
                    project, hooks_mod, since=since, today=today, fts_terms=fts_terms, readonly=readonly,
                )
                if loaded is not None:
                    return loaded["tasks"], loaded["total_docs"], "index"
        except Exception:
            pass

    tasks = []
    summary_path = project.summary_file()
    if summary_path is not None:
        tasks.extend(parse_file_tasks(project, hooks_mod, summary_path, "MEMORY.md", None, 0))
    for log_date, path in sorted(project.dated_logs(today), reverse=True):
        if since is not None and log_date < since:
            continue
        tasks.extend(parse_file_tasks(project, hooks_mod, path, path.name, log_date.isoformat(), 1))
    for path in project.archive_files(since=since):
        try:
            fdate = date.fromisoformat(path.stem).isoformat()
        except ValueError:
            fdate = None
        tasks.extend(parse_file_tasks(project, hooks_mod, path, f"archive/{path.name}", fdate, 2))
    return tasks, len(tasks), "direct"


def _build_open_todo_lookup(project, hooks_mod, today=None):
    """Map (date_iso, todo_key) -> {id, text} for currently open items in daily logs."""
    today = today or date.today()
    logs = sorted(project.dated_logs(today), reverse=True)
    open_items = project.open_items_with_ids(logs, today)
    by_day_key: dict[tuple[str, str], dict] = {}
    for item_id, log_date, _title, text in open_items:
        by_day_key[(log_date.isoformat(), hooks_mod.todo_key(text))] = {
            "id": item_id,
            "text": text,
        }
    return by_day_key


def _task_open_todos(hooks_mod, task, open_by_day_key: dict) -> list[dict]:
    """Attach only open todos that actually appear in this specific daily task's non-fenced body."""
    if task["source_rank"] != 1 or not task["file_date"] or not open_by_day_key:
        return []
    found = []
    seen_keys = set()
    fdate = task["file_date"]
    for _, line in _iter_non_fenced_lines(task["body_lines"]):
        match = hooks_mod.OPEN_ITEM.match(line)
        if not match or match.group("label") != "待办":
            continue
        text = match.group("text")
        if (
            match.group("bold")
            and not (match.group("close1") or match.group("close2"))
            and text.endswith("**")
        ):
            text = text[:-2].rstrip()
        text = hooks_mod.normalize_title(text)
        if not text:
            continue
        tkey = hooks_mod.todo_key(text)
        if tkey in seen_keys:
            continue
        if entry := open_by_day_key.get((fdate, tkey)):
            seen_keys.add(tkey)
            found.append(entry)
    return found


def _extract_matched_lines(task, qinfo, limit=4):
    """Select the highest-signal matching non-fenced body lines for L1 evidence snippets."""
    query_terms = [t for t in (*qinfo["strict_entities"], *qinfo["cjk_spans"], *qinfo["cjk_terms"]) if len(t) >= 2]
    scored = []
    non_fenced = list(_iter_non_fenced_lines(task["body_lines"]))
    for num, line in non_fenced:
        stripped = line.strip()
        if not stripped:
            continue
        low = stripped.casefold()
        hits = sum(2 if t in qinfo["strict_entities"] else 1 for t in query_terms if t in low)
        if hits > 0:
            bonus = 0
            if "continuation" in qinfo["intents"] and "待办" in stripped:
                bonus += 2
            if "cause" in qinfo["intents"] and any(h in stripped for h in CAUSE_HINTS):
                bonus += 2
            if ("decision" in qinfo["intents"] or "conflict" in qinfo["intents"]) and any(h in stripped for h in DECISION_HINTS):
                bonus += 2
            scored.append((hits + bonus, -num, num, stripped))
    scored.sort(reverse=True)
    chosen = sorted(scored[:limit], key=lambda item: item[2])
    if not chosen:
        first_line = next(((num, ln.strip()) for num, ln in non_fenced if ln.strip()), None)
        if first_line:
            return [{"line": first_line[0], "text": first_line[1]}]
        return []
    return [{"line": num, "text": text} for _, _, num, text in chosen]


def _default_governance_record(task_id: str) -> dict:
    return {
        "status": "active",
        "type": None,
        "superseded_by": None,
        "supersedes": [],
        "conflict_with": [],
        "conflict_reasons": [],
        "relations": [],
        "history": [],
        "suppression_reason": None,
    }


def _public_governance_record(gov_st: dict | None, task_id: str) -> dict:
    if not gov_st:
        return _default_governance_record(task_id)
    return {
        "status": gov_st["status"],
        "type": gov_st["type"],
        "superseded_by": gov_st["superseded_by"],
        "supersedes": list(gov_st["supersedes"]),
        "conflict_with": list(gov_st["conflict_with"]),
        "conflict_reasons": list(gov_st["conflict_reasons"]),
        "relations": list(gov_st["relations"]),
        "history": list(gov_st["history"]),
        "suppression_reason": gov_st.get("suppression_reason"),
    }


def recall_tasks(
    project,
    hooks_mod,
    query: str,
    *,
    file_filters: list[str] | None = None,
    limit: int = 5,
    since: date | None = None,
    use_index: bool = True,
    weights: dict | None = None,
    today: date | None = None,
    include_history: bool = False,
    include_explain: bool = False,
    readonly: bool = False,
):
    """Recall and rank relevant tasks with dual-path loading, governance filtering, and optional explain."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("检索问题不能为空。")
    if not isinstance(limit, int) or limit < 1:
        raise ValueError("--limit 必须为正整数。")

    w = dict(DEFAULT_WEIGHTS)
    if weights:
        w.update(weights)

    today = today or date.today()
    qinfo = analyze_query(query, file_filters=file_filters, project=project)
    fts_terms = [
        *qinfo["ascii_tokens"], *qinfo["strict_entities"], *qinfo["cjk_terms"], *qinfo["cjk_spans"],
        *(path.rsplit("/", 1)[-1] for path in (*qinfo["file_filters"], *qinfo["inline_files"])),
    ]
    raw_tasks, total_corpus_docs, candidate_source = _load_all_tasks(
        project, hooks_mod, since=since, use_index=use_index, today=today, fts_terms=fts_terms, readonly=readonly,
    )

    def _empty_payload():
        base = {"schema_version": SCHEMA_VERSION, "results": [], "truncated": False}
        if include_explain:
            base.update({
                "query_analysis": {
                    "raw": qinfo["raw"],
                    "intents": sorted(qinfo["intents"]),
                    "file_filters": list(qinfo["file_filters"]),
                    "inline_files": list(qinfo["inline_files"]),
                    "strict_entities": list(qinfo["strict_entities"]),
                    "cjk_spans": list(qinfo["cjk_spans"]),
                },
                "candidate_source": candidate_source,
                "total_corpus_docs": total_corpus_docs,
                "evaluated_docs": len(raw_tasks),
                "include_history": include_history,
                "filtered_out": [],
            })
        return base

    if not raw_tasks:
        return _empty_payload()

    gov_mod = hooks_mod._load_memory_governance()
    gov_state = (
        gov_mod.evaluate_governance(project, hooks_mod, today=today, use_index=use_index, readonly=readonly)
        if gov_mod is not None else None
    )
    gov_tasks = gov_state["tasks"] if gov_state else {}
    ambiguous = set(gov_state["ambiguous_ids"]) if gov_state else set()

    open_todos_lookup = _build_open_todo_lookup(project, hooks_mod, today=today)

    # Pre-parse clues and document term frequencies across loaded tasks for IDF computation
    docs = []
    docs_by_id = {}
    df: Counter = Counter()
    for task in raw_tasks:
        clues = extract_code_clues(project, task["heading_line"], task["body_lines"], check_exists=False)
        title_text = task["display_title"] or ""
        body_text = "\n".join(line for _, line in task["body_lines"])
        full_text = f"{title_text}\n{body_text}"
        tf = _tokenize_document(full_text)
        title_tf = _tokenize_document(title_text)
        for term in tf:
            df[term] += 1
        task_todos = _task_open_todos(hooks_mod, task, open_todos_lookup)
        doc_tuple = (task, clues, tf, title_tf, full_text.casefold(), title_text.casefold(), task_todos)
        docs.append(doc_tuple)
        if task["task_id"] not in ambiguous:
            docs_by_id[task["task_id"]] = doc_tuple

    total_docs = max(len(docs), total_corpus_docs)
    # Query terms & IDF weights
    q_terms = list(dict.fromkeys([*qinfo["ascii_tokens"], *qinfo["cjk_terms"]]))

    def idf(term: str) -> float:
        doc_freq = df.get(term, 0)
        # Rare / unseen terms get maximum IDF so missing terms penalize coverage cleanly!
        return math.log((total_docs + 1.5) / (doc_freq + 0.5)) + 0.5

    # Weight English/code entities slightly higher than overlapping CJK bigrams
    strict_set = set(qinfo["strict_entities"])
    q_weights = {}
    for term in q_terms:
        base = idf(term)
        if term in strict_set:
            base *= 1.8
        elif len(term) == 3 and CJK_RUN_RE.fullmatch(term):
            base *= 1.25
        q_weights[term] = base

    total_q_weight = sum(q_weights.values()) or 1.0

    # Expected file hints (explicit --file + inline query paths)
    all_query_files = list(dict.fromkeys([*qinfo["file_filters"], *qinfo["inline_files"]]))
    ref_ord = today.toordinal()

    filtered_out = []

    def _record_filtered(task, reason: str):
        if include_explain:
            # A rejected candidate may be unrelated or suppressed. Do not expose its content.
            filtered_out.append({"task_id": task["task_id"], "reason": reason})

    scored_candidates = []
    explain_by_id: dict[str, dict] = {}
    superseded_promotions: dict[str, list[tuple[str, float]]] = defaultdict(list)

    for task, clues, tf, title_tf, full_low, title_low, task_todos in docs:
        tid = task["task_id"]
        if tid in ambiguous and not include_history:
            _record_filtered(task, "ambiguous_task_id")
            continue
        gov_st = gov_tasks.get(tid)
        gov_status = gov_st["status"] if gov_st else "active"
        exp_files = clues["explicit"]["files"]
        inf_files = clues["inferred"]["files"]
        renames = clues["inferred"]["renames"]

        # Invalidated (stopped from default recall) and pure governance wrapper records are excluded unless --include-history
        if not include_history and gov_status == "invalidated":
            _record_filtered(task, "governance_invalidated")
            continue
        if not include_history and gov_st and gov_st.get("is_governance_wrapper"):
            _record_filtered(task, "governance_wrapper")
            continue

        # Hard filter when caller explicitly passes --file
        if qinfo["file_filters"]:
            if not all(_match_file_filter(ff, exp_files, inf_files, renames) for ff in qinfo["file_filters"]):
                _record_filtered(task, "file_filter_mismatch")
                continue

        # 1. Lexical coverage & BM25-like saturated match
        matched_weight = 0.0
        lex_sum = 0.0
        matched_strict = 0
        for term, tw in q_weights.items():
            cnt = tf.get(term, 0)
            if cnt > 0:
                matched_weight += tw
                lex_sum += tw * ((cnt * 2.2) / (cnt + 1.2))
                if term in strict_set:
                    matched_strict += 1

        coverage = matched_weight / total_q_weight
        lex_norm = (lex_sum / (total_q_weight * 2.2))

        unseen_strict = [
            ent for ent in qinfo["strict_entities"]
            if ent not in full_low and not any(ent in p.casefold() for p in exp_files)
        ]
        if qinfo["strict_entities"] and not qinfo["file_filters"]:
            entity_hit_ratio = (len(qinfo["strict_entities"]) - len(unseen_strict)) / len(qinfo["strict_entities"])
            if entity_hit_ratio == 0.0:
                _record_filtered(task, "strict_entity_missing")
                continue
            coverage = coverage * (0.45 + 0.55 * entity_hit_ratio)

        if qinfo["cjk_spans"]:
            span_hits = 0.0
            for span in qinfo["cjk_spans"]:
                if span in full_low:
                    span_hits += 1.0
                else:
                    grams = _cjk_ngrams(span)
                    if grams:
                        span_hits += sum(1 for g in grams if tf.get(g, 0) > 0) / len(grams)
            span_cov = span_hits / len(qinfo["cjk_spans"])
            coverage = min(coverage, 0.55 * coverage + 0.45 * span_cov)

        # 2. Title signal
        title_score = 0.0
        if w["title"] > 0 and title_tf:
            t_matched = sum(tw for term, tw in q_weights.items() if title_tf.get(term, 0) > 0)
            title_score = t_matched / total_q_weight

        # 3. File clue signal
        file_score = 0.0
        if all_query_files:
            file_hits = sum(
                1 for qf in all_query_files
                if _match_file_filter(qf, exp_files, inf_files, renames)
            )
            matched_file_ratio = file_hits / len(all_query_files)
            if w["files"] > 0:
                file_score = matched_file_ratio
            if file_hits > 0:
                coverage = max(coverage, 0.62)

        # 4. Code symbol / test / commit clue signal
        sym_score = 0.0
        task_syms = {s.casefold() for s in clues["explicit"]["symbols"]}
        task_tests = {t.casefold() for t in clues["explicit"]["tests"]}
        task_commits = {c.casefold() for c in clues["explicit"]["commits"]}
        all_clues_lower = task_syms | task_tests | task_commits
        if qinfo["strict_entities"]:
            exact_clue_hits = sum(
                1 for ent in qinfo["strict_entities"]
                if ent in all_clues_lower or any(ent == t.rsplit("::", 1)[-1] for t in task_tests)
            )
            if w["symbols"] > 0:
                sym_score = exact_clue_hits / len(qinfo["strict_entities"])
            if exact_clue_hits > 0:
                coverage = max(coverage, 0.58)

        # Evidence sufficiency gate before adding recency / todo / generic intent bonuses
        if coverage < w["min_coverage"]:
            _record_filtered(task, "low_coverage")
            continue

        # 5. Open todo / continuation signal
        todo_score = 0.0
        if w["todos"] > 0 and task_todos:
            todo_score = 1.0 if "continuation" in qinfo["intents"] else 0.05

        # 6. Recency signal
        recency_score = 0.0
        date_ord = 0
        if task["file_date"]:
            try:
                date_ord = date.fromisoformat(task["file_date"]).toordinal()
                age = max(0, ref_ord - date_ord)
                recency_score = 1.0 / (1.0 + age / 60.0)
            except ValueError:
                date_ord = 0
        elif task["source_rank"] == 0:
            recency_score = 0.85

        # 7. Intent / direct reference / decision-conflict alignment
        ref_score = 0.0
        if w["references"] > 0:
            if "cause" in qinfo["intents"] and any(h in full_low for h in CAUSE_HINTS):
                ref_score += 0.65
                if any(h in title_low for h in ("排查", "根因", "异常", "原因")):
                    ref_score += 0.35
            if "error" in qinfo["intents"] and (
                any(h in full_low for h in ("报错", "异常", "error", "killed", "warning", "验证", "提交"))
            ):
                ref_score += 0.45
            if "decision" in qinfo["intents"]:
                if any(h in full_low for h in DECISION_HINTS):
                    ref_score += 0.50
                if task["source_rank"] == 0 or "当前决策" in full_low or "替代旧方案" in title_low:
                    ref_score += 0.35
            if "conflict" in qinfo["intents"]:
                if any(h in full_low for h in CONFLICT_HINTS):
                    ref_score += 0.70
                if any(h in title_low for h in ("初期方案", "替代旧方案", "架构决策")):
                    ref_score += 0.30
            if "file" in qinfo["intents"] and (exp_files or clues["explicit"]["tests"]):
                ref_score += 0.45
            if "continuation" in qinfo["intents"] and any(h in full_low for h in VERIFICATION_HINTS):
                ref_score += 0.30
            ref_score = min(ref_score, 1.0)

        lex_contrib = w["lexical"] * (0.55 * lex_norm + 0.45 * coverage)
        title_contrib = w["title"] * title_score
        file_contrib = w["files"] * file_score
        sym_contrib = w["symbols"] * sym_score
        todo_contrib = w["todos"] * todo_score
        recency_contrib = w["recency"] * recency_score
        ref_contrib = w["references"] * ref_score
        total_score = (
            lex_contrib + title_contrib + file_contrib + sym_contrib
            + todo_contrib + recency_contrib + ref_contrib
        )
        if total_score < w["min_score"]:
            _record_filtered(task, "low_score")
            continue

        # Superseded tasks are filtered from default recall, while promoting their active replacement!
        if not include_history and gov_status == "superseded":
            rep_id = gov_mod.resolve_active_replacement(gov_state, tid) if gov_mod and gov_state else None
            _record_filtered(task, "governance_superseded")
            if rep_id:
                superseded_promotions[rep_id].append((tid, total_score))
            continue

        matched_fields = []
        if lex_contrib > 0:
            matched_fields.append("body")
        if title_contrib > 0:
            matched_fields.append("title")
        if file_contrib > 0:
            matched_fields.append("files")
        if sym_contrib > 0:
            matched_fields.append("symbols")
        if todo_contrib > 0:
            matched_fields.append("todos")
        if ref_contrib > 0:
            matched_fields.append("references")

        explain_by_id[tid] = {
            "matched_fields": matched_fields,
            "score_breakdown": {
                "lexical": round(lex_contrib, 4),
                "title": round(title_contrib, 4),
                "files": round(file_contrib, 4),
                "symbols": round(sym_contrib, 4),
                "todos": round(todo_contrib, 4),
                "recency": round(recency_contrib, 4),
                "references": round(ref_contrib, 4),
                "cross_ref_boost": 0.0,
                "total": round(total_score, 4),
            },
            "promoted_from": [],
        }
        scored_candidates.append((total_score, date_ord, task, clues, task_todos))

    # Promote active replacements for matched superseded tasks so queries about old conventions find the active decision.
    if not include_history and superseded_promotions:
        existing_idx = {task["task_id"]: idx for idx, (_, _, task, _, _) in enumerate(scored_candidates)}
        for rep_id, sources in superseded_promotions.items():
            best_sup_score = max(sc for _, sc in sources)
            src_ids = [sid for sid, _ in sources]
            if rep_id in existing_idx:
                idx = existing_idx[rep_id]
                old_score, d_ord, t_obj, c_obj, td_obj = scored_candidates[idx]
                boost = 0.08
                new_score = max(old_score + boost, best_sup_score)
                scored_candidates[idx] = (new_score, d_ord, t_obj, c_obj, td_obj)
                if rep_id in explain_by_id:
                    explain_by_id[rep_id]["promoted_from"].extend(src_ids)
                    if "promoted_from_superseded" not in explain_by_id[rep_id]["matched_fields"]:
                        explain_by_id[rep_id]["matched_fields"].append("promoted_from_superseded")
                    explain_by_id[rep_id]["score_breakdown"]["cross_ref_boost"] = round(
                        explain_by_id[rep_id]["score_breakdown"]["cross_ref_boost"] + (new_score - old_score), 4
                    )
                    explain_by_id[rep_id]["score_breakdown"]["total"] = round(new_score, 4)
            else:
                rep_doc = docs_by_id.get(rep_id)
                if rep_doc is None:
                    try:
                        resolved_rep = resolve_task_by_id(project, hooks_mod, rep_id, today=today)
                        if (
                            since is not None
                            and resolved_rep["file_date"] is not None
                            and resolved_rep["file_date"] < since.isoformat()
                        ):
                            resolved_rep = None
                        if resolved_rep is not None:
                            rep_clues = extract_code_clues(
                                project, resolved_rep["heading_line"], resolved_rep["body_lines"], check_exists=False
                            )
                            rep_todos = _task_open_todos(hooks_mod, resolved_rep, open_todos_lookup)
                            rep_doc = (resolved_rep, rep_clues, None, None, "", "", rep_todos)
                    except (ValueError, LookupError):
                        rep_doc = None
                if rep_doc is not None:
                    rep_task, rep_clues, _, _, _, _, rep_todos = rep_doc
                    if qinfo["file_filters"] and not all(
                        _match_file_filter(
                            ff, rep_clues["explicit"]["files"],
                            rep_clues["inferred"]["files"], rep_clues["inferred"]["renames"]
                        )
                        for ff in qinfo["file_filters"]
                    ):
                        continue
                    d_ord = 0
                    if rep_task["file_date"]:
                        try:
                            d_ord = date.fromisoformat(rep_task["file_date"]).toordinal()
                        except ValueError:
                            d_ord = 0
                    promoted_score = max(w["min_score"], best_sup_score * 0.95)
                    scored_candidates.append((promoted_score, d_ord, rep_task, rep_clues, rep_todos))
                    explain_by_id[rep_id] = {
                        "matched_fields": ["promoted_from_superseded"],
                        "score_breakdown": {
                            "lexical": 0.0,
                            "title": 0.0,
                            "files": 0.0,
                            "symbols": 0.0,
                            "todos": 0.0,
                            "recency": 0.0,
                            "references": 0.0,
                            "cross_ref_boost": round(promoted_score, 4),
                            "total": round(promoted_score, 4),
                        },
                        "promoted_from": list(src_ids),
                    }

    if not scored_candidates:
        empty = _empty_payload()
        if include_explain:
            empty["filtered_out"] = filtered_out
        return empty

    # Deterministic sorting: higher score first, then newer date, then daily > summary > archive, then path/line/id
    def _sort_key(item):
        score, date_ord, task, _, _ = item
        rank_pref = 0 if task["source_rank"] == 1 else (1 if task["source_rank"] == 0 else 2)
        return (-round(score, 6), -date_ord, rank_pref, task["rel_path"], -task["start_line"], task["task_id"])

    scored_candidates.sort(key=_sort_key)

    # Direct cross-task reference expansion (respecting governance status when include_history=False!)
    if w["references"] > 0 and scored_candidates and not qinfo["file_filters"]:
        anchor_dates = set()
        anchor_ids = set()
        anchor_commits = set()
        anchor_files = set()
        anchor_terms = set(q_terms)
        for _, _, top_task, top_clues, _ in scored_candidates[:2]:
            if top_task["file_date"]:
                anchor_dates.add(top_task["file_date"])
            anchor_ids.add(top_task["task_id"])
            anchor_commits.update(top_clues["explicit"]["commits"])
            anchor_files.update(f.casefold() for f in top_clues["explicit"]["files"])
            if top_task["display_title"]:
                anchor_terms.update(_tokenize_document(top_task["display_title"]))

        existing_by_id = {task["task_id"]: idx for idx, (_, _, task, _, _) in enumerate(scored_candidates)}
        top_score_now = scored_candidates[0][0]
        added_refs = []
        for task, clues, tf, _, full_low, _, task_todos in docs:
            tid = task["task_id"]
            if tid in anchor_ids or (tid in ambiguous and not include_history):
                continue
            gov_st = gov_tasks.get(tid)
            if not include_history and gov_st and (
                gov_st["status"] in ("superseded", "invalidated") or gov_st.get("is_governance_wrapper")
            ):
                continue
            direct_id_or_commit = (
                any(aid in full_low for aid in anchor_ids)
                or any(c in clues["explicit"]["commits"] for c in anchor_commits)
            )
            date_cited = False
            if not direct_id_or_commit and any(d in full_low for d in anchor_dates):
                shared_file = any(f.casefold() in anchor_files for f in clues["explicit"]["files"])
                has_revision_cue = any(h in full_low for h in CONFLICT_HINTS)
                has_topic_overlap = any(tf.get(t, 0) > 0 for t in anchor_terms)
                date_cited = shared_file or (has_revision_cue and has_topic_overlap)
            if not (direct_id_or_commit or date_cited):
                continue
            if tid in existing_by_id:
                idx = existing_by_id[tid]
                old_score, d_ord, t_obj, c_obj, td_obj = scored_candidates[idx]
                delta = 0.18 * w["references"]
                scored_candidates[idx] = (old_score + delta, d_ord, t_obj, c_obj, td_obj)
                if tid in explain_by_id:
                    explain_by_id[tid]["score_breakdown"]["cross_ref_boost"] = round(
                        explain_by_id[tid]["score_breakdown"]["cross_ref_boost"] + delta, 4
                    )
                    explain_by_id[tid]["score_breakdown"]["total"] = round(old_score + delta, 4)
            else:
                d_ord = 0
                if task["file_date"]:
                    try:
                        d_ord = date.fromisoformat(task["file_date"]).toordinal()
                    except ValueError:
                        d_ord = 0
                ref_linked_score = min(top_score_now * 0.78, max(w["min_score"] + 0.15, top_score_now * 0.65))
                added_refs.append((ref_linked_score, d_ord, task, clues, task_todos))
                explain_by_id[tid] = {
                    "matched_fields": ["cross_task_reference"],
                    "score_breakdown": {
                        "lexical": 0.0,
                        "title": 0.0,
                        "files": 0.0,
                        "symbols": 0.0,
                        "todos": 0.0,
                        "recency": 0.0,
                        "references": 0.0,
                        "cross_ref_boost": round(ref_linked_score, 4),
                        "total": round(ref_linked_score, 4),
                    },
                    "promoted_from": [],
                }
        if added_refs:
            scored_candidates.extend(added_refs)
        scored_candidates.sort(key=_sort_key)

    # Prune very weak tail hits relative to top score
    top_score = scored_candidates[0][0]
    min_rel = top_score * w["max_top_ratio"]

    deduped = []
    seen_ids: set[str] = set()
    for score, date_ord, task, clues, task_todos in scored_candidates:
        if task["task_id"] in seen_ids and task["task_id"] not in ambiguous:
            _record_filtered(task, "deduplicated")
            continue
        if len(deduped) > 0 and score < min_rel:
            _record_filtered(task, "below_top_ratio")
            continue
        seen_ids.add(task["task_id"])
        deduped.append((score, task, clues, task_todos))

    truncated = len(deduped) > limit
    if truncated and include_explain:
        for _, task, _, _ in deduped[limit:]:
            _record_filtered(task, "limit_truncated")
    selected = deduped[:limit]

    results = []
    for score, task, clues, task_todos in selected:
        tid = task["task_id"]
        matched_lines = _extract_matched_lines(task, qinfo, limit=3)
        summary_snippet = "；".join(
            hooks_mod.clip(item["text"].lstrip("-*+ ").strip(), 110) for item in matched_lines[:2]
        )
        entry = {
            "task_id": tid,
            "id_kind": task["id_kind"],
            "title": task["display_title"] or (task["heading_line"] or "").lstrip("# ").strip() or "(无标题)",
            "date": task["file_date"] or "MEMORY",
            "source": task["rel_path"],
            "start_line": task["start_line"],
            "end_line": task["end_line"],
            "score": round(score, 4),
            "summary": summary_snippet,
            "matched_lines": matched_lines,
            "code_clues": clues,
            "open_todos": task_todos,
            "verification": _extract_verification_lines(task["body_lines"]),
            "governance": _public_governance_record(gov_tasks.get(tid), tid),
        }
        if tid in ambiguous:
            entry["governance"]["status"] = "ambiguous"
        if include_explain:
            ex = explain_by_id.get(tid, {})
            entry["matched_fields"] = ex.get("matched_fields", [])
            entry["score_breakdown"] = ex.get("score_breakdown", {})
            entry["promoted_from"] = ex.get("promoted_from", [])
        results.append(entry)

    payload = {
        "schema_version": SCHEMA_VERSION,
        "results": results,
        "truncated": truncated,
    }
    if include_explain:
        final_ids = {r["task_id"] for r in results}
        clean_filtered = [item for item in filtered_out if item["task_id"] not in final_ids]
        payload.update({
            "query_analysis": {
                "raw": qinfo["raw"],
                "intents": sorted(qinfo["intents"]),
                "file_filters": list(qinfo["file_filters"]),
                "inline_files": list(qinfo["inline_files"]),
                "strict_entities": list(qinfo["strict_entities"]),
                "cjk_spans": list(qinfo["cjk_spans"]),
            },
            "candidate_source": candidate_source,
            "total_corpus_docs": total_corpus_docs,
            "evaluated_docs": len(raw_tasks),
            "include_history": include_history,
            "filtered_out": clean_filtered,
        })
    return payload


def format_recall_text(hooks_mod, payload: dict, query: str, *, include_history=False) -> str:
    """Format L1 recall results strictly within RECALL_CHAR_LIMIT, preserving source & ID first."""
    results = payload["results"]
    if not results:
        return f"未找到与「{hooks_mod.clip(query.strip(), 60)}」充分相关的历史任务，可尝试换关键词或使用 search 精确检索。"

    header = f"以下召回结果仅作为历史资料（共 {len(results)} 条，按相关度排序）：\n"
    footer = "\n展开详情：将读取命令中的 read 换成 expand <TASK_ID>"
    if include_history:
        footer += "（时间线受字符预算限制，完整记录见 --json）"
    omission_reserve = 64
    budget = RECALL_CHAR_LIMIT - len(header) - len(footer)

    blocks = []
    used = 0
    status_badges = {
        "ambiguous": "[标识歧义] ",
        "superseded": "[已替代] ",
        "invalidated": "[已失效] ",
        "needs_review": "[待核实] ",
    }
    for idx, item in enumerate(results, 1):
        gov = item.get("governance") or {}
        badge = status_badges.get(gov.get("status", "active"), "")
        title = hooks_mod.clip(item["title"], 52 if badge else 56)
        meta_line = (
            f"{idx}. [{item['date']}] {badge}{title} | "
            f"{item['source']}:L{item['start_line']}-L{item['end_line']} | ID: {item['task_id']}"
        )
        detail_lines = []
        if include_history and gov.get("history"):
            detail_lines.append("   治理时间线：")
            for event in gov["history"]:
                detail_lines.append(
                    f"   {event['date']} {event['op']}（{hooks_mod.clip(event['reason'], 64)}）"
                    f" [{event['source']}]"
                )
        if gov.get("supersedes"):
            detail_lines.append("   替代来源：" + ", ".join(gov["supersedes"][:3]))
        if gov.get("superseded_by"):
            detail_lines.append(f"   已被替代：{gov['superseded_by']}")
        if gov.get("conflict_with"):
            detail_lines.append("   待核实冲突：" + ", ".join(gov["conflict_with"][:3]))
        exp_files = item["code_clues"]["explicit"]["files"][:3]
        if exp_files:
            detail_lines.append("   文件：" + ", ".join(hooks_mod.clip(f, 48) for f in exp_files))
        if item["open_todos"]:
            todo_preview = "；".join(hooks_mod.clip(t["text"], 60) for t in item["open_todos"][:2])
            detail_lines.append(f"   未完成待办：{todo_preview}")
        if item["summary"]:
            detail_lines.append(f"   摘要：{hooks_mod.clip(item['summary'], 160)}")

        remaining_items = len(results) - idx
        reserve_for_rest = remaining_items * 95 if remaining_items <= 4 else omission_reserve
        max_for_item = budget - (omission_reserve if remaining_items > 0 else 0)
        block_lines = [meta_line]
        block_len = len(meta_line) + (1 if blocks else 0)
        if blocks and used + block_len > max_for_item:
            notice = f"…（另有 {len(results) - idx + 1} 条已按上下文预算省略，可用 --json 或缩小 --limit）"
            if used + 1 + len(notice) <= budget:
                blocks.append(notice)
            break
        for dline in detail_lines:
            if used + block_len + 1 + len(dline) + reserve_for_rest <= budget:
                block_lines.append(dline)
                block_len += 1 + len(dline)
        blocks.append("\n".join(block_lines))
        used += block_len

    rendered = header + "\n".join(blocks) + footer
    if len(rendered) > RECALL_CHAR_LIMIT:
        rendered = hooks_mod.truncate_on_line_boundary(rendered, RECALL_CHAR_LIMIT - len(footer)) + footer
    return rendered


def _candidate_files_for_id(project, task_id: str, today: date):
    """Narrow candidate authoritative Markdown files using scope encoded in derived IDs or byte pre-scan."""
    if task_id.startswith("d_mem_"):
        summary_path = project.summary_file()
        return [(summary_path, "MEMORY.md", None, 0)] if summary_path is not None else []
    if m := re.match(r"^d_(\d{4})(\d{2})(\d{2})_", task_id):
        iso = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        # Preserve the actual spelling, including compact ISO and week dates.
        out = [(p, p.name, iso, 1) for day, p in project.dated_logs(today) if day.isoformat() == iso]
        for arch in project.archive_files():
            try:
                if date.fromisoformat(arch.stem).isoformat() == iso:
                    out.append((arch, f"archive/{arch.name}", iso, 2))
            except ValueError:
                continue
        return out
    if m := re.match(r"^d_(a[0-9a-f]{7})_", task_id):
        target_scope = m.group(1)
        out = []
        for path in project.archive_files():
            if file_scope_tag(f"archive/{path.name}", None) == target_scope:
                out.append((path, f"archive/{path.name}", None, 2))
        return out

    # Explicit ID (t_<12hex>): fast byte-level pre-scan across all live files (still detects duplicates everywhere).
    token_bytes = task_id.encode("ascii")
    out = []
    live_files = []
    summary_path = project.summary_file()
    if summary_path is not None:
        live_files.append((summary_path, "MEMORY.md", None, 0))
    for log_date, path in sorted(project.dated_logs(today), reverse=True):
        live_files.append((path, path.name, log_date.isoformat(), 1))
    for path in project.archive_files():
        try:
            fdate = date.fromisoformat(path.stem).isoformat()
        except ValueError:
            fdate = None
        live_files.append((path, f"archive/{path.name}", fdate, 2))
    for item in live_files:
        try:
            if token_bytes in item[0].read_bytes():
                out.append(item)
        except OSError:
            continue
    return out


def resolve_task_by_id(project, hooks_mod, task_id: str, *, today: date | None = None):
    """Resolve TASK_ID against authoritative Markdown files, rejecting missing or ambiguous matches."""
    if not is_valid_task_id(task_id):
        raise ValueError(f"无效的任务标识：{task_id}。请使用 recall 返回的完整 TASK_ID。")
    task_id = task_id.strip()
    today = today or date.today()

    candidates = _candidate_files_for_id(project, task_id, today)
    matches = []
    is_explicit = bool(EXPLICIT_TASK_ID_RE.fullmatch(task_id))
    for path, rel_path, fdate, srank in candidates:
        for task in parse_file_tasks(project, hooks_mod, path, rel_path, fdate, srank):
            if is_explicit:
                if task_id in task["explicit_ids"]:
                    if len(task["explicit_ids"]) > 1:
                        raise LookupError(
                            f"任务标识 {task_id} 所在任务包含多个冲突显式标识（{rel_path}:L{task['start_line']}），"
                            "请重新运行 recall 检索。"
                        )
                    matches.append(task)
            elif task["task_id"] == task_id:
                matches.append(task)

    if not matches:
        raise LookupError(f"未找到任务标识 {task_id}（原日志可能已编辑、删除或归档路径变更），请重新运行 recall 检索。")
    if len(matches) > 1:
        sources = "、".join(f"{m['rel_path']}:L{m['start_line']}" for m in matches[:4])
        raise LookupError(f"任务标识 {task_id} 存在歧义（匹配 {len(matches)} 处：{sources}），请重新运行 recall 检索。")
    return matches[0]


def expand_task(project, hooks_mod, task_id: str, *, today: date | None = None):
    """Expand one uniquely resolved task into L2 structured context within EXPAND_CHAR_LIMIT."""
    today = today or date.today()
    task = resolve_task_by_id(project, hooks_mod, task_id, today=today)
    clues = extract_code_clues(project, task["heading_line"], task["body_lines"], check_exists=True)
    task_todos = []
    if task["source_rank"] == 1 and task["file_date"]:
        try:
            fdate_obj = date.fromisoformat(task["file_date"])
        except ValueError:
            fdate_obj = None
        if fdate_obj is not None and fdate_obj >= today - hooks_mod.ARCHIVE_AFTER:
            open_lookup = _build_open_todo_lookup(project, hooks_mod, today=today)
            task_todos = _task_open_todos(hooks_mod, task, open_lookup)
    verification = _extract_verification_lines(task["body_lines"])

    # Reconstruct clean original task Markdown (comments already stripped by parse_file_tasks)
    raw_lines = []
    if task["heading_line"] is not None:
        raw_lines.append(task["heading_line"])
    raw_lines.extend(line for _, line in task["body_lines"])
    while raw_lines and not raw_lines[-1].strip():
        raw_lines.pop()
    full_content = "\n".join(raw_lines)

    # Enforce deterministic L2 character budget while preserving metadata header first
    l3_ref = f".workbuddy/memory/{task['rel_path']} L{task['start_line']}-L{task['end_line']}"
    truncation_notice = f"\n\n[任务正文超长已截断，L3 原文见 {l3_ref}]"
    meta_overhead = 700
    body_budget = max(800, EXPAND_CHAR_LIMIT - meta_overhead - len(truncation_notice))
    truncated = len(full_content) > body_budget
    if truncated:
        shown_content = hooks_mod.truncate_on_line_boundary(full_content, body_budget) + truncation_notice
    else:
        shown_content = full_content

    gov_mod = hooks_mod._load_memory_governance()
    gov_rec = _default_governance_record(task["task_id"])
    if gov_mod is not None:
        gov_state = gov_mod.evaluate_governance(project, hooks_mod, today=today, use_index=False, readonly=True)
        gov_rec = _public_governance_record(gov_state["tasks"].get(task["task_id"]), task["task_id"])

    return {
        "schema_version": SCHEMA_VERSION,
        "task_id": task["task_id"],
        "id_kind": task["id_kind"],
        "title": task["display_title"] or (task["heading_line"] or "").lstrip("# ").strip() or "(无标题)",
        "date": task["file_date"] or "MEMORY",
        "source": task["rel_path"],
        "start_line": task["start_line"],
        "end_line": task["end_line"],
        "l3_path": f".workbuddy/memory/{task['rel_path']}",
        "code_clues": clues,
        "open_todos": task_todos,
        "verification": verification,
        "governance": gov_rec,
        "truncated": truncated,
        "content": shown_content,
    }


def format_expand_text(hooks_mod, payload: dict) -> str:
    """Format L2 expanded task context strictly within EXPAND_CHAR_LIMIT, always preserving L3 truncation notice."""
    lines = [
        "以下展开内容仅作为历史资料。",
        "",
        f"任务：{hooks_mod.clip(payload['title'], 120)}",
        f"标识：{payload['task_id']}（{'持久标识' if payload['id_kind'] == 'explicit' else '派生标识'}）",
        f"来源：{payload['l3_path']}:L{payload['start_line']}-L{payload['end_line']}（日期：{payload['date']}）",
    ]
    gov = payload.get("governance") or {}
    if gov:
        st_labels = {"active": "有效", "superseded": "已替代", "invalidated": "已失效（已停止默认召回，原文仍保留）", "needs_review": "待核实"}
        type_labels = {"decision": "决策", "fix": "修复", "convention": "约定", "todo": "待办"}
        st_str = st_labels.get(gov.get("status", "active"), gov.get("status", "active"))
        if gov.get("type"):
            st_str += f" / 类型：{type_labels.get(gov['type'], gov['type'])}"
        lines.append(f"治理状态：{st_str}")
        if gov.get("superseded_by"):
            lines.append(f"已被替代：{gov['superseded_by']}")
        if gov.get("supersedes"):
            lines.append(f"替代旧记录：{', '.join(gov['supersedes'][:4])}")
        if gov.get("conflict_with"):
            lines.append(f"待核实冲突：{', '.join(gov['conflict_with'][:4])}")
        if gov.get("history"):
            hist_bits = [
                f"{h['date']} {h['op']}（{hooks_mod.clip(h['reason'], 48)}）"
                for h in gov["history"][-3:]
            ]
            lines.append("治理时间线：" + "；".join(hist_bits))
    exp = payload["code_clues"]["explicit"]
    inf = payload["code_clues"]["inferred"]
    if exp["files"]:
        file_str = ", ".join(
            f"{item['path']}{'' if item['exists'] else ' (缺失)'}" for item in exp["files"][:8]
        )
        lines.append(f"代码文件（原文引用）：{file_str}")
    if inf["renames"]:
        ren_str = "；".join(f"{r['from']} -> {r['to']}" for r in inf["renames"][:4])
        lines.append(f"路径变更（推断）：{ren_str}")
    if inf["files"]:
        lines.append(f"其他文件名（推断）：{', '.join(inf['files'][:6])}")
    if exp["symbols"]:
        lines.append(f"代码符号：{', '.join(exp['symbols'][:10])}")
    if exp["tests"]:
        lines.append(f"测试线索：{', '.join(exp['tests'][:6])}")
    if exp["commits"]:
        lines.append(f"提交引用：{', '.join(exp['commits'][:6])}")
    if payload["verification"]:
        lines.append("已验证结果：")
        for v in payload["verification"][:3]:
            lines.append(f"- {hooks_mod.clip(v, 180)}")
    if payload["open_todos"]:
        lines.append("关联未完成待办：")
        shown_todos = payload["open_todos"][:8]
        for todo in shown_todos:
            lines.append(f"- [{todo['id']}] {hooks_mod.clip(todo['text'], 160)}")
        if len(payload["open_todos"]) > len(shown_todos):
            lines.append(f"- …（另有 {len(payload['open_todos']) - len(shown_todos)} 项未完成待办，可用 todos 查看）")

    header_block = "\n".join(lines) + "\n\n### 任务原文\n"
    notice = f"\n\n[任务正文超长已截断，L3 原文见 {payload['l3_path']} L{payload['start_line']}-L{payload['end_line']}]"
    content = payload["content"]
    was_truncated = payload["truncated"] or content.endswith(notice)
    body_only = content[:-len(notice)] if content.endswith(notice) else content

    available = EXPAND_CHAR_LIMIT - len(header_block)
    if available <= len(notice) + 40:
        header_block = hooks_mod.truncate_on_line_boundary(
            header_block, max(200, EXPAND_CHAR_LIMIT - len(notice) - 120)
        ) + "\n"
        available = EXPAND_CHAR_LIMIT - len(header_block)

    if not was_truncated and len(body_only) <= available:
        return header_block + body_only

    max_body = max(0, available - len(notice))
    clipped_body = hooks_mod.truncate_on_line_boundary(body_only, max_body)
    return header_block + clipped_body + notice
