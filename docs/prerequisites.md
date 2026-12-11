# Prerequisites, supported versions, and `doctor`

[← Documentation index](README.md)

The skill needs **Python 3.13+** and **git 2.20+**. Auto-Start, Run Ticket and Audit Repo also need at least one agent CLI (`claude`, `codex`, `agy` or `grok`).

## Supported versions

We support the three newest Python and Node.js release lines that are still in upstream support (not end-of-life). The minimums are enforced, not just recommended:

| Runtime | Supported | Minimum | Needed for |
|---|---|---|---|
| Python | 3.13, 3.14, 3.15 | **Python 3.13+** | Running the skill (`roadmap.py`) and the Python test suites |
| git | 2.20 or newer | git 2.20+ | Worktrees, history, and the commits view |
| Node.js | 22, 24, 26 | **Node.js 22+** | Optional: installing agent CLIs with npm, the Claude Code CLI, and the Playwright UI tests |

Where each minimum is enforced:

| Check | What happens below the minimum | Override |
|---|---|---|
| `roadmap.py` runtime guard | Every command except `doctor` exits with code 1 and prints `requires Python 3.13+ (found X.Y.Z)`, before reading any file | `ROADMAP_SKIP_PYTHON_CHECK=1` (unsupported; for experiments only) |
| `roadmap.py doctor` | Reports Python, git or Node below the minimum as a failed check and prints the upgrade command for your package manager. Exits 1 if Python or git is too old | — |
| `install.sh` | Stops with exit code 1, before cloning or copying anything, if no `python3`/`python` 3.13+ is on `PATH`. Uninstall never checks | `--skip-python-check` |
| `install.ps1` | Same check, trying `python`, `python3` and `py -3`; the Microsoft Store `python` placeholder is detected and skipped | `-SkipPythonCheck` |
| `tests/ui` (`npm ci`) | `engines: {"node": ">=22"}` with `engine-strict=true` in `tests/ui/.npmrc` makes npm fail with `EBADENGINE` | — |
| `tests/ui/playwright.config.ts` | Throws before any test runs on Node < 22 (covers `npx playwright test` without `npm ci`) | — |
| CI | Tests run on Python 3.13, 3.14 and 3.15; install and UI jobs run on Node.js 22, 24 and 26; all on Ubuntu, macOS and Windows | — |

To raise a minimum, see [Development → Version policy](development.md#version-policy).

## `doctor`

Check a machine with:

```bash
python3 plugins/roadmap/skills/roadmap/scripts/roadmap.py doctor
```

`doctor` detects the operating system (and Linux distribution) and its package manager. It then checks each prerequisite and prints the exact commands to install whatever is missing:

| Platform | Package manager used |
|---|---|
| macOS | Homebrew (prints the Homebrew bootstrap command if `brew` is missing) |
| Debian, Ubuntu, Mint | apt |
| Fedora, RHEL, Rocky, Alma, Amazon Linux | dnf (falls back to yum) |
| Arch, Manjaro | pacman |
| openSUSE, SLES | zypper |
| Alpine | apk |
| Windows | WinGet, then Scoop, then Chocolatey |

Agent CLIs are installed with their official installers or with npm (for example `npm install -g @anthropic-ai/claude-code`).

Flags:

| Flag | Effect |
|---|---|
| `--json` | Machine-readable output |
| `--fix` | Runs the recommended package-manager commands. It asks before each one, and skips everything when there is no terminal |
| `--fix --yes` | Runs them without prompting |

`doctor` never runs `curl | bash` bootstrap scripts for you, and it uses `sudo` on Linux. In Claude Code you can simply ask "check whether I have everything /roadmap needs".
