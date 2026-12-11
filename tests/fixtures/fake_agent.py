"""Deterministic stand-in for an agent CLI (claude/codex/agy/grok), used via ROADMAP_AGENT_CMD.

It receives the stage prompt as its last argument and behaves like a well-mannered
agent: the Planner prints a plan, the Builder writes a file, commits it in the
ticket worktree and calls the exact `finish` command the prompt asks for, and the
Tester reports success. FAKE_AGENT_MODE=question makes it stop with a
`Question:` line instead, FAKE_AGENT_MODE=fail exits non-zero.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

prompt = sys.argv[-1]
mode = os.environ.get("FAKE_AGENT_MODE", "ok")
log = os.environ.get("FAKE_AGENT_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        stage = "builder" if "Finish the ticket by running" in prompt else ("planner" if "plan" in prompt.lower()[:400] else "other")
        fh.write(f"{stage}\t{os.getcwd()}\n")

if mode == "fail":
    print("simulated agent crash", flush=True)
    sys.exit(3)

finish = re.search(r'python3 "([^"]+)" finish --id "([^"]+)" .*?"([^"]+ROADMAP\.md)"', prompt)
if not finish:
    # Planner / Tester stages: just report.
    print("Plan: 1) add implementation file 2) commit 3) finish", flush=True)
    sys.exit(0)

if mode == "question":
    print("I need a decision before building.", flush=True)
    print("Question: Should the export use CSV or JSON?", flush=True)
    sys.exit(0)

script, ticket, roadmap = finish.groups()
cwd = Path.cwd()
out = cwd / f"impl_{ticket.lower().replace('-', '_')}.txt"
out.write_text(f"implemented {ticket}\n", encoding="utf-8")
subprocess.run(["git", "add", out.name], check=True, cwd=cwd)
subprocess.run(["git", "commit", "-q", "-m", f"feat({ticket}): fake implementation"], check=True, cwd=cwd)
res = subprocess.run(
    [sys.executable, script, "finish", "--id", ticket, "--summary", f"Built {ticket}",
     "--detail", "wrote implementation file", "--detail", "fake tests passed", roadmap],
    capture_output=True, text=True,
)
print(res.stdout, flush=True)
print(res.stderr, file=sys.stderr, flush=True)
sys.exit(res.returncode)
