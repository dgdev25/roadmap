"""`roadmap.py audit --merge-branch` through the real command line."""

from __future__ import annotations

import unittest

from _support import RoadmapCli, commit_all, git


class AuditMergeBranchCliTests(unittest.TestCase):
    def test_merge_branch_command_merges_instead_of_crashing(self) -> None:
        cli = RoadmapCli()
        self.addCleanup(cli.close)
        cli.write("# Roadmap\n\n## Now\n- [ ] `RM-01` Seed\n")
        git(cli.repo, "switch", "-q", "-c", "audit/run-2026-12-10")
        (cli.repo / "fix.txt").write_text("fixed\n", encoding="utf-8")
        commit_all(cli.repo, "fix: one finding")
        git(cli.repo, "switch", "-q", "main")
        res = cli.run("audit", "--merge-branch", "audit/run-2026-12-10", check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((cli.repo / "fix.txt").exists())


if __name__ == "__main__":
    unittest.main()
