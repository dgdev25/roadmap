"""Model discovery for each agent CLI, with the CLIs faked (see tests/agents/ for the real ones)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _support import SKILL_DIR

sys.path.insert(0, str(SKILL_DIR / "scripts"))

from roadmap_pkg import cli_models  # noqa: E402

CODEX_CATALOG = {
    "models": [
        {"slug": "gpt-x", "display_name": "GPT-X", "visibility": "list",
         "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]},
        {"slug": "gpt-hidden", "visibility": "hide"},
        {"slug": "gpt-plain", "display_name": "Plain"},
    ]
}


class CodexModelDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        cli_models._MODEL_CACHE.clear()

    def tearDown(self) -> None:
        cli_models._MODEL_CACHE.clear()
        self.tmp.cleanup()

    def _discover(self, run_result: subprocess.CompletedProcess | None) -> tuple[list[dict], mock.MagicMock]:
        run = mock.MagicMock(return_value=run_result)
        with mock.patch.object(cli_models.Path, "home", return_value=self.home), \
             mock.patch.object(cli_models.shutil, "which", return_value="/usr/bin/codex"), \
             mock.patch.object(cli_models.subprocess, "run", run):
            return cli_models.discover_models_for_cli("codex", force_refresh=True), run

    def test_fresh_install_falls_back_to_codex_debug_models(self) -> None:
        # A fresh Codex install has no models_cache.json until its first signed-in run.
        done = subprocess.CompletedProcess([], 0, stdout=json.dumps(CODEX_CATALOG), stderr="")
        models, run = self._discover(done)
        self.assertEqual([m["id"] for m in models], ["gpt-x@low", "gpt-x@high", "gpt-plain"])
        self.assertEqual(run.call_args.args[0][1:], ["debug", "models"])
        self.assertIs(run.call_args.kwargs.get("stdin"), subprocess.DEVNULL)

    def test_cache_file_wins_and_skips_the_subprocess(self) -> None:
        (self.home / ".codex").mkdir()
        (self.home / ".codex" / "models_cache.json").write_text(json.dumps(CODEX_CATALOG), encoding="utf-8")
        models, run = self._discover(None)
        self.assertEqual(len(models), 3)
        run.assert_not_called()

    def test_failed_or_garbled_output_means_no_models(self) -> None:
        for res in (subprocess.CompletedProcess([], 1, stdout="", stderr="boom"),
                    subprocess.CompletedProcess([], 0, stdout="not json", stderr="")):
            cli_models._MODEL_CACHE.clear()
            models, _ = self._discover(res)
            self.assertEqual(models, [])


class AgentRoleHelpTests(unittest.TestCase):
    def test_agents_command_documents_every_supported_cli(self) -> None:
        import roadmap
        sub = next(a for a in roadmap.build_parser()._actions if a.dest == "cmd")
        helps = {a.dest: a.help or "" for a in sub.choices["agents"]._actions}
        for role in ("planner", "builder", "tester"):
            for cli in cli_models.SUPPORTED_CLIS:
                self.assertIn(cli, helps[role], f"agents --{role} help omits {cli}")


class WhichSafeTests(unittest.TestCase):
    def test_which_safe_ignores_cwd_dot_entries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake = d / "fake_tool_xyz"
            fake.write_text("#!/bin/sh\necho pwn\n", encoding="utf-8")
            fake.chmod(0o755)
            old_cwd = Path.cwd()
            try:
                import os
                os.chdir(d)
                self.assertIsNone(cli_models.which_safe("fake_tool_xyz", path="."))
                self.assertIsNone(cli_models.which_safe("fake_tool_xyz", path=".:./"))
            finally:
                os.chdir(old_cwd)

    def test_command_for_cli_readonly_omits_bypass_flags(self) -> None:
        with mock.patch.object(cli_models, "which_safe", side_effect=lambda n: f"/usr/bin/{n}"):
            _, claude_cmd = cli_models.command_for_cli("claude", "inspect", readonly=True)
            self.assertNotIn("auto", claude_cmd)
            self.assertIn("plan", claude_cmd)
            _, codex_cmd = cli_models.command_for_cli("codex", "inspect", readonly=True)
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", codex_cmd)
            self.assertIn("--sandbox", codex_cmd)
            self.assertIn("read-only", codex_cmd)
            _, agy_cmd = cli_models.command_for_cli("agy", "inspect", readonly=True)
            self.assertNotIn("--dangerously-skip-permissions", agy_cmd)


if __name__ == "__main__":
    unittest.main()
