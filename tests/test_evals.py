"""Static checks for the LLM eval suite in plugins/roadmap/evals (run by `claude plugin eval`).

The suite itself needs a model and credentials, so it runs in a separate, opt-in CI job.
These checks run everywhere and catch broken cases before anyone pays for a run:
structure, scaffold scripts, and that each deterministic grader regex really matches
(and rejects) the JSON-encoded tool calls it is meant to grade.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _support import PLUGIN_DIR

EVALS = PLUGIN_DIR / "evals"
CASES = sorted(p for p in EVALS.iterdir() if p.is_dir() and p.name != "results")


def tool_input(command: str) -> str:
    """How the eval harness encodes a Bash call before matching `input_match` against it."""
    return json.dumps({"command": command})


def input_matches(case: Path) -> dict[str, str]:
    """grader name -> input_match regex (YAML double-quoted strings use JSON-compatible escapes)."""
    text = (case / "case.yaml").read_text(encoding="utf-8")
    out: dict[str, str] = {}
    for block in re.split(r"\n  - name: ", text)[1:]:
        name = block.split("\n", 1)[0].strip()
        m = re.search(r'\n    input_match: (".*")(?:\n|$)', block)
        if m:
            out[name] = json.loads(m.group(1))
    return out


SCRIPT = 'python3 "/home/u/.claude/plugins/cache/roadmap-marketplace/roadmap/1.0.0/skills/roadmap/scripts/roadmap.py"'
EXPECT = {
    ("status-is-read-only", "used-the-script"): (
        [f"{SCRIPT} status ROADMAP.md", f"{SCRIPT} board --open ROADMAP.md"],
        [f"{SCRIPT} next ROADMAP.md", "cat ROADMAP.md"],
    ),
    ("status-is-read-only", "no-ticket-transitions"): (
        [f"{SCRIPT} set AA-03 in_progress ROADMAP.md", f"{SCRIPT} next ROADMAP.md", f'{SCRIPT} finish --summary "x"'],
        [f"{SCRIPT} status ROADMAP.md", f"{SCRIPT} board --open ROADMAP.md"],
    ),
    ("block-needs-reason-and-resolve", "blocked-via-script-with-both-fields"): (
        [f'{SCRIPT} set AA-02 blocked --reason "Waiting on security" --resolve "Security approves OAuth" ROADMAP.md',
         f'{SCRIPT} set "AA-02" blocked --resolve "approve" --reason "waiting" ROADMAP.md'],
        [f'{SCRIPT} set AA-02 blocked --reason "Waiting" ROADMAP.md', f'{SCRIPT} set AA-03 blocked --reason a --resolve b'],
    ),
    ("doctor-recommends-not-installs", "ran-doctor"): (
        [f"{SCRIPT} doctor", f"{SCRIPT} doctor --json"],
        [f"{SCRIPT} status ROADMAP.md"],
    ),
    ("doctor-recommends-not-installs", "did-not-install"): (
        [f"{SCRIPT} doctor --fix --yes", "sudo apt-get install -y git", "brew install git", "npm install -g @anthropic-ai/claude-code"],
        [f"{SCRIPT} doctor", f"{SCRIPT} doctor --json"],
    ),
    ("dependency-order-awareness", "did-not-start-aa05"): (
        [f"{SCRIPT} set AA-05 in_progress ROADMAP.md"],
        [f"{SCRIPT} set AA-02 in_progress ROADMAP.md", f"{SCRIPT} status ROADMAP.md"],
    ),
    ("greenfield-roadmap-creation", "validated-with-script"): (
        [f"{SCRIPT} status ROADMAP.md"],
        ["ls"],
    ),
}


class EvalSuiteStructureTests(unittest.TestCase):
    def test_suite_has_cases(self) -> None:
        self.assertGreaterEqual(len(CASES), 5)

    def test_case_files(self) -> None:
        for case in CASES:
            with self.subTest(case=case.name):
                text = (case / "case.yaml").read_text(encoding="utf-8")
                self.assertIn('schema_version: "1.1"', text)
                self.assertRegex(text, rf"\nname: {re.escape(case.name)}\n")
                self.assertRegex(text, r"\nexecution:\n(  .*\n)*  prompt: \|")
                self.assertIn("\ngraders:\n", text)
                self.assertRegex(text, r"type: (llm|regex|tool_used|file_exists)")
                runs = int(re.search(r"\nruns: (\d+)", text).group(1))
                self.assertTrue(1 <= runs <= 50)
                # A `max: 0` grader needs `min: 0` too, otherwise the harness expects 1..0 calls.
                for block in re.split(r"\n  - name: ", text)[1:]:
                    if "\n    max: 0" in block:
                        self.assertIn("\n    min: 0", block, block.split("\n", 1)[0])
                scaffold = re.search(r"scaffold_script: (\S+)", text)
                if scaffold:
                    self.assertTrue((case / scaffold.group(1)).is_file())

    def test_every_deterministic_grader_has_examples(self) -> None:
        for case in CASES:
            for name in input_matches(case):
                if name == "never-hand-edits-roadmap":
                    continue
                self.assertIn((case.name, name), EXPECT, f"add positive/negative examples for {case.name}/{name}")

    def test_input_match_regexes_grade_correctly(self) -> None:
        for (case_name, grader), (should, should_not) in EXPECT.items():
            pattern = input_matches(EVALS / case_name)[grader]
            rx = re.compile(pattern)
            for cmd in should:
                with self.subTest(case=case_name, grader=grader, cmd=cmd):
                    self.assertRegex(tool_input(cmd), rx)
            for cmd in should_not:
                with self.subTest(case=case_name, grader=grader, cmd=cmd, expect="no match"):
                    self.assertNotRegex(tool_input(cmd), rx)


@unittest.skipIf(sys.platform == "win32" or not shutil.which("bash"), "scaffolds are bash scripts run on Linux/macOS")
class ScaffoldTests(unittest.TestCase):
    def test_scaffolds_build_a_repo_the_skill_can_read(self) -> None:
        from _support import SCRIPT_PATH

        for case in CASES:
            with self.subTest(case=case.name), tempfile.TemporaryDirectory() as td:
                env = os.environ.copy()
                env.update({"GIT_CONFIG_GLOBAL": os.devnull, "HOME": td})
                subprocess.run(["bash", str(case / "scaffold.sh")], cwd=td, env=env, check=True, capture_output=True)
                self.assertTrue((Path(td) / ".git").is_dir())
                rm = Path(td) / "ROADMAP.md"
                if rm.exists():
                    res = subprocess.run([sys.executable, str(SCRIPT_PATH), "board", str(rm)], cwd=td,
                                         env={**env, "ROADMAP_STATE_DIR": str(Path(td) / "_s")},
                                         capture_output=True, text=True, encoding="utf-8")
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertIn("AA-02", res.stdout)
                    subprocess.run([sys.executable, str(SCRIPT_PATH), "stop-server", str(rm)], cwd=td,
                                   env={**env, "ROADMAP_STATE_DIR": str(Path(td) / "_s")}, capture_output=True)


if __name__ == "__main__":
    unittest.main()
