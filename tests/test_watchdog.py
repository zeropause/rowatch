"""Unit tests for rowatch.watchdog (WatchdogManager 2-layer health checks)."""

from __future__ import annotations

import inspect
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from rowatch.config import AppConfig, DiscordConfig, InstanceConfig, WatchdogConfig
from rowatch.roblox_presence import PresenceResult, PresenceType
from rowatch.watchdog import InstanceState, WatchdogManager


def _make_config(
    *,
    fail_threshold: int = 3,
    launch_grace_period_sec: int = 60,
    cooldown_base_sec: int = 0,
    use_presence_api: bool = True,
) -> AppConfig:
    return AppConfig(
        device_name="R1-TEST",
        private_url="https://www.roblox.com/share?code=TESTCODE&type=Server",
        log_dir="logs",
        state_file="rowatch_state.json",
        screenshot_dir="/sdcard/.rowatch_shots",
        instances=[
            InstanceConfig(
                package="com.mangcut.rulod",
                label="R1-TEST-1",
                user_id=1001,
                cookie="FAKE_COOKIE",
                expected_place_id=None,
                private_url=None,
            )
        ],
        watchdog=WatchdogConfig(
            check_interval_sec=30,
            fail_threshold=fail_threshold,
            post_launch_wait_sec=0,
            launch_grace_period_sec=launch_grace_period_sec,
            cooldown_base_sec=cooldown_base_sec,
            max_cooldown_sec=300,
            max_uptime_sec=0,
            use_presence_api=use_presence_api,
            extract_cookies_from_root=False,
            hourly_snapshot_enabled=False,
            hourly_snapshot_interval_sec=3600,
        ),
        discord=DiscordConfig(
            channel_id=0,
            authorized_user_ids=[],
            panel_update_interval_sec=60,
            bot_name="RoWatch-Test",
        ),
    )


def _make_mock_android(*, process_alive: bool = True) -> MagicMock:
    android = MagicMock()
    android.is_process_running = AsyncMock(return_value=process_alive)
    android.force_stop = AsyncMock(return_value=True)
    android.launch_roblox = AsyncMock(return_value=(True, "Launched OK"))
    android.clear_cache = AsyncMock(return_value=True)
    return android


def _make_mock_presence(presence_type: PresenceType = PresenceType.IN_GAME) -> MagicMock:
    client = MagicMock()
    client.get_authenticated_user = AsyncMock(return_value=(1001, "TestUser"))
    client.get_presences = AsyncMock(
        return_value={
            1001: PresenceResult(
                user_id=1001,
                username="TestUser",
                presence_type=presence_type,
                last_location="InGame" if presence_type == PresenceType.IN_GAME else "Menu",
                place_id=2753915549 if presence_type == PresenceType.IN_GAME else None,
            )
        }
    )
    return client


def _get_instance_state(manager: WatchdogManager, package: str = "com.mangcut.rulod") -> InstanceState:
    state = manager.get_state(package)
    assert state is not None, f"Instance state not found for {package}"
    return state


async def _maybe_await(result: object) -> object:
    if inspect.isawaitable(result):
        return await result
    return result


class TestWatchdogManager:
    """Tests for 2-layer health checks, thresholds, grace periods, and pause/resume."""

    @pytest.mark.asyncio
    async def test_healthy_instance_does_not_trigger_reconnect(self) -> None:
        cfg = _make_config(fail_threshold=3)
        android = _make_mock_android(process_alive=True)
        presence = _make_mock_presence(PresenceType.IN_GAME)
        manager = WatchdogManager(cfg, android=android, presence_client=presence)

        for _ in range(5):
            await manager.check_once()

        state = _get_instance_state(manager)
        assert state.consecutive_failures == 0
        android.launch_roblox.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dead_process_increments_failures_and_reconnects_at_threshold(self) -> None:
        cfg = _make_config(fail_threshold=3, launch_grace_period_sec=0, cooldown_base_sec=0)
        android = _make_mock_android(process_alive=False)
        presence = _make_mock_presence(PresenceType.OFFLINE)
        manager = WatchdogManager(cfg, android=android, presence_client=presence)

        await manager.check_once()
        assert _get_instance_state(manager).consecutive_failures == 1
        android.launch_roblox.assert_not_awaited()

        await manager.check_once()
        assert _get_instance_state(manager).consecutive_failures == 2
        android.launch_roblox.assert_not_awaited()

        await manager.check_once()
        android.launch_roblox.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_presence", [PresenceType.OFFLINE, PresenceType.ONLINE])
    async def test_non_ingame_presence_triggers_reconnect_at_threshold(
        self, bad_presence: PresenceType
    ) -> None:
        cfg = _make_config(fail_threshold=3, launch_grace_period_sec=0, cooldown_base_sec=0)
        # Process is alive, but Roblox Presence API says account is NOT InGame
        android = _make_mock_android(process_alive=True)
        presence = _make_mock_presence(bad_presence)
        manager = WatchdogManager(cfg, android=android, presence_client=presence)

        await manager.check_once()
        assert _get_instance_state(manager).consecutive_failures == 1
        android.launch_roblox.assert_not_awaited()

        await manager.check_once()
        assert _get_instance_state(manager).consecutive_failures == 2
        android.launch_roblox.assert_not_awaited()

        await manager.check_once()
        android.launch_roblox.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_grace_period_prevents_premature_reconnect(self) -> None:
        cfg = _make_config(fail_threshold=2, launch_grace_period_sec=60, cooldown_base_sec=0)
        android = _make_mock_android(process_alive=True)
        presence = _make_mock_presence(PresenceType.ONLINE)
        manager = WatchdogManager(cfg, android=android, presence_client=presence)

        state = _get_instance_state(manager)
        now = time.time()
        # Set launch timestamp attribute used for grace-period tracking
        state.last_launch_ts = now

        for _ in range(4):
            await manager.check_once()

        android.launch_roblox.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_pause_and_resume_skips_and_restores_checks(self) -> None:
        cfg = _make_config(fail_threshold=3, launch_grace_period_sec=0, cooldown_base_sec=0)
        android = _make_mock_android(process_alive=False)
        presence = _make_mock_presence(PresenceType.OFFLINE)
        manager = WatchdogManager(cfg, android=android, presence_client=presence)

        await _maybe_await(manager.pause_all())
        for _ in range(4):
            await manager.check_once()

        assert _get_instance_state(manager).consecutive_failures == 0
        android.launch_roblox.assert_not_awaited()

        await _maybe_await(manager.resume_all())
        await manager.check_once()

        assert _get_instance_state(manager).consecutive_failures >= 1
