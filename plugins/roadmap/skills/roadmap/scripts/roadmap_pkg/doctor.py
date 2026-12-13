"""`roadmap.py doctor`: detect prerequisites and recommend OS-appropriate installs.

Detects the operating system (and Linux distribution), the package managers that
are present, and each prerequisite of the skill. For anything missing it
recommends commands for the platform's prevailing package manager:

* macOS:   Homebrew
* Linux:   apt (Debian/Ubuntu), dnf/yum (Fedora/RHEL), pacman (Arch),
           zypper (openSUSE/SLES), apk (Alpine)
* Windows: WinGet, then Scoop, then Chocolatey

Nothing is installed unless `--fix` is passed, and even then every command is
confirmed interactively unless `--yes` is given. Stdlib only.
"""

from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .cli_models import which_safe

MIN_PYTHON = (3, 13)
MIN_GIT = (2, 20)
# Oldest Node.js line still in upstream support (N-2 even releases: 22, 24, 26).
MIN_NODE = (22,)
AGENT_CLIS = ("claude", "codex", "agy", "grok")

# Prevailing package manager per platform, in preference order.
MANAGER_PREFERENCE = {
    "macos": ["brew"],
    "windows": ["winget", "scoop", "choco"],
    "linux": ["apt", "dnf", "yum", "pacman", "zypper", "apk"],
}
MANAGER_EXECUTABLES = {
    "brew": "brew",
    "apt": "apt-get",
    "dnf": "dnf",
    "yum": "yum",
    "pacman": "pacman",
    "zypper": "zypper",
    "apk": "apk",
    "winget": "winget",
    "scoop": "scoop",
    "choco": "choco",
}
# /etc/os-release ID / ID_LIKE -> package manager.
DISTRO_MANAGERS = {
    "debian": "apt", "ubuntu": "apt", "linuxmint": "apt", "pop": "apt", "raspbian": "apt", "kali": "apt",
    "fedora": "dnf", "rhel": "dnf", "centos": "dnf", "rocky": "dnf", "almalinux": "dnf", "amzn": "dnf", "ol": "dnf",
    "arch": "pacman", "manjaro": "pacman", "endeavouros": "pacman",
    "opensuse": "zypper", "opensuse-leap": "zypper", "opensuse-tumbleweed": "zypper", "sles": "zypper", "suse": "zypper",
    "alpine": "apk",
}

# Package names per manager for each installable prerequisite.
PACKAGES: dict[str, dict[str, str]] = {
    "python": {
        "brew": "python@3.15", "apt": "python3", "dnf": "python3", "yum": "python3", "pacman": "python",
        "zypper": "python3", "apk": "python3", "winget": "Python.Python.3.15", "scoop": "python", "choco": "python",
    },
    "git": {
        "brew": "git", "apt": "git", "dnf": "git", "yum": "git", "pacman": "git",
        "zypper": "git", "apk": "git", "winget": "Git.Git", "scoop": "git", "choco": "git",
    },
    "node": {
        "brew": "node", "apt": "nodejs npm", "dnf": "nodejs npm", "yum": "nodejs npm", "pacman": "nodejs npm",
        "zypper": "nodejs npm", "apk": "nodejs npm", "winget": "OpenJS.NodeJS.LTS", "scoop": "nodejs-lts",
        "choco": "nodejs-lts",
    },
}

# How to get a package manager when none is present.
MANAGER_BOOTSTRAP = {
    "brew": '/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"',
    "winget": "Install 'App Installer' from the Microsoft Store (ships WinGet): https://aka.ms/getwinget",
    "scoop": "irm get.scoop.sh | iex",
    "choco": "https://chocolatey.org/install",
}

# Agent CLIs: official installers first, npm as the cross-platform fallback.
AGENT_INSTALL = {
    "claude": {
        "posix": "curl -fsSL https://claude.ai/install.sh | bash",
        "windows": "irm https://claude.ai/install.ps1 | iex",
        "npm": "npm install -g @anthropic-ai/claude-code",
        "docs": "https://code.claude.com/docs/en/setup",
    },
    "codex": {"npm": "npm install -g @openai/codex", "docs": "https://github.com/openai/codex"},
    "agy": {"docs": "https://antigravity.google"},
    "grok": {"docs": "https://docs.x.ai"},
}


@dataclass
class PlatformInfo:
    os: str  # macos | linux | windows | other
    arch: str
    release: str
    distro_id: str = ""
    distro_like: list[str] = field(default_factory=list)
    distro_name: str = ""
    is_wsl: bool = False


