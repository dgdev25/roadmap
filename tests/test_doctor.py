"""Tests for `roadmap.py doctor` (prerequisite detection + OS-aware install advice).

Platform detection, package-manager choice, and recommendations are exercised for
every supported OS/distro with simulated environments, so each CI runner covers all
platforms, plus one real (unmocked) run on the runner's own OS.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import unittest
from types import SimpleNamespace

from _support import SCRIPT_PATH, SKILL_DIR

sys.path.insert(0, str(SKILL_DIR / "scripts"))
from roadmap_pkg import doctor  # noqa: E402

UBUNTU = 'NAME="Ubuntu"\nID=ubuntu\nID_LIKE=debian\nPRETTY_NAME="Ubuntu 26.04 LTS"\n'
FEDORA = 'NAME="Fedora Linux"\nID=fedora\nPRETTY_NAME="Fedora Linux 45"\n'
ROCKY = 'ID="rocky"\nID_LIKE="rhel centos fedora"\nPRETTY_NAME="Rocky Linux 10"\n'
ARCH = "ID=arch\nPRETTY_NAME=\"Arch Linux\"\n"
OPENSUSE = 'ID="opensuse-tumbleweed"\nID_LIKE="opensuse suse"\nPRETTY_NAME="openSUSE Tumbleweed"\n'
ALPINE = "ID=alpine\nPRETTY_NAME=\"Alpine Linux v3.23\"\n"
MINT = "ID=linuxmint\nID_LIKE=\"ubuntu debian\"\nPRETTY_NAME=\"Linux Mint 23\"\n"


def fake_which(present: set[str]):
    return lambda name: f"/fake/bin/{name}" if name in present else None


def fake_version(mapping: dict[str, str]):
    def _v(argv):
        name = argv[0].rsplit("/", 1)[-1]
        return mapping.get(name, "")
    return _v


class PlatformDetectionTests(unittest.TestCase):
    def test_os_release_parsing(self) -> None:
        data = doctor.parse_os_release(ROCKY)
        self.assertEqual(data["ID"], "rocky")
        self.assertEqual(data["ID_LIKE"], "rhel centos fedora")

    def test_detects_each_os(self) -> None:
        self.assertEqual(doctor.detect_platform("darwin").os, "macos")
        self.assertEqual(doctor.detect_platform("win32").os, "windows")
        info = doctor.detect_platform("linux", UBUNTU)
        self.assertEqual((info.os, info.distro_id, info.distro_like), ("linux", "ubuntu", ["debian"]))
        self.assertEqual(doctor.detect_platform("freebsd14").os, "other")

    def test_real_platform_detection_runs(self) -> None:
        info = doctor.detect_platform()
        self.assertIn(info.os, {"macos", "linux", "windows", "other"})
        expected = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux" if sys.platform.startswith("linux") else "other")
        self.assertEqual(info.os, expected)


class ManagerSelectionTests(unittest.TestCase):
    CASES = [
        ("darwin", None, {"brew"}, "brew"),
        ("win32", None, {"winget", "scoop", "choco"}, "winget"),
        ("win32", None, {"scoop", "choco"}, "scoop"),
        ("win32", None, {"choco"}, "choco"),
        ("linux", UBUNTU, {"apt-get"}, "apt"),
        ("linux", MINT, {"apt-get"}, "apt"),
        ("linux", FEDORA, {"dnf"}, "dnf"),
        ("linux", ROCKY, {"yum"}, "yum"),
        ("linux", ARCH, {"pacman"}, "pacman"),
        ("linux", OPENSUSE, {"zypper"}, "zypper"),
        ("linux", ALPINE, {"apk"}, "apk"),
        # A foreign manager (Homebrew on Linux) only wins when the native one is absent.
        ("linux", UBUNTU, {"apt-get", "brew"}, "apt"),
    ]

    def test_prevailing_manager_per_platform(self) -> None:
        for plat, osr, present_bins, expected in self.CASES:
            with self.subTest(platform=plat, distro=(osr or "").split("\n")[0], present=present_bins):
                info = doctor.detect_platform(plat, osr)
                present = doctor.available_managers(info, fake_which(present_bins))
                self.assertEqual(doctor.preferred_manager(info, present), expected)

    def test_native_manager_even_when_absent(self) -> None:
        self.assertEqual(doctor.native_manager_for(doctor.detect_platform("darwin")), "brew")
        self.assertEqual(doctor.native_manager_for(doctor.detect_platform("win32")), "winget")
        self.assertEqual(doctor.native_manager_for(doctor.detect_platform("linux", ALPINE)), "apk")
        self.assertIsNone(doctor.native_manager_for(doctor.detect_platform("linux", "ID=weird\n")))


class RecommendationTests(unittest.TestCase):
    def checks_for(self, plat, osr, bins, versions=None, py=(3, 15, 3)):
        info = doctor.detect_platform(plat, osr)
        _, present, checks = doctor.run_checks(info, which=fake_which(bins),
                                               version_of=fake_version(versions or {}), py_version=py)
        return present, {c.name: c for c in checks}

    def test_all_present_is_healthy(self) -> None:
        _, checks = self.checks_for("darwin", None, {"brew", "git", "claude", "node"},
                                    {"git": "git version 2.52.0", "node": "v26.15.0"})
        self.assertTrue(all(c.ok for c in checks.values() if c.required))
        self.assertTrue(checks["agent-cli"].ok)
        self.assertEqual(checks["git"].found, "2.52.0")

    def test_missing_git_on_macos_uses_homebrew(self) -> None:
        _, checks = self.checks_for("darwin", None, {"brew"})
        self.assertFalse(checks["git"].ok)
        self.assertEqual(checks["git"].fix, [["brew", "install", "git"]])

    def test_missing_git_on_macos_without_brew_bootstraps_it(self) -> None:
        _, checks = self.checks_for("darwin", None, set())
        self.assertTrue(any("Homebrew/install" in r for r in checks["git"].recommend))
        self.assertEqual(checks["git"].fix, [], "never auto-run a curl|bash bootstrap")

    def test_linux_recommendations_per_distro(self) -> None:
        expect = {
            UBUNTU: ("apt-get", ["apt-get", "install", "-y", "git"]),
            FEDORA: ("dnf", ["dnf", "install", "-y", "git"]),
            ARCH: ("pacman", ["pacman", "-S", "--needed", "--noconfirm", "git"]),
            OPENSUSE: ("zypper", ["zypper", "--non-interactive", "install", "git"]),
            ALPINE: ("apk", ["apk", "add", "git"]),
        }
        for osr, (binary, tail) in expect.items():
            with self.subTest(distro=osr.split("\n")[0]):
                _, checks = self.checks_for("linux", osr, {binary})
                last = checks["git"].fix[-1]
                self.assertEqual([a for a in last if a != "sudo"], tail)

    def test_apt_runs_update_first(self) -> None:
        _, checks = self.checks_for("linux", UBUNTU, {"apt-get"})
        cmds = [[a for a in argv if a != "sudo"] for argv in checks["git"].fix]
        self.assertEqual(cmds[0], ["apt-get", "update"])

    def test_windows_winget_scoop_choco(self) -> None:
        for bins, expected in (
            ({"winget"}, ["winget", "install", "--id", "Git.Git", "--exact"]),
            ({"scoop"}, ["scoop", "install", "git"]),
            ({"choco"}, ["choco", "install", "-y", "git"]),
        ):
            with self.subTest(managers=bins):
                _, checks = self.checks_for("win32", None, bins)
                self.assertEqual(checks["git"].fix[0][: len(expected)], expected)
        _, checks = self.checks_for("win32", None, set())
        self.assertTrue(any("getwinget" in r for r in checks["git"].recommend))

    def test_old_python_and_git_are_flagged(self) -> None:
        _, checks = self.checks_for("linux", UBUNTU, {"apt-get", "git"}, {"git": "git version 2.17.1"}, py=(3, 9, 18))
        self.assertFalse(checks["python"].ok)
        self.assertFalse(checks["git"].ok)
        self.assertIn(["apt-get", "install", "-y", "python3"], [[a for a in f if a != "sudo"] for f in checks["python"].fix])

    def test_node_minimum_is_enforced(self) -> None:
        for version, ok in (("v26.15.0", True), ("v22.0.0", True), ("v20.19.1", False), ("v18.20.8", False)):
            with self.subTest(node=version):
                _, checks = self.checks_for("darwin", None, {"brew", "git", "node"},
                                            {"git": "git version 2.52.0", "node": version})
                self.assertEqual(checks["node"].ok, ok)
                self.assertFalse(checks["node"].required)
                if not ok:
                    self.assertEqual(checks["node"].fix, [["brew", "install", "node"]])
        self.assertEqual(doctor.MIN_NODE, (22,))
        self.assertEqual(doctor.MIN_PYTHON, (3, 13))

    def test_agent_cli_recommendations(self) -> None:
        _, checks = self.checks_for("darwin", None, {"brew", "git", "npm", "node"}, {"git": "git version 2.52.0"})
        agent = checks["agent-cli"]
        self.assertFalse(agent.ok)
        self.assertFalse(agent.required, "agent CLIs are optional: the board works without them")
        self.assertTrue(any("claude.ai/install.sh" in r for r in agent.recommend))
        self.assertIn(["npm", "install", "-g", "@anthropic-ai/claude-code"], agent.fix)
        _, wchecks = self.checks_for("win32", None, {"winget", "git"}, {"git": "git version 2.52.0"})
        self.assertTrue(any("install.ps1" in r for r in wchecks["agent-cli"].recommend))
        self.assertEqual(wchecks["agent-cli"].fix, [], "no npm -> nothing safe to run automatically")


class DoctorCliTests(unittest.TestCase):
    def test_real_doctor_json_on_this_runner(self) -> None:
        res = subprocess.run([sys.executable, str(SCRIPT_PATH), "doctor", "--json"], capture_output=True,
                             text=True, encoding="utf-8", timeout=120)
        data = json.loads(res.stdout)
        self.assertEqual(res.returncode, 0 if data["ok"] else 1)
        names = {c["name"] for c in data["checks"]}
        self.assertTrue({"python", "git", "agent-cli", "node"} <= names)
        py = next(c for c in data["checks"] if c["name"] == "python")
        self.assertTrue(py["ok"])
        self.assertTrue(data["ok"], "CI runners have python and git, so doctor must pass")

    def test_human_report_works_without_roadmap_file(self) -> None:
        res = subprocess.run([sys.executable, str(SCRIPT_PATH), "doctor"], capture_output=True, text=True,
                             encoding="utf-8", timeout=120, cwd=str(SKILL_DIR.parent))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("Roadmap doctor", res.stdout)
        res.stdout.encode("ascii")  # safe for legacy Windows consoles

    def test_fix_prompts_and_runs_only_confirmed_commands(self) -> None:
        info = doctor.detect_platform("darwin")
        calls: list[list[str]] = []
        real_run_checks = doctor.run_checks

        def fake_checks(*_a, **_k):
            _, present, checks = real_run_checks(info, which=fake_which({"brew"}),
                                                   version_of=fake_version({}), py_version=(3, 15, 0))
            return info, present, checks

        answers = iter(["y", "n", "n"])
        out = io.StringIO()
        orig = doctor.run_checks
        doctor.run_checks = fake_checks
        try:
            rc = doctor.run_doctor(fix=True, input_fn=lambda _p: next(answers, "n"),
                                   runner=lambda argv: (calls.append(argv), SimpleNamespace(returncode=0))[1], out=out)
        finally:
            doctor.run_checks = orig
        self.assertEqual(calls, [["brew", "install", "git"]])
        self.assertEqual(rc, 1, "git is still missing in the simulated world")
        self.assertIn("skipped", out.getvalue())

    def test_fix_never_assumes_yes_without_a_tty(self) -> None:
        info = doctor.detect_platform("darwin")
        orig = doctor.run_checks
        doctor.run_checks = lambda *_a, **_k: orig(info, which=fake_which({"brew"}),
                                                   version_of=fake_version({}), py_version=(3, 15, 0))
        calls: list[list[str]] = []

        def no_tty(_prompt):
            raise EOFError

        try:
            doctor.run_doctor(fix=True, input_fn=no_tty, out=io.StringIO(),
                              runner=lambda argv: (calls.append(argv), SimpleNamespace(returncode=0))[1])
        finally:
            doctor.run_checks = orig
        self.assertEqual(calls, [])

    def test_fix_yes_stops_on_failure(self) -> None:
        info = doctor.detect_platform("linux", UBUNTU)
        orig = doctor.run_checks
        doctor.run_checks = lambda *_a, **_k: orig(info, which=fake_which({"apt-get"}),
                                                   version_of=fake_version({}), py_version=(3, 15, 0))
        calls: list[list[str]] = []
        try:
            rc = doctor.run_doctor(fix=True, assume_yes=True, out=io.StringIO(),
                                   runner=lambda argv: (calls.append(argv), SimpleNamespace(returncode=100))[1])
        finally:
            doctor.run_checks = orig
        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 1, "must stop after the first failing install command")


if __name__ == "__main__":
    unittest.main()
