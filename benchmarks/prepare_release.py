"""Freeze plugin inputs and map the synthetic recall corpus for release comparisons."""

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

from bench_memory import DEFAULT_CANDIDATE, REPO_ROOT, collect_environment, load_project_memory_module


PACKAGE = Path("plugins/project-memory")
BASELINES = {
    "0.8.0": "3661f2a30bcdb34e885b578e1395b7f01fe299e1",
    "0.8.1": "74db031ac59a01a5cf465512cec4b56c3a339af1",
    "0.9.3": "45a9aa8585b7a1279775992d1c817db5571838f1",
    "1.0.0": "69467f26d1db8a2db51bac0c30d19ec059a4044d",
}
MEMSEARCH = {"repository": "https://github.com/zilliztech/memsearch", "tag": "v0.4.32",
             "commit": "daffc55662604d079316606b7edf932f9c32555c"}


def git(*args):
    return subprocess.check_output(["git", *args], cwd=REPO_ROOT)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def snapshot(directory, version, ref=None):
    # Only export files in Git's package inventory. Do not include caches or workspace data.
    if ref is None:
        paths = git("ls-files", "-z", "--", PACKAGE.as_posix())
    else:
        paths = git("ls-tree", "-r", "-z", "--name-only", ref, "--", PACKAGE.as_posix())
    hashes = {}
    for name in sorted(filter(None, paths.decode().split("\0"))):
        rel = Path(name).relative_to(PACKAGE)
        if ref is None:
            src = REPO_ROOT / name
            if src.is_symlink() or not src.resolve().is_relative_to((REPO_ROOT / PACKAGE).resolve()):
                raise ValueError(f"Unsafe package file {name}")
            raw = src.read_bytes()
        else:
            raw = git("show", f"{ref}:{name}")
        target = directory / version / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        if target.read_bytes() != raw:
            raise OSError(f"Snapshot mismatch for {name}")
        hashes[rel.as_posix()] = digest(raw)
    for host in (".codex-plugin", ".antigravity-plugin"):
        manifest = json.loads((directory / version / host / "plugin.json").read_bytes())
        if manifest["version"] != version:
            raise ValueError(f"Version mismatch for {host} {version}")
    if version == "0.8.1":
        # The B1 source snapshot was taken from a Windows checkout before commit.
        script = (directory / version / "hooks/project_memory.py").read_bytes()
        windows_digest = digest(script.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        if windows_digest != "f9ec31e8ef84b42e0e182d862684b303bb6c519e551350ff84cdff90e8641bd7":
            raise ValueError("B1 script differs from the Windows snapshot")
    return {"commit": ref or git("rev-parse", "HEAD").decode().strip(), "working_copy": ref is None,
            "files": hashes, "package_sha256": digest(json.dumps(hashes, sort_keys=True).encode())}


def map_corpus(fixtures):
    manifest = json.loads((fixtures / "manifest.json").read_bytes())
    files = {p.relative_to(fixtures).as_posix(): digest(p.read_bytes())
             for p in sorted(fixtures.rglob("*")) if p.is_file() and p.suffix in (".md", ".json")}
    hooks = load_project_memory_module(DEFAULT_CANDIDATE)
    headings = {}
    for src in sorted((fixtures / "memory").rglob("*.md")):
        name = src.relative_to(fixtures / "memory").as_posix()
        with src.open(encoding="utf-8-sig") as stream:
            for n, (line, kind) in enumerate(hooks.code_aware_lines(stream), 1):
                if kind is None and hooks.TASK_HEADING.match(line):
                    headings.setdefault((name, line.strip()), []).append(n)

    def locate(anchor):
        name, title = anchor["source"], anchor["heading"].strip()
        numbers = headings.get((name, title), [])
        if len(numbers) != 1:
            raise ValueError(f"Missing or ambiguous heading: {name} {title}")
        return {"source": name, "line": numbers[0], "heading": title}

    mapped = {}
    for split in ("dev", "holdout"):
        questions = json.loads((fixtures / f"{split}.json").read_bytes())
        for q in questions:
            if q["id"] in mapped or q["split"] != split:
                raise ValueError(f"Invalid question {q['id']}")
            groups = q["acceptable_targets"] or [[t] for t in q["expected_tasks"]]
            if bool(groups) == q["unanswerable"]:
                raise ValueError(f"Invalid target groups {q['id']}")
            references = []
            for group in groups:
                positions = [locate(anchor) for anchor in group]
                if not positions:
                    raise ValueError(f"Empty group for {q['id']}")
                references.append(positions)
            mapped[q["id"]] = {"split": split, "query": q["query"], "file_filter": q.get("file_filter"),
                               "category": q["category"], "unanswerable": q["unanswerable"],
                               "acceptable_targets": references,
                               "stale_distractors": [locate(a) for a in q["stale_distractors"]]}
    return {"manifest": manifest, "files": files, "questions": mapped}


def prepare(output):
    output = output.resolve()
    if output.is_relative_to(REPO_ROOT):
        raise ValueError("Choose a new report directory outside the repository")
    output.mkdir(parents=True, exist_ok=False)
    versions = {v: snapshot(output, v, ref) for v, ref in BASELINES.items()}
    candidate = json.loads((REPO_ROOT / PACKAGE / ".codex-plugin/plugin.json").read_bytes())["version"]
    if candidate in versions or not re.fullmatch(r"\d+\.\d+\.\d+", candidate):
        raise ValueError("Invalid or duplicate candidate version")
    versions[candidate] = snapshot(output, candidate)
    fixtures = Path("benchmarks/fixtures/recall")
    for name in filter(None, git("ls-files", "-z", "--", fixtures.as_posix()).decode().split("\0")):
        source = REPO_ROOT / name
        if source.is_symlink() or not source.resolve().is_relative_to(REPO_ROOT / fixtures):
            raise ValueError(f"Unsafe fixture file {name}")
        target = output / "fixtures" / Path(name).relative_to(fixtures)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    corpus = map_corpus(output / "fixtures")
    write_json(output / "questions.json", corpus)
    write_json(output / "versions.json", {"environment": collect_environment(), "versions": versions, "candidate": candidate,
                                          "memsearch": MEMSEARCH, "corpus": corpus["files"]})
    print(f"Frozen {len(versions)} packages and mapped {len(corpus['questions'])} questions.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    prepare(parser.parse_args().output)
