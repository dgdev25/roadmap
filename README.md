# Roadmap Skill

A standalone, zero-dependency skill for **Claude Code**, **Codex**, **AGY**, and **Grok** that turns any repository's `ROADMAP.md` into a live, dependency-sorted Kanban board with automated multi-CLI execution.

## Features

- **Live Local Kanban Board & Dependency Map** — Columns, By Epic, and interactive pan/zoom Dependency Map canvas served from a lightweight per-repo local HTTP server (`127.0.0.1:47950+`).
- **Auto-Start 3-Stage Pipeline (`Planner → Builder → Tester`)** — Auto-detects installed CLIs (`claude`, `codex`, `agy`) and lets you assign each stage via the **Agents** toolbar modal or CLI.
- **SSE Live Console** — Streams real-time, color-coded tool calls (`--output-format stream-json`), diffs, and test runs directly inside each ticket modal with search, auto-scroll, pause, and copy.
- **Git Worktree Isolation (Default ON)** — Runs each ticket in `.roadmap/worktrees/<ID>` on branch `roadmap/<id>`, keeps your main checkout clean, shares Rust `CARGO_TARGET_DIR`, and automatically merges & cleans up on `finish`.
- **Rich Completion History** — Done column sorted newest-first with dedicated **Done** tab (commit SHA, UTC timestamp, summary, and verification bullets) plus one-click copyable `#ID` deep links.
- **100% Portable** — Python 3.10+ standard library only, zero external packages, zero hardcoded paths.

## Previews & Mockups

All previews below use sample `acme-app` data and render directly on GitHub as crisp vector SVGs:

### Live Kanban Board
<img src="docs/mockups/kanban-board-preview.svg" alt="Kanban Board Preview" width="100%" />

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