@dataclass
class Check:
    name: str
    required: bool
    ok: bool
    found: str  # version / path / "missing"
    detail: str = ""
    recommend: list[str] = field(default_factory=list)  # human-readable commands
    fix: list[list[str]] = field(default_factory=list)  # argv lists runnable by --fix


# --------------------------------------------------------------------------- #
# Detection
# --------------------------------------------------------------------------- #
def parse_os_release(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r'^([A-Z_]+)=(.*)$', line.strip())
        if m:
            out[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return out


def detect_platform(
    sys_platform: str | None = None,
    os_release_text: str | None = None,
) -> PlatformInfo:
    plat = sys_platform or sys.platform
    arch = platform.machine() or "unknown"
    release = platform.release() or ""
    if plat == "darwin":
        return PlatformInfo("macos", arch, platform.mac_ver()[0] or release)
    if plat in ("win32", "cygwin", "msys"):
        return PlatformInfo("windows", arch, platform.version() or release)
    if plat.startswith("linux"):
        if os_release_text is None:
            for p in ("/etc/os-release", "/usr/lib/os-release"):
                try:
                    os_release_text = Path(p).read_text(encoding="utf-8")
                    break
                except OSError:
                    continue
        data = parse_os_release(os_release_text or "")
        is_wsl = "microsoft" in release.lower() or bool(os.environ.get("WSL_DISTRO_NAME"))
        return PlatformInfo(
            "linux", arch, release,
            distro_id=data.get("ID", "").lower(),
            distro_like=data.get("ID_LIKE", "").lower().split(),
            distro_name=data.get("PRETTY_NAME", data.get("NAME", "")),
            is_wsl=is_wsl,
        )
    return PlatformInfo("other", arch, release)


def available_managers(info: PlatformInfo, which=which_safe) -> list[str]:
    return [m for m in MANAGER_PREFERENCE.get(info.os, []) if which(MANAGER_EXECUTABLES[m])]


def preferred_manager(info: PlatformInfo, present: list[str]) -> str | None:
    """The package manager we recommend: the distro's native one if present, else the first present."""
    if info.os == "linux":
        for key in [info.distro_id, *info.distro_like]:
            native = DISTRO_MANAGERS.get(key)
            if native == "dnf" and "dnf" not in present and "yum" in present:
                native = "yum"
            if native and native in present:
                return native
    for m in MANAGER_PREFERENCE.get(info.os, []):
        if m in present:
            return m
    return None


def native_manager_for(info: PlatformInfo) -> str | None:
    """The manager a platform *should* have, even if it is not installed yet."""
    if info.os == "macos":
        return "brew"
    if info.os == "windows":
        return "winget"
    if info.os == "linux":
        for key in [info.distro_id, *info.distro_like]:
            if key in DISTRO_MANAGERS:
                return DISTRO_MANAGERS[key]
    return None


def _version_tuple(text: str) -> tuple[int, ...]:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(g) for g in m.groups() if g is not None) if m else ()


def _run_version(argv: list[str], timeout: float = 15) -> str:
    try:
        res = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                             encoding="utf-8", errors="replace")
        return (res.stdout or res.stderr or "").strip().splitlines()[0] if (res.stdout or res.stderr) else ""
    except (OSError, subprocess.SubprocessError):
        return ""


# --------------------------------------------------------------------------- #
# Recommendations
# --------------------------------------------------------------------------- #
def _needs_sudo(manager: str, info: PlatformInfo) -> bool:
    if info.os != "linux" or manager not in ("apt", "dnf", "yum", "pacman", "zypper", "apk"):
        return False
    geteuid = getattr(os, "geteuid", None)
    return geteuid is not None and geteuid() != 0


def install_argv(manager: str, package: str, info: PlatformInfo) -> list[list[str]]:
    pkgs = package.split()
    sudo = ["sudo"] if _needs_sudo(manager, info) else []
    if manager == "brew":
        return [["brew", "install", *pkgs]]
    if manager == "apt":
        return [[*sudo, "apt-get", "update"], [*sudo, "apt-get", "install", "-y", *pkgs]]
    if manager in ("dnf", "yum"):
        return [[*sudo, manager, "install", "-y", *pkgs]]
    if manager == "pacman":
        return [[*sudo, "pacman", "-S", "--needed", "--noconfirm", *pkgs]]
    if manager == "zypper":
        return [[*sudo, "zypper", "--non-interactive", "install", *pkgs]]
    if manager == "apk":
        return [[*sudo, "apk", "add", *pkgs]]
    if manager == "winget":
        return [["winget", "install", "--id", p, "--exact", "--silent",
                 "--accept-package-agreements", "--accept-source-agreements"] for p in pkgs]
    if manager == "scoop":
        return [["scoop", "install", *pkgs]]
    if manager == "choco":
        return [["choco", "install", "-y", *pkgs]]
    return []


