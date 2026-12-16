"""Regression tests for 2026-12-16 audit findings (run-4)."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import SCRIPT_PATH

sys.path.insert(0, str(SCRIPT_PATH.parent))
from roadmap_pkg import commits, runner  # noqa: E402


class AuditRun4SecurityTests(unittest.TestCase):
    def test_summarize_run_commits_uses_git_exe(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with (
            mock.patch.object(commits, "is_git_repo", return_value=True),
            mock.patch.object(commits, "git_exe", return_value="/usr/bin/git-safe"),
            mock.patch.object(commits.subprocess, "run", side_effect=fake_run),
        ):
            commits.summarize_run_commits(Path.cwd(), [])

        self.assertTrue(calls, "expected for-each-ref git invocation")
        self.assertEqual(calls[0][0], "/usr/bin/git-safe")

    def test_terminate_pid_windows_uses_which_safe_taskkill(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0)

        with (
            mock.patch.object(runner.sys, "platform", "win32"),
            mock.patch.object(runner, "_pid_is_alive", return_value=True),
            mock.patch.object(runner, "which_safe", return_value=r"C:\Windows\System32\taskkill.exe"),
            mock.patch.object(runner.subprocess, "run", side_effect=fake_run),
        ):
            ok = runner._terminate_pid(4321, group=True)

        self.assertTrue(ok)
        self.assertEqual(calls, [[r"C:\Windows\System32\taskkill.exe", "/PID", "4321", "/T", "/F"]])


if __name__ == "__main__":
    unittest.main()
