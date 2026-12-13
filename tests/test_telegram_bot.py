"""Unit tests for the Single-Message Live Screenshot + Telegram Control Panel."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from rowatch.android import SystemMetrics
from rowatch.config import AppConfig, InstanceConfig, TelegramConfig, WatchdogConfig
from rowatch.roblox_presence import PresenceType
from rowatch.state_store import StateStore
from rowatch.telegram_bot import (
    RoWatchTelegramBot,
    TelegramNotifier,
    build_control_keyboard,
    format_panel_html,
)
from rowatch.watchdog import InstanceState, InstanceStatus


def _make_config(state_file: Path) -> AppConfig:
    return AppConfig(
        device_name="R1-TG",
        private_url="roblox://placeId=2753915549",
        state_file=str(state_file),
        instances=[InstanceConfig(package="com.roblox.client", label="R1-TG")],
        watchdog=WatchdogConfig(),
        telegram=TelegramConfig(
            bot_token="123456:FAKE_TOKEN",
            chat_id=999888777,
            authorized_user_ids=[42],
            panel_update_interval_sec=60,
        ),
    )


def test_format_panel_html_and_keyboard() -> None:
    metrics = SystemMetrics(
        cpu_percent=23.5,
        mem_used_gb=2.1,
        mem_total_gb=4.0,
        uptime_hours=12.4,
        battery_temp_c=35.0,
    )
    state = InstanceState(
        package="com.roblox.client",
        label="R1-TG",
        status=InstanceStatus.HEALTHY,
        process_alive=True,
        presence_type=PresenceType.IN_GAME,
        username="PlayerOne",
        last_location="Blox Fruits",
        restart_count=1,
    )
    caption = format_panel_html("R1-TG", metrics, [state], is_paused=False)
    assert "RoWatch — R1-TG" in caption
    assert "23.5%" in caption
    assert "PlayerOne" in caption
    assert "InGame" in caption
    assert len(caption) <= 1024

    kb = build_control_keyboard([state], is_paused=False)
    callbacks = [btn["callback_data"] for row in kb["inline_keyboard"] for btn in row]
    assert "rw:reconnect_all" in callbacks
    assert "rw:snapshot" in callbacks
    assert "rw:toggle_pause" in callbacks
    assert "rw:reboot_ask" in callbacks


@pytest.mark.asyncio
async def test_single_photo_panel_creates_then_edits_in_place(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path / "state.json")
    store = StateStore(cfg.state_file)

    shot1 = tmp_path / "shot1.png"
    shot1.write_bytes(b"\x89PNG\r\n\x1a\nFAKE1")
    shot2 = tmp_path / "shot2.png"
    shot2.write_bytes(b"\x89PNG\r\n\x1a\nFAKE2")

    android = MagicMock()
    android.capture_screenshot = AsyncMock(side_effect=[str(shot1), str(shot2)])
    android.get_system_metrics = AsyncMock(
        return_value=SystemMetrics(10.0, 1.5, 4.0, 2.0, 33.0)
    )

    watchdog = MagicMock()
    watchdog.get_states.return_value = [
        InstanceState(
            package="com.roblox.client",
            label="R1-TG",
            status=InstanceStatus.HEALTHY,
            process_alive=True,
            presence_type=PresenceType.IN_GAME,
        )
    ]
    watchdog.is_all_paused.return_value = False

    notifier = TelegramNotifier(cfg)
    notifier.send_photo_panel = AsyncMock(return_value=5001)  # type: ignore[method-assign]
    notifier.edit_photo_panel = AsyncMock(return_value=True)  # type: ignore[method-assign]

    bot = RoWatchTelegramBot(cfg, android, watchdog, store, notifier)

    # First call creates the single photo panel message (msg_id=5001)
    msg_id_1 = await bot.ensure_panel_message(with_screenshot=True)
    assert msg_id_1 == 5001
    notifier.send_photo_panel.assert_awaited_once()
    notifier.edit_photo_panel.assert_not_awaited()

    saved = await store.get_panel_message("R1-TG")
    assert saved == {"channel_id": 999888777, "message_id": 5001, "is_photo": True}

    # Second call edits the SAME message in-place with the new screenshot!
    msg_id_2 = await bot.ensure_panel_message(with_screenshot=True)
    assert msg_id_2 == 5001
    notifier.send_photo_panel.assert_awaited_once()
    notifier.edit_photo_panel.assert_awaited_once()
