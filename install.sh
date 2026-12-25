#!/usr/bin/env bash
#
# Snowflake AI Kit — Installer
#
# Installs Snowflake CLI (snow) and Cortex Code CLI (cortex).
# Optionally installs Claude Code CLI and/or OpenAI Codex CLI,
# then verifies your Snowflake connection.
#
# Usage:
#   bash install.sh
#   bash install.sh --check
#   bash install.sh --with-claude --with-codex
#   bash install.sh --include-aim
#

set -e

# Colors
G='\033[0;32m' Y='\033[1;33m' R='\033[0;31m' B='\033[1m' N='\033[0m'

TROUBLESHOOT="https://github.com/Snowflake-Labs/snowflake-ai-kit#troubleshooting"

msg()  { echo -e "  $*"; }
ok()   { echo -e "  ${G}✓${N} $*"; }
warn() { echo -e "  ${Y}!${N} $*"; }
die()  { echo -e "  ${R}✗${N} $*" >&2; exit 1; }
step() { echo -e "\n${B}$*${N}"; }

# ─── Prereq checks ─────────────────────────────────────────

check_cmd() {
  command -v "$1" &>/dev/null
}

check_snowflake_auth() {
  if [[ -f "$HOME/.snowflake/connections.toml" ]]; then
    ok "Snowflake config found (~/.snowflake/connections.toml)"
    return 0
  elif [[ -f "$HOME/.snowflake/config.toml" ]]; then
    ok "Snowflake config found (~/.snowflake/config.toml)"
    return 0
  elif [[ -n "$SNOWFLAKE_HOST" ]] || [[ -n "$SNOWFLAKE_ACCOUNT" ]]; then
    ok "Snowflake config found (environment variables)"
    return 0
  else
    warn "No Snowflake connection configured."
    msg "  Set one up (shared by both snow and cortex CLIs):"
    msg "    snow connection add"
    msg "  Docs: https://docs.snowflake.com/en/developer-guide/snowflake-cli/connecting/specify-credentials"
    return 1
  fi
}

# ─── CLI installers ──────────────────────────────────────────

install_snowflake_cli() {
  if check_cmd snow; then
    ok "Snowflake CLI (snow) already installed"
    return 0
  fi

  msg "Installing Snowflake CLI..."
  if check_cmd pipx; then
    pipx install snowflake-cli && ok "Snowflake CLI installed via pipx" && return 0
  fi
  if check_cmd pip3; then
    pip3 install snowflake-cli && ok "Snowflake CLI installed via pip3" && return 0
  fi
  if check_cmd pip; then
    pip install snowflake-cli && ok "Snowflake CLI installed via pip" && return 0
  fi
  if check_cmd brew; then
    brew tap snowflakedb/snowflake-cli && brew install snowflake-cli && ok "Snowflake CLI installed via brew" && return 0
  fi
  die "Could not install Snowflake CLI. See $TROUBLESHOOT"
}

install_cortex_code_cli() {
  if check_cmd cortex; then
    ok "Cortex Code CLI (cortex) already installed"
    return 0
  fi

  msg "Installing Cortex Code CLI..."
  local rc=0
  curl -LsS https://ai.snowflake.com/static/cc-scripts/install.sh | sh || rc=$?
  # Above 128 means a signal, such as Ctrl-C. macOS bash 3.2 would carry on.
  if [[ $rc -gt 128 ]]; then
    warn "Cortex Code CLI install was interrupted."
    exit "$rc"
  fi
  # Other exit statuses aren't reliable: the pipe hides a failed download, and the script can fail
  # at its PATH question after installing. Check that cortex runs instead. A function finds it
  # for the rest of this script without changing PATH, which other CLIs are detected on.
  local on_path=true
  if ! check_cmd cortex && [[ -x "$HOME/.local/bin/cortex" ]]; then
    on_path=false
    cortex() { "$HOME/.local/bin/cortex" "$@"; }
  fi
  msg "Checking that Cortex Code CLI starts..."
  if cortex --version </dev/null &>/dev/null; then
    ok "Cortex Code CLI installed"
    if ! $on_path; then
      warn "cortex is in ~/.local/bin, which is not on this terminal's PATH. Open a new terminal."
      msg "  If it still isn't found, add this to your shell profile: export PATH=\"\$HOME/.local/bin:\$PATH\""
    fi
    return 0
  fi
  die "Could not install Cortex Code CLI. See $TROUBLESHOOT"
}

