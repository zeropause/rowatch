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

# Run a command via unhooked /system/bin/sh without Termux LD_PRELOAD
# (works around Termux 0.119-beta libtermux-exec-ld-preload.so argv[0] shift on Go binaries)
run_clean() {
    if [ -x /system/bin/sh ]; then
        LD_PRELOAD="" /system/bin/sh -c 'unset LD_PRELOAD TERMUX_EXEC__PROC_SELF_EXE; exec "$@"' _ "$@"
    else
        env -u LD_PRELOAD "$@"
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

# Build genuine native Android binary if missing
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
        GO_BIN="go"
        if [ -n "${GOROOT:-}" ] && [ -x "$GOROOT/bin/go" ]; then
            GO_BIN="$GOROOT/bin/go"
        fi
        log "Binary not found at $BIN_PATH; building native Android binary ($GO_BIN, GOROOT=${GOROOT:-auto})..."
        mkdir -p "$ROWATCH_DIR/bin"
        run_clean "$GO_BIN" build -ldflags="-s -w" -o "$BIN_PATH" ./cmd/rowatch >> "$SUPERVISOR_LOG" 2>&1 || {
            log "ERROR: go build failed (run 'bash scripts/install_termux.sh' to install golang + clang)."
            exit 1
        }
        chmod +x "$BIN_PATH"
    else
        log "ERROR: Binary not found at $BIN_PATH. Run 'bash scripts/install_termux.sh' first."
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

    run_clean "$BIN_PATH" >> "$SUPERVISOR_LOG" 2>&1 &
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
