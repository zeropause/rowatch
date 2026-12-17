#!/usr/bin/env bash
# Termux Supervisor Wrapper for RoWatch (Native Go)
# Features:
#   - Live terminal output streaming when attached to a TTY
#   - Optional background daemon mode (-d / --daemon)
#   - termux-wake-lock management (bounded timeout)
#   - Single-instance PID lockfile + stale child PID cleanup
#   - Automatic log rotation
#   - Auto-restart loop with exponential backoff (5s .. 60s)

set -u

DAEMON_MODE=0
PASS_ARGS=()
for arg in "$@"; do
    case "$arg" in
        -d|--daemon)
            DAEMON_MODE=1
            ;;
        -h|--help)
            printf 'Usage: %s [-d|--daemon] [--help]\n' "$(basename "${BASH_SOURCE[0]}")"
            printf '  -d, --daemon   Detach and run supervisor in the background\n'
            exit 0
            ;;
        *)
            PASS_ARGS+=("$arg")
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"
ROWATCH_DIR="${ROWATCH_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
PID_FILE="$ROWATCH_DIR/supervisor.pid"
APP_PID_FILE="$ROWATCH_DIR/rowatch.pid"
BIN_PATH="$ROWATCH_DIR/bin/rowatch"
LOG_DIR="$ROWATCH_DIR/logs"
SUPERVISOR_LOG="$LOG_DIR/supervisor.log"
APP_LOG="$LOG_DIR/app_live.log"
MAX_LOG_BYTES=5242880 # 5 MB

MIN_BACKOFF=5
MAX_BACKOFF=60
STABLE_UPTIME_SEC=120

IS_TTY=0
if [ -t 1 ]; then
    IS_TTY=1
fi

mkdir -p "$LOG_DIR"
cd "$ROWATCH_DIR" || exit 1

rotate_log() {
    local target="${1:-$SUPERVISOR_LOG}"
    if [ -f "$target" ]; then
        local size
        size=$(wc -c < "$target" 2>/dev/null | tr -dc '0-9')
        size=${size:-0}
        if [ "$size" -ge "$MAX_LOG_BYTES" ]; then
            [ -f "${target}.2" ] && mv -f "${target}.2" "${target}.3"
            [ -f "${target}.1" ] && mv -f "${target}.1" "${target}.2"
            mv -f "$target" "${target}.1"
        fi
    fi
}

log() {
    rotate_log "$SUPERVISOR_LOG"
    local line
    line="$(printf '[%s] [supervisor] %s' "$(date '+%Y-%m-%d %H:%M:%S')" "$1")"
    printf '%s\n' "$line" >> "$SUPERVISOR_LOG"
    if [ "$IS_TTY" -eq 1 ] || [ "${ROWATCH_DAEMONIZED:-0}" -eq 0 ]; then
        printf '%s\n' "$line"
    fi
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

# Detach into background when requested with -d / --daemon
if [ "$DAEMON_MODE" -eq 1 ] && [ "${ROWATCH_DAEMONIZED:-0}" -eq 0 ]; then
    if command -v nohup >/dev/null 2>&1; then
        ROWATCH_DAEMONIZED=1 nohup bash "$SCRIPT_PATH" "${PASS_ARGS[@]}" </dev/null >> "$SUPERVISOR_LOG" 2>&1 &
    else
        ROWATCH_DAEMONIZED=1 bash "$SCRIPT_PATH" "${PASS_ARGS[@]}" </dev/null >> "$SUPERVISOR_LOG" 2>&1 &
    fi
    BG_PID=$!
    printf '[supervisor] Started RoWatch in background (PID=%s, log=%s).\n' "$BG_PID" "$SUPERVISOR_LOG"
    exit 0
fi

echo $$ > "$PID_FILE"
cleanup_stale_app_pid

CHILD_PID=""
TAIL_PID=""
STOP_REQUESTED=0

stop_tailer() {
    if [ -n "$TAIL_PID" ] && kill -0 "$TAIL_PID" 2>/dev/null; then
        kill -TERM "$TAIL_PID" 2>/dev/null || true
        wait "$TAIL_PID" 2>/dev/null || true
    fi
    TAIL_PID=""
} 2>/dev/null

cleanup() {
    trap - INT TERM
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
    stop_tailer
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
        BUILD_LOG="$LOG_DIR/build.log"
        if ! run_clean "$GO_BIN" build -ldflags="-s -w" -o "$BIN_PATH" ./cmd/rowatch > "$BUILD_LOG" 2>&1; then
            cat "$BUILD_LOG" >> "$SUPERVISOR_LOG"
            log "ERROR: go build failed (run 'bash scripts/install_termux.sh' to install golang + clang)."
            if [ "$IS_TTY" -eq 1 ]; then
                tail -n 20 "$BUILD_LOG" >&2
            fi
            rm -f "$BUILD_LOG"
            exit 1
        fi
        cat "$BUILD_LOG" >> "$SUPERVISOR_LOG"
        rm -f "$BUILD_LOG"
        chmod +x "$BIN_PATH"
        log "Build succeeded: $BIN_PATH"
    else
        log "ERROR: Binary not found at $BIN_PATH. Run 'bash scripts/install_termux.sh' first."
        exit 1
    fi
fi

log "Starting RoWatch (Go) supervisor in $ROWATCH_DIR using $BIN_PATH (PID=$$)."

BACKOFF=$MIN_BACKOFF

while [ "$STOP_REQUESTED" -eq 0 ]; do
    rotate_log "$SUPERVISOR_LOG"
    cleanup_stale_app_pid
    START_TS=$(date +%s)

    if [ "$IS_TTY" -eq 1 ]; then
        rotate_log "$APP_LOG"
        touch "$APP_LOG"
        START_LINES=$(wc -l < "$APP_LOG" 2>/dev/null | tr -dc '0-9')
        START_LINES=${START_LINES:-0}
        log "Launching: $BIN_PATH (streaming live output; log: $APP_LOG)"
        run_clean "$BIN_PATH" >> "$APP_LOG" 2>&1 &
        CHILD_PID=$!
        tail -n "+$((START_LINES + 1))" -f "$APP_LOG" &
        TAIL_PID=$!
    else
        log "Launching: $BIN_PATH"
        run_clean "$BIN_PATH" >> "$SUPERVISOR_LOG" 2>&1 &
        CHILD_PID=$!
    fi

    if [ -w "/proc/$CHILD_PID/oom_score_adj" ]; then
        echo -500 > "/proc/$CHILD_PID/oom_score_adj" 2>/dev/null || true
    fi

    wait "$CHILD_PID"
    EXIT_CODE=$?
    CHILD_PID=""

    if [ "$IS_TTY" -eq 1 ]; then
        sleep 0.2 2>/dev/null || true
        stop_tailer
    fi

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
