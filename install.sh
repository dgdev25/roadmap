#!/usr/bin/env bash
set -euo pipefail

# Installer for the /roadmap skill (Linux & macOS).
#
# Claude Code: the skill ships as a plugin in this repository's plugin
# marketplace (.claude-plugin/marketplace.json). When the `claude` CLI is on
# PATH, this script registers the marketplace and installs the plugin with
# `claude plugin ...` (disable with --no-claude-plugin).
#
# Other coding CLIs (Codex, AGY/Antigravity, Grok) have no plugin marketplace.
# All three read user skills from the shared ~/.agents/skills directory, so the
# standalone skill directory (plugins/roadmap/skills/roadmap) is linked or
# copied there once. Copies that older versions of this installer put in
# ~/.codex/skills, ~/.grok/skills or ~/.gemini/antigravity-cli/skills are
# removed, because a CLI that reads two roots would list the skill twice.

SKILL_NAME="roadmap"
PLUGIN_NAME="roadmap"
MARKETPLACE_NAME="roadmap-marketplace"
SKILL_REL="plugins/roadmap/skills/roadmap"
REPO_URL="${ROADMAP_REPO_URL:-https://github.com/dgdev25/roadmap.git}"
MODE="symlink"
ACTION="install"
CUSTOM_TARGETS=""
CLAUDE_PLUGIN="auto"
PYTHON_CHECK="on"
# Oldest supported Python (the three newest in-support lines: 3.13, 3.14, 3.15).
MIN_PYTHON_MAJOR=3
MIN_PYTHON_MINOR=13

usage() {
  cat <<'EOF'
Usage: ./install.sh [OPTIONS]

Options:
  --copy              Copy skill files instead of symlinking (default: symlink)
  --uninstall         Remove the /roadmap skill (and Claude Code plugin) from detected CLIs
  --targets DIR,...   Comma-separated skill root directories to install into
                      (skips CLI auto-detection and the Claude Code plugin step)
  --no-claude-plugin  Do not run `claude plugin marketplace add` / `claude plugin install`;
                      install the skill into ~/.claude/skills instead
  --skip-python-check Install even if Python 3.13+ is not found (the skill will not run
                      until a supported Python is installed)
  -h, --help          Show this help message

Requirements: Python 3.13+ and git 2.20+. Run `roadmap.py doctor` after install for details.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --copy) MODE="copy"; shift ;;
    --uninstall) ACTION="uninstall"; shift ;;
    --targets)
      [[ $# -ge 2 && -n "$2" ]] || { echo "--targets requires a value" >&2; exit 2; }
      CUSTOM_TARGETS="$2"; shift 2 ;;
    --no-claude-plugin) CLAUDE_PLUGIN="off"; shift ;;
    --skip-python-check) PYTHON_CHECK="off"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

# Enforce the minimum Python before touching anything (uninstall never needs Python).
python_ok() {
  "$1" -c "import sys; sys.exit(0 if sys.version_info[:2] >= ($MIN_PYTHON_MAJOR, $MIN_PYTHON_MINOR) else 1)" >/dev/null 2>&1
}
PYTHON_BIN=""
for candidate in python3 python; do
  if command -v "$candidate" >/dev/null 2>&1 && python_ok "$candidate"; then
    PYTHON_BIN="$candidate"
    break
  fi
done
if [[ "$ACTION" == "install" && -z "$PYTHON_BIN" ]]; then
  found="$(python3 --version 2>&1 || python --version 2>&1 || echo 'no python3 on PATH')"
  if [[ "$PYTHON_CHECK" == "on" ]]; then
    echo "Error: Python $MIN_PYTHON_MAJOR.$MIN_PYTHON_MINOR+ is required (found: $found)." >&2
    echo "Install a supported Python (macOS: brew install python@3.15; Debian/Ubuntu: apt-get install python3;" >&2
    echo "Fedora: dnf install python3) and re-run, or pass --skip-python-check to install anyway." >&2
    exit 1
  fi
  echo "Warning: Python $MIN_PYTHON_MAJOR.$MIN_PYTHON_MINOR+ not found ($found); continuing because of --skip-python-check." >&2
