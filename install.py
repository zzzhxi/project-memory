"""Install the shared Project Memory package for a local agent."""

import argparse
import base64
import json
import os
import shlex
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile
from pathlib import Path


REPO = Path(__file__).resolve().parent
MARKETPLACE = "project-memory"
PLUGIN = f"project-memory@{MARKETPLACE}"
MARKETPLACE_MANIFEST = Path(".agents/plugins/marketplace.json")
PACKAGE = REPO / "plugins" / "project-memory"


def copy_package(destination):
    shutil.copytree(
        PACKAGE, destination, dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )


def install_codex():
    codex = shutil.which("codex")
    if not codex:
        raise SystemExit("Install the Codex CLI and put codex on PATH first.")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
    marketplace = home / "local-marketplaces" / MARKETPLACE
    manifest = marketplace / MARKETPLACE_MANIFEST
    manifest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO / MARKETPLACE_MANIFEST, manifest)
    copy_package(marketplace / "plugins" / "project-memory")
    env = {**os.environ, "CODEX_HOME": str(home)}
    subprocess.run([codex, "plugin", "marketplace", "add", str(marketplace)], cwd=home, env=env, check=True)
    subprocess.run([codex, "plugin", "add", PLUGIN], cwd=home, env=env, check=True)
    print("Review and trust the three Project Memory hooks in Codex, then open a new local chat.")


def antigravity_command(script):
    args = [sys.executable, str(script)]
    if os.name != "nt":
        return shlex.join(args)
    quoted = " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
    command = f"& {quoted}; exit $LASTEXITCODE"
    encoded = base64.b64encode(command.encode("utf-16le")).decode("ascii")
    return f"powershell.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand {encoded}"


def install_antigravity(directory):
    package_manifest = PACKAGE / ".antigravity-plugin" / "plugin.json"
    version = json.loads(package_manifest.read_text(encoding="utf-8"))["version"]
    directory = directory.expanduser().resolve()
    config_path = directory / "hooks.json"
    original = config_path.read_bytes() if config_path.exists() else None
    config = json.loads(original.decode("utf-8-sig")) if original is not None else {}
    if not isinstance(config, dict):
        raise SystemExit(f"Antigravity hooks must be a JSON object: {config_path}")
    destination = directory / "project-memory-plugin"
    previous = config.get("project-memory")
    if "project-memory" in config and (
        not isinstance(previous, dict)
        or not (destination / ".antigravity-plugin" / "plugin.json").is_file()
    ):
        raise SystemExit(f"Existing project-memory hook group was left untouched: {config_path}")
    group = json.loads((PACKAGE / "hooks.json").read_text(encoding="utf-8"))["project-memory"]
    if previous is not None and "enabled" in previous:
        group["enabled"] = previous["enabled"]
    command = antigravity_command(destination / "hooks" / "project_memory.py")
    for handlers in (value for value in group.values() if isinstance(value, list)):
        for handler in handlers:
            handler["command"] = command
    config["project-memory"] = group
    copy_package(destination)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as temporary:
        temporary.write(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
        pending = Path(temporary.name)
    try:
        current = config_path.read_bytes() if config_path.exists() else None
        if current != original:
            raise SystemExit(f"Antigravity hooks changed during installation; run again: {config_path}")
        pending.replace(config_path)
    finally:
        pending.unlink(missing_ok=True)
    print(f"Registered Project Memory {version} in {config_path}. Restart the Antigravity App and open a project.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("agent", nargs="?", choices=("codex", "antigravity"), default="codex")
    parser.add_argument("--config-dir", type=Path, help="Antigravity configuration directory.")
    args = parser.parse_args()
    if args.agent == "codex":
        if args.config_dir:
            parser.error("--config-dir applies to Antigravity only.")
        install_codex()
    else:
        install_antigravity(args.config_dir or Path.home() / ".gemini" / "config")


if __name__ == "__main__":
    main()
