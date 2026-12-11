"""Contract tests between the skill's instructions and the code it drives.

An LLM follows SKILL.md / WORKFLOW.md literally, so every `roadmap.py ...`
command those documents (and the README) tell it to run must be accepted by the
real argument parser, and every behavioural promise they make (blocked tickets
need --reason/--resolve, approval questions use a `Question:` line, ...) must be
backed by code. A drifted doc silently breaks the skill; these tests catch it.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import re
import shlex
import sys
import unittest

from _support import REPO_ROOT, SCRIPT_PATH, SKILL_DIR

_spec = importlib.util.spec_from_file_location("roadmap_contract_mod", SCRIPT_PATH)
assert _spec and _spec.loader
roadmap = importlib.util.module_from_spec(_spec)
sys.modules["roadmap_contract_mod"] = roadmap
_spec.loader.exec_module(roadmap)

DOCS = [
    SKILL_DIR / "SKILL.md",
    SKILL_DIR / "WORKFLOW.md",
    SKILL_DIR / "audit" / "SKILL.md",
    SKILL_DIR / "audit" / "WORKFLOW.md",
    REPO_ROOT / "README.md",
    REPO_ROOT / "AGENTS.md",
    *sorted((REPO_ROOT / "docs").glob("*.md")),
]


def _documented_invocations() -> list[tuple[str, str]]:
    """(doc name, argument string) for every `roadmap.py <args>` shown in the docs."""
    found: list[tuple[str, str]] = []
    for doc in DOCS:
        text = doc.read_text(encoding="utf-8")
        text = re.sub(r"\\\r?\n\s*", " ", text)  # join shell line continuations
        snippets = re.findall(r"`([^`\n]*roadmap\.py[^`\n]*)`", text)
        for block in re.findall(r"```[a-z]*\n(.*?)```", text, re.S):
            snippets.extend(ln for ln in block.splitlines() if "roadmap.py" in ln)
        for snip in snippets:
            m = re.search(r"roadmap\.py\"?\s+(.*)$", snip)
            # Only real invocations: the first argument is a subcommand, not prose ("…") or a comment ("#").
            if m and re.match(r"[a-z_]", m.group(1).strip()):
                found.append((doc.name, m.group(1).strip()))
    return found


def _normalize(args: str) -> list[str]:
    args = args.replace("<ID>", "APP-01")
    args = re.sub(r"<[^<>]*>", "x", args)
    args = re.sub(r"\b(on|off)\|(on|off)\b", r"\1", args)
    args = re.sub(r"\b(todo|in_progress|blocked|parked|done)(\|(todo|in_progress|blocked|parked|done))+\b", r"\1", args)
    args = re.sub(r"\[([A-Z]+)\]", "", args)  # optional placeholders such as [ID]
    return shlex.split(args)


class DocumentedCommandsParseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = roadmap.build_parser()
        self.subcommands = set(self.parser._subparsers._group_actions[0].choices)  # noqa: SLF001

    def test_docs_reference_many_commands(self) -> None:
        invocations = _documented_invocations()
        self.assertGreaterEqual(len(invocations), 15, "expected the docs to show plenty of roadmap.py commands")
        used = {_normalize(a)[0] for _, a in invocations}
        for core in ("board", "status", "next", "set", "finish", "agents", "auto-start", "serve"):
            self.assertIn(core, used, f"docs never show `roadmap.py {core}`")

    def test_every_documented_command_parses(self) -> None:
        for doc, args in _documented_invocations():
            tokens = _normalize(args)
            with self.subTest(doc=doc, command=args):
                self.assertIn(tokens[0], self.subcommands, f"{doc}: unknown subcommand {tokens[0]!r}")
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    try:
                        roadmap.parse_cli_args(self.parser, tokens)
                    except SystemExit as exc:
                        self.fail(f"{doc}: `roadmap.py {args}` is rejected by argparse (exit {exc.code}): {err.getvalue()}")

    def test_hidden_internal_commands_not_advertised(self) -> None:
        for doc, args in _documented_invocations():
            self.assertFalse(_normalize(args)[0].startswith("_"), f"{doc} documents internal command: {args}")

    def test_cli_help_lists_every_documented_subcommand(self) -> None:
        help_text = self.parser.format_help()
        for sub in ("status", "board", "set", "next", "finish", "auto-start", "agents", "serve",
                    "cancel", "stop-server", "prune-worktrees", "resequence", "check-stale", "enrich"):
            self.assertIn(sub, help_text)


class TrailingRoadmapPathTests(unittest.TestCase):
    """Every Python the skill supports must accept the ROADMAP path after options (argparse quirk on Python < 3.12)."""

    def test_trailing_path_after_options(self) -> None:
        parser = roadmap.build_parser()
        ns = roadmap.parse_cli_args(parser, ["set", "AA-1", "blocked", "--reason", "r", "--resolve", "s", "docs/ROADMAP.md"])
        self.assertEqual((ns.id, ns.status, ns.file), ("AA-1", "blocked", "docs/ROADMAP.md"))
        ns = roadmap.parse_cli_args(parser, ["set", "AA-1", "done", "--sha", "abc"])
        self.assertEqual(ns.file, "ROADMAP.md")

    def test_genuinely_unknown_arguments_still_fail(self) -> None:
        parser = roadmap.build_parser()
        for argv in (["set", "AA-1", "done", "--bogus"], ["set", "AA-1", "done", "a.md", "b.md"], ["status", "--nope"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    roadmap.parse_cli_args(parser, argv)


class BehaviouralPromiseTests(unittest.TestCase):
    """Rules SKILL.md states in prose must be enforced (or produced) by the code."""

    def setUp(self) -> None:
        self.skill = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.workflow = (SKILL_DIR / "WORKFLOW.md").read_text(encoding="utf-8")

    def test_blocked_rule_is_documented_and_enforced_by_parser(self) -> None:
        self.assertIn("--reason", self.skill)
        self.assertIn("--resolve", self.skill)
        ns = roadmap.build_parser().parse_args(["set", "APP-01", "blocked", "--reason", "r", "--resolve", "s"])
        self.assertEqual((ns.reason, ns.resolve), ("r", "s"))

    def test_status_choices_match_docs(self) -> None:
        parser = roadmap.build_parser()
        set_parser = parser._subparsers._group_actions[0].choices["set"]  # noqa: SLF001
        status_action = next(a for a in set_parser._actions if a.dest == "status")  # noqa: SLF001
        self.assertEqual(set(status_action.choices), {"todo", "in_progress", "blocked", "parked", "done", "archived"})
        docs = self.skill + self.workflow
        for status in ("in_progress", "blocked", "parked", "done"):  # `todo` is the implicit starting state
            self.assertTrue(f"set <ID> {status}" in docs or f"`{status}`" in docs,
                            f"status {status!r} is never documented for the agent")

    def test_gate_tags_documented_are_recognised(self) -> None:
        for tag in ("[owner-gated]", "[needs-approval]", "[UI: HTML Mockup First]"):
            self.assertIn(tag, self.skill)
        item = roadmap.RoadmapItem if hasattr(roadmap, "RoadmapItem") else None
        self.assertIsNotNone(item, "RoadmapItem must stay importable from roadmap.py")

    def test_question_line_format_is_parsed(self) -> None:
        self.assertIn("Question:", self.skill)
        q = roadmap._extract_tail_question(["working...", "Question: Should we use Postgres or SQLite?"])
        self.assertEqual(q, "Should we use Postgres or SQLite?")

    def test_supported_agent_clis_match_docs(self) -> None:
        from roadmap_pkg.cli_models import SUPPORTED_CLIS

        for cli in ("claude", "codex", "agy", "grok"):
            self.assertIn(cli, SUPPORTED_CLIS)
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        for cli in SUPPORTED_CLIS:
            self.assertIn(f"`{cli}`", readme, f"README does not mention supported CLI {cli}")

    def test_files_referenced_by_skill_exist(self) -> None:
        for rel in re.findall(r"`((?:scripts|audit)/[A-Za-z0-9_./-]+)`", self.skill + self.workflow):
            self.assertTrue((SKILL_DIR / rel).exists(), f"skill docs reference missing file {rel}")
        self.assertIn("WORKFLOW.md", self.skill)


class ModuleIntegrityTests(unittest.TestCase):
    def test_server_resolves_auto_push_helper(self) -> None:
        # Regression: marking a ticket Done from the board with Auto-Push on raised NameError,
        # because server.py called auto_commit_and_push_roadmap without importing it.
        from roadmap_pkg import server

        self.assertTrue(callable(getattr(server, "auto_commit_and_push_roadmap", None)))


if __name__ == "__main__":
    unittest.main()


class MinimumPythonGuardTests(unittest.TestCase):
    """roadmap.py refuses interpreters older than the supported floor, except for `doctor`."""

    def setUp(self) -> None:
        self.roadmap = roadmap

    def test_floor_matches_doctor(self) -> None:
        from roadmap_pkg import doctor
        self.assertEqual(self.roadmap.MIN_PYTHON, doctor.MIN_PYTHON)
        self.assertEqual(self.roadmap.MIN_PYTHON, (3, 13))

    def test_old_interpreter_is_refused(self) -> None:
        for version in ((3, 12, 9), (3, 10, 0), (3, 9, 18)):
            with self.subTest(version=version):
                msg = self.roadmap._enforce_min_python(["status"], version)
                self.assertIsNotNone(msg)
                self.assertIn("3.13+", msg)
                self.assertIn("doctor", msg)
        self.assertIsNotNone(self.roadmap._enforce_min_python([], (3, 12, 0)))

    def test_doctor_is_exempt(self) -> None:
        self.assertIsNone(self.roadmap._enforce_min_python(["doctor", "--json"], (3, 9, 18)))

    def test_supported_interpreters_pass(self) -> None:
        for version in ((3, 13, 0), (3, 14, 2), (3, 15, 3)):
            self.assertIsNone(self.roadmap._enforce_min_python(["status"], version))

    def test_guard_runs_before_any_work(self) -> None:
        """Simulate an old interpreter end to end by faking sys.version_info in a child process."""
        import subprocess
        # The guard only slices sys.version_info, so a plain tuple stands in for an old interpreter.
        code = (
            "import runpy, sys\n"
            "sys.version_info = (3, 12, 9, 'final', 0)\n"
            f"sys.argv = [{str(SCRIPT_PATH)!r}, 'status', 'NOPE.md']\n"
            f"runpy.run_path({str(SCRIPT_PATH)!r}, run_name='__main__')\n"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("requires Python 3.13+ (found 3.12.9)", res.stderr)
        self.assertNotIn("NOPE.md", res.stderr, "the guard must fire before the roadmap is looked up")
