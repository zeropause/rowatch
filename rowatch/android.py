"""Async Android root controller for process management, launches, screenshots, and metrics."""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger("rowatch.android")

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_MIN_PNG_BYTES = 100
_STALE_TEMP_AGE_SEC = 600  # 10 minutes
_TEMP_SHOT_PREFIXES = ("rowatch_shot_", "rowatch_cap_")


@dataclass
class SystemMetrics:
    """Snapshot of Android device system health."""

    cpu_percent: float
    mem_used_gb: float
    mem_total_gb: float
    uptime_hours: float
    battery_temp_c: Optional[float] = None


def _parse_proc_stat_cpu(text: str) -> Optional[tuple[int, int]]:
    """Return (idle_jiffies, total_jiffies) from /proc/stat first cpu line."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            parts = line.split()[1:]
            try:
                values = [int(p) for p in parts]
            except ValueError:
                return None
            if len(values) < 4:
                return None
            idle = values[3] + (values[4] if len(values) > 4 else 0)
            total = sum(values)
            return idle, total
    return None


def _parse_meminfo(text: str) -> tuple[float, float]:
    """Return (mem_used_gb, mem_total_gb) from /proc/meminfo."""
    info: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        tokens = val.strip().split()
        if not tokens:
            continue
        try:
            info[key.strip()] = int(tokens[0])  # kB
        except ValueError:
            continue

    total_kb = info.get("MemTotal", 0)
    if total_kb <= 0:
        return 0.0, 0.0

    if "MemAvailable" in info:
        avail_kb = info["MemAvailable"]
    else:
        avail_kb = (
            info.get("MemFree", 0)
            + info.get("Buffers", 0)
            + info.get("Cached", 0)
        )

    used_kb = max(0, total_kb - avail_kb)
    kb_per_gb = 1024.0 * 1024.0
    return round(used_kb / kb_per_gb, 2), round(total_kb / kb_per_gb, 2)


def _parse_uptime_hours(text: str) -> float:
    parts = text.strip().split()
    if not parts:
        return 0.0
    try:
        return round(float(parts[0]) / 3600.0, 2)
    except ValueError:
        return 0.0


def _read_text_file(path: str) -> Optional[str]:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _is_valid_png_bytes(data: bytes, min_bytes: int = _MIN_PNG_BYTES) -> bool:
    """Return True if data starts with the 8-byte PNG magic header and has non-trivial size."""
    return len(data) > min_bytes and data.startswith(_PNG_MAGIC)


def _is_valid_png_file(path: str, min_bytes: int = _MIN_PNG_BYTES) -> bool:
    """Return True if path exists, is readable, > min_bytes, and starts with PNG magic."""
    try:
        if os.path.getsize(path) <= min_bytes:
            return False
        with open(path, "rb") as fh:
            return fh.read(8) == _PNG_MAGIC
    except OSError:
        return False


def _safe_unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _cleanup_local_temp_shots(
    temp_dir: Optional[str] = None,
    max_age_sec: float = _STALE_TEMP_AGE_SEC,
) -> int:
    """Remove stale rowatch_shot_*.png / rowatch_cap_*.png files older than max_age_sec."""
    target_dir = temp_dir or tempfile.gettempdir()
    now = time.time()
    removed = 0
    try:
        with os.scandir(target_dir) as entries:
            for entry in entries:
                if not entry.name.endswith(".png"):
                    continue
                if not entry.name.startswith(_TEMP_SHOT_PREFIXES):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    if (now - entry.stat().st_mtime) > max_age_sec:
                        os.unlink(entry.path)
                        removed += 1
                except OSError:
                    continue
    except OSError:
        return 0
    return removed


class AndroidController:
    """Executes non-blocking root shell commands on Android/Termux."""

    async def run_root(self, cmd: str, timeout: float = 30.0) -> tuple[int, str, str]:
        """Run a shell command as root without blocking the asyncio event loop.

        Uses ``sh -c`` directly if already running as uid 0 on POSIX, otherwise ``su -c``.
        """
        is_root = hasattr(os, "geteuid") and os.geteuid() == 0
        argv = ["sh", "-c", cmd] if is_root else ["su", "-c", cmd]

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            logger.debug("Failed to spawn %s: %s", argv[0], exc)
            return -1, "", str(exc)

        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
        except asyncio.TimeoutError:
            logger.warning("Root command timed out after %.1fs: %s", timeout, cmd)
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
            return -1, "", f"Command timed out after {timeout}s"

        stdout = stdout_b.decode("utf-8", errors="replace").strip()
        stderr = stderr_b.decode("utf-8", errors="replace").strip()
        return proc.returncode if proc.returncode is not None else -1, stdout, stderr

    async def run_root_bytes(
        self, cmd: str, timeout: float = 30.0
    ) -> tuple[int, bytes, str]:
        """Run a shell command as root and return raw stdout bytes plus decoded stderr."""
        is_root = hasattr(os, "geteuid") and os.geteuid() == 0
        argv = ["sh", "-c", cmd] if is_root else ["su", "-c", cmd]

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            logger.debug("Failed to spawn %s: %s", argv[0], exc)
            return -1, b"", str(exc)

        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
        except asyncio.TimeoutError:
            logger.warning("Root binary command timed out after %.1fs: %s", timeout, cmd)
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
            return -1, b"", f"Command timed out after {timeout}s"

        stderr = stderr_b.decode("utf-8", errors="replace").strip()
        return proc.returncode if proc.returncode is not None else -1, stdout_b, stderr

    async def is_process_running(self, package: str) -> bool:
        """Return True if the given Android package has a running process."""
        if not package:
            return False
        q_pkg = shlex.quote(package)

        # 1. Primary: pidof
        rc, out, _ = await self.run_root(f"pidof {q_pkg}", timeout=10.0)
        if rc == 0 and any(tok.isdigit() for tok in out.split()):
            return True

        # 2. Fallback: ps -A
        rc, out, _ = await self.run_root("ps -A", timeout=10.0)
        if rc == 0 and out:
            for line in out.splitlines():
                tokens = line.split()
                if tokens and tokens[-1] == package:
                    return True

        # 3. Fallback: dumpsys activity processes
        rc, out, _ = await self.run_root(
            f"dumpsys activity processes | grep -F {q_pkg}", timeout=15.0
        )
        if rc == 0 and out:
            for line in out.splitlines():
                if f"ProcessRecord{{" in line and f" {package}/" in line:
                    return True

        return False

    async def force_stop(self, package: str) -> bool:
        """Force-stop an Android package using 3-tier fallback."""
        if not package:
            return False
        q_pkg = shlex.quote(package)

        commands = [
            f"am force-stop --user 0 {q_pkg}",
            f"cmd activity force-stop {q_pkg}",
            f"pkill -9 -f {q_pkg}",
        ]
        for cmd in commands:
            rc, _, err = await self.run_root(cmd, timeout=15.0)
            if rc == 0:
                return True
            logger.debug("force_stop attempt failed (%s): rc=%s err=%s", cmd, rc, err)

        return not await self.is_process_running(package)

    async def launch_roblox(
        self,
        package: str,
        url: str,
        post_launch_wait: int = 15,
    ) -> tuple[bool, str]:
        """Launch Roblox into a private server URL using a 3-tier fallback strategy."""
        if not package or not url:
            return False, "Missing package or URL"

        q_pkg = shlex.quote(package)
        q_url = shlex.quote(url)
        last_error = "All launch methods failed"

        def _is_am_success(rc: int, out: str, err: str) -> bool:
            if rc != 0:
                return False
            combined = f"{out}\n{err}".lower()
            if "error:" in combined or "exception" in combined:
                return False
            return True

        # Tier 1: am start --user 0
        cmd1 = (
            f"am start --user 0 -a android.intent.action.VIEW "
            f"-d {q_url} -p {q_pkg}"
        )
        rc, out, err = await self.run_root(cmd1, timeout=20.0)
        if _is_am_success(rc, out, err):
            if post_launch_wait > 0:
                await asyncio.sleep(post_launch_wait)
            return True, "Launched via am start"
        last_error = err or out or f"am start exited with {rc}"
        logger.debug("Tier 1 launch failed for %s: %s", package, last_error)

        # Tier 2: cmd activity start-activity
        cmd2 = (
            f"cmd activity start-activity --user 0 "
            f"-a android.intent.action.VIEW -d {q_url} -p {q_pkg}"
        )
        rc, out, err = await self.run_root(cmd2, timeout=20.0)
        if _is_am_success(rc, out, err):
            if post_launch_wait > 0:
                await asyncio.sleep(post_launch_wait)
            return True, "Launched via cmd activity start-activity"
        last_error = err or out or f"cmd activity start-activity exited with {rc}"
        logger.debug("Tier 2 launch failed for %s: %s", package, last_error)

        # Tier 3: monkey launcher + am start VIEW
        monkey_cmd = (
            f"monkey -p {q_pkg} -c android.intent.category.LAUNCHER 1"
        )
        rc_m, out_m, err_m = await self.run_root(monkey_cmd, timeout=20.0)
        if rc_m == 0:
            await asyncio.sleep(3)
            rc, out, err = await self.run_root(cmd1, timeout=20.0)
            if _is_am_success(rc, out, err):
                if post_launch_wait > 0:
                    await asyncio.sleep(post_launch_wait)
                return True, "Launched via monkey + am start"
            last_error = err or out or f"monkey + am start exited with {rc}"
        else:
            last_error = err_m or out_m or f"monkey exited with {rc_m}"

        logger.warning("All launch tiers failed for %s: %s", package, last_error)
        return False, last_error

    async def _reap_hung_screencap(self) -> None:
        """Kill any orphaned /system/bin/screencap processes left behind after a timeout."""
        await self.run_root("pkill -9 screencap 2>/dev/null || true", timeout=5.0)

    async def _ensure_display_awake(self) -> bool:
        """Wake the display only when dumpsys reports it is asleep, dozing, or off."""
        rc, out, _ = await self.run_root(
            "dumpsys power | grep -E 'mWakefulness=|Display Power:'",
            timeout=5.0,
        )
        if rc != 0 or not out:
            rc, out, _ = await self.run_root(
                "dumpsys display | grep -E 'mScreenState=|Display State='",
                timeout=5.0,
            )

        lower = (out or "").lower()
        is_asleep = any(
            token in lower
            for token in (
                "mwakefulness=asleep",
                "mwakefulness=dozing",
                "state=off",
                "mscreenstate=off",
            )
        )
        if not is_asleep:
            return False

        logger.info("Display appears asleep/dozing before screenshot; waking screen")
        await self.run_root(
            "svc power stayon true; input keyevent KEYCODE_WAKEUP",
            timeout=5.0,
        )
        await asyncio.sleep(0.3)
        return True

    async def _cleanup_stale_screenshots(self) -> None:
        """Remove stale temp screenshot files (>10 min old) in Termux tmp and /data/local/tmp."""
        removed_local = await asyncio.to_thread(_cleanup_local_temp_shots)
        if removed_local:
            logger.debug("Pruned %d stale local temp screenshot(s)", removed_local)

        cleanup_cmd = (
            "find /data/local/tmp -maxdepth 1 "
            "\\( -name 'rowatch_cap_*.png' -o -name 'rowatch_shot_*.png' \\) "
            "-type f -mmin +10 -delete 2>/dev/null || "
            "find /data/local/tmp -maxdepth 1 "
            "\\( -name 'rowatch_cap_*.png' -o -name 'rowatch_shot_*.png' \\) "
            "-type f -mmin +10 -exec rm -f {} + 2>/dev/null || true"
        )
        await self.run_root(cleanup_cmd, timeout=10.0)

    async def capture_screenshot(
        self, shot_dir: str = "/sdcard/.rowatch_shots"
    ) -> Optional[str]:
        """Capture a PNG screenshot using a multi-tier pipeline with validation and cleanup.

        Tiers:
        1. /data/local/tmp staging -> copy to Termux tempdir -> chmod 644 -> remove staging.
        2. Direct binary stdout pipe from ``/system/bin/screencap -p`` into Termux tempdir.
        3. Fallback to ``shot_dir`` (if configured) with immediate cleanup of intermediate files.
        """
        await self._cleanup_stale_screenshots()
        await self._ensure_display_awake()

        cap_id = uuid.uuid4().hex
        temp_dir = tempfile.gettempdir()

        # --- Tier 1: /data/local/tmp staging -> Termux temp file (avoids /sdcard FUSE) ---
        staging_path = f"/data/local/tmp/rowatch_cap_{cap_id}.png"
        local_path = os.path.join(temp_dir, f"rowatch_shot_{cap_id}.png")
        q_staging = shlex.quote(staging_path)
        q_local = shlex.quote(local_path)

        tier1_cmd = (
            f"/system/bin/screencap -p {q_staging} "
            f"&& cp {q_staging} {q_local} "
            f"&& chmod 644 {q_local}; "
            f"_rc=$?; rm -f {q_staging}; exit $_rc"
        )
        rc, _, err = await self.run_root(tier1_cmd, timeout=20.0)
        if rc == 0 and _is_valid_png_file(local_path):
            return local_path

        logger.warning(
            "Screenshot Tier 1 (/data/local/tmp) failed (rc=%s): %s",
            rc,
            err or "invalid or empty PNG output",
        )
        _safe_unlink(local_path)
        if rc == -1 and "timed out" in err.lower():
            await self._reap_hung_screencap()

        # --- Tier 2: Direct binary stdout pipe from /system/bin/screencap -p ---
        pipe_path = os.path.join(temp_dir, f"rowatch_shot_{uuid.uuid4().hex}.png")
        rc_b, stdout_b, err_b = await self.run_root_bytes(
            "/system/bin/screencap -p", timeout=20.0
        )
        if rc_b == 0 and _is_valid_png_bytes(stdout_b):
            try:
                await asyncio.to_thread(Path(pipe_path).write_bytes, stdout_b)
                if _is_valid_png_file(pipe_path):
                    return pipe_path
            except OSError as exc:
                logger.warning(
                    "Screenshot Tier 2 (stdout pipe) failed writing %s: %s",
                    pipe_path,
                    exc,
                )
            _safe_unlink(pipe_path)
        else:
            logger.warning(
                "Screenshot Tier 2 (stdout pipe) failed (rc=%s, bytes=%d): %s",
                rc_b,
                len(stdout_b),
                err_b or "invalid or empty PNG stream",
            )
            if rc_b == -1 and "timed out" in err_b.lower():
                await self._reap_hung_screencap()

        # --- Tier 3: Fallback to configured shot_dir (e.g. /sdcard/.rowatch_shots) ---
        clean_dir = (shot_dir or "").strip().rstrip("/")
        if not clean_dir:
            logger.warning("Screenshot Tier 3 skipped: no shot_dir configured")
            return None

        q_dir = shlex.quote(clean_dir)
        await self.run_root(f"mkdir -p {q_dir}", timeout=10.0)
        await self.run_root(
            f"find {q_dir} -maxdepth 1 -name 'shot_*.png' -type f -mmin +10 -delete 2>/dev/null "
            f"|| find {q_dir} -maxdepth 1 -name 'shot_*.png' -type f -mmin +10 -exec rm -f {{}} + 2>/dev/null "
            f"|| true",
            timeout=10.0,
        )

        shot_path = f"{clean_dir}/shot_{int(time.time())}_{uuid.uuid4().hex[:8]}.png"
        q_path = shlex.quote(shot_path)

        rc3, _, err3 = await self.run_root(
            f"/system/bin/screencap -p {q_path} && chmod 644 {q_path}",
            timeout=20.0,
        )
        if rc3 != 0:
            logger.warning(
                "Screenshot Tier 3 (%s) failed (rc=%s): %s",
                clean_dir,
                rc3,
                err3 or "screencap exited non-zero",
            )
            await self.run_root(f"rm -f {q_path}", timeout=5.0)
            if rc3 == -1 and "timed out" in err3.lower():
                await self._reap_hung_screencap()
            return None

        if _is_valid_png_file(shot_path):
            return shot_path

        # Direct read failed (e.g. FUSE permission); copy to Termux temp dir and remove shot_dir copy
        tmp_shot = os.path.join(temp_dir, f"rowatch_shot_{uuid.uuid4().hex}.png")
        q_tmp = shlex.quote(tmp_shot)
        rc_cp, _, err_cp = await self.run_root(
            f"cp {q_path} {q_tmp} && chmod 644 {q_tmp}; _rc=$?; rm -f {q_path}; exit $_rc",
            timeout=10.0,
        )
        if rc_cp == 0 and _is_valid_png_file(tmp_shot):
            return tmp_shot

        logger.warning(
            "Screenshot Tier 3 (%s) copy/validation failed (rc=%s): %s",
            clean_dir,
            rc_cp,
            err_cp or "invalid or empty PNG output",
        )
        _safe_unlink(tmp_shot)
        await self.run_root(f"rm -f {q_path}", timeout=5.0)
        return None

    async def _read_proc_or_root(self, path: str) -> Optional[str]:
        """Read a /proc or /sys file directly, falling back to root cat on Android 10+ SELinux."""
        text = await asyncio.to_thread(_read_text_file, path)
        if text:
            return text
        rc, out, _ = await self.run_root(f"cat {shlex.quote(path)}", timeout=5.0)
        if rc == 0 and out.strip():
            return out
        return None

    async def get_system_metrics(self) -> SystemMetrics:
        """Collect CPU%, memory usage, uptime, and optional battery/thermal temperature."""
        cpu_percent = 0.0
        stat1 = await self._read_proc_or_root("/proc/stat")
        if stat1:
            sample1 = _parse_proc_stat_cpu(stat1)
            if sample1 is not None:
                await asyncio.sleep(1.0)
                stat2 = await self._read_proc_or_root("/proc/stat")
                if stat2:
                    sample2 = _parse_proc_stat_cpu(stat2)
                    if sample2 is not None:
                        delta_idle = sample2[0] - sample1[0]
                        delta_total = sample2[1] - sample1[1]
                        if delta_total > 0:
                            cpu_percent = round(
                                max(0.0, min(100.0, (1.0 - delta_idle / delta_total) * 100.0)),
                                1,
                            )

        mem_text = await self._read_proc_or_root("/proc/meminfo")
        mem_used_gb, mem_total_gb = _parse_meminfo(mem_text) if mem_text else (0.0, 0.0)

        uptime_text = await self._read_proc_or_root("/proc/uptime")
        uptime_hours = _parse_uptime_hours(uptime_text) if uptime_text else 0.0

        battery_temp_c = await self._read_temperature()

        return SystemMetrics(
            cpu_percent=cpu_percent,
            mem_used_gb=mem_used_gb,
            mem_total_gb=mem_total_gb,
            uptime_hours=uptime_hours,
            battery_temp_c=battery_temp_c,
        )

    async def _read_temperature(self) -> Optional[float]:
        """Read battery or SoC thermal temperature in Celsius if available."""
        battery_paths = [
            "/sys/class/power_supply/battery/temp",
            "/sys/class/power_supply/bms/temp",
        ]
        for path in battery_paths:
            raw = await self._read_proc_or_root(path)
            if raw:
                try:
                    val = float(raw.strip())
                    # Android battery sysfs reports tenths of a degree C (e.g. 345 -> 34.5 C)
                    return round(val / 10.0 if abs(val) > 100 else val, 1)
                except ValueError:
                    continue

        thermal_raw = await self._read_proc_or_root(
            "/sys/class/thermal/thermal_zone0/temp"
        )
        if thermal_raw:
            try:
                val = float(thermal_raw.strip())
                return round(val / 1000.0 if abs(val) > 1000 else val, 1)
            except ValueError:
                pass

        return None

    async def reboot_device(self) -> bool:
        """Reboot the Android device via root."""
        rc, _, err = await self.run_root("reboot", timeout=10.0)
        if rc == 0:
            return True
        logger.debug("reboot command failed (rc=%s): %s; trying sys.powerctl", rc, err)
        rc2, _, err2 = await self.run_root("setprop sys.powerctl reboot", timeout=10.0)
        if rc2 != 0:
            logger.error("Fallback reboot failed (rc=%s): %s", rc2, err2)
        return rc2 == 0
