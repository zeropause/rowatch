#!/usr/bin/env bash
# Interactive / Automated Termux Installer for RoWatch (Native Go)
# Downloads prebuilt static binary from GitHub Releases (no Go compiler needed!).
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
BIN_DIR="$ROWATCH_DIR/bin"
BIN_PATH="$BIN_DIR/rowatch"
REPO_SLUG="zeropause/rowatch"
MAGISK_SERVICE_DIR="/data/adb/service.d"
MAGISK_SERVICE_TARGET="$MAGISK_SERVICE_DIR/99_rowatch.sh"

info()  { printf '\033[1;34m[INFO]\033[0m %s\n' "$1"; }
ok()    { printf '\033[1;32m[OK]\033[0m %s\n' "$1"; }
warn()  { printf '\033[1;33m[WARN]\033[0m %s\n' "$1"; }
error() { printf '\033[1;31m[ERROR]\033[0m %s\n' "$1"; }

info "RoWatch (Native Go) Installer — Project directory: $ROWATCH_DIR"
cd "$ROWATCH_DIR"

# 1. Install minimal Termux runtime packages (no Python, no Go needed)
if command -v pkg >/dev/null 2>&1; then
    info "Installing minimal Termux packages (sqlite, curl)..."
    pkg update -y
    pkg install -y sqlite curl
    ok "Termux packages installed."
else
    warn "'pkg' command not found (not running in Termux?). Skipping system package installation."
fi

# 2. Detect CPU architecture
RAW_ARCH="$(uname -m)"
case "$RAW_ARCH" in
    aarch64|arm64)
        GO_ARCH="arm64"
        ;;
    x86_64|amd64)
        GO_ARCH="amd64"
        ;;
    *)
        GO_ARCH=""
        ;;
esac

mkdir -p "$BIN_DIR"

# 3. Download prebuilt static binary from GitHub Releases (fast, zero compile)
DOWNLOADED=0
if [ -n "$GO_ARCH" ] && command -v curl >/dev/null 2>&1; then
    RELEASE_URL="https://github.com/${REPO_SLUG}/releases/latest/download/rowatch-android-${GO_ARCH}"
    info "Downloading prebuilt native binary ($GO_ARCH) from GitHub Releases..."
    TMP_BIN="${BIN_PATH}.tmp"
    if curl -fsSL --retry 3 --connect-timeout 15 "$RELEASE_URL" -o "$TMP_BIN" && [ -s "$TMP_BIN" ]; then
        mv -f "$TMP_BIN" "$BIN_PATH"
        chmod +x "$BIN_PATH"
        DOWNLOADED=1
        ok "Downloaded native binary: $BIN_PATH"
    else
        rm -f "$TMP_BIN"
        warn "Could not download prebuilt binary from $RELEASE_URL; falling back to local Go build."
    fi
fi

# 4. Fallback: local Go build if prebuilt download failed or unsupported arch
if [ "$DOWNLOADED" -eq 0 ]; then
    if ! command -v go >/dev/null 2>&1; then
        if command -v pkg >/dev/null 2>&1; then
            info "Installing golang via pkg for fallback build..."
            pkg install -y golang
        else
            error "Neither prebuilt download nor 'go' compiler is available."
            exit 1
        fi
    fi
    if [ -z "${GOROOT:-}" ] || [ ! -d "${GOROOT:-}" ]; then
        for cand in "${PREFIX:-}/lib/go" "/data/data/com.termux/files/usr/lib/go" "/usr/lib/go" "/usr/local/go"; do
            if [ -n "$cand" ] && [ -d "$cand/src" ]; then
                export GOROOT="$cand"
                break
            fi
        done
    fi
    export GOPATH="${GOPATH:-${HOME:-/tmp}/go}"
    export GOCACHE="${GOCACHE:-${HOME:-/tmp}/.cache/go-build}"
    info "Building native RoWatch binary locally ($BIN_PATH)..."
    GOOS=linux CGO_ENABLED=0 go build -buildmode=pie -ldflags="-s -w" -o "$BIN_PATH" ./cmd/rowatch
    chmod +x "$BIN_PATH"
    ok "Built native binary: $BIN_PATH"
fi

# 5. Initialize config.json and .env from templates if missing
HAD_CONFIG=0
if [ -f "$ROWATCH_DIR/config.json" ]; then
    HAD_CONFIG=1
    info "config.json already exists; keeping saved configuration."
else
    if [ -f "$ROWATCH_DIR/config.example.json" ]; then
        cp "$ROWATCH_DIR/config.example.json" "$ROWATCH_DIR/config.json"
        ok "Created config.json from config.example.json."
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

# 6. Ensure scripts are executable
chmod +x "$ROWATCH_DIR/scripts/run_rowatch.sh" "$ROWATCH_DIR/scripts/service.sh" "$ROWATCH_DIR/scripts/install_termux.sh"
ok "Marked scripts as executable."

# 7. Optional interactive onboarding wizard (default Yes only on fresh install)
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
            "$BIN_PATH" --setup < /dev/tty
            ;;
        *)
            info "Using saved config.json & .env (re-run anytime via: ./bin/rowatch --setup)."
            ;;
    esac
fi

# 8. Optional Magisk auto-boot service installation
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
ok "RoWatch (Go) installation complete!"
info "Next steps:"
printf '  1. Re-run setup anytime: %s --setup\n' "$BIN_PATH"
printf '  2. Start RoWatch: bash %s/scripts/run_rowatch.sh\n' "$ROWATCH_DIR"
