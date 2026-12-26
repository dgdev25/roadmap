"""Work that must not be lost, merged or approved by accident."""

from __future__ import annotations

import re
import sys
import unittest
from unittest import mock

from _support import SCRIPT_PATH, RoadmapCli, commit_all, git

sys.path.insert(0, str(SCRIPT_PATH.parent))

from roadmap_pkg import audit, git_ops, parser, ticket_artifacts  # noqa: E402


class SafetyFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.cli = RoadmapCli()
        self.addCleanup(self.cli.close)
        self.repo, self.rm = self.cli.repo, self.cli.roadmap
        env = mock.patch.dict("os.environ", {"ROADMAP_STATE_DIR": str(self.cli.state)})
        env.start()
        self.addCleanup(env.stop)
        self.cli.write("# Roadmap\n\n## Now\n- [ ] `RM-01` Seed\n")

    def statuses(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for item in parser.parse_roadmap(self.rm):
            found.setdefault(audit._norm_audit_title(item.title), []).append(item.status)
        return found

    def run_loop(self, report: str, name: str = "", passes: int = 1) -> str:
        """Run a bug loop whose agent writes `report`, then return the log. `name` overrides the asked-for file name."""
        def fake(cli: str, prompt: str, model: str | None = None, **_: object):
            asked = re.search(r"\(absolute: (.+?)\)\n", prompt)[1]
            code = ("import pathlib, sys; p = pathlib.Path(sys.argv[1]); p = p.with_name(sys.argv[3] or p.name); "
                    "p.parent.mkdir(parents=True, exist_ok=True); p.write_text(sys.argv[2], encoding='utf-8')")
            return cli, [sys.executable, "-c", code, asked, report, name]

        with (
            mock.patch.object(audit, "resolve_override", side_effect=lambda key, default: fake if key == "command_for_cli" else default),
            mock.patch.object(audit, "merge_and_push_audit_branch", return_value={"ok": True, "message": "MERGED"}) as self.merge,
        ):
            self.rc = audit.run_audit_task(self.rm, cli="claude", scope=["bugs"], mode="bug-loop", max_passes=passes, auto_merge_push=True)
        return audit.audit_log_path_for(self.rm).read_text(encoding="utf-8")

    def test_new_ticket_text_is_kept_whole_and_on_one_line(self) -> None:
        text = "Run the server on return"
        res = new_ticket(self.rm, text + "\n- [ ] `RM-99` Sneaky\x85- [ ] `RM-98` Also")
        self.assertTrue(res["ok"], res)
        self.assertEqual([i.id for i in parser.parse_roadmap(self.rm)], ["RM-01", res["id"]])
        written = self.rm.read_text(encoding="utf-8")
        for field in ("Story", "Technical Context", "Verify", "Guardrails"):
            self.assertIn(f"**{field}:** {text} ", written)

    def test_no_line_break_in_a_file_name_or_tag_can_start_a_ticket(self) -> None:
        for mark in ("\n", "\r", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"):
            with self.subTest(mark=ascii(mark)):
                sneaky = [f"a.py{mark}- [ ] RM-99 Sneaky"]
                before = len(parser.parse_roadmap(self.rm))
                res = parser.add_roadmap_ticket(self.rm, "Plain", files=sneaky, tags=sneaky)
                self.assertTrue(res["ok"], res)
                self.assertTrue(parser.update_roadmap_ticket(self.rm, res["id"], files=sneaky, tags=sneaky)["ok"])
                self.assertEqual(len(parser.parse_roadmap(self.rm)), before + 1)

    def test_an_unreadable_report_is_never_merged(self) -> None:
        for report in (
            "# Codebase Audit\n\n## Bugs\n\n### P0: login is broken\nStill open.\n",
            "# Codebase Audit\n\n## Bugs\n\nNone found.\n\n## Open items\n- [ ] P0 login is broken\n",
            "# Codebase Audit\n\n## Features\n\nNone found.\n",
            "# Codebase Audit\n\n## Bugs\n\nNone found in the front end, but login is broken.\n",
            "# Codebase Audit\n\n## Bugs\n\nLogin is broken.\n\n## Bugs\n\nNone found.\n",
        ):
            with self.subTest(report=report):
                log = self.run_loop(report)
                self.assertEqual(self.rc, 1)
                self.assertNotIn("Converged clean", log)
                self.merge.assert_not_called()

    def test_an_older_report_does_not_stand_in_for_a_missing_one(self) -> None:
        old = self.repo / "docs/audits/audit-2020-01-01.md"
        old.parent.mkdir(parents=True)
        old.write_text("# Codebase Audit\n\n## Bugs\n\nNone found.\n", encoding="utf-8")
        commit_all(self.repo, "old report")
        self.run_loop("", name="notes.txt")
        self.assertEqual(self.rc, 1)
        self.merge.assert_not_called()

    def test_a_clean_report_is_merged(self) -> None:
        self.assertIn("Converged clean", self.run_loop("# Codebase Audit\n\n## Bugs\n\nNone found.\n\n## Features\n\nExcluded from this run by switch.\n"))
        self.merge.assert_called_once()

    def test_finishing_a_ticket_keeps_the_projects_own_settings(self) -> None:
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude/settings.json").write_text("{}\n", encoding="utf-8")
        commit_all(self.repo, "settings")
        wt = git_ops.worktree_path_for(self.repo, "RM-01")
        git(self.repo, "worktree", "add", "-q", "-b", git_ops.worktree_branch_for("RM-01"), str(wt))
        (wt / "work.txt").write_text("done\n", encoding="utf-8")
        for name in (".swarm/state.json", ".claude/agent.log", "ruvector.db"):
            (wt / name).parent.mkdir(exist_ok=True)
            (wt / name).write_text("x\n", encoding="utf-8")
        ok, err = git_ops.merge_and_cleanup_worktree(self.repo, "RM-01", auto_commit=True)
        self.assertTrue(ok, err)
        tracked = git(self.repo, "ls-files").split()
        self.assertIn("work.txt", tracked)
        self.assertIn(".claude/settings.json", tracked)
        self.assertTrue((self.repo / ".claude/settings.json").exists())
        self.assertFalse({".swarm/state.json", ".claude/agent.log", "ruvector.db"} & set(tracked))

    def test_feedback_after_approval_needs_a_new_plan_approval(self) -> None:
        fb = ticket_artifacts.feedback_path_for(self.rm, "RM-01")
        fb.parent.mkdir(parents=True, exist_ok=True)
        lines = ["[PLAN APPROVED] ok", "[PLAN FEEDBACK] change it", "[FEEDBACK] unrelated", "[PLAN APPROVED] ok now"]
        for count, expected in ((1, True), (2, False), (3, False), (4, True)):
            fb.write_text("".join(f"- [2026-12-24T00:00:0{n}Z] {ln}\n" for n, ln in enumerate(lines[:count])), encoding="utf-8")
            self.assertEqual(ticket_artifacts._has_plan_approval(self.rm, "RM-01"), expected, count)

    def test_import_adds_findings_that_only_resemble_a_ticket_or_came_back(self) -> None:
        self.cli.write("# Roadmap\n\n## Now\n- [ ] `RM-01` Fix login lockout bypass and more\n- [x] `RM-02` [P0 Security] [Audit 2026-01-01] Reject expired tokens (2026-01-02, abc1234)\n- [ ] `RM-03` Escape names\n")
        rep = self.repo / "docs/audits/audit-2026-12-24.md"
        rep.parent.mkdir(parents=True)
        rep.write_text("# Codebase Audit\n\n## Bugs\n\n" + "".join(
            f"- [ ] **[{n}] [P1] Bug** — {t}\n  Broken.\n  📍 `a.py:{n}`\n" for n, t in enumerate(("Fix login lockout bypass", "Reject expired tokens", "Escape names"), 1)), encoding="utf-8")
        self.assertEqual(len(audit.import_audit_findings_to_roadmap(self.rm, [1, 2, 3])), 2)
        self.assertEqual(self.statuses()["reject expired tokens"], ["done", "todo"])
        self.assertEqual(self.statuses()["escape names"], ["todo"])
        self.assertEqual(audit.import_audit_findings_to_roadmap(self.rm, [1, 2, 3]), [])

    def test_loop_sync_keeps_similar_findings_and_does_not_repeat_itself(self) -> None:
        self.cli.write("# Roadmap\n\n## Now\n- [ ] `RM-01` Fix login\n")
        base = {"num": 1, "sev": "P1", "category": "Bug", "done": False}
        found = [base | {"title": "Fix login lockout bypass", "location": "a.py:1"}, base | {"title": "Close the file", "location": "b.py:1"},
                 base | {"title": "Close the file", "location": "c.py:1"}, base | {"title": "Quote names", "location": "d.py:1", "done": True}]
        res = audit.sync_audit_loop_findings_to_roadmap(self.rm, found, include_open=True)
        self.assertEqual((len(res["fixed"]), len(res["open"])), (1, 3))
        again = audit.sync_audit_loop_findings_to_roadmap(self.rm, found, include_open=True)
        self.assertEqual((again["fixed"], again["open"]), ([], []))

    def test_merge_works_when_the_agent_committed_its_report(self) -> None:
        report = self.repo / "docs/audits/audit-2026-12-24.md"
        git(self.repo, "switch", "-q", "-c", "audit/run-2026-12-24")
        report.parent.mkdir(parents=True)
        report.write_text("# Codebase Audit\n", encoding="utf-8")
        report.with_suffix(".html").write_text("agent", encoding="utf-8")
        commit_all(self.repo, "report")
        git(self.repo, "switch", "-q", "main")
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("# Codebase Audit\n", encoding="utf-8")
        report.with_suffix(".html").write_text("ours", encoding="utf-8")
        res = audit.merge_and_push_audit_branch(self.rm, "audit/run-2026-12-24", push=False)
        self.assertTrue(res["ok"], res)
        self.assertTrue(report.exists())

    def test_a_report_copy_with_other_content_is_not_overwritten(self) -> None:
        report = self.repo / "docs/audits/audit-2026-12-24.md"
        git(self.repo, "switch", "-q", "-c", "audit/run-2026-12-24")
        report.parent.mkdir(parents=True)
        report.write_text("theirs\n", encoding="utf-8")
        commit_all(self.repo, "report")
        git(self.repo, "switch", "-q", "main")
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("mine\n", encoding="utf-8")
        self.assertFalse(audit.merge_and_push_audit_branch(self.rm, "audit/run-2026-12-24", push=False)["ok"])
        self.assertEqual(report.read_text(encoding="utf-8"), "mine\n")


def new_ticket(rm, text: str) -> dict:
    return parser.add_roadmap_ticket(rm, "Title", story=text, technical_context=text, verify=text, guardrails=text)


if __name__ == "__main__":
    unittest.main()
