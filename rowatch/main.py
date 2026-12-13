"""Main CLI entrypoint and lifecycle orchestrator for RoWatch."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Any, Optional

from rowatch.android import AndroidController
from rowatch.config import AppConfig, load_config
from rowatch.discord_bot import (
    DiscordNotifier,
    RoWatchBot,
    _call_maybe_async,
    _get_hourly_snapshot_interval,
    _get_screenshot_dir,
    _is_hourly_snapshot_enabled,
)
from rowatch.logging_setup import setup_logging
from rowatch.roblox_presence import RobloxCookieExtractor, RobloxPresenceClient
from rowatch.state_store import StateStore
from rowatch.watchdog import WatchdogManager

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# Single-instance PID lockfile
# ----------------------------------------------------------------------


def _is_pid_running(pid: int) -> bool:
    """Return True if a process with ``pid`` appears to be running."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                STILL_ACTIVE = 259
                if ctypes.windll.kernel32.GetExitCodeProcess(
                    handle, ctypes.byref(exit_code)
                ):
                    return exit_code.value == STILL_ACTIVE
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return False

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class PidLockFile:
    """Simple cross-platform PID lockfile to prevent duplicate RoWatch processes."""

    def __init__(self, path: str | Path = "rowatch.pid") -> None:
        self.path = Path(path)
        self._acquired = False

    def acquire(self) -> bool:
        if self.path.exists():
            try:
                existing_raw = self.path.read_text(encoding="utf-8").strip()
                existing_pid = int(existing_raw)
            except (OSError, ValueError):
                existing_pid = -1

            if existing_pid > 0 and existing_pid != os.getpid() and _is_pid_running(existing_pid):
                logger.error(
                    "Another RoWatch instance is already running (PID %d, lockfile %s).",
                    existing_pid,
                    self.path,
                )
                return False

            logger.warning(
                "Removing stale PID lockfile %s (previous PID %s).",
                self.path,
                existing_pid,
            )

        if str(self.path.parent) not in ("", "."):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(f"{os.getpid()}\n", encoding="utf-8")
        self._acquired = True
        return True

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        try:
            if self.path.exists():
                current = self.path.read_text(encoding="utf-8").strip()
                if current == str(os.getpid()):
                    self.path.unlink()
        except OSError as exc:
            logger.debug("Failed to remove PID lockfile %s: %s", self.path, exc)


# ----------------------------------------------------------------------
# Headless hourly snapshot loop (when Discord bot token is omitted)
# ----------------------------------------------------------------------


async def _headless_snapshot_loop(
    config: AppConfig,
    android: AndroidController,
    watchdog: WatchdogManager,
    notifier: DiscordNotifier,
    shutdown_event: asyncio.Event,
) -> None:
    interval = _get_hourly_snapshot_interval(config)
    logger.info("Headless hourly snapshot loop started (interval=%ss).", interval)
    while not shutdown_event.is_set():
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
            break
        except asyncio.TimeoutError:
            pass

        try:
            shot_dir = _get_screenshot_dir(config)
            screenshot_path, metrics = await asyncio.gather(
                _call_maybe_async(android.capture_screenshot, shot_dir, offload_sync=True),
                _call_maybe_async(android.get_system_metrics, offload_sync=True),
            )
            await notifier.send_snapshot(
                title="Scheduled Snapshot",
                metrics=metrics,
                states=watchdog.get_states(),
                screenshot_path=screenshot_path,
            )
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Headless snapshot failed: %s", exc)


# ----------------------------------------------------------------------
# Application runner
# ----------------------------------------------------------------------


