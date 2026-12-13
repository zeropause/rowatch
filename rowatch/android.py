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

    async def capture_screenshot(
        self, shot_dir: str = "/sdcard/.rowatch_shots"
    ) -> Optional[str]:
        """Capture a PNG screenshot via screencap, verify PNG header, and prune >24h files."""
        clean_dir = shot_dir.rstrip("/") or "/sdcard/.rowatch_shots"
        q_dir = shlex.quote(clean_dir)

        await self.run_root(f"mkdir -p {q_dir}", timeout=10.0)
        # Prune screenshots older than 24 hours (1440 minutes)
        await self.run_root(
            f"find {q_dir} -maxdepth 1 -name 'shot_*.png' -type f -mmin +1440 -delete",
            timeout=10.0,
        )

        shot_path = f"{clean_dir}/shot_{int(time.time())}.png"
        q_path = shlex.quote(shot_path)

        rc, _, err = await self.run_root(
            f"/system/bin/screencap -p {q_path}", timeout=20.0
        )
        if rc != 0:
            logger.warning("screencap failed (rc=%s): %s", rc, err)
            return None

        # Make readable by Termux user if needed
        await self.run_root(f"chmod 644 {q_path}", timeout=5.0)

        # Validate 8-byte PNG magic header and ensure Termux can read the file
        final_path = shot_path
        is_valid = False
        try:
            with open(shot_path, "rb") as fh:
                header = fh.read(8)
                is_valid = header == _PNG_MAGIC
        except OSError as exc:
            logger.debug(
                "Could not read screenshot directly (%s); copying to temp via root",
                exc,
            )
            tmp_shot = os.path.join(
                tempfile.gettempdir(), f"rowatch_shot_{uuid.uuid4().hex}.png"
            )
            q_tmp = shlex.quote(tmp_shot)
            rc_cp, _, _ = await self.run_root(
                f"cp {q_path} {q_tmp} && chmod 644 {q_tmp}", timeout=10.0
            )
            if rc_cp == 0:
                try:
                    with open(tmp_shot, "rb") as fh:
                        header = fh.read(8)
                        is_valid = header == _PNG_MAGIC
                    if is_valid:
                        final_path = tmp_shot
                    else:
                        os.unlink(tmp_shot)
                except OSError:
                    is_valid = False

        if not is_valid:
            logger.warning("Captured screenshot failed PNG header check: %s", shot_path)
            await self.run_root(f"rm -f {q_path}", timeout=5.0)
            return None

        return final_path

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
