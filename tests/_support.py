"""Shared paths and helpers for the roadmap test suites (stdlib only)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MARKETPLACE_JSON = REPO_ROOT / ".claude-plugin" / "marketplace.json"
PLUGIN_DIR = REPO_ROOT / "plugins" / "roadmap"
PLUGIN_JSON = PLUGIN_DIR / ".claude-plugin" / "plugin.json"
SKILL_DIR = PLUGIN_DIR / "skills" / "roadmap"
SCRIPT_PATH = SKILL_DIR / "scripts" / "roadmap.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
IS_WINDOWS = sys.platform == "win32"


def skill_manifest(root: Path) -> set[str]:
    """Relative POSIX paths of every shipped file under `root` (ignores bytecode caches)."""
    out: set[str] = set()
    for p in root.rglob("*"):
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc":
            out.add(p.relative_to(root).as_posix())
    return out


def git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return res.stdout


def init_git_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "tests@example.invalid")
    git(root, "config", "user.name", "Roadmap Tests")
    git(root, "config", "commit.gpgsign", "false")
    git(root, "config", "core.autocrlf", "false")


def commit_all(root: Path, msg: str = "init") -> None:
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", msg)


class RoadmapCli:
    """Runs scripts/roadmap.py as a subprocess against an isolated repo + state dir."""

    def __init__(self, script: Path = SCRIPT_PATH) -> None:
        self.script = script
        self.tmp = tempfile.TemporaryDirectory(prefix="roadmap-cli-", ignore_cleanup_errors=True)
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.state = self.base / "state"
        init_git_repo(self.repo)
        self.env = os.environ.copy()
        self.env.update({
            "ROADMAP_STATE_DIR": str(self.state),
            "NO_COLOR": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        self.env.pop("ROADMAP_AGENT_CMD", None)

    @property
    def roadmap(self) -> Path:
        return self.repo / "ROADMAP.md"

    def write(self, text: str, commit: bool = True) -> None:
        self.roadmap.write_text(text, encoding="utf-8", newline="\n")
        if commit:
            commit_all(self.repo, "roadmap")

    def run(self, *args: str, check: bool = False, timeout: int = 120) -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(self.script), *args]
        res = subprocess.run(cmd, cwd=str(self.repo), env=self.env, capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=timeout)
        if check and res.returncode != 0:
            raise AssertionError(f"{cmd} failed rc={res.returncode}\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}")
        return res

    def close(self) -> None:
        # Commands like `status` lazily spawn a detached board server; always stop it.
        if self.roadmap.exists():
            try:
                self.run("stop-server", str(self.roadmap), timeout=30)
            except Exception:
                pass
        if IS_WINDOWS:
            time.sleep(0.5)  # let Windows release handles held by the stopped server
        self.tmp.cleanup()
