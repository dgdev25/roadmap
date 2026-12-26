# Roadmap Skill

A zero-dependency skill that turns any repository's `ROADMAP.md` into a live, dependency-sorted Kanban board. It runs tickets in parallel across several coding CLIs, and includes a built-in codebase auditor and a workspace for reviewing each run's git commits. It is delivered as a **Claude Code plugin marketplace** and can also be installed into **Codex**, **AGY** and **Grok**.

<img src="docs/mockups/kanban-board-preview.png" alt="Kanban board preview" width="100%" />

## Highlights

- **Live Kanban board and dependency map**, served locally from `ROADMAP.md` and Git, with no database.
- **Dependency-aware dev order**: `[depends: ID]` links are sorted topologically, so the next Ready ticket is always obvious.
- **Auto-Start pipeline** (`Planner → Builder → Tester`) using any mix of `claude`, `codex`, `agy` and `grok`, with up to 4 tickets in parallel in isolated git worktrees.
- **Run Commits (`/commits`)** and **Analytics (`/analytics`)** workspaces, plus a read-only **Audit Repo** that turns findings into tickets.
- **Python 3.13+ standard library only**, with a `doctor` command that tells you exactly what to install on macOS, Linux or Windows.

See [Features](docs/features.md) for the full tour and animated previews.

## Features

| Feature | What it does |
|---|---|
| **Live Kanban Board** | Serves `ROADMAP.md` locally with 5 columns (`To Do`, `In Progress`, `Blocked`, `Parked`, `Done`), epic swimlanes, search, quick filters, and a clickable **Parked** KPI card. |
| **Collapsible Columns** | Collapse `Blocked`, `Parked`, and `Done` into 48px vertical rails with state persisted across reloads. |
| **Structured Tickets & `✦ Enrich`** | Clean human-readable titles, User Story summary (`As a ..., I want ... so I can ...`), Technical Context, code file chips, `Verify`, and `Guardrails`. One-click **✦ Enrich** checks staleness first, then drafts structured fields via the Planner LLM and auto-commits only `ROADMAP.md`. |
| **Dependency Map & Hover Popover** | Horizontal swimlane chains (`Step 1 → Step N`), collapsible independent-tickets tray, and a floating hover popover showing upstream/downstream links. |
| **Chronological Chain Guards** | For linked `[depends: ID]` chains, blocks out-of-order runs in both UI (`Run <ID> First →` / `Run <ID> Next →`) and API (`409`), and links Previous/Next buttons strictly along the chain. |
| **Check Stale Scanner** | Fast deterministic scan against merged branches, commit references, missing/deleted files, and archived/completed ticket history, plus optional Shift+Click LLM review and 1-click Mark Done. |
| **Archive & History Drawer** | Archive tickets (`- [-]` in `ROADMAP.md`) out of the board UI while preserving full history for **Check Stale** duplicate detection, with an **Archived (N)** search & restore drawer. |
| **3-Stage Agent Pipeline & SSE Console** | Runs `Planner → Builder → Tester` across `claude`, `codex`, `agy`, and `grok` with live SSE streaming, ticket comments, resume-from-stopped-stage, and automatic follow-up ticket creation for scoping/ADR-only tasks. |
| **Audit Repo & Convergence Loops** | Built-in `Read-Only Audit`, `Bug-Fix Loop (Until Clean)`, and `Sweep Loop (Bugs + Refactor)` running on an isolated `audit/run-YYYY-MM-DD` branch with pass-over-pass HTML diffing, stagnation/cycle guards, and a one-click **Merge & Push** bar. |
| **Run Commits & Analytics** | Dedicated `/commits` workspace to inspect unmerged worktree commits and `/analytics` for throughput, cycle times, and completion trends. |
| **Cross-Platform `doctor`** | Checks Python 3.13+, Git 2.20+, and installed coding CLIs on macOS, Linux, and Windows. |

## Screenshots

### Interactive Dependency Map
<img src="docs/mockups/dependency-map-mockup.png" alt="Dependency Map Preview" width="100%" />

### SSE Live Streaming Console
<img src="docs/mockups/live-console-mockup.svg" alt="Live Streaming Console" width="100%" />

