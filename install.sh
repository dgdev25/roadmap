#!/usr/bin/env bash
set -euo pipefail

# Standalone installer for the /roadmap skill.
# Auto-detects installed coding CLIs (Claude Code, Codex, AGY/Agents, Grok)
# and installs the skill into each detected CLI's skills directory.

SKILL_NAME="roadmap"
REPO_URL="${ROADMAP_REPO_URL:-https://github.com/dgdev25/roadmap.git}"
MODE="symlink"
ACTION="install"
CUSTOM_TARGETS=""

usage() {
  cat <<'EOF'
Usage: ./install.sh [OPTIONS]

Options:
  --copy              Copy skill files instead of symlinking (default: symlink)
  --uninstall         Remove installed /roadmap skill links/copies from detected CLIs
  --targets DIR,...   Comma-separated skill root directories to install into
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --copy) MODE="copy"; shift ;;
    --uninstall) ACTION="uninstall"; shift ;;
    --targets) CUSTOM_TARGETS="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

# Locate source directory (local checkout or clone when piped via curl | bash)
SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

if [[ -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/SKILL.md" && -f "$SCRIPT_DIR/scripts/roadmap.py" ]]; then
  SRC_DIR="$SCRIPT_DIR"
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
  SRC_DIR="$INSTALL_CACHE"
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "Warning: python3 was not found on PATH. Python 3.10+ is required to run scripts/roadmap.py." >&2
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
  # Claude Code
  if command -v claude >/dev/null 2>&1 || [[ -d "$HOME/.claude" ]]; then
    add_target "$HOME/.claude/skills"
  fi
  # OpenAI Codex CLI
  if command -v codex >/dev/null 2>&1 || [[ -d "$HOME/.codex" ]]; then
    add_target "$HOME/.codex/skills"
  fi
  # AGY / universal ~/.agents
  if command -v agy >/dev/null 2>&1 || [[ -d "$HOME/.agents" ]]; then
    add_target "$HOME/.agents/skills"
  fi
  if [[ -d "$HOME/.gemini/antigravity-cli" ]]; then
    add_target "$HOME/.gemini/antigravity-cli/skills"
  fi
  # Grok CLI
  if command -v grok >/dev/null 2>&1 || [[ -d "$HOME/.grok" ]]; then
    add_target "$HOME/.grok/skills"
  fi
  # Fallback if no CLI directory exists yet
  if [[ ${#TARGETS[@]} -eq 0 ]]; then
    add_target "$HOME/.agents/skills"
  fi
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
    mkdir -p "$dest/scripts"
    cp "$SRC_DIR/SKILL.md" "$dest/SKILL.md"
    cp "$SRC_DIR/WORKFLOW.md" "$dest/WORKFLOW.md"
    cp "$SRC_DIR/scripts/roadmap.py" "$dest/scripts/roadmap.py"
    cp "$SRC_DIR/scripts/board_template.html" "$dest/scripts/board_template.html"
    if [[ -f "$SRC_DIR/scripts/commits_template.html" ]]; then
      cp "$SRC_DIR/scripts/commits_template.html" "$dest/scripts/commits_template.html"
    fi
    if [[ -f "$SRC_DIR/scripts/analytics_template.html" ]]; then
      cp "$SRC_DIR/scripts/analytics_template.html" "$dest/scripts/analytics_template.html"
    fi
    if [[ -d "$SRC_DIR/scripts/roadmap_pkg" ]]; then
      cp -R "$SRC_DIR/scripts/roadmap_pkg" "$dest/scripts/roadmap_pkg"
      rm -rf "$dest/scripts/roadmap_pkg/__pycache__"
    fi
    if [[ -d "$SRC_DIR/audit" ]]; then
      cp -R "$SRC_DIR/audit" "$dest/audit"
    fi
    chmod +x "$dest/scripts/roadmap.py"
    echo "  [copied]  $dest"
  else
    ln -s "$SRC_DIR" "$dest"
    echo "  [linked]  $dest -> $SRC_DIR"
  fi
}

uninstall_one() {
  local root="$1"
  local dest="$root/$SKILL_NAME"
  if [[ ! -L "$dest" ]] && same_real_dir "$dest" "$SRC_DIR"; then
    echo "  [skip]    $dest (source repository; refusing to delete)"
    return 0
  fi
  if [[ -L "$dest" || -e "$dest" ]]; then
    rm -rf "$dest"
    echo "  [removed] $dest"
  else
    echo "  [skip]    $dest (not installed)"
  fi
}

echo "Roadmap Skill ($ACTION · mode=$MODE)"
for root in "${TARGETS[@]}"; do
  if [[ "$ACTION" == "uninstall" ]]; then
    uninstall_one "$root"
  else
    install_one "$root"
  fi
done

if [[ "$ACTION" == "install" ]]; then
  echo ""
  echo "Done! Invoke /roadmap in any repository, or run directly:"
  echo "  python3 \"$SRC_DIR/scripts/roadmap.py\" board --open ROADMAP.md"
fi
