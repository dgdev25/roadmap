# AGENTS.md

Instructions for coding agents (Claude Code, Codex, Gemini CLI, and others) working **on** this repository. For how to **use** the skill, read [README.md](README.md) and [docs/](docs/README.md).

## What this repository is

- A Claude Code **plugin marketplace**: `.claude-plugin/marketplace.json` → `plugins/roadmap/`.
- It publishes one plugin, `roadmap`, whose skill is in `plugins/roadmap/skills/roadmap/`. That skill turns a repo's `ROADMAP.md` into a local Kanban board and an agent pipeline.
- The same skill directory is copied into Codex, AGY and Grok by `install.sh` and `install.ps1`.

## Layout

| Path | Notes |
|---|---|
| `plugins/roadmap/skills/roadmap/SKILL.md`, `WORKFLOW.md` | What the agent using the skill is told to do. Every `roadmap.py ...` command in them must parse with the real CLI |
| `plugins/roadmap/skills/roadmap/scripts/roadmap.py` | Thin CLI entrypoint plus a facade that re-exports `roadmap_pkg`. Tests import functions through it |
| `plugins/roadmap/skills/roadmap/scripts/roadmap_pkg/` | The implementation: `parser`, `storage`, `git_ops`, `runner`, `server`, `audit`, `backlog_ops`, `analytics`, `commits`, `cli_models`, `doctor` |
| `plugins/roadmap/skills/roadmap/scripts/*_template.html` | Self-contained board, commits and analytics UIs, each with one inline `<script>` and one inline `<style>` |
| `plugins/roadmap/skills/roadmap/audit/` | Bundled read-only audit sub-skill |
| `plugins/roadmap/evals/` | `claude plugin eval` cases (they make real model calls) |
| `tests/`, `tests/ui/` | stdlib `unittest` suites, and the Playwright UI suite |
| `docs/` | User and contributor documentation. The README is a short landing page that links here |

## Commands

Run these from the repository root.

```bash
python3 -m unittest discover -s tests          # all Python suites (always use discover -s tests)
python3 -m unittest discover -s tests -p "test_scenarios.py"   # one suite
ruff check .                                   # lint (pip install -r requirements-dev.txt)
cd tests/ui && npm ci && npx playwright test   # UI suite; needs Node 22+ and a Chromium
claude plugin validate . && claude plugin validate plugins/roadmap --strict
```

- Run the Python suites and `ruff check .` before every commit.
- Run the Playwright suite whenever you touch `server.py`, a template, or anything the board fetches.
- The skill-contract test parses the docs, so run the Python suites after editing SKILL.md, WORKFLOW.md or `docs/`.

## Hard rules

