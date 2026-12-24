"""Unit and integration tests for the roadmap skill scripts (stdlib unittest only).

Installer checks live in tests/test_install.py.
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from _support import commit_all, init_git_repo

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "plugins" / "roadmap" / "skills" / "roadmap"
SCRIPT_PATH = SKILL_DIR / "scripts" / "roadmap.py"
TEMPLATE_PATH = SKILL_DIR / "scripts" / "board_template.html"

_spec = importlib.util.spec_from_file_location("roadmap_mod", SCRIPT_PATH)
assert _spec and _spec.loader
roadmap = importlib.util.module_from_spec(_spec)
sys.modules["roadmap_mod"] = roadmap
_spec.loader.exec_module(roadmap)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ParserAndSortTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_state = os.environ.get("ROADMAP_STATE_DIR")
        os.environ["ROADMAP_STATE_DIR"] = str(self.root / "_state")

    def tearDown(self) -> None:
        if self.old_state is None:
            os.environ.pop("ROADMAP_STATE_DIR", None)
        else:
            os.environ["ROADMAP_STATE_DIR"] = self.old_state
        self.tmp.cleanup()

    def test_parse_checkbox_and_topological_sort(self) -> None:
        rm = self.root / "ROADMAP.md"
        rm.write_text(
            "# Roadmap\n\n"
            "## Phase 1\n"
            "- [ ] APP-02 Build UI [depends: APP-01] [UI: HTML Mockup First]\n"
            "- [ ] APP-01 Setup DB\n"
            "- [x] APP-00 Init repo\n",
            encoding="utf-8",
        )
        items = roadmap.parse_roadmap(rm)
        ids = [it.id for it in items]
        self.assertLess(ids.index("APP-01"), ids.index("APP-02"))
        by_id = {it.id: it for it in items}
        self.assertEqual(by_id["APP-00"].status, "done")
        self.assertEqual(by_id["APP-01"].waiting_on, [])
        self.assertEqual(by_id["APP-02"].waiting_on, ["APP-01"])

    def test_parse_story_headings_and_set_status(self) -> None:
        rm = self.root / "ROADMAP.md"
        rm.write_text(
            "# Roadmap\n\n"
            "## Epic 1 — Core\n"
            "### STORY-101 — Add parser\n"
            "- Status: `todo`\n"
            "- Depends: none\n"
            "Implement parser.\n",
            encoding="utf-8",
        )
        items = roadmap.parse_roadmap(rm)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].id, "STORY-101")
        self.assertEqual(items[0].status, "todo")

        ok = roadmap.set_item_status(rm, "STORY-101", "done", "abc1234", "Added parser", ["Covered edge cases"])
        self.assertTrue(ok)
        updated = roadmap.parse_roadmap(rm)
        self.assertEqual(updated[0].status, "done")
        txt = rm.read_text(encoding="utf-8")
        self.assertIn("abc1234", txt)
        self.assertIn("Added parser", txt)

    def test_cycle_breaks_deterministically(self) -> None:
        rm = self.root / "ROADMAP.md"
        rm.write_text(
            "# Roadmap\n\n"
            "## Core\n"
            "- [ ] CYC-01 First [depends: CYC-02]\n"
            "- [ ] CYC-02 Second [depends: CYC-01]\n",
            encoding="utf-8",
        )
        items = roadmap.parse_roadmap(rm)
        self.assertEqual({it.id for it in items}, {"CYC-01", "CYC-02"})

    def test_blocked_by_dependency_tag_does_not_force_blocked_status(self) -> None:
        rm = self.root / "ROADMAP.md"
        rm.write_text(
            "# Roadmap\n\n"
            "## Core\n"
            "- [x] APP-01 Done dep\n"
            "- [ ] APP-02 Ready now [blocked-by: APP-01]\n"
            "- [ ] APP-03 Actually blocked [blocked]\n",
            encoding="utf-8",
        )
        by_id = {it.id: it for it in roadmap.parse_roadmap(rm)}
        self.assertEqual(by_id["APP-02"].status, "todo")
        self.assertEqual(by_id["APP-02"].waiting_on, [])
        self.assertEqual(by_id["APP-03"].status, "blocked")

    def test_mockup_first_tag_gates_builder_prompt_until_approved(self) -> None:
        rm = self.root / "ROADMAP.md"
        rm.write_text("# Roadmap\n\n## UI\n- [ ] UI-01 Settings screen [UI: HTML Mockup First]\n", encoding="utf-8")
        item = roadmap.parse_roadmap(rm)[0]
        plan = roadmap.plan_path_for(rm, item.id)
        prompts_before = roadmap._stage_prompts(item, rm, plan, has_planner=True, has_tester=False)
        self.assertIn("Build ONLY a standalone HTML mockup", prompts_before["builder"])
        self.assertNotIn("Finish the ticket by running:", prompts_before["builder"])

        fb = roadmap.feedback_path_for(rm, item.id)
        fb.parent.mkdir(parents=True, exist_ok=True)
        fb.write_text("- [2026-12-06T00:00:00Z] [APPROVED] Looks great\n", encoding="utf-8")
        prompts_after = roadmap._stage_prompts(item, rm, plan, has_planner=True, has_tester=False)
        self.assertNotIn("Build ONLY a standalone HTML mockup", prompts_after["builder"])
        self.assertIn("Finish the ticket by running:", prompts_after["builder"])

    def test_run_status_surfaces_failed_state_in_board_state(self) -> None:
        rm = self.root / "ROADMAP.md"
        rm.write_text("# Roadmap\n\n## Core\n- [~] APP-01 Failing run\n", encoding="utf-8")
        roadmap.record_run_status(rm, "APP-01", "failed", stage="builder", exit_code=2, message="Builder failed")
        enriched, _, _ = roadmap.build_board_state(roadmap.parse_roadmap(rm), "demo", rm)
        self.assertEqual(enriched[0]["run_status"]["state"], "failed")
        self.assertEqual(enriched[0]["run_status"]["exit_code"], 2)

    def test_analyze_dependencies_reports_missing_cycles_and_critical_path(self) -> None:
        rm = self.root / "ROADMAP.md"
        rm.write_text(
            "# Roadmap\n\n## Core\n"
            "- [ ] CP-01 Start\n"
            "- [ ] CP-02 Middle [depends: CP-01]\n"
            "- [ ] CP-03 End [depends: CP-02, GHOST-99]\n"
            "- [ ] CY-01 Cycle A [depends: CY-02]\n"
            "- [ ] CY-02 Cycle B [depends: CY-01]\n",
            encoding="utf-8",
        )
        info = roadmap.analyze_dependencies(roadmap.parse_roadmap(rm))
        self.assertEqual(info["critical_path"], ["CP-01", "CP-02", "CP-03"])
        self.assertEqual(set(info["cycles"]), {"CY-01", "CY-02"})
        self.assertEqual(info["missing_deps"], [{"id": "CP-03", "missing": ["GHOST-99"]}])

    def test_grok_cli_supported_and_stage_timeout_enforced(self) -> None:
        self.assertIn("grok", roadmap.SUPPORTED_CLIS)
        rm = self.root / "ROADMAP.md"
        rm.write_text("# Roadmap\n\n## Core\n- [~] TO-01 Slow job\n", encoding="utf-8")
        roadmap.save_config(rm, {"stage_timeout_sec": 1, "worktrees": False, "roles": {"planner": "none", "builder": "custom", "tester": "none"}})
        old_cmd = os.environ.get("ROADMAP_AGENT_CMD")
        os.environ["ROADMAP_AGENT_CMD"] = f"{sys.executable} -c 'import time; time.sleep(5)'"
        try:
            rc = roadmap.run_ticket_pipeline(rm, "TO-01")
        finally:
            if old_cmd is None:
                os.environ.pop("ROADMAP_AGENT_CMD", None)
            else:
                os.environ["ROADMAP_AGENT_CMD"] = old_cmd
        self.assertEqual(rc, 124)
        statuses = roadmap.load_run_statuses(rm)
        self.assertEqual(statuses["TO-01"]["state"], "failed")
        self.assertEqual(statuses["TO-01"]["exit_code"], 124)

    def test_parallel_active_runs_tracked_per_ticket(self) -> None:
        rm = self.root / "ROADMAP.md"
        rm.write_text("# Roadmap\n\n## Core\n- [~] P-01 First\n- [~] P-02 Second\n", encoding="utf-8")
        rdir = roadmap.runs_dir_for(rm)
        rdir.mkdir(parents=True, exist_ok=True)
        for tid in ("P-01", "P-02"):
            ap = roadmap.active_run_path_for(rm, tid)
            roadmap.write_text_atomic(
                ap,
                json.dumps({"id": tid, "pid": os.getpid(), "stage": "builder", "agent": "custom"}) + "\n",
                allowed_root=ap.parent,
            )
        runs = roadmap.active_runs_info(rm)
        self.assertEqual({r["id"] for r in runs}, {"P-01", "P-02"})
        self.assertEqual(roadmap.active_run_info(rm, item_id="P-02")["id"], "P-02")


class SecurityBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_state = os.environ.get("ROADMAP_STATE_DIR")
        os.environ["ROADMAP_STATE_DIR"] = str(self.root / "_state")

    def tearDown(self) -> None:
        if self.old_state is None:
            os.environ.pop("ROADMAP_STATE_DIR", None)
        else:
            os.environ["ROADMAP_STATE_DIR"] = self.old_state
        self.tmp.cleanup()

    def test_template_placeholder_injection_is_blocked(self) -> None:
        rm = self.root / "ROADMAP.md"
        rm.write_text(
            "# Roadmap\n\n## Core\n- [ ] RM-01 <img src=x onerror=alert(1)> __META_JSON__\n",
            encoding="utf-8",
        )
        items = roadmap.parse_roadmap(rm)
        html_out = roadmap.render_board_html(items, "__ITEMS_JSON__", rm)
        self.assertIn("<em>__ITEMS_JSON__</em>", html_out)
        self.assertNotIn("<img src=x", html_out)
        # Ensure embedded JS parses cleanly
        m = re.search(r"<script>(.*)</script>", html_out, re.S)
        self.assertIsNotNone(m)

    def test_symlink_and_extension_guards_in_mockup_resolution(self) -> None:
        repo = self.root / "repo"
        mockups = repo / "docs" / "mockups"
        mockups.mkdir(parents=True)
        outside = self.root / "secret.html"
        outside.write_text("SECRET", encoding="utf-8")
        (mockups / "ok.html").write_text("<h1>OK</h1>", encoding="utf-8")
        (mockups / "notes.txt").write_text("TXT", encoding="utf-8")
        (mockups / "leak.html").symlink_to(outside)

        self.assertIsNotNone(roadmap.resolve_ticket_mockup(repo, "RM-01", "ok.html"))
        self.assertIsNone(roadmap.resolve_ticket_mockup(repo, "RM-01", "notes.txt"))
        self.assertIsNone(roadmap.resolve_ticket_mockup(repo, "RM-01", "leak.html"))
        self.assertIsNone(roadmap.resolve_ticket_mockup(repo, "..", "ok.html"))

    def test_repo_committed_config_is_not_trusted(self) -> None:
        repo = self.root / "untrusted"
        (repo / ".roadmap").mkdir(parents=True)
        (repo / ".roadmap" / "config.json").write_text(json.dumps({"auto_start": True, "worktrees": False}), encoding="utf-8")
        rm = repo / "ROADMAP.md"
        rm.write_text("# Roadmap\n\n## Core\n- [ ] RM-01 Task\n", encoding="utf-8")
        cfg = roadmap.load_config(rm)
        self.assertFalse(cfg["auto_start"])
        self.assertTrue(cfg["worktrees"])

    def test_invalid_server_json_port_is_ignored(self) -> None:
        repo = self.root / "badport"
        repo.mkdir(parents=True)
        rm = repo / "ROADMAP.md"
        rm.write_text("# Roadmap\n\n## Core\n- [ ] RM-01 Task\n", encoding="utf-8")
        sp = roadmap.server_state_path(rm)
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(json.dumps({"port": '47950" onclick="alert(1)'}), encoding="utf-8")
        _, meta, _ = roadmap.build_board_state(roadmap.parse_roadmap(rm), "badport", rm)
        self.assertIsNone(meta["server_url"])

    def test_repo_local_pid_files_are_ignored(self) -> None:
        repo = self.root / "pidrepo"
        (repo / ".roadmap" / "runs").mkdir(parents=True)
        rm = repo / "ROADMAP.md"
        rm.write_text("# Roadmap\n\n## Core\n- [ ] RM-01 Task\n", encoding="utf-8")
        (repo / ".roadmap" / "runs" / "audit-active.json").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        (repo / ".roadmap" / "runs" / "RM-01-active.json").write_text(json.dumps({"pid": os.getpid(), "id": "RM-01"}), encoding="utf-8")
        self.assertIsNone(roadmap.active_audit_info(rm))
        self.assertEqual(roadmap.active_runs_info(rm), [])

    def test_apply_ticket_enrichments_strips_newlines_and_control_tags(self) -> None:
        repo = self.root / "enrich_inj"
        repo.mkdir(parents=True)
        rm = repo / "ROADMAP.md"
        rm.write_text("# Roadmap\n\n## Core\n- [ ] RM-01 Thin task\n", encoding="utf-8")
        res = roadmap.apply_ticket_enrichments(
            rm,
            [{
                "id": "RM-01",
                "title": "Clean title [blocked] [depends: RM-99]\n- [ ] `RM-99` [P0] Forged ticket",
                "files": ["app.py\n- [ ] `RM-98` Forged"],
                "story": "As a dev\n- [ ] Forged",
            }],
        )
        self.assertTrue(res["ok"])
        items = roadmap.parse_roadmap(rm)
        self.assertEqual([i.id for i in items], ["RM-01"])
        self.assertNotIn("blocked", items[0].status)
        self.assertEqual(items[0].depends_on, [])


class WorktreeSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_state = os.environ.get("ROADMAP_STATE_DIR")
        os.environ["ROADMAP_STATE_DIR"] = str(self.root / "_state")

    def tearDown(self) -> None:
        if self.old_state is None:
            os.environ.pop("ROADMAP_STATE_DIR", None)
        else:
            os.environ["ROADMAP_STATE_DIR"] = self.old_state
        self.tmp.cleanup()

    def _init_repo(self) -> Path:
        repo = self.root / "gitrepo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        (repo / "ROADMAP.md").write_text("# Roadmap\n\n## Core\n- [~] RM-01 Work\n", encoding="utf-8")
        (repo / "a.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
        return repo

    def test_dirty_worktree_refuses_finish(self) -> None:
        repo = self._init_repo()
        wt_info = roadmap.ensure_ticket_worktree(repo, "RM-01")
        self.assertIsNotNone(wt_info)
        wt, _ = wt_info
        (wt / "uncommitted.txt").write_text("wip\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            roadmap.finish_active(repo / "ROADMAP.md", "done", None)
        self.assertTrue((wt / "uncommitted.txt").exists())
        items = roadmap.parse_roadmap(repo / "ROADMAP.md")
        self.assertEqual(items[0].status, "in_progress")

    def test_clean_worktree_merges_and_cleans_up(self) -> None:
        repo = self._init_repo()
        wt_info = roadmap.ensure_ticket_worktree(repo, "RM-01")
        self.assertIsNotNone(wt_info)
        wt, _ = wt_info
        (wt / "feature.txt").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", "feature.txt"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "add feature"], check=True)

        done_item, _ = roadmap.finish_active(repo / "ROADMAP.md", "Shipped feature", None)
        self.assertIsNotNone(done_item)
        self.assertTrue((repo / "feature.txt").exists())
        self.assertFalse(wt.exists())

    def test_set_done_refuses_while_branch_has_unmerged_commits(self) -> None:
        repo = self._init_repo()
        wt_info = roadmap.ensure_ticket_worktree(repo, "RM-01")
        self.assertIsNotNone(wt_info)
        wt, branch = wt_info
        (wt / "feature.txt").write_text("unmerged\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", "feature.txt"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "work on branch"], check=True)

        rm = repo / "ROADMAP.md"
        with self.assertRaises(RuntimeError) as ctx:
            roadmap.set_item_status(rm, "RM-01", "done", None)
        self.assertIn(branch, str(ctx.exception))
        self.assertEqual(roadmap.parse_roadmap(rm)[0].status, "in_progress")

        cli_res = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "set", "RM-01", "done", str(rm)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        self.assertEqual(cli_res.returncode, 1)
        self.assertIn(branch, cli_res.stderr)
        self.assertEqual(roadmap.parse_roadmap(rm)[0].status, "in_progress")

        # Non-done transitions remain allowed while branch is unmerged
        self.assertTrue(
            roadmap.set_item_status(
                rm, "RM-01", "blocked", None, blocked_reason="Waiting on review", blocked_resolve="Approve PR and merge"
            )
        )
        self.assertEqual(roadmap.parse_roadmap(rm)[0].status, "blocked")

        # Once merged into HEAD, marking done succeeds
        subprocess.run(["git", "-C", str(repo), "merge", "--no-edit", "-q", branch], check=True)
        self.assertTrue(roadmap.set_item_status(rm, "RM-01", "done", None))
        self.assertEqual(roadmap.parse_roadmap(rm)[0].status, "done")

    def test_set_done_refuses_when_worktree_has_uncommitted_changes(self) -> None:
        repo = self._init_repo()
        wt_info = roadmap.ensure_ticket_worktree(repo, "RM-01")
        self.assertIsNotNone(wt_info)
        wt, _ = wt_info
        (wt / "wip.txt").write_text("dirty\n", encoding="utf-8")

        rm = repo / "ROADMAP.md"
        with self.assertRaises(RuntimeError) as ctx:
            roadmap.set_item_status(rm, "RM-01", "done", None)
        self.assertIn("uncommitted", str(ctx.exception))
        self.assertEqual(roadmap.parse_roadmap(rm)[0].status, "in_progress")

    def test_write_board_auto_ignores_roadmap_dir(self) -> None:
        repo = self._init_repo()
        roadmap.write_board_atomic(repo / ".roadmap" / "board.html", "<html></html>")
        self.assertTrue((repo / ".roadmap" / ".gitignore").exists())
        self.assertIn(".roadmap/", (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8"))

    def test_first_run_seeds_repo_gitignore_with_common_agent_folders(self) -> None:
        repo = self._init_repo()
        (repo / ".gitignore").write_text("node_modules/\n.claude-flow\n", encoding="utf-8")
        roadmap.ensure_roadmap_gitignored(repo)
        gi_text = (repo / ".gitignore").read_text(encoding="utf-8")
        gi_lines = [ln.strip() for ln in gi_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        # Existing .claude-flow (without trailing slash) is recognized and not duplicated
        self.assertIn(".claude-flow", gi_lines)
        self.assertNotIn(".claude-flow/", gi_lines)
        for expected in (
            ".roadmap/",
            ".swarm/",
            ".skilvault/",
            ".arc/",
            ".superpowers/",
            ".agentic-qe/",
            ".playwright-mcp/",
            "ruvector.db*",
            "agentdb.rvf*",
        ):
            self.assertIn(expected, gi_lines)
        # Verify git treats .claude-flow/ and .arc/ as ignored immediately
        for d in (".claude-flow", ".arc", ".swarm", ".superpowers"):
            (repo / d).mkdir(exist_ok=True)
            (repo / d / "state.json").write_text("{}\n", encoding="utf-8")
        st = subprocess.check_output(
            ["git", "-C", str(repo), "status", "--porcelain", "--", ".claude-flow", ".arc", ".swarm", ".superpowers"],
            text=True,
        ).strip()
        self.assertEqual(st, "")
        # After first run, if user deliberately edits .gitignore to remove an entry, second run does not re-add it
        edited = "\n".join(ln for ln in gi_text.splitlines() if ln.strip() != ".superpowers/") + "\n"
        (repo / ".gitignore").write_text(edited, encoding="utf-8")
        roadmap.ensure_roadmap_gitignored(repo)
        self.assertNotIn(".superpowers/", (repo / ".gitignore").read_text(encoding="utf-8").splitlines())

    def test_secondary_worktree_does_not_seed_dirty_gitignore(self) -> None:
        repo = self._init_repo()
        wt_info = roadmap.ensure_ticket_worktree(repo, "RM-01")
        self.assertIsNotNone(wt_info)
        assert wt_info is not None
        wt_path, _ = wt_info
        self.assertFalse((wt_path / ".gitignore").exists())
        roadmap.ensure_roadmap_gitignored(wt_path)
        self.assertFalse((wt_path / ".gitignore").exists())

    def test_untracked_seeded_gitignore_does_not_block_worktree_gitignore_merge(self) -> None:
        repo = self._init_repo()
        # First-run seeding creates untracked .gitignore in main repo
        roadmap.ensure_roadmap_gitignored(repo)
        self.assertTrue((repo / ".gitignore").exists())
        wt_info = roadmap.ensure_ticket_worktree(repo, "RM-01")
        self.assertIsNotNone(wt_info)
        assert wt_info is not None
        wt_path, _ = wt_info
        # Ticket branch creates and commits its own .gitignore (e.g. Cargo target/)
        (wt_path / ".gitignore").write_text("target/\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt_path), "add", ".gitignore"], check=True)
        subprocess.run(["git", "-C", str(wt_path), "commit", "-q", "-m", "chore: ignore target"], check=True)
        ok, err = roadmap.merge_and_cleanup_worktree(repo, "RM-01")
        self.assertTrue(ok, err)
        merged_gi = (repo / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("target/", merged_gi)
        self.assertIn(".claude-flow/", merged_gi)
        self.assertIn(".roadmap/", merged_gi)

    def test_prune_orphan_worktrees_removes_done_only(self) -> None:
        repo = self._init_repo()
        wt_info = roadmap.ensure_ticket_worktree(repo, "RM-01")
        self.assertIsNotNone(wt_info)
        # While RM-01 is in_progress, default prune leaves it alone
        self.assertEqual(roadmap.prune_orphan_worktrees(repo / "ROADMAP.md"), [])
        # Once marked done, prune removes it
        roadmap.set_item_status(repo / "ROADMAP.md", "RM-01", "done", None, "Done")
        pruned = roadmap.prune_orphan_worktrees(repo / "ROADMAP.md")
        self.assertEqual(pruned, ["RM-01"])
        self.assertFalse((repo / ".roadmap" / "worktrees" / "RM-01").exists())


class ContentSecurityPolicyTests(unittest.TestCase):
    def test_hashed_inline_csp_allows_exactly_the_inline_blocks(self) -> None:
        import base64
        import hashlib
        from roadmap_pkg import server as server_mod

        def sha(text: str) -> str:
            return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode() + "'"

        doc = "<html><style>\nbody{color:red}\n</style><p>x</p><script>\nconsole.log(1)\n</script></html>"
        csp = server_mod._hashed_inline_csp(doc)
        self.assertIn(f"script-src {sha(chr(10) + 'console.log(1)' + chr(10))};", csp)
        self.assertIn(f"style-src-elem {sha(chr(10) + 'body{color:red}' + chr(10))};", csp)
        self.assertNotRegex(csp, r"script-src[^;]*unsafe-inline")
        self.assertIn("default-src 'none'", csp)
        # A document with no inline blocks allows no script at all
        self.assertIn("script-src 'none'", server_mod._hashed_inline_csp("<p>plain</p>"))
        self.assertTrue(csp.startswith("sandbox allow-scripts;"))
        self.assertNotIn("allow-same-origin", csp)
        self.assertNotIn("allow-popups", csp)

    def test_nonce_only_tags_bare_script_and_style(self) -> None:
        from roadmap_pkg import server as server_mod

        out = server_mod._with_csp_nonce('<style>a{}</style><script>x()</script><script src="/x.js"></script>', "N1")
        self.assertEqual(out, '<style nonce="N1">a{}</style><script nonce="N1">x()</script><script src="/x.js"></script>')

    def test_worktree_symlink_cannot_delete_external_claude_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            ext = base / "fake_home"
            (ext / ".claude").mkdir(parents=True)
            sentinel = ext / ".claude" / "keep.txt"
            sentinel.write_text("safe", encoding="utf-8")
            repo.mkdir()
            init_git_repo(repo)
            (repo / "README.md").write_text("# hi\n", encoding="utf-8")
            commit_all(repo, "init")
            wt_dir = repo / ".roadmap" / "worktrees"
            wt_dir.mkdir(parents=True)
            link = wt_dir / "RM-01"
            try:
                link.symlink_to(ext, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable on this platform")
            ok, msg = roadmap.merge_and_cleanup_worktree(repo, "RM-01", auto_commit=True)
            self.assertFalse(ok)
            self.assertIn("unsafe", msg.lower())
            self.assertTrue(sentinel.exists())
            self.assertIsNone(roadmap.ensure_ticket_worktree(repo, "RM-01"))

    def test_parent_symlink_docs_blocked_for_audits_and_mockups(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            ext = base / "outside"
            (ext / "audits").mkdir(parents=True)
            (ext / "mockups").mkdir(parents=True)
            ext_audit = ext / "audits" / "audit-2026-01-01.md"
            ext_audit.write_text("# External\n", encoding="utf-8")
            ext_mock = ext / "mockups" / "m.html"
            ext_mock.write_text("<h1>ext</h1>", encoding="utf-8")
            repo.mkdir()
            rm = repo / "ROADMAP.md"
            rm.write_text("# R\n- [ ] RM-01 Task\n", encoding="utf-8")
            try:
                (repo / "docs").symlink_to(ext, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable on this platform")
            self.assertEqual(roadmap.list_audit_reports(rm), [])
            self.assertIsNone(roadmap.resolve_audit_md_path(rm, "docs/audits/audit-2026-01-01.md"))
            ok, _, deleted = roadmap.delete_audit_report(rm, "docs/audits/audit-2026-01-01.md")
            self.assertFalse(ok)
            self.assertEqual(deleted, [])
            self.assertTrue(ext_audit.exists())
            self.assertIsNone(roadmap.resolve_ticket_mockup(repo, "RM-01", "m.html"))

    def test_approval_files_isolated_from_plan_dir_and_finish_enforces_gates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            rm = repo / "ROADMAP.md"
            rm.write_text("# R\n- [~] UI-01 Build dashboard [UI: HTML Mockup First]\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"ROADMAP_STATE_DIR": str(Path(td) / "state")}):
                self.assertNotEqual(
                    roadmap.feedback_path_for(rm, "UI-01").parent,
                    roadmap.plan_path_for(rm, "UI-01").parent,
                )
                with self.assertRaises(RuntimeError) as ctx:
                    roadmap.finish_active(rm, "done", None, item_id="UI-01")
                self.assertIn("approval", str(ctx.exception).lower())


class HttpServerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_state = os.environ.get("ROADMAP_STATE_DIR")
        os.environ["ROADMAP_STATE_DIR"] = str(self.root / "_state")
        self.rm = self.root / "ROADMAP.md"
        self.rm.write_text("# Roadmap\n\n## Core\n- [ ] RM-01 First task\n", encoding="utf-8")
        mockups = self.root / "docs" / "mockups"
        mockups.mkdir(parents=True)
        (mockups / "rm-01.html").write_text("<h1>Mockup</h1>", encoding="utf-8")
        (mockups / "rm-01 preview.html").write_text("<h1>Spaced Mockup</h1>", encoding="utf-8")
        self.port = _free_port()
        self.server_log = open(self.root / "server.log", "wb")
        server_env = os.environ.copy()
        server_env.pop("ANTHROPIC_API_KEY", None)
        server_env["PATH"] = os.pathsep.join(
            d for d in server_env.get("PATH", "").split(os.pathsep)
            if d and not any(shutil.which(c, path=d) for c in ("claude", "codex", "agy", "grok"))
        )
        self.proc = subprocess.Popen(
            [sys.executable, str(SCRIPT_PATH), "serve", str(self.rm), "--port", str(self.port)],
            stdout=self.server_log,
            stderr=subprocess.STDOUT,
            env=server_env,
        )
        # Slow CI runners (macOS) can take a while to start Python; wait generously, then fail loudly.
        started, last_error = False, ""
        deadline = time.time() + 30.0
        while time.time() < deadline and self.proc.poll() is None:
            try:
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
                conn.request("GET", "/health", headers={"Host": f"127.0.0.1:{self.port}"})
                if conn.getresponse().status == 200:
                    conn.close()
                    started = True
                    break
            except OSError as exc:
                last_error = repr(exc)
                time.sleep(0.1)
        if not started:
            self.server_log.flush()
            output = (self.root / "server.log").read_text(encoding="utf-8", errors="replace")[-3000:]
            self.tearDown()
            self.fail(f"board server did not start (exit={self.proc.returncode}, last error={last_error})\n{output}")

    def tearDown(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.server_log.close()
        if self.old_state is None:
            os.environ.pop("ROADMAP_STATE_DIR", None)
        else:
            os.environ["ROADMAP_STATE_DIR"] = self.old_state
        self.tmp.cleanup()

    def _req(self, method: str, path: str, headers: dict[str, str] | None = None, body: bytes = b"") -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2.0)
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, resp_hdrs, data

    def test_rejected_post_with_large_body_still_gets_its_response(self) -> None:
        # The server rejects this before reading the body; it must drain it so the close is a FIN,
        # not an RST that makes macOS drop the 403 before the client reads it.
        body = b'{"pad":"' + b"x" * (512 * 1024) + b'"}'
        for _ in range(3):
            status, _, _ = self._req("POST", "/api/auto-start", headers={"Content-Type": "application/json"}, body=body)
            self.assertEqual(status, 403)
        status, _, _ = self._req("GET", "/health")
        self.assertEqual(status, 200)

    def test_host_csrf_csp_and_state_endpoints(self) -> None:
        # Bad Host rejected (DNS rebinding protection)
        status, _, _ = self._req("GET", "/health", headers={"Host": "evil.example:47950"})
        self.assertEqual(status, 403)

        # /health identifies the exact roadmap path so other repos don't reuse a reassigned port
        status, _, hbody = self._req("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(hbody)["roadmap"], str(self.rm.resolve()))
        self.assertTrue(roadmap._server_alive(self.port, expected_roadmap=self.rm))
        self.assertFalse(roadmap._server_alive(self.port, expected_roadmap=self.root / "OTHER.md"))

        # GET / returns token; static board.html does not leak it
        status, _, body = self._req("GET", "/")
        self.assertEqual(status, 200)
        m = re.search(r'"api_token":\s*"([^"]+)"', body.decode("utf-8"))
        self.assertIsNotNone(m)
        token = m.group(1)
        static_html = (self.root / ".roadmap" / "board.html").read_text(encoding="utf-8")
        self.assertNotIn(token, static_html)

        # GET /api/state returns items & fingerprint
        status, _, data = self._req("GET", "/api/state")
        self.assertEqual(status, 200)
        st = json.loads(data)
        self.assertEqual(len(st["items"]), 1)
        self.assertTrue(st["fingerprint"])

        # POST without application/json -> 415
        status, _, _ = self._req("POST", "/api/auto-start", headers={"Content-Type": "text/plain"}, body=b'{"enabled":true}')
        self.assertEqual(status, 415)

        # POST without token -> 403
        status, _, _ = self._req("POST", "/api/auto-start", headers={"Content-Type": "application/json"}, body=b'{"enabled":true}')
        self.assertEqual(status, 403)

        # POST with bad Origin -> 403
        status, _, _ = self._req(
            "POST",
            "/api/auto-start",
            headers={"Content-Type": "application/json", "Origin": "https://evil.example", "X-Roadmap-Token": token},
            body=b'{"enabled":false}',
        )
        self.assertEqual(status, 403)

        # POST malformed JSON with valid token -> 400
        status, _, _ = self._req(
            "POST",
            "/api/auto-start",
            headers={"Content-Type": "application/json", "X-Roadmap-Token": token},
            body=b"not-json",
        )
        self.assertEqual(status, 400)

        # POST valid JSON + token -> 200
        status, _, data = self._req(
            "POST",
            "/api/auto-start",
            headers={"Content-Type": "application/json", "X-Roadmap-Token": token},
            body=b'{"enabled":false}',
        )
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(data)["auto_start"])

        # GET /commits and GET /api/commits return HTTP 200
        status, _, c_html = self._req("GET", "/commits")
        self.assertEqual(status, 200)
        c_text = c_html.decode("utf-8")
        self.assertIn("Run Commits", c_text)
        self.assertIn(token, c_text)
        status, _, c_api = self._req("GET", "/api/commits")
        self.assertEqual(status, 200)
        self.assertIn("runs", json.loads(c_api))

        # GET /analytics and GET /api/analytics return HTTP 200
        status, _, a_html = self._req("GET", "/analytics")
        self.assertEqual(status, 200)
        a_text = a_html.decode("utf-8")
        self.assertIn("Roadmap Analytics", a_text)
        self.assertIn(token, a_text)
        status, _, a_api = self._req("GET", "/api/analytics?range=7d")
        self.assertEqual(status, 200)
        a_data = json.loads(a_api)
        self.assertEqual(a_data["range"], "7d")
        for key in ("kpis", "burndown", "mix", "epics", "agents", "daily", "hotspots"):
            self.assertIn(key, a_data)

        # GET /api/models returns HTTP 200 with models dict
        status, _, m_api = self._req("GET", "/api/models")
        self.assertEqual(status, 200)
        m_data = json.loads(m_api)
        self.assertIn("models", m_data)
        self.assertIn("fetched_at", m_data)

        # POST /api/ticket/RM-01/status updates ticket status and rejects invalid statuses
        status, _, _ = self._req(
            "POST",
            "/api/ticket/RM-01/status",
            headers={"Content-Type": "application/json", "X-Roadmap-Token": token},
            body=b'{"status":"bogus"}',
        )
        self.assertEqual(status, 400)
        # Blocking without reason/resolve is rejected
        status, _, _ = self._req(
            "POST",
            "/api/ticket/RM-01/status",
            headers={"Content-Type": "application/json", "X-Roadmap-Token": token},
            body=b'{"status":"blocked"}',
        )
        self.assertEqual(status, 400)
        status, _, data = self._req(
            "POST",
            "/api/ticket/RM-01/status",
            headers={"Content-Type": "application/json", "X-Roadmap-Token": token},
            body=b'{"status":"blocked","reason":"Waiting on API key","resolve":"Add API key to .env"}',
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["status"], "blocked")
        self.assertEqual(roadmap.parse_roadmap(self.rm)[0].status, "blocked")
        # Moving blocked ticket back to in_progress succeeds and clears blocked block
        status, _, data = self._req(
            "POST",
            "/api/ticket/RM-01/status",
            headers={"Content-Type": "application/json", "X-Roadmap-Token": token},
            body=b'{"status":"in_progress"}',
        )
        self.assertEqual(status, 200)
        self.assertEqual(roadmap.parse_roadmap(self.rm)[0].status, "in_progress")
        self.assertNotIn("**Blocked:**", self.rm.read_text(encoding="utf-8"))

        # POST /api/ticket/RM-01/comments stores comments and GET returns them
        status, _, _ = self._req(
            "POST",
            "/api/ticket/RM-01/comments",
            headers={"Content-Type": "application/json", "X-Roadmap-Token": token},
            body=b'{"body":"   "}',
        )
        self.assertEqual(status, 400)
        status, _, data = self._req(
            "POST",
            "/api/ticket/RM-01/comments",
            headers={"Content-Type": "application/json", "X-Roadmap-Token": token},
            body=b'{"body":"Use throwaway site only"}',
        )
        self.assertEqual(status, 200)
        payload = json.loads(data)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["comment"]["body"], "Use throwaway site only")
        status, _, data = self._req("GET", "/api/ticket/RM-01/comments")
        self.assertEqual(status, 200)
        self.assertTrue(any(c["body"] == "Use throwaway site only" for c in json.loads(data)["comments"]))

        # Every HTML page carries a nonce-based CSP that matches its inline <script>/<style> tags
        nonces = set()
        for page in ("/", "/commits", "/analytics"):
            status, hdrs, body = self._req("GET", page)
            self.assertEqual(status, 200, page)
            csp = hdrs.get("content-security-policy", "")
            m = re.search(r"script-src 'nonce-([A-Za-z0-9_-]+)';", csp)
            self.assertIsNotNone(m, f"{page}: {csp}")
            nonce = m.group(1)
            nonces.add(nonce)
            self.assertIn("default-src 'none'", csp)
            self.assertIn("connect-src 'self'", csp)
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertNotIn("unsafe-eval", csp)
            self.assertNotRegex(csp, r"script-src[^;]*unsafe-inline")
            text = body.decode("utf-8")
            self.assertIn(f'<script nonce="{nonce}">', text)
            self.assertIn(f'<style nonce="{nonce}">', text)
            self.assertNotIn("<script>", text)
        self.assertEqual(len(nonces), 3, "nonce must be fresh per response")
        # The static board.html written to disk is unchanged (no nonce)
        self.assertNotIn("nonce=", (self.root / ".roadmap" / "board.html").read_text(encoding="utf-8"))
        # Error pages produced by BaseHTTPRequestHandler.send_error get the locked-down fallback policy
        status, hdrs, _ = self._req("PUT", "/")
        self.assertEqual(status, 501)
        self.assertEqual(hdrs.get("content-security-policy"), "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

        # Mockup served with sandbox CSP and nosniff (including URL-encoded filenames)
        status, hdrs, _ = self._req("GET", "/api/mockup/RM-01/rm-01.html")
        self.assertEqual(status, 200)
        self.assertIn("sandbox", hdrs.get("content-security-policy", ""))
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        status, _, body = self._req("GET", "/api/mockup/RM-01/rm-01%20preview.html")
        self.assertEqual(status, 200)
        self.assertIn(b"Spaced Mockup", body)

        # GET /api/ticket/RM-01/plan and /diff return structured JSON
        pp = roadmap.plan_path_for(self.rm, "RM-01")
        pp.parent.mkdir(parents=True, exist_ok=True)
        pp.write_text("# Plan\n1. Do work\n", encoding="utf-8")
        status, _, pdata = self._req("GET", "/api/ticket/RM-01/plan")
        self.assertEqual(status, 200)
        self.assertIn("Do work", json.loads(pdata)["plan"])
        status, _, ddata = self._req("GET", "/api/ticket/RM-01/diff")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(ddata)["ok"])

    def test_additional_api_endpoints_and_chain_cancel(self) -> None:
        status, _, body = self._req("GET", "/")
        self.assertEqual(status, 200)
        m = re.search(r'"api_token"\s*:\s*"([^"]+)"', body.decode("utf-8"))
        self.assertIsNotNone(m)
        token = m.group(1)
        hdrs = {"Content-Type": "application/json", "X-Roadmap-Token": token}

        # GET /api/audit/latest, /api/commits/diff (invalid sha -> 400)
        status, _, aud = self._req("GET", "/api/audit/latest")
        self.assertEqual(status, 200)
        self.assertIn("exists", json.loads(aud))
        status, _, _ = self._req("GET", "/api/commits/diff?sha=bad&file=x.py")
        self.assertEqual(status, 400)

        # POST /api/enrich/scan, /api/enrich/apply, /api/resequence
        status, _, scan = self._req("POST", "/api/enrich/scan", headers=hdrs, body=b"{}")
        self.assertEqual(status, 200)
        self.assertIn("thin", json.loads(scan))
        status, _, app = self._req(
            "POST",
            "/api/enrich/apply",
            headers=hdrs,
            body=json.dumps({"drafts": [{"id": "RM-01", "title": "Enriched task", "story": "As a dev, I want X."}]}).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(app)["ok"])
        status, _, resq = self._req("POST", "/api/resequence", headers=hdrs, body=b'{"mode":"deterministic"}')
        self.assertEqual(status, 200)
        self.assertIn("ok", json.loads(resq))

        # POST /api/ticket/RM-01/start, /api/ticket/RM-01/resume, /api/cancel, /api/audit/cancel, /api/chain/cancel
        status, _, st = self._req("POST", "/api/ticket/RM-01/start", headers=hdrs, body=b"{}")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(st)["ok"])
        status, _, rs = self._req("POST", "/api/ticket/RM-01/resume", headers=hdrs, body=b'{"action":"approve","message":"go"}')
        self.assertIn(status, (200, 400))
        self.assertIn("ok", json.loads(rs))
        status, _, _ = self._req("POST", "/api/cancel", headers=hdrs, body=b'{"id":"RM-01"}')
        self.assertIn(status, (200, 400, 404))
        status, _, _ = self._req("POST", "/api/audit/cancel", headers=hdrs, body=b"{}")
        self.assertIn(status, (200, 400))
        status, _, _ = self._req("POST", "/api/chain/cancel", headers=hdrs, body=b"{}")
        self.assertEqual(status, 200)
        status, _, _ = self._req("POST", "/api/commits/merge", headers=hdrs, body=b'{"id":"RM-01"}')
        self.assertEqual(status, 200)

        # POST /api/check-stale/apply with action="archive"
        status, _, arch = self._req(
            "POST",
            "/api/check-stale/apply",
            headers=hdrs,
            body=json.dumps({"action": "archive", "tickets": [{"id": "RM-01", "summary": "obsolete"}]}).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        self.assertIn("RM-01", json.loads(arch).get("marked", []))
        self.assertEqual(roadmap.parse_roadmap(self.rm)[0].status, "archived")
        from roadmap_pkg.runner import cancel_pending_chain
        self.assertFalse(cancel_pending_chain(self.rm))


from unittest import mock


class PlanApprovalGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_state = os.environ.get("ROADMAP_STATE_DIR")
        os.environ["ROADMAP_STATE_DIR"] = str(self.root / "_state")
        self.rm = self.root / "ROADMAP.md"
        self.rm.write_text("# Roadmap\n\n## Core\n- [~] PL-01 Add feature\n", encoding="utf-8")

    def tearDown(self) -> None:
        if self.old_state is None:
            os.environ.pop("ROADMAP_STATE_DIR", None)
        else:
            os.environ["ROADMAP_STATE_DIR"] = self.old_state
        self.tmp.cleanup()

    def test_plan_approval_gate_pauses_before_builder_and_resumes_after_approval(self) -> None:
        roadmap.save_config(
            self.rm,
            {
                "worktrees": False,
                "plan_approval": True,
                "roles": {"planner": "claude", "builder": "codex", "tester": "none"},
            },
        )
        stages_run: list[str] = []

        def fake_cmd(cli: str, prompt: str):
            stage = "planner" if "Role: PLANNER" in prompt else "builder"
            stages_run.append(stage)
            if stage == "planner":
                pp = roadmap.plan_path_for(self.rm, "PL-01")
                pp.parent.mkdir(parents=True, exist_ok=True)
                pp.write_text("# Plan\n- Step 1\n", encoding="utf-8")
            return (cli, [sys.executable, "-c", "print('ok')"])

        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            rc = roadmap.run_ticket_pipeline(self.rm, "PL-01")
        self.assertEqual(rc, 0)
        self.assertEqual(stages_run, ["planner"])
        rs = roadmap.load_run_statuses(self.rm).get("PL-01", {})
        self.assertEqual(rs.get("state"), "awaiting_approval")
        self.assertEqual(rs.get("stage"), "planner")

        # Feedback clears stale plan so Planner can revise
        with mock.patch.object(roadmap, "spawn_agent_for_ticket", return_value={"stage": "planner", "agent": "claude"}):
            roadmap.resume_ticket(self.rm, "PL-01", "feedback", "Add migration step")
        self.assertFalse(roadmap.plan_path_for(self.rm, "PL-01").exists())
        self.assertIn("[PLAN FEEDBACK]", roadmap.feedback_path_for(self.rm, "PL-01").read_text(encoding="utf-8"))

        # Re-run Planner -> pauses again, then Approve -> Builder runs
        stages_run.clear()
        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            self.assertEqual(roadmap.run_ticket_pipeline(self.rm, "PL-01"), 0)
        self.assertEqual(stages_run, ["planner"])

        with mock.patch.object(roadmap, "spawn_agent_for_ticket", return_value={"stage": "builder", "agent": "codex"}):
            roadmap.resume_ticket(self.rm, "PL-01", "approve", "Looks good")
        self.assertTrue(roadmap._has_plan_approval(self.rm, "PL-01"))

        stages_run.clear()
        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            self.assertEqual(roadmap.run_ticket_pipeline(self.rm, "PL-01"), 0)
        self.assertEqual(stages_run, ["builder"])
        self.assertEqual(roadmap.load_run_statuses(self.rm).get("PL-01", {}).get("state"), "needs_review")

    def test_ensure_auto_started_kicks_off_first_ready_ticket_autonomously(self) -> None:
        self.rm.write_text("# Roadmap\n\n## Core\n- [ ] AU-01 First task\n- [ ] AU-02 Second task [depends: AU-01]\n", encoding="utf-8")
        roadmap.save_config(self.rm, {"auto_start": True, "worktrees": False})
        spawned: list[str] = []

        def fake_spawn(rp: Path, item: roadmap.RoadmapItem, append_log: bool = False):
            spawned.append(item.id)
            return {"id": item.id, "stage": "builder", "agent": "codex", "pid": os.getpid()}

        with mock.patch.object(roadmap, "spawn_agent_for_ticket", side_effect=fake_spawn):
            item, info = roadmap.ensure_auto_started(self.rm)
        self.assertIsNotNone(item)
        self.assertEqual(item.id, "AU-01")
        self.assertEqual(spawned, ["AU-01"])

        # Does not re-spawn a ticket paused in awaiting_approval
        roadmap.record_run_status(self.rm, "AU-01", "awaiting_approval", stage="builder", exit_code=0)
        spawned.clear()
        with mock.patch.object(roadmap, "spawn_agent_for_ticket", side_effect=fake_spawn):
            item2, info2 = roadmap.ensure_auto_started(self.rm)
        self.assertIsNone(item2)
        self.assertEqual(spawned, [])

    def test_restart_endpoint_respawns_server_on_same_port(self) -> None:
        import http.client
        import socket
        import threading
        import time

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        respawned: list[list[str]] = []

        def fake_popen(cmd, *args, **kwargs):
            respawned.append(list(cmd))
            return mock.MagicMock()

        with mock.patch.object(roadmap.subprocess, "Popen", side_effect=fake_popen):
            t = threading.Thread(target=roadmap.serve_board, args=(self.rm, port, False), daemon=True)
            t.start()
            token = ""
            for _ in range(40):
                try:
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                    c.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
                    r = c.getresponse()
                    body = r.read().decode("utf-8", errors="replace")
                    c.close()
                    m = re.search(r'"api_token"\s*:\s*"([^"]+)"', body)
                    if m:
                        token = m.group(1)
                        break
                except OSError:
                    time.sleep(0.05)
            self.assertTrue(token)
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            c.request(
                "POST",
                "/api/restart",
                body="{}",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": f"http://127.0.0.1:{port}",
                    "Content-Type": "application/json",
                    "X-Roadmap-Token": token,
                },
            )
            r = c.getresponse()
            data = json.loads(r.read().decode("utf-8"))
            c.close()
            self.assertEqual(r.status, 200)
            self.assertTrue(data["ok"])
            self.assertEqual(data["port"], port)
            t.join(timeout=5)
            self.assertFalse(t.is_alive())
            self.assertEqual(len(respawned), 1)
            self.assertIn("serve", respawned[0])
            self.assertIn(str(port), respawned[0])

    def test_modal_actions_force_poll_while_modal_is_open(self) -> None:
        tpl = (SKILL_DIR / "scripts" / "board_template.html").read_text(encoding="utf-8")
        self.assertIn("async function pollBoardState(force = false)", tpl)
        self.assertIn("if (!force && (paused || activeId || agentsOpen || auditOpen || archivedOpen || addTicketOpen || canvasDragging)) return;", tpl)
        self.assertIn('await pollBoardState(true); openModal(targetIt.id, d.started ? "agent" : undefined);', tpl)
        self.assertIn('await pollBoardState(true);', tpl)
        self.assertIn('openModal(it.id, st === "done" ? "done" : undefined);', tpl)

    def test_human_approval_uses_clear_question_format(self) -> None:
        plan_file = self.root / "PL-01-plan.md"
        plan_file.write_text(
            "# Short Plan\nGoal: Ship feature.\nQuestion: Approve migrating the auth table?\n## Steps\n1. **Migrate** — run script\n",
            encoding="utf-8",
        )
        self.assertEqual(roadmap._extract_plan_question(plan_file), "Approve migrating the auth table?")
        item = roadmap.parse_roadmap(self.rm)[0]
        prompts = roadmap._stage_prompts(item, self.rm, plan_file, True, False)
        self.assertIn("Question:", prompts["planner"])
        self.assertIn("AUTONOMY & APPROVAL POLICY", prompts["planner"])
        self.assertIn("AUTONOMY & APPROVAL POLICY", prompts["builder"])
        self.assertIn("AUTONOMY & APPROVAL POLICY", prompts["tester"])
        self.assertEqual(roadmap._extract_tail_question(["Question: None"]), "")
        tpl = (SKILL_DIR / "scripts" / "board_template.html").read_text(encoding="utf-8")
        self.assertIn("<strong>Question:</strong> ${esc(guide.question)}", tpl)
        self.assertIn("const hitlBlock = isAwaitingApproval ? `", tpl)

    def test_blocked_requires_reason_and_resolve_and_can_return_to_in_progress(self) -> None:
        with self.assertRaises(RuntimeError):
            roadmap.set_item_status(self.rm, "PL-01", "blocked", None)
        with self.assertRaises(RuntimeError):
            roadmap.set_item_status(self.rm, "PL-01", "blocked", None, blocked_reason="Need keys")
        self.assertTrue(
            roadmap.set_item_status(
                self.rm,
                "PL-01",
                "blocked",
                None,
                blocked_reason="Waiting on Stripe keys",
                blocked_resolve="Add live Stripe keys to .env",
            )
        )
        items = roadmap.parse_roadmap(self.rm)
        rows, _, _ = roadmap.build_board_state(items, "Demo", self.rm)
        self.assertEqual(rows[0]["status"], "blocked")
        self.assertEqual(rows[0]["blocked_reason"], "Waiting on Stripe keys")
        self.assertEqual(rows[0]["blocked_resolve"], "Add live Stripe keys to .env")

        self.assertTrue(roadmap.set_item_status(self.rm, "PL-01", "in_progress", None))
        items_after = roadmap.parse_roadmap(self.rm)
        rows_after, _, _ = roadmap.build_board_state(items_after, "Demo", self.rm)
        self.assertEqual(rows_after[0]["status"], "in_progress")
        self.assertEqual(rows_after[0]["blocked_reason"], "")
        self.assertEqual(rows_after[0]["blocked_resolve"], "")

        tpl = (SKILL_DIR / "scripts" / "board_template.html").read_text(encoding="utf-8")
        self.assertIn('<option value="in_progress"', tpl)
        self.assertIn('id="m-side-status"', tpl)
        self.assertIn('form.id = "m-block-form"', tpl)

    def test_ticket_comments_are_fed_back_to_all_agent_stages(self) -> None:
        roadmap.add_ticket_comment(self.rm, "PL-01", "Use MariaDB 10.11 only, never SQLite.", author="Lyle")
        roadmap.add_ticket_comment(self.rm, "PL-01", "Status changed", author="System", role="system", kind="activity")
        item = roadmap.parse_roadmap(self.rm)[0]
        plan_file = roadmap.plan_path_for(self.rm, "PL-01")
        prompts = roadmap._stage_prompts(item, self.rm, plan_file, True, True)
        for stage in ("planner", "builder", "tester"):
            self.assertIn("TICKET COMMENTS & HUMAN INSTRUCTIONS", prompts[stage])
            self.assertIn("Use MariaDB 10.11 only, never SQLite.", prompts[stage])
            self.assertNotIn("Status changed", prompts[stage])

        rows, _, _ = roadmap.build_board_state([item], "Demo", self.rm)
        self.assertEqual(rows[0]["comment_count"], 1)
        self.assertEqual(rows[0]["branch"], "roadmap/pl-01")

        tpl = (SKILL_DIR / "scripts" / "board_template.html").read_text(encoding="utf-8")
        self.assertIn("jira-grid", tpl)
        self.assertIn("m-comment-input", tpl)
        self.assertIn("m-side-status", tpl)

    def test_starting_blocked_ticket_moves_to_in_progress_and_skips_planner(self) -> None:
        roadmap.save_config(
            self.rm,
            {
                "roles": {"planner": "claude", "builder": "codex", "tester": "none"},
                "worktrees": False,
                "plan_approval": True,
            },
        )
        roadmap.set_item_status(
            self.rm,
            "PL-01",
            "blocked",
            None,
            blocked_reason="Waiting on credentials",
            blocked_resolve="Add credentials to .env",
        )
        fb = roadmap.feedback_path_for(self.rm, "PL-01")
        fb.parent.mkdir(parents=True, exist_ok=True)
        fb.write_text("- [2026-12-13T00:00:00Z] [PLAN APPROVED] Approved\n", encoding="utf-8")
        stages_run: list[str] = []

        def fake_cmd(cli: str, prompt: str):
            stage = "planner" if "Role: PLANNER" in prompt else "builder"
            stages_run.append(stage)
            return cli, [sys.executable, "-c", "print('ok')"]

        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            rc = roadmap.run_ticket_pipeline(self.rm, "PL-01", skip_planner=True)
        self.assertEqual(rc, 0)
        self.assertEqual(stages_run, ["builder"])
        rs = roadmap.load_run_statuses(self.rm).get("PL-01") or {}
        self.assertEqual(rs.get("state"), "completed")

    def test_agent_approval_question_without_finish_triggers_awaiting_approval(self) -> None:
        roadmap.save_config(
            self.rm,
            {
                "roles": {"planner": "none", "builder": "codex", "tester": "none"},
                "worktrees": False,
                "plan_approval": False,
            },
        )
        def fake_cmd(cli: str, prompt: str):
            return cli, [sys.executable, "-c", "print('The ticket cannot be closed yet. Do you approve the mockup?')"]

        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            rc = roadmap.run_ticket_pipeline(self.rm, "PL-01")
        self.assertEqual(rc, 0)
        rs = roadmap.load_run_statuses(self.rm).get("PL-01") or {}
        self.assertEqual(rs.get("state"), "awaiting_approval")
        self.assertIn("Do you approve the mockup?", rs.get("question", ""))

        tpl = (SKILL_DIR / "scripts" / "board_template.html").read_text(encoding="utf-8")
        self.assertIn('openModal(it.id, "done")', tpl)

    def test_ui_mark_done_auto_merges_unmerged_ticket_branch(self) -> None:
        repo = self.root / "ui_merge_repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        rm = repo / "ROADMAP.md"
        rm.write_text("# Demo\n\n## Now\n- [~] `RM-01` Build popup\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

        wt_info = roadmap.ensure_ticket_worktree(repo, "RM-01")
        self.assertIsNotNone(wt_info)
        wt, branch = wt_info
        (wt / "popup.txt").write_text("shipped\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", "popup.txt"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "add popup"], check=True)

        port = roadmap._pick_free_port(52000)
        t = threading.Thread(target=roadmap.serve_board, args=(rm, port, False), daemon=True)
        t.start()
        token = ""
        for _ in range(40):
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                c.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
                r = c.getresponse()
                body = r.read().decode("utf-8", errors="replace")
                c.close()
                m = re.search(r'"api_token"\s*:\s*"([^"]+)"', body)
                if m:
                    token = m.group(1)
                    break
            except OSError:
                time.sleep(0.05)
        self.assertTrue(token)
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            c.request(
                "POST",
                "/api/ticket/RM-01/status",
                body=b'{"status":"done"}',
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": f"http://127.0.0.1:{port}",
                    "Content-Type": "application/json",
                    "X-Roadmap-Token": token,
                },
            )
            r = c.getresponse()
            data = json.loads(r.read().decode("utf-8"))
            c.close()
            self.assertEqual(r.status, 200)
            self.assertTrue(data["ok"])
            self.assertEqual(data["merged_branch"], branch)
            self.assertTrue((repo / "popup.txt").exists())
            self.assertEqual(roadmap.parse_roadmap(rm)[0].status, "done")
        finally:
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                c.request(
                    "POST",
                    "/api/shutdown",
                    body=b"{}",
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Origin": f"http://127.0.0.1:{port}",
                        "Content-Type": "application/json",
                        "X-Roadmap-Token": token,
                    },
                )
                c.getresponse().read()
                c.close()
            except OSError:
                pass
            t.join(timeout=3)

    def test_dynamic_model_discovery_and_per_stage_model_flags(self) -> None:
        self.assertEqual(roadmap._sanitize_model_id("opus"), "opus")
        self.assertEqual(roadmap._sanitize_model_id("gemini-4-neon-high"), "gemini-4-neon-high")
        self.assertEqual(roadmap._sanitize_model_id("--malicious"), "")
        self.assertEqual(roadmap._sanitize_model_id("default"), "")

        with mock.patch.object(roadmap.shutil, "which", side_effect=lambda name, **_kw: f"/usr/bin/{name}"):
            _, claude_cmd = roadmap.command_for_cli("claude", "hi", model="opus@high")
            self.assertIn("--model", claude_cmd)
            self.assertIn("opus", claude_cmd)
            self.assertIn("--effort", claude_cmd)
            self.assertIn("high", claude_cmd)
            _, codex_cmd = roadmap.command_for_cli("codex", "hi", model="gpt-6.2-sol@xhigh")
            self.assertIn("-m", codex_cmd)
            self.assertIn("gpt-6.2-sol", codex_cmd)
            self.assertIn('model_reasoning_effort="xhigh"', codex_cmd)
            _, agy_cmd = roadmap.command_for_cli("agy", "hi", model="gemini-4-neon-high")
            self.assertIn("--model", agy_cmd)
            self.assertIn("gemini-4-neon-high", agy_cmd)
            _, grok_cmd = roadmap.command_for_cli("grok", "hi", model="grok-4.6@medium")
            self.assertIn("-m", grok_cmd)
            self.assertIn("grok-4.6", grok_cmd)
            self.assertIn("--effort", grok_cmd)
            self.assertIn("medium", grok_cmd)

        claude_models = roadmap.discover_models_for_cli("claude", force_refresh=True)
        self.assertTrue(any(m["id"] == "opus@high" and m["label"] == "Opus (High)" for m in claude_models))

        saved = roadmap.save_config(
            self.rm,
            {"models": {"planner": "opus", "builder": "gpt-6.2-sol", "tester": "gemini-4-neon-medium"}},
        )
        eff = roadmap.effective_models(saved)
        self.assertEqual(eff, {"planner": "opus", "builder": "gpt-6.2-sol", "tester": "gemini-4-neon-medium"})

        tpl = (SKILL_DIR / "scripts" / "board_template.html").read_text(encoding="utf-8")
        for needle in ("ag-model-planner", "ag-model-builder", "ag-model-tester", "ag-refresh-models", "/api/models", "ag-mockup-first-btn"):
            self.assertIn(needle, tpl)

    def test_mockup_first_toggle_off_disables_mockup_gate(self) -> None:
        rm = self.root / "MOCK_ROADMAP.md"
        rm.write_text("# Demo\n\n## Now\n- [ ] `UI-01` Build popup [UI: HTML Mockup First]\n", encoding="utf-8")
        item = roadmap.parse_roadmap(rm)[0]
        plan_file = roadmap.plan_path_for(rm, "UI-01")

        # Default (mockup_first=True) gates builder on HTML mockup
        self.assertTrue(roadmap._requires_mockup_first(item, roadmap.load_config(rm)))
        prompts_on = roadmap._stage_prompts(item, rm, plan_file, False, False)
        self.assertIn("Build ONLY a standalone HTML mockup", prompts_on["builder"])

        # Toggling mockup_first=False disables the mockup gate
        roadmap.save_config(rm, {"mockup_first": False})
        self.assertFalse(roadmap._requires_mockup_first(item, roadmap.load_config(rm)))
        prompts_off = roadmap._stage_prompts(item, rm, plan_file, False, False)
        self.assertNotIn("Build ONLY a standalone HTML mockup", prompts_off["builder"])
        self.assertIn("HTML mockup gates are DISABLED", prompts_off["builder"])

    def test_auto_push_commits_only_roadmap_and_pushes_to_origin(self) -> None:
        bare = self.root / "origin.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        repo = self.root / "push_repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        rm = repo / "ROADMAP.md"
        rm.write_text("# Demo\n\n## Now\n- [~] `AP-01` Ship auto push\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "ROADMAP.md"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
        subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "HEAD"], check=True)

        wt_info = roadmap.ensure_ticket_worktree(repo, "AP-01")
        self.assertIsNotNone(wt_info)
        wt, _ = wt_info
        (wt / "feature.txt").write_text("shipped\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", "feature.txt"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "add feature"], check=True)

        # Unrelated untracked file in main checkout must NOT be swept into the auto-commit
        (repo / "scratch.tmp").write_text("do not commit\n", encoding="utf-8")
        roadmap.save_config(rm, {"auto_push": True})

        done_item, _ = roadmap.finish_active(rm, "Shipped feature", None)
        self.assertIsNotNone(done_item)

        # Verify origin HEAD matches local HEAD and scratch.tmp was NOT committed
        local_head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        remote_head = subprocess.check_output(["git", "-C", str(bare), "rev-parse", "HEAD"], text=True).strip()
        self.assertEqual(local_head, remote_head)
        committed_files = subprocess.check_output(
            ["git", "-C", str(repo), "ls-tree", "-r", "--name-only", "HEAD"], text=True
        ).splitlines()
        self.assertIn("feature.txt", committed_files)
        self.assertIn("ROADMAP.md", committed_files)
        self.assertNotIn("scratch.tmp", committed_files)

        tpl = (SKILL_DIR / "scripts" / "board_template.html").read_text(encoding="utf-8")
        self.assertIn("ag-auto-push-btn", tpl)

    def test_standalone_audit_parse_import_and_runner(self) -> None:
        rm = self.root / "AUD_ROADMAP.md"
        rm.write_text("# Demo\n\n## Now\n- [ ] `RM-01` Existing task\n\n## Next\n- [ ] `RM-02` Later task\n", encoding="utf-8")
        aud_dir = self.root / "docs" / "audits"
        aud_dir.mkdir(parents=True, exist_ok=True)
        aud_md = aud_dir / "audit-2026-12-07.md"
        aud_md.write_text(
            "# Codebase Audit — 2026-12-07\n\n"
            "Focus: auth\n\n"
            "## Bugs\n\n"
            "- [ ] **[1] [P0] Security** — Empty webhook secret bypass\n"
            "      Allows unauthenticated POSTs when env var is empty.\n"
            "      Can forge billing state transitions.\n"
            "      📍 src/Webhook.php:48\n\n"
            "## Refactoring\n\n"
            "- [ ] **[2] [P2] Refactor** — Deduplicate token signer\n"
            "      Same HMAC logic exists in two files.\n"
            "      Extract to shared helper with identical behavior.\n"
            "      📍 src/Auth.php:12\n\n"
            "## Features\n\n"
            "Excluded from this run by switch.\n",
            encoding="utf-8",
        )
        latest = roadmap.parse_latest_audit(rm)
        self.assertTrue(latest["exists"])
        self.assertEqual(latest["counts"]["P0"], 1)
        self.assertEqual(latest["counts"]["P2"], 1)
        self.assertEqual(latest["counts"]["total"], 2)

        added = roadmap.import_audit_findings_to_roadmap(rm, [1])
        self.assertEqual(added, ["RM-03"])
        # Re-importing the same finding must be skipped so duplicates are never added
        self.assertEqual(roadmap.import_audit_findings_to_roadmap(rm, [1]), [])
        rm_txt = rm.read_text(encoding="utf-8")
        self.assertIn("`RM-03` [P0 Security] [Audit 2026-12-07] Empty webhook secret bypass", rm_txt)

        # Verify run_audit_task streams to AUDIT.log cleanly
        def fake_cmd(cli: str, prompt: str, model: str | None = None):
            return cli, [sys.executable, "-c", "print('=== Phase 0: Security ==='); print('done')"]

        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            rc = roadmap.run_audit_task(rm, cli="claude", model="", scope=["bugs"], depth="quick", focus="auth")
        self.assertEqual(rc, 0)
        log_txt = roadmap.audit_log_path_for(rm).read_text(encoding="utf-8")
        self.assertIn("Phase 0: Security", log_txt)

        # Verify render_audit_html.py ran with theme toggle, sorting, reset filters
        html_out = aud_md.with_suffix(".html")
        self.assertTrue(html_out.exists())
        html_txt = html_out.read_text(encoding="utf-8")
        for needle in ("themeToggle", "sortBy", "resetFiltersBtn", "@media print"):
            self.assertIn(needle, html_txt)

        # Verify a second audit auto-wires --compare against the previous audit
        aud_md2 = aud_dir / "audit-2026-12-08.md"
        aud_md2.write_text(
            "# Codebase Audit — 2026-12-08\n\n"
            "Focus: auth\n\n"
            "## Bugs\n\n"
            "- [ ] **[1] [P1] Bug** — Fresh session bug\n"
            "      Quick run (--quick): should not overwrite header banner inside finding.\n"
            "      Breaks token refresh.\n"
            "      📍 src/Session.php:10\n\n"
            "## Refactoring\n\n"
            "None found.\n\n"
            "## Features\n\n"
            "Excluded from this run by switch.\n",
            encoding="utf-8",
        )
        os.utime(aud_md, (1700000000, 1700000000))
        os.utime(aud_md2, (1700000100, 1700000100))
        parsed2 = roadmap.parse_latest_audit(rm)
        self.assertEqual(parsed2["quick_banner"], "")
        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            rc2 = roadmap.run_audit_task(rm, cli="claude", model="", scope=["bugs"], depth="deep", focus="auth")
        self.assertEqual(rc2, 0)
        html2_txt = aud_md2.with_suffix(".html").read_text(encoding="utf-8")
        self.assertIn('id="diffFilter"', html2_txt)
        self.assertIn("resolved-since", html2_txt)
        self.assertIn("Empty webhook secret bypass", html2_txt)

        # Verify active_audit_info handles live PID cleanly without NameError
        ap = roadmap.audit_active_path_for(rm)
        ap.parent.mkdir(parents=True, exist_ok=True)
        ap.write_text(json.dumps({"pid": os.getpid(), "cli": "agy"}), encoding="utf-8")
        act = roadmap.active_audit_info(rm)
        self.assertIsNotNone(act)
        self.assertEqual(act["pid"], os.getpid())
        ap.unlink(missing_ok=True)

        tpl = (SKILL_DIR / "scripts" / "board_template.html").read_text(encoding="utf-8")
        for needle in (
            "ag-pane-pipeline",
            "ag-pane-automation",
            "ag-pane-audit",
            "audit-backdrop",
            "/api/audit/stream",
            "/api/audit/import",
            "/api/audit/delete",
            "/api/audit/html?download=1",
            "aud-cards",
            "aud-fsearch",
            "aud-export-link",
            "aud-sel-open",
            "aud-report-sel",
            "aud-delete-btn",
            "aud-delete-all-btn",
        ):
            self.assertIn(needle, tpl)

        # Verify listing & deleting individual and all audit reports (plus paired .html/.json and AUDIT.log)
        extra_md = aud_dir / "api-audit-notes.md"
        extra_md.write_text("# Notes\n", encoding="utf-8")
        reports = roadmap.list_audit_reports(rm)
        self.assertEqual(len(reports), 3)

        # Path traversal outside docs/audits/ must be rejected
        ok_bad, _, del_bad = roadmap.delete_audit_report(rm, "../ROADMAP.md")
        self.assertFalse(ok_bad)
        self.assertEqual(del_bad, [])
        self.assertTrue(rm.exists())

        # Deleting while an audit is active must be rejected
        ap.write_text(json.dumps({"pid": os.getpid(), "cli": "agy"}), encoding="utf-8")
        ok_busy, _, _ = roadmap.delete_audit_report(rm, "docs/audits/audit-2026-12-08.md")
        self.assertFalse(ok_busy)
        self.assertTrue(aud_md2.exists())
        ap.unlink(missing_ok=True)

        # Deleting one report removes both its .md and paired .html, keeping other reports
        ok_one, _, del_one = roadmap.delete_audit_report(rm, "docs/audits/audit-2026-12-08.md")
        self.assertTrue(ok_one)
        self.assertIn("docs/audits/audit-2026-12-08.md", del_one)
        self.assertIn("docs/audits/audit-2026-12-08.html", del_one)
        self.assertFalse(aud_md2.exists())
        self.assertFalse(aud_md2.with_suffix(".html").exists())
        self.assertTrue(aud_md.exists())

        # Deleting all reports removes remaining .md/.html files in docs/audits/ and AUDIT.log
        ok_all, _, del_all = roadmap.delete_all_audit_reports(rm)
        self.assertTrue(ok_all)
        self.assertFalse(aud_md.exists())
        self.assertFalse(aud_md.with_suffix(".html").exists())
        self.assertFalse(extra_md.exists())
        self.assertFalse(roadmap.audit_log_path_for(rm).exists())
        self.assertEqual(roadmap.list_audit_reports(rm), [])
        self.assertFalse(roadmap.parse_latest_audit(rm)["exists"])

    def test_completed_audit_findings_strip_strikethrough_and_cannot_reimport(self) -> None:
        rm = self.root / "COMP_AUDIT_ROADMAP.md"
        rm.write_text("# Demo\n\n## Now\n- [ ] `CA-01` Initial item\n", encoding="utf-8")
        aud_dir = self.root / "docs" / "audits"
        aud_dir.mkdir(parents=True, exist_ok=True)
        (aud_dir / "audit-2026-12-12.md").write_text(
            "# Codebase Audit — 2026-12-12\n\n## Bugs\n\n"
            "- [x] **[1] [P1] Bug** — ~~Custom-domain error responses collapse~~ **COMPLETED 2026-12-12**\n"
            "      Fixes error mapping.\n"
            "      ↳ Fixed: mapped explicit states (abcdef1)\n"
            "      📍 src/account.ts:123\n\n"
            "- [ ] **[2] [P2] Bug** — Open session bug\n"
            "      Still needs fixing.\n"
            "      📍 src/auth.ts:10\n",
            encoding="utf-8",
        )
        parsed = roadmap.parse_latest_audit(rm)
        self.assertEqual(len(parsed["findings"]), 2)
        f_done, f_open = parsed["findings"]
        self.assertTrue(f_done["done"])
        self.assertEqual(f_done["title"], "Custom-domain error responses collapse")
        self.assertFalse(f_open["done"])

        # Completed audit findings must not be re-imported into ROADMAP.md
        self.assertEqual(roadmap.import_audit_findings_to_roadmap(rm, [1]), [])
        added = roadmap.import_audit_findings_to_roadmap(rm, [1, 2])
        self.assertEqual(added, ["CA-02"])
        rm_txt = rm.read_text(encoding="utf-8")
        self.assertNotIn("Custom-domain error responses collapse", rm_txt)
        self.assertIn("Open session bug", rm_txt)

        tpl = (SKILL_DIR / "scripts" / "board_template.html").read_text(encoding="utf-8")
        self.assertIn("function isFindingComplete(f)", tpl)
        self.assertIn("function isFindingSelectable(f)", tpl)
        self.assertIn("return !isFindingComplete(f) && !isFindingInRoadmap(f);", tpl)
        self.assertIn("visibleAuditFindings().filter(isFindingSelectable)", tpl)

    def test_audit_auto_import_and_run_sequence(self) -> None:
        rm = self.root / "SEQ_ROADMAP.md"
        rm.write_text("# Demo\n\n## Now\n- [ ] `SQ-01` Already synced bug\n\n## Next\n", encoding="utf-8")
        roadmap.save_config(rm, {"roles": {"planner": "none", "builder": "codex", "tester": "none"}, "worktrees": False})
        aud_dir = self.root / "docs" / "audits"
        aud_dir.mkdir(parents=True, exist_ok=True)
        (aud_dir / "audit-2026-12-12.md").write_text(
            "# Codebase Audit — 2026-12-12\n\n"
            "## Bugs\n\n"
            "- [ ] **[1] [P2] Bug** — Already synced bug\n"
            "      Already on board.\n"
            "      📍 src/a.ts:1\n\n"
            "- [ ] **[2] [P0] Security** — Critical auth bypass\n"
            "      Missing token check.\n"
            "      📍 src/auth.ts:12\n\n"
            "- [x] **[3] [P1] Bug** — ~~Already resolved in loop~~ **COMPLETED 2026-12-12**\n"
            "      Done already.\n"
            "      📍 src/old.ts:5\n\n"
            "## Features\n\n"
            "- [ ] **[4] [P1] Gap** — Trial metadata field missing\n"
            "      Needs trial field.\n"
            "      📍 src/plan.ts:20\n",
            encoding="utf-8",
        )

        # Readonly auto_import adds open un-imported findings without duplicating SQ-01 or importing done #3
        def fake_cmd(cli: str, prompt: str, model: str | None = None):
            return cli, [sys.executable, "-c", "print('=== Phase 3: Report ===')"]

        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            rc = roadmap.run_audit_task(rm, cli="claude", model="", scope=["bugs", "features"], depth="quick", auto_import=True)
        self.assertEqual(rc, 0)
        items_after_import = {it.id: it for it in roadmap.parse_roadmap(rm)}
        self.assertIn("SQ-02", items_after_import)  # Critical auth bypass (P0)
        self.assertIn("SQ-03", items_after_import)  # Trial metadata field missing (P1)
        self.assertNotIn("SQ-04", items_after_import)  # #1 deduplicated, #3 done skipped

        # run_audit_sequence chains open findings P0 -> P1 -> P2, enables Auto-Chain, and spawns P0 (SQ-02)
        spawned: list[str] = []

        def fake_spawn(rp: Path, it: roadmap.RoadmapItem, **kwargs):
            spawned.append(it.id)
            return {"id": it.id, "stage": "builder", "agent": "codex"}

        with mock.patch.object(roadmap, "spawn_agent_for_ticket", side_effect=fake_spawn):
            seq_res = roadmap.run_audit_sequence(rm, rel_file="docs/audits/audit-2026-12-12.md")
        self.assertTrue(seq_res["ok"])
        self.assertEqual(seq_res["added"], [])
        self.assertEqual(seq_res["chained_ids"], ["SQ-02", "SQ-03", "SQ-01"])
        self.assertEqual(seq_res["started_id"], "SQ-02")
        self.assertEqual(spawned, ["SQ-02"])
        self.assertTrue(roadmap.load_config(rm).get("auto_start_chain"))

        by_id = {it.id: it for it in roadmap.parse_roadmap(rm)}
        self.assertEqual(by_id["SQ-02"].status, "in_progress")
        self.assertIn("SQ-02", by_id["SQ-03"].depends_on)
        self.assertIn("SQ-03", by_id["SQ-01"].depends_on)

        tpl = (SKILL_DIR / "scripts" / "board_template.html").read_text(encoding="utf-8")
        for needle in ("aud-auto-import", "aud-auto-seq", "aud-import-btn", "aud-run-seq-btn", "/api/audit/run-sequence"):
            self.assertIn(needle, tpl)

    def test_priority_sort_and_backlog_resequence(self) -> None:
        rm = self.root / "ROADMAP.md"
        rm.write_text(
            "# Demo Roadmap\n\n"
            "## Now\n"
            "### [Epic] Planned\n"
            "- [ ] `DM-01` Routine planned task (`src/backend/contracts/router.py:10`)\n"
            "- [ ] `DM-02` [P2 Refactor] Refactor contracts router (`src/backend/contracts/router.py:55`)\n"
            "- [ ] `DM-03` [P1 Security] Fix auth bypass (`src/backend/contracts/register_service.py:20`)\n"
            "- [ ] `DM-04` [P2 Feature] Add new contracts export (`src/backend/contracts/export.py:5`)\n\n"
            "## Next\n"
            "### [Epic] Later Work\n"
            "- [ ] `DM-05` Mobile scaffold\n",
            encoding="utf-8",
        )
        # Layer 1: Priority-aware topological sort puts P1 (DM-03) ahead of planned Now (DM-01) ahead of P2 (DM-02, DM-04) ahead of Next (DM-05)
        items_before = roadmap.parse_roadmap(rm)
        self.assertEqual([it.id for it in items_before], ["DM-03", "DM-01", "DM-02", "DM-04", "DM-05"])

        # Layer 2: Deterministic resequence chains shared file (DM-01 -> DM-02) and module phases (P1 bug DM-03 -> planned DM-01 -> refactor DM-02 -> feature DM-04)
        res = roadmap.resequence_backlog_dependencies(rm)
        self.assertTrue(res["ok"])
        self.assertGreater(res["added_count"], 0)
        self.assertEqual(res["cycles"], [])
        by_id = {it.id: it for it in roadmap.parse_roadmap(rm)}
        self.assertIn("DM-03", by_id["DM-01"].depends_on)
        self.assertIn("DM-01", by_id["DM-02"].depends_on)
        self.assertIn("DM-02", by_id["DM-04"].depends_on)

        # Idempotent on second run
        res2 = roadmap.resequence_backlog_dependencies(rm)
        self.assertEqual(res2["added_count"], 0)

        # Layer 3: LLM semantic pass wires cross-module dependency and returns drift notes
        llm_json = json.dumps({
            "add_depends": [{"id": "DM-05", "depends_on": ["DM-04"], "reason": "mobile uses contracts export"}],
            "drift_notes": [{"id": "DM-01", "note": "verify scope after DM-03"}],
        })

        def fake_planner(cli: str, prompt: str, model: str | None = None):
            return cli, [sys.executable, "-c", f"print({llm_json!r})"]

        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_planner):
            with mock.patch("roadmap_pkg.audit.detect_installed_clis", return_value=["claude"]):
                res_llm = roadmap.resequence_backlog_llm(rm)
        self.assertTrue(res_llm["ok"])
        self.assertEqual(res_llm["mode"], "llm")
        self.assertEqual(len(res_llm["drift_notes"]), 1)
        by_id_llm = {it.id: it for it in roadmap.parse_roadmap(rm)}
        self.assertIn("DM-04", by_id_llm["DM-05"].depends_on)

    def test_check_stale_deterministic_and_llm(self) -> None:
        repo = self.root / "stale_repo"
        repo.mkdir()
        init_git_repo(repo)
        (repo / "src" / "app").mkdir(parents=True)
        (repo / "src" / "app" / "main.py").write_text("print('ok')\n", encoding="utf-8")
        (repo / "src" / "legacy").mkdir(parents=True)
        (repo / "src" / "legacy" / "old.py").write_text("legacy = 1\n", encoding="utf-8")
        commit_all(repo, "initial commit")

        # 1. Create and merge ticket branch roadmap/st-01
        subprocess.run(["git", "-C", str(repo), "checkout", "-b", "roadmap/st-01"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (repo / "src" / "app" / "st01.py").write_text("done = True\n", encoding="utf-8")
        commit_all(repo, "ship branch work")
        subprocess.run(["git", "-C", str(repo), "checkout", "-"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(repo), "merge", "--no-ff", "-m", "Merge branch 'roadmap/st-01'", "roadmap/st-01"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # 2. Commit referencing ST-02
        (repo / "src" / "app" / "auth.py").write_text("refresh = True\n", encoding="utf-8")
        commit_all(repo, "feat(auth): implement ST-02 token refresh")

        # 3. Delete src/legacy/old.py in git history
        (repo / "src" / "legacy" / "old.py").unlink()
        commit_all(repo, "refactor: remove legacy old.py")

        # 4. Bookkeeping chore(roadmap): commit mentioning ST-06 should NOT flag ST-06
        rm = repo / "ROADMAP.md"
        rm.write_text(
            "# Stale Test Roadmap\n\n"
            "## Now\n"
            "- [ ] `ST-01` Branch already merged\n"
            "- [ ] `ST-02` Token refresh feature\n"
            "- [ ] `ST-03` Clean up legacy module (`src/legacy/old.py`)\n"
            "- [ ] `ST-04` Fix crash in `src/ghost/missing.py:42`\n"
            "- [ ] `ST-05` Create `src/planned/new_feature.py` for exports\n"
            "- [ ] `ST-06` Improve logging in `src/app/main.py`\n"
            "- [x] `ST-07` Already done item (`src/ghost/gone.py`)\n",
            encoding="utf-8",
        )
        commit_all(repo, "chore(roadmap): add ST-06 to roadmap")

        res = roadmap.check_stale_tickets(rm)
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "deterministic")
        self.assertEqual(res["open_count"], 6)
        by_id = {entry["id"]: entry for entry in res["stale"]}
        self.assertEqual(set(by_id.keys()), {"ST-01", "ST-02", "ST-03", "ST-04"})

        self.assertEqual(by_id["ST-01"]["confidence"], "high")
        self.assertTrue(any(s["kind"] == "merged_branch" for s in by_id["ST-01"]["signals"]))

        self.assertEqual(by_id["ST-02"]["confidence"], "high")
        self.assertTrue(any(s["kind"] == "commit_ref" for s in by_id["ST-02"]["signals"]))
        self.assertTrue(by_id["ST-02"]["suggested_sha"])

        self.assertEqual(by_id["ST-03"]["confidence"], "high")
        self.assertTrue(any(s["kind"] == "deleted_file" for s in by_id["ST-03"]["signals"]))

        self.assertEqual(by_id["ST-04"]["confidence"], "medium")
        self.assertTrue(any(s["kind"] == "missing_file" for s in by_id["ST-04"]["signals"]))

        # LLM pass adds semantic finding for ST-06
        llm_json = json.dumps({
            "stale": [{"id": "ST-06", "confidence": "medium", "reason": "Already superseded by structured logger"}],
        })

        def fake_planner(cli: str, prompt: str, model: str | None = None):
            return cli, [sys.executable, "-c", f"print({llm_json!r})"]

        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_planner):
            with mock.patch("roadmap_pkg.audit.detect_installed_clis", return_value=["claude"]):
                res_llm = roadmap.check_stale_tickets_llm(rm)
        self.assertTrue(res_llm["ok"])
        self.assertEqual(res_llm["mode"], "llm")
        by_id_llm = {entry["id"]: entry for entry in res_llm["stale"]}
        self.assertIn("ST-06", by_id_llm)
        self.assertTrue(any(s["kind"] == "llm_review" for s in by_id_llm["ST-06"]["signals"]))

    def test_clean_title_structured_sections_and_prompt_wiring(self) -> None:
        # 1. Trailing file:line paths (including multi-line specs like :49,213) are stripped cleanly
        raw_title = (
            "Double-stacked containers pack fine but get no loading order or guide PDF "
            "(src/load-planner/loading-order.ts:160, src/load-planner/engine/pack.ts:49,213, src/load-planner/loading-guide.ts:97)"
        )
        clean, files = roadmap._clean_display_title(raw_title)
        self.assertEqual(clean, "Double-stacked containers pack fine but get no loading order or guide PDF")
        self.assertEqual(
            files,
            [
                "src/load-planner/loading-order.ts:160",
                "src/load-planner/engine/pack.ts:49,213",
                "src/load-planner/loading-guide.ts:97",
            ],
        )
        # Non-path parentheticals are preserved untouched
        kept, no_files = roadmap._clean_display_title("Add billing webhook (Phase 2)")
        self.assertEqual(kept, "Add billing webhook (Phase 2)")
        self.assertEqual(no_files, [])

        # 2. Legacy ticket without **Story:** does not mislabel technical prose as User Story
        legacy_details = [
            "  - The engine (allowedOrientations, packPass) limits a stack by inside height only, while buildLoadingOrder rejects any package whose top is above doorHeight (repro: 20 ft dry, 20 Euro pallets 1150 mm high, maxLayers: 2 -> DOOR_POSITION errors).",
        ]
        leg = roadmap._extract_structured_sections(raw_title, legacy_details)
        self.assertEqual(leg["display_title"], clean)
        self.assertFalse(leg["is_user_story"])
        self.assertEqual(leg["story"], "")
        self.assertEqual(len(leg["technical_context"]), 1)
        self.assertIn("20 ft dry", leg["repro"])
        self.assertEqual(len(leg["files"]), 3)

        # 3. Full structured ticket parses every section and feeds runner._stage_prompts
        rm = self.root / "ROADMAP_STRUCT.md"
        rm.write_text(
            "# Demo\n\n## Now\n"
            "- [ ] `LP-14` [P1 Bug] Double-stacked containers pack fine but get no loading order or guide PDF\n"
            "  - **Story:** As a warehouse load planner, I want double-stacked containers to produce a valid loading order so I can ship stacked loads.\n"
            "  - **Technical Context:** The engine limits a stack by inside height only, while buildLoadingOrder rejects p.z + p.height > doorHeight (repro: 20 ft dry, 20 Euro pallets).\n"
            "  - **Files:** `src/load-planner/loading-order.ts:160`, `src/load-planner/engine/pack.ts:49,213`\n"
            "  - **Verify:** `npm test -- loading-order.test.ts`\n"
            "  - **Guardrails:** Keep rejecting single packages taller than `doorHeight`.\n"
            "  - Regression test covers stacked-valid and over-door-height cases.\n",
            encoding="utf-8",
        )
        it = roadmap.parse_roadmap(rm)[0]
        sec = roadmap._extract_structured_sections(it.title, it.details)
        self.assertTrue(sec["is_user_story"])
        self.assertTrue(sec["story"].startswith("As a warehouse load planner"))
        self.assertIn("20 ft dry", sec["repro"])
        self.assertEqual(sec["files"], ["src/load-planner/loading-order.ts:160", "src/load-planner/engine/pack.ts:49,213"])
        self.assertIn("loading-order.test.ts", sec["verify"])
        self.assertIn("doorHeight", sec["guardrails"])
        self.assertEqual(len(sec["criteria"]), 1)

        prompts = roadmap._stage_prompts(it, rm, self.root / "plan.md", has_planner=True, has_tester=True)
        for needle in (
            "Story: As a warehouse load planner",
            "Technical Context:",
            "Repro: 20 ft dry",
            "Files: src/load-planner/loading-order.ts:160, src/load-planner/engine/pack.ts:49,213",
            "Verify (must pass): `npm test -- loading-order.test.ts`",
            "Guardrails (do not break): Keep rejecting single packages taller than `doorHeight`.",
        ):
            self.assertIn(needle, prompts["builder"])

    def test_parked_status_parsing_transitions_and_autostart_skip(self) -> None:
        rm = self.root / "ROADMAP_PARKED.md"
        rm.write_text(
            "# Parked Test\n\n## Now\n"
            "- [p] `PK-01` Deferred pilot task\n"
            "- [ ] `PK-02` Active next task\n",
            encoding="utf-8",
        )
        items = {it.id: it for it in roadmap.parse_roadmap(rm)}
        self.assertEqual(items["PK-01"].status, "parked")
        self.assertEqual(items["PK-02"].status, "todo")

        # start_next_ready skips PK-01 (parked) and promotes PK-02
        started, _ = roadmap.start_next_ready(rm, spawn=False)
        self.assertIsNotNone(started)
        self.assertEqual(started.id, "PK-02")

        # Transition PK-02 -> parked writes [p] and PK-01 -> todo writes [ ]
        self.assertTrue(roadmap.set_item_status(rm, "PK-02", "parked", None))
        self.assertTrue(roadmap.set_item_status(rm, "PK-01", "todo", None))
        txt = rm.read_text(encoding="utf-8")
        self.assertIn("- [ ] `PK-01`", txt)
        self.assertIn("- [p] `PK-02`", txt)
        refreshed = {it.id: it for it in roadmap.parse_roadmap(rm)}
        self.assertEqual(refreshed["PK-01"].status, "todo")
        self.assertEqual(refreshed["PK-02"].status, "parked")

    def test_enrich_scan_draft_and_apply_preserves_tags_and_deps(self) -> None:
        rm = self.root / "ROADMAP_ENRICH.md"
        rm.write_text(
            "# Enrich Test\n\n## Now\n"
            "- [ ] `EN-01` [P2 Feature] Xero integration [depends: EN-02]\n"
            "- [ ] `EN-02` Already enriched task\n"
            "  - **Story:** As an admin, I want billing sync so invoices stay accurate.\n"
            "  - **Technical Context:** Syncs via webhook.\n"
            "  - **Files:** `src/billing/sync.ts`\n"
            "  - **Verify:** `npm test -- sync`\n"
            "- [x] `EN-03` Already done one-liner\n",
            encoding="utf-8",
        )
        scan = roadmap.find_thin_tickets(rm)
        self.assertTrue(scan["ok"])
        self.assertEqual([t["id"] for t in scan["thin"]], ["EN-01"])
        self.assertIn("Story", scan["thin"][0]["missing"])

        llm_json = json.dumps({
            "enriched": [{
                "id": "EN-01",
                "status_check": "needed",
                "stale_reason": "",
                "stale_sha": "",
                "title": "Sync issued invoices to Xero",
                "story": "As an exporter, I want issued invoices synced to Xero so I avoid manual re-keying.",
                "technical_context": "OAuth2 connection per org with queued sync worker.",
                "files": ["src/integrations/xero.ts", "src/worker/queue.ts"],
                "verify": "npm test -- xero-sync",
                "guardrails": "Never block invoice issuing when Xero is down.",
            }]
        })

        def fake_planner(cli: str, prompt: str, model: str | None = None):
            return cli, [sys.executable, "-c", f"print({llm_json!r})"]

        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_planner):
            with mock.patch("roadmap_pkg.audit.detect_installed_clis", return_value=["claude"]):
                drafted = roadmap.draft_ticket_enrichments(rm, ["EN-01"])
        self.assertTrue(drafted["ok"])
        self.assertEqual(drafted["count"], 1)
        self.assertEqual(drafted["drafts"][0]["status_check"], "needed")

        applied = roadmap.apply_ticket_enrichments(rm, drafted["drafts"])
        self.assertTrue(applied["ok"])
        self.assertEqual(applied["applied"], ["EN-01"])

        # Verify tags, [depends: EN-02], and structured fields are all preserved/written cleanly
        en1 = next(it for it in roadmap.parse_roadmap(rm) if it.id == "EN-01")
        self.assertEqual(en1.title, "Sync issued invoices to Xero")
        self.assertIn("P2 Feature", en1.tags)
        self.assertEqual(en1.depends_on, ["EN-02"])
        sec = roadmap._extract_structured_sections(en1.title, en1.details)
        self.assertTrue(sec["is_user_story"])
        self.assertEqual(sec["files"], ["src/integrations/xero.ts", "src/worker/queue.ts"])
        self.assertEqual(sec["verify"], "npm test -- xero-sync")
        self.assertIn("Never block invoice issuing", sec["guardrails"])

        # After enrichment, EN-01 is no longer flagged as thin
        scan_after = roadmap.find_thin_tickets(rm)
        self.assertEqual(scan_after["thin_count"], 0)

    def test_check_stale_http_endpoints_and_startup_hook(self) -> None:
        repo = self.root / "stale_srv_repo"
        repo.mkdir()
        init_git_repo(repo)
        (repo / "src").mkdir()
        (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
        commit_all(repo, "feat: implement SR-01 already")

        rm = repo / "ROADMAP.md"
        rm.write_text(
            "# Server Stale Test\n\n"
            "## Now\n"
            "- [ ] `SR-01` Already committed task\n"
            "- [ ] `SR-02` Still open task (`src/a.py`)\n",
            encoding="utf-8",
        )
        roadmap.save_config(rm, {"check_stale_on_startup": True})

        port = roadmap._pick_free_port()
        srv_thread = threading.Thread(target=roadmap.serve_board, args=(rm, port, False), daemon=True)
        srv_thread.start()
        try:
            deadline = time.time() + 5.0
            while time.time() < deadline:
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                    conn.request("GET", "/health")
                    if conn.getresponse().status == 200:
                        conn.close()
                        break
                    conn.close()
                except OSError:
                    time.sleep(0.05)

            # Extract session token from GET /
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/")
            resp = conn.getresponse()
            html_body = resp.read().decode("utf-8")
            conn.close()
            self.assertEqual(resp.status, 200)
            m_tok = re.search(r'"api_token"\s*:\s*"([^"]+)"', html_body)
            self.assertIsNotNone(m_tok)
            token = m_tok.group(1)

            # Startup hook populated startup_stale in /api/state
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/state")
            st_data = json.loads(conn.getresponse().read().decode("utf-8"))
            conn.close()
            self.assertTrue(st_data["meta"]["check_stale_on_startup"])
            self.assertIsNotNone(st_data["meta"]["startup_stale"])
            self.assertEqual(st_data["meta"]["startup_stale"]["stale_count"], 1)
            self.assertEqual(st_data["meta"]["startup_stale"]["stale"][0]["id"], "SR-01")

            headers = {
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{port}",
                "Sec-Fetch-Site": "same-origin",
                "X-Roadmap-Token": token,
            }

            # Toggle check_stale_on_startup off via /api/agents
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/api/agents", body=json.dumps({"check_stale_on_startup": False}), headers=headers)
            ag_resp = json.loads(conn.getresponse().read().decode("utf-8"))
            conn.close()
            self.assertFalse(ag_resp["check_stale_on_startup"])

            # POST /api/check-stale
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/api/check-stale", body=json.dumps({"mode": "deterministic"}), headers=headers)
            chk_resp = json.loads(conn.getresponse().read().decode("utf-8"))
            conn.close()
            self.assertTrue(chk_resp["ok"])
            self.assertEqual(chk_resp["stale_count"], 1)

            # POST /api/check-stale/apply marks SR-01 done
            entry = chk_resp["stale"][0]
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "POST",
                "/api/check-stale/apply",
                body=json.dumps({"tickets": [{"id": entry["id"], "sha": entry["suggested_sha"], "summary": entry["suggested_summary"]}]}),
                headers=headers,
            )
            app_resp = json.loads(conn.getresponse().read().decode("utf-8"))
            conn.close()
            self.assertTrue(app_resp["ok"])
            self.assertEqual(app_resp["marked"], ["SR-01"])
            self.assertEqual(app_resp["errors"], [])

            # Verify ROADMAP.md updated and startup_stale cleared
            items_after = {it.id: it for it in roadmap.parse_roadmap(rm)}
            self.assertEqual(items_after["SR-01"].status, "done")
            self.assertEqual(items_after["SR-02"].status, "todo")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/state")
            st_after = json.loads(conn.getresponse().read().decode("utf-8"))
            conn.close()
            self.assertEqual(st_after["meta"]["startup_stale"]["stale_count"], 0)
        finally:
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                conn.request("POST", "/api/shutdown", body="{}", headers={
                    "Content-Type": "application/json",
                    "Origin": f"http://127.0.0.1:{port}",
                    "Sec-Fetch-Site": "same-origin",
                    "X-Roadmap-Token": locals().get("token", ""),
                })
                conn.getresponse().read()
                conn.close()
            except Exception:
                pass
            srv_thread.join(timeout=3)

    def test_ticket_category_pill_colors(self) -> None:
        tpl = (SKILL_DIR / "scripts" / "board_template.html").read_text(encoding="utf-8")
        for needle in (
            ".badge-orange",
            ".badge-blue",
            "function tagBadgeClass(tag)",
            'if (/\\bbug(s|fix)?\\b/.test(t)) return "badge-red";',
            'if (/\\bfeature(s)?\\b/.test(t)) return "badge-orange";',
            'if (/\\bsecurity\\b/.test(t)) return "badge-blue";',
            "badge ${tagBadgeClass(t)}",
        ):
            self.assertIn(needle, tpl)

    def test_max_parallel_setting_lock_and_targeted_finish(self) -> None:
        self.assertEqual(roadmap.clamp_max_parallel(0), 1)
        self.assertEqual(roadmap.clamp_max_parallel(2), 2)
        self.assertEqual(roadmap.clamp_max_parallel(99), 4)

        rm = Path(self.tmp.name) / "ROADMAP_PAR.md"
        rm.write_text(
            "# Roadmap\n\n## Now\n"
            "- [~] `PR-01` First parallel ticket\n"
            "- [~] `PR-02` Second parallel ticket\n"
            "- [ ] `PR-03` Third ready ticket\n"
            "- [ ] `PR-04` Fourth ready ticket\n",
            encoding="utf-8",
        )
        # Finishing PR-02 explicitly must not touch PR-01
        done_item, _ = roadmap.finish_active(rm, "Finished PR-02", "abc1234", item_id="PR-02")
        self.assertIsNotNone(done_item)
        self.assertEqual(done_item.id, "PR-02")
        self.assertTrue((roadmap.runs_dir_for(rm).parent / "merge.lock").exists())
        by_id = {it.id: it.status for it in roadmap.parse_roadmap(rm)}
        self.assertEqual(by_id["PR-01"], "in_progress")
        self.assertEqual(by_id["PR-02"], "done")

        # Prompt finish_cmd includes --id for parallel safety
        items = roadmap.parse_roadmap(rm)
        pr1 = next(it for it in items if it.id == "PR-01")
        prompts = roadmap._stage_prompts(pr1, rm, roadmap.plan_path_for(rm, pr1.id), True, True)
        self.assertIn('--id "PR-01"', prompts["tester"])

        # ensure_auto_started fills up to max_parallel (3) slots
        roadmap.save_config(rm, {"auto_start": True, "worktrees": True, "max_parallel": 3})
        spawned_ids: list[str] = []

        def fake_spawn(path: Path, item: roadmap.RoadmapItem, **kwargs):
            spawned_ids.append(item.id)
            ap = roadmap.active_run_path_for(path, item.id)
            ap.parent.mkdir(parents=True, exist_ok=True)
            ap.write_text(json.dumps({"id": item.id, "pid": os.getpid(), "agent": "claude", "stage": "builder"}), encoding="utf-8")
            return {"id": item.id, "pid": os.getpid(), "agent": "claude", "stage": "builder"}

        with mock.patch.object(roadmap, "spawn_agent_for_ticket", side_effect=fake_spawn):
            roadmap.ensure_auto_started(rm)
        self.assertEqual(spawned_ids, ["PR-01", "PR-03", "PR-04"])

        # Board template exposes 1-4 max parallel selector
        tpl = (SKILL_DIR / "scripts" / "board_template.html").read_text(encoding="utf-8")
        for needle in ("ag-max-parallel-btns", 'data-maxp="4"', "syncMaxParallelUI", "max_parallel: draftMaxParallel"):
            self.assertIn(needle, tpl)

    def test_run_commits_listing_diff_and_template(self) -> None:
        repo = Path(self.tmp.name) / "commits_repo"
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        rm = repo / "ROADMAP.md"
        rm.write_text("# Roadmap\n\n## Now\n- [~] `CM-01` [P1 Bug] Fix widget\n", encoding="utf-8")
        (repo / "app.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial"], check=True)

        wt_info = roadmap.ensure_ticket_worktree(repo, "CM-01")
        self.assertIsNotNone(wt_info)
        wt_path, _branch = wt_info
        (wt_path / "app.txt").write_text("v1\nv2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt_path), "add", "app.txt"], check=True)
        subprocess.run(["git", "-C", str(wt_path), "commit", "-q", "-m", "Add v2 line"], check=True)
        (wt_path / "test_app.txt").write_text("assert ok\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt_path), "add", "test_app.txt"], check=True)
        subprocess.run(["git", "-C", str(wt_path), "commit", "-q", "-m", "Verify test suite passes"], check=True)

        items = roadmap.parse_roadmap(rm)
        data = roadmap.list_run_commits(rm, items, [], roadmap._extract_completed_sha)
        self.assertTrue(data["is_git"])
        self.assertEqual(len(data["runs"]), 1)
        run = data["runs"][0]
        self.assertEqual(run["id"], "CM-01")
        self.assertTrue(run["unmerged"])
        self.assertEqual(run["commit_count"], 2)
        self.assertEqual(run["file_count"], 2)
        self.assertGreaterEqual(run["add"], 2)
        self.assertEqual(run["commits"][0]["stage"], "tester")
        self.assertEqual(run["commits"][1]["stage"], "builder")

        diff_ok = roadmap.get_commit_diff(repo, run["commits"][1]["full_sha"], "app.txt")
        self.assertTrue(diff_ok["ok"])
        self.assertTrue(any(l["t"] == "add" and "v2" in l["s"] for l in diff_ok["lines"]))

        diff_bad = roadmap.get_commit_diff(repo, "--exec=evil", "app.txt")
        self.assertFalse(diff_bad["ok"])

        html_out = roadmap.render_commits_html("TestApp", api_token="tok123")
        self.assertIn("TestApp", html_out)
        self.assertIn("tok123", html_out)
        self.assertNotIn("__PROJECT_NAME__", html_out)
        self.assertNotIn("__META_JSON__", html_out)
        for needle in ("rail-filter", "Files Changed", "timeline", "top-unmerged-pill"):
            self.assertIn(needle, html_out)

        summary = roadmap.summarize_run_commits(repo, items)
        self.assertEqual(summary["unmerged_runs"], 1)
        self.assertEqual(summary["by_id"]["CM-01"]["count"], 2)

        board_tpl = (SKILL_DIR / "scripts" / "board_template.html").read_text(encoding="utf-8")
        for needle in ("view-commits", "commits-unmerged-pill", "commit-chip", "updateCommitsNavBadge"):
            self.assertIn(needle, board_tpl)

    def test_windows_msvcrt_lock_taskkill_and_install_ps1(self) -> None:
        from roadmap_pkg import runner as runner_mod, storage as storage_mod

        # Verify msvcrt lock/unlock path when fcntl is unavailable
        calls: list[tuple[int, int]] = []

        class FakeMsvcrt:
            LK_LOCK = 1
            LK_NBLCK = 2
            LK_UNLCK = 0

            @staticmethod
            def locking(fd: int, mode: int, nbytes: int) -> None:
                calls.append((mode, nbytes))

        with mock.patch.object(storage_mod, "fcntl", None), mock.patch.object(storage_mod, "msvcrt", FakeMsvcrt):
            with storage_mod.roadmap_lock(self.rm):
                pass
        self.assertEqual(calls, [(2, 1), (0, 1)])

        # Verify Windows process-tree kill uses taskkill /PID <pid> /T /F
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            res = mock.MagicMock()
            res.returncode = 0
            return res

        with mock.patch.object(runner_mod.sys, "platform", "win32"), \
             mock.patch.object(runner_mod, "which_safe", return_value="taskkill"), \
             mock.patch.object(runner_mod, "_pid_is_alive", return_value=True), \
             mock.patch.object(runner_mod.subprocess, "run", side_effect=fake_run):
            self.assertTrue(runner_mod._terminate_pid(12345, group=True))
        self.assertEqual(seen_cmds, [["taskkill", "/PID", "12345", "/T", "/F"]])


    def test_derive_project_prefix_and_empty_audit_import(self) -> None:
        self.assertEqual(roadmap.derive_project_prefix("ForgeCMS"), "FC")
        self.assertEqual(roadmap.derive_project_prefix("forgecms"), "FC")
        self.assertEqual(roadmap.derive_project_prefix("mycalenda.com"), "MC")
        self.assertEqual(roadmap.derive_project_prefix("acme-billing-app"), "ABA")
        self.assertEqual(roadmap.derive_project_prefix("roadmap"), "RM")
        self.assertEqual(roadmap.derive_project_prefix("atlas"), "AT")

        proj = Path(self.tmp.name) / "ForgeCMS"
        (proj / "docs" / "audits").mkdir(parents=True, exist_ok=True)
        rm = proj / "ROADMAP.md"
        rm.write_text("# Roadmap\n\n## Now\n\n## Next\n", encoding="utf-8")
        (proj / "docs" / "audits" / "audit-2026-12-07.md").write_text(
            "# Codebase Audit\n\n## Bugs\n\n"
            "- [ ] **[1] [P1] Security** — Missing CSRF check\n"
            "      Handler skips token check.\n"
            "      Forged POST requests succeed.\n"
            "      📍 src/auth.rs:10\n",
            encoding="utf-8",
        )
        added = roadmap.import_audit_findings_to_roadmap(rm, [1])
        self.assertEqual(added, ["FC-01"])

    def test_unfinished_pipeline_marks_needs_review_and_tester_handles_preexisting_failures(self) -> None:
        rm = self.root / "NR_ROADMAP.md"
        rm.write_text("# Demo\n\n## Now\n- [~] `NR-01` Studio settings update\n", encoding="utf-8")
        roadmap.save_config(rm, {"roles": {"planner": "none", "builder": "codex", "tester": "none"}, "worktrees": False})

        def fake_cmd(cli: str, prompt: str, model: str | None = None):
            return cli, [sys.executable, "-c", "print('Done editing but did not call finish')"]

        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            rc = roadmap.run_ticket_pipeline(rm, "NR-01")
        self.assertEqual(rc, 0)
        st = roadmap.load_run_statuses(rm).get("NR-01") or {}
        self.assertEqual(st.get("state"), "needs_review")
        self.assertIn("stopped without", st.get("message", "").lower())
        log_txt = (roadmap.runs_dir_for(rm) / "NR-01.log").read_text(encoding="utf-8")
        self.assertIn("needs review", log_txt.lower())
        self.assertNotIn("Pipeline finished — NR-01 is still In Progress", log_txt)

        # Verify Tester prompt explicitly instructs not to stall on unrelated pre-existing test failures
        it = roadmap.parse_roadmap(rm)[0]
        prompts = roadmap._stage_prompts(it, rm, roadmap.plan_path_for(rm, it.id), False, True)
        self.assertIn("pre-existing, unrelated failures", prompts["tester"])
        self.assertIn("NEVER exit silently with uncommitted changes", prompts["tester"])

        # Verify 1-shot completion guard fires when worktree has uncommitted files and returns rc=1 if still unfinished
        repo = self.root / "guard_repo"
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
        g_rm = repo / "ROADMAP.md"
        g_rm.write_text("# Demo\n\n## Now\n- [~] `GD-01` Guard test ticket\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "ROADMAP.md"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
        roadmap.save_config(g_rm, {"roles": {"planner": "none", "builder": "codex", "tester": "claude"}, "worktrees": True})
        wt_info = roadmap.ensure_ticket_worktree(repo, "GD-01")
        assert wt_info is not None
        (wt_info[0] / "dirty.txt").write_text("uncommitted work\n", encoding="utf-8")

        seen_prompts: list[str] = []

        def fake_guard_cmd(cli: str, prompt: str, model: str | None = None):
            seen_prompts.append(prompt)
            return cli, [sys.executable, "-c", "print('exiting without finish')"]

        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_guard_cmd):
            g_rc = roadmap.run_ticket_pipeline(g_rm, "GD-01")
        self.assertEqual(g_rc, 1)
        self.assertTrue(any("COMPLETION GUARD for GD-01" in p for p in seen_prompts))
        g_st = roadmap.load_run_statuses(g_rm).get("GD-01") or {}
        self.assertEqual(g_st.get("state"), "needs_review")
        self.assertEqual(g_st.get("exit_code"), 1)
        self.assertIn("1 uncommitted file", g_st.get("message", ""))

        # Verify untracked .claude-flow/ and .swarm/ runtime dirs do NOT block merge_and_cleanup_worktree
        (wt_info[0] / "dirty.txt").unlink()
        (wt_info[0] / "clean.txt").write_text("shipped\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt_info[0]), "add", "clean.txt"], check=True)
        subprocess.run(["git", "-C", str(wt_info[0]), "commit", "-q", "-m", "add clean"], check=True)
        (wt_info[0] / ".claude-flow").mkdir(exist_ok=True)
        (wt_info[0] / ".claude-flow" / "state.json").write_text("{}\n", encoding="utf-8")
        (wt_info[0] / ".swarm").mkdir(exist_ok=True)
        (wt_info[0] / ".swarm" / "db.sqlite").write_text("x\n", encoding="utf-8")
        ok, err = roadmap.merge_and_cleanup_worktree(repo, "GD-01")
        self.assertTrue(ok, err)
        self.assertFalse(wt_info[0].exists())

        # Verify Auto-Start skips [owner-gated] tickets and starts the next autonomous ready ticket
        og_rm = self.root / "OG_ROADMAP.md"
        og_rm.write_text(
            "# Demo\n\n## Now\n"
            "- [ ] `OG-01` Verify live production email delivery [owner-gated]\n"
            "- [ ] `OG-02` Autonomous coding ticket\n",
            encoding="utf-8",
        )
        roadmap.save_config(og_rm, {"auto_start": True, "worktrees": True, "max_parallel": 1})
        spawned_og: list[str] = []

        def fake_og_spawn(path: Path, item: roadmap.RoadmapItem, **kwargs):
            spawned_og.append(item.id)
            return {"id": item.id, "pid": os.getpid(), "agent": "claude", "stage": "builder"}

        with mock.patch.object(roadmap, "spawn_agent_for_ticket", side_effect=fake_og_spawn):
            started, _ = roadmap.ensure_auto_started(og_rm)
        self.assertIsNotNone(started)
        self.assertEqual(started.id, "OG-02")
        self.assertEqual(spawned_og, ["OG-02"])
        og_by_id = {i.id: i.status for i in roadmap.parse_roadmap(og_rm)}
        self.assertEqual(og_by_id["OG-01"], "todo")
        self.assertEqual(og_by_id["OG-02"], "in_progress")

        # Verify merge_and_cleanup_worktree(..., auto_commit=True) commits dirty files, skips .claude-flow/, and merges cleanly
        ac_wt = roadmap.ensure_ticket_worktree(repo, "AC-01")
        assert ac_wt is not None
        (ac_wt[0] / "new_feature.txt").write_text("auto committed\n", encoding="utf-8")
        (ac_wt[0] / ".claude-flow").mkdir(exist_ok=True)
        (ac_wt[0] / ".claude-flow" / "tmp.json").write_text("{}\n", encoding="utf-8")
        ac_ok, ac_err = roadmap.merge_and_cleanup_worktree(repo, "AC-01", auto_commit=True)
        self.assertTrue(ac_ok, ac_err)
        self.assertTrue((repo / "new_feature.txt").exists())
        self.assertFalse((repo / ".claude-flow").exists())
        self.assertFalse(ac_wt[0].exists())

        # Verify disable_skills passes --disable-slash-commands on claude & agy (and omits it when False)
        with mock.patch.object(roadmap.shutil, "which", side_effect=lambda name, **_kw: f"/usr/bin/{name}"):
            _, c_on = roadmap.command_for_cli("claude", "hi", disable_skills=False, extra_dirs=[Path("/tmp/rm-plans")])
            _, c_off = roadmap.command_for_cli("claude", "hi", disable_skills=True)
            self.assertIn("--permission-mode", c_on)
            self.assertIn("auto", c_on)
            self.assertIn("--add-dir", c_on)
            self.assertIn(str(Path("/tmp/rm-plans")), c_on)
            _, a_on = roadmap.command_for_cli("agy", "hi", disable_skills=False)
            _, a_off = roadmap.command_for_cli("agy", "hi", disable_skills=True)
        self.assertNotIn("--disable-slash-commands", c_on)
        self.assertIn("--disable-slash-commands", c_off)
        self.assertNotIn("--disable-slash-commands", a_on)
        self.assertIn("--disable-slash-commands", a_off)



class DrainUnreadBodyTests(unittest.TestCase):
    def test_reads_only_the_unconsumed_rest_of_the_body(self) -> None:
        import io
        rfile = io.BytesIO(b"a" * 100 + b"NEXT")
        rfile.read(30)
        self.assertEqual(roadmap.drain_unread_body(rfile, "100", 30), 70)
        self.assertEqual(rfile.read(), b"NEXT")

    def test_nothing_to_drain(self) -> None:
        import io
        for length in (None, "", "0", "abc", "10"):
            rfile = io.BytesIO(b"0123456789")
            consumed = 10 if length == "10" else 0
            if consumed:
                rfile.read(10)
            self.assertEqual(roadmap.drain_unread_body(rfile, length, consumed), 0)

    def test_drain_is_capped_and_stops_at_eof(self) -> None:
        import io
        big = io.BytesIO(b"x" * (roadmap._MAX_DRAIN_BYTES + 5000))
        self.assertEqual(roadmap.drain_unread_body(big, str(10 * roadmap._MAX_DRAIN_BYTES), 0), roadmap._MAX_DRAIN_BYTES)
        short = io.BytesIO(b"x" * 10)
        self.assertEqual(roadmap.drain_unread_body(short, "1000", 0), 10)


class ResumeAndFailoverTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self._state_td = tempfile.TemporaryDirectory()
        self._prev_state = os.environ.get("ROADMAP_STATE_DIR")
        os.environ["ROADMAP_STATE_DIR"] = self._state_td.name
        self.rm = self.root / "ROADMAP.md"
        self.rm.write_text("# Demo\n\n## Now\n- [~] `RF-01` Resume & failover test\n", encoding="utf-8")

    def tearDown(self) -> None:
        if self._prev_state is None:
            os.environ.pop("ROADMAP_STATE_DIR", None)
        else:
            os.environ["ROADMAP_STATE_DIR"] = self._prev_state
        self._td.cleanup()
        self._state_td.cleanup()

    def test_failover_candidates_prefers_configured_roles_then_installed(self) -> None:
        roles = {"planner": "agy", "builder": "claude", "tester": "codex"}
        installed = ["claude", "codex", "agy", "grok"]
        cands = roadmap.failover_candidates("codex", roles, installed)
        self.assertEqual(cands, ["claude", "agy", "grok"])
        cands_after = roadmap.failover_candidates("codex", roles, installed, tried={"codex", "claude"})
        self.assertEqual(cands_after, ["agy", "grok"])

    def test_restart_resumes_from_last_stopped_stage(self) -> None:
        roadmap.save_config(
            self.rm,
            {
                "roles": {"planner": "claude", "builder": "agy", "tester": "codex"},
                "worktrees": False,
                "auto_failover": False,
            },
        )
        ran_stages: list[tuple[str, str]] = []
        fail_tester = True

        def fake_cmd(cli: str, prompt: str, model: str | None = None):
            stage = "planner" if "Role: PLANNER" in prompt else ("tester" if "Role: TESTER" in prompt else "builder")
            ran_stages.append((stage, cli))
            if stage == "tester" and fail_tester:
                return cli, [sys.executable, "-c", "import sys; print('auth expired'); sys.exit(1)"]
            if stage == "tester":
                # Simulate tester finishing the ticket
                code = (
                    "import pathlib, sys; "
                    "p = pathlib.Path(sys.argv[1]); "
                    "p.write_text(p.read_text(encoding='utf-8').replace('- [~]', '- [x]'), encoding='utf-8'); "
                    "print('tester passed')"
                )
                return cli, [sys.executable, "-c", code, str(self.rm)]
            return cli, [sys.executable, "-c", f"print('{stage} ok')"]

        with mock.patch.object(roadmap, "detect_installed_clis", return_value=["claude", "codex", "agy"]), \
             mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            rc1 = roadmap.run_ticket_pipeline(self.rm, "RF-01")
        self.assertEqual(rc1, 1)
        self.assertEqual(ran_stages, [("planner", "claude"), ("builder", "agy"), ("tester", "codex")])
        self.assertEqual(roadmap.last_stopped_stage(self.rm, "RF-01"), "tester")
        rs1 = roadmap.load_run_statuses(self.rm).get("RF-01") or {}
        self.assertEqual(rs1.get("state"), "failed")
        self.assertEqual(rs1.get("stage"), "tester")
        self.assertEqual(rs1.get("agent"), "codex")

        # Now user fixes codex auth and resumes from last stopped stage: planner & builder must be skipped!
        ran_stages.clear()
        fail_tester = False
        stopped = roadmap.last_stopped_stage(self.rm, "RF-01")
        with mock.patch.object(roadmap, "detect_installed_clis", return_value=["claude", "codex", "agy"]), \
             mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            rc2 = roadmap.run_ticket_pipeline(self.rm, "RF-01", start_stage=stopped)
        self.assertEqual(rc2, 0)
        self.assertEqual(ran_stages, [("tester", "codex")])
        self.assertEqual(roadmap.load_run_statuses(self.rm).get("RF-01", {}).get("state"), "completed")
        self.assertIsNone(roadmap.last_stopped_stage(self.rm, "RF-01"))
        log_txt = (roadmap.runs_dir_for(self.rm) / "RF-01.log").read_text(encoding="utf-8")
        self.assertIn("skipped (resuming from Tester)", log_txt)

    def test_auto_failover_switches_agent_when_enabled(self) -> None:
        roadmap.save_config(
            self.rm,
            {
                "roles": {"planner": "none", "builder": "claude", "tester": "codex"},
                "models": {"planner": "", "builder": "", "tester": "gpt-5.4@high"},
                "worktrees": False,
                "auto_failover": True,
            },
        )
        calls: list[tuple[str, str | None]] = []

        def fake_cmd(cli: str, prompt: str, model: str | None = None):
            calls.append((cli, model))
            if cli == "codex":
                return cli, [sys.executable, "-c", "import sys; print('401 re-auth required'); sys.exit(1)"]
            if "Role: TESTER" in prompt:
                code = (
                    "import pathlib, sys; "
                    "p = pathlib.Path(sys.argv[1]); "
                    "p.write_text(p.read_text(encoding='utf-8').replace('- [~]', '- [x]'), encoding='utf-8'); "
                    "print('failover tester passed')"
                )
                return cli, [sys.executable, "-c", code, str(self.rm)]
            return cli, [sys.executable, "-c", "print('builder ok')"]

        with mock.patch.object(roadmap, "detect_installed_clis", return_value=["claude", "codex", "agy"]), \
             mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            rc = roadmap.run_ticket_pipeline(self.rm, "RF-01")
        self.assertEqual(rc, 0)
        # Builder ran on claude, Tester tried codex (with its model), failed, failed over to claude (with default model None)
        self.assertEqual(calls, [("claude", None), ("codex", "gpt-5.4@high"), ("claude", None)])
        self.assertEqual(roadmap.load_run_statuses(self.rm).get("RF-01", {}).get("state"), "completed")
        log_txt = (roadmap.runs_dir_for(self.rm) / "RF-01.log").read_text(encoding="utf-8")
        self.assertIn("Auto-Failover switching to claude", log_txt)
        comments = roadmap.load_ticket_comments(self.rm, "RF-01")
        self.assertTrue(any("Auto-failover: Tester switched from codex to claude" in c.get("body", "") for c in comments))

    def test_auto_failover_exhausted_records_failed_stage(self) -> None:
        roadmap.save_config(
            self.rm,
            {
                "roles": {"planner": "none", "builder": "claude", "tester": "codex"},
                "worktrees": False,
                "auto_failover": True,
            },
        )
        attempted: list[str] = []

        def fake_cmd(cli: str, prompt: str, model: str | None = None):
            if "Role: TESTER" in prompt:
                attempted.append(cli)
                return cli, [sys.executable, "-c", "import sys; sys.exit(2)"]
            return cli, [sys.executable, "-c", "print('builder ok')"]

        with mock.patch.object(roadmap, "detect_installed_clis", return_value=["claude", "codex"]), \
             mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            rc = roadmap.run_ticket_pipeline(self.rm, "RF-01")
        self.assertEqual(rc, 2)
        self.assertEqual(attempted, ["codex", "claude"])
        rs = roadmap.load_run_statuses(self.rm).get("RF-01") or {}
        self.assertEqual(rs.get("state"), "failed")
        self.assertEqual(rs.get("stage"), "tester")
        self.assertIn("failed on all agents", rs.get("message", ""))

    def test_config_and_cli_auto_failover_flag(self) -> None:
        self.assertFalse(roadmap.load_config(self.rm).get("auto_failover"))
        parser = roadmap.build_parser()
        args = roadmap.parse_cli_args(parser, ["agents", "--auto-failover", "on", str(self.rm)])
        self.assertEqual(args.auto_failover, "on")
        roadmap.save_config(self.rm, {"auto_failover": True})
        self.assertTrue(roadmap.load_config(self.rm).get("auto_failover"))
        _, meta, _ = roadmap.build_board_state(roadmap.parse_roadmap(self.rm), "Demo", self.rm)
        self.assertTrue(meta.get("auto_failover"))


class AuditLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "_state"
        self.orig_state_env = os.environ.get("ROADMAP_STATE_DIR")
        os.environ["ROADMAP_STATE_DIR"] = str(self.state_dir)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        init_git_repo(self.repo)
        self.rm = self.repo / "ROADMAP.md"
        self.rm.write_text("# Roadmap\n\n## Now\n- [ ] **AU-01** Sample ticket\n", encoding="utf-8")
        commit_all(self.repo, "initial")

    def tearDown(self) -> None:
        if self.orig_state_env is None:
            os.environ.pop("ROADMAP_STATE_DIR", None)
        else:
            os.environ["ROADMAP_STATE_DIR"] = self.orig_state_env
        self.tmp.cleanup()

    def test_build_audit_prompt_modes(self) -> None:
        ro = roadmap.build_audit_prompt(self.repo, scope=["bugs"], depth="quick", mode="readonly")
        self.assertIn("READ-ONLY codebase audit", ro)
        self.assertIn("Mode: readonly", ro)

        bl = roadmap.build_audit_prompt(
            self.repo,
            scope=["bugs"],
            depth="deep",
            mode="bug-loop",
            pass_num=2,
            max_passes=10,
            audit_branch="audit/run-2026-12-11",
        )
        self.assertIn("Mode: bug-loop", bl)
        self.assertIn("pass 2 of 10", bl)
        self.assertIn("audit/run-2026-12-11", bl)
        self.assertIn("NEVER run `git push`", bl)

    def test_run_audit_cli_parses_mode_and_max_passes(self) -> None:
        parser = roadmap.build_parser()
        args = roadmap.parse_cli_args(
            parser,
            ["_run-audit", "--mode", "bug-loop", "--max-passes", "7", str(self.rm)],
        )
        self.assertEqual(args.mode, "bug-loop")
        self.assertEqual(args.max_passes, 7)

    def test_bug_loop_converges_clean_and_creates_audit_branch(self) -> None:
        import roadmap_pkg.audit as audit_mod

        calls = []

        def fake_cmd(cli: str, prompt: str, model: str | None = None):
            pass_idx = len(calls) + 1
            calls.append(pass_idx)
            audits_dir = self.repo / "docs" / "audits"
            audits_dir.mkdir(parents=True, exist_ok=True)
            if pass_idx == 1:
                content = (
                    "# Codebase Audit\n\n"
                    "## Bugs\n\n"
                    "- [x] **[1] [P1] Bug** — Fix null check in parser\n"
                    "  Missing null check.\n"
                    "  Crashes on empty input.\n"
                    "  📍 `app.py:10`\n"
                    "  ↳ Fixed: `abc1234` — added guard\n"
                )
            else:
                content = (
                    "# Codebase Audit\n\n"
                    "## Bugs\n\n"
                    "No surviving bugs found.\n"
                )
            script = (
                "import pathlib, sys; "
                "p = pathlib.Path(sys.argv[1]); "
                "p.write_text(sys.argv[2], encoding='utf-8'); "
                "print('Phase 3 complete')"
            )
            out_md = audits_dir / f"audit-2026-12-11-pass-{pass_idx}.md"
            return cli, [sys.executable, "-c", script, str(out_md), content]

        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            rc = audit_mod.run_audit_task(
                self.rm,
                cli="claude",
                scope=["bugs", "refactor"],
                depth="quick",
                mode="bug-loop",
                max_passes=5,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [1, 2])
        # Isolated worktree keeps repo_root on its original branch while creating audit/run-*
        branches = subprocess.check_output(
            ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads/audit/run-*"],
            cwd=self.repo,
            text=True,
        ).splitlines()
        self.assertTrue(any(b.startswith("audit/run-") for b in branches), f"Expected audit/run-* branch, got {branches}")
        log_txt = (roadmap.runs_dir_for(self.rm) / "AUDIT.log").read_text(encoding="utf-8")
        self.assertIn("Converged clean", log_txt)
        items_after = roadmap.parse_roadmap(self.rm)
        synced = [it for it in items_after if "Fix null check in parser" in it.title]
        self.assertEqual(len(synced), 1)
        self.assertEqual(synced[0].status, "done")
        comp_sum, _, _ = roadmap._extract_completed_block(synced[0].details)
        self.assertIn("added guard", comp_sum)
        self.assertEqual(roadmap._extract_completed_sha(comp_sum), "abc1234")
        # Running sync again with the same finding is idempotent (no duplicate tickets)
        rm_text_before = self.rm.read_text(encoding="utf-8")
        dup_res = audit_mod.sync_audit_loop_findings_to_roadmap(
            self.rm,
            [{"num": 1, "sev": "P1", "category": "Bug", "title": "Fix null check in parser", "done": True}],
        )
        self.assertEqual(dup_res["fixed"], [])
        self.assertEqual(self.rm.read_text(encoding="utf-8"), rm_text_before)

    def test_bug_loop_stops_on_stagnation(self) -> None:
        import roadmap_pkg.audit as audit_mod

        calls = []

        def fake_cmd(cli: str, prompt: str, model: str | None = None):
            pass_idx = len(calls) + 1
            calls.append(pass_idx)
            audits_dir = self.repo / "docs" / "audits"
            audits_dir.mkdir(parents=True, exist_ok=True)
            content = (
                "# Codebase Audit\n\n"
                "## Bugs\n\n"
                "- [ ] **[1] [P1] Bug** — Unfixable external API bug\n"
                "  External API returns 500.\n"
                "  Upstream outage.\n"
                "  📍 `client.py:42`\n"
            )
            script = (
                "import pathlib, sys; "
                "p = pathlib.Path(sys.argv[1]); "
                "p.write_text(sys.argv[2], encoding='utf-8'); "
                "print('Phase 3 complete')"
            )
            out_md = audits_dir / f"audit-2026-12-11-pass-{pass_idx}.md"
            return cli, [sys.executable, "-c", script, str(out_md), content]

        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_cmd):
            rc = audit_mod.run_audit_task(
                self.rm,
                cli="claude",
                mode="bug-loop",
                max_passes=5,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [1])
        log_txt = (roadmap.runs_dir_for(self.rm) / "AUDIT.log").read_text(encoding="utf-8")
        self.assertIn("Stopped on stagnation", log_txt)
        items_after = roadmap.parse_roadmap(self.rm)
        surviving = [it for it in items_after if "Unfixable external API bug" in it.title]
        self.assertEqual(len(surviving), 1)
        self.assertEqual(surviving[0].status, "todo")

    def test_merge_and_push_audit_branch_integrates_and_cleans_up(self) -> None:
        import roadmap_pkg.audit as audit_mod

        # Create a bare origin remote and push default branch
        bare = self.root / "origin.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=self.repo, check=True)
        def_br = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo, text=True).strip()
        subprocess.run(["git", "push", "-q", "-u", "origin", def_br], cwd=self.repo, check=True)

        # Create audit/run-2026-12-11 with 1 fix commit
        subprocess.run(["git", "checkout", "-q", "-b", "audit/run-2026-12-11"], cwd=self.repo, check=True)
        (self.repo / "fix.txt").write_text("fixed bug\n", encoding="utf-8")
        commit_all(self.repo, "fix(audit): resolve bug")

        st = audit_mod.get_audit_branch_status(self.rm)
        self.assertTrue(st["exists"])
        self.assertEqual(st["branch"], "audit/run-2026-12-11")
        self.assertEqual(st["ahead"], 1)
        self.assertTrue(st["has_origin"])

        res = audit_mod.merge_and_push_audit_branch(self.rm, push=True)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["merged"])
        self.assertTrue(res["pushed"])

        # Back on default branch, fix.txt is present, audit branch deleted, origin updated
        cur_br = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo, text=True).strip()
        self.assertEqual(cur_br, def_br)
        self.assertTrue((self.repo / "fix.txt").exists())
        self.assertFalse(audit_mod.get_audit_branch_status(self.rm)["exists"])
        # The lock held during the merge must never be committed: Windows cannot switch branches over it.
        tracked = subprocess.check_output(["git", "log", "--all", "--name-only", "--format="], cwd=self.repo, text=True)
        self.assertNotIn("merge.lock", tracked)
        remote_head = subprocess.check_output(["git", "rev-parse", f"refs/heads/{def_br}"], cwd=bare, text=True).strip()
        local_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        self.assertEqual(remote_head, local_head)


class ArchivedTicketTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "_state"
        self.orig_state_env = os.environ.get("ROADMAP_STATE_DIR")
        os.environ["ROADMAP_STATE_DIR"] = str(self.state_dir)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        init_git_repo(self.repo)
        self.rm = self.repo / "ROADMAP.md"
        self.rm.write_text(
            "# Roadmap\n\n## Now\n"
            "- [ ] `AR-01` Stale-port cleanup in start script\n"
            "  - **Story:** As a developer, I want stale-port cleanup so startup never fails.\n"
            "- [ ] `AR-02` Stale-port cleanup in start script duplicate\n",
            encoding="utf-8",
        )
        commit_all(self.repo, "initial")

    def tearDown(self) -> None:
        if self.orig_state_env is None:
            os.environ.pop("ROADMAP_STATE_DIR", None)
        else:
            os.environ["ROADMAP_STATE_DIR"] = self.orig_state_env
        self.tmp.cleanup()

    def test_archive_preserves_history_and_check_stale_matches_it(self) -> None:
        ok = roadmap.set_item_status(self.rm, "AR-01", "archived", None)
        self.assertTrue(ok)
        raw = self.rm.read_text(encoding="utf-8")
        self.assertIn("- [-] `AR-01` Stale-port cleanup in start script", raw)
        self.assertIn("As a developer, I want stale-port cleanup", raw)

        items = roadmap.parse_roadmap(self.rm)
        by_id = {it.id: it for it in items}
        self.assertEqual(by_id["AR-01"].status, "archived")
        self.assertEqual(by_id["AR-02"].status, "todo")

        # Check Stale skips archived AR-01 as an open item, and flags AR-02 against AR-01's history
        report = roadmap.check_stale_tickets(self.rm)
        self.assertEqual(report["open_count"], 1)
        stale_ids = [s["id"] for s in report["stale"]]
        self.assertIn("AR-02", stale_ids)
        ar02 = next(s for s in report["stale"] if s["id"] == "AR-02")
        self.assertTrue(any(sig["kind"] == "history_match" and "AR-01" in sig["summary"] for sig in ar02["signals"]))

    def test_apply_ticket_enrichments_auto_commits_only_roadmap(self) -> None:
        import roadmap_pkg.audit as audit_mod

        # Create an unrelated dirty file that must NOT be swept into the enrichment commit
        unrelated = self.repo / "wip.txt"
        unrelated.write_text("unrelated work\n", encoding="utf-8")
        subprocess.run(["git", "add", "wip.txt"], cwd=self.repo, check=True)

        res = audit_mod.apply_ticket_enrichments(
            self.rm,
            [{
                "id": "AR-02",
                "title": "Clean up stale ports",
                "story": "As a developer, I want stale ports cleaned up so startup succeeds.",
                "technical_context": "Port cleanup only matched dev mode.",
                "files": ["start.sh:10"],
                "verify": "bash -n start.sh",
            }],
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["applied"], ["AR-02"])
        self.assertTrue(res["committed"])
        last_files = subprocess.check_output(
            ["git", "show", "--name-only", "--format=", "HEAD"], cwd=self.repo, text=True
        ).splitlines()
        self.assertEqual([f for f in last_files if f.strip()], ["ROADMAP.md"])
        # Unrelated staged file remains staged and uncommitted
        st = subprocess.check_output(["git", "status", "--porcelain"], cwd=self.repo, text=True)
        self.assertIn("A  wip.txt", st)

    def test_builder_prompt_includes_scoping_followup_ticket_rule(self) -> None:
        import roadmap_pkg.runner as runner_mod

        items = roadmap.parse_roadmap(self.rm)
        prompts = runner_mod._stage_prompts(
            items[0],
            self.rm,
            self.repo / "plan.md",
            True,
            True,
        )
        self.assertIn("SCOPING / DESIGN / ADR-ONLY TICKET RULE", prompts["builder"])
        self.assertIn("- [p]", prompts["builder"])

    def test_auto_start_chain_promotes_only_linked_next_ticket(self) -> None:
        import roadmap_pkg.runner as runner_mod

        self.rm.write_text(
            "# Roadmap\n\n## Now\n"
            "- [~] `PB-01` Stage 1\n"
            "- [ ] `ST-01` Unrelated standalone ticket\n"
            "- [ ] `PB-02` Stage 2 [depends: PB-01]\n"
            "- [ ] `PB-03` Stage 3 [depends: PB-02]\n",
            encoding="utf-8",
        )
        roadmap.save_config(self.rm, {"auto_start": False, "auto_start_chain": True})
        scheduled: list[tuple[str, str, int]] = []
        spawned: list[str] = []

        def fake_schedule(rm_path, from_id, next_id, delay_s):
            scheduled.append((from_id, next_id, delay_s))

        def fake_spawn(rm_path, item, **_kwargs):
            self.assertIsInstance(item, roadmap.RoadmapItem)
            spawned.append(item.id)
            return {"id": item.id, "pid": 99999}

        # Finishing PB-01 schedules a 10s countdown for PB-02 (does not start immediately)
        with mock.patch.object(runner_mod, "_spawn_chain_delay_worker", side_effect=fake_schedule), \
             mock.patch.object(roadmap, "spawn_agent_for_ticket", side_effect=fake_spawn):
            finished, nxt = runner_mod.finish_active(self.rm, "Done stage 1", None, item_id="PB-01")
        self.assertIsNotNone(finished)
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt.id, "PB-02")
        self.assertEqual(scheduled, [("PB-01", "PB-02", 10)])
        self.assertEqual(spawned, [])
        pc = runner_mod.load_pending_chain(self.rm)
        self.assertIsNotNone(pc)
        self.assertEqual(pc["next_id"], "PB-02")
        self.assertEqual(pc["delay_seconds"], 10)
        # During the 10s grace window, PB-02 is still todo and can be cancelled
        self.assertEqual({it.id: it.status for it in roadmap.parse_roadmap(self.rm)}["PB-02"], "todo")

        # Before start_at, check_due_pending_chain does not fire
        with mock.patch.object(roadmap, "spawn_agent_for_ticket", side_effect=fake_spawn):
            due_early, _ = runner_mod.check_due_pending_chain(self.rm)
        self.assertIsNone(due_early)
        self.assertEqual(spawned, [])

        # Simulate countdown reaching 0 (start_at in the past) -> server watchdog fires PB-02
        p_file = runner_mod.pending_chain_path_for(self.rm)
        pdata = json.loads(p_file.read_text(encoding="utf-8"))
        pdata["start_at"] = time.time() - 1.0
        p_file.write_text(json.dumps(pdata), encoding="utf-8")
        with mock.patch.object(roadmap, "spawn_agent_for_ticket", side_effect=fake_spawn):
            nxt2, _ = runner_mod.check_due_pending_chain(self.rm)
        self.assertIsNotNone(nxt2)
        self.assertEqual(nxt2.id, "PB-02")
        self.assertEqual(spawned, ["PB-02"])
        self.assertIsNone(runner_mod.load_pending_chain(self.rm))
        by_id = {it.id: it for it in roadmap.parse_roadmap(self.rm)}
        self.assertEqual(by_id["PB-01"].status, "done")
        self.assertEqual(by_id["PB-02"].status, "in_progress")
        self.assertEqual(by_id["ST-01"].status, "todo")
        self.assertEqual(by_id["PB-03"].status, "todo")

    def test_start_next_in_chain_calls_real_spawn_without_type_error(self) -> None:
        import roadmap_pkg.runner as runner_mod

        self.rm.write_text(
            "# Roadmap\n\n## Now\n"
            "- [x] `RM-39` Xero integration\n"
            "- [ ] `RM-40` QuickBooks integration [depends: RM-39]\n",
            encoding="utf-8",
        )
        roadmap.save_config(self.rm, {"auto_start": False, "auto_start_chain": True, "roles": {"planner": "claude", "builder": "codex", "tester": "agy"}})

        class _FakeProc:
            pid = 42424

            def poll(self):
                return None

            def wait(self):
                return 0

        with mock.patch.object(roadmap, "detect_installed_clis", return_value=["claude", "codex", "agy"]), \
             mock.patch.object(runner_mod, "detect_installed_clis", return_value=["claude", "codex", "agy"]), \
             mock.patch.object(runner_mod.subprocess, "Popen", return_value=_FakeProc()) as popen_mock:
            nxt, info = runner_mod.start_next_in_chain(self.rm, "RM-39", delay_seconds=0)
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt.id, "RM-40")
        self.assertIsNotNone(info)
        self.assertEqual(info["id"], "RM-40")
        self.assertEqual(info["pid"], 42424)
        self.assertTrue(popen_mock.called)

    def test_start_next_in_chain_auto_enriches_bare_ticket_and_rolls_back_on_spawn_failure(self) -> None:
        import roadmap_pkg.audit as audit_mod
        import roadmap_pkg.runner as runner_mod

        self.rm.write_text(
            "# Roadmap\n\n## Now\n"
            "- [x] `CH-01` Done foundation\n"
            "- [ ] `CH-02` Bare title only chained ticket [depends: CH-01]\n",
            encoding="utf-8",
        )
        commit_all(self.repo, "add ch-02")
        roadmap.save_config(self.rm, {"auto_start": False, "auto_start_chain": True})
        spawned_items: list[roadmap.RoadmapItem] = []

        def fake_enrich_cmd(cli: str, prompt: str, model: str | None = None):
            payload = json.dumps({
                "enriched": [{
                    "id": "CH-02",
                    "status_check": "needed",
                    "stale_reason": "",
                    "stale_sha": "",
                    "title": "Bare title only chained ticket",
                    "story": "As a developer, I want CH-02 enriched so agents have full context.",
                    "technical_context": "Adds implementation on top of CH-01.",
                    "files": ["ROADMAP.md"],
                    "verify": "python3 -m unittest",
                    "guardrails": "Keep CH-01 working.",
                }]
            })
            return cli, [sys.executable, "-c", "import sys; print(sys.argv[1])", payload]

        def fake_spawn(rm_path, item, **_kwargs):
            spawned_items.append(item)
            return {"id": item.id, "pid": 51515}

        with mock.patch.object(roadmap, "command_for_cli", side_effect=fake_enrich_cmd), \
             mock.patch.object(audit_mod, "detect_installed_clis", return_value=["claude"]), \
             mock.patch.object(roadmap, "spawn_agent_for_ticket", side_effect=fake_spawn):
            nxt, info = runner_mod.start_next_in_chain(self.rm, "CH-01", delay_seconds=0)
        self.assertIsNotNone(nxt)
        self.assertIsNotNone(info)
        self.assertEqual(len(spawned_items), 1)
        self.assertIn("Enriched", spawned_items[0].tags)
        raw = self.rm.read_text(encoding="utf-8")
        self.assertIn("As a developer, I want CH-02 enriched", raw)

        # Now verify rollback from in_progress back to todo if spawning raises or returns None
        self.rm.write_text(
            "# Roadmap\n\n## Now\n"
            "- [x] `CH-01` Done foundation\n"
            "- [ ] `CH-03` Detailed ticket [depends: CH-01]\n"
            "  - **Story:** As a dev, I want X so I can Y.\n",
            encoding="utf-8",
        )
        with mock.patch.object(roadmap, "spawn_agent_for_ticket", side_effect=RuntimeError("boom")):
            nxt_fail, info_fail = runner_mod.start_next_in_chain(self.rm, "CH-01", delay_seconds=0)
        self.assertIsNone(nxt_fail)
        self.assertIsNone(info_fail)
        self.assertEqual({it.id: it.status for it in roadmap.parse_roadmap(self.rm)}["CH-03"], "todo")

    def test_check_stale_ignores_external_absolute_paths_and_resolves_repo_abs_paths(self) -> None:
        (self.repo / "start.sh").write_text("#!/bin/bash\n", encoding="utf-8")
        repo_abs = (self.repo / "start.sh").resolve().as_posix()
        self.rm.write_text(
            "# Roadmap\n\n## Now\n"
            "- [ ] `AB-01` Fix startup script\n"
            f"  - **Blocked:** Local edits in {repo_abs} and /tmp/external/notes.md\n",
            encoding="utf-8",
        )
        report = roadmap.check_stale_tickets(self.rm)
        self.assertEqual(report["stale"], [])

    def test_stream_process_output_emits_heartbeat_step_and_timeout_warnings(self) -> None:
        import io
        import roadmap_pkg.runner as runner_mod

        script = (
            "import sys, time; "
            "print('exec npx vitest run tests/unit/sample.test.ts', flush=True); "
            "time.sleep(3.6); "
            "print('succeeded in 950ms', flush=True)"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        buf = io.BytesIO()
        captured: list[str] = []
        rc = runner_mod._stream_process_output(
            proc,
            "codex",
            buf,
            stage_label="Builder: codex",
            stage_timeout=4,  # the warning comes at 3.2s, so a busy machine has 0.4s to spare either way
            heartbeat_sec=0.35,
            captured_lines=captured,
        )
        self.assertEqual(rc, 0)
        text = buf.getvalue().decode("utf-8")
        self.assertIn("⏳ Running step: npx vitest run tests/unit/sample.test.ts", text)
        self.assertIn("⏳ Still working (Builder: codex ·", text)
        self.assertIn("⚠️ Stage timeout warning: 80% elapsed", text)
        # Duration banner should NOT duplicate agent output inside captured_lines tail
        self.assertNotIn("⏳ Still working", "\n".join(captured))

    def test_add_roadmap_ticket_cli_and_prefix(self) -> None:
        self.rm.write_text("# Roadmap\n\n## Core\n- [ ] `AB-001` Initial ticket\n", encoding="utf-8")
        res = roadmap.add_roadmap_ticket(
            self.rm,
            "Add retry backoff",
            epic="Core",
            depends=["AB-001"],
            tags=["P1", "backend"],
            parked=True,
            notes="Keep exponential jitter",
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["id"], "AB-002")
        self.assertEqual(res["status"], "parked")
        items = roadmap.parse_roadmap(self.rm)
        added = [it for it in items if it.id == "AB-002"]
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0].status, "parked")
        self.assertIn("AB-001", added[0].depends_on)
        self.assertIn("P1", added[0].tags)

    def test_analytics_cycle_time_and_stage_durations(self) -> None:
        from roadmap_pkg.analytics import compute_analytics

        self.rm.write_text("# Roadmap\n\n## Core\n- [x] `AB-001` Shipped item\n", encoding="utf-8")
        roadmap.record_run_status(self.rm, "AB-001", "running", stage="planner", duration_sec=12.5)
        roadmap.record_run_status(self.rm, "AB-001", "running", stage="builder", duration_sec=45.0)
        roadmap.record_run_status(self.rm, "AB-001", "completed", stage="tester", exit_code=0, duration_sec=10.0)
        statuses = roadmap.load_run_statuses(self.rm)
        st = statuses["AB-001"]
        self.assertIn("started_at", st)
        self.assertIn("completed_at", st)
        self.assertEqual(st["stage_durations"]["planner"], 12.5)
        self.assertEqual(st["stage_durations"]["builder"], 45.0)
        data = compute_analytics(self.rm, roadmap.parse_roadmap(self.rm), statuses, {"planner": "claude", "builder": "codex", "tester": "claude"})
        self.assertEqual(data["cycle_time"]["samples"], 1)
        self.assertIsNotNone(data["cycle_time"]["median_sec"])
        self.assertTrue(any(k["lbl"] == "Median Cycle Time" for k in data["kpis"]))

    def test_parallel_scheduler_prefers_non_overlapping_files(self) -> None:
        self.rm.write_text(
            "# Roadmap\n\n## Core\n"
            "- [~] `AB-001` Refactor auth\n"
            "  - **Files:** `src/auth.py`\n"
            "- [ ] `AB-002` Add auth rate limit\n"
            "  - **Files:** `src/auth.py`\n"
            "- [ ] `AB-003` Add billing invoice export\n"
            "  - **Files:** `src/billing.py`\n",
            encoding="utf-8",
        )
        roadmap.save_config(self.rm, {"max_parallel": 2, "worktrees": True})
        # Mark AB-001 as actively running so start_next_ready picks a second ticket
        roadmap.record_run_status(self.rm, "AB-001", "awaiting_approval", stage="planner")
        started, _ = roadmap.start_next_ready(self.rm, spawn=False)
        self.assertIsNotNone(started)
        self.assertEqual(started.id, "AB-003")

    def test_commits_workspace_includes_audit_run_branches(self) -> None:
        from roadmap_pkg.commits import list_run_commits, summarize_run_commits

        def_br = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo, text=True).strip()
        subprocess.run(["git", "checkout", "-q", "-b", "audit/run-2026-12-13"], cwd=self.repo, check=True)
        (self.repo / "audit_fix.txt").write_text("fixed\n", encoding="utf-8")
        commit_all(self.repo, "fix(audit): patch issue")
        subprocess.run(["git", "checkout", "-q", def_br], cwd=self.repo, check=True)

        items = roadmap.parse_roadmap(self.rm)
        summary = summarize_run_commits(self.repo, items)
        self.assertEqual(summary["unmerged_runs"], 1)
        self.assertIn("AUDIT-RUN-2026-12-13", summary["by_id"])

        data = list_run_commits(self.rm, items, [], roadmap._extract_completed_sha)
        audit_runs = [r for r in data["runs"] if r["branch"] == "audit/run-2026-12-13"]
        self.assertEqual(len(audit_runs), 1)
        self.assertTrue(audit_runs[0]["unmerged"])
        self.assertEqual(audit_runs[0]["commit_count"], 1)

    def test_split_file_loc_list_handles_root_files_and_line_anchors(self) -> None:
        from roadmap_pkg.parser import _split_file_loc_list

        raw = (
            "`Cargo.toml`, `crates/verinull-crypto/Cargo.toml`, "
            "`crates/verinull-crypto/tests/hpke_capsule_props.rs`, "
            "`TECHNICAL_IMPLEMENTATION_PLAN.md:144`, `TECHNICAL_IMPLEMENTATION_PLAN.md:226`, `ROADMAP.md:10`"
        )
        self.assertEqual(
            _split_file_loc_list(raw),
            [
                "Cargo.toml",
                "crates/verinull-crypto/Cargo.toml",
                "crates/verinull-crypto/tests/hpke_capsule_props.rs",
                "TECHNICAL_IMPLEMENTATION_PLAN.md:144",
                "TECHNICAL_IMPLEMENTATION_PLAN.md:226",
                "ROADMAP.md:10",
            ],
        )
        # Multi-line anchor on a single file must NOT split at `,213`
        self.assertEqual(
            _split_file_loc_list("src/server.ts:49,213, Cargo.toml, .gitignore, Dockerfile"),
            ["src/server.ts:49,213", "Cargo.toml", ".gitignore", "Dockerfile"],
        )


if __name__ == "__main__":
    unittest.main()
