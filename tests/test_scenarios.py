"""End-to-end and property-based tests of the skill, exercised exactly the way an agent uses it:
by running scripts/roadmap.py as a subprocess against real git repositories.

* User journeys: greenfield checklist, brownfield story headings, blocked/unblock,
  finish with deliverables, auto-start chaining, agents config persistence.
* Format preservation: commands only ever touch the lines they own.
* Property tests: hundreds of seeded random dependency graphs must always sort
  into a valid development order, keep every ticket, and report waits correctly.
* Full pipeline: Planner -> Builder -> Tester with a deterministic fake agent, in an
  isolated git worktree, merged back to main on `finish`.
"""

from __future__ import annotations

import importlib.util
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from _support import FIXTURES, SCRIPT_PATH, RoadmapCli, git

_spec = importlib.util.spec_from_file_location("roadmap_scenarios_mod", SCRIPT_PATH)
assert _spec and _spec.loader
roadmap = importlib.util.module_from_spec(_spec)
sys.modules["roadmap_scenarios_mod"] = roadmap
_spec.loader.exec_module(roadmap)

GREENFIELD = """# Acme Roadmap

## Now
### [Epic] Foundations
- [ ] AA-03 Billing webhooks [depends: AA-02]
- [ ] AA-02 Auth [depends: AA-01]
- [ ] AA-01 Database schema
- [x] AA-00 Repository bootstrap

## Next
### [Epic] Product
- [ ] AA-04 Dashboard [depends: AA-02] [UI: HTML Mockup First]
- [ ] AA-05 Export reports [depends: AA-03, AA-04]
"""

BROWNFIELD = """# Platform Roadmap

## Epic 1 — Core
### STORY-101 — Add parser
- Status: `done`
- Depends: none
Implement the parser.

### STORY-102 — Add renderer
- Status: `todo`
- Depends: STORY-101
Render the parsed tree.

## Epic 2 — Delivery
### STORY-201 — Publish package
- Status: `todo`
- Depends: STORY-102
Ship it.
"""


def order_of(stdout: str) -> list[str]:
    return re.findall(r"#\d+\s+([A-Z]+-\d+)", stdout)


def py_cmd_for_env(*parts: str) -> str:
    """Build a ROADMAP_AGENT_CMD string (shlex-split by the runner) that is safe on Windows too."""
    return " ".join(f'"{p.replace(os.sep, "/")}"' for p in parts)


class CliJourneyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cli = RoadmapCli()

    def tearDown(self) -> None:
        self.cli.close()

    def test_missing_roadmap_fails_cleanly(self) -> None:
        res = self.cli.run("status", "ROADMAP.md")
        self.assertEqual(res.returncode, 1)
        self.assertIn("ROADMAP.md not found", res.stderr)

    def test_greenfield_full_lifecycle(self) -> None:
        c = self.cli
        c.write(GREENFIELD)
        out = c.run("status", "ROADMAP.md", check=True).stdout
        order = order_of(out)
        self.assertEqual(set(order), {"AA-00", "AA-01", "AA-02", "AA-03", "AA-04", "AA-05"})
        self.assertLess(order.index("AA-01"), order.index("AA-02"))
        self.assertLess(order.index("AA-02"), order.index("AA-03"))
        self.assertLess(order.index("AA-03"), order.index("AA-05"))
        self.assertLess(order.index("AA-04"), order.index("AA-05"))
        self.assertIn("1/6", out)

        # `next` promotes the first ready ticket in dev order.
        c.run("next", "ROADMAP.md", check=True)
        self.assertIn("- [~] AA-01 Database schema", c.roadmap.read_text(encoding="utf-8"))

        # Blocking requires both --reason and --resolve.
        bad = c.run("set", "AA-01", "blocked", "ROADMAP.md")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("--reason", bad.stdout + bad.stderr)
        c.run("set", "AA-01", "blocked", "--reason", "Need DB vendor", "--resolve", "Pick Postgres or MySQL",
              "ROADMAP.md", check=True)
        text = c.roadmap.read_text(encoding="utf-8")
        self.assertIn("Need DB vendor", text)
        self.assertIn("Pick Postgres or MySQL", text)
        c.run("set", "AA-01", "in_progress", "ROADMAP.md", check=True)

        # Finish records the HEAD SHA and the deliverables.
        sha = git(c.repo, "rev-parse", "--short", "HEAD").strip()
        c.run("finish", "--summary", "Schema created", "--detail", "users table", "--detail", "migrations pass",
              "ROADMAP.md", check=True)
        text = c.roadmap.read_text(encoding="utf-8")
        self.assertRegex(text, rf"- \[x\] AA-01 Database schema \(\d{{4}}-\d{{2}}-\d{{2}}, {sha}\)")
        self.assertIn("**Completed:** Schema created", text)
        self.assertIn("migrations pass", text)

        # Next ready ticket is now AA-02 (AA-03/AA-04 still wait on it).
        c.run("next", "ROADMAP.md", check=True)
        self.assertIn("- [~] AA-02 Auth", c.roadmap.read_text(encoding="utf-8"))

    def test_finish_without_active_ticket_fails(self) -> None:
        self.cli.write(GREENFIELD)
        res = self.cli.run("finish", "--summary", "nothing", "ROADMAP.md")
        self.assertNotEqual(res.returncode, 0)

    def test_unknown_ticket_is_rejected(self) -> None:
        self.cli.write(GREENFIELD)
        res = self.cli.run("set", "NOPE-1", "done", "ROADMAP.md")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.cli.roadmap.read_text(encoding="utf-8"), GREENFIELD)

    def test_auto_start_chains_next_ticket_on_finish(self) -> None:
        c = self.cli
        c.write(GREENFIELD)
        c.run("agents", "--planner", "none", "--tester", "none", "--worktrees", "off", "ROADMAP.md", check=True)
        c.run("auto-start", "on", "ROADMAP.md", check=True)
        c.run("set", "AA-01", "in_progress", "ROADMAP.md", check=True)
        c.run("finish", "--id", "AA-01", "--summary", "done", "ROADMAP.md", check=True)
        text = c.roadmap.read_text(encoding="utf-8")
        self.assertIn("- [x] AA-01", text)
        self.assertIn("- [~] AA-02", text, "Auto-Start should promote the next ready ticket")

    def _config(self) -> dict:
        """Read the per-user config the CLI subprocess wrote (it lives under ROADMAP_STATE_DIR)."""
        old = os.environ.get("ROADMAP_STATE_DIR")
        os.environ["ROADMAP_STATE_DIR"] = self.cli.env["ROADMAP_STATE_DIR"]
        try:
            return roadmap.load_config(self.cli.roadmap)
        finally:
            if old is None:
                os.environ.pop("ROADMAP_STATE_DIR", None)
            else:
                os.environ["ROADMAP_STATE_DIR"] = old

    def test_agents_configuration_persists_and_validates(self) -> None:
        c = self.cli
        c.write(GREENFIELD)
        c.run("agents", "--worktrees", "on", "--max-parallel", "3", "--plan-approval", "on",
              "--mockup-first", "off", "--auto-push", "off", "--timeout", "600", "ROADMAP.md", check=True)
        cfg = self._config()
        self.assertTrue(cfg["worktrees"])
        self.assertEqual(cfg["max_parallel"], 3)
        self.assertTrue(cfg["plan_approval"])
        self.assertFalse(cfg["mockup_first"])
        self.assertEqual(cfg["stage_timeout_sec"], 600)
        # Out-of-range parallelism is clamped to the supported 1..4 range.
        c.run("agents", "--max-parallel", "99", "ROADMAP.md", check=True)
        self.assertEqual(self._config()["max_parallel"], roadmap.MAX_PARALLEL_LIMIT)
        bad = c.run("agents", "--worktrees", "maybe", "ROADMAP.md")
        self.assertEqual(bad.returncode, 2)

    def test_board_html_embeds_state_and_is_gitignored(self) -> None:
        c = self.cli
        c.write(GREENFIELD)
        c.run("board", "ROADMAP.md", check=True)
        board = (c.repo / ".roadmap" / "board.html").read_text(encoding="utf-8")
        for tid in ("AA-01", "AA-05"):
            self.assertIn(tid, board)
        self.assertNotIn("__ITEMS_JSON__", board)
        self.assertNotIn("__META_JSON__", board)
        self.assertEqual(git(c.repo, "status", "--porcelain", "--", ".roadmap").strip(), "",
                         ".roadmap/ must never show up as untracked changes")

    def test_brownfield_story_format_is_preserved(self) -> None:
        c = self.cli
        c.write(BROWNFIELD)
        out = c.run("status", "ROADMAP.md", check=True).stdout
        self.assertEqual(order_of(out)[:3], ["STORY-101", "STORY-102", "STORY-201"])
        c.run("set", "STORY-102", "in_progress", "ROADMAP.md", check=True)
        after = c.roadmap.read_text(encoding="utf-8")
        before_lines, after_lines = BROWNFIELD.splitlines(), after.splitlines()
        changed = [(b, a) for b, a in zip(before_lines, after_lines) if b != a]
        self.assertEqual(len(changed), 1, f"only the ticket's own heading/status line may change, got {changed}")
        self.assertIn("STORY-102", changed[0][0] + changed[0][1])
        self.assertEqual(len(before_lines), len(after_lines))

    def test_status_round_trip_is_byte_stable(self) -> None:
        c = self.cli
        c.write(GREENFIELD)
        c.run("set", "AA-04", "in_progress", "ROADMAP.md", check=True)
        c.run("set", "AA-04", "todo", "ROADMAP.md", check=True)
        self.assertEqual(c.roadmap.read_text(encoding="utf-8"), GREENFIELD)

    def test_unicode_titles_survive(self) -> None:
        c = self.cli
        c.write("# R\n\n## Now\n- [ ] UX-01 Café menu — naïve façade 🚀\n- [ ] UX-02 日本語サポート [depends: UX-01]\n")
        out = c.run("status", "ROADMAP.md", check=True).stdout
        self.assertIn("Café menu", out)
        c.run("next", "ROADMAP.md", check=True)
        self.assertIn("- [~] UX-01 Café menu — naïve façade 🚀", c.roadmap.read_text(encoding="utf-8"))

    def test_resequence_runs_on_open_tickets(self) -> None:
        c = self.cli
        c.write(GREENFIELD)
        res = c.run("resequence", "ROADMAP.md")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        order = order_of(c.run("status", "ROADMAP.md", check=True).stdout)
        self.assertLess(order.index("AA-01"), order.index("AA-05"))

    def test_check_stale_cli_and_startup_setting(self) -> None:
        c = self.cli
        c.write(GREENFIELD)
        (c.repo / "shipped.txt").write_text("ok\n", encoding="utf-8")
        git(c.repo, "add", "shipped.txt")
        git(c.repo, "commit", "-m", "feat: finish AA-01 setup")

        res = c.run("check-stale", "--json", "ROADMAP.md", check=True)
        report = json.loads(res.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["stale_count"], 1)
        self.assertEqual(report["stale"][0]["id"], "AA-01")

        ag = c.run("agents", "--check-stale-on-startup", "on", "ROADMAP.md", check=True)
        self.assertIn("check_stale_on_startup=on", ag.stdout)
        ag2 = c.run("agents", "ROADMAP.md", check=True)
        self.assertIn("check_stale_on_startup=on", ag2.stdout)


