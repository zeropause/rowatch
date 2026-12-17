#!/system/bin/sh
# Magisk Boot Service for RoWatch
# Install to: /data/adb/service.d/99_rowatch.sh (chmod 755)
#
# Secrets (TELEGRAM_BOT_TOKEN, etc.) are NEVER stored in this file.
# Configure them in $ROWATCH_DIR/.env instead.

TERMUX_HOME="/data/data/com.termux/files/home"
TERMUX_PREFIX="/data/data/com.termux/files/usr"
ROWATCH_DIR="${ROWATCH_DIR:-$TERMUX_HOME/rowatch}"
RUN_SCRIPT="$ROWATCH_DIR/scripts/run_rowatch.sh"
DEBUG_LOG="/data/local/tmp/rowatch_boot.debug"
MAX_LOG_BYTES=1048576

# Rotate debug log if larger than 1MB
if [ -f "$DEBUG_LOG" ]; then
    LOG_SIZE=$(wc -c < "$DEBUG_LOG" 2>/dev/null | tr -d '[:space:]')
    LOG_SIZE="${LOG_SIZE:-0}"
    if [ "$LOG_SIZE" -ge "$MAX_LOG_BYTES" ] 2>/dev/null; then
        mv -f "$DEBUG_LOG" "${DEBUG_LOG}.old" 2>/dev/null || : > "$DEBUG_LOG"
    fi
fi

log() {
    printf '[%s] [service.sh] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" >> "$DEBUG_LOG"
}

log "=== RoWatch Magisk service starting ==="

# 1. Wait dynamically for Android boot completion (max 120s)
BOOT_WAITED=0
BOOT_TIMEOUT=120
while [ "$(getprop sys.boot_completed 2>/dev/null)" != "1" ]; do
    if [ "$BOOT_WAITED" -ge "$BOOT_TIMEOUT" ]; then
        log "WARN: Timed out waiting for sys.boot_completed after ${BOOT_TIMEOUT}s; continuing anyway."
        break
    fi
    sleep 2
    BOOT_WAITED=$((BOOT_WAITED + 2))
done
log "Android boot completed check finished after ${BOOT_WAITED}s (sys.boot_completed=$(getprop sys.boot_completed 2>/dev/null))."

# 2. Wait for /sdcard to be mounted and accessible (max 60s)
SD_WAITED=0
SD_TIMEOUT=60
while [ ! -d "/sdcard/Android" ]; do
    if [ "$SD_WAITED" -ge "$SD_TIMEOUT" ]; then
        log "WARN: /sdcard/Android not detected after ${SD_TIMEOUT}s; continuing anyway."
        break
    fi
    sleep 2
    SD_WAITED=$((SD_WAITED + 2))
done
log "/sdcard mount check finished after ${SD_WAITED}s."

# 3. Wait for internet / DNS connectivity (max 60s)
NET_WAITED=0
NET_TIMEOUT=60
NET_READY=0
while [ "$NET_WAITED" -lt "$NET_TIMEOUT" ]; do
    if ping -c 1 -W 2 1.1.1.1 >/dev/null 2>&1 || ping -c 1 -W 2 8.8.8.8 >/dev/null 2>&1; then
        # Also verify DNS resolution if possible
        if ping -c 1 -W 2 api.telegram.org >/dev/null 2>&1 || ping -c 1 -W 2 api.roblox.com >/dev/null 2>&1; then
            NET_READY=1
            break
        fi
        # IP connectivity is up; allow a brief settle for DNS
        NET_READY=1
        break
    fi
    sleep 3
    NET_WAITED=$((NET_WAITED + 3))
done

if [ "$NET_READY" -eq 1 ]; then
    log "Network connectivity verified after ${NET_WAITED}s."
else
    log "WARN: Network not confirmed after ${NET_TIMEOUT}s; starting RoWatch anyway (it will retry)."
fi

# 4. Keep screen/device awake while plugged in
if command -v svc >/dev/null 2>&1; then
    svc power stayon true 2>>"$DEBUG_LOG" && log "Applied 'svc power stayon true'." || log "WARN: Failed to set 'svc power stayon true'."
fi

# 5. Validate RoWatch installation
if [ ! -x "$RUN_SCRIPT" ]; then
    if [ -f "$RUN_SCRIPT" ]; then
        chmod +x "$RUN_SCRIPT" 2>>"$DEBUG_LOG"
    else
        log "ERROR: Supervisor script not found at $RUN_SCRIPT. Aborting."
        exit 1
    fi
fi

# Ensure a valid writable TMPDIR exists for Go / SQLite temp files
ROWATCH_TMPDIR="$TERMUX_PREFIX/tmp"
if [ ! -d "$ROWATCH_TMPDIR" ]; then
    mkdir -p "$ROWATCH_TMPDIR" 2>/dev/null || true
fi
if [ ! -d "$ROWATCH_TMPDIR" ] || [ ! -w "$ROWATCH_TMPDIR" ]; then
    ROWATCH_TMPDIR="/data/local/tmp"
fi

log "Launching $RUN_SCRIPT in clean Termux environment..."

# 6. Launch supervisor in clean Termux environment
# Secrets are loaded from $ROWATCH_DIR/.env by RoWatch at runtime.
BASH_BIN="$TERMUX_PREFIX/bin/bash"
if [ ! -x "$BASH_BIN" ]; then
    BASH_BIN="$(command -v bash 2>/dev/null || echo /system/bin/sh)"
fi

if command -v nohup >/dev/null 2>&1; then
    nohup env -i \
        HOME="$TERMUX_HOME" \
        PREFIX="$TERMUX_PREFIX" \
        PATH="$TERMUX_PREFIX/bin:$TERMUX_PREFIX/bin/applets:/system/bin:/system/xbin:/sbin:/debug_ramdisk" \
        LD_LIBRARY_PATH="$TERMUX_PREFIX/lib" \
        TMPDIR="$ROWATCH_TMPDIR" \
        LANG="C.UTF-8" \
        ROWATCH_DIR="$ROWATCH_DIR" \
        "$BASH_BIN" "$RUN_SCRIPT" </dev/null >> "$DEBUG_LOG" 2>&1 &
else
    env -i \
        HOME="$TERMUX_HOME" \
        PREFIX="$TERMUX_PREFIX" \
        PATH="$TERMUX_PREFIX/bin:$TERMUX_PREFIX/bin/applets:/system/bin:/system/xbin:/sbin:/debug_ramdisk" \
        LD_LIBRARY_PATH="$TERMUX_PREFIX/lib" \
        TMPDIR="$ROWATCH_TMPDIR" \
        LANG="C.UTF-8" \
        ROWATCH_DIR="$ROWATCH_DIR" \
        "$BASH_BIN" "$RUN_SCRIPT" </dev/null >> "$DEBUG_LOG" 2>&1 &
fi

SUPERVISOR_PID=$!
log "RoWatch supervisor launched with PID=$SUPERVISOR_PID."

# 7. Protect supervisor (and its inherited child processes) from Android Low Memory Killer (LMK)
if [ -w "/proc/$SUPERVISOR_PID/oom_score_adj" ]; then
    echo -500 > "/proc/$SUPERVISOR_PID/oom_score_adj" 2>>"$DEBUG_LOG" \
        && log "Set oom_score_adj=-500 for PID=$SUPERVISOR_PID." \
        || log "WARN: Failed to set oom_score_adj for PID=$SUPERVISOR_PID."
else
    log "WARN: /proc/$SUPERVISOR_PID/oom_score_adj not writable."
fi

log "=== RoWatch Magisk service handoff complete ==="
exit 0
