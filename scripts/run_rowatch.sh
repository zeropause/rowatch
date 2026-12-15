#!/usr/bin/env bash
# Termux Supervisor Wrapper for RoWatch (Native Go)
# Features:
#   - termux-wake-lock management (bounded timeout)
#   - Single-instance PID lockfile + stale child PID cleanup
#   - Automatic log rotation
#   - Auto-restart loop with exponential backoff (5s .. 60s)

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROWATCH_DIR="${ROWATCH_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
PID_FILE="$ROWATCH_DIR/supervisor.pid"
APP_PID_FILE="$ROWATCH_DIR/rowatch.pid"
BIN_PATH="$ROWATCH_DIR/bin/rowatch"
LOG_DIR="$ROWATCH_DIR/logs"
SUPERVISOR_LOG="$LOG_DIR/supervisor.log"
MAX_LOG_BYTES=5242880 # 5 MB

MIN_BACKOFF=5
MAX_BACKOFF=60
STABLE_UPTIME_SEC=120

mkdir -p "$LOG_DIR"
cd "$ROWATCH_DIR" || exit 1

rotate_log() {
    if [ -f "$SUPERVISOR_LOG" ]; then
        local size
        size=$(wc -c < "$SUPERVISOR_LOG" 2>/dev/null | tr -dc '0-9')
        size=${size:-0}
        if [ "$size" -ge "$MAX_LOG_BYTES" ]; then
            [ -f "${SUPERVISOR_LOG}.2" ] && mv -f "${SUPERVISOR_LOG}.2" "${SUPERVISOR_LOG}.3"
            [ -f "${SUPERVISOR_LOG}.1" ] && mv -f "${SUPERVISOR_LOG}.1" "${SUPERVISOR_LOG}.2"
            mv -f "$SUPERVISOR_LOG" "${SUPERVISOR_LOG}.1"
        fi
    fi
}

log() {
    rotate_log
    printf '[%s] [supervisor] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" | tee -a "$SUPERVISOR_LOG"
}

run_bounded() {
    if command -v timeout >/dev/null 2>&1; then
        timeout 5 "$@" >/dev/null 2>&1
    else
        "$@" >/dev/null 2>&1
    fi
}

cleanup_stale_app_pid() {
    if [ -f "$APP_PID_FILE" ]; then
        local app_pid
        app_pid="$(tr -dc '0-9' < "$APP_PID_FILE" 2>/dev/null || true)"
        if [ -z "$app_pid" ] || ! kill -0 "$app_pid" 2>/dev/null; then
            log "Removing stale rowatch.pid (PID=${app_pid:-empty})."
            rm -f "$APP_PID_FILE"
        fi
    fi
}

# Single-instance check
if [ -f "$PID_FILE" ]; then
    OLD_PID="$(tr -dc '0-9' < "$PID_FILE" 2>/dev/null || true)"
    if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
        log "RoWatch supervisor is already running (PID=$OLD_PID). Exiting."
        exit 0
    else
        log "Removing stale supervisor PID file (PID=${OLD_PID:-empty})."
        rm -f "$PID_FILE"
    fi
fi

echo $$ > "$PID_FILE"
cleanup_stale_app_pid

CHILD_PID=""
STOP_REQUESTED=0

cleanup() {
    STOP_REQUESTED=1
    log "Shutdown signal received. Cleaning up..."
    if [ -n "$CHILD_PID" ] && kill -0 "$CHILD_PID" 2>/dev/null; then
        kill -TERM "$CHILD_PID" 2>/dev/null || true
        local waited=0
        while kill -0 "$CHILD_PID" 2>/dev/null && [ "$waited" -lt 10 ]; do
            sleep 1
            waited=$((waited + 1))
        done
        if kill -0 "$CHILD_PID" 2>/dev/null; then
            kill -KILL "$CHILD_PID" 2>/dev/null || true
        fi
        wait "$CHILD_PID" 2>/dev/null || true
    fi
    if command -v termux-wake-unlock >/dev/null 2>&1; then
        run_bounded termux-wake-unlock || true
    fi
    rm -f "$PID_FILE"
    log "RoWatch supervisor stopped."
}

