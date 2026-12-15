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
VENV_DIR="$ROWATCH_DIR/.venv"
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
if [ ! -d "$VENV_DIR" ]; then
    info "Creating Python virtual environment at $VENV_DIR..."
    "$PYTHON_CMD" -m venv "$VENV_DIR"
    ok "Virtual environment created."
else
    info "Virtual environment already exists at $VENV_DIR."
fi

info "Installing Python dependencies from requirements.txt..."
"$VENV_DIR/bin/pip" install --upgrade pip
"$VENV_DIR/bin/pip" install -r "$ROWATCH_DIR/requirements.txt"
ok "Python dependencies installed."

# 4. Initialize config.json and .env from templates if missing
HAD_CONFIG=0
if [ -f "$ROWATCH_DIR/config.json" ]; then
    HAD_CONFIG=1
    info "config.json already exists; keeping saved configuration."
else
    if [ -f "$ROWATCH_DIR/config.example.json" ]; then
        cp "$ROWATCH_DIR/config.example.json" "$ROWATCH_DIR/config.json"
        ok "Created config.json from config.example.json (please edit with your packages & private URL)."
    else
        warn "config.example.json not found; skipping config.json creation."
    fi
fi

if [ ! -f "$ROWATCH_DIR/.env" ]; then
    if [ -f "$ROWATCH_DIR/.env.example" ]; then
        cp "$ROWATCH_DIR/.env.example" "$ROWATCH_DIR/.env"
        chmod 600 "$ROWATCH_DIR/.env" || true
        ok "Created .env from .env.example (please fill in TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID)."
    else
        warn ".env.example not found; skipping .env creation."
    fi
else
    info ".env already exists; keeping existing file."
fi

# 5. Ensure scripts are executable
chmod +x "$ROWATCH_DIR/scripts/run_rowatch.sh" "$ROWATCH_DIR/scripts/service.sh" "$ROWATCH_DIR/scripts/install_termux.sh"
ok "Marked scripts as executable."

# 6. Optional interactive onboarding wizard (only default Yes on fresh install)
if [ "$AUTO_YES" -eq 0 ] && [ -t 0 ]; then
    printf '\n'
    if [ "$HAD_CONFIG" -eq 1 ]; then
        read -r -p "Saved config.json found. Re-run onboarding wizard from scratch? [y/N]: " RUN_WIZARD
        RUN_WIZARD="${RUN_WIZARD:-n}"
    else
        read -r -p "Run interactive RoWatch onboarding wizard now? [Y/n]: " RUN_WIZARD
        RUN_WIZARD="${RUN_WIZARD:-y}"
    fi
    case "$RUN_WIZARD" in
        [yY]|[yY][eE][sS])
            "$VENV_DIR/bin/python" -u -m rowatch.onboarding < /dev/tty
            ;;
        *)
            info "Using saved config.json & .env (re-run anytime via: .venv/bin/python -m rowatch.main --setup)."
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
printf '  1. Re-run setup anytime: %s/bin/python -m rowatch.main --setup\n' "$VENV_DIR"
printf '  2. Or edit %s/.env & %s/config.json manually\n' "$ROWATCH_DIR" "$ROWATCH_DIR"
printf '  3. Start RoWatch: bash %s/scripts/run_rowatch.sh\n' "$ROWATCH_DIR"
