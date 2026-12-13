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


def _prompt(
    label: str,
    default: str = "",
    *,
    input_fn: InputFn = input,
    required: bool = False,
) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        raw = input_fn(f"{label}{suffix}: ").strip()
        value = raw if raw else default
        if value or not required:
            return value
        print("  -> This field is required. Please enter a value.")


def _prompt_bool(
    label: str,
    default: bool = True,
    *,
    input_fn: InputFn = input,
) -> bool:
    hint = "Y/n" if default else "y/N"
    raw = input_fn(f"{label} [{hint}]: ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes", "1", "true")


def _prompt_int(
    label: str,
    default: int,
    *,
    input_fn: InputFn = input,
    min_value: Optional[int] = None,
) -> int:
    while True:
        raw = input_fn(f"{label} [{default}]: ").strip()
        if not raw:
            return default
        try:
            val = int(raw)
            if min_value is not None and val < min_value:
                print(f"  -> Please enter an integer >= {min_value}.")
                continue
            return val
        except ValueError:
            print("  -> Invalid number. Please enter digits only (negative allowed for group Chat IDs).")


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
    output_fn("Press Enter to accept the default value in [brackets].\n")

    # Step 1: Device identity
    output_fn("[1/5] Device Identity")
    device_name = _prompt("Device name (e.g. R1-VSP)", "R1-VSP", input_fn=input_fn, required=True)

    # Step 2: Telegram configuration
    output_fn("\n[2/5] Telegram Bot Control Panel & Notifications")
    bot_token = _prompt(
        "Telegram Bot Token from @BotFather (leave blank for headless watchdog-only)",
        "",
        input_fn=input_fn,
    )
    chat_id = _prompt_int(
        "Telegram Chat ID (personal ID or group ID like -100..., 0 if unused)",
        0,
        input_fn=input_fn,
    )
    auth_raw = _prompt(
        "Authorized Telegram User IDs (comma-separated, leave blank to allow configured chat)",
        "",
        input_fn=input_fn,
    )
    authorized_user_ids = _parse_int_list(auth_raw)

    # Step 3: Roblox Join Target (Public Lobby vs Private Server)
    output_fn("\n[3/5] Roblox Join Target")
    output_fn("  1) Public Lobby (by Place ID -> roblox://placeId=<ID>)")
    output_fn("  2) Private Server URL (https://www.roblox.com/share?...)")
    join_mode = _prompt("Choose mode (1 or 2)", "1", input_fn=input_fn)

    expected_place_id: Optional[int] = None
    if join_mode == "1":
        place_id_str = _prompt("Roblox Place ID (e.g. 2753915549)", "", input_fn=input_fn, required=True)
        if place_id_str.isdigit():
            expected_place_id = int(place_id_str)
            private_url = f"roblox://placeId={expected_place_id}"
        else:
            private_url = place_id_str
    else:
        private_url = _prompt(
            "Private Server / Deep-Link URL",
            "",
            input_fn=input_fn,
            required=True,
        )
        opt_place = _prompt(
            "Expected Place ID for verification (optional, press Enter to skip)",
            "",
            input_fn=input_fn,
        )
        if opt_place.isdigit():
            expected_place_id = int(opt_place)

    # Step 4: Roblox Instance(s)
    output_fn("\n[4/5] Roblox Instance")
    pkg = _prompt(
        "Roblox Android package name",
        "com.roblox.client",
        input_fn=input_fn,
        required=True,
    )
    label = _prompt("Instance label", device_name, input_fn=input_fn, required=True)
    user_id_raw = _prompt(
        "Manual Roblox User ID (optional, auto-detected via root cookie if blank)",
        "",
        input_fn=input_fn,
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

    while _prompt_bool("Add another Roblox instance (clone)?", False, input_fn=input_fn):
        extra_pkg = _prompt("Clone package name (e.g. com.mangcut.rulod)", "", input_fn=input_fn, required=True)
        extra_label = _prompt("Clone label", f"{device_name}-{len(instances) + 1}", input_fn=input_fn, required=True)
        extra_uid_raw = _prompt("Manual Roblox User ID (optional)", "", input_fn=input_fn)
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

    # Step 5: Watchdog & Snapshot settings
    output_fn("\n[5/5] Watchdog & Snapshot Settings")
    use_presence_api = _prompt_bool(
        "Enable Roblox Presence API watchdog (detects lobby/disconnect in background)?",
        True,
        input_fn=input_fn,
    )
    extract_cookies = (
        _prompt_bool(
            "Auto-extract .ROBLOSECURITY cookie via root for Presence API?",
            True,
            input_fn=input_fn,
        )
        if use_presence_api
        else False
    )
    panel_interval = _prompt_int(
        "Live screenshot & panel auto-refresh interval in seconds",
        60,
        input_fn=input_fn,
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

    output_fn("\n==========================================")
    output_fn(f"  Saved {cfg_file} and {env_file} successfully!")
    output_fn("  Run RoWatch: bash scripts/run_rowatch.sh")
    output_fn("  Or directly: .venv/bin/python -u -m rowatch.main")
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