async def run_app(config: AppConfig) -> int:
    """Wire up all RoWatch components and run until SIGINT/SIGTERM."""
    shutdown_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_shutdown(sig_name: str) -> None:
        if not shutdown_event.is_set():
            logger.info("Received %s; shutting down RoWatch gracefully...", sig_name)
            shutdown_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_shutdown, sig.name)
        except NotImplementedError:
            # Windows event loop does not support add_signal_handler.
            signal.signal(
                sig,
                lambda s, _f, name=sig.name: loop.call_soon_threadsafe(
                    _request_shutdown, name
                ),
            )

    android = AndroidController()
    cookie_extractor = RobloxCookieExtractor(android)
    presence_client = RobloxPresenceClient()

    state_file = getattr(config, "state_file", "rowatch_state.json") or "rowatch_state.json"
    state_store = StateStore(state_file=state_file)

    notifier = DiscordNotifier(config)
    bot: Optional[RoWatchBot] = None

    async def on_alert(
        level: str,
        title: str,
        message: str,
        screenshot_path: Optional[str] = None,
    ) -> None:
        await notifier.send_alert(
            level=level,
            title=title,
            message=message,
            screenshot_path=screenshot_path,
        )

    async def on_state_change(*_args: Any, **_kwargs: Any) -> None:
        if bot is not None:
            await bot.request_panel_refresh()

    watchdog = WatchdogManager(
        config=config,
        android=android,
        presence_client=presence_client,
        cookie_extractor=cookie_extractor,
        on_alert=on_alert,
        on_state_change=on_state_change,
    )

    # Restore persisted pause state across restarts
    if state_store.get_local("paused", False):
        logger.info("Restoring persisted PAUSED watchdog state from StateStore.")
        await _call_maybe_async(watchdog.pause_all)

    bot_token = (getattr(config.discord, "bot_token", "") or "").strip()
    bot_task: Optional[asyncio.Task[None]] = None
    headless_snapshot_task: Optional[asyncio.Task[None]] = None

    try:
        await _call_maybe_async(watchdog.start)

        if bot_token:
            bot = RoWatchBot(
                config=config,
                watchdog=watchdog,
                android=android,
                state_store=state_store,
                notifier=notifier,
            )
            notifier.attach_bot(bot)

            logger.info("Starting RoWatch with Discord Bot control panel enabled.")
            bot_task = asyncio.create_task(bot.start(bot_token))
            shutdown_waiter = asyncio.create_task(shutdown_event.wait())

            done, pending = await asyncio.wait(
                {bot_task, shutdown_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )

            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

            if bot_task in done:
                exc = bot_task.exception()
                if exc is not None:
                    logger.error("Discord bot exited with error: %s", exc)
                    return 1
        else:
            webhook_url = (getattr(config.discord, "webhook_url", "") or "").strip()
            logger.warning(
                "DISCORD_BOT_TOKEN is empty; running in headless watchdog + webhook-only mode "
                "(webhook configured=%s).",
                bool(webhook_url),
            )
            if _is_hourly_snapshot_enabled(config):
                headless_snapshot_task = asyncio.create_task(
                    _headless_snapshot_loop(
                        config=config,
                        android=android,
                        watchdog=watchdog,
                        notifier=notifier,
                        shutdown_event=shutdown_event,
                    )
                )
            await shutdown_event.wait()

        return 0
    finally:
        logger.info("Stopping RoWatch services...")

        if headless_snapshot_task is not None and not headless_snapshot_task.done():
            headless_snapshot_task.cancel()
            await asyncio.gather(headless_snapshot_task, return_exceptions=True)

        try:
            await _call_maybe_async(watchdog.stop)
        except Exception as exc:
            logger.warning("Error stopping watchdog: %s", exc)

        if bot is not None and not bot.is_closed():
            try:
                await bot.close()
            except Exception as exc:
                logger.warning("Error closing Discord bot: %s", exc)

        if bot_task is not None and not bot_task.done():
            bot_task.cancel()
            await asyncio.gather(bot_task, return_exceptions=True)

        try:
            await notifier.close()
        except Exception as exc:
            logger.warning("Error closing DiscordNotifier: %s", exc)

        try:
            await _call_maybe_async(presence_client.close)
        except Exception as exc:
            logger.warning("Error closing RobloxPresenceClient: %s", exc)

        logger.info("RoWatch shutdown complete.")


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="rowatch",
        description="RoWatch — Roblox Android Watchdog & Discord Control Panel",
    )
    parser.add_argument(
        "--config",
        default="config.json",
        help="Path to JSON configuration file (default: config.json)",
    )
    parser.add_argument(
        "--env",
        default=".env",
        help="Path to .env file for secrets/overrides (default: .env)",
    )
    parser.add_argument(
        "--pid-file",
        default="rowatch.pid",
        help="Path to single-instance PID lockfile (default: rowatch.pid)",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        help="Optional log level override (DEBUG, INFO, WARNING, ERROR)",
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Run the interactive onboarding wizard to create config.json and .env",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entrypoint for ``python -m rowatch.main``."""
    args = _parse_args(argv)

    cfg_missing = not Path(args.config).is_file()
    if args.setup or cfg_missing:
        if args.setup or sys.stdin.isatty():
            from rowatch.onboarding import run_onboarding

            if cfg_missing and not args.setup:
                print(f"Configuration file '{args.config}' not found. Starting onboarding wizard...")
            run_onboarding(config_path=args.config, env_path=args.env)
            if args.setup:
                return 0
        else:
            print(
                f"ERROR: Configuration file '{args.config}' not found. "
                "Run 'python -m rowatch.main --setup' interactively to configure RoWatch.",
                file=sys.stderr,
            )
            return 1

    config = load_config(config_path=args.config, env_path=args.env)

    log_dir = getattr(config, "log_dir", "logs") or "logs"
    log_level = args.log_level or getattr(config, "log_level", "INFO") or "INFO"
    setup_logging(log_dir=log_dir, level=log_level)

    pid_path = getattr(config, "pid_file", None) or args.pid_file
    pid_lock = PidLockFile(pid_path)
    if not pid_lock.acquire():
        return 1

    try:
        return asyncio.run(run_app(config))
    except KeyboardInterrupt:
        return 0
    finally:
        pid_lock.release()


if __name__ == "__main__":
    sys.exit(main())
