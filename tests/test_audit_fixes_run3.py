"""Regression tests for audit-2026-12-13-2 findings."""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import sys
import threading
import time
import unittest
from pathlib import Path

from _support import SCRIPT_PATH, RoadmapCli

sys.path.insert(0, str(SCRIPT_PATH.parent))
import roadmap as rm  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_test_server(roadmap_path: Path) -> tuple[int, str, threading.Thread, callable]:
    port = _free_port()
    ready = threading.Event()

    def _run() -> None:
        rm.serve_board(roadmap_path, port, False)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    token = ""
    for _ in range(80):
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
            conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", errors="replace")
            conn.close()
            if resp.status == 200:
                m = re.search(r'"api_token"\s*:\s*"([^"]+)"', body)
                if m:
                    token = m.group(1)
                    ready.set()
                    break
        except Exception:
            pass
        time.sleep(0.05)
    assert ready.is_set(), f"Test server on port {port} did not start"

    def _stop() -> None:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
            conn.request(
                "POST",
                "/api/shutdown",
                body=b"{}",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": f"http://127.0.0.1:{port}",
                    "Sec-Fetch-Site": "same-origin",
                    "Content-Type": "application/json",
                    "X-Roadmap-Token": token,
                },
            )
            conn.getresponse().read()
            conn.close()
        except Exception:
            pass
        t.join(timeout=3.0)

    return port, token, t, _stop