# Snowflake AIM for Data Warehouses (database migrations), a Cortex Code plugin.
# Same source Cortex Code's own migration-guide skill installs. AIM updates itself
# (plugin and scai) to its release channel each session.
AIM_SOURCE="https://github.com/Snowflake-Labs/cortex-code-migrations/tree/main/plugin"

aim_installed() {
  cortex plugin list 2>/dev/null | grep -q "snowflake-migration"
}

# AIM installs SnowConvert AI (scai) from its SessionStart hook, which headless Cortex
# sessions (the plugin's stream-json mode) don't run. Run the same script directly.
install_aim_dependencies() {
  local deps="$HOME/.snowflake/cortex/plugins/snowflake-migration/hooks/install-dependencies.sh"
  msg "Installing SnowConvert AI (scai) for the Snowflake AIM plugin..."
  if [[ -f "$deps" ]] && bash "$deps" </dev/null >/dev/null 2>&1; then
    ok "SnowConvert AI (scai) installed"
    msg "  Its terms and source drivers are set up the first time you start a migration."
    return 0
  fi
  warn "Could not install SnowConvert AI (scai). The AIM plugin is installed."
  msg "  Retry: bash $deps"
  return 0
}

# Never fails the run: Cortex Code stays usable if AIM can't be installed.
install_aim_plugin() {
  if aim_installed; then
    ok "Snowflake AIM plugin already installed"
  else
    msg "Installing Snowflake AIM plugin (database migrations)..."
    if ! cortex plugin install "$AIM_SOURCE" </dev/null; then
      warn "Could not install the Snowflake AIM plugin. Cortex Code is still installed."
      msg "  Retry: cortex plugin install $AIM_SOURCE"
      return 0
    fi
    ok "Snowflake AIM plugin installed"
  fi
  check_cmd scai || [[ -x "$HOME/.local/bin/scai" ]] || install_aim_dependencies
}

install_claude_code_cli() {
  if check_cmd claude; then
    ok "Claude Code CLI (claude) already installed"
    return 0
  fi

  msg "Installing Claude Code CLI..."
  if check_cmd npm; then
    npm install -g @anthropic-ai/claude-code 2>/dev/null && ok "Claude Code CLI installed via npm" && return 0
  fi
  warn "Could not install Claude Code CLI (requires Node.js + npm)."
  msg "  Install manually: npm install -g @anthropic-ai/claude-code"
  return 1
}

install_codex_cli() {
  if check_cmd codex; then
    ok "OpenAI Codex CLI (codex) already installed"
    return 0
  fi

  msg "Installing OpenAI Codex CLI..."
  if check_cmd npm; then
    npm install -g @openai/codex 2>/dev/null && ok "OpenAI Codex CLI installed via npm" && return 0
  fi
  warn "Could not install OpenAI Codex CLI (requires Node.js + npm)."
  msg "  Install manually: npm install -g @openai/codex"
  return 1
}

# ─── Parse arguments ────────────────────────────────────────

CHECK_ONLY=false
WITH_CLAUDE=false
WITH_CODEX=false
INCLUDE_AIM=false

while [ $# -gt 0 ]; do
  case $1 in
    --check|-c)
      CHECK_ONLY=true
      shift
      ;;
    --with-claude)
      WITH_CLAUDE=true
      shift
      ;;
    --with-codex)
      WITH_CODEX=true
      shift
      ;;
    --include-aim)
      INCLUDE_AIM=true
      shift
      ;;
    --help|-h)
      echo "Snowflake AI Kit — Installer"
      echo ""
      echo "Installs Snowflake CLI (snow) and Cortex Code CLI (cortex)."
      echo "Optionally installs Claude Code CLI and/or OpenAI Codex CLI."
      echo ""
      echo "Usage: install.sh [OPTIONS]"
      echo ""
      echo "Options:"
      echo "  --check, -c      Check installation status without installing"
      echo "  --with-claude    Also install Claude Code CLI"
      echo "  --with-codex     Also install OpenAI Codex CLI"
      echo "  --include-aim    Also install the Snowflake AIM plugin for database migrations"
      echo "  --help, -h       Show this help"
      exit 0
      ;;
    *)
      die "Unknown option: $1 (use --help)"
      ;;
  esac