class WindowsPortabilityTests(unittest.TestCase):
    """Windows-specific behaviour, checked on every OS."""

    def test_agent_cmd_keeps_windows_backslashes(self) -> None:
        from roadmap_pkg.cli_models import split_command_line
        cmd = r'"C:\Program Files\Python315\python.exe" -c "import time; time.sleep(5)"'
        self.assertEqual(split_command_line(cmd, posix=False),
                         [r"C:\Program Files\Python315\python.exe", "-c", "import time; time.sleep(5)"])
        self.assertEqual(split_command_line(r"C:\Python315\python.exe -c 'print(1)'", posix=False),
                         [r"C:\Python315\python.exe", "-c", "print(1)"])
        self.assertEqual(split_command_line("python3 -c 'print(1)' 'a b'", posix=True),
                         ["python3", "-c", "print(1)", "a b"])

    def test_reap_removes_empty_leftover_worktree_dir(self) -> None:
        """Windows: git unregisters the worktree and deletes its files but the directory survives."""
        from roadmap_pkg import runner
        cli = RoadmapCli()
        try:
            cli.write(GREENFIELD)
            wt = roadmap.ensure_ticket_worktree(cli.repo, "AA-01")[0]
            git(cli.repo, "worktree", "remove", "--force", str(wt))
            (wt / "nested" / "empty").mkdir(parents=True)  # what Windows leaves behind
            roadmap.set_item_status(cli.roadmap, "AA-01", "done", None)
            runner._reap_finished_worktree(cli.roadmap, "AA-01")
            self.assertFalse(wt.exists())
        finally:
            cli.close()

    def test_empty_dir_cleanup_never_deletes_files(self) -> None:
        from roadmap_pkg import runner
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "wt"
            (root / "a" / "b").mkdir(parents=True)
            (root / "a" / "keep.txt").write_text("x", encoding="utf-8")
            self.assertFalse(runner._remove_empty_dirs(root))
            self.assertTrue((root / "a" / "keep.txt").is_file())
            (root / "a" / "keep.txt").unlink()
            self.assertTrue(runner._remove_empty_dirs(root))
            self.assertFalse(root.exists())

    def test_board_server_starts_from_repo_root(self) -> None:
        """The detached server must not inherit the caller's cwd (e.g. a ticket worktree)."""
        from unittest import mock

        from roadmap_pkg import runner
        cli = RoadmapCli()
        try:
            cli.write(GREENFIELD)
            elsewhere = cli.repo / "sub"
            elsewhere.mkdir()
            calls = []
            fake = mock.MagicMock()
            with mock.patch.object(runner.subprocess, "run", side_effect=lambda *a, **k: calls.append(k) or fake), \
                    mock.patch.object(runner.subprocess, "Popen", side_effect=lambda *a, **k: calls.append(k) or fake), \
                    mock.patch.object(runner, "_server_alive", return_value=False), \
                    mock.patch.object(runner.time, "sleep"):
                old = os.getcwd()
                os.chdir(elsewhere)
                try:
                    runner.ensure_server_running(cli.roadmap)
                finally:
                    os.chdir(old)
            self.assertEqual(len(calls), 1)
            self.assertEqual(Path(calls[0]["cwd"]), cli.repo.resolve())
        finally:
            cli.close()

    def test_finished_ticket_worktree_is_reaped(self) -> None:
        """`finish` runs inside the worktree; on Windows its removal is retried after the agent exits."""
        from roadmap_pkg import runner
        cli = RoadmapCli()
        try:
            cli.write(GREENFIELD)
            created = roadmap.ensure_ticket_worktree(cli.repo, "AA-01")
            self.assertIsNotNone(created)
            wt = created[0]
            self.assertTrue(wt.exists())
            # Not done yet: the worktree must be left alone.
            runner._reap_finished_worktree(cli.roadmap, "AA-01")
            self.assertTrue(wt.exists())
            roadmap.set_item_status(cli.roadmap, "AA-01", "done", None)
            runner._reap_finished_worktree(cli.roadmap, "AA-01")
            self.assertFalse(wt.exists())
            self.assertNotIn(roadmap.worktree_branch_for("AA-01"), git(cli.repo, "branch", "--list"))
        finally:
            cli.close()


