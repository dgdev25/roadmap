# Roadmap Skill

A standalone, zero-dependency skill for **Claude Code**, **Codex**, **AGY**, and **Grok** that turns any repository's `ROADMAP.md` into a live, dependency-sorted Kanban board with parallel multi-CLI execution, a built-in codebase auditor, and a dedicated git commit review workspace.

## Features

- **Live Local Kanban Board & Dependency Map** — **Columns**, **By Epic**, and interactive pan/zoom **Dependency Map** served from a lightweight per-repo local HTTP server (`127.0.0.1:47950+`), with color-coded category pills (**Bug** red, **Feature** orange, **Security** blue) and dark/light themes.
- **Dedicated Run Commits Workspace (`/commits`)** — Inspect accumulated commits and diffs per ticket run with **All / Unmerged** rail filtering, **Commits | Files Changed** tabs, a vertical git timeline, lazy-loaded unified diffs, one-click **Merge to Main**, and bidirectional links between every ticket and its commits.
- **Parallel Ticket Execution (1–4 Worktrees)** — Run up to 4 independent tickets concurrently in isolated `.roadmap/worktrees/<ID>` checkouts on `roadmap/<id>` branches, with a cross-process `.roadmap/merge.lock` serializing merges and `ROADMAP.md` updates plus targeted `finish --id <ID>`.
- **Auto-Start 3-Stage Pipeline (`Planner → Builder → Tester`)** — Auto-detects installed CLIs (`claude`, `codex`, `agy`, `grok`) and their available models/effort levels, with per-stage pickers, opt-in **Plan Approval**, **UI Mockup First**, and **Auto-Commit & Push** toggles.
- **Standalone Codebase Audit (`Audit Repo`)** — Runs read-only repo audits via SSE with explicit scope chips (**Bugs & Security**, **Refactoring**, **Features & Gaps**), compact 1-line expandable findings, master **Select all**, and one-click promotion into `ROADMAP.md` tickets.
- **Jira-Style Ticket Modal & SSE Live Console** — 2-column detail modal with status controls, per-ticket comments fed directly back into agent prompts, required `--reason`/`--resolve` notes on Blocked tickets, and real-time color-coded streaming console logs.
- **100% Portable, Zero Dependencies, No Database** — Python 3.10+ standard library only (`scripts/roadmap.py` thin CLI entrypoint + modular `scripts/roadmap_pkg/`), backed purely by `ROADMAP.md`, Git, and atomic `.roadmap/*.json` files.

## How It Builds & Organizes Your Roadmap

Whether you are starting a **greenfield** repo or adopting `/roadmap` in a **brownfield** project:

1. **Reads Existing Docs & Git History** — Scans `README.md`, `PRD.md`, `docs/`, ADRs, `TODO`s, existing `ROADMAP.md` (if present), and recent `git log` commits so completed work is preserved as Done and remaining work is captured accurately.
2. **Extracts Explicit Dependencies (`[depends: ID]`)** — Links every task to its upstream prerequisites (for example, `APP-101` schema → `APP-102` auth → `APP-201` workspaces → `APP-202` billing).
3. **Topologically Sorts into Dev Order (`#1..#N`)** — Resolves the dependency graph so foundations always precede features that build on them, flags unmet prerequisites (`After APP-202`), and automatically identifies the next unblocked **Ready** tickets for **Auto-Start**.
4. **Populates All Board Views Automatically** — Renders **Columns**, **By Epic**, **Dependency Map**, and **Run Commits (`/commits`)** directly from `ROADMAP.md` and Git with zero manual board maintenance.

## Example Prompts (User Journey)

Once installed, open your coding CLI (`claude`, `codex`, `agy`, or `grok`) inside any repository and invoke `/roadmap`:

**1. Brownfield repo (adopt from existing docs & git history):**
```text
/roadmap Scan our README, docs/PRD.md, and git history to create ROADMAP.md with completed work marked done, remaining work organized into epics with [depends: ID] links, and open the live Kanban board.
```

**2. Greenfield project (plan from a rough idea):**
```text
/roadmap We're building a SaaS invoicing app (Next.js + Postgres + Stripe). Break the MVP into epics and stories in strict development order with explicit dependencies, tag UI screens [UI: HTML Mockup First], and launch the board.
```

**3. Audit your codebase and promote findings into tickets:**
1. Click **Audit Repo** in the board toolbar, choose scope (**Bugs & Security**, **Refactoring**, **Features & Gaps**) and depth (**Quick** or **Deep**), and stream the read-only audit live.
2. Expand any finding to inspect impact and code, check the ones you want (or click **Select all**), and click **Add Selected to ROADMAP.md**.

