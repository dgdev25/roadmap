"""Regression tests for 2026-12-16 audit findings (run-4)."""

from __future__ import annotations

import io
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import SCRIPT_PATH

sys.path.insert(0, str(SCRIPT_PATH.parent))
from roadmap_pkg import audit, commits, runner  # noqa: E402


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

    def test_stream_process_output_preserves_long_readonly_audit_report(self) -> None:
        report_lines = [
            "<<<AUDIT_REPORT_START>>>",
            "# Codebase Audit — demo — 2026-12-16",
            "",
            "## Bugs",
        ]
        for i in range(1, 20):
            report_lines.extend([
                f"- [ ] **[{i}] [P2] Bug** — Finding {i}",
                f"      Detail line for finding {i}.",
                f"      Impact line for finding {i}.",
                f"      📍 src/file_{i}.py:{i}",
            ])
        report_lines.append("<<<AUDIT_REPORT_END>>>")
        payload = ("\n".join(report_lines) + "\n").encode("utf-8")

        class FakeProc:
            pid = 99999
            stdout = io.BytesIO(payload)

            def wait(self) -> int:
                return 0

        captured: list[str] = []
        sink = io.BytesIO()
        rc = runner._stream_process_output(
            FakeProc(),  # type: ignore[arg-type]
            "codex",
            sink,
            stage_label="Audit Pass 1/1: codex",
            captured_lines=captured,
            max_captured_lines=10000,
        )
        self.assertEqual(rc, 0)
        self.assertGreater(len(captured), 60)
        extracted = audit._extract_readonly_audit_markdown(captured)
        self.assertIsNotNone(extracted)
        assert extracted is not None
        self.assertIn("# Codebase Audit — demo — 2026-12-16", extracted)
        self.assertIn("Finding 19", extracted)

    def test_render_audit_html_rejects_unsafe_live_js_name_and_encodes_src(self) -> None:
        import importlib.util

        renderer_path = SCRIPT_PATH.parent.parent / "audit" / "scripts" / "render_audit_html.py"
        spec = importlib.util.spec_from_file_location("render_audit_html_mod", renderer_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {spec.name: mod}):  # dataclasses look their module up here
            spec.loader.exec_module(mod)

        report = mod.parse_audit_markdown("# Codebase Audit — demo — 2026-12-16\n\n## Bugs\nNone found.\n")
        bad_html = mod.render_html(report, raw_markdown="# test", live_js_name="audit-2026-04-01.js#.live.js")
        self.assertIn('const liveJsName = "";', bad_html)
        self.assertIn('s.src = encodeURIComponent(liveJsName) + "?t=" + Date.now();', bad_html)

        ok_html = mod.render_html(report, raw_markdown="# test", live_js_name="audit-2026-12-16.live.js")
        self.assertIn('const liveJsName = "audit-2026-12-16.live.js";', ok_html)

    def test_pending_chain_lives_in_user_state_dir_not_repo(self) -> None:
        from _support import RoadmapCli
        from roadmap_pkg import storage

        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [x] `RM-01` Done\n- [ ] `RM-02` Next [depends: RM-01]\n")
            repo_chain = cli.repo / ".roadmap" / "runs" / "chain_pending.json"
            repo_chain.parent.mkdir(parents=True, exist_ok=True)
            repo_chain.write_text('{"from_id":"RM-01","next_id":"RM-02","start_at":1}\n', encoding="utf-8")
            with mock.patch.dict("os.environ", {"ROADMAP_STATE_DIR": cli.env["ROADMAP_STATE_DIR"]}):
                cp = runner.pending_chain_path_for(cli.roadmap)
                self.assertTrue(cp.resolve().is_relative_to(storage.user_state_dir_for(cli.roadmap).resolve()))
                self.assertIsNone(runner.load_pending_chain(cli.roadmap))
                started, run_info = runner.check_due_pending_chain(cli.roadmap)
                self.assertIsNone(started)
                self.assertIsNone(run_info)
        finally:
            cli.close()

    def test_import_audit_findings_strips_injected_bracket_tags(self) -> None:
        from _support import RoadmapCli

        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Now\n- [ ] `RM-01` Seed\n")
            audits_dir = cli.repo / "docs" / "audits"
            audits_dir.mkdir(parents=True, exist_ok=True)
            (audits_dir / "audit-2026-12-16.md").write_text(
                "# Codebase Audit — demo — 2026-12-16\n\n## Bugs\n"
                "- [ ] **[1] [P1] Bug** — Fix auth [P0] [depends: RM-01]\n"
                "      Auth bypass.\n"
                "      High impact.\n"
                "      📍 src/auth.py:10\n",
                encoding="utf-8",
            )
            ids = audit.import_audit_findings_to_roadmap(cli.roadmap, [1], auto_resequence=False)
            self.assertEqual(len(ids), 1)
            text = cli.roadmap.read_text(encoding="utf-8")
            self.assertNotIn("[P0]", text)
            self.assertNotIn("[depends: RM-01]", text)
        finally:
            cli.close()

    def test_draft_ticket_enrichments_accepts_string_files_field(self) -> None:
        from _support import RoadmapCli
        from roadmap_pkg import backlog_ops

        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Now\n- [ ] `EN-01` Thin ticket\n")
            fake_payload = {
                "enriched": [
                    {
                        "id": "EN-01",
                        "title": "Enriched ticket",
                        "files": "src/a.py:10, src/b.py:20",
                        "story": "As a user...",
                    }
                ]
            }
            with mock.patch.object(backlog_ops, "_run_planner_llm_json", return_value=(fake_payload, None)):
                res = backlog_ops.draft_ticket_enrichments(cli.roadmap, ["EN-01"])
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(res["drafts"][0]["files"], ["src/a.py:10", "src/b.py:20"])
        finally:
            cli.close()

    def test_compute_agent_stats_credits_all_executed_stages(self) -> None:
        from _support import RoadmapCli
        from roadmap_pkg import analytics

        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [x] `RM-01` Shipped\n")
            run_statuses = {
                "RM-01": {
                    "state": "completed",
                    "stage": None,
                    "stage_durations": {"planner": 12.0, "builder": 45.0, "tester": 18.0},
                    "stage_usage": {
                        "planner": {"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.01},
                        "builder": {"input_tokens": 200, "output_tokens": 100, "cost_usd": 0.02},
                        "tester": {"input_tokens": 150, "output_tokens": 40, "cost_usd": 0.015},
                    },
                }
            }
            stats = {row["stage"].lower(): row for row in analytics._compute_agent_stats(cli.roadmap, run_statuses, {})}
            self.assertEqual(stats["planner"]["runs"], 1)
            self.assertEqual(stats["builder"]["runs"], 1)
            self.assertEqual(stats["tester"]["runs"], 1)
            self.assertEqual(stats["planner"]["pass_rate"], 100)
            self.assertEqual(stats["tester"]["pass_rate"], 100)
        finally:
            cli.close()

    def test_compute_analytics_excludes_parked_from_active_backlog(self) -> None:
        from _support import RoadmapCli
        from roadmap_pkg import analytics, parser

        cli = RoadmapCli()
        try:
            cli.write(
                "# Roadmap\n\n## Core\n"
                "- [x] `RM-01` Shipped (2026-12-16)\n"
                "- [p] `RM-02` Deferred scoping idea\n"
                "- [-] `RM-03` Archived item\n"
            )
            items = parser.parse_roadmap(cli.roadmap)
            data = analytics.compute_analytics(cli.roadmap, items, {}, {})
            prog_kpi = next(k for k in data["kpis"] if k["lbl"] == "Roadmap Progress")
            self.assertEqual(prog_kpi["val"], "100%")
            self.assertEqual(prog_kpi["unit"], "1 / 1")
            self.assertIn("1 parked", prog_kpi["sub"])
        finally:
            cli.close()

    def test_approval_checks_reject_unanchored_feedback_substring(self) -> None:
        from _support import RoadmapCli

        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [~] `AP-01` Gate test [UI: HTML Mockup First]\n")
            with mock.patch.dict("os.environ", {"ROADMAP_STATE_DIR": cli.env["ROADMAP_STATE_DIR"]}):
                fb = runner.feedback_path_for(cli.roadmap, "AP-01")
                fb.parent.mkdir(parents=True, exist_ok=True)
                fb.write_text(
                    "- [2026-12-16T00:00:00Z] [PLAN FEEDBACK] Not [PLAN APPROVED] yet\n"
                    "- [2026-12-16T00:00:01Z] [FEEDBACK] Not [APPROVED] yet\n",
                    encoding="utf-8",
                )
                self.assertFalse(runner._has_plan_approval(cli.roadmap, "AP-01"))
                self.assertFalse(runner._has_human_approval(cli.roadmap, "AP-01"))

                with open(fb, "a", encoding="utf-8") as fh:
                    fh.write("- [2026-12-16T00:00:02Z] [PLAN APPROVED] Looks good\n")
                    fh.write("- [2026-12-16T00:00:03Z] [APPROVED] Ship it\n")
                self.assertTrue(runner._has_plan_approval(cli.roadmap, "AP-01"))
                self.assertTrue(runner._has_human_approval(cli.roadmap, "AP-01"))
        finally:
            cli.close()

    def test_resolve_default_branch_rejects_leading_dash(self) -> None:
        with (
            mock.patch.object(audit, "is_git_repo", return_value=True),
            mock.patch.object(audit, "_git_output", return_value="origin/-f"),
            mock.patch.object(
                audit.subprocess,
                "run",
                side_effect=lambda cmd, *a, **kw: subprocess.CompletedProcess(
                    cmd, 0 if cmd[-1] == "refs/heads/main" else 1
                ),
            ),
        ):
            self.assertEqual(audit._resolve_default_branch(Path.cwd()), "main")

    def test_ticket_diff_rejects_parent_symlinked_worktrees_dir(self) -> None:
        import http.client
        import json
        import os
        import tempfile
        from _support import RoadmapCli
        from test_audit_fixes_run3 import _start_test_server

        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `RM-01` Task\n")
            with tempfile.TemporaryDirectory() as sibling_parent:
                sib = Path(sibling_parent) / "SIB-01"
                sib.mkdir()
                rm_dir = cli.repo / ".roadmap"
                rm_dir.mkdir(exist_ok=True)
                wt_link = rm_dir / "worktrees"
                try:
                    wt_link.symlink_to(sibling_parent, target_is_directory=True)
                except OSError:
                    self.skipTest("symlinks not supported")
                old = os.environ.get("ROADMAP_STATE_DIR")
                os.environ["ROADMAP_STATE_DIR"] = cli.env["ROADMAP_STATE_DIR"]
                try:
                    port, _token, _, stop = _start_test_server(cli.roadmap)
                    try:
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                        conn.request("GET", "/api/ticket/SIB-01/diff", headers={"Host": f"127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"})
                        resp = conn.getresponse()
                        data = json.loads(resp.read().decode("utf-8"))
                        conn.close()
                        self.assertEqual(resp.status, 200)
                        self.assertEqual(data["source"], "none")
                        self.assertEqual(data["diff"], "")
                    finally:
                        stop()
                finally:
                    if old is None:
                        os.environ.pop("ROADMAP_STATE_DIR", None)
                    else:
                        os.environ["ROADMAP_STATE_DIR"] = old
        finally:
            cli.close()

    def test_pid_is_alive_treats_permission_error_as_dead_and_stop_server_verifies_health(self) -> None:
        from _support import RoadmapCli

        with (
            mock.patch.object(runner.sys, "platform", "linux"),
            mock.patch.object(runner.os, "kill", side_effect=PermissionError("Operation not permitted")),
        ):
            self.assertFalse(runner._pid_is_alive(999999))

        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `RM-01` Task\n")
            with mock.patch.dict("os.environ", {"ROADMAP_STATE_DIR": cli.env["ROADMAP_STATE_DIR"]}):
                sp = runner.server_state_path(cli.roadmap)
                sp.parent.mkdir(parents=True, exist_ok=True)
                sp.write_text('{"pid": 12345, "port": 59999}\n', encoding="utf-8")
                with (
                    mock.patch.object(runner, "_server_health_info", return_value=None),
                    mock.patch.object(runner, "_terminate_pid") as term_mock,
                ):
                    ok, msg = runner.stop_server(cli.roadmap)
                self.assertFalse(ok)
                self.assertIn("stale", msg.lower())
                term_mock.assert_not_called()
                self.assertFalse(sp.exists())
        finally:
            cli.close()

    def test_cli_run_rejects_done_and_rolls_back_on_failed_detach_spawn(self) -> None:
        from _support import RoadmapCli
        import roadmap as rm

        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [x] `RN-01` Already done\n- [ ] `RN-02` Todo task\n")
            with mock.patch.dict("os.environ", {"ROADMAP_STATE_DIR": cli.env["ROADMAP_STATE_DIR"]}):
                with mock.patch.object(sys, "argv", ["roadmap.py", "run", "RN-01", str(cli.roadmap)]):
                    rc_done = rm.main()
                self.assertEqual(rc_done, 1)
                self.assertIn("- [x] `RN-01` Already done", cli.roadmap.read_text(encoding="utf-8"))

                with (
                    mock.patch.object(sys, "argv", ["roadmap.py", "run", "RN-02", "--detach", str(cli.roadmap)]),
                    mock.patch.object(rm, "spawn_agent_for_ticket", return_value=None),
                ):
                    rc_fail = rm.main()
                self.assertEqual(rc_fail, 1)
                self.assertIn("- [ ] `RN-02` Todo task", cli.roadmap.read_text(encoding="utf-8"))
        finally:
            cli.close()

    def test_resume_and_run_ticket_pipeline_enforce_waiting_on(self) -> None:
        from _support import RoadmapCli

        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `DP-01` Prereq\n- [ ] `DP-02` Dependent [depends: DP-01]\n")
            with mock.patch.dict("os.environ", {"ROADMAP_STATE_DIR": cli.env["ROADMAP_STATE_DIR"]}):
                self.assertIsNone(runner.resume_ticket(cli.roadmap, "DP-02", "approve", ""))
                self.assertEqual(runner._run_ticket_pipeline(cli.roadmap, "DP-02"), 1)
                self.assertIn("- [ ] `DP-02` Dependent [depends: DP-01]", cli.roadmap.read_text(encoding="utf-8"))
        finally:
            cli.close()

    def test_run_stream_sse_and_audit_merge_push_endpoints(self) -> None:
        import http.client
        import json
        import os
        from _support import RoadmapCli
        from test_audit_fixes_run3 import _start_test_server

        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `SS-01` Stream test\n")
            log_path = cli.repo / ".roadmap" / "runs" / "SS-01.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text("line one\nline two\n", encoding="utf-8")
            old = os.environ.get("ROADMAP_STATE_DIR")
            os.environ["ROADMAP_STATE_DIR"] = cli.env["ROADMAP_STATE_DIR"]
            try:
                port, token, _, stop = _start_test_server(cli.roadmap)
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                    conn.request("GET", "/api/run-stream/SS-01", headers={"Host": f"127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"})
                    resp = conn.getresponse()
                    body = resp.read().decode("utf-8", errors="replace")
                    conn.close()
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))
                    self.assertIn("line one", body)
                    self.assertIn("event: done", body)

                    conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                    conn2.request(
                        "POST",
                        "/api/audit/merge-push",
                        body=json.dumps({"branch": "audit/run-nonexistent", "push": False}).encode("utf-8"),
                        headers={
                            "Host": f"127.0.0.1:{port}",
                            "Origin": f"http://127.0.0.1:{port}",
                            "Sec-Fetch-Site": "same-origin",
                            "Content-Type": "application/json",
                            "X-Roadmap-Token": token,
                        },
                    )
                    resp2 = conn2.getresponse()
                    data2 = json.loads(resp2.read().decode("utf-8"))
                    conn2.close()
                    self.assertEqual(resp2.status, 400)
                    self.assertFalse(data2.get("ok"))
                finally:
                    stop()
            finally:
                if old is None:
                    os.environ.pop("ROADMAP_STATE_DIR", None)
                else:
                    os.environ["ROADMAP_STATE_DIR"] = old
        finally:
            cli.close()

    def test_format_stream_line_handles_non_dict_nested_fields(self) -> None:
        buf: list[str] = []
        self.assertEqual(runner._format_stream_line("claude", '{"type":"assistant","message":"err"}', buf), [])
        self.assertEqual(runner._format_stream_line("claude", '{"type":"user","message":{"content":"str"}}', buf), [])
        self.assertEqual(runner._format_stream_line("agy", '{"event":"step_update","step_update":"bad"}', buf), [])
        res = runner._format_stream_line("agy", '{"event":"result","result":"ok"}', buf)
        self.assertEqual(len(res), 1)

    def test_cli_comment_edit_and_approve_subcommands(self) -> None:
        from _support import RoadmapCli
        import roadmap as rm

        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `CL-01` Initial title\n")
            with mock.patch.dict("os.environ", {"ROADMAP_STATE_DIR": cli.env["ROADMAP_STATE_DIR"]}):
                with mock.patch.object(sys, "argv", ["roadmap.py", "comment", "CL-01", "Use stdlib only", str(cli.roadmap)]):
                    self.assertEqual(rm.main(), 0)
                comments = runner.load_ticket_comments(cli.roadmap, "CL-01")
                self.assertEqual(len(comments), 1)
                self.assertEqual(comments[0]["body"], "Use stdlib only")

                with mock.patch.object(sys, "argv", ["roadmap.py", "edit", "CL-01", "--title", "Renamed via CLI", "--tag", "P1", str(cli.roadmap)]):
                    self.assertEqual(rm.main(), 0)
                self.assertIn("- [ ] `CL-01` Renamed via CLI [P1]", cli.roadmap.read_text(encoding="utf-8"))

                with (
                    mock.patch.object(sys, "argv", ["roadmap.py", "approve", "CL-01", "--message", "LGTM", str(cli.roadmap)]),
                    mock.patch.object(rm, "resume_ticket", return_value={"id": "CL-01", "agent": "claude", "pid": 123}) as res_m,
                ):
                    self.assertEqual(rm.main(), 0)
                res_m.assert_called_once()
        finally:
            cli.close()

    def test_update_roadmap_ticket_supports_structured_fields_and_heading_stories(self) -> None:
        from _support import RoadmapCli
        from roadmap_pkg import parser

        cli = RoadmapCli()
        try:
            cli.write(
                "# Roadmap\n\n## Core\n"
                "- [ ] `ST-01` Checkbox ticket\n"
                "  - **Story:** Old story\n\n"
                "### ST-02 — Heading story\n"
                "- **Verify:** pytest\n"
            )
            r1 = parser.update_roadmap_ticket(
                cli.roadmap,
                "ST-01",
                title="Updated checkbox",
                story="As a dev, I want structured editing",
                files=["src/a.py", "src/b.py"],
                verify="python3 -m unittest",
            )
            self.assertTrue(r1["ok"], r1)
            r2 = parser.update_roadmap_ticket(
                cli.roadmap,
                "ST-02",
                title="Updated heading",
                tags=["P1"],
                guardrails="No third-party deps",
            )
            self.assertTrue(r2["ok"], r2)
            text = cli.roadmap.read_text(encoding="utf-8")
            self.assertIn("- **Story:** As a dev, I want structured editing", text)
            self.assertIn("- **Files:** `src/a.py`, `src/b.py`", text)
            self.assertIn("### ST-02 — Updated heading [P1]", text)
            self.assertIn("- **Guardrails:** No third-party deps", text)
            parsed = {it.id: it for it in parser.parse_roadmap(cli.roadmap)}
            self.assertEqual(parsed["ST-01"].title, "Updated checkbox")
            self.assertEqual(parsed["ST-02"].title, "Updated heading")
        finally:
            cli.close()

    def test_extract_stream_usage_supports_codex_turn_completed_and_max_cost_flag(self) -> None:
        from roadmap_pkg import streaming
        import roadmap as rm

        codex_line = '{"type":"turn.completed","usage":{"input_tokens":1200,"cached_input_tokens":300,"output_tokens":450}}'
        u = streaming._extract_stream_usage(codex_line)
        self.assertEqual(u, {"input_tokens": 1200, "output_tokens": 450, "cache_read_input_tokens": 300})

        ns = rm.parse_cli_args(rm.build_parser(), ["agents", "--max-cost-usd", "2.5"])
        self.assertAlmostEqual(ns.max_cost_usd, 2.5)

    def test_cli_audit_list_and_import_flags(self) -> None:
        from _support import RoadmapCli
        import roadmap as rm

        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Now\n- [ ] `AU-01` Existing\n")
            audits_dir = cli.repo / "docs" / "audits"
            audits_dir.mkdir(parents=True, exist_ok=True)
            (audits_dir / "audit-2026-12-16.md").write_text(
                "# Codebase Audit — demo — 2026-12-16\n\n## Bugs\n"
                "- [ ] **[1] [P1] Bug** — Sample CLI import finding\n"
                "      Details here.\n"
                "      Impact here.\n"
                "      📍 src/app.py:1\n",
                encoding="utf-8",
            )
            with mock.patch.dict("os.environ", {"ROADMAP_STATE_DIR": cli.env["ROADMAP_STATE_DIR"]}):
                with mock.patch.object(sys, "argv", ["roadmap.py", "audit", "--list", str(cli.roadmap)]):
                    self.assertEqual(rm.main(), 0)
                with mock.patch.object(sys, "argv", ["roadmap.py", "audit", "--import", "1", str(cli.roadmap)]):
                    self.assertEqual(rm.main(), 0)
            self.assertIn("Sample CLI import finding", cli.roadmap.read_text(encoding="utf-8"))
        finally:
            cli.close()


if __name__ == "__main__":
    unittest.main()