1. **The skill is stdlib only.** No third-party imports anywhere under `plugins/`. Dev tooling (ruff, coverage, Playwright) stays in `requirements-dev.txt` and `tests/ui/package.json`.
2. **Python 3.13+.** You may use 3.13 features, but nothing newer. The minimum is enforced in several places, and `tests/test_version_policy.py` keeps them in sync. To change a supported version, follow [docs/development.md#version-policy](docs/development.md#version-policy). Never change just one place.
3. **Windows is a first-class target.** CI runs every suite on Windows. In practice:
   - Build paths with `pathlib`. Repo-relative paths shown in the UI or returned from the API use `.as_posix()`.
   - Don't use platform-specific `strftime` codes (`%-d`, `%e`); format the number yourself.
   - Give every long-lived `subprocess.Popen` an explicit `cwd`, usually the repo root. Windows can't delete a directory that is some process's working directory, and agents run `finish` from inside ticket worktrees.
   - After `git worktree remove`, don't assume the directory is gone. On Windows git can unregister the worktree and delete its files but leave an empty directory behind. `runner._reap_finished_worktree` cleans that up, and it never deletes files.
   - Split user-supplied command lines with `cli_models.split_command_line`, not `shlex.split` directly.
   - Open text files with `encoding="utf-8"`.
4. **Don't weaken the local server's security.** Keep the loopback `Host` check, the session token, the Origin, `Sec-Fetch-Site` and Content-Type checks, and the CSP:
   - Pages get a per-response nonce for their single inline `<script>`/`<style>`.
   - Don't add inline event handlers (`onclick=`), extra inline `<script>` blocks, `eval`, or external origins to the templates. Wire events in the existing script.
   - `style="..."` attributes are allowed.
5. **`ROADMAP.md` edits must be minimal and byte-stable.** The parser preserves formatting. A status change touches only that ticket's line or heading marker, and round trips must not reformat the file. Use `set_item_status`, not ad-hoc regex edits.
6. **Writes go through `storage.write_text_atomic`**, and anything that changes `ROADMAP.md` or merges a worktree must hold `roadmap_lock` / `merge.lock`.
7. **Settings and approvals live in the user state directory** (`storage.user_state_dir_for`), never in the repo. That keeps a cloned repository from pre-approving its own plans.
8. **`install.ps1` must stay ASCII.** It is saved with a UTF-8 BOM for Windows PowerShell 5.1. `install.sh` and `install.ps1` must keep the same identifiers and options; `InstallerParityTests` checks this.
9. **Plugin versions move together.** `plugins/roadmap/.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json` must have the same `version` and the same description.
10. **No `CLAUDE.md` inside `plugins/roadmap/`.** It would never be loaded from there. Agent instructions for the skill belong in SKILL.md and WORKFLOW.md.

## Testing conventions

- **Shared helpers:** `tests/_support.py` (paths, `init_git_repo`, `commit_all`). `RoadmapCli` gives each test a temp git repo and an isolated `ROADMAP_STATE_DIR`. Always call `close()`: `status` and `board` start a detached server, and `close()` stops it.
- **Agent pipelines:** test them with `tests/fixtures/fake_agent.py`, which you select with `ROADMAP_AGENT_CMD`. Never call a real agent CLI from a unit test.
- **Reproduce first:** when you fix a bug, add a test that fails without the fix. Platform-specific behaviour should be testable on every OS, for example by passing a `posix=` flag instead of reading `os.name`.
- **No shortcuts:** don't skip, disable or loosen a failing test to get CI green. Find the root cause.
- **CI actions:** pin each one by full commit SHA with the release tag in a comment (`uses: org/action@<sha> # vX.Y.Z`), then run `actionlint`.

## Documentation

- **Where docs live:** user-facing docs go in `docs/<topic>.md`. Keep `README.md` short (badges, highlights, quick start, links), and add new pages to `docs/README.md`.
- **Docs are tested:**
  - Commands shown in backticks or code blocks must parse.
  - Relative links must resolve.
  - The supported CLIs (`claude`, `codex`, `agy`, `grok`) must appear in the README.
  - The version minimums must match the code.
- **When behaviour changes,** update SKILL.md or WORKFLOW.md in the same change. That is what agents using the skill read.

## Commits and pull requests

- **Authorship is the human maintainer's.** Commit as the maintainer's configured git identity. Never set an AI tool or vendor as author or committer (for example `Claude <noreply@anthropic.com>`).
- **No AI attribution anywhere in history.** That rules out `Co-Authored-By:` lines naming an AI model, session links such as `Claude-Session:` or claude.ai/code URLs, and "Generated with ..." footers. It applies to commit messages and PR descriptions, even if your tooling adds these lines by default. Naming a supported CLI in the content is fine (for example `fix(claude): ...`).
- Use Conventional Commit subjects, as in the history: `feat(scope): ...`, `fix(scope): ...`, `docs: ...`, `test: ...`, `ci: ...`.
- One logical change per commit, with a body that says why.
- PRs target `main`. CI must be green on Ubuntu and Windows. PRs and pushes to `main` run no macOS jobs unless the PR has the `ci:macos-full` label; every macOS job that runs must pass, but one that GitHub never started (no runner was assigned) does not block a PR or a push to `main`. The nightly full macOS run must be green. See [docs/development.md](docs/development.md#macos-coverage).
