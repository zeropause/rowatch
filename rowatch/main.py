"""Main CLI entrypoint and lifecycle orchestrator for RoWatch (Telegram)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Any, Callable, Coroutine, Optional

from rowatch.android import AndroidController
from rowatch.config import AppConfig, load_config
from rowatch.logging_setup import setup_logging
from rowatch.roblox_presence import RobloxCookieExtractor, RobloxPresenceClient
from rowatch.state_store import StateStore
from rowatch.telegram_bot import RoWatchTelegramBot, TelegramNotifier
from rowatch.watchdog import WatchdogManager

logger = logging.getLogger("rowatch.main")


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


def make_alert_handler(
    get_bot: Callable[[], Optional[RoWatchTelegramBot]],
) -> Callable[[str, str, str], Coroutine[Any, Any, None]]:
    """Create a watchdog alert callback that NEVER sends extra Telegram messages.

    All watchdog/restart/error events are recorded into the single persistent
    panel's rolling event history and trigger an in-place panel refresh.
    """

    async def on_alert(level: str, title: str, message: str) -> None:
        active_bot = get_bot()
        if active_bot is not None:
            active_bot.record_event(f"{title}: {message}", level=level)

    return on_alert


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
            signal.signal(
                sig,
                lambda s, _f, name=sig.name: loop.call_soon_threadsafe(
                    _request_shutdown, name
                ),
            )

    logger.info(
        "Starting RoWatch for device=%s (%d instance(s))...",
        config.device_name,
        len(config.instances),
    )

    android = AndroidController()
    cookie_extractor = RobloxCookieExtractor(android)
    presence_client = RobloxPresenceClient()
    state_store = StateStore(state_file=config.state_file or "rowatch_state.json")
    notifier = TelegramNotifier(config)
    bot: Optional[RoWatchTelegramBot] = None

    on_alert = make_alert_handler(lambda: bot)

    async def on_state_change() -> None:
        if bot is not None:
            bot.request_panel_refresh()

    watchdog = WatchdogManager(
        config=config,
        android=android,
        presence_client=presence_client,
        cookie_extractor=cookie_extractor,
        on_alert=on_alert,
        on_state_change=on_state_change,
    )

    if state_store.get_local("paused", False):
        logger.info("Restoring persisted paused watchdog state.")
        watchdog.pause_all()

    if config.telegram.bot_token:
        bot = RoWatchTelegramBot(
            config=config,
            android=android,
            watchdog=watchdog,
            state_store=state_store,
            notifier=notifier,
        )
    else:
        logger.warning(
            "TELEGRAM_BOT_TOKEN is empty; running in headless watchdog-only mode."
        )

    try:
        await watchdog.start()
        logger.info("Watchdog background loop started.")

        if bot is not None:
            await bot.start()

        await shutdown_event.wait()
        return 0
    finally:
        logger.info("Stopping RoWatch components...")
        if bot is not None:
            await bot.stop()
        await watchdog.stop()
        await notifier.close()
        await presence_client.close()
        logger.info("RoWatch shutdown complete.")


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="rowatch",
        description="RoWatch — Roblox Android Watchdog & Telegram Control Panel",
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


def _resolve_project_path(raw_path: str, default_name: str) -> Path:
    """Use CWD path if present, otherwise fall back to the repo root next to rowatch/."""
    candidate = Path(raw_path)
    if candidate.is_absolute() or candidate.exists() or raw_path != default_name:
        return candidate
    repo_root = Path(__file__).resolve().parent.parent
    repo_candidate = repo_root / raw_path
    if repo_candidate.exists():
        return repo_candidate
    return candidate


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entrypoint for ``python -m rowatch.main``."""
    args = _parse_args(argv)

    config_path = _resolve_project_path(args.config, "config.json")
    env_path = _resolve_project_path(args.env, ".env")

    cfg_missing = not config_path.is_file()
    if args.setup or cfg_missing:
        if args.setup or sys.stdin.isatty():
            from rowatch.onboarding import run_onboarding

            if cfg_missing and not args.setup:
                print(
                    f"Configuration file '{config_path}' not found. Starting onboarding wizard..."
                )
            run_onboarding(config_path=str(config_path), env_path=str(env_path))
            if args.setup:
                return 0
        else:
            print(
                f"ERROR: Configuration file '{config_path}' not found. "
                "Run 'python -m rowatch.main --setup' interactively to configure RoWatch.",
                file=sys.stderr,
            )
            return 1

    config = load_config(config_path=str(config_path), env_path=str(env_path))

    # Anchor relative runtime paths (logs, state, pid) to config.json's directory
    base_dir = config_path.resolve().parent
    if config.log_dir and not Path(config.log_dir).is_absolute():
        config.log_dir = str(base_dir / config.log_dir)
    if config.state_file and not Path(config.state_file).is_absolute():
        config.state_file = str(base_dir / config.state_file)

    pid_path = Path(args.pid_file)
    if not pid_path.is_absolute():
        pid_path = base_dir / pid_path

    setup_logging(log_dir=config.log_dir or "logs", level=args.log_level or "INFO")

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