def _fmt(argv: list[str]) -> str:
    return " ".join(a if re.match(r"^[\w@%+=:,./-]+$", a) else f'"{a}"' for a in argv)


def recommend_package(tool: str, info: PlatformInfo, present: list[str]) -> tuple[list[str], list[list[str]]]:
    mgr = preferred_manager(info, present)
    if mgr:
        argvs = install_argv(mgr, PACKAGES[tool][mgr], info)
        return [_fmt(a) for a in argvs], argvs
    native = native_manager_for(info)
    hints: list[str] = []
    if native and native in MANAGER_BOOTSTRAP:
        hints.append(f"Install {native} first: {MANAGER_BOOTSTRAP[native]}")
        hints.extend(_fmt(a) for a in install_argv(native, PACKAGES[tool][native], info))
    elif native:
        hints.extend(_fmt(a) for a in install_argv(native, PACKAGES[tool][native], info))
    else:
        hints.append(f"Install {tool} from its official website for your platform.")
    return hints, []


def recommend_agent(cli: str, info: PlatformInfo, has_npm: bool) -> tuple[list[str], list[list[str]]]:
    spec = AGENT_INSTALL[cli]
    hints: list[str] = []
    fix: list[list[str]] = []
    if cli == "claude":
        hints.append(spec["windows"] if info.os == "windows" else spec["posix"])
    if "npm" in spec:
        hints.append(spec["npm"] + ("" if has_npm else "   (requires Node.js/npm)"))
        if has_npm:
            fix.append(spec["npm"].split())
    hints.append(f"Docs: {spec['docs']}")
    return hints, fix


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #
def run_checks(info: PlatformInfo | None = None, which=which_safe, version_of=_run_version,
               py_version: tuple[int, ...] | None = None) -> tuple[PlatformInfo, list[str], list[Check]]:
    info = info or detect_platform()
    present = available_managers(info, which)
    checks: list[Check] = []

    pv = py_version or tuple(sys.version_info[:3])
    py_ok = tuple(pv[:2]) >= MIN_PYTHON
    rec, fix = ([], []) if py_ok else recommend_package("python", info, present)
    checks.append(Check(
        "python", True, py_ok, ".".join(map(str, pv)),
        detail=f"requires {'.'.join(map(str, MIN_PYTHON))}+ (stdlib only, no pip packages)",
        recommend=rec, fix=fix,
    ))

    git_path = which("git")
    git_ver = _version_tuple(version_of([git_path, "--version"])) if git_path else ()
    git_ok = bool(git_path) and git_ver >= MIN_GIT
    rec, fix = ([], []) if git_ok else recommend_package("git", info, present)
    checks.append(Check(
        "git", True, git_ok, ".".join(map(str, git_ver)) if git_ver else ("missing" if not git_path else "unknown"),
        detail=f"requires {'.'.join(map(str, MIN_GIT))}+ (worktrees, history, commits view)",
        recommend=rec, fix=fix,
    ))

    agents = [c for c in AGENT_CLIS if which(c)]
    node_path = which("node")
    npm_path = which("npm")
    rec, fix = ([], []) if agents else recommend_agent("claude", info, bool(npm_path))
    checks.append(Check(
        "agent-cli", False, bool(agents), ", ".join(agents) if agents else "missing",
        detail="at least one of claude, codex, agy, grok for Auto-Start, Run Ticket, and Audit Repo",
        recommend=rec, fix=fix,
    ))
    for cli in AGENT_CLIS:
        found = which(cli)
        rec, fix = ([], []) if found else recommend_agent(cli, info, bool(npm_path))
        checks.append(Check(f"agent:{cli}", False, bool(found), found or "missing", recommend=rec, fix=[]))

    node_ver = version_of([node_path, "--version"]) if node_path else ""
    node_ok = bool(node_path) and _version_tuple(node_ver)[:1] >= MIN_NODE
    rec, fix = ([], []) if node_ok else recommend_package("node", info, present)
    checks.append(Check(
        "node", False, node_ok, node_ver or "missing",
        detail=f"requires {MIN_NODE[0]}+ (only needed to install agent CLIs with npm)", recommend=rec, fix=fix,
    ))

    if info.os == "linux" and not info.is_wsl:
        opener = which("xdg-open")
        rec, fix = ([], []) if opener else (["Install xdg-utils, or open the printed http://127.0.0.1 URL manually."], [])
        checks.append(Check("browser-opener", False, bool(opener), opener or "missing",
                            detail="used by `board --open`", recommend=rec))
    return info, present, checks


