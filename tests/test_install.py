"""Install checks for every supported delivery path, on Linux, macOS, and Windows.

* Claude Code plugin marketplace (`claude plugin marketplace add` / `install` /
  `update` / `uninstall`) - runs when the `claude` CLI is on PATH, with an
  isolated HOME so the developer's real config is never touched.
* `install.sh` (Linux/macOS): copy + symlink modes, CLI auto-detection,
  Claude-plugin delegation, uninstall, in-place guard, and `curl | bash` mode.
* `install.ps1` (Windows natively, and Linux/macOS when `pwsh` is installed).

Every install is followed by a smoke run of the *installed* copy of
scripts/roadmap.py against a throwaway git repository, so a missing file in the
shipped tree fails here rather than on a user's machine.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import (
    IS_WINDOWS,
    PLUGIN_DIR,
    REPO_ROOT,
    SKILL_DIR,
    RoadmapCli,
    skill_manifest,
)

INSTALL_SH = REPO_ROOT / "install.sh"
INSTALL_PS1 = REPO_ROOT / "install.ps1"
MARKETPLACE = "roadmap-marketplace"
PLUGIN_ID = f"roadmap@{MARKETPLACE}"
AGENT_CLIS = ("claude", "codex", "agy", "grok")

SAMPLE_ROADMAP = (
    "# Roadmap\n\n## Now\n"
    "- [ ] SMK-02 Second [depends: SMK-01]\n"
    "- [ ] SMK-01 First\n"
)


def smoke_test_installed_skill(test: unittest.TestCase, skill_dir: Path) -> None:
    """Run the installed roadmap.py end to end and check the dependency order it prints."""
    script = skill_dir / "scripts" / "roadmap.py"
    test.assertTrue(script.is_file(), f"installed script missing: {script}")
    cli = RoadmapCli(script=script)
    try:
        cli.write(SAMPLE_ROADMAP)
        res = cli.run("status", "ROADMAP.md", check=True)
        test.assertRegex(res.stdout, r"#1\s+SMK-01")
        test.assertRegex(res.stdout, r"#2\s+SMK-02")
        cli.run("next", "ROADMAP.md", check=True)
        test.assertIn("[~] SMK-01", cli.roadmap.read_text(encoding="utf-8"))
        test.assertTrue((cli.repo / ".roadmap" / "board.html").is_file())
    finally:
        cli.close()


def clean_path(extra_first: Path | None = None) -> str:
    """PATH without any real agent CLI, so auto-detection only sees what a test plants."""
    dirs = []
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if not d:
            continue
        if any(shutil.which(c, path=d) for c in AGENT_CLIS):
            continue
        dirs.append(d)
    if extra_first is not None:
        dirs.insert(0, str(extra_first))
    return os.pathsep.join(dirs)


def write_claude_shim(bin_dir: Path, log: Path) -> None:
    """A fake `claude` executable that records its argv, one invocation per line."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        (bin_dir / "claude.cmd").write_text(f'@echo off\r\necho %*>>"{log}"\r\nexit /b 0\r\n', encoding="utf-8")
    else:
        shim = bin_dir / "claude"
        shim.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\nexit 0\n', encoding="utf-8")
        shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def write_old_python_shims(bin_dir: Path) -> None:
    """`python3`/`python`/`py` that claim to be 3.9, to exercise the installers' minimum-version gate."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ("python3", "python", "py"):
        if IS_WINDOWS:
            (bin_dir / f"{name}.cmd").write_text(
                "@echo off\r\nif \"%~1\"==\"--version\" (echo Python 3.9.18) else (echo 3.9)\r\nexit /b 1\r\n",
                encoding="ascii")
        else:
            shim = bin_dir / name
            shim.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo "Python 3.9.18"; else echo 3.9; fi\nexit 1\n',
                            encoding="utf-8")
            shim.chmod(0o755)


def home_env(home: Path, path: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.update({"HOME": str(home), "USERPROFILE": str(home), "ROADMAP_INSTALL_HOME": str(home),
                "XDG_DATA_HOME": str(home / ".local" / "share")})
    if IS_WINDOWS:
        drive, rest = os.path.splitdrive(str(home))
        env.update({"HOMEDRIVE": drive, "HOMEPATH": rest or "\\"})
    if path is not None:
        env["PATH"] = path
    return env


# --------------------------------------------------------------------------- #
# Claude Code plugin marketplace
# --------------------------------------------------------------------------- #
SKILL_ROOTS = (".claude/skills", ".agents/skills", ".codex/skills", ".grok/skills", ".gemini/antigravity-cli/skills")


def installed_copies(home: Path) -> list[Path]:
    """Every user-level skill root that holds a /roadmap copy (each would be a separate listing)."""
    return [home / r / "roadmap" for r in SKILL_ROOTS if (home / r / "roadmap").exists() or (home / r / "roadmap").is_symlink()]


@unittest.skipUnless(shutil.which("claude"), "claude CLI not installed")
class ClaudePluginInstallTests(unittest.TestCase):
    """Real `claude plugin ...` round trip in an isolated HOME (no network, no auth needed)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="roadmap-claude-home-", ignore_cleanup_errors=True)
        self.home = Path(self.tmp.name)
        self.env = home_env(self.home)
        self.env.pop("CLAUDE_CONFIG_DIR", None)
        self.env.pop("CLAUDE_CODE_PLUGIN_CACHE_DIR", None)
        self.claude = shutil.which("claude")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def claude_cmd(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        res = subprocess.run([self.claude, *args], env=self.env, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=180)
        if check:
            self.assertEqual(res.returncode, 0, f"claude {' '.join(args)} failed:\n{res.stdout}\n{res.stderr}")
        return res

    def installed(self) -> dict | None:
        out = self.claude_cmd("plugin", "list", "--json").stdout
        data = json.loads(out[out.index("["):])
        return next((p for p in data if p.get("id") == PLUGIN_ID), None)

    def make_marketplace_copy(self) -> Path:
        """A private copy of the marketplace so a test can bump versions without touching the repo."""
        dst = self.home / "src-marketplace"
        (dst / ".claude-plugin").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / ".claude-plugin" / "marketplace.json", dst / ".claude-plugin" / "marketplace.json")
        shutil.copytree(PLUGIN_DIR, dst / "plugins" / "roadmap", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        return dst

    def bump_version(self, mkt_root: Path, version: str) -> None:
        mj = mkt_root / ".claude-plugin" / "marketplace.json"
        pj = mkt_root / "plugins" / "roadmap" / ".claude-plugin" / "plugin.json"
        m = json.loads(mj.read_text(encoding="utf-8"))
        m["plugins"][0]["version"] = version
        mj.write_text(json.dumps(m, indent=2), encoding="utf-8")
        p = json.loads(pj.read_text(encoding="utf-8"))
        p["version"] = version
        pj.write_text(json.dumps(p, indent=2), encoding="utf-8")

    def test_install_from_local_marketplace_then_uninstall(self) -> None:
        self.claude_cmd("plugin", "marketplace", "add", str(REPO_ROOT))
        listed = self.claude_cmd("plugin", "marketplace", "list").stdout
        self.assertIn(MARKETPLACE, listed)

        self.claude_cmd("plugin", "install", PLUGIN_ID)
        info = self.installed()
        self.assertIsNotNone(info, "plugin not listed after install")
        self.assertTrue(info["enabled"])
        expected_version = json.loads((PLUGIN_DIR / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]
        self.assertEqual(info["version"], expected_version)

        install_path = Path(info["installPath"])
        self.assertTrue(str(install_path.resolve()).startswith(str(self.home.resolve())),
                        "plugin must install under the isolated HOME")
        installed_skill = install_path / "skills" / "roadmap"
        self.assertEqual(skill_manifest(installed_skill), skill_manifest(SKILL_DIR),
                         "installed plugin must ship exactly the skill's files")
        self.assertTrue((install_path / ".claude-plugin" / "plugin.json").is_file())
        smoke_test_installed_skill(self, installed_skill)

        details = self.claude_cmd("plugin", "details", PLUGIN_ID, check=False)
        if details.returncode == 0:
            self.assertIn("roadmap", details.stdout)

        self.claude_cmd("plugin", "uninstall", PLUGIN_ID)
        self.assertIsNone(self.installed(), "plugin still listed after uninstall")
        self.claude_cmd("plugin", "marketplace", "remove", MARKETPLACE)
        self.assertNotIn(MARKETPLACE, self.claude_cmd("plugin", "marketplace", "list").stdout)

    def test_upgrade_picks_up_new_version(self) -> None:
        src = self.make_marketplace_copy()
        self.bump_version(src, "0.9.0")
        self.claude_cmd("plugin", "marketplace", "add", str(src))
        self.claude_cmd("plugin", "install", PLUGIN_ID)
        self.assertEqual(self.installed()["version"], "0.9.0")

        self.bump_version(src, "0.9.1")
        marker = src / "plugins" / "roadmap" / "skills" / "roadmap" / "UPGRADE_MARKER.txt"
        marker.write_text("new in 0.9.1\n", encoding="utf-8")
        self.claude_cmd("plugin", "marketplace", "update", MARKETPLACE)
        self.claude_cmd("plugin", "update", PLUGIN_ID)
        info = self.installed()
        self.assertEqual(info["version"], "0.9.1")
        self.assertTrue((Path(info["installPath"]) / "skills" / "roadmap" / "UPGRADE_MARKER.txt").is_file())
        smoke_test_installed_skill(self, Path(info["installPath"]) / "skills" / "roadmap")

    def test_project_scope_install(self) -> None:
        project = self.home / "project"
        project.mkdir()
        self.claude_cmd("plugin", "marketplace", "add", str(REPO_ROOT))
        res = subprocess.run([self.claude, "plugin", "install", PLUGIN_ID, "--scope", "project"], cwd=project,
                             env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        settings = json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertTrue(settings.get("enabledPlugins", {}).get(PLUGIN_ID))


# --------------------------------------------------------------------------- #
# install.sh (Linux & macOS)
# --------------------------------------------------------------------------- #
@unittest.skipIf(IS_WINDOWS, "install.sh targets Linux/macOS; Windows uses install.ps1")
class InstallShTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="roadmap-install-sh-", ignore_cleanup_errors=True)
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_sh(self, *args: str, env: dict | None = None, check: bool = True, script: Path = INSTALL_SH,
               stdin: str | None = None) -> subprocess.CompletedProcess:
        cmd = ["bash", "-s", "--", *args] if stdin is not None else ["bash", str(script), *args]
        res = subprocess.run(cmd, env=env or home_env(self.home, clean_path()), input=stdin,
                             capture_output=True, text=True, timeout=180, cwd=str(self.base))
        if check:
            self.assertEqual(res.returncode, 0, f"install.sh {args} failed:\n{res.stdout}\n{res.stderr}")
        return res

    def test_syntax(self) -> None:
        subprocess.run(["bash", "-n", str(INSTALL_SH)], check=True)

    def test_help_and_unknown_option(self) -> None:
        self.assertIn("--no-claude-plugin", self.run_sh("--help").stdout)
        res = self.run_sh("--bogus", check=False)
        self.assertEqual(res.returncode, 2)
        res = self.run_sh("--targets", check=False)
        self.assertEqual(res.returncode, 2)

    def test_copy_install_smoke_and_uninstall(self) -> None:
        root = self.base / "skills"
        out = self.run_sh("--copy", "--targets", str(root)).stdout
        dest = root / "roadmap"
        self.assertIn("[copied]", out)
        self.assertFalse(dest.is_symlink())
        self.assertEqual(skill_manifest(dest), skill_manifest(SKILL_DIR))
        self.assertTrue(os.access(dest / "scripts" / "roadmap.py", os.X_OK))
        smoke_test_installed_skill(self, dest)

        # Re-install is idempotent.
        self.run_sh("--copy", "--targets", str(root))
        self.assertEqual(skill_manifest(dest), skill_manifest(SKILL_DIR))

        out = self.run_sh("--uninstall", "--targets", str(root)).stdout
        self.assertIn("[removed]", out)
        self.assertFalse(dest.exists())
        self.assertIn("not installed", self.run_sh("--uninstall", "--targets", str(root)).stdout)

    def test_refuses_python_below_minimum(self) -> None:
        bin_dir = self.base / "oldpy"
        write_old_python_shims(bin_dir)
        target = self.base / "t" / "skills"
        env = home_env(self.home, clean_path(bin_dir))
        res = self.run_sh("--copy", "--targets", str(target), env=env, check=False)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("Python 3.13+ is required", res.stderr)
        self.assertIn("Python 3.9.18", res.stderr)
        self.assertFalse((target / "roadmap").exists(), "nothing may be installed when the gate fails")

        res = self.run_sh("--copy", "--skip-python-check", "--targets", str(target), env=env)
        self.assertIn("--skip-python-check", res.stderr)
        self.assertTrue((target / "roadmap" / "SKILL.md").is_file())
        # Uninstall never needs Python.
        self.run_sh("--uninstall", "--targets", str(target), env=env)
        self.assertFalse((target / "roadmap").exists())

    def test_help_documents_requirements(self) -> None:
        out = self.run_sh("--help").stdout
        self.assertIn("--skip-python-check", out)
        self.assertIn("Python 3.13+", out)

    def test_symlink_install_points_at_skill_dir(self) -> None:
        roots = [self.base / "a" / "skills", self.base / "b" / "skills"]
        self.run_sh("--targets", ",".join(str(r) for r in roots))
        for r in roots:
            dest = r / "roadmap"
            self.assertTrue(dest.is_symlink())
            self.assertEqual(dest.resolve(), SKILL_DIR.resolve())
        smoke_test_installed_skill(self, roots[0] / "roadmap")
        self.run_sh("--uninstall", "--targets", ",".join(str(r) for r in roots))
        for r in roots:
            self.assertFalse((r / "roadmap").exists() or (r / "roadmap").is_symlink())
        self.assertTrue((SKILL_DIR / "SKILL.md").is_file(), "uninstall must never delete the source")

    def test_in_place_guard(self) -> None:
        # Installing into the directory that already *is* the skill must be a no-op.
        out = self.run_sh("--copy", "--targets", str(SKILL_DIR.parent)).stdout
        self.assertIn("in-place", out)
        out = self.run_sh("--uninstall", "--targets", str(SKILL_DIR.parent)).stdout
        self.assertIn("refusing to delete", out)
        self.assertTrue((SKILL_DIR / "SKILL.md").is_file())

    def test_autodetects_other_clis_into_one_shared_root(self) -> None:
        # Codex, AGY/Antigravity and Grok all read ~/.agents/skills. A second copy in a per-CLI
        # root makes the CLI list /roadmap twice (seen with codex 0.177 and grok 1.0).
        for d in (".codex", ".grok", ".gemini/antigravity-cli"):
            (self.home / d).mkdir(parents=True)
        self.run_sh("--copy")
        self.assertTrue((self.home / ".agents" / "skills" / "roadmap" / "SKILL.md").is_file())
        for d in (".codex/skills", ".grok/skills", ".gemini/antigravity-cli/skills"):
            self.assertFalse((self.home / d / "roadmap").exists(), d)
        self.assertFalse((self.home / ".claude").exists())
        self.assertEqual(len(installed_copies(self.home)), 1, installed_copies(self.home))

    def test_upgrade_removes_copies_left_by_older_installers(self) -> None:
        for d in (".codex/skills", ".grok/skills", ".gemini/antigravity-cli/skills"):
            shutil.copytree(SKILL_DIR, self.home / d / "roadmap", ignore=shutil.ignore_patterns("__pycache__"))
        foreign = self.home / ".codex" / "skills" / "other"
        foreign.mkdir()
        (foreign / "SKILL.md").write_text("---\nname: other\n---\n", encoding="utf-8")
        out = self.run_sh("--copy").stdout
        self.assertIn("[legacy]", out)
        self.assertEqual(installed_copies(self.home), [self.home / ".agents" / "skills" / "roadmap"])
        self.assertTrue((foreign / "SKILL.md").is_file(), "never touch another skill")

    def test_legacy_cleanup_keeps_a_same_named_skill_it_did_not_install(self) -> None:
        stranger = self.home / ".grok" / "skills" / "roadmap"
        stranger.mkdir(parents=True)
        (stranger / "SKILL.md").write_text("---\nname: someone-elses-roadmap\n---\n", encoding="utf-8")
        out = self.run_sh("--copy").stdout
        self.assertIn("left", out)
        self.assertTrue((stranger / "SKILL.md").is_file())

    def test_uninstall_also_removes_legacy_copies(self) -> None:
        (self.home / ".codex").mkdir()
        self.run_sh("--copy")
        shutil.copytree(SKILL_DIR, self.home / ".codex" / "skills" / "roadmap", ignore=shutil.ignore_patterns("__pycache__"))
        self.run_sh("--uninstall")
        self.assertEqual(installed_copies(self.home), [])

    def test_fallback_to_agents_dir_when_nothing_detected(self) -> None:
        self.run_sh("--copy")
        self.assertTrue((self.home / ".agents" / "skills" / "roadmap" / "SKILL.md").is_file())

    def test_delegates_to_claude_plugin_when_claude_on_path(self) -> None:
        log = self.base / "claude-calls.log"
        bin_dir = self.base / "bin"
        write_claude_shim(bin_dir, log)
        env = home_env(self.home, clean_path(bin_dir))
        (self.home / ".codex").mkdir()

        self.run_sh("--copy", env=env)
        calls = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(calls[0], f"plugin marketplace add {REPO_ROOT}")
        self.assertEqual(calls[1], f"plugin install {PLUGIN_ID}")
        self.assertFalse((self.home / ".claude" / "skills" / "roadmap").exists(),
                         "with the plugin installed, a second ~/.claude/skills copy would duplicate /roadmap")
        self.assertTrue((self.home / ".agents" / "skills" / "roadmap" / "SKILL.md").is_file())

        log.unlink()
        self.run_sh("--uninstall", env=env)
        calls = log.read_text(encoding="utf-8").splitlines()
        self.assertIn(f"plugin uninstall {PLUGIN_ID}", calls)
        self.assertIn(f"plugin marketplace remove {MARKETPLACE}", calls)
        self.assertEqual(installed_copies(self.home), [])

    def test_no_claude_plugin_flag_uses_skills_dir(self) -> None:
        log = self.base / "claude-calls.log"
        bin_dir = self.base / "bin"
        write_claude_shim(bin_dir, log)
        self.run_sh("--copy", "--no-claude-plugin", env=home_env(self.home, clean_path(bin_dir)))
        self.assertFalse(log.exists(), "claude must not be invoked with --no-claude-plugin")
        self.assertTrue((self.home / ".claude" / "skills" / "roadmap" / "SKILL.md").is_file())

    @unittest.skipUnless(shutil.which("claude"), "claude CLI not installed")
    def test_install_sh_with_real_claude_cli(self) -> None:
        env = home_env(self.home)
        env.pop("CLAUDE_CONFIG_DIR", None)
        self.run_sh(env=env)
        out = subprocess.run([shutil.which("claude"), "plugin", "list", "--json"], env=env,
                             capture_output=True, text=True, timeout=120).stdout
        self.assertIn(PLUGIN_ID, out)
        self.run_sh("--uninstall", env=env)
        out = subprocess.run([shutil.which("claude"), "plugin", "list", "--json"], env=env,
                             capture_output=True, text=True, timeout=120).stdout
        self.assertNotIn(PLUGIN_ID, out)

    def test_piped_install_clones_repo(self) -> None:
        """`curl ... | bash` mode: no local checkout, so the script clones ROADMAP_REPO_URL."""
        tracked = subprocess.run(["git", "cat-file", "-e", "HEAD:plugins/roadmap/skills/roadmap/SKILL.md"],
                                 cwd=REPO_ROOT, capture_output=True)
        if tracked.returncode != 0:
            self.skipTest("plugin layout not committed yet; piped install clones committed state only")
        env = home_env(self.home, clean_path())
        env["ROADMAP_REPO_URL"] = REPO_ROOT.as_uri()
        root = self.base / "piped-skills"
        script = INSTALL_SH.read_text(encoding="utf-8")
        self.run_sh("--copy", "--targets", str(root), env=env, stdin=script)
        cache = self.home / ".local" / "share" / "roadmap-skill"
        self.assertTrue((cache / ".git").is_dir())
        self.assertTrue((root / "roadmap" / "SKILL.md").is_file())
        smoke_test_installed_skill(self, root / "roadmap")


# --------------------------------------------------------------------------- #
# install.ps1 (Windows; also Linux/macOS with PowerShell 7)
# --------------------------------------------------------------------------- #
def _powershell() -> str | None:
    return shutil.which("pwsh") or (shutil.which("powershell") if IS_WINDOWS else None)


@unittest.skipUnless(_powershell(), "PowerShell not installed")
class InstallPs1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="roadmap-install-ps1-", ignore_cleanup_errors=True)
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.ps = _powershell()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_ps(self, *args: str, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
        cmd = [self.ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(INSTALL_PS1), *args]
        if not IS_WINDOWS:
            cmd.remove("-ExecutionPolicy")
            cmd.remove("Bypass")
        res = subprocess.run(cmd, env=env or home_env(self.home, clean_path()), capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=300, cwd=str(self.base))
        if check:
            self.assertEqual(res.returncode, 0, f"install.ps1 {args} failed:\n{res.stdout}\n{res.stderr}")
        return res

    def test_script_parses(self) -> None:
        cmd = (
            "$errs=$null; [System.Management.Automation.Language.Parser]::ParseFile("
            f"'{INSTALL_PS1}', [ref]$null, [ref]$errs) | Out-Null; "
            "if ($errs.Count) { $errs | ForEach-Object { Write-Error $_.Message }; exit 1 }"
        )
        res = subprocess.run([self.ps, "-NoProfile", "-NonInteractive", "-Command", cmd],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_targets_copy_smoke_and_uninstall(self) -> None:
        roots = [self.base / "x" / "skills", self.base / "y" / "skills"]
        out = self.run_ps("-Targets", ",".join(str(r) for r in roots)).stdout
        self.assertIn("[copied]", out)
        for r in roots:
            self.assertEqual(skill_manifest(r / "roadmap"), skill_manifest(SKILL_DIR))
        smoke_test_installed_skill(self, roots[0] / "roadmap")
        # Re-install over an existing copy.
        self.run_ps("-Targets", str(roots[0]))
        self.assertEqual(skill_manifest(roots[0] / "roadmap"), skill_manifest(SKILL_DIR))

        out = self.run_ps("-Uninstall", "-Targets", ",".join(str(r) for r in roots)).stdout
        self.assertIn("[removed]", out)
        for r in roots:
            self.assertFalse((r / "roadmap").exists())

    def test_refuses_python_below_minimum(self) -> None:
        bin_dir = self.base / "oldpy"
        write_old_python_shims(bin_dir)
        target = self.base / "t" / "skills"
        env = home_env(self.home, clean_path(bin_dir))
        res = self.run_ps("-Targets", str(target), env=env, check=False)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("Python 3.13+ is required", res.stdout + res.stderr)
        self.assertFalse((target / "roadmap").exists(), "nothing may be installed when the gate fails")

        self.run_ps("-Targets", str(target), "-SkipPythonCheck", env=env)
        self.assertTrue((target / "roadmap" / "SKILL.md").is_file())
        self.run_ps("-Uninstall", "-Targets", str(target), env=env)
        self.assertFalse((target / "roadmap").exists())

    def test_in_place_guard(self) -> None:
        out = self.run_ps("-Targets", str(SKILL_DIR.parent)).stdout
        self.assertIn("in-place", out)
        self.assertTrue((SKILL_DIR / "SKILL.md").is_file())

    def test_autodetect_and_claude_plugin_delegation(self) -> None:
        log = self.base / "claude-calls.log"
        bin_dir = self.base / "bin"
        write_claude_shim(bin_dir, log)
        (self.home / ".codex").mkdir()
        env = home_env(self.home, clean_path(bin_dir))

        self.run_ps(env=env)
        calls = [c.strip() for c in log.read_text(encoding="utf-8").splitlines() if c.strip()]
        self.assertTrue(any(re.match(r"plugin marketplace add .+", c) for c in calls), calls)
        self.assertIn(f"plugin install {PLUGIN_ID}", calls)
        self.assertEqual(installed_copies(self.home), [self.home / ".agents" / "skills" / "roadmap"])

        log.unlink()
        self.run_ps("-Uninstall", env=env)
        calls = [c.strip() for c in log.read_text(encoding="utf-8").splitlines() if c.strip()]
        self.assertIn(f"plugin uninstall {PLUGIN_ID}", calls)
        self.assertEqual(installed_copies(self.home), [])

    def test_shared_root_and_legacy_cleanup(self) -> None:
        for d in (".codex", ".grok", ".gemini/antigravity-cli"):
            (self.home / d).mkdir(parents=True)
        shutil.copytree(SKILL_DIR, self.home / ".grok" / "skills" / "roadmap", ignore=shutil.ignore_patterns("__pycache__"))
        stranger = self.home / ".codex" / "skills" / "roadmap"
        stranger.mkdir(parents=True)
        (stranger / "SKILL.md").write_text("---\nname: someone-elses-roadmap\n---\n", encoding="utf-8")
        env = home_env(self.home, clean_path())
        self.run_ps(env=env)
        self.assertEqual(installed_copies(self.home),
                         [self.home / ".agents" / "skills" / "roadmap", stranger])
        self.run_ps("-Uninstall", env=env)
        self.assertEqual(installed_copies(self.home), [stranger])

    def test_no_claude_plugin_switch(self) -> None:
        log = self.base / "claude-calls.log"
        bin_dir = self.base / "bin"
        write_claude_shim(bin_dir, log)
        self.run_ps("-NoClaudePlugin", env=home_env(self.home, clean_path(bin_dir)))
        self.assertFalse(log.exists())
        self.assertTrue((self.home / ".claude" / "skills" / "roadmap" / "SKILL.md").is_file())


class InstallerParityTests(unittest.TestCase):
    """Both installers must agree on names and layout so docs stay true on every OS."""

    def test_installers_share_identifiers(self) -> None:
        sh = INSTALL_SH.read_text(encoding="utf-8")
        ps = INSTALL_PS1.read_text(encoding="utf-8")
        mkt = json.loads((REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertIn(f'MARKETPLACE_NAME="{mkt["name"]}"', sh)
        self.assertIn(f'$MarketplaceName = "{mkt["name"]}"', ps)
        self.assertIn('SKILL_REL="plugins/roadmap/skills/roadmap"', sh)
        self.assertIn('"plugins\\roadmap\\skills\\roadmap"', ps)
        for flag_sh, flag_ps in (("--uninstall", "-Uninstall"), ("--targets", "-Targets"),
                                 ("--no-claude-plugin", "-NoClaudePlugin"),
                                 ("--skip-python-check", "-SkipPythonCheck")):
            self.assertIn(flag_sh, sh)
            self.assertIn(f"${flag_ps[1:]}", ps)

    def test_installers_share_python_minimum(self) -> None:
        sys.path.insert(0, str(SKILL_DIR / "scripts"))
        from roadmap_pkg import doctor
        major, minor = doctor.MIN_PYTHON
        sh = INSTALL_SH.read_text(encoding="utf-8")
        ps = INSTALL_PS1.read_text(encoding="utf-8")
        self.assertIn(f"MIN_PYTHON_MAJOR={major}", sh)
        self.assertIn(f"MIN_PYTHON_MINOR={minor}", sh)
        self.assertIn(f'$MinPython = [version]"{major}.{minor}"', ps)

    def test_ps1_is_ascii_safe_for_windows_powershell_51(self) -> None:
        # Windows PowerShell 5.1 reads BOM-less scripts as ANSI; keep install.ps1 pure ASCII.
        # A UTF-8 BOM is allowed (and makes 5.1 decode UTF-8 correctly); the rest must be ASCII.
        data = INSTALL_PS1.read_bytes()
        data = data[3:] if data.startswith(b"\xef\xbb\xbf") else data
        data.decode("ascii")


if __name__ == "__main__":
    unittest.main()
