#!/usr/bin/env bash
# Interactive / Automated Termux Installer for RoWatch
# Usage:
#   bash scripts/install_termux.sh          # interactive
#   bash scripts/install_termux.sh -y       # non-interactive

set -euo pipefail

AUTO_YES=0
for arg in "$@"; do
    case "$arg" in
        -y|--yes|--non-interactive)
            AUTO_YES=1
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROWATCH_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
MAGISK_SERVICE_DIR="/data/adb/service.d"
MAGISK_SERVICE_TARGET="$MAGISK_SERVICE_DIR/99_rowatch.sh"

info()  { printf '\033[1;34m[INFO]\033[0m %s\n' "$1"; }
ok()    { printf '\033[1;32m[OK]\033[0m %s\n' "$1"; }
warn()  { printf '\033[1;33m[WARN]\033[0m %s\n' "$1"; }
error() { printf '\033[1;31m[ERROR]\033[0m %s\n' "$1"; }

info "RoWatch Installer — Project directory: $ROWATCH_DIR"
cd "$ROWATCH_DIR"

# 1. Install Termux system packages
if command -v pkg >/dev/null 2>&1; then
    info "Updating Termux packages and installing python, sqlite, curl..."
    pkg update -y
    pkg install -y python sqlite curl
    ok "Termux packages installed."
else
    warn "'pkg' command not found (not running in Termux?). Skipping system package installation."
fi

# 2. Verify Python availability
if command -v python3 >/dev/null 2>&1; then
    PYTHON_CMD="python3"
elif command -v python >/dev/null 2>&1; then
    PYTHON_CMD="python"
else
    error "Python is not installed or not in PATH."
    exit 1
fi

# 3. Create virtual environment and install dependencies
if [ ! -d "$ROWATCH_DIR/.venv" ]; then
    info "Creating Python virtual environment at $ROWATCH_DIR/.venv..."
    "$PYTHON_CMD" -m venv "$ROWATCH_DIR/.venv"
    ok "Virtual environment created."
else
    info "Virtual environment already exists at $ROWATCH_DIR/.venv."
fi

info "Installing Python dependencies from requirements.txt..."
"$ROWATCH_DIR/.venv/bin/pip" install --upgrade pip
"$ROWATCH_DIR/.venv/bin/pip" install -r "$ROWATCH_DIR/requirements.txt"
ok "Python dependencies installed."

# 4. Initialize config.json and .env from templates if missing
if [ ! -f "$ROWATCH_DIR/config.json" ]; then
    if [ -f "$ROWATCH_DIR/config.example.json" ]; then
        cp "$ROWATCH_DIR/config.example.json" "$ROWATCH_DIR/config.json"
        ok "Created config.json from config.example.json (please edit with your packages & private URL)."
    else
        warn "config.example.json not found; skipping config.json creation."
    fi
else
    info "config.json already exists; keeping existing file."
fi

if [ ! -f "$ROWATCH_DIR/.env" ]; then
    if [ -f "$ROWATCH_DIR/.env.example" ]; then
        cp "$ROWATCH_DIR/.env.example" "$ROWATCH_DIR/.env"
        chmod 600 "$ROWATCH_DIR/.env" || true
        ok "Created .env from .env.example (please fill in DISCORD_BOT_TOKEN)."
    else
        warn ".env.example not found; skipping .env creation."
    fi
else
    info ".env already exists; keeping existing file."
fi

# 5. Ensure scripts are executable
chmod +x "$ROWATCH_DIR/scripts/run_rowatch.sh" "$ROWATCH_DIR/scripts/service.sh" "$ROWATCH_DIR/scripts/install_termux.sh"
ok "Marked scripts as executable."

# 6. Optional interactive onboarding wizard
if [ "$AUTO_YES" -eq 0 ] && [ -t 0 ]; then
    printf '\n'
    read -r -p "Run interactive RoWatch onboarding wizard now? [Y/n]: " RUN_WIZARD
    case "${RUN_WIZARD:-y}" in
        [yY]|[yY][eE][sS])
            "$VENV_DIR/bin/python" -m rowatch.onboarding
            ;;
        *)
            info "Skipped onboarding wizard (you can run it later via: .venv/bin/python -m rowatch.main --setup)."
            ;;
    esac
fi

# 7. Optional Magisk auto-boot service installation
INSTALL_MAGISK="n"
if [ "$AUTO_YES" -eq 1 ]; then
    INSTALL_MAGISK="y"
else
    printf '\n'
    read -r -p "Install Magisk auto-boot script to $MAGISK_SERVICE_TARGET via su? [y/N]: " INSTALL_MAGISK
fi

case "$INSTALL_MAGISK" in
    [yY]|[yY][eE][sS])
        if command -v su >/dev/null 2>&1; then
            info "Installing $MAGISK_SERVICE_TARGET via su..."
            su -c "mkdir -p '$MAGISK_SERVICE_DIR' && cp '$ROWATCH_DIR/scripts/service.sh' '$MAGISK_SERVICE_TARGET' && chmod 755 '$MAGISK_SERVICE_TARGET'"
            ok "Magisk boot service installed at $MAGISK_SERVICE_TARGET."
        else
            warn "'su' not found. Please manually copy scripts/service.sh to $MAGISK_SERVICE_TARGET with root."
        fi
        ;;
    *)
        info "Skipped Magisk auto-boot installation."
        ;;
esac

printf '\n'
ok "RoWatch installation complete!"
info "Next steps:"
printf '  1. Edit %s/.env and set DISCORD_BOT_TOKEN (and optional DISCORD_CHANNEL_ID)\n' "$ROWATCH_DIR"
printf '  2. Edit %s/config.json with your cloned Roblox packages & private server URL\n' "$ROWATCH_DIR"
printf '  3. Test run: bash %s/scripts/run_rowatch.sh\n' "$ROWATCH_DIR"
