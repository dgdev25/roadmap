# Development: testing, CI, and releases

[← Documentation index](README.md)

- [Testing](#testing)
- [Continuous integration](#continuous-integration)
- [Version policy](#version-policy)
- [Releasing a new plugin version](#releasing-a-new-plugin-version)

Working on this repository with a coding agent? [AGENTS.md](../AGENTS.md) has the conventions and checks it should follow.

## Testing

All Python suites use the standard library's `unittest`, so nothing needs installing. From the repository root:

```bash
python3 -m unittest discover -s tests -v
```

Always use `discover -s tests`: the suites import the shared helpers in `tests/_support.py`.

| Suite | What it covers |
|---|---|
| `tests/test_roadmap.py` | Unit and integration tests of the parser, runner, worktrees, HTTP server (including CSP), audits, and commits |
| `tests/test_scenarios.py` | End-to-end CLI journeys in real git repos; 250 seeded random dependency graphs (property tests of the dev-order sort); format preservation; Windows portability; a full Planner → Builder → Tester run with a deterministic fake agent inside a git worktree |
| `tests/test_skill_contract.py` | Every `roadmap.py …` command shown in SKILL.md, WORKFLOW.md, the README, and `docs/` must parse with the real CLI; prose rules (blocked needs `--reason`/`--resolve`, `Question:` lines, gate tags) are backed by code |
| `tests/test_plugin_manifest.py` | Marketplace and plugin manifests, skill frontmatter, portable paths, links; runs `claude plugin validate --strict` when `claude` is installed |
| `tests/test_install.py` | Install checks: real `claude plugin` install, upgrade, project scope, and uninstall in an isolated home; `install.sh` (copy, symlink, detection, Claude delegation, piped install, Python 3.13+ gate); `install.ps1` (Windows, and PowerShell 7 on Linux/macOS). Each install is smoke-tested by running the installed script |
| `tests/test_agent_models.py` | Model discovery with faked CLIs (for example, Codex on a fresh install with no model cache yet); the `agents` command documents every supported CLI |
| `tests/test_agent_lifecycle.py` | Opt-in, downloads real CLIs: for each agent (claude, codex, agy, grok), install the latest release, install the skill, check the CLI discovers it exactly once (also with other agents on the machine), check every flag the pipeline passes still exists, discover models, use the skill, upgrade, uninstall the skill and the CLI. No sign-in and no model calls |
| `tests/test_doctor.py` | Platform and distro detection, package-manager choice, and recommendations for macOS, Windows, and seven Linux families; Python/git/Node minimums; `--fix` confirmation behaviour |
| `tests/test_version_policy.py` | Python 3.13+ and Node.js 22+ minimums agree across the runtime guard, `doctor`, both installers, `tests/ui`, `pyproject.toml`, the CI matrices, and the docs |
| `tests/test_agent_docs.py` | AGENTS.md exists and CLAUDE.md / GEMINI.md import it |
| `tests/test_evals.py` | Structure of the LLM eval suite; every grader regex is checked against matching and non-matching tool calls; scaffolds build working repos |

The agent lifecycle suite is skipped unless you name the agents to test (`all` for every one). It installs them into a throwaway home directory, never your own:

```bash
ROADMAP_AGENT_LIFECYCLE=codex,grok python3 -m unittest discover -s tests -p test_agent_lifecycle.py -v
```

Lint with [ruff](https://docs.astral.sh/ruff/) (`pip install -r requirements-dev.txt`, then `ruff check .`).

### UI tests (Playwright)

These require Node.js 22+ (22, 24 or 26; `npm ci` refuses older versions) and Python 3.13+:

```bash
cd tests/ui && npm ci && npx playwright install --with-deps chromium && npx playwright test
```

Each test starts its own throwaway git repository and board server, then checks:
- the Kanban columns, dev-order badges and KPIs
- search, filters and theme persistence
- the By Epic and Dependency Map views
- the ticket modal: keyboard access, blocking and comments
- Auto-Start persistence, and the Agents and Audit dialogs
- `/commits` diffs and `/analytics`
- the server's security checks: Host, token, Origin, Content-Type and CSP
- an axe-core WCAG scan
- a phone-sized viewport

### Skill evals (LLM-graded)

`plugins/roadmap/evals/` holds `claude plugin eval` cases. Each one checks how an agent uses the skill:
- status mode stays read-only
- blocking goes through the script, with a reason and a resolution
- `doctor` gives advice without installing anything
- dependency order is respected
- a greenfield ROADMAP.md is planned with correct `[depends:]` links

These cases make real model calls. They run on Linux and macOS, and need `bubblewrap` and `socat` on Linux:

```bash
cd plugins/roadmap && claude plugin eval . --trust-plugin --scaffold --allow-tools "Bash(python3 *)" "Bash(git *)" Edit Write --no-publish
```

## Continuous integration

`.github/workflows/ci.yml` runs on every push and pull request, and nightly at 02:17 UTC:

- **Lint:** actionlint, ruff, byte-compilation, shell syntax, and a parse check of the embedded board JavaScript.
- **Plugin:** `claude plugin validate --strict` for the marketplace and the plugin.
- **Tests:** all Python suites on Ubuntu, macOS and Windows × Python 3.13, 3.14 and 3.15, with coverage (macOS jobs depend on the event; see below).
- **Install check:** on Ubuntu, macOS and Windows × Node.js 22, 24 and 26 (the Claude Code CLI runs on Node). It installs from the GitHub marketplace and from the local checkout, smoke-tests the installed copy, upgrades, uninstalls, and runs `install.sh` / `install.ps1` (including under Windows PowerShell 5.1).
- **UI:** the Playwright suite on Ubuntu, macOS and Windows × Node.js 22, 24 and 26.

Every action is pinned to a full commit SHA, with the release tag in a trailing comment.

`.github/workflows/agents.yml` runs the agent lifecycle suite for claude, codex, agy and grok on Ubuntu, macOS and Windows. It runs on every push and pull request, and weekly so that a new CLI release that breaks the skill is caught before users hit it.

### macOS coverage

GitHub runs at most 5 macOS jobs at once per account, and macOS runners are often short of capacity. A job that waits too long is cancelled before it starts, with the annotation "The job was not acquired by Runner of type hosted even after multiple attempts", and GitHub then shows the run as failed. Even a 3-job macOS smoke run on pull requests rarely got a runner, so both workflows choose macOS coverage by event. `.github/workflows/macos-plan.yml` makes the choice:

- **Pull requests and pushes to `main` (off):** no macOS jobs. Ubuntu and Windows still run every Python and Node version.
- **The nightly CI run (02:17 UTC), the weekly agents run, and manual runs (full):** every macOS job, so a macOS-only bug is caught within a day. To leave macOS out of a manual run, set the `macos` input to `off`.
- **The `ci:macos-full` label:** gives a pull request every macOS job. Use it for changes to installers, paths, git or process handling. The label is read when the run starts, so you can add it and re-run instead of pushing again.

Each workflow ends with a gate job, **CI result** and **Agent lifecycle result** (`.github/scripts/ci-gate.sh`). It fails if any other job failed, was cancelled or timed out, with one exception. On a pull request or a push to `main` (macOS jobs run there only with the `ci:macos-full` label), a macOS job that GitHub never started (no runner was assigned) shows as a warning and does not block. A macOS job that started and failed still blocks. In the nightly and manual full runs, every job counts, so the nightly run is the backstop for macOS coverage. Require these two checks in branch protection rather than individual matrix legs, which come and go with the plan.

`.github/workflows/retry-unstarted-jobs.yml` re-runs a run's failed jobs, at most twice, when a job never got a runner. It does not retry when a job failed after it started, or when a newer run has replaced the run.

`.github/workflows/skill-evals.yml` runs the LLM evals weekly and on demand, when an `ANTHROPIC_API_KEY` repository secret is set.

Dependabot (`.github/dependabot.yml`) keeps the GitHub Actions, the Playwright toolchain and the Python dev tools up to date. It does not update the runtime pins in `.python-version` and `.nvmrc`; see the version policy below.

## Version policy

We support the three newest Python and Node.js release lines that are still in support (not end-of-life): currently Python 3.13, 3.14 and 3.15, and Node.js 22, 24 and 26. See [Supported versions](prerequisites.md#supported-versions) for where each minimum is enforced. Single-version jobs (lint, plugin validation) use the newest line from `.python-version` and `.nvmrc`.

When a new release line ships, add it and drop the oldest in all of these places:

- `MIN_PYTHON` / `MIN_NODE` in `scripts/roadmap_pkg/doctor.py`, and `MIN_PYTHON` in `scripts/roadmap.py`
- `MIN_PYTHON_MAJOR` / `MIN_PYTHON_MINOR` in `install.sh`, and `$MinPython` in `install.ps1`
- `engines` in `tests/ui/package.json`, and `MIN_NODE_MAJOR` in `tests/ui/playwright.config.ts`
- the `python` and `node` matrices in `.github/workflows/ci.yml`
- `.python-version` and `.nvmrc`
- `target-version` in `pyproject.toml`
- the version numbers in [prerequisites.md](prerequisites.md) and [SKILL.md](../plugins/roadmap/skills/roadmap/SKILL.md)

`tests/test_version_policy.py` fails until all of them agree, and its message names the one you missed.

## Releasing a new plugin version

1. Bump `version` in both `plugins/roadmap/.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`. They must match, and `tests/test_plugin_manifest.py` checks that.
2. Merge to `main`, then tag the release (for example `v1.1.0`) so users can pin it with `claude plugin marketplace add dgdev25/roadmap#v1.1.0`.
3. Users pick it up with `claude plugin marketplace update` and `claude plugin update`; see [Upgrade](installation.md#upgrade).