trap cleanup EXIT
trap 'STOP_REQUESTED=1; exit 0' INT TERM

if command -v termux-wake-lock >/dev/null 2>&1; then
    run_bounded termux-wake-lock && log "Acquired termux-wake-lock." || log "WARN: Failed to acquire termux-wake-lock."
fi

# Download prebuilt binary (or build locally) if binary is missing
if [ ! -x "$BIN_PATH" ]; then
    mkdir -p "$ROWATCH_DIR/bin"
    RAW_ARCH="$(uname -m)"
    GO_ARCH=""
    case "$RAW_ARCH" in
        aarch64|arm64) GO_ARCH="arm64" ;;
        x86_64|amd64)  GO_ARCH="amd64" ;;
    esac

    if [ -n "$GO_ARCH" ] && command -v curl >/dev/null 2>&1; then
        RELEASE_URL="https://github.com/zeropause/rowatch/releases/latest/download/rowatch-android-${GO_ARCH}"
        log "Binary not found at $BIN_PATH; downloading prebuilt ($GO_ARCH)..."
        if curl -fsSL --retry 2 --connect-timeout 15 "$RELEASE_URL" -o "${BIN_PATH}.tmp" && [ -s "${BIN_PATH}.tmp" ]; then
            mv -f "${BIN_PATH}.tmp" "$BIN_PATH"
            chmod +x "$BIN_PATH"
            log "Downloaded prebuilt binary to $BIN_PATH."
        else
            rm -f "${BIN_PATH}.tmp"
        fi
    fi
fi

if [ ! -x "$BIN_PATH" ]; then
    if command -v go >/dev/null 2>&1; then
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
        log "Falling back to local go build (GOROOT=${GOROOT:-auto})..."
        GOOS=linux CGO_ENABLED=0 go build -buildmode=pie -ldflags="-s -w" -o "$BIN_PATH" ./cmd/rowatch >> "$SUPERVISOR_LOG" 2>&1 || {
            log "ERROR: go build failed (see $SUPERVISOR_LOG)."
            exit 1
        }
        chmod +x "$BIN_PATH"
    else
        log "ERROR: Binary not found at $BIN_PATH. Run scripts/install_termux.sh first."
        exit 1
    fi
fi

log "Starting RoWatch (Go) supervisor in $ROWATCH_DIR using $BIN_PATH (PID=$$)."

BACKOFF=$MIN_BACKOFF

while [ "$STOP_REQUESTED" -eq 0 ]; do
    rotate_log
    cleanup_stale_app_pid
    START_TS=$(date +%s)
    log "Launching: $BIN_PATH"

    "$BIN_PATH" >> "$SUPERVISOR_LOG" 2>&1 &
    CHILD_PID=$!

    if [ -w "/proc/$CHILD_PID/oom_score_adj" ]; then
        echo -500 > "/proc/$CHILD_PID/oom_score_adj" 2>/dev/null || true
    fi

    wait "$CHILD_PID"
    EXIT_CODE=$?
    CHILD_PID=""

    if [ "$STOP_REQUESTED" -ne 0 ]; then
        break
    fi

    END_TS=$(date +%s)
    UPTIME=$((END_TS - START_TS))

    if [ "$UPTIME" -ge "$STABLE_UPTIME_SEC" ]; then
        BACKOFF=$MIN_BACKOFF
    fi

    log "RoWatch exited with code $EXIT_CODE after ${UPTIME}s. Restarting in ${BACKOFF}s..."
    local_slept=0
    while [ "$STOP_REQUESTED" -eq 0 ] && [ "$local_slept" -lt "$BACKOFF" ]; do
        sleep 1
        local_slept=$((local_slept + 1))
    done

    BACKOFF=$((BACKOFF * 2))
    if [ "$BACKOFF" -gt "$MAX_BACKOFF" ]; then
        BACKOFF=$MAX_BACKOFF
    fi
done