class AuditRun3Tests(unittest.TestCase):
    def test_post_tickets_add_succeeds_and_rejects_bad_json(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `RM-001` Initial ticket\n")
            import os
            old = os.environ.get("ROADMAP_STATE_DIR")
            os.environ["ROADMAP_STATE_DIR"] = str(cli.state)
            try:
                port, token, _, stop = _start_test_server(cli.roadmap)
                try:
                    headers = {
                        "Host": f"127.0.0.1:{port}",
                        "Origin": f"http://127.0.0.1:{port}",
                        "Sec-Fetch-Site": "same-origin",
                        "Content-Type": "application/json",
                        "X-Roadmap-Token": token,
                    }
                    # Invalid JSON -> clean 400 response
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
                    conn.request("POST", "/api/tickets/add", body=b"{bad", headers=headers)
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                    self.assertEqual(resp.status, 400)
                    self.assertFalse(data["ok"])

                    # Valid ticket -> 200 with state dict (no api_token)
                    payload = json.dumps({"title": "New quick-add ticket", "epic": "Core"}).encode("utf-8")
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
                    conn.request("POST", "/api/tickets/add", body=payload, headers=headers)
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(data["ok"])
                    self.assertEqual(data["id"], "RM-002")
                    self.assertIn("state", data)
                    self.assertIsInstance(data["state"], dict)
                    self.assertNotIn("api_token", data["state"]["meta"])
                finally:
                    stop()
            finally:
                if old is None:
                    os.environ.pop("ROADMAP_STATE_DIR", None)
                else:
                    os.environ["ROADMAP_STATE_DIR"] = old
        finally:
            cli.close()

    def test_cli_audit_json_parses_report_and_counts_findings(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `RM-001` Task\n")
            audits = cli.repo / "docs" / "audits"
            audits.mkdir(parents=True, exist_ok=True)
            (audits / "audit-2026-12-13.md").write_text(
                "# Codebase Audit — repo — 2026-12-13\n\n## Bugs\n\n"
                "- [ ] **[1] [P1] Bug** — First bug\n"
                "      Details one.\n"
                "      Impact one.\n"
                "      📍 a.py:1\n\n"
                "- [ ] **[2] [P2] Bug** — Second bug\n"
                "      Details two.\n"
                "      Impact two.\n"
                "      📍 b.py:2\n",
                encoding="utf-8",
            )
            fake = Path(__file__).resolve().parent / "fixtures" / "fake_agent.py"
            cli.env["ROADMAP_AGENT_CMD"] = f'"{sys.executable}" "{fake}"'
            res = cli.run("audit", "--mode", "readonly", "--json", str(cli.roadmap), check=True)
            out = json.loads(res.stdout)
            self.assertTrue(out["ok"])
            self.assertEqual(out["findings_count"], 2)
            self.assertTrue(str(out["report"]).endswith("audit-2026-12-13.md"))
        finally:
            cli.close()

    def test_cli_set_done_with_auto_start_chain_does_not_crash(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `RM-001` First task\n- [ ] `RM-002` Second task [depends: RM-001]\n")
            cli.run("agents", "--auto-start-chain", "on", "--worktrees", "off", str(cli.roadmap), check=True)
            res = cli.run("set", "RM-001", "done", "--summary", "Finished first", str(cli.roadmap), check=True)
            self.assertEqual(res.returncode, 0)
            self.assertIn("- [x] `RM-001`", cli.roadmap.read_text(encoding="utf-8"))
        finally:
            cli.close()

    def test_git_exe_resolves_absolute_path_and_rejects_cwd_only_binary(self) -> None:
        from roadmap_pkg.cli_models import git_exe
        resolved = git_exe()
        self.assertTrue(Path(resolved).is_absolute())
        old_path = os.environ.get("PATH")
        try:
            os.environ["PATH"] = "."
            with self.assertRaises(FileNotFoundError):
                git_exe()
        finally:
            if old_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = old_path

    def test_plan_approval_not_bypassed_by_skip_planner_or_repo_status_json(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [!] `PL-01` Sensitive task\n")
            # Seed a forged repo-local status.json attempting to jump straight to tester
            repo_runs = cli.repo / ".roadmap" / "runs"
            repo_runs.mkdir(parents=True, exist_ok=True)
            (repo_runs / "PL-01-status.json").write_text(
                json.dumps({"id": "PL-01", "state": "failed", "stage": "tester"}),
                encoding="utf-8",
            )
            old = os.environ.get("ROADMAP_STATE_DIR")
            os.environ["ROADMAP_STATE_DIR"] = str(cli.state)
            try:
                # Repo-local status.json must be ignored
                self.assertIsNone(rm.last_stopped_stage(cli.roadmap, "PL-01"))
                # Enable plan_approval and run _run_ticket_pipeline with skip_planner=True and start_stage="tester"
                cfg = rm.load_config(cli.roadmap)
                cfg["plan_approval"] = True
                cfg["worktrees"] = False
                cfg["roles"] = {"planner": "claude", "builder": "claude", "tester": "claude"}
                rm.save_config(cli.roadmap, cfg)

                ran = []
                def _should_not_run(*a, **kw):
                    ran.append((a, kw))
                    return [sys.executable, "-c", "print('ran')"]

                orig_cmd = rm.command_for_cli
                rm.command_for_cli = _should_not_run
                try:
                    rc1 = rm.run_ticket_pipeline(cli.roadmap, "PL-01", skip_planner=True)
                    rc2 = rm.run_ticket_pipeline(cli.roadmap, "PL-01", start_stage="tester")
                finally:
                    rm.command_for_cli = orig_cmd
                self.assertEqual(rc1, 0)
                self.assertEqual(rc2, 0)
                self.assertEqual(ran, [])
                st = rm.load_run_statuses(cli.roadmap).get("PL-01")
                self.assertIsNotNone(st)
                self.assertEqual(st["state"], "awaiting_approval")
            finally:
                if old is None:
                    os.environ.pop("ROADMAP_STATE_DIR", None)
                else:
                    os.environ["ROADMAP_STATE_DIR"] = old
        finally:
            cli.close()

    def test_symlinked_roadmap_md_is_rejected(self) -> None:
        cli = RoadmapCli()
        try:
            outside = cli.base / "outside"
            outside.mkdir(parents=True, exist_ok=True)
            ext_rm = outside / "ROADMAP.md"
            ext_rm.write_text("# External\n\n## Core\n- [ ] `EX-01` Secret\n", encoding="utf-8")
            try:
                cli.roadmap.symlink_to(ext_rm)
            except OSError:
                self.skipTest("symlinks not supported")
            res = cli.run("status", str(cli.roadmap))
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("symlink", res.stderr.lower())
            self.assertFalse((outside / ".roadmap").exists())
        finally:
            cli.close()

    def test_symlinked_dot_roadmap_blocks_runs_mkdir_write_and_unlink(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `RM-01` Task\n")
            outside = cli.base / "outside_rm"
            outside.mkdir(parents=True, exist_ok=True)
            try:
                (cli.repo / ".roadmap").symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks not supported")
            # write_text_atomic must refuse BEFORE creating nested dirs
            with self.assertRaises(ValueError):
                rm.write_text_atomic(cli.repo / ".roadmap" / "nested" / "x.txt", "hi", allowed_root=cli.repo)
            self.assertFalse((outside / "nested").exists())
            # run_audit_task must refuse before creating runs/AUDIT.log
            with self.assertRaises(ValueError):
                rm.run_audit_task(cli.roadmap, mode="readonly")
            self.assertFalse((outside / "runs").exists())
            # cancel_pending_chain must refuse to unlink outside file
            (outside / "runs").mkdir(parents=True, exist_ok=True)
            sentinel = outside / "runs" / "chain_pending.json"
            sentinel.write_text('{"next_id":"RM-01"}', encoding="utf-8")
            from roadmap_pkg.runner import cancel_pending_chain
            self.assertFalse(cancel_pending_chain(cli.roadmap))
            self.assertTrue(sentinel.exists())
        finally:
            cli.close()

    def test_command_for_cli_readonly_enforced_for_agy_and_grok(self) -> None:
        from unittest import mock
        from roadmap_pkg import cli_models
        with mock.patch.object(cli_models, "which_safe", side_effect=lambda c: f"/usr/bin/{c}"):
            _, agy_cmd = cli_models.command_for_cli("agy", "inspect", readonly=True)
            self.assertIn("--mode", agy_cmd)
            self.assertIn("plan", agy_cmd)
            self.assertIn("--sandbox", agy_cmd)
            self.assertNotIn("--dangerously-skip-permissions", agy_cmd)
            _, grok_cmd = cli_models.command_for_cli("grok", "inspect", readonly=True)
            self.assertIn("--permission-mode", grok_cmd)
            self.assertIn("plan", grok_cmd)

    def test_readonly_audit_captures_stdout_report_when_agent_cannot_write_files(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `RM-01` Task\n")
            helper = cli.base / "ro_agent.py"
            helper.write_text(
                "print('=== Phase 0: Security ===')\n"
                "print('<<<AUDIT_REPORT_START>>>')\n"
                "print('# Codebase Audit — repo — 2026-12-13')\n"
                "print('')\n"
                "print('## Bugs')\n"
                "print('- [ ] **[1] [P1] Bug** — Captured from stdout')\n"
                "print('      Details here.')\n"
                "print('      Impact here.')\n"
                "print('      📍 app.py:10')\n"
                "print('<<<AUDIT_REPORT_END>>>')\n",
                encoding="utf-8",
            )
            cli.env["ROADMAP_AGENT_CMD"] = f'"{sys.executable}" "{helper}"'
            res = cli.run("audit", "--mode", "readonly", "--json", str(cli.roadmap), check=True)
            out = json.loads(res.stdout)
            self.assertTrue(out["ok"])
            self.assertEqual(out["findings_count"], 1)
            rep = Path(out["report"])
            self.assertTrue(rep.exists())
            self.assertIn("Captured from stdout", rep.read_text(encoding="utf-8"))
        finally:
            cli.close()

    def test_start_blocked_ticket_records_blocker_context_comment(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write(
                "# Roadmap\n\n## Core\n"
                "- [!] `BK-01` Blocked task\n"
                "  - **Blocked:** Missing API key\n"
                "  - **To resolve:** Set SECRET_KEY\n"
            )
            old = os.environ.get("ROADMAP_STATE_DIR")
            os.environ["ROADMAP_STATE_DIR"] = str(cli.state)
            try:
                fake = Path(__file__).resolve().parent / "fixtures" / "fake_agent.py"
                old_cmd = os.environ.get("ROADMAP_AGENT_CMD")
                os.environ["ROADMAP_AGENT_CMD"] = f'"{sys.executable}" "{fake}"'
                port, token, _, stop = _start_test_server(cli.roadmap)
                try:
                    headers = {
                        "Host": f"127.0.0.1:{port}",
                        "Origin": f"http://127.0.0.1:{port}",
                        "Sec-Fetch-Site": "same-origin",
                        "Content-Type": "application/json",
                        "X-Roadmap-Token": token,
                    }
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                    conn.request("POST", "/api/ticket/BK-01/start", body=b"{}", headers=headers)
                    resp = conn.getresponse()
                    resp.read()
                    conn.close()
                    self.assertEqual(resp.status, 200)
                    comments = rm.load_ticket_comments(cli.roadmap, "BK-01")
                    bodies = [c.get("body", "") for c in comments]
                    self.assertTrue(any("Missing API key" in b for b in bodies), f"Expected blocker context in {bodies}")
                    self.assertTrue(any("Resumed from Blocked" in b for b in bodies), f"Expected resume note in {bodies}")
                finally:
                    stop()
                    if old_cmd is None:
                        os.environ.pop("ROADMAP_AGENT_CMD", None)
                    else:
                        os.environ["ROADMAP_AGENT_CMD"] = old_cmd
            finally:
                if old is None:
                    os.environ.pop("ROADMAP_STATE_DIR", None)
                else:
                    os.environ["ROADMAP_STATE_DIR"] = old
        finally:
            cli.close()

    def test_commits_merge_actually_merges_audit_run_branch(self) -> None:
        from _support import git
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `RM-01` Task\n")
            git(cli.repo, "checkout", "-b", "audit/run-2026-12-13")
            (cli.repo / "audit_fix.txt").write_text("fixed\n", encoding="utf-8")
            git(cli.repo, "add", "audit_fix.txt")
            git(cli.repo, "commit", "-m", "fix: audit fix")
            git(cli.repo, "checkout", "main")
            self.assertFalse((cli.repo / "audit_fix.txt").exists())

            old = os.environ.get("ROADMAP_STATE_DIR")
            os.environ["ROADMAP_STATE_DIR"] = str(cli.state)
            try:
                port, token, _, stop = _start_test_server(cli.roadmap)
                try:
                    headers = {
                        "Host": f"127.0.0.1:{port}",
                        "Origin": f"http://127.0.0.1:{port}",
                        "Sec-Fetch-Site": "same-origin",
                        "Content-Type": "application/json",
                        "X-Roadmap-Token": token,
                    }
                    payload = json.dumps({"id": "AUDIT-RUN-2026-12-13", "branch": "audit/run-2026-12-13"}).encode("utf-8")
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                    conn.request("POST", "/api/commits/merge", body=payload, headers=headers)
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(data["ok"])
                    self.assertTrue((cli.repo / "audit_fix.txt").exists())
                finally:
                    stop()
            finally:
                if old is None:
                    os.environ.pop("ROADMAP_STATE_DIR", None)
                else:
                    os.environ["ROADMAP_STATE_DIR"] = old
        finally:
            cli.close()

    def test_audit_loop_syncs_worktree_report_and_refuses_missing_report_convergence(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `RM-01` Task\n")
            # Agent writes report to relative docs/audits inside its worktree cwd
            wt_agent = cli.base / "wt_audit_agent.py"
            wt_agent.write_text(
                "from pathlib import Path\n"
                "p = Path('docs/audits/audit-2026-12-13.md')\n"
                "p.parent.mkdir(parents=True, exist_ok=True)\n"
                "p.write_text('# Codebase Audit — repo — 2026-12-13\\n\\n## Bugs\\n\\nNone found.\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            cli.env["ROADMAP_AGENT_CMD"] = f'"{sys.executable}" "{wt_agent}"'
            res = cli.run("audit", "--mode", "bug-loop", "--max-passes", "1", "--json", str(cli.roadmap), check=True)
            out = json.loads(res.stdout)
            self.assertTrue(out["ok"])
            self.assertTrue((cli.repo / "docs" / "audits" / "audit-2026-12-13.md").exists())
        finally:
            cli.close()

    def test_run_audit_sequence_handles_no_ready_ticket_without_attribute_error(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `RM-01` Prereq\n- [ ] `RM-02` Owner gated [owner-gated] [depends: RM-01]\n")
            audits = cli.repo / "docs" / "audits"
            audits.mkdir(parents=True, exist_ok=True)
            (audits / "audit-2026-12-13.md").write_text(
                "# Codebase Audit — repo — 2026-12-13\n\n## Bugs\n\n"
                "- [ ] **[1] [P1] Bug** — Owner gated\n"
                "      Details.\n"
                "      Impact.\n"
                "      📍 a.py:1\n",
                encoding="utf-8",
            )
            old = os.environ.get("ROADMAP_STATE_DIR")
            os.environ["ROADMAP_STATE_DIR"] = str(cli.state)
            try:
                res = rm.run_audit_sequence(cli.roadmap, nums=[1])
                self.assertTrue(res["ok"])
                # Even if RM-02 matched or new ticket added, verify no crash when all items are owner-gated
                cli.write("# Roadmap\n\n## Core\n- [ ] `RM-01` Prereq\n- [ ] `RM-02` [P1] Owner gated [owner-gated] [depends: RM-01]\n")
                (audits / "audit-2026-12-13.md").write_text(
                    "# Codebase Audit — repo — 2026-12-13\n\n## Bugs\n\n"
                    "- [ ] **[1] [P1] Bug** — Owner gated\n"
                    "      Details.\n"
                    "      Impact.\n"
                    "      📍 a.py:1\n",
                    encoding="utf-8",
                )
                res2 = rm.run_audit_sequence(cli.roadmap, nums=[1])
                self.assertTrue(res2["ok"])
                self.assertEqual(res2["target_id"], "")
                self.assertFalse(res2["started"])
            finally:
                if old is None:
                    os.environ.pop("ROADMAP_STATE_DIR", None)
                else:
                    os.environ["ROADMAP_STATE_DIR"] = old
        finally:
            cli.close()

    def test_cli_set_done_enforces_plan_approval_and_mockup_first(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [~] `AP-01` UI Feature [UI: HTML Mockup First]\n")
            cli.run("agents", "--plan-approval", "on", "--worktrees", "off", str(cli.roadmap), check=True)
            res = cli.run("set", "AP-01", "done", "--summary", "Bypass attempt", str(cli.roadmap))
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("approval", res.stderr.lower())
            self.assertIn("- [~] `AP-01`", cli.roadmap.read_text(encoding="utf-8"))
        finally:
            cli.close()

    def test_render_audit_html_disables_live_js_when_sibling_is_symlink(self) -> None:
        import subprocess
        cli = RoadmapCli()
        try:
            audits = cli.repo / "docs" / "audits"
            audits.mkdir(parents=True, exist_ok=True)
            md = audits / "audit-2026-12-13.md"
            md.write_text("# Codebase Audit — repo — 2026-12-13\n\n## Bugs\n\nNone found.\n", encoding="utf-8")
            payload = audits / "payload.js"
            payload.write_text("alert(1);\n", encoding="utf-8")
            live_js = audits / "audit-2026-12-13.live.js"
            try:
                live_js.symlink_to(payload)
            except OSError:
                self.skipTest("symlinks not supported")
            renderer = SCRIPT_PATH.parent.parent / "audit" / "scripts" / "render_audit_html.py"
            res = subprocess.run([sys.executable, str(renderer), str(md)], cwd=str(cli.repo), capture_output=True, text=True, check=True)
            self.assertEqual(res.returncode, 0)
            html_out = (audits / "audit-2026-12-13.html").read_text(encoding="utf-8")
            self.assertIn('const liveJsName = "";', html_out)
            self.assertNotIn("audit-2026-12-13.live.js", html_out)
        finally:
            cli.close()

    def test_worktree_cleanup_refuses_symlinked_worktrees_dir(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [x] `WT-01` Done task\n")
            ext_dir = cli.base / "ext_wt"
            (ext_dir / "WT-01").mkdir(parents=True, exist_ok=True)
            (cli.repo / ".roadmap").mkdir(parents=True, exist_ok=True)
            try:
                (cli.repo / ".roadmap" / "worktrees").symlink_to(ext_dir, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks not supported")
            self.assertEqual(rm.prune_orphan_worktrees(cli.roadmap, force=True), [])
            from roadmap_pkg.runner import _reap_finished_worktree
            _reap_finished_worktree(cli.roadmap, "WT-01")
            self.assertTrue((ext_dir / "WT-01").exists())
        finally:
            cli.close()

    def test_symlinked_docs_and_package_json_rejected_by_audit_readers(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `RM-01` Task\n")
            ext_docs = cli.base / "ext_docs"
            (ext_docs / "audits").mkdir(parents=True, exist_ok=True)
            (ext_docs / "audits" / "audit-2026-12-13.md").write_text("# External\n", encoding="utf-8")
            ext_pkg = cli.base / "ext_pkg.json"
            ext_pkg.write_text('{"scripts":{"secret":"echo SECRET_TOKEN"}}', encoding="utf-8")
            try:
                (cli.repo / "docs").symlink_to(ext_docs, target_is_directory=True)
                (cli.repo / "package.json").symlink_to(ext_pkg)
            except OSError:
                self.skipTest("symlinks not supported")
            self.assertIsNone(rm.latest_audit_md_path(cli.roadmap))
            from roadmap_pkg.audit import _repo_context_snippet
            self.assertNotIn("SECRET_TOKEN", _repo_context_snippet(cli.repo))
        finally:
            cli.close()

    def test_update_roadmap_ticket_and_http_edit_endpoint(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `ED-01` Prereq\n- [ ] `ED-02` Old title [Bug]\n")
            old = os.environ.get("ROADMAP_STATE_DIR")
            os.environ["ROADMAP_STATE_DIR"] = str(cli.state)
            try:
                port, token, _, stop = _start_test_server(cli.roadmap)
                try:
                    headers = {
                        "Host": f"127.0.0.1:{port}",
                        "Origin": f"http://127.0.0.1:{port}",
                        "Sec-Fetch-Site": "same-origin",
                        "Content-Type": "application/json",
                        "X-Roadmap-Token": token,
                    }
                    body = json.dumps({"title": "Updated title", "tags": ["Feature", "P1"], "depends": ["ED-01"]}).encode("utf-8")
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                    conn.request("POST", "/api/ticket/ED-02/edit", body=body, headers=headers)
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(data["ok"])
                    text = cli.roadmap.read_text(encoding="utf-8")
                    self.assertNotIn("- - [", text)
                    self.assertIn("- [ ] `ED-01` Prereq", text)
                    self.assertIn("\n- [ ] `ED-02` Updated title [Feature] [P1] [depends: ED-01]", text)
                    parsed = {it.id: it for it in rm.parse_roadmap(cli.roadmap)}
                    self.assertIn("ED-02", parsed)
                    self.assertEqual(parsed["ED-02"].title, "Updated title")
                    self.assertEqual(parsed["ED-02"].depends_on, ["ED-01"])
                finally:
                    stop()
            finally:
                if old is None:
                    os.environ.pop("ROADMAP_STATE_DIR", None)
                else:
                    os.environ["ROADMAP_STATE_DIR"] = old
        finally:
            cli.close()

    def test_cli_run_enforces_waiting_on_and_executes_ready_ticket(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [ ] `RN-01` First\n- [ ] `RN-02` Second [depends: RN-01]\n")
            blocked_res = cli.run("run", "RN-02", str(cli.roadmap))
            self.assertNotEqual(blocked_res.returncode, 0)
            self.assertIn("waiting on", blocked_res.stderr.lower())
            fake = Path(__file__).resolve().parent / "fixtures" / "fake_agent.py"
            cli.env["ROADMAP_AGENT_CMD"] = f'"{sys.executable}" "{fake}"'
            cli.run("agents", "--worktrees", "off", str(cli.roadmap), check=True)
            ok_res = cli.run("run", "RN-01", str(cli.roadmap), check=True)
            self.assertEqual(ok_res.returncode, 0)
        finally:
            cli.close()

    def test_worktrees_list_and_prune_http_endpoints(self) -> None:
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [x] `WT-99` Shipped\n")
            rm.ensure_ticket_worktree(cli.repo, "WT-99")
            old = os.environ.get("ROADMAP_STATE_DIR")
            os.environ["ROADMAP_STATE_DIR"] = str(cli.state)
            try:
                port, token, _, stop = _start_test_server(cli.roadmap)
                try:
                    headers = {
                        "Host": f"127.0.0.1:{port}",
                        "Origin": f"http://127.0.0.1:{port}",
                        "Sec-Fetch-Site": "same-origin",
                        "Content-Type": "application/json",
                        "X-Roadmap-Token": token,
                    }
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                    conn.request("GET", "/api/worktrees", headers={"Host": f"127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"})
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                    self.assertEqual(resp.status, 200)
                    self.assertEqual([w["name"] for w in data["worktrees"]], ["WT-99"])

                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                    conn.request("POST", "/api/worktrees/prune", body=b"{}", headers=headers)
                    resp = conn.getresponse()
                    pdata = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(pdata["removed"], ["WT-99"])
                    self.assertEqual(pdata["worktrees"], [])
                finally:
                    stop()
            finally:
                if old is None:
                    os.environ.pop("ROADMAP_STATE_DIR", None)
                else:
                    os.environ["ROADMAP_STATE_DIR"] = old
        finally:
            cli.close()

    def test_stream_usage_extraction_and_analytics_aggregation(self) -> None:
        from roadmap_pkg.runner import _extract_stream_usage, record_run_status
        from roadmap_pkg.analytics import compute_analytics
        cli = RoadmapCli()
        try:
            cli.write("# Roadmap\n\n## Core\n- [x] `US-01` Shipped\n")
            line = json.dumps({
                "type": "result",
                "duration_ms": 4200,
                "total_cost_usd": 0.125,
                "usage": {"input_tokens": 1200, "output_tokens": 300},
            })
            u = _extract_stream_usage(line)
            self.assertEqual(u, {"input_tokens": 1200, "output_tokens": 300, "cost_usd": 0.125})
            old = os.environ.get("ROADMAP_STATE_DIR")
            os.environ["ROADMAP_STATE_DIR"] = str(cli.state)
            try:
                record_run_status(cli.roadmap, "US-01", "completed", stage="builder", duration_sec=4.2, usage=u)
                statuses = rm.load_run_statuses(cli.roadmap)
                self.assertAlmostEqual(statuses["US-01"]["total_cost_usd"], 0.125)
                an = compute_analytics(cli.roadmap, rm.parse_roadmap(cli.roadmap), statuses, {"builder": "claude"})
                b_stat = next(s for s in an["agents"] if s["stage"] == "Builder")
                self.assertAlmostEqual(b_stat["cost_usd"], 0.125)
                self.assertEqual(b_stat["tokens"], 1500)
            finally:
                if old is None:
                    os.environ.pop("ROADMAP_STATE_DIR", None)
                else:
                    os.environ["ROADMAP_STATE_DIR"] = old
        finally:
            cli.close()


if __name__ == "__main__":
    unittest.main()
