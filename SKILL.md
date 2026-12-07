---
name: roadmap
description: Manage a repository's ROADMAP.md with a live interactive Kanban board, dependency map, Auto-Start 3-stage agent pipeline (Planner -> Builder -> Tester), SSE Live Console, and Git Worktree Isolation. Use when creating, updating, reviewing, or executing tickets from a project roadmap.
---

# Roadmap Skill

Standalone skill for turning any greenfield or brownfield repository's `ROADMAP.md` into a live, dependency-sorted Kanban board with automated multi-CLI execution (`claude`, `codex`, `agy`).

## Procedure

1. Read `WORKFLOW.md` in this skill's directory for the full operating workflow (greenfield creation, brownfield adoption, ticket execution, and completion reporting).
2. Always drive ticket state transitions and board rendering through `scripts/roadmap.py` located alongside this `SKILL.md` (never hand-edit checkbox states when a script command exists):
   - Show status & launch live board server: `python3 "<skill-dir>/scripts/roadmap.py" board --open ROADMAP.md` (if `board --open` ever fails to spawn the background server, fall back to running `python3 "<skill-dir>/scripts/roadmap.py" serve --open ROADMAP.md` as a background daemon — never hand back a static `file://` HTML path)
   - Configure agent roles & worktree isolation: `python3 "<skill-dir>/scripts/roadmap.py" agents --planner claude --builder codex --tester agy --worktrees on ROADMAP.md`
   - Toggle Auto-Start: `python3 "<skill-dir>/scripts/roadmap.py" auto-start on ROADMAP.md`
   - Promote next ready ticket: `python3 "<skill-dir>/scripts/roadmap.py" next ROADMAP.md`
   - Finish active ticket with verbose deliverables: `python3 "<skill-dir>/scripts/roadmap.py" finish --summary "<what was built>" --detail "<deliverable>" --detail "<verification>" ROADMAP.md`
3. When executing a ticket, respect any `[UI: HTML Mockup First]` tags and run project checks before calling `finish`.
4. **Human approval policy:** Only pause for human approval on (a) explicit gate tags (`[owner-gated]`, `[needs-approval]`, or `[UI: HTML Mockup First]`) or when **Require Human Plan Approval** is ON, (b) irreversible/external/money/production actions (live deploys, billing/Stripe, destructive DB changes, missing owner secrets), or (c) material architectural/scope ambiguity not answered in the ticket or comments. Routine features, UI screens, refactors, bugfixes, docs, and tests run autonomously end-to-end. Any required approval MUST be asked in simple plain English on a `Question: <question text>` line — never a wall of text.
5. **Blocked ticket rule:** Moving a ticket to `blocked` requires both `--reason "<simple reason>"` and `--resolve "<what it takes to resolve>"`. Move it back to `in_progress` with `set <ID> in_progress` (or the **In Progress** button in the modal) once unblocked.
