"""Configuration dataclasses and loader for RoWatch."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


@dataclass
class InstanceConfig:
    """Configuration for a single Roblox app instance."""

    package: str
    label: str
    private_url: Optional[str] = None
    user_id: Optional[int] = None
    cookie: Optional[str] = None
    expected_place_id: Optional[int] = None


@dataclass
class WatchdogConfig:
    """Monitoring, grace period, and reconnect backoff settings."""

    check_interval_sec: int = 30
    fail_threshold: int = 3
    post_launch_wait_sec: int = 18
    launch_grace_period_sec: int = 60
    cooldown_base_sec: int = 30
    max_cooldown_sec: int = 300
    max_uptime_sec: int = 0
    use_presence_api: bool = True
    extract_cookies_from_root: bool = True
    hourly_snapshot_enabled: bool = True
    hourly_snapshot_interval_sec: int = 3600


@dataclass
class DiscordConfig:
    """Discord bot and webhook settings."""

    bot_token: str = ""
    channel_id: int = 0
    webhook_url: str = ""
    authorized_user_ids: list[int] = field(default_factory=list)
    panel_update_interval_sec: int = 60
    bot_name: str = "RoWatch"


@dataclass
class AppConfig:
    """Top-level RoWatch application configuration."""

    device_name: str = "R1-VSP"
    private_url: str = ""
    instances: list[InstanceConfig] = field(default_factory=list)
    watchdog: WatchdogConfig = field(default_factory=WatchdogConfig)
    discord: DiscordConfig = field(default_factory=DiscordConfig)
    log_dir: str = "logs"
    state_file: str = "rowatch_state.json"
    screenshot_dir: str = "/sdcard/.rowatch_shots"

    def get_effective_url(self, instance: InstanceConfig) -> str:
        """Return the instance-specific private URL or fall back to global."""
        if instance.private_url and instance.private_url.strip():
            return instance.private_url.strip()
        return self.private_url.strip()


def _parse_optional_int(value: Any, field_name: str) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid integer for '{field_name}': {value!r}") from exc


def _parse_int(value: Any, field_name: str, default: int = 0) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid integer for '{field_name}': {value!r}") from exc


def _parse_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _parse_instances(raw_instances: Any) -> list[InstanceConfig]:
    if raw_instances is None:
        return []
    if not isinstance(raw_instances, list):
        raise ValueError("'instances' must be a list")

    result: list[InstanceConfig] = []
    seen_packages: set[str] = set()

    for idx, item in enumerate(raw_instances):
        if isinstance(item, str):
            text = item.strip()
            if not text:
                raise ValueError(f"instances[{idx}] cannot be empty")
            if ":" in text:
                pkg, label = text.split(":", 1)
                pkg = pkg.strip()
                label = label.strip() or pkg
            else:
                pkg = text
                label = text
            inst = InstanceConfig(package=pkg, label=label)
        elif isinstance(item, dict):
            pkg = str(item.get("package", "")).strip()
            label = str(item.get("label", "")).strip() or pkg
            private_url = item.get("private_url")
            if private_url is not None:
                private_url = str(private_url).strip() or None
            cookie = item.get("cookie")
            if cookie is not None:
                cookie = str(cookie).strip() or None
            user_id = _parse_optional_int(item.get("user_id"), f"instances[{idx}].user_id")
            expected_place_id = _parse_optional_int(
                item.get("expected_place_id"),
                f"instances[{idx}].expected_place_id",
            )
            inst = InstanceConfig(
                package=pkg,
                label=label,
                private_url=private_url,
                user_id=user_id,
                cookie=cookie,
                expected_place_id=expected_place_id,
            )
        else:
            raise ValueError(
                f"instances[{idx}] must be an object or 'package:label' string"
            )

        if not inst.package:
            raise ValueError(f"instances[{idx}].package is required")
        if inst.package in seen_packages:
            raise ValueError(f"Duplicate package in instances: {inst.package!r}")
        seen_packages.add(inst.package)
        result.append(inst)

    return result


def _parse_watchdog(raw: Any) -> WatchdogConfig:
    if raw is None:
        return WatchdogConfig()
    if not isinstance(raw, dict):
        raise ValueError("'watchdog' must be an object")

    defaults = WatchdogConfig()
    cfg = WatchdogConfig(
        check_interval_sec=_parse_int(
            raw.get("check_interval_sec"),
            "watchdog.check_interval_sec",
            defaults.check_interval_sec,
        ),
        fail_threshold=_parse_int(
            raw.get("fail_threshold"),
            "watchdog.fail_threshold",
            defaults.fail_threshold,
        ),
        post_launch_wait_sec=_parse_int(
            raw.get("post_launch_wait_sec"),
            "watchdog.post_launch_wait_sec",
            defaults.post_launch_wait_sec,
        ),
        launch_grace_period_sec=_parse_int(
            raw.get("launch_grace_period_sec"),
            "watchdog.launch_grace_period_sec",
            defaults.launch_grace_period_sec,
        ),
        cooldown_base_sec=_parse_int(
            raw.get("cooldown_base_sec"),
            "watchdog.cooldown_base_sec",
            defaults.cooldown_base_sec,
        ),
        max_cooldown_sec=_parse_int(
            raw.get("max_cooldown_sec"),
            "watchdog.max_cooldown_sec",
            defaults.max_cooldown_sec,
        ),
        max_uptime_sec=_parse_int(
            raw.get("max_uptime_sec"),
            "watchdog.max_uptime_sec",
            defaults.max_uptime_sec,
        ),
        use_presence_api=_parse_bool(
            raw.get("use_presence_api"), defaults.use_presence_api
        ),
        extract_cookies_from_root=_parse_bool(
            raw.get("extract_cookies_from_root"), defaults.extract_cookies_from_root
        ),
        hourly_snapshot_enabled=_parse_bool(
            raw.get("hourly_snapshot_enabled"), defaults.hourly_snapshot_enabled
        ),
        hourly_snapshot_interval_sec=_parse_int(
            raw.get("hourly_snapshot_interval_sec"),
            "watchdog.hourly_snapshot_interval_sec",
            defaults.hourly_snapshot_interval_sec,
        ),
    )

    if cfg.check_interval_sec < 1:
        raise ValueError("watchdog.check_interval_sec must be >= 1")
    if cfg.fail_threshold < 1:
        raise ValueError("watchdog.fail_threshold must be >= 1")
    if cfg.post_launch_wait_sec < 0:
        raise ValueError("watchdog.post_launch_wait_sec must be >= 0")
    if cfg.launch_grace_period_sec < 0:
        raise ValueError("watchdog.launch_grace_period_sec must be >= 0")
    if cfg.cooldown_base_sec < 0:
        raise ValueError("watchdog.cooldown_base_sec must be >= 0")
    if cfg.max_cooldown_sec < 0:
        raise ValueError("watchdog.max_cooldown_sec must be >= 0")
    if cfg.max_uptime_sec < 0:
        raise ValueError("watchdog.max_uptime_sec must be >= 0")
    if cfg.hourly_snapshot_interval_sec < 1:
        raise ValueError("watchdog.hourly_snapshot_interval_sec must be >= 1")

    return cfg


def _parse_discord(raw: Any) -> DiscordConfig:
    if raw is None:
        return DiscordConfig()
    if not isinstance(raw, dict):
        raise ValueError("'discord' must be an object")

    defaults = DiscordConfig()
    raw_auth_ids = raw.get("authorized_user_ids", [])
    if raw_auth_ids is None:
        raw_auth_ids = []
    if not isinstance(raw_auth_ids, list):
        raise ValueError("discord.authorized_user_ids must be a list")
    auth_ids = [
        _parse_int(uid, f"discord.authorized_user_ids[{i}]")
        for i, uid in enumerate(raw_auth_ids)
    ]

    panel_interval = _parse_int(
        raw.get("panel_update_interval_sec"),
        "discord.panel_update_interval_sec",
        defaults.panel_update_interval_sec,
    )
    if panel_interval < 1:
        raise ValueError("discord.panel_update_interval_sec must be >= 1")

    return DiscordConfig(
        bot_token=str(raw.get("bot_token", defaults.bot_token) or "").strip(),
        channel_id=_parse_int(
            raw.get("channel_id"), "discord.channel_id", defaults.channel_id
        ),
        webhook_url=str(raw.get("webhook_url", defaults.webhook_url) or "").strip(),
        authorized_user_ids=auth_ids,
        panel_update_interval_sec=panel_interval,
        bot_name=str(raw.get("bot_name", defaults.bot_name) or defaults.bot_name).strip(),
    )


def load_config(config_path: str = "config.json", env_path: str = ".env") -> AppConfig:
    """Load configuration from .env and config.json with environment overrides.

    Environment variables override JSON values when non-empty:
      - DISCORD_BOT_TOKEN
      - DISCORD_CHANNEL_ID
      - DISCORD_WEBHOOK_URL
      - DEVICE_NAME
      - PRIVATE_URL
    """
    env_file = Path(env_path)
    if env_file.is_file():
        try:
            from dotenv import load_dotenv

            load_dotenv(dotenv_path=env_file, override=False)
        except ImportError:
            pass

    cfg_file = Path(config_path)
    if not cfg_file.is_file():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")

    with cfg_file.open("r", encoding="utf-8") as fh:
        data = json.load(fh)

    if not isinstance(data, dict):
        raise ValueError("Configuration root must be a JSON object")

    defaults = AppConfig()
    device_name = str(data.get("device_name", defaults.device_name) or "").strip()
    private_url = str(data.get("private_url", defaults.private_url) or "").strip()
    instances = _parse_instances(data.get("instances", []))
    watchdog = _parse_watchdog(data.get("watchdog"))
    discord = _parse_discord(data.get("discord"))
    log_dir = str(data.get("log_dir", defaults.log_dir) or defaults.log_dir).strip()
    state_file = str(
        data.get("state_file", defaults.state_file) or defaults.state_file
    ).strip()
    screenshot_dir = str(
        data.get("screenshot_dir", defaults.screenshot_dir) or defaults.screenshot_dir
    ).strip()

    # Environment variable overrides (only when non-empty)
    env_bot_token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if env_bot_token:
        discord.bot_token = env_bot_token

    env_channel_id = os.environ.get("DISCORD_CHANNEL_ID", "").strip()
    if env_channel_id:
        discord.channel_id = _parse_int(env_channel_id, "DISCORD_CHANNEL_ID")

    env_webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if env_webhook_url:
        discord.webhook_url = env_webhook_url

    env_device_name = os.environ.get("DEVICE_NAME", "").strip()
    if env_device_name:
        device_name = env_device_name

    env_private_url = os.environ.get("PRIVATE_URL", "").strip()
    if env_private_url:
        private_url = env_private_url

    if not device_name:
        raise ValueError("'device_name' must not be empty")

    return AppConfig(
        device_name=device_name,
        private_url=private_url,
        instances=instances,
        watchdog=watchdog,
        discord=discord,
        log_dir=log_dir,
        state_file=state_file,
        screenshot_dir=screenshot_dir,
    )