done

# ─── Execute ────────────────────────────────────────────────

echo ""
echo -e "${B}Snowflake AI Kit — Installer${N}"
echo "──────────────────────────────"
echo ""

if $CHECK_ONLY; then
  step "Checking installation status..."
  check_cmd snow   && ok "Snowflake CLI (snow) installed"        || warn "Snowflake CLI (snow) not found"
  check_cmd cortex && ok "Cortex Code CLI (cortex) installed"    || warn "Cortex Code CLI (cortex) not found"
  check_cmd claude && ok "Claude Code CLI (claude) installed"    || warn "Claude Code CLI (claude) not found"
  check_cmd codex  && ok "OpenAI Codex CLI (codex) installed"    || warn "OpenAI Codex CLI (codex) not found"
  if $INCLUDE_AIM; then
    check_cmd cortex && aim_installed && ok "Snowflake AIM plugin installed" || warn "Snowflake AIM plugin not found"
  fi
  check_snowflake_auth || true
  echo ""
  exit 0
fi

step "Installing core CLIs..."
# pip exits 1 on Ctrl-C, like any other failure. Stop then instead of trying the next tool.
trap 'exit 130' INT
install_snowflake_cli
trap - INT
install_cortex_code_cli

if $INCLUDE_AIM; then
  step "Installing Snowflake AIM plugin..."
  install_aim_plugin
fi

# Optional: Claude Code CLI
if $WITH_CLAUDE || check_cmd claude; then
  step "Installing Claude Code CLI..."
  install_claude_code_cli || true
fi

# Optional: OpenAI Codex CLI
if $WITH_CODEX || check_cmd codex; then
  step "Installing OpenAI Codex CLI..."
  install_codex_cli || true
fi

# Plugin setup: add marketplace sources if the agent CLIs are present
step "Setting up plugins..."

if check_cmd codex; then
  if codex plugin marketplace list 2>/dev/null | grep -q "snowflake-ai-kit"; then
    ok "Codex marketplace already configured"
  else
    codex plugin marketplace add Snowflake-Labs/snowflake-ai-kit 2>/dev/null \
      && ok "Codex marketplace added (Snowflake-Labs/snowflake-ai-kit)" \
      || warn "Could not add Codex marketplace. Run: codex plugin marketplace add Snowflake-Labs/snowflake-ai-kit"
  fi
  if codex plugin list 2>/dev/null | grep -Eq '^[[:space:]]*snowflake-cortex-code@snowflake-ai-kit[[:space:]]+installed([,[:space:]]|$)'; then
    ok "Codex plugin already installed"
  else
    codex plugin add snowflake-cortex-code@snowflake-ai-kit 2>/dev/null \
      && ok "Codex plugin installed (snowflake-cortex-code)" \
      || warn "Could not install Codex plugin. Run: codex plugin add snowflake-cortex-code@snowflake-ai-kit"
  fi
fi

if check_cmd claude; then
  if claude plugin marketplace list 2>/dev/null | grep -q "claude-plugins-official"; then
    ok "Claude Code marketplace already configured"
  else
    claude plugin marketplace add anthropics/claude-plugins-official 2>/dev/null \
      && ok "Claude Code marketplace added (anthropics/claude-plugins-official)" \
      || warn "Could not add Claude Code marketplace. Run: claude plugin marketplace add anthropics/claude-plugins-official"
  fi
  if claude plugin list 2>/dev/null | grep -q "snowflake-cortex-code"; then
    ok "Claude Code plugin already installed"
  else
    claude plugin install snowflake-cortex-code 2>/dev/null \
      && ok "Claude Code plugin installed (snowflake-cortex-code)" \
      || warn "Could not install Claude Code plugin. Run: claude plugin install snowflake-cortex-code"
  fi
fi

if ! check_cmd codex && ! check_cmd claude; then
  msg "  No agent CLI found. Install one with --with-claude or --with-codex"
fi

step "Checking Snowflake connection..."
check_snowflake_auth || true

echo ""
echo -e "${G}All done!${N}"
echo ""
echo "Next steps:"
echo "  cortex               # Start Cortex Code (interactive AI assistant)"
echo "  snow --version       # Verify Snowflake CLI"
echo ""