fi

# Locate the repository root (local checkout, or a cached clone when piped via curl | bash)
SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

if [[ -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/$SKILL_REL/SKILL.md" && -f "$SCRIPT_DIR/$SKILL_REL/scripts/roadmap.py" ]]; then
  REPO_DIR="$SCRIPT_DIR"
else
  INSTALL_CACHE="${XDG_DATA_HOME:-$HOME/.local/share}/roadmap-skill"
  if [[ "$ACTION" == "install" ]]; then
    if [[ -d "$INSTALL_CACHE/.git" ]]; then
      git -C "$INSTALL_CACHE" pull --ff-only >/dev/null 2>&1 || true
    else
      mkdir -p "$(dirname "$INSTALL_CACHE")"
      git clone --depth 1 "$REPO_URL" "$INSTALL_CACHE"
    fi
  fi
  REPO_DIR="$INSTALL_CACHE"
fi
SRC_DIR="$REPO_DIR/$SKILL_REL"

# Decide whether Claude Code is handled through the plugin marketplace
USE_CLAUDE_PLUGIN=0
if [[ -z "$CUSTOM_TARGETS" && "$CLAUDE_PLUGIN" == "auto" ]] && command -v claude >/dev/null 2>&1; then
  USE_CLAUDE_PLUGIN=1
fi

# Discover target skill roots for all installed CLIs
declare -a TARGETS=()
add_target() {
  local dir="$1"
  for existing in "${TARGETS[@]:-}"; do
    [[ "$existing" == "$dir" ]] && return 0
  done
  TARGETS+=("$dir")
}

if [[ -n "$CUSTOM_TARGETS" ]]; then
  IFS=',' read -r -a raw_targets <<< "$CUSTOM_TARGETS"
  for t in "${raw_targets[@]}"; do
    [[ -n "$t" ]] && add_target "${t/#\~/$HOME}"
  done
else
  # Claude Code (only when not installed as a plugin)
  if [[ "$USE_CLAUDE_PLUGIN" -eq 0 ]] && { command -v claude >/dev/null 2>&1 || [[ -d "$HOME/.claude" ]]; }; then
    add_target "$HOME/.claude/skills"
  fi
  # Codex, AGY/Antigravity and Grok all read the shared ~/.agents/skills root.
  if command -v codex >/dev/null 2>&1 || command -v agy >/dev/null 2>&1 || command -v grok >/dev/null 2>&1 \
    || [[ -d "$HOME/.codex" || -d "$HOME/.agents" || -d "$HOME/.grok" || -d "$HOME/.gemini/antigravity-cli" ]]; then
    add_target "$HOME/.agents/skills"
  fi
  # Fallback if no CLI directory exists yet
  if [[ ${#TARGETS[@]} -eq 0 && "$USE_CLAUDE_PLUGIN" -eq 0 ]]; then
    add_target "$HOME/.agents/skills"
  fi
fi

# Per-CLI roots used by earlier versions of this installer. Our copy is removed
# from them on install and uninstall (auto-detect mode only).
LEGACY_ROOTS=()
if [[ -z "$CUSTOM_TARGETS" ]]; then
  LEGACY_ROOTS=("$HOME/.codex/skills" "$HOME/.grok/skills" "$HOME/.gemini/antigravity-cli/skills")
fi

same_real_dir() {
  local a="$1" b="$2"
  [[ -d "$a" && -d "$b" ]] || return 1
  local pa pb
  pa="$(cd "$a" 2>/dev/null && pwd -P)" || return 1
  pb="$(cd "$b" 2>/dev/null && pwd -P)" || return 1
  [[ "$pa" == "$pb" ]]
}

install_one() {
  local root="$1"
  local dest="$root/$SKILL_NAME"
  mkdir -p "$root"
  if [[ ! -L "$dest" ]] && same_real_dir "$dest" "$SRC_DIR"; then
    echo "  [in-place] $dest (source repository; left untouched)"
    return 0
  fi
  rm -rf "$dest"
  if [[ "$MODE" == "copy" ]]; then
    cp -R "$SRC_DIR" "$dest"
    find "$dest" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
    chmod +x "$dest/scripts/roadmap.py"
    echo "  [copied]   $dest"
  else
    ln -s "$SRC_DIR" "$dest"
    echo "  [linked]   $dest -> $SRC_DIR"
  fi
}

uninstall_one() {
  local root="$1"
  local dest="$root/$SKILL_NAME"
  if [[ ! -L "$dest" ]] && same_real_dir "$dest" "$SRC_DIR"; then
    echo "  [skip]     $dest (source repository; refusing to delete)"
    return 0
  fi
  if [[ -L "$dest" || -e "$dest" ]]; then
    rm -rf "$dest"
    echo "  [removed]  $dest"
  else
    echo "  [skip]     $dest (not installed)"
  fi
}

# Only ever delete a directory this installer created: a link to our skill, or
# a copy whose SKILL.md declares `name: roadmap`.
is_our_skill() {
  local dest="$1"
  if [[ -L "$dest" ]]; then
    [[ "$(readlink "$dest")" == "$SRC_DIR" ]] && return 0
    [[ -f "$dest/SKILL.md" ]] || return 1
  fi
  [[ -f "$dest/SKILL.md" ]] && grep -Eq '^name:[[:space:]]*roadmap[[:space:]]*$' "$dest/SKILL.md"
}

remove_legacy_one() {
  local root="$1"
  local dest="$root/$SKILL_NAME"
  [[ -L "$dest" || -e "$dest" ]] || return 0
  if [[ ! -L "$dest" ]] && same_real_dir "$dest" "$SRC_DIR"; then
    return 0
  fi
  if is_our_skill "$dest"; then
    rm -rf "$dest"
    echo "  [legacy]   removed $dest (the skill now lives in ~/.agents/skills)"
  else
    echo "  [legacy]   left $dest alone (not installed by this script)"
  fi
}

claude_plugin_install() {
  echo "  [claude]   registering marketplace $MARKETPLACE_NAME from $REPO_DIR"
  claude plugin marketplace add "$REPO_DIR"
  claude plugin install "$PLUGIN_NAME@$MARKETPLACE_NAME"
  echo "  [claude]   installed plugin $PLUGIN_NAME@$MARKETPLACE_NAME (invoke as /roadmap:roadmap)"
}

claude_plugin_uninstall() {
  claude plugin uninstall "$PLUGIN_NAME@$MARKETPLACE_NAME" >/dev/null 2>&1 \
    && echo "  [claude]   uninstalled plugin $PLUGIN_NAME@$MARKETPLACE_NAME" \
    || echo "  [claude]   plugin $PLUGIN_NAME@$MARKETPLACE_NAME not installed"
  claude plugin marketplace remove "$MARKETPLACE_NAME" >/dev/null 2>&1 \
    && echo "  [claude]   removed marketplace $MARKETPLACE_NAME" || true
}

echo "Roadmap Skill ($ACTION · mode=$MODE)"
if [[ "$USE_CLAUDE_PLUGIN" -eq 1 ]]; then
  if [[ "$ACTION" == "uninstall" ]]; then
    claude_plugin_uninstall
  else
    claude_plugin_install
  fi
fi
for root in "${TARGETS[@]:-}"; do
  [[ -n "$root" ]] || continue
  if [[ "$ACTION" == "uninstall" ]]; then
    uninstall_one "$root"
  else
    install_one "$root"
  fi
done

for root in "${LEGACY_ROOTS[@]:-}"; do
  [[ -n "$root" ]] || continue
  remove_legacy_one "$root"
done

if [[ "$ACTION" == "install" ]]; then
  if [[ -n "$PYTHON_BIN" ]]; then
    echo ""
    "$PYTHON_BIN" "$SRC_DIR/scripts/roadmap.py" doctor || true
  fi
  echo ""
  echo "Done! Invoke /roadmap in any repository, or run directly:"
  echo "  python3 \"$SRC_DIR/scripts/roadmap.py\" board --open ROADMAP.md"
fi
