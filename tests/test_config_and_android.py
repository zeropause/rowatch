"""Unit tests for rowatch.config and rowatch.android."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from rowatch.android import AndroidController
from rowatch.config import (
    AppConfig,
    DiscordConfig,
    InstanceConfig,
    WatchdogConfig,
    load_config,
)


class TestLoadConfig:
    """Tests for JSON loading, .env overrides, and legacy instance syntax."""

    def test_load_config_standard_json(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Clear relevant env vars to avoid leakage from host environment
        for key in (
            "DISCORD_BOT_TOKEN",
            "DISCORD_CHANNEL_ID",
            "DISCORD_WEBHOOK_URL",
            "DEVICE_NAME",
        ):
            monkeypatch.delenv(key, raising=False)

        cfg_data = {
            "device_name": "R1-VSP",
            "private_url": "https://www.roblox.com/share?code=TESTCODE&type=Server",
            "log_dir": "logs",
            "state_file": "rowatch_state.json",
            "screenshot_dir": "/sdcard/.rowatch_shots",
            "instances": [
                {
                    "package": "com.mangcut.rulod",
                    "label": "R1-VSP",
                    "user_id": 12345,
                    "cookie": None,
                    "expected_place_id": 2753915549,
                    "private_url": None,
                }
            ],
            "watchdog": {
                "check_interval_sec": 25,
                "fail_threshold": 4,
                "post_launch_wait_sec": 15,
                "launch_grace_period_sec": 75,
                "cooldown_base_sec": 20,
                "max_cooldown_sec": 240,
                "max_uptime_sec": 7200,
                "use_presence_api": True,
                "extract_cookies_from_root": True,
                "hourly_snapshot_enabled": False,
                "hourly_snapshot_interval_sec": 1800,
            },
            "discord": {
                "channel_id": 111222333444,
                "authorized_user_ids": [1051902789833457684],
                "panel_update_interval_sec": 45,
                "bot_name": "RoWatch-Test",
            },
        }
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")

        cfg = load_config(config_path=str(cfg_file), env_path=str(env_file))

        assert isinstance(cfg, AppConfig)
        assert cfg.device_name == "R1-VSP"
        assert cfg.private_url == "https://www.roblox.com/share?code=TESTCODE&type=Server"
        assert len(cfg.instances) == 1
        inst = cfg.instances[0]
        assert isinstance(inst, InstanceConfig)
        assert inst.package == "com.mangcut.rulod"
        assert inst.label == "R1-VSP"
        assert inst.user_id == 12345
        assert inst.expected_place_id == 2753915549

        assert isinstance(cfg.watchdog, WatchdogConfig)
        assert cfg.watchdog.check_interval_sec == 25
        assert cfg.watchdog.fail_threshold == 4
        assert cfg.watchdog.launch_grace_period_sec == 75
        assert cfg.watchdog.hourly_snapshot_enabled is False

        assert isinstance(cfg.discord, DiscordConfig)
        assert cfg.discord.channel_id == 111222333444
        assert cfg.discord.authorized_user_ids == [1051902789833457684]
        assert cfg.discord.bot_name == "RoWatch-Test"

    def test_load_config_env_overrides(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in (
            "DISCORD_BOT_TOKEN",
            "DISCORD_CHANNEL_ID",
            "DISCORD_WEBHOOK_URL",
            "DEVICE_NAME",
        ):
            monkeypatch.delenv(key, raising=False)

        cfg_data = {
            "device_name": "R1-ORIGINAL",
            "private_url": "https://www.roblox.com/share?code=ABC&type=Server",
            "instances": [{"package": "com.roblox.client", "label": "Main"}],
            "discord": {"channel_id": 100, "authorized_user_ids": []},
        }
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")

        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join(
                [
                    "DISCORD_BOT_TOKEN=secret_test_token_123",
                    "DISCORD_CHANNEL_ID=9876543210",
                    "DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/1/abc",
                    "DEVICE_NAME=R9-ENV-OVERRIDE",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        cfg = load_config(config_path=str(cfg_file), env_path=str(env_file))

        assert cfg.device_name == "R9-ENV-OVERRIDE"
        assert cfg.discord.channel_id == 9876543210
        # Bot token may be stored on cfg.discord.bot_token or cfg.discord.token
        token = getattr(cfg.discord, "bot_token", None) or getattr(cfg.discord, "token", None)
        assert token == "secret_test_token_123"

    def test_load_config_legacy_pkg_label_format(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("DEVICE_NAME", raising=False)

        cfg_data = {
            "device_name": "R2-LEGACY",
            "private_url": "https://www.roblox.com/share?code=LEGACY&type=Server",
            "instances": [
                "com.mangcut.rulod:R2-A",
                "com.roblox.client",
            ],
        }
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")

        cfg = load_config(config_path=str(cfg_file), env_path=str(env_file))

        assert len(cfg.instances) == 2
        assert cfg.instances[0].package == "com.mangcut.rulod"
        assert cfg.instances[0].label == "R2-A"
        assert cfg.instances[1].package == "com.roblox.client"
        assert cfg.instances[1].label in ("com.roblox.client", "roblox", "client", cfg.instances[1].package)


class TestAndroidController:
    """Tests for AndroidController with mocked root shell execution."""

    @pytest.mark.asyncio
    async def test_is_process_running_true_and_false(self) -> None:
        ctrl = AndroidController()
        ctrl.run_root = AsyncMock(return_value=(0, "14892\n", ""))  # type: ignore[method-assign]

        assert await ctrl.is_process_running("com.mangcut.rulod") is True
        ctrl.run_root.assert_awaited()

        ctrl.run_root = AsyncMock(return_value=(1, "", ""))  # type: ignore[method-assign]
        assert await ctrl.is_process_running("com.mangcut.rulod") is False

    @pytest.mark.asyncio
    async def test_launch_roblox_falls_back_when_first_attempt_fails(self) -> None:
        ctrl = AndroidController()
        # First am start fails, second fallback succeeds
        ctrl.run_root = AsyncMock(
            side_effect=[
                (1, "", "Error: Activity not started"),
                (0, "Starting: Intent { act=android.intent.action.VIEW }", ""),
            ]
        )  # type: ignore[method-assign]

        ok, _msg = await ctrl.launch_roblox(
            "com.mangcut.rulod",
            "https://www.roblox.com/share?code=TEST&type=Server",
            post_launch_wait=0,
        )

        assert ok is True
        assert ctrl.run_root.await_count >= 2

    @pytest.mark.asyncio
    async def test_reboot_device_falls_back_when_primary_command_fails(self) -> None:
        ctrl = AndroidController()
        # Primary reboot command fails, fallback reboot command succeeds
        ctrl.run_root = AsyncMock(
            side_effect=[
                (1, "", "svc: command not found"),
                (0, "", ""),
            ]
        )  # type: ignore[method-assign]

        result = await ctrl.reboot_device()

        assert result is True
        assert ctrl.run_root.await_count >= 2
