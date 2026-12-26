# Features

[← Documentation index](README.md)

- **Live Local Kanban Board & Dependency Map** — **Columns**, **By Epic**, and interactive pan/zoom **Dependency Map** views, served from a lightweight per-repo local HTTP server (`127.0.0.1:47950+`). Category pills are color-coded (**Bug** red, **Feature** orange, **Security** blue), with dark and light themes.
- **Dedicated Run Commits Workspace (`/commits`)** — Inspect the commits and diffs from each ticket run. It has **All / Unmerged** rail filtering, **Commits | Files Changed** tabs, a vertical git timeline, lazy-loaded unified diffs and one-click **Merge to Main**. Every ticket links to its commits, and every commit links back to its ticket.
- **Parallel Ticket Execution (1–4 Worktrees)** — Run up to 4 independent tickets at once. Each runs in an isolated `.roadmap/worktrees/<ID>` checkout on a `roadmap/<id>` branch. A cross-process `.roadmap/merge.lock` serializes merges and `ROADMAP.md` updates, and `finish --id <ID>` targets a specific ticket.
- **Auto-Start 3-Stage Pipeline (`Planner → Builder → Tester`)** — Auto-detects the installed CLIs (`claude`, `codex`, `agy`, `grok`) and their available models and effort levels, with a picker for each stage. Optional toggles: **Plan Approval**, **UI Mockup First** and **Auto-Commit & Push**.
- **Standalone Codebase Audit (`Audit Repo`)** — Runs a read-only audit of the repo, streamed over SSE. Scope chips choose the focus (**Bugs & Security**, **Refactoring**, **Features & Gaps**). Findings are compact one-line entries that expand, a master **Select all** picks them in bulk, and one click promotes the selection into `ROADMAP.md` tickets.
- **Jira-Style Ticket Modal & SSE Live Console** — A two-column detail modal with status controls. Per-ticket comments are fed back into the agent prompts, and Blocked tickets require `--reason` and `--resolve` notes. Console logs stream in real time, color-coded.
- **Analytics (`/analytics`)** — Velocity, burndown, epic progress, category mix and file-churn hotspots for 7, 14 or 30 days, or all time.
- **100% Portable, Zero Dependencies, No Database** — Python 3.13+ standard library only. The thin `scripts/roadmap.py` entrypoint delegates to the modules in `scripts/roadmap_pkg/`. All state lives in `ROADMAP.md`, Git and atomic `.roadmap/*.json` files.
- **Guided Setup (`doctor`)** — Detects your OS, Linux distro and package manager, and checks Python, git and the agent CLIs. It prints the exact Homebrew / apt / dnf / pacman / zypper / apk / WinGet / Scoop / Chocolatey command for anything missing; `--fix` (opt-in) runs them. See [Prerequisites & doctor](prerequisites.md).
- **Locked-down local server** — The server only answers on loopback. It checks the Host header on every request, and checks a per-session token, Origin and Content-Type on every change. Every HTML page carries a Content-Security-Policy. See [Architecture](architecture.md#local-server-security).

## Previews

All previews use sample `acme-payments` / `acme-app` dummy data.

### Live Kanban Board
<img src="mockups/kanban-board-preview.png" alt="Kanban Board Preview" width="100%" />

### Dedicated Run Commits & Diffs (`/commits`)
<img src="mockups/run-commits-mockup.png" alt="Run Commits Workspace Preview" width="100%" />

### Roadmap Health & Delivery Analytics (`/analytics`)
<img src="mockups/analytics-mockup.png" alt="Analytics Workspace Preview" width="100%" />

### Codebase Audit Report & History
<img src="mockups/audit-findings-mockup.png" alt="Codebase Audit Report Preview" width="100%" />

### Interactive Dependency Map
<img src="mockups/dependency-map-mockup.png" alt="Dependency Map Preview" width="100%" />

### Agent Pipeline Roles (`Planner → Builder → Tester`) & Git Worktree Isolation
<img src="mockups/agent-roles-mockup.png" alt="Agent Roles Configuration" width="100%" />

### SSE Live Streaming Console
<img src="mockups/live-console-mockup.svg" alt="Live Streaming Console" width="100%" />

Live screenshots and mockups are in [`mockups/`](mockups/), including [run-commits-mockup.png](mockups/run-commits-mockup.png), [analytics-mockup.png](mockups/analytics-mockup.png), and [dependency-map-mockup.png](mockups/dependency-map-mockup.png).
