# Roadmap Skill

A standalone, zero-dependency skill for **Claude Code**, **Codex**, **AGY**, and **Grok** that turns any repository's `ROADMAP.md` into a live, dependency-sorted Kanban board with automated multi-CLI execution.

## Features

- **Live Local Kanban Board & Dependency Map** — Columns, By Epic, and interactive pan/zoom Dependency Map canvas served from a lightweight per-repo local HTTP server (`127.0.0.1:47950+`).
- **Auto-Start 3-Stage Pipeline (`Planner → Builder → Tester`)** — Auto-detects installed CLIs (`claude`, `codex`, `agy`) and lets you assign each stage via the **Agents** toolbar modal or CLI.
- **SSE Live Console** — Streams real-time, color-coded tool calls (`--output-format stream-json`), diffs, and test runs directly inside each ticket modal with search, auto-scroll, pause, and copy.
- **Git Worktree Isolation (Default ON)** — Runs each ticket in `.roadmap/worktrees/<ID>` on branch `roadmap/<id>`, keeps your main checkout clean, shares Rust `CARGO_TARGET_DIR`, and automatically merges & cleans up on `finish`.
- **Rich Completion History** — Done column sorted newest-first with dedicated **Done** tab (commit SHA, UTC timestamp, summary, and verification bullets) plus one-click copyable `#ID` deep links.
- **100% Portable** — Python 3.10+ standard library only, zero external packages, zero hardcoded paths.

## How It Builds & Organizes Your Roadmap

Whether you are starting a **greenfield** repo or adopting `/roadmap` in a **brownfield** project:

1. **Reads Existing Docs & Git History** — Scans `README.md`, `PRD.md`, `docs/`, ADRs, `TODO`s, existing `ROADMAP.md` (if present), and recent `git log` commits so completed work is preserved as Done and remaining work is captured accurately.
2. **Extracts Explicit Dependencies (`[depends: ID]`)** — Links every task to its upstream prerequisites (for example, `APP-101` schema → `APP-102` auth → `APP-201` workspaces → `APP-202` billing).
3. **Topologically Sorts into Dev Order (`#1..#N`)** — `scripts/roadmap.py` resolves the dependency graph so foundations always precede features that build on them, flags unmet prerequisites (`After APP-202`), and automatically identifies the next unblocked **Ready** ticket for **Auto-Start**.
4. **Populates All Board Views Automatically** — Renders the **Columns**, **By Epic**, and **Dependency Map** views directly from `ROADMAP.md` with zero manual board maintenance.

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

**3. Add a new feature epic to an existing roadmap:**
```text
/roadmap Add an epic for a customer loyalty program with tiered reward points, checkout redemption, and automated email notifications—wire the dependencies to our existing auth and checkout stories and refresh the board.
```

**4. Hands-free execution with Auto-Start:**
1. Click **Agents** in the board toolbar to assign **Planner** (`claude`), **Builder** (`codex`), and **Tester** (`agy`) with **Git Worktree Isolation** ON.
2. Flip **Auto-Start** ON — the skill promotes the next unblocked ticket, creates `.roadmap/worktrees/<ID>`, streams live progress in the **Live Console** tab, pauses cleanly on `[UI: HTML Mockup First]` gates for your **Approve & Continue** click, and merges each verified ticket automatically.

## Previews & Mockups

All previews below use sample `acme-app` data and render directly on GitHub as animated vector SVGs:

### Live Kanban Board
<img src="docs/mockups/kanban-board-preview.svg" alt="Kanban Board Preview" width="100%" />

### Interactive Dependency Map
<img src="docs/mockups/dependency-map-mockup.svg" alt="Dependency Map Preview" width="100%" />

### Agent Pipeline Roles (`Planner → Builder → Tester`) & Git Worktree Isolation
<img src="docs/mockups/agent-roles-mockup.svg" alt="Agent Roles Configuration" width="100%" />

### SSE Live Streaming Console
<img src="docs/mockups/live-console-mockup.svg" alt="Live Streaming Console" width="100%" />

## Quick Install

Clone and run `./install.sh` — it auto-detects all installed coding CLIs on your machine (`~/.claude/skills`, `~/.codex/skills`, `~/.agents/skills`, `~/.gemini/antigravity-cli/skills`, `~/.grok/skills`):

```bash
git clone https://github.com/dgdev25/roadmap.git
cd roadmap
./install.sh
```

Options:
- `./install.sh --copy` — copy files instead of symlinking
- `./install.sh --targets ~/.claude/skills,~/.codex/skills` — install to explicit directories
- `./install.sh --uninstall` — cleanly remove from all detected CLIs

## CLI Usage

```bash
# Show dependency-sorted checklist & open live Kanban board
python3 scripts/roadmap.py board --open ROADMAP.md

# Configure Planner / Builder / Tester CLIs and worktree isolation
python3 scripts/roadmap.py agents --planner claude --builder codex --tester agy --worktrees on ROADMAP.md

# Enable Auto-Start (automatically promotes & builds next unblocked ticket)
python3 scripts/roadmap.py auto-start on ROADMAP.md

# Mark active ticket Done with deliverables (auto-merges worktree & starts next)
python3 scripts/roadmap.py finish \
  --summary "Implemented feature X" \
  --detail "Added API endpoints and migrations" \
  --detail "Verified via unit and integration tests" \
  ROADMAP.md
```

## License

MIT
