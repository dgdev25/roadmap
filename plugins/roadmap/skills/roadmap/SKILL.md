---
name: roadmap
description: Manage a repository's ROADMAP.md with a live interactive Kanban board, dependency map, Auto-Start 3-stage agent pipeline (Planner -> Builder -> Tester), SSE Live Console, and Git Worktree Isolation. Use when creating, updating, reviewing, or executing tickets from a project roadmap.
---

# Roadmap Skill

Standalone skill for turning any greenfield or brownfield repository's `ROADMAP.md` into a live, dependency-sorted Kanban board with automated multi-CLI execution (`claude`, `codex`, `agy`, `grok`).

## Locating the bundled scripts

`${CLAUDE_SKILL_DIR}` is the directory containing this `SKILL.md`. Claude Code substitutes it automatically (including when the skill is installed from the `roadmap-marketplace` plugin marketplace); in other CLIs (Codex, AGY, Grok), replace it with the absolute path of this file's directory. On Windows, use `py -3` or `python` if `python3` is not on PATH.

## Prerequisites check (run first on a new machine)

Requirements: Python 3.13+ (3.13, 3.14, or 3.15) and git 2.20+; Node.js 22+ only to install agent CLIs with npm. `roadmap.py` refuses to run on an older Python (exit code 1, `requires Python 3.13+`), except for `doctor`. If you see that message, run `doctor` and help the user upgrade Python; do not work around the check.

If this is the first use on a machine, or any command fails because Python, git, or an agent CLI is missing, run `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" doctor`. It detects the OS (and Linux distro), the available package manager (Homebrew on macOS; apt/dnf/yum/pacman/zypper/apk on Linux; WinGet, Scoop, or Chocolatey on Windows), and what is missing, then prints the exact install commands. Show the user the recommendations; only when the user explicitly agrees, run `doctor --fix --yes` (without `--yes` it prompts per command, and in a non-interactive session it skips everything). Linux installs use `sudo`, which may need the user to run the command themselves.

## Procedure

1. Read `WORKFLOW.md` in this skill's directory for the full operating workflow (greenfield creation, brownfield adoption, ticket execution, and completion reporting).
2. Always drive ticket state transitions and board rendering through `${CLAUDE_SKILL_DIR}/scripts/roadmap.py` (never hand-edit checkbox states when a script command exists; on first run in a Git repo, `roadmap.py` automatically seeds `.gitignore` and `.git/info/exclude` with `.roadmap/`, `.claude-flow/`, and common local agent runtime folders):
   - Show status & launch live board server: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" board --open ROADMAP.md` (if `board --open` ever fails to spawn the background server, fall back to running `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" serve --open ROADMAP.md` as a background daemon — never hand back a static `file://` HTML path)
   - Add a new ticket atomically: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" add "<title>" --epic "<section>" ROADMAP.md`
   - Configure agent roles, timeout & worktree isolation: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" agents --planner claude --builder codex --tester agy --worktrees on --timeout 1800 ROADMAP.md`
   - Run a headless codebase audit: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" audit --mode readonly --depth quick ROADMAP.md`
   - Toggle Auto-Start: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" auto-start on ROADMAP.md` (or chain-only auto-advance with a 10s cancelable pause: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" agents --auto-start-chain on ROADMAP.md`)
   - Promote next ready ticket: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" next ROADMAP.md`
   - Run a specific ready ticket's pipeline: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" run RM-01 ROADMAP.md`
   - Finish active ticket with verbose deliverables: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" finish --summary "<what was built>" --detail "<deliverable>" --detail "<verification>" ROADMAP.md`
   - Re-sequence open backlog dependencies: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" resequence ROADMAP.md` (add `--llm` for a Planner semantic pass: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" resequence --llm ROADMAP.md`)
   - Check open tickets for stale/already-shipped items: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" check-stale ROADMAP.md` (add `--llm` for a Planner semantic review: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" check-stale --llm ROADMAP.md`, or enable on board startup via `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" agents --check-stale-on-startup on ROADMAP.md`)
   - Enrich basic one-liner tickets into the structured User Story / Technical Context format: `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" enrich ROADMAP.md` (list thin tickets) or `python3 "${CLAUDE_SKILL_DIR}/scripts/roadmap.py" enrich --apply ROADMAP.md` (draft via Planner LLM and update `ROADMAP.md`)
3. When executing a ticket, respect any `[UI: HTML Mockup First]` tags and run project checks before calling `finish`.
4. **Human approval policy:** Only pause for human approval on (a) explicit gate tags (`[owner-gated]`, `[needs-approval]`, or `[UI: HTML Mockup First]`) or when **Require Human Plan Approval** is ON, (b) irreversible/external/money/production actions (live deploys, billing/Stripe, destructive DB changes, missing owner secrets), or (c) material architectural/scope ambiguity not answered in the ticket or comments. Routine features, UI screens, refactors, bugfixes, docs, and tests run autonomously end-to-end. Any required approval MUST be asked in simple plain English on a `Question: <question text>` line — never a wall of text.
5. **Blocked, parked & archived ticket rules:** Moving a ticket to `blocked` requires both `--reason "<simple reason>"` and `--resolve "<what it takes to resolve>"`. Move it back to `in_progress` with `set <ID> in_progress` (or the **Status** dropdown in the modal) once unblocked. Use `set <ID> parked` (`- [p]`) to park deferred items out of **To Do**, and `set <ID> archived` (`- [-]`) to hide obsolete/superseded tickets from the board while preserving their history for **Check Stale** scans.
