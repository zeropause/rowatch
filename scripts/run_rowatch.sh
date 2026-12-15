#!/usr/bin/env bash
# Termux Supervisor Wrapper for RoWatch
# Features:
#   - termux-wake-lock management
#   - Single-instance PID lockfile
#   - Automatic log rotation
#   - Auto-restart loop with exponential backoff (5s .. 60s)

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROWATCH_DIR="${ROWATCH_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
PID_FILE="$ROWATCH_DIR/supervisor.pid"
APP_PID_FILE="$ROWATCH_DIR/rowatch.pid"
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
        size=$(wc -c < "$SUPERVISOR_LOG" 2>/dev/null | tr -d '[:space:]')
        size="${size:-0}"
        if [ "$size" -ge "$MAX_LOG_BYTES" ] 2>/dev/null; then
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

is_pid_alive() {
    local pid="$1"
    [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null
}

clean_stale_app_pid() {
    if [ -f "$APP_PID_FILE" ]; then
        local old_app_pid
        old_app_pid="$(tr -d '[:space:]' < "$APP_PID_FILE" 2>/dev/null || true)"
        if [ -z "$old_app_pid" ] || ! is_pid_alive "$old_app_pid"; then
            log "Removing stale app PID file ($APP_PID_FILE, PID=${old_app_pid:-empty})."
            rm -f "$APP_PID_FILE"
        fi
    fi
}

acquire_wake_lock() {
    if ! command -v termux-wake-lock >/dev/null 2>&1; then
        return 0
    fi
    if command -v timeout >/dev/null 2>&1; then
        timeout 5 termux-wake-lock </dev/null >/dev/null 2>&1 \
            && log "Acquired termux-wake-lock." \
            || log "WARN: Failed or timed out acquiring termux-wake-lock."
    else
        termux-wake-lock </dev/null >/dev/null 2>&1 \
            && log "Acquired termux-wake-lock." \
            || log "WARN: Failed to acquire termux-wake-lock."
    fi
}

release_wake_lock() {
    if ! command -v termux-wake-unlock >/dev/null 2>&1; then
        return 0
    fi
    if command -v timeout >/dev/null 2>&1; then
        timeout 5 termux-wake-unlock </dev/null >/dev/null 2>&1 || true
    else
        termux-wake-unlock </dev/null >/dev/null 2>&1 || true
    fi
}

# Single-instance check
if [ -f "$PID_FILE" ]; then
    OLD_PID="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)"
    if [ -n "$OLD_PID" ] && is_pid_alive "$OLD_PID"; then
        log "RoWatch supervisor is already running (PID=$OLD_PID). Exiting."
        exit 0
    else
        log "Removing stale PID file (PID=${OLD_PID:-empty})."
        rm -f "$PID_FILE"
    fi
fi

# Clean any stale rowatch.pid left behind by a previous unclean shutdown
clean_stale_app_pid

echo $$ > "$PID_FILE"

CHILD_PID=""
SLEEP_PID=""
STOP_REQUESTED=0

cleanup() {
    STOP_REQUESTED=1
    log "Shutdown signal received. Cleaning up..."
    if [ -n "$SLEEP_PID" ] && is_pid_alive "$SLEEP_PID"; then
        kill -TERM "$SLEEP_PID" 2>/dev/null || true
    fi
    if [ -n "$CHILD_PID" ] && is_pid_alive "$CHILD_PID"; then
        kill -TERM "$CHILD_PID" 2>/dev/null || true
        local waited=0
        while is_pid_alive "$CHILD_PID" && [ "$waited" -lt 5 ]; do
            sleep 1
            waited=$((waited + 1))
        done
        if is_pid_alive "$CHILD_PID"; then
            kill -KILL "$CHILD_PID" 2>/dev/null || true
        fi
        wait "$CHILD_PID" 2>/dev/null || true
    fi
    release_wake_lock
    clean_stale_app_pid
    rm -f "$PID_FILE"
    log "RoWatch supervisor stopped."
}

trap cleanup EXIT
trap 'STOP_REQUESTED=1; exit 0' INT TERM

# Acquire Termux wake-lock if available (bounded timeout so boot never hangs)
acquire_wake_lock

# Resolve Python interpreter (prefer .venv)
if [ -x "$ROWATCH_DIR/.venv/bin/python" ]; then
    PYTHON_BIN="$ROWATCH_DIR/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
elif command -v python >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python)"
else
    log "ERROR: Python interpreter not found. Run scripts/install_termux.sh first."
    exit 1
fi

log "Starting RoWatch supervisor in $ROWATCH_DIR using $PYTHON_BIN (PID=$$)."

BACKOFF=$MIN_BACKOFF

while [ "$STOP_REQUESTED" -eq 0 ]; do
    rotate_log
    clean_stale_app_pid
    START_TS=$(date +%s)
    log "Launching: $PYTHON_BIN -u -m rowatch.main"

    "$PYTHON_BIN" -u -m rowatch.main >> "$SUPERVISOR_LOG" 2>&1 &
    CHILD_PID=$!

    # Protect child Python process from Android LMK if running with root privileges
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
    sleep "$BACKOFF" &
    SLEEP_PID=$!
    wait "$SLEEP_PID" 2>/dev/null || true
    SLEEP_PID=""

    if [ "$STOP_REQUESTED" -ne 0 ]; then
        break
    fi

    BACKOFF=$((BACKOFF * 2))
    if [ "$BACKOFF" -gt "$MAX_BACKOFF" ]; then
        BACKOFF=$MAX_BACKOFF
    fi
done
