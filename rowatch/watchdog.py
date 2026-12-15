"""Async watchdog manager with process + Presence API health checks and backoff."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import Awaitable, Callable, Optional

from rowatch.android import AndroidController
from rowatch.config import AppConfig, InstanceConfig
from rowatch.roblox_presence import (
    PresenceResult,
    PresenceType,
    RobloxCookieExtractor,
    RobloxPresenceClient,
)

logger = logging.getLogger("rowatch.watchdog")

AlertCallback = Callable[[str, str, str], Awaitable[None]]
StateChangeCallback = Callable[[], Awaitable[None]]


class InstanceStatus(str, Enum):
    """Lifecycle and health status of a monitored Roblox instance."""

    STARTING = "starting"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    DOWN = "down"
    RECONNECTING = "reconnecting"
    COOLDOWN = "cooldown"
    PAUSED = "paused"


@dataclass
class InstanceState:
    """Mutable runtime state for a single monitored Roblox instance."""

    package: str
    label: str
    status: InstanceStatus = InstanceStatus.STARTING
    process_alive: bool = False
    presence_type: PresenceType = PresenceType.UNKNOWN
    user_id: Optional[int] = None
    username: Optional[str] = None
    last_location: str = ""
    place_id: Optional[int] = None
    consecutive_failures: int = 0
    restart_count: int = 0
    last_check_ts: float = 0.0
    last_launch_ts: float = 0.0
    cooldown_until_ts: float = 0.0
    paused: bool = False
    last_error: str = ""
    last_healthy_ts: float = 0.0

    @property
    def uptime_since_launch(self) -> float:
        """Seconds elapsed since the last launch, or 0.0 if never launched."""
        if self.last_launch_ts <= 0:
            return 0.0
        return max(0.0, time.time() - self.last_launch_ts)


class WatchdogManager:
    """Coordinates health monitoring and serialized reconnects across Roblox instances."""

    _COOKIE_REFRESH_COOLDOWN_SEC: float = 60.0

    def __init__(
        self,
        config: AppConfig,
        android: AndroidController,
        presence_client: RobloxPresenceClient,
        cookie_extractor: Optional[RobloxCookieExtractor] = None,
        on_alert: Optional[AlertCallback] = None,
        on_state_change: Optional[StateChangeCallback] = None,
    ) -> None:
        self.config = config
        self.android = android
        self.presence_client = presence_client
        self.cookie_extractor = cookie_extractor
        self._on_alert = on_alert
        self._on_state_change = on_state_change

        self._configs: dict[str, InstanceConfig] = {}
        self._states: dict[str, InstanceState] = {}
        self._cookies: dict[str, str] = {}
        self._instance_locks: dict[str, asyncio.Lock] = {}
        self._backoff_attempts: dict[str, int] = {}

        for inst in config.instances:
            self._configs[inst.package] = inst
            self._states[inst.package] = InstanceState(
                package=inst.package,
                label=inst.label,
                user_id=inst.user_id,
            )
            if inst.cookie:
                self._cookies[inst.package] = inst.cookie
            self._instance_locks[inst.package] = asyncio.Lock()
            self._backoff_attempts[inst.package] = 0

        self._global_launch_lock = asyncio.Lock()
        self._running = False
        self._stop_event = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None
        self._last_cookie_refresh_ts: float = 0.0

    async def start(self) -> None:
        """Start the background monitoring loop."""
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        self._task = asyncio.create_task(self._monitor_loop(), name="rowatch-watchdog")
        logger.info(
            "Watchdog started (%d instance(s), interval=%ds)",
            len(self._states),
            self.config.watchdog.check_interval_sec,
        )

    async def stop(self) -> None:
        """Stop the background monitoring loop cleanly."""
        if not self._running:
            return
        self._running = False
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("Watchdog stopped")

    async def _monitor_loop(self) -> None:
        while self._running:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Unhandled error in watchdog check cycle: %s", exc)

            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.config.watchdog.check_interval_sec,
                )
            except asyncio.TimeoutError:
                continue

    async def _emit_alert(self, level: str, title: str, message: str) -> None:
        if self._on_alert is None:
            return
        try:
            await self._on_alert(level, title, message)
        except Exception as exc:
            logger.warning("on_alert callback failed: %s", exc)

    async def _notify_state_change(self) -> None:
        if self._on_state_change is None:
            return
        try:
            await self._on_state_change()
        except Exception as exc:
            logger.warning("on_state_change callback failed: %s", exc)

    def _is_cookie_refresh_needed(self) -> bool:
        return getattr(self.presence_client, "cookie_refresh_needed", False) is True

    def _clear_cookie_refresh_flag(self) -> None:
        clear_fn = getattr(self.presence_client, "clear_cookie_refresh_flag", None)
        if callable(clear_fn):
            clear_fn()
        elif isinstance(getattr(self.presence_client, "cookie_refresh_needed", None), bool):
            setattr(self.presence_client, "cookie_refresh_needed", False)

    async def _refresh_cookies_from_root(self, packages: list[str]) -> bool:
        """Re-extract cookies from root WebView DBs after an auth failure."""
        if (
            not self.config.watchdog.extract_cookies_from_root
            or self.cookie_extractor is None
        ):
            return False

        now_mono = time.monotonic()
        if (
            self._last_cookie_refresh_ts > 0
            and (now_mono - self._last_cookie_refresh_ts) < self._COOKIE_REFRESH_COOLDOWN_SEC
        ):
            return False
        self._last_cookie_refresh_ts = now_mono

        updated = False
        for pkg in packages:
            try:
                fresh = await self.cookie_extractor.extract_cookie(pkg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Failed to re-extract cookie for %s: %s", pkg, exc)
                continue

            if fresh and fresh != self._cookies.get(pkg):
                self._cookies[pkg] = fresh
                updated = True
                logger.info("Refreshed .ROBLOSECURITY cookie from root for %s", pkg)

        return updated

    async def _resolve_identity(self, package: str) -> None:
        """Resolve user_id/username from configured or root-extracted cookie if needed."""
        state = self._states[package]
        if state.user_id is not None:
            return

        cookie = self._cookies.get(package)
        if (
            not cookie
            and self.config.watchdog.extract_cookies_from_root
            and self.cookie_extractor is not None
        ):
            cookie = await self.cookie_extractor.extract_cookie(package)
            if cookie:
                self._cookies[package] = cookie

        if not cookie:
            return

        auth = await self.presence_client.get_authenticated_user(cookie)
        if auth is None and self._is_cookie_refresh_needed():
            self._clear_cookie_refresh_flag()
            if (
                self.config.watchdog.extract_cookies_from_root
                and self.cookie_extractor is not None
            ):
                fresh_cookie = await self.cookie_extractor.extract_cookie(package)
                if fresh_cookie and fresh_cookie != cookie:
                    self._cookies[package] = fresh_cookie
                    logger.info(
                        "Re-extracted .ROBLOSECURITY cookie for %s after auth failure; retrying lookup",
                        package,
                    )
                    auth = await self.presence_client.get_authenticated_user(fresh_cookie)
                else:
                    self._cookies.pop(package, None)

        if auth is not None:
            state.user_id, state.username = auth
            logger.info(
                "Resolved Roblox identity for %s (%s): %s (ID: %d)",
                state.label,
                package,
                state.username,
                state.user_id,
            )

    async def check_once(self) -> None:
        """Perform one full health-check cycle across all non-paused instances."""
        wd = self.config.watchdog
        active_packages = [
            pkg for pkg, st in self._states.items() if not st.paused
        ]
        if not active_packages:
            return

        # 1. Check local process status & resolve user identities (isolated per instance)
        process_status: dict[str, bool] = {}
        errored_packages: set[str] = set()
        for pkg in active_packages:
            try:
                process_status[pkg] = await self.android.is_process_running(pkg)
                if wd.use_presence_api:
                    await self._resolve_identity(pkg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception(
                    "Unexpected error checking instance %s: %s", pkg, exc
                )
                self._states[pkg].last_error = f"Check error: {exc}"
                errored_packages.add(pkg)

        checkable_packages = [
            pkg for pkg in active_packages if pkg not in errored_packages
        ]

        # 2. Batch Roblox Presence API lookup for instances with known user_id
        presences: dict[int, PresenceResult] = {}
        if wd.use_presence_api and checkable_packages:
            user_ids = [
                self._states[pkg].user_id
                for pkg in checkable_packages
                if self._states[pkg].user_id is not None
            ]
            if user_ids:
                valid_uids = [uid for uid in user_ids if uid is not None]
                shared_cookie = next(iter(self._cookies.values()), None)
                try:
                    presences = await self.presence_client.get_presences(
                        valid_uids,
                        cookie=shared_cookie,
                    )
                    auth_failed = self._is_cookie_refresh_needed() or any(
                        getattr(p, "auth_failed", False) is True
                        for p in presences.values()
                    )
                    if auth_failed:
                        self._clear_cookie_refresh_flag()
                        if await self._refresh_cookies_from_root(checkable_packages):
                            refreshed_cookie = next(iter(self._cookies.values()), None)
                            presences = await self.presence_client.get_presences(
                                valid_uids,
                                cookie=refreshed_cookie,
                            )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.exception("Unexpected error querying Roblox Presence API: %s", exc)
                    presences = {}

        # 3. Evaluate health and trigger reconnects if needed (isolated per instance)
        reconnect_targets: list[tuple[str, str]] = []
        now = time.time()

        for pkg in checkable_packages:
            state = self._states[pkg]
            inst = self._configs[pkg]
            try:
                prev_status = state.status

                alive = process_status[pkg]
                state.process_alive = alive
                state.last_check_ts = now

                # Check optional max uptime restart
                if (
                    wd.max_uptime_sec > 0
                    and state.last_launch_ts > 0
                    and (now - state.last_launch_ts) >= wd.max_uptime_sec
                ):
                    reconnect_targets.append((pkg, "max_uptime"))
                    continue

                in_grace = (
                    state.last_launch_ts > 0
                    and (now - state.last_launch_ts) < wd.launch_grace_period_sec
                )

                healthy = True
                skip_failure_count = False
                failure_reason = ""

                if not alive:
                    healthy = False
                    failure_reason = "Process not running"
                elif wd.use_presence_api and state.user_id is not None:
                    pres = presences.get(state.user_id)
                    if pres is not None:
                        state.presence_type = pres.presence_type
                        state.last_location = pres.last_location
                        state.place_id = pres.place_id

                        if pres.error:
                            # Do not falsely restart on Presence API blip/429
                            logger.debug(
                                "Presence API error for %s: %s (skipping failure count)",
                                state.label,
                                pres.error,
                            )
                            skip_failure_count = True
                        elif pres.presence_type == PresenceType.IN_GAME:
                            if (
                                inst.expected_place_id is not None
                                and pres.place_id is not None
                                and pres.place_id != inst.expected_place_id
                            ):
                                if in_grace:
                                    skip_failure_count = True
                                else:
                                    healthy = False
                                    failure_reason = (
                                        f"Wrong place_id {pres.place_id} "
                                        f"(expected {inst.expected_place_id})"
                                    )
                            else:
                                healthy = True
                        else:
                            if in_grace:
                                skip_failure_count = True
                            else:
                                healthy = False
                                failure_reason = (
                                    f"Presence is {pres.presence_type.name} (not IN_GAME)"
                                )
                    else:
                        skip_failure_count = True

                if skip_failure_count:
                    if in_grace and state.status != InstanceStatus.HEALTHY:
                        state.status = InstanceStatus.STARTING
                    continue

                if healthy:
                    state.consecutive_failures = 0
                    self._backoff_attempts[pkg] = 0
                    state.cooldown_until_ts = 0.0
                    state.last_error = ""
                    state.last_healthy_ts = now
                    state.status = InstanceStatus.HEALTHY

                    if prev_status in (
                        InstanceStatus.DOWN,
                        InstanceStatus.DEGRADED,
                        InstanceStatus.COOLDOWN,
                        InstanceStatus.RECONNECTING,
                    ):
                        await self._emit_alert(
                            "success",
                            f"{state.label} Recovered",
                            f"Instance `{state.label}` ({pkg}) is back online and healthy.",
                        )
                else:
                    state.consecutive_failures += 1
                    state.last_error = failure_reason

                    if state.consecutive_failures < wd.fail_threshold:
                        state.status = InstanceStatus.DEGRADED
                        logger.info(
                            "%s degraded (%d/%d): %s",
                            state.label,
                            state.consecutive_failures,
                            wd.fail_threshold,
                            failure_reason,
                        )
                    else:
                        if now < state.cooldown_until_ts:
                            state.status = InstanceStatus.COOLDOWN
                        else:
                            state.status = InstanceStatus.DOWN
                            reconnect_targets.append((pkg, failure_reason))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception(
                    "Unexpected error evaluating health for %s: %s", pkg, exc
                )
                state.last_error = f"Evaluation error: {exc}"

        await self._notify_state_change()

        for pkg, reason in reconnect_targets:
            try:
                await self.reconnect_instance(pkg, reason=reason)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception(
                    "Unexpected error reconnecting %s: %s", pkg, exc
                )
                self._states[pkg].last_error = f"Reconnect error: {exc}"

    async def reconnect_instance(
        self, package: str, reason: str = "manual"
    ) -> tuple[bool, str]:
        """Force-stop and relaunch a single Roblox instance with serialized locking."""
        state = self._states.get(package)
        inst = self._configs.get(package)
        if state is None or inst is None:
            return False, f"Unknown package: {package}"

        url = self.config.get_effective_url(inst)
        if not url:
            msg = f"No private_url configured for {state.label} ({package})"
            state.last_error = msg
            return False, msg

        inst_lock = self._instance_locks[package]
        async with inst_lock:
            async with self._global_launch_lock:
                state.status = InstanceStatus.RECONNECTING
                await self._notify_state_change()

                logger.warning(
                    "Reconnecting %s (%s) — reason: %s",
                    state.label,
                    package,
                    reason,
                )
                await self._emit_alert(
                    "warning",
                    f"Reconnecting {state.label}",
                    f"Restarting `{state.label}` ({package}). Reason: {reason}",
                )

                try:
                    await self.android.force_stop(package)
                    await asyncio.sleep(1.0)

                    ok, detail = await self.android.launch_roblox(
                        package=package,
                        url=url,
                        post_launch_wait=self.config.watchdog.post_launch_wait_sec,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.exception(
                        "Unexpected error during force_stop/launch for %s: %s",
                        package,
                        exc,
                    )
                    ok, detail = False, f"Unexpected error: {exc}"

                now = time.time()
                if ok:
                    state.restart_count += 1
                    state.last_launch_ts = now
                    state.consecutive_failures = 0
                    state.process_alive = True
                    state.last_error = ""
                    state.status = InstanceStatus.STARTING

                    # Track consecutive reconnect attempts until HEALTHY resets it
                    attempts = self._backoff_attempts.get(package, 0) + 1
                    self._backoff_attempts[package] = attempts
                    if attempts >= 2:
                        cooldown = min(
                            self.config.watchdog.cooldown_base_sec
                            * (2 ** (attempts - 2)),
                            self.config.watchdog.max_cooldown_sec,
                        )
                        state.cooldown_until_ts = now + cooldown

                    logger.info(
                        "Relaunched %s (%s): %s (restarts=%d)",
                        state.label,
                        package,
                        detail,
                        state.restart_count,
                    )
                    await self._emit_alert(
                        "info",
                        f"Launched {state.label}",
                        f"`{state.label}` relaunched ({detail}). Waiting for game load.",
                    )
                else:
                    attempts = self._backoff_attempts.get(package, 0) + 1
                    self._backoff_attempts[package] = attempts
                    cooldown = min(
                        self.config.watchdog.cooldown_base_sec * (2 ** (attempts - 1)),
                        self.config.watchdog.max_cooldown_sec,
                    )
                    state.cooldown_until_ts = now + cooldown
                    state.last_error = detail
                    state.status = InstanceStatus.COOLDOWN

                    logger.error(
                        "Failed to relaunch %s (%s): %s (cooldown=%ds)",
                        state.label,
                        package,
                        detail,
                        cooldown,
                    )
                    await self._emit_alert(
                        "error",
                        f"Reconnect Failed: {state.label}",
                        f"Failed to launch `{state.label}`: {detail}. "
                        f"Cooldown: {cooldown}s.",
                    )

                await self._notify_state_change()
                return ok, detail

    async def reconnect_all(
        self, reason: str = "manual"
    ) -> list[tuple[str, bool, str]]:
        """Reconnect all configured instances sequentially."""
        results: list[tuple[str, bool, str]] = []
        for pkg in list(self._states.keys()):
            ok, detail = await self.reconnect_instance(pkg, reason=reason)
            results.append((pkg, ok, detail))
        return results

    def pause_all(self) -> None:
        """Pause monitoring for all instances."""
        for pkg in self._states:
            self.pause_instance(pkg)

    def resume_all(self) -> None:
        """Resume monitoring for all instances."""
        for pkg in self._states:
            self.resume_instance(pkg)

    def is_all_paused(self) -> bool:
        """Return True if all configured instances are currently paused."""
        return bool(self._states) and all(st.paused for st in self._states.values())

    def pause_instance(self, package: str) -> None:
        """Pause monitoring for a single instance."""
        state = self._states.get(package)
        if state is None:
            return
        state.paused = True
        state.status = InstanceStatus.PAUSED

    def resume_instance(self, package: str) -> None:
        """Resume monitoring for a single instance."""
        state = self._states.get(package)
        if state is None:
            return
        state.paused = False
        if state.status == InstanceStatus.PAUSED:
            state.status = InstanceStatus.STARTING

    def get_states(self) -> list[InstanceState]:
        """Return a list of all instance states in configuration order."""
        return list(self._states.values())

    def get_state(self, package: str) -> Optional[InstanceState]:
        """Return the state for a single package, or None if not found."""
        return self._states.get(package)