class AnalyticsTests(unittest.TestCase):
    """compute_analytics feeds /analytics; check its numbers against a known history."""

    def setUp(self) -> None:
        self.cli = RoadmapCli()
        c = self.cli
        c.write(GREENFIELD +
                "\n## Later\n- [ ] AA-08 Fix login crash [Bug] [P1]\n- [ ] AA-09 Rotate secrets [Security] [P2]\n")
        for tid in ("AA-01", "AA-02"):
            (c.repo / f"{tid}.txt").write_text(tid, encoding="utf-8")
            git(c.repo, "add", "-A")
            git(c.repo, "commit", "-q", "-m", f"feat({tid}): work")
            c.run("set", tid, "in_progress", "ROADMAP.md", check=True)
            c.run("finish", "--id", tid, "--summary", f"{tid} shipped", "ROADMAP.md", check=True)
        self._old = os.environ.get("ROADMAP_STATE_DIR")
        os.environ["ROADMAP_STATE_DIR"] = c.env["ROADMAP_STATE_DIR"]

    def tearDown(self) -> None:
        if self._old is None:
            os.environ.pop("ROADMAP_STATE_DIR", None)
        else:
            os.environ["ROADMAP_STATE_DIR"] = self._old
        self.cli.close()

    def test_analytics_payload_matches_roadmap(self) -> None:
        items = roadmap.parse_roadmap(self.cli.roadmap)
        for rk in ("7d", "14d", "30d", "all", "bogus"):
            with self.subTest(range=rk):
                data = roadmap.compute_analytics(self.cli.roadmap, items, {}, {"planner": "none", "builder": "none", "tester": "none"}, range_key=rk)
                self.assertEqual(data["range"], "14d" if rk == "bogus" else rk)
                self.assertEqual(data["total"], 8)
                self.assertEqual(data["done"], 3)  # AA-00 + AA-01 + AA-02
                self.assertEqual(data["open"], 5)
                self.assertEqual(len(data["burndown"]["days"]), len(data["burndown"]["open"]))
                # Day labels are "Dec 1" style; built without the glibc-only %-d, which Windows rejects.
                for label in data["burndown"]["days"]:
                    self.assertRegex(label, r"^[A-Z][a-z]{2} [1-9]\d?$")
                self.assertTrue(data["kpis"])
                self.assertIsInstance(data["hotspots"], list)
                json.dumps(data)  # must be JSON-serialisable for /api/analytics
        data = roadmap.compute_analytics(self.cli.roadmap, items, {}, {}, range_key="all")
        mix = {m.get("key", m.get("label", str(i))): m for i, m in enumerate(data["mix"])}
        self.assertTrue(any(m["open"] >= 1 for m in mix.values()))
        files = {h.get("path") or h.get("file") for h in data["hotspots"]}
        self.assertTrue({"AA-01.txt", "AA-02.txt"} & files or not files, data["hotspots"])
        epics = json.dumps(data["epics"])
        self.assertIn("Foundations", epics)