**4. Hands-free parallel execution with Auto-Start:**
1. Click **Agents** in the board toolbar to assign **Planner** (`claude`), **Builder** (`codex`), and **Tester** (`agy`), keep **Git Worktree Isolation** ON, and set **Max Parallel Tickets** (`1`–`4`).
2. Flip **Auto-Start** ON — the scheduler fills up to your parallel limit, streams live progress per ticket, pauses only on explicit approval gates, and lets you inspect every accumulated commit and diff in **Commits (`/commits`)** before or after merging.

## Previews & Mockups

All previews below use sample `acme-app` data and render directly on GitHub as animated vector SVGs:

### Live Kanban Board
<img src="docs/mockups/kanban-board-preview.svg" alt="Kanban Board Preview" width="100%" />

### Dedicated Run Commits & Diffs (`/commits`)
<img src="docs/mockups/run-commits-mockup.svg" alt="Run Commits Workspace Preview" width="100%" />

### Standalone Codebase Audit & Compact Findings Importer
<img src="docs/mockups/audit-findings-mockup.svg" alt="Standalone Codebase Audit Findings Preview" width="100%" />

### Interactive Dependency Map
<img src="docs/mockups/dependency-map-mockup.svg" alt="Dependency Map Preview" width="100%" />

### Agent Pipeline Roles (`Planner → Builder → Tester`) & Git Worktree Isolation
<img src="docs/mockups/agent-roles-mockup.svg" alt="Agent Roles Configuration" width="100%" />

### SSE Live Streaming Console
<img src="docs/mockups/live-console-mockup.svg" alt="Live Streaming Console" width="100%" />

## Architecture

Zero external packages and no database — `scripts/roadmap.py` is a thin CLI entrypoint delegating to focused Python stdlib modules:

- `scripts/roadmap.py` — Thin CLI entrypoint and compatibility facade
- `scripts/roadmap_pkg/parser.py` — `ROADMAP.md` parser, topological sort, and status updates
- `scripts/roadmap_pkg/storage.py` — Atomic file writes, `.roadmap/merge.lock`, config, and history
- `scripts/roadmap_pkg/git_ops.py` — Git worktree lifecycle, serialized merge, and opt-in auto-push
- `scripts/roadmap_pkg/commits.py` — Live `git log` / `git show` commit listing, diff parsing, and board summary
- `scripts/roadmap_pkg/cli_models.py` — Installed CLI detection, dynamic model discovery, and command builders
- `scripts/roadmap_pkg/runner.py` — Multi-stage ticket pipeline, comments, mockups, and approval gates
- `scripts/roadmap_pkg/audit.py` — Standalone read-only audit runner, markdown parser, and ROADMAP importer
- `scripts/roadmap_pkg/server.py` — Local Kanban + SSE + `/commits` HTTP server
- `scripts/board_template.html` & `scripts/commits_template.html` — Self-contained UI templates

## Quick Install

**Linux & macOS:** Clone and run `./install.sh` — it auto-detects all installed coding CLIs on your machine (`~/.claude/skills`, `~/.codex/skills`, `~/.agents/skills`, `~/.gemini/antigravity-cli/skills`, `~/.grok/skills`):

```bash
git clone https://github.com/dgdev25/roadmap.git
cd roadmap
./install.sh
```

**Windows (PowerShell):**
```powershell
git clone https://github.com/dgdev25/roadmap.git
cd roadmap
.\install.ps1
```

Options:
- Linux/macOS: `./install.sh --copy`, `./install.sh --targets DIR1,DIR2`, `./install.sh --uninstall`
- Windows: `.\install.ps1 -Targets "DIR1,DIR2"`, `.\install.ps1 -Uninstall`

## CLI Usage

```bash
# Show dependency-sorted checklist & open live Kanban board
python3 scripts/roadmap.py board --open ROADMAP.md

# Configure Planner / Builder / Tester CLIs, worktree isolation, parallel limit (1-4), and auto-push
python3 scripts/roadmap.py agents \
  --planner claude --builder codex --tester agy \
  --worktrees on --max-parallel 3 --auto-push off ROADMAP.md

# Enable Auto-Start (fills up to max-parallel unblocked tickets)
python3 scripts/roadmap.py auto-start on ROADMAP.md

# Mark a specific ticket Done with deliverables (auto-merges worktree under merge.lock & starts next)
python3 scripts/roadmap.py finish \
  --id APP-202 \
  --summary "Implemented webhook idempotency guard" \
  --detail "Added unique webhook_events index and replay check" \
  --detail "Verified via unit and integration tests" \
  ROADMAP.md
```

## License

MIT
