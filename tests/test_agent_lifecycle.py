"""Full lifecycle of the skill with each real agent CLI, from a clean machine to a clean machine.

For one agent CLI at a time, in a throwaway home directory:

 1. install the latest release of the CLI from its official channel;
 2. install the skill with the installer a user runs (install.sh / install.ps1);
 3. check the CLI itself discovers the skill exactly once;
 4. check that every flag the pipeline passes to the CLI still exists in its --help;
 5. discover the CLI's models the way the board's Agents dialog does;
 6. use the installed skill: doctor, status, next, and assigning the CLI to every stage;
 7. upgrade (re-run the installer, from the layout older installers left behind);
 8. uninstall the skill, and check the CLI no longer discovers it;
 9. uninstall the CLI, and check doctor reports it missing with an install hint.

Nothing here signs in to an agent or makes a model call. Everything happens in a throwaway home
directory, except codex on Windows: Codex finds the home folder through the Windows profile API, so
that combination uses the real profile and runs only on CI runners.

Opt-in, because it downloads the CLIs: set ROADMAP_AGENT_LIFECYCLE to a comma-separated
list of agents (claude, codex, agy, grok) or `all`. CI runs it in .github/workflows/agents.yml.

    ROADMAP_AGENT_LIFECYCLE=codex python3 -m unittest discover -s tests -p test_agent_lifecycle.py
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from _support import IS_WINDOWS, REPO_ROOT, init_git_repo

sys.path.insert(0, str(REPO_ROOT / "plugins" / "roadmap" / "skills" / "roadmap" / "scripts"))

from roadmap_pkg import cli_models  # noqa: E402

AGENTS = ("claude", "codex", "agy", "grok")
SELECTED = os.environ.get("ROADMAP_AGENT_LIFECYCLE", "").strip().lower()
WANTED = set(AGENTS) if SELECTED == "all" else {a.strip() for a in SELECTED.split(",") if a.strip()}
PLUGIN_ID = "roadmap@roadmap-marketplace"
NPM_PACKAGES = {"claude": "@anthropic-ai/claude-code", "codex": "@openai/codex"}
INSTALL_TIMEOUT = 900
LEGACY_ROOTS = {"codex": ".codex/skills", "grok": ".grok/skills", "agy": ".gemini/antigravity-cli/skills"}


def _exe_names(name: str) -> tuple[str, ...]:
    return (f"{name}.exe", f"{name}.cmd", f"{name}.ps1", name) if IS_WINDOWS else (name,)


class Machine:
    """A throwaway user account: its own home, npm prefix and PATH, with no agent CLI on it."""

    def __init__(self, agent: str, *, real_home: bool = False) -> None:
        parent = os.environ.get("RUNNER_TEMP") or None
        self._tmp = tempfile.TemporaryDirectory(prefix=f"roadmap-{agent}-", dir=parent, ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name).resolve()
        self.real_home = real_home
        self.home = Path(os.environ["USERPROFILE"]).resolve() if real_home else self.base / "home"
        self.npm_prefix = self.base / "npm"
        self.tools = self.base / "tools"
        for d in (self.home, self.npm_prefix, self.tools):
            d.mkdir(parents=True, exist_ok=True)
        self.local_appdata = Path(os.environ["LOCALAPPDATA"]) if real_home else self.home / "AppData" / "Local"
        self.local_appdata.mkdir(parents=True, exist_ok=True)
        self.bin_dirs = [
            self.npm_prefix if IS_WINDOWS else self.npm_prefix / "bin",
            self.home / ".local" / "bin",
            self.home / ".grok" / "bin",
            self.local_appdata / "agy" / "bin",
            self.tools,
        ]
        self.env = os.environ.copy()
        if not real_home:
            self.env.update({
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "LOCALAPPDATA": str(self.local_appdata),
                "APPDATA": str(self.home / "AppData" / "Roaming"),
            })
        self.env.update({
            "ROADMAP_INSTALL_HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_DATA_HOME": str(self.home / ".local" / "share"),
            "XDG_CACHE_HOME": str(self.home / ".cache"),
            "XDG_STATE_HOME": str(self.home / ".local" / "state"),
            "NPM_CONFIG_PREFIX": str(self.npm_prefix),
            "ROADMAP_STATE_DIR": str(self.base / "roadmap-state"),
            "GIT_TERMINAL_PROMPT": "0",
            "NO_COLOR": "1",
            "CI": os.environ.get("CI", "true"),
        })
        for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "ROADMAP_AGENT_CMD", "GROK_BIN_DIR"):
            self.env.pop(key, None)
        if IS_WINDOWS and not real_home:
            drive, rest = os.path.splitdrive(str(self.home))
            self.env.update({"HOMEDRIVE": drive, "HOMEPATH": rest or "\\"})
        self.env["PATH"] = os.pathsep.join([str(d) for d in self.bin_dirs] + self._system_path())

    def _system_path(self) -> list[str]:
        """The caller's PATH without any agent CLI on it, so the CLI under test is the one we installed.

        A directory that holds an agent CLI next to node/npm (a global npm prefix) is dropped, and
        node/npm/npx are linked into a private tools directory instead.
        """
        keep: list[str] = []
        for d in os.environ.get("PATH", "").split(os.pathsep):
            if not d:
                continue
            if any((Path(d) / n).exists() for a in AGENTS for n in _exe_names(a)):
                if not IS_WINDOWS:
                    for tool in ("node", "npm", "npx"):
                        src = Path(d) / tool
                        if src.exists() and not (self.tools / tool).exists():
                            (self.tools / tool).symlink_to(src.resolve())
                continue
            keep.append(d)
        return keep

    def which(self, name: str) -> str | None:
        return shutil.which(name, path=self.env["PATH"])

    def run(self, argv: list[str], *, timeout: float = 120, check: bool = True, cwd: Path | None = None,
            env: dict | None = None) -> subprocess.CompletedProcess:
        if argv and not Path(argv[0]).is_absolute():
            found = self.which(argv[0])
            if found:
                argv = [found, *argv[1:]]
        res = subprocess.run(argv, cwd=str(cwd or self.base), env=env or self.env, stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        if check and res.returncode != 0:
            raise AssertionError(f"{argv} exited {res.returncode}\n--- stdout\n{res.stdout[-4000:]}\n"
                                 f"--- stderr\n{res.stderr[-4000:]}")
        return res

    def shell(self, script: str, *, timeout: float = INSTALL_TIMEOUT) -> subprocess.CompletedProcess:
        """Run an official one-line installer the way its docs show (bash on POSIX, PowerShell on Windows)."""
        if IS_WINDOWS:
            return self.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                            timeout=timeout)
        return self.run(["bash", "-c", script], timeout=timeout)

    def close(self) -> None:
        self._tmp.cleanup()


# --------------------------------------------------------------------------- #
# Per-agent knowledge: how to install, find, query and remove each CLI
# --------------------------------------------------------------------------- #
def install_cli(m: Machine, agent: str) -> None:
    if agent in NPM_PACKAGES:
        m.run(["npm", "install", "-g", f"{NPM_PACKAGES[agent]}@latest"], timeout=INSTALL_TIMEOUT)
    elif agent == "agy":
        m.shell("irm https://antigravity.google/cli/install.ps1 | iex" if IS_WINDOWS
                else "curl -fsSL https://antigravity.google/cli/install.sh | bash")
    elif agent == "grok":
        m.shell("irm https://x.ai/cli/install.ps1 | iex" if IS_WINDOWS
                else "curl -fsSL https://x.ai/cli/install.sh | bash")


def uninstall_cli(m: Machine, agent: str) -> None:
    if agent in NPM_PACKAGES:
        m.run(["npm", "uninstall", "-g", NPM_PACKAGES[agent]], timeout=300)
        return
    # agy and grok are single native binaries; both vendors document removal as deleting them.
    exe = m.which(agent)
    if exe:
        Path(exe).unlink()
    if agent == "grok":
        for extra in ("agent", "gork"):
            for name in _exe_names(extra):
                p = m.home / ".grok" / "bin" / name
                if p.exists() or p.is_symlink():
                    p.unlink()


def help_text(m: Machine, agent: str) -> str:
    argv = [agent, "exec", "--help"] if agent == "codex" else [agent, "--help"]
    res = m.run(argv, timeout=60, check=False)
    return res.stdout + res.stderr


def discovered_skills(m: Machine, agent: str, cwd: Path) -> list[str] | None:
    """Names of the user skills the CLI itself reports, or None where it has no offline listing."""
    if agent == "claude":
        res = m.run(["claude", "plugin", "list", "--json"], cwd=cwd, timeout=60)
        return [p["id"] for p in json.loads(res.stdout or "[]") if isinstance(p, dict) and "id" in p]
    if agent == "codex":
        res = m.run(["codex", "debug", "prompt-input"], cwd=cwd, timeout=120)
        # The model-visible prompt as JSON; its skills catalog has one "- name: ... (file: .../SKILL.md)" line each.
        text = "\n".join(_strings(json.loads(res.stdout)))
        return re.findall(r"(?m)^- ([A-Za-z0-9_.:-]+): .*\(file: [^)]*SKILL\.md\)", text)
    if agent == "grok":
        res = m.run(["grok", "inspect", "--json"], cwd=cwd, timeout=120)
        data = json.loads(res.stdout)
        return [s["name"] for s in data.get("skills", []) if s.get("source", {}).get("type") == "user"]
    return None  # agy: skills are listed only inside a signed-in session (/skills)


def discovery_roots(m: Machine, agent: str, cwd: Path) -> list[str]:
    """Where the CLI says it looked for user skills (for failure messages)."""
    if agent == "codex":
        res = m.run(["codex", "debug", "prompt-input"], cwd=cwd, timeout=120, check=False)
        try:
            text = "\n".join(_strings(json.loads(res.stdout)))
        except ValueError:
            return [res.stderr[-500:]]
        return re.findall(r"(?m)^- `r\d+` = `([^`]+)`", text)
    if agent == "grok":
        res = m.run(["grok", "inspect", "--json"], cwd=cwd, timeout=120, check=False)
        try:
            return sorted({s.get("source", {}).get("path", "") for s in json.loads(res.stdout).get("skills", [])})
        except ValueError:
            return [res.stderr[-500:]]
    return []


def _strings(obj: object):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)


def skill_dirs_agent_reads(m: Machine, agent: str) -> list[Path]:
    if agent == "claude":
        return [m.home / ".claude" / "skills"]
    if agent == "agy":
        return [m.home / ".agents" / "skills", m.home / ".gemini" / "config" / "skills",
                m.home / ".gemini" / "antigravity-cli" / "skills"]
    return [m.home / ".agents" / "skills", m.home / LEGACY_ROOTS[agent]]


# --------------------------------------------------------------------------- #
# The lifecycle
# --------------------------------------------------------------------------- #
class _AgentLifecycle:
    agent = ""

    def setUp(self) -> None:
        # Codex on Windows finds the home folder through the Windows profile API and ignores
        # USERPROFILE, so it never looks in a throwaway home. There the lifecycle has to use the real
        # profile, which is only acceptable on a disposable CI runner.
        real_home = IS_WINDOWS and self.agent == "codex"
        if real_home and os.environ.get("GITHUB_ACTIONS") != "true":
            self.skipTest("codex on Windows reads the real profile folder; this runs only on CI runners")
        self.m = Machine(self.agent, real_home=real_home)
        self.addCleanup(self.m.close)
        if real_home:
            leftovers = [d for d in skill_dirs_agent_reads(self.m, self.agent) if (d / "roadmap").exists()]
            self.assertEqual(leftovers, [], "the runner's profile already has a /roadmap skill")
        self.repo = self.m.base / "demo"
        init_git_repo(self.repo)
        (self.repo / "ROADMAP.md").write_text(
            "# Roadmap\n\n## Now\n- [ ] DM-02 Second [depends: DM-01]\n- [ ] DM-01 First\n", encoding="utf-8")

    # -- helpers ------------------------------------------------------------ #
    def installer(self, *args: str) -> str:
        if IS_WINDOWS:
            ps_args = [{"--uninstall": "-Uninstall"}.get(a, a) for a in args if a != "--copy"]
            res = self.m.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                              str(REPO_ROOT / "install.ps1"), *ps_args], timeout=600)
        else:
            res = self.m.run(["bash", str(REPO_ROOT / "install.sh"), *args], timeout=600)
        return res.stdout

    def installed_skill_dir(self) -> Path:
        if self.agent == "claude":
            res = self.m.run(["claude", "plugin", "list", "--json"], timeout=60)
            entry = next(p for p in json.loads(res.stdout) if p.get("id") == PLUGIN_ID)
            return Path(entry["installPath"]) / "skills" / "roadmap"
        return self.m.home / ".agents" / "skills" / "roadmap"

    def skill(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        script = self.installed_skill_dir() / "scripts" / "roadmap.py"
        return self.m.run([sys.executable, str(script), *args], cwd=self.repo, timeout=120, check=check)

    def doctor(self) -> dict[str, dict]:
        res = self.m.run([sys.executable, str(REPO_ROOT / "plugins" / "roadmap" / "skills" / "roadmap" / "scripts"
                                              / "roadmap.py"), "doctor", "--json"], timeout=120, check=False)
        return {c["name"]: c for c in json.loads(res.stdout)["checks"]}

    def assert_discovered(self, count: int) -> None:
        names = discovered_skills(self.m, self.agent, self.repo)
        if names is None:
            # No offline listing: count the copies in every root the CLI reads instead.
            copies = [d for d in skill_dirs_agent_reads(self.m, self.agent) if (d / "roadmap" / "SKILL.md").exists()]
            self.assertEqual(len(copies), count, copies)
            return
        if self.agent == "claude":
            self.assertEqual(names.count(PLUGIN_ID), count, names)
            stray = self.m.home / ".claude" / "skills" / "roadmap"
            self.assertFalse(stray.exists(), "a ~/.claude/skills copy next to the plugin lists /roadmap twice")
            return
        where = discovery_roots(self.m, self.agent, self.repo)
        self.assertEqual(names.count("roadmap"), count, f"{names}\nroots the CLI searched: {where}")
        self.assertEqual(names.count("roadmap-audit"), count, f"{names}\nroots the CLI searched: {where}")

    # -- the test ------------------------------------------------------------ #
    def test_lifecycle(self) -> None:
        agent, m = self.agent, self.m
        self.assertIsNone(m.which(agent), f"{agent} must not be on PATH before the test installs it")

        with self.subTest("1. install the latest CLI"):
            install_cli(m, agent)
            exe = m.which(agent)
            self.assertIsNotNone(exe, f"{agent} not on PATH after its official installer")
            self.assertTrue(Path(exe).resolve().is_relative_to(m.base), f"{exe} is not the copy we installed")
            version = m.run([agent, "--version"], timeout=60)
            self.assertRegex(version.stdout + version.stderr, r"\d+\.\d+")
            print(f"\n[{agent}] {(version.stdout or version.stderr).strip()}", file=sys.stderr)
            self.assertTrue(self.doctor()[f"agent:{agent}"]["ok"])

        with self.subTest("2. install the skill"):
            out = self.installer("--copy")
            self.assertNotIn("[legacy]", out)

        with self.subTest("3. the CLI discovers the skill exactly once"):
            self.assert_discovered(1)

        with self.subTest("3b. still exactly once with other agent CLIs on the same machine"):
            for d in (".codex", ".agents", ".grok", ".gemini/antigravity-cli"):
                (m.home / d).mkdir(parents=True, exist_ok=True)
            self.installer("--copy")
            self.assert_discovered(1)

        with self.subTest("4. every flag the pipeline passes still exists"):
            env_path = os.environ.get("PATH", "")
            os.environ["PATH"] = m.env["PATH"]
            try:
                cmd = cli_models.command_for_cli(agent, "PROMPT", "some-model@high", disable_skills=True,
                                                 extra_dirs=[m.base])
            finally:
                os.environ["PATH"] = env_path
            self.assertIsNotNone(cmd)
            flags = sorted({a for a in cmd[1] if a.startswith("-")})
            text = help_text(m, agent)
            missing = [f for f in flags if not re.search(rf"(?<![\w-]){re.escape(f)}(?![\w-])", text)]
            self.assertEqual(missing, [], f"{agent} --help no longer lists {missing}; the pipeline would fail")

        with self.subTest("5. model discovery works on a fresh install"):
            started = time.monotonic()
            res = m.run([sys.executable, "-c", (
                "import json, sys; sys.path.insert(0, sys.argv[1]);"
                "from roadmap_pkg import cli_models;"
                f"print(json.dumps(cli_models.discover_models_for_cli({agent!r}, force_refresh=True)))"),
                str(self.installed_skill_dir() / "scripts")], timeout=120)
            models = json.loads(res.stdout)
            self.assertLess(time.monotonic() - started, 60, "model discovery must not stall the Agents dialog")
            if agent == "agy":
                self.assertIsInstance(models, list)  # agy lists models only after sign-in
            else:
                self.assertTrue(models, f"no {agent} models discovered on a fresh install")

        with self.subTest("6. use the installed skill"):
            self.skill("doctor")
            status = self.skill("status", "ROADMAP.md").stdout
            self.assertRegex(status, r"#1 +DM-01")
            self.skill("next", "ROADMAP.md")
            self.assertIn("[~] DM-01", (self.repo / "ROADMAP.md").read_text(encoding="utf-8"))
            roles = self.skill("agents", "ROADMAP.md", "--planner", agent, "--builder", agent, "--tester", agent).stdout
            self.assertIn(f"planner={agent}  builder={agent}  tester={agent}", roles)
            self.assertRegex(roles, rf"Detected CLIs: .*\b{agent}\b")
            self.skill("stop-server", "ROADMAP.md", check=False)

        with self.subTest("7. upgrade, including from the layout older installers left"):
            if agent in LEGACY_ROOTS:
                legacy = m.home / LEGACY_ROOTS[agent] / "roadmap"
                shutil.copytree(self.installed_skill_dir(), legacy)
            if agent == "claude":
                m.run(["claude", "plugin", "marketplace", "update", "roadmap-marketplace"], timeout=120)
                m.run(["claude", "plugin", "update", PLUGIN_ID], timeout=120)
            self.installer("--copy")
            self.assert_discovered(1)

        with self.subTest("8. uninstall the skill"):
            self.installer("--uninstall")
            self.assert_discovered(0)

        with self.subTest("9. uninstall the CLI"):
            uninstall_cli(m, agent)
            self.assertIsNone(m.which(agent), f"{agent} still on PATH after uninstall")
            check = self.doctor()[f"agent:{agent}"]
            self.assertFalse(check["ok"])
            self.assertTrue(check["recommend"] or check["fix"] or check["detail"], check)


for _agent in AGENTS:
    _cls = type(f"{_agent.capitalize()}LifecycleTests", (_AgentLifecycle, unittest.TestCase), {"agent": _agent})
    _cls = unittest.skipUnless(_agent in WANTED, f"set ROADMAP_AGENT_LIFECYCLE={_agent} (downloads the CLI)")(_cls)
    globals()[_cls.__name__] = _cls
del _agent, _cls


if __name__ == "__main__":
    unittest.main()