# --------------------------------------------------------------------------- #
# CLI entrypoint
# --------------------------------------------------------------------------- #
def _report(info: PlatformInfo, present: list[str], checks: list[Check]) -> str:
    plat = {"macos": "macOS", "linux": "Linux", "windows": "Windows"}.get(info.os, info.os)
    distro = f" - {info.distro_name}" if info.distro_name else ""
    wsl = " (WSL)" if info.is_wsl else ""
    mgr = preferred_manager(info, present)
    lines = [
        "Roadmap doctor",
        f"  Platform:         {plat}{wsl} {info.release} ({info.arch}){distro}",
        f"  Package managers: {', '.join(present) if present else 'none found'}"
        + (f"  -> using {mgr}" if mgr else (f"  -> recommended: {native_manager_for(info)}" if native_manager_for(info) else "")),
        "",
    ]
    for c in checks:
        if c.name.startswith("agent:") and c.ok is False and any(x.name == "agent-cli" and x.ok for x in checks):
            continue  # one agent CLI is enough; don't nag about the others
        mark = "OK " if c.ok else ("ERR" if c.required else "-- ")
        tag = "required" if c.required else "optional"
        lines.append(f"  [{mark}] {c.name:<16} {c.found}  ({tag}{'; ' + c.detail if c.detail else ''})")
        if not c.ok:
            for r in c.recommend:
                lines.append(f"          $ {r}" if not r.startswith(("Docs:", "Install ")) else f"          {r}")
    missing = [c for c in checks if c.required and not c.ok]
    lines.append("")
    lines.append("All required prerequisites are installed." if not missing
                 else f"Missing required prerequisites: {', '.join(c.name for c in missing)}. Run the commands above, "
                      "or re-run with --fix to install them.")
    return "\n".join(lines)


def run_doctor(*, as_json: bool = False, fix: bool = False, assume_yes: bool = False,
               input_fn=input, runner=subprocess.run, out=None) -> int:
    out = out or sys.stdout
    info, present, checks = run_checks()
    missing_required = [c for c in checks if c.required and not c.ok]
    if as_json:
        print(json.dumps({
            "platform": asdict(info),
            "package_managers": present,
            "preferred_manager": preferred_manager(info, present),
            "checks": [asdict(c) for c in checks],
            "ok": not missing_required,
        }, indent=2), file=out)
    else:
        print(_report(info, present, checks), file=out)

    if fix:
        todo = [c for c in checks if not c.ok and c.fix and (c.required or c.name in ("agent-cli", "node"))]
        if not todo:
            print("\nNothing to install automatically.", file=out)
        for c in todo:
            for argv in c.fix:
                cmd = _fmt(argv)
                if not assume_yes:
                    try:
                        ans = input_fn(f"Run `{cmd}`? [y/N] ").strip().lower()
                    except EOFError:  # non-interactive (e.g. run by an agent): never assume yes
                        ans = "n"
                    if ans not in ("y", "yes"):
                        print(f"  skipped: {cmd}", file=out)
                        continue
                print(f"  running: {cmd}", file=out)
                exec_argv = list(argv)
                if runner is subprocess.run and exec_argv and not Path(exec_argv[0]).is_absolute():
                    resolved_bin = which_safe(exec_argv[0])
                    if not resolved_bin:
                        print(f"  failed: executable not found on system PATH: {exec_argv[0]}", file=out)
                        return 1
                    exec_argv[0] = resolved_bin
                try:
                    rc = runner(exec_argv).returncode
                except OSError as exc:
                    print(f"  failed: {exc}", file=out)
                    rc = 1
                if rc != 0:
                    print(f"  command exited {rc}; stopping.", file=out)
                    return 1
        if todo:
            _, _, checks = run_checks()
            missing_required = [c for c in checks if c.required and not c.ok]
    return 1 if missing_required else 0