### Agent Pipeline Roles (`Planner → Builder → Tester`) & Git Worktree Isolation
<img src="docs/mockups/agent-roles-mockup.png" alt="Agent Roles Configuration" width="100%" />

### Codebase Audit Report & History
<img src="docs/mockups/audit-findings-mockup.png" alt="Codebase Audit Report Preview" width="100%" />

### Dedicated Run Commits & Diffs (`/commits`)
<img src="docs/mockups/run-commits-mockup.png" alt="Run Commits Workspace Preview" width="100%" />

### Roadmap Health & Delivery Analytics (`/analytics`)
<img src="docs/mockups/analytics-mockup.png" alt="Analytics Workspace Preview" width="100%" />

## Toggles & Automation Controls

| Toggle | Default | Where | What it controls |
|---|---|---|---|
| **Auto-Start** | OFF | Toolbar | Automatically promotes and runs the next ready backlog ticket whenever capacity is free. |
| **Auto-Start Next in Chain** (`Auto-Chain`) | OFF | Agents → Automation & Gates, & chained ticket modals | Automatically starts only the next ready direct dependent in the same dependency chain when a step finishes (stops at chain end or human gates). |
| **Git Worktree Isolation** | ON | Agents → Automation & Gates | Runs each ticket in an isolated git worktree (`roadmap/<id>`) and merges into the default branch on finish. |
| **Max Parallel Pipelines** | `1` (1–4) | Agents → Automation & Gates | Number of tickets that can run concurrently in isolated worktrees. |
| **Human Plan Approval Gate** | OFF | Agents → Automation & Gates | Pauses after Stage 1 (Planner) for your approval before Stage 2 (Builder) writes code. |
| **HTML Mockup First** | ON | Agents → Automation & Gates | Pauses `[UI: HTML Mockup First]` tickets for standalone HTML mockup approval before building production UI. |
| **Auto-Push** | OFF | Agents → Automation & Gates | Auto-commits `ROADMAP.md` and pushes the default branch to `origin` when a ticket finishes. |
| **Auto-Failover** | OFF | Agents → Automation & Gates | Automatically retries a failed stage (auth, rate limit, timeout, crash) on another installed CLI. |
| **Check Stale on Startup** | OFF | Agents → Automation & Gates | Runs the fast deterministic stale-ticket check on board startup and shows a dismissible banner if any tickets look stale. |
| **Auto-merge & push when clean** | OFF | Audit Repo modal (Loop modes) | Automatically merges `audit/run-*` into the default branch, pushes to `origin`, and deletes the branch when an Audit Loop converges to 0 findings. |

## Quick start

In Claude Code:

```text
/plugin marketplace add dgdev25/roadmap
/plugin install roadmap@roadmap-marketplace
```

Then, inside any repository, run `/roadmap:roadmap`. For example: *"Scan our README and git history to create ROADMAP.md and open the live board."*

For Codex, AGY or Grok, clone this repository and run `./install.sh` (Linux/macOS) or `.\install.ps1` (Windows). See [Install, upgrade, and uninstall](docs/installation.md).

The skill needs Python 3.13+ and git 2.20+. To check a machine:

```bash
python3 plugins/roadmap/skills/roadmap/scripts/roadmap.py doctor
```

## Documentation

| | |
|---|---|
| [Features](docs/features.md) | What the board, pipeline, audit, and analytics do |
| [Install, upgrade, and uninstall](docs/installation.md) | Plugin marketplace and script installers |
| [Prerequisites & `doctor`](docs/prerequisites.md) | Supported versions, how they are enforced, guided setup |
| [Using the skill](docs/usage.md) | How the roadmap is built, example prompts, CLI reference |
| [Architecture](docs/architecture.md) | Layout, modules, state, and the local server's security |
| [Development](docs/development.md) | Tests, CI, version policy, and releases |

If you're contributing with a coding agent, [AGENTS.md](AGENTS.md) has the repository's working rules.

## Credits

`/roadmap` was created by [Lyle De Groot](https://github.com/dgdev25). Special thanks to [Chris Phillipson](https://github.com/pacphi) for contributing the Claude Code plugin-marketplace packaging, cross-platform installers, `doctor`, and the test and CI suites.

## License

[MIT](LICENSE), © 2026 Lyle De Groot ([dgdev25](https://github.com/dgdev25)).
