# Roadmap Skill

A standalone, zero-dependency skill for **Claude Code**, **Codex**, **AGY**, and **Grok** that turns any repository's `ROADMAP.md` into a live, dependency-sorted Kanban board with automated multi-CLI execution.

## Features

- **Live Local Kanban Board & Dependency Map** — Columns, By Epic, and interactive pan/zoom Dependency Map canvas served from a lightweight per-repo local HTTP server (`127.0.0.1:47950+`).
- **Auto-Start 3-Stage Pipeline (`Planner → Builder → Tester`)** — Auto-detects installed CLIs (`claude`, `codex`, `agy`) and lets you assign each stage via the **Agents** toolbar modal or CLI.
- **SSE Live Console** — Streams real-time, color-coded tool calls (`--output-format stream-json`), diffs, and test runs directly inside each ticket modal with search, auto-scroll, pause, and copy.
- **Git Worktree Isolation (Default ON)** — Runs each ticket in `.roadmap/worktrees/<ID>` on branch `roadmap/<id>`, keeps your main checkout clean, shares Rust `CARGO_TARGET_DIR`, and automatically merges & cleans up on `finish`.
- **Rich Completion History** — Done column sorted newest-first with dedicated **Done** tab (commit SHA, UTC timestamp, summary, and verification bullets) plus one-click copyable `#ID` deep links.
- **100% Portable** — Python 3.10+ standard library only, zero external packages, zero hardcoded paths.

## Interactive Previews & Mockups

Open any of these self-contained HTML previews locally in your browser (all populated with sample `acme-app` data):

- [`docs/mockups/kanban-board-preview.html`](docs/mockups/kanban-board-preview.html) — Full interactive Kanban board, By Epic view, Dependency Map canvas, Done deliverables tab, and copyable `#ID` deep links.
- [`docs/mockups/agent-roles-mockup.html`](docs/mockups/agent-roles-mockup.html) — **Agent Pipeline Roles** modal (`Planner → Builder → Tester`), detected CLI chips, quick presets, and CLI preview.
- [`docs/mockups/live-console-mockup.html`](docs/mockups/live-console-mockup.html) — **Live Streaming Console** with 3-stage pipeline stepper, simulated SSE stream, color-coded diffs/tool calls, filter, pause, and auto-scroll.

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
