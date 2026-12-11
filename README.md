# Roadmap Skill

[![CI](https://github.com/pacphi/roadmap/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/pacphi/roadmap/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A zero-dependency skill that turns any repository's `ROADMAP.md` into a live, dependency-sorted Kanban board. It runs tickets in parallel across several coding CLIs, and includes a built-in codebase auditor and a workspace for reviewing each run's git commits. It is delivered as a **Claude Code plugin marketplace** and can also be installed into **Codex**, **AGY** and **Grok**.

<img src="docs/mockups/kanban-board-preview.svg" alt="Kanban board preview" width="100%" />

## Highlights

- **Live Kanban board and dependency map**, served locally from `ROADMAP.md` and Git, with no database.
- **Dependency-aware dev order**: `[depends: ID]` links are sorted topologically, so the next Ready ticket is always obvious.
- **Auto-Start pipeline** (`Planner → Builder → Tester`) using any mix of `claude`, `codex`, `agy` and `grok`, with up to 4 tickets in parallel in isolated git worktrees.
- **Run Commits (`/commits`)** and **Analytics (`/analytics`)** workspaces, plus a read-only **Audit Repo** that turns findings into tickets.
- **Python 3.13+ standard library only**, with a `doctor` command that tells you exactly what to install on macOS, Linux or Windows.

See [Features](docs/features.md) for the full tour and animated previews.

## Quick start

In Claude Code:

```text
/plugin marketplace add pacphi/roadmap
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

`/roadmap` was created by [Lyle De Groot](https://github.com/dgdev25). This repository is a fork of the original project, [dgdev25/roadmap](https://github.com/dgdev25/roadmap), which it extends with plugin-marketplace packaging, cross-platform installers, `doctor`, and the test and CI suites.

## License

[MIT](LICENSE), © 2026 Lyle De Groot ([dgdev25](https://github.com/dgdev25)).