class DependencyPropertyTests(unittest.TestCase):
    """Seeded random DAGs: the sort must be a valid topological order every time."""

    SEEDS = range(250)

    def _random_roadmap(self, rng: random.Random) -> tuple[str, dict[str, list[str]], dict[str, bool]]:
        n = rng.randint(1, 25)
        ids = [f"PR-{i:02d}" for i in range(1, n + 1)]
        deps: dict[str, list[str]] = {}
        done: dict[str, bool] = {}
        for i, tid in enumerate(ids):
            k = rng.randint(0, min(3, i))
            deps[tid] = sorted(rng.sample(ids[:i], k)) if k else []
            done[tid] = rng.random() < 0.25
        lines = ["# Roadmap", "", "## Now"]
        shuffled = ids[:]
        rng.shuffle(shuffled)  # file order is deliberately not dev order
        for tid in shuffled:
            dep = f" [depends: {', '.join(deps[tid])}]" if deps[tid] else ""
            lines.append(f"- [{'x' if done[tid] else ' '}] {tid} Task {tid}{dep}")
        return "\n".join(lines) + "\n", deps, done

    def test_random_dags_sort_into_valid_dev_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rm = Path(td) / "ROADMAP.md"
            for seed in self.SEEDS:
                rng = random.Random(seed)
                text, deps, done = self._random_roadmap(rng)
                rm.write_text(text, encoding="utf-8")
                with self.subTest(seed=seed):
                    items = roadmap.parse_roadmap(rm)
                    ids = [it.id for it in items]
                    self.assertEqual(sorted(ids), sorted(deps), "every ticket must be parsed exactly once")
                    pos = {tid: i for i, tid in enumerate(ids)}
                    by_id = {it.id: it for it in items}
                    for tid, ds in deps.items():
                        for d in ds:
                            if not done[tid]:
                                self.assertLess(pos[d], pos[tid], f"{d} must precede {tid}")
                        expected_wait = sorted(d for d in ds if not done[d])
                        if not done[tid]:
                            self.assertEqual(sorted(by_id[tid].waiting_on), expected_wait)
                        self.assertEqual(by_id[tid].status, "done" if done[tid] else "todo")

    def test_sort_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rm = Path(td) / "ROADMAP.md"
            for seed in range(40):
                text, _, _ = self._random_roadmap(random.Random(seed))
                rm.write_text(text, encoding="utf-8")
                first = [it.id for it in roadmap.parse_roadmap(rm)]
                for _ in range(3):
                    self.assertEqual([it.id for it in roadmap.parse_roadmap(rm)], first)

    def test_cycles_never_lose_tickets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rm = Path(td) / "ROADMAP.md"
            for seed in range(60):
                rng = random.Random(10_000 + seed)
                n = rng.randint(2, 12)
                ids = [f"CY-{i:02d}" for i in range(n)]
                lines = ["# R", "", "## Now"]
                for i, tid in enumerate(ids):
                    targets = rng.sample(ids, rng.randint(1, min(3, n)))
                    targets = [t for t in targets if t != tid] or [ids[(i + 1) % n]]
                    lines.append(f"- [ ] {tid} Task [depends: {', '.join(targets)}]")
                rm.write_text("\n".join(lines) + "\n", encoding="utf-8")
                with self.subTest(seed=seed):
                    items = roadmap.parse_roadmap(rm)
                    self.assertEqual(sorted(it.id for it in items), sorted(ids))
                    analysis = roadmap.analyze_dependencies(items)
                    self.assertIsInstance(analysis, dict)

    def test_set_status_then_revert_is_identity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rm = Path(td) / "ROADMAP.md"
            for seed in range(30):
                rng = random.Random(20_000 + seed)
                text, deps, done = self._random_roadmap(rng)
                rm.write_text(text, encoding="utf-8")
                open_ids = [t for t in deps if not done[t]]
                if not open_ids:
                    continue
                tid = rng.choice(open_ids)
                os.environ.setdefault("ROADMAP_STATE_DIR", str(Path(td) / "_state"))
                roadmap.set_item_status(rm, tid, "in_progress", None)
                roadmap.set_item_status(rm, tid, "todo", None)
                self.assertEqual(rm.read_text(encoding="utf-8"), text, f"seed {seed}: {tid}")


