"""Interactive CLI onboarding wizard for RoWatch (Telegram) first-time setup."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Callable, Optional

from rowatch.config import load_config

InputFn = Callable[[str], str]
OutputFn = Callable[[str], None]


def _flush_tty_input(input_fn: InputFn) -> None:
    """Drain any buffered stray newlines/CRs from POSIX TTY before prompting."""
    if input_fn is not input:
        return
    try:
        sys.stdout.flush()
        if sys.stdin.isatty() and os.name == "posix":
            import termios

            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except Exception:
        pass


def _read_line(prompt_text: str, *, input_fn: InputFn = input) -> str:
    _flush_tty_input(input_fn)
    return input_fn(prompt_text).strip()


def _prompt(
    label: str,
    default: str = "",
    *,
    input_fn: InputFn = input,
    output_fn: OutputFn = print,
    required: bool = False,
) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        raw = _read_line(f"{label}{suffix}: ", input_fn=input_fn)
        value = raw if raw else default
        if value or not required:
            return value
        output_fn("  -> This field is required. Please enter a value.")


def _prompt_bool(
    label: str,
    default: bool = True,
    *,
    input_fn: InputFn = input,
    output_fn: OutputFn = print,
) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        raw = _read_line(f"{label} [{hint}]: ", input_fn=input_fn).lower()
        if not raw:
            return default
        if raw in ("y", "yes", "1", "true"):
            return True
        if raw in ("n", "no", "0", "false"):
            return False
        output_fn("  -> Please answer 'y' or 'n'.")


def _prompt_int(
    label: str,
    default: Optional[int] = None,
    *,
    input_fn: InputFn = input,
    output_fn: OutputFn = print,
    min_value: Optional[int] = None,
    non_zero: bool = False,
) -> int:
    suffix = f" [{default}]" if default is not None else ""
    while True:
        raw = _read_line(f"{label}{suffix}: ", input_fn=input_fn)
        if not raw:
            if default is not None and not (non_zero and default == 0):
                return default
            output_fn("  -> This number is required. Please enter a value.")
            continue
        try:
            val = int(raw)
            if non_zero and val == 0:
                output_fn("  -> Value cannot be 0. Please enter a valid ID.")
                continue
            if min_value is not None and val < min_value:
                output_fn(f"  -> Please enter an integer >= {min_value}.")
                continue
            return val
        except ValueError:
            output_fn(
                "  -> Invalid number. Please enter digits only (negative allowed for group Chat IDs)."
            )


def _prompt_telegram_token(
    *,
    input_fn: InputFn = input,
    output_fn: OutputFn = print,
) -> str:
    """Prompt for @BotFather token (required unless user explicitly types 'skip')."""
    while True:
        raw = _read_line(
            "Telegram Bot Token from @BotFather (type 'skip' for headless mode): ",
            input_fn=input_fn,
        )
        if not raw:
            output_fn(
                "  -> Bot Token cannot be empty. Paste your token from @BotFather, or type 'skip'."
            )
            continue
        if raw.lower() == "skip":
            return ""
        if ":" not in raw or len(raw) < 20:
            output_fn(
                "  -> That doesn't look like a valid Telegram Bot Token (expected format: 123456789:ABCdef...)."
            )
            continue
        return raw


def _parse_int_list(raw: str) -> list[int]:
    result: list[int] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            result.append(int(cleaned))
        except ValueError:
            continue
    return result


def run_onboarding(
    config_path: str = "config.json",
    env_path: str = ".env",
    *,
    input_fn: InputFn = input,
    output_fn: OutputFn = print,
) -> tuple[Path, Path]:
    """Run an interactive step-by-step setup wizard generating config.json and .env."""
    output_fn("")
    output_fn("==========================================")
    output_fn("   RoWatch — Telegram Setup Wizard")
    output_fn("==========================================")
    output_fn("Answer each question one by one (press Enter for [default]).\n")

    # Step 1: Device identity
    output_fn("[1/5] Device Identity")
    device_name = _prompt(
        "Device name (e.g. R1-VSP)",
        "R1-VSP",
        input_fn=input_fn,
        output_fn=output_fn,
        required=True,
    )

    # Step 2: Telegram configuration
    output_fn("\n[2/5] Telegram Bot Control Panel")
    bot_token = _prompt_telegram_token(input_fn=input_fn, output_fn=output_fn)
    if bot_token:
        chat_id = _prompt_int(
            "Telegram Chat ID (your user ID or group ID like -100...)",
            default=None,
            input_fn=input_fn,
            output_fn=output_fn,
            non_zero=True,
        )
        auth_raw = _prompt(
            "Authorized Telegram User IDs (comma-separated, Enter to allow configured chat)",
            "",
            input_fn=input_fn,
            output_fn=output_fn,
        )
        authorized_user_ids = _parse_int_list(auth_raw)
    else:
        chat_id = 0
        authorized_user_ids = []

    # Step 3: Roblox Join Target (Public Lobby vs Private Server)
    output_fn("\n[3/5] Roblox Join Target")
    output_fn("  1) Public Lobby (by Place ID -> roblox://placeId=<ID>)")
    output_fn("  2) Private Server URL (https://www.roblox.com/share?...)")
    while True:
        join_mode = _prompt(
            "Choose mode (1 or 2)",
            "1",
            input_fn=input_fn,
            output_fn=output_fn,
        )
        if join_mode in ("1", "2"):
            break
        output_fn("  -> Please enter '1' or '2'.")

    expected_place_id: Optional[int] = None
    if join_mode == "1":
        place_id = _prompt_int(
            "Roblox Place ID (e.g. 2753915549)",
            default=None,
            input_fn=input_fn,
            output_fn=output_fn,
            min_value=1,
        )
        expected_place_id = place_id
        private_url = f"roblox://placeId={place_id}"
    else:
        private_url = _prompt(
            "Private Server / Deep-Link URL",
            "",
            input_fn=input_fn,
            output_fn=output_fn,
            required=True,
        )
        opt_place = _prompt(
            "Expected Place ID for verification (optional, Enter to skip)",
            "",
            input_fn=input_fn,
            output_fn=output_fn,
        )
        if opt_place.isdigit():
            expected_place_id = int(opt_place)

    # Step 4: Roblox Instance(s)
    output_fn("\n[4/5] Roblox Instance")
    pkg = _prompt(
        "Roblox Android package name",
        "com.roblox.client",
        input_fn=input_fn,
        output_fn=output_fn,
        required=True,
    )
    label = _prompt(
        "Instance label",
        device_name,
        input_fn=input_fn,
        output_fn=output_fn,
        required=True,
    )
    user_id_raw = _prompt(
        "Manual Roblox User ID (optional, Enter for auto-detect via root cookie)",
        "",
        input_fn=input_fn,
        output_fn=output_fn,
    )
    user_id = int(user_id_raw) if user_id_raw.isdigit() else None

    instances: list[dict[str, object]] = [
        {
            "package": pkg,
            "label": label,
            "user_id": user_id,
            "cookie": None,
            "expected_place_id": expected_place_id,
            "private_url": None,
        }
    ]

    while _prompt_bool(
        "Add another Roblox instance (clone)?",
        False,
        input_fn=input_fn,
        output_fn=output_fn,
    ):
        extra_pkg = _prompt(
            "Clone package name (e.g. com.mangcut.rulod)",
            "",
            input_fn=input_fn,
            output_fn=output_fn,
            required=True,
        )
        extra_label = _prompt(
            "Clone label",
            f"{device_name}-{len(instances) + 1}",
            input_fn=input_fn,
            output_fn=output_fn,
            required=True,
        )
        extra_uid_raw = _prompt(
            "Manual Roblox User ID (optional)",
            "",
            input_fn=input_fn,
            output_fn=output_fn,
        )
        extra_uid = int(extra_uid_raw) if extra_uid_raw.isdigit() else None
        instances.append(
            {
                "package": extra_pkg,
                "label": extra_label,
                "user_id": extra_uid,
                "cookie": None,
                "expected_place_id": expected_place_id,
                "private_url": None,
            }
        )

    # Step 5: Watchdog & Live Screenshot Panel settings
    output_fn("\n[5/5] Watchdog & Live Screenshot Panel Settings")
    use_presence_api = _prompt_bool(
        "Enable Roblox Presence API watchdog (detects lobby/disconnect in background)?",
        True,
        input_fn=input_fn,
        output_fn=output_fn,
    )
    extract_cookies = (
        _prompt_bool(
            "Auto-extract .ROBLOSECURITY cookie via root for Presence API?",
            True,
            input_fn=input_fn,
            output_fn=output_fn,
        )
        if use_presence_api
        else False
    )
    panel_interval = _prompt_int(
        "Live screenshot & panel auto-refresh interval in seconds",
        default=60,
        input_fn=input_fn,
        output_fn=output_fn,
        min_value=15,
    )

    config_data = {
        "device_name": device_name,
        "private_url": private_url,
        "log_dir": "logs",
        "state_file": "rowatch_state.json",
        "screenshot_dir": "/sdcard/.rowatch_shots",
        "instances": instances,
        "watchdog": {
            "check_interval_sec": 30,
            "fail_threshold": 3,
            "post_launch_wait_sec": 18,
            "launch_grace_period_sec": 60,
            "cooldown_base_sec": 30,
            "max_cooldown_sec": 300,
            "max_uptime_sec": 0,
            "use_presence_api": use_presence_api,
            "extract_cookies_from_root": extract_cookies,
            "hourly_snapshot_enabled": False,
            "hourly_snapshot_interval_sec": 3600,
        },
        "telegram": {
            "chat_id": chat_id,
            "authorized_user_ids": authorized_user_ids,
            "panel_update_interval_sec": panel_interval,
        },
    }

    cfg_file = Path(config_path)
    cfg_file.write_text(json.dumps(config_data, indent=2) + "\n", encoding="utf-8")

    env_lines = [
        "# Generated by RoWatch Onboarding Wizard",
        f"TELEGRAM_BOT_TOKEN={bot_token}",
        f"TELEGRAM_CHAT_ID={chat_id}",
        f"DEVICE_NAME={device_name}",
    ]
    env_file = Path(env_path)
    env_file.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    if os.name == "posix":
        try:
            os.chmod(env_file, 0o600)
        except OSError:
            pass

    # Validate generated config
    load_config(config_path=str(cfg_file), env_path=str(env_file))

    masked_tok = f"{bot_token[:8]}...{bot_token[-4:]}" if len(bot_token) > 12 else "(headless)"
    output_fn("\n==========================================")
    output_fn("  Configuration Summary:")
    output_fn(f"    Device     : {device_name}")
    output_fn(f"    Telegram   : token={masked_tok}, chat_id={chat_id}")
    output_fn(f"    Join URL   : {private_url}")
    output_fn(f"    Package(s) : {', '.join(str(i['package']) for i in instances)}")
    output_fn(f"    Refresh    : every {panel_interval}s (single live screenshot panel)")
    output_fn("------------------------------------------")
    output_fn(f"  Saved {cfg_file} and {env_file} successfully!")
    output_fn("  Start RoWatch: bash scripts/run_rowatch.sh")
    output_fn("==========================================\n")
    return cfg_file, env_file


def main() -> int:
    try:
        run_onboarding()
        return 0
    except KeyboardInterrupt:
        print("\nSetup cancelled.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
