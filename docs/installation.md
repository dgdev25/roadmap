# Install, upgrade, and uninstall

[← Documentation index](README.md)

- [Install](#install)
  - [Claude Code (plugin marketplace, recommended)](#claude-code-plugin-marketplace-recommended)
  - [Codex, AGY / Antigravity, and Grok (script installers)](#codex-agy--antigravity-and-grok-script-installers)
- [Upgrade](#upgrade)
- [Uninstall](#uninstall)

Before you start, check that the machine has the [prerequisites](prerequisites.md): Python 3.13+ and git 2.20+.

## Install

### Claude Code (plugin marketplace, recommended)

This repository is a Claude Code **plugin marketplace** (`roadmap-marketplace`) that publishes one plugin, `roadmap`.

**Inside Claude Code:**

```text
/plugin marketplace add dgdev25/roadmap
/plugin install roadmap@roadmap-marketplace
```

Then run `/reload-plugins` (or restart Claude Code). The skill is available as `/roadmap:roadmap`. Plugin skills are namespaced as `/<plugin>:<skill>`, and Claude also picks the skill automatically when you ask about your roadmap.

**From a terminal (Linux, macOS, Windows):**

```bash
claude plugin marketplace add dgdev25/roadmap
```

```bash
claude plugin install roadmap@roadmap-marketplace
```

Options:

- **Scope:** `--scope user` (the default) installs for you in every project. `--scope project` records the plugin in the repo's `.claude/settings.json`, so teammates are prompted to install it. `--scope local` applies to this checkout only.
- **A specific branch or tag:** `claude plugin marketplace add dgdev25/roadmap#v1.0.0`.
- **A local clone (for development):** `claude plugin marketplace add ./path/to/roadmap`.

Verify:

```bash
claude plugin list
```

### Codex, AGY / Antigravity, and Grok (script installers)

These CLIs have no plugin marketplace, but all three read user skills from the shared `~/.agents/skills` directory. When the installers detect any of them, they copy (or symlink) the standalone skill directory, `plugins/roadmap/skills/roadmap`, there once.

Earlier versions of the installers also put copies in `~/.codex/skills`, `~/.grok/skills` and `~/.gemini/antigravity-cli/skills`. A CLI that reads two of those roots then listed `/roadmap` twice. Installing or uninstalling now removes those old copies, but only when their `SKILL.md` says `name: roadmap`; any other skill in those folders is left alone.

If the `claude` CLI is on your PATH, the installers also register the marketplace and install the plugin for Claude Code. Pass `--no-claude-plugin` / `-NoClaudePlugin` to copy the skill into `~/.claude/skills` instead.

**Linux & macOS:**

```bash
git clone https://github.com/dgdev25/roadmap.git
```

```bash
cd roadmap && ./install.sh
```

**Windows (PowerShell 7 or Windows PowerShell 5.1):**

```powershell
git clone https://github.com/dgdev25/roadmap.git
cd roadmap
.\install.ps1
```

Installer options:

| | Linux / macOS (`install.sh`) | Windows (`install.ps1`) |
|---|---|---|
| Copy instead of symlink | `--copy` | always copies |
| Install into specific skill roots only | `--targets DIR1,DIR2` | `-Targets "DIR1,DIR2"` |
| Skip the Claude Code plugin step | `--no-claude-plugin` | `-NoClaudePlugin` |
| Install even without Python 3.13+ | `--skip-python-check` | `-SkipPythonCheck` |
| Uninstall | `--uninstall` | `-Uninstall` |

Both installers stop before changing anything if Python 3.13+ is not on your PATH (see [Supported versions](prerequisites.md#supported-versions)). They finish by running `roadmap.py doctor`, so you can see right away whether anything else is missing.

## Upgrade

### Claude Code plugin

Refresh the marketplace, then update the plugin:

```bash
claude plugin marketplace update roadmap-marketplace
```

```bash
claude plugin update roadmap@roadmap-marketplace
```

Restart Claude Code (or run `/reload-plugins`) to load the new version.

You can do the same inside Claude Code: `/plugin` → **Marketplaces** → `roadmap-marketplace` → **Update**. Turn on auto-update for the marketplace there if you want new releases picked up at startup.

Upgrades don't affect your boards. Per-repo state lives in each repository's `.roadmap/` directory, and settings live in your user state directory, never inside the plugin's install folder.

### Codex, AGY, Grok

- **Symlink installs** (the default on Linux/macOS) follow your clone, so `git pull` in the clone is the whole upgrade.
- **Copy installs** (`--copy`, and always on Windows): run `git pull`, then run the installer again (`./install.sh --copy` or `.\install.ps1`). It replaces the old copy.
- Either way, run the installer once after upgrading from a version that used per-CLI folders. That moves the skill to `~/.agents/skills` and removes the duplicate listings.

## Uninstall

### Claude Code plugin

```bash
claude plugin uninstall roadmap@roadmap-marketplace
```

To also remove the marketplace:

```bash
claude plugin marketplace remove roadmap-marketplace
```

Inside Claude Code, the equivalents are `/plugin uninstall roadmap@roadmap-marketplace` and `/plugin marketplace remove roadmap-marketplace`. If you installed with `--scope project`, add `--scope project` to the uninstall command, or remove the entry from `.claude/settings.json`.

### Codex, AGY, Grok (and the Claude Code plugin, if the installer added it)

```bash
./install.sh --uninstall
```

```powershell
.\install.ps1 -Uninstall
```

The installers never delete the source clone. To remove all traces from a project, delete its `.roadmap/` directory (it is git-ignored automatically).
