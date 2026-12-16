# Architecture

[← Documentation index](README.md)

## Repository layout

```text
.claude-plugin/marketplace.json        # marketplace "roadmap-marketplace" (lists the plugin below)
plugins/roadmap/
  .claude-plugin/plugin.json           # plugin manifest (name, version, author, license)
  skills/roadmap/                      # the skill (also what install.sh / install.ps1 copy)
    SKILL.md, WORKFLOW.md              # agent instructions
    scripts/roadmap.py                 # thin CLI entrypoint
    scripts/roadmap_pkg/               # stdlib-only implementation (see below)
    scripts/*_template.html            # board, commits, and analytics UIs
    audit/                             # bundled read-only audit sub-skill
  evals/                               # LLM-graded skill evals for `claude plugin eval`
install.sh, install.ps1                # installers for Codex / AGY / Grok (+ Claude plugin delegation)
docs/                                  # this documentation, plus UI mockups
tests/                                 # Python test suites (stdlib unittest)
tests/ui/                              # Playwright UI tests
AGENTS.md                              # instructions for coding agents working on this repo
```

## Modules

There are no external packages and no database. `scripts/roadmap.py` is a thin CLI entrypoint that delegates to focused Python stdlib modules. All paths below are relative to `plugins/roadmap/skills/roadmap/`.

| Module | Responsibility |
|---|---|
| `scripts/roadmap.py` | Thin CLI entrypoint, Python version guard, and compatibility facade |
| `scripts/roadmap_pkg/parser.py` | `ROADMAP.md` parser, topological sort, and status updates |
| `scripts/roadmap_pkg/storage.py` | Atomic file writes, `.roadmap/merge.lock`, config, and history |
| `scripts/roadmap_pkg/git_ops.py` | Git worktree lifecycle, serialized merge, and opt-in auto-push |
| `scripts/roadmap_pkg/commits.py` | Live `git log` / `git show` commit listing, diff parsing, and board summary |
| `scripts/roadmap_pkg/cli_models.py` | Installed CLI detection, dynamic model discovery, and command builders |
| `scripts/roadmap_pkg/runner.py` | Multi-stage ticket pipeline, comments, mockups, approval gates, and the detached board server |
| `scripts/roadmap_pkg/audit.py` | Standalone read-only audit runner, markdown parser, and ROADMAP importer |
| `scripts/roadmap_pkg/backlog_ops.py` | Dependency resequencing, stale-ticket detection, and LLM ticket enrichment |
| `scripts/roadmap_pkg/server.py` | Local Kanban + SSE + `/commits` + `/analytics` HTTP server |
| `scripts/roadmap_pkg/analytics.py` | Velocity, burndown, epic, and churn analytics for `/analytics` |
| `scripts/roadmap_pkg/doctor.py` | Prerequisite detection and OS-aware install recommendations |
| `scripts/board_template.html`, `commits_template.html`, `analytics_template.html` | Self-contained UI templates |

## State

| Location | What lives there |
|---|---|
| `ROADMAP.md` | The source of truth: tickets, status markers, `[depends:]` links, completion notes |
| `.roadmap/` (git-ignored, per repo) | `board.html`, `server.json` (the running board server), `history.json`, `runs/` (logs and run status), `worktrees/<ID>` checkouts, `merge.lock` |
| User state directory, outside the repo: `$ROADMAP_STATE_DIR` or `$XDG_STATE_HOME`, else `~/.local/state`, then `roadmap/<hash of the ROADMAP.md path>/` | `config.json` (agent roles, toggles), plans, approval feedback, and ticket comments. These are kept out of the working tree so a repository's contents can't change them |

## Local server security

The board server binds to `127.0.0.1` only. Every request must carry an allowed loopback `Host` header, which blocks DNS rebinding. Every `POST` must also:
- use `Content-Type: application/json`
- carry the per-session `X-Roadmap-Token` that is embedded in the served page
- come from the board's own origin: a cross-origin `Origin` or a cross-site `Sec-Fetch-Site` is rejected

Every HTML response sends a Content-Security-Policy:
- The board, `/commits` and `/analytics` pages allow only their own inline `<script>`/`<style>`, using a fresh nonce on each response.
- The audit report is allowed by hashes of its own inline blocks.
- Anything else falls back to `default-src 'none'`.
