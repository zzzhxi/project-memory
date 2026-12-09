"""Register a local package copy with Codex without editing hook trust."""

import os
import shutil
import subprocess
from pathlib import Path


REPO = Path(__file__).resolve().parent
MARKETPLACE = "codex-project-memory"
PLUGIN = f"project-memory@{MARKETPLACE}"
MARKETPLACE_MANIFEST = Path(".agents/plugins/marketplace.json")


def main():
    codex = shutil.which("codex")
    if not codex:
        raise SystemExit("Install the Codex CLI and put codex on PATH first.")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
    marketplace = home / "local-marketplaces" / MARKETPLACE
    manifest = marketplace / MARKETPLACE_MANIFEST
    manifest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO / MARKETPLACE_MANIFEST, manifest)
    shutil.copytree(
        REPO / "plugins" / "project-memory", marketplace / "plugins" / "project-memory",
        dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    env = {**os.environ, "CODEX_HOME": str(home)}
    subprocess.run([codex, "plugin", "marketplace", "add", str(marketplace)], cwd=home, env=env, check=True)
    subprocess.run([codex, "plugin", "add", PLUGIN], cwd=home, env=env, check=True)
    print("Review and trust the three Project Memory hooks in Codex, then open a new local chat.")


if __name__ == "__main__":
    main()