class FakeAgentPipelineTests(unittest.TestCase):
    """The real multi-stage runner, with a deterministic fake agent CLI, inside git worktrees."""

    def setUp(self) -> None:
        self.cli = RoadmapCli()
        self.log = self.cli.base / "agent.log"
        self.cli.env["ROADMAP_AGENT_CMD"] = py_cmd_for_env(sys.executable, str(FIXTURES / "fake_agent.py"))
        self.cli.env["FAKE_AGENT_LOG"] = str(self.log)
        self.cli.write(GREENFIELD)
        self.cli.run("agents", "--planner", "custom", "--builder", "custom", "--tester", "custom",
                     "--worktrees", "on", "--mockup-first", "off", "--timeout", "120", "ROADMAP.md", check=True)

    def tearDown(self) -> None:
        self.cli.run("prune-worktrees", "--force", "ROADMAP.md")
        self.cli.close()

    def test_full_pipeline_builds_in_worktree_and_merges(self) -> None:
        c = self.cli
        c.run("set", "AA-01", "in_progress", "ROADMAP.md", check=True)
        res = c.run("_run-ticket", "AA-01", "ROADMAP.md", timeout=300)
        run_log = (c.repo / ".roadmap" / "runs" / "AA-01.log")
        log_text = run_log.read_text(encoding="utf-8", errors="replace") if run_log.exists() else ""
        self.assertEqual(res.returncode, 0, f"{res.stdout}\n{res.stderr}\n{log_text}")

        text = c.roadmap.read_text(encoding="utf-8")
        self.assertIn("- [x] AA-01 Database schema", text)
        self.assertIn("**Completed:** Built AA-01", text)
        # The builder's commit was merged back into main and the worktree cleaned up.
        self.assertTrue((c.repo / "impl_aa_01.txt").is_file())
        self.assertIn("feat(AA-01)", git(c.repo, "log", "--oneline", "-5"))
        wt = c.repo / ".roadmap" / "worktrees" / "AA-01"
        if wt.exists():  # explain *why* the worktree survived, for platforms we can't debug locally
            left = sorted(str(p.relative_to(wt)) for p in wt.rglob("*"))[:40]
            listing = git(c.repo, "worktree", "list", "--porcelain")
            retry = subprocess.run(["git", "-C", str(c.repo), "worktree", "remove", "--force", str(wt)],
                                   capture_output=True, text=True)
            self.fail(f"worktree left behind\nfiles: {left}\nworktree list:\n{listing}\n"
                      f"remove --force -> {retry.returncode}: {retry.stderr.strip()}\nrun log tail:\n{log_text[-1500:]}")
        stages = [ln.split("\t") for ln in self.log.read_text(encoding="utf-8").splitlines()]
        builder_cwds = [cwd for stage, cwd in stages if stage == "builder"]
        self.assertTrue(builder_cwds, "builder stage never ran")
        self.assertIn("worktrees", builder_cwds[0].replace("\\", "/"), "builder must run inside the ticket worktree")
        self.assertIn("Pipeline finished", log_text)

    def test_agent_question_pauses_for_approval(self) -> None:
        c = self.cli
        c.env["FAKE_AGENT_MODE"] = "question"
        c.run("set", "AA-01", "in_progress", "ROADMAP.md", check=True)
        c.run("_run-ticket", "AA-01", "ROADMAP.md", timeout=300)
        with unittest.mock.patch.dict(os.environ, {"ROADMAP_STATE_DIR": str(c.state)}):
            statuses = roadmap.load_run_statuses(c.roadmap)
        st = statuses.get("AA-01", {})
        self.assertEqual(st.get("state"), "awaiting_approval", json.dumps(statuses, indent=2))
        self.assertIn("CSV or JSON", st.get("question", ""))
        self.assertIn("- [~] AA-01", c.roadmap.read_text(encoding="utf-8"), "ticket must stay in progress")

    def test_agent_crash_is_reported_not_marked_done(self) -> None:
        c = self.cli
        c.env["FAKE_AGENT_MODE"] = "fail"
        c.run("set", "AA-01", "in_progress", "ROADMAP.md", check=True)
        res = c.run("_run-ticket", "AA-01", "ROADMAP.md", timeout=300)
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("- [x] AA-01", c.roadmap.read_text(encoding="utf-8"))
        with unittest.mock.patch.dict(os.environ, {"ROADMAP_STATE_DIR": str(c.state)}):
            st = roadmap.load_run_statuses(c.roadmap).get("AA-01", {})
        self.assertIn(st.get("state"), {"failed", "needs_review"}, json.dumps(st))


if __name__ == "__main__":
    unittest.main()
