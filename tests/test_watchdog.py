"""Unit tests for rowatch.watchdog (WatchdogManager 2-layer health checks)."""

from __future__ import annotations

import inspect
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from rowatch.config import AppConfig, InstanceConfig, TelegramConfig, WatchdogConfig
from rowatch.roblox_presence import PresenceResult, PresenceType
from rowatch.watchdog import InstanceState, InstanceStatus, WatchdogManager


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
        telegram=TelegramConfig(
            chat_id=0,
            authorized_user_ids=[],
            panel_update_interval_sec=60,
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

    @pytest.mark.asyncio
    async def test_last_healthy_ts_and_uptime_since_launch_tracking(self) -> None:
        cfg = _make_config(fail_threshold=3)
        android = _make_mock_android(process_alive=True)
        presence = _make_mock_presence(PresenceType.IN_GAME)
        manager = WatchdogManager(cfg, android=android, presence_client=presence)

        state = _get_instance_state(manager)
        assert state.last_healthy_ts == 0.0
        assert state.uptime_since_launch == 0.0

        await manager.check_once()
        assert state.status == InstanceStatus.HEALTHY
        assert state.last_healthy_ts > 0.0

        state.last_launch_ts = time.time() - 42.0
        assert 40.0 <= state.uptime_since_launch <= 50.0

    @pytest.mark.asyncio
    async def test_cookie_refresh_on_presence_auth_failure_retries_once(self) -> None:
        cfg = _make_config(fail_threshold=3)
        cfg.watchdog.extract_cookies_from_root = True
        android = _make_mock_android(process_alive=True)

        presence = MagicMock()
        presence.cookie_refresh_needed = True
        presence.clear_cookie_refresh_flag = MagicMock(
            side_effect=lambda: setattr(presence, "cookie_refresh_needed", False)
        )
        presence.get_presences = AsyncMock(
            side_effect=[
                {
                    1001: PresenceResult(
                        user_id=1001,
                        presence_type=PresenceType.UNKNOWN,
                        error="HTTP 401",
                        auth_failed=True,
                    )
                },
                {
                    1001: PresenceResult(
                        user_id=1001,
                        presence_type=PresenceType.IN_GAME,
                        last_location="InGame",
                        place_id=2753915549,
                    )
                },
            ]
        )

        extractor = MagicMock()
        extractor.extract_cookie = AsyncMock(return_value="FRESH_COOKIE")

        manager = WatchdogManager(
            cfg,
            android=android,
            presence_client=presence,
            cookie_extractor=extractor,
        )

        await manager.check_once()

        extractor.extract_cookie.assert_awaited_once_with("com.mangcut.rulod")
        assert presence.get_presences.await_count == 2
        assert presence.get_presences.await_args_list[1].kwargs["cookie"] == "FRESH_COOKIE"
        state = _get_instance_state(manager)
        assert state.status == InstanceStatus.HEALTHY
        assert state.consecutive_failures == 0

    @pytest.mark.asyncio
    async def test_check_once_isolates_unexpected_exception_from_single_instance(
        self,
    ) -> None:
        cfg = _make_config(fail_threshold=3)
        cfg.instances.append(
            InstanceConfig(
                package="com.roblox.good",
                label="R1-TEST-2",
                user_id=1002,
                cookie="FAKE_COOKIE_2",
            )
        )

        android = _make_mock_android(process_alive=True)

        async def _fake_is_running(pkg: str) -> bool:
            if pkg == "com.mangcut.rulod":
                raise RuntimeError("su shell crashed")
            return True

        android.is_process_running = AsyncMock(side_effect=_fake_is_running)

        presence = MagicMock()
        presence.cookie_refresh_needed = False
        presence.get_presences = AsyncMock(
            return_value={
                1002: PresenceResult(
                    user_id=1002,
                    presence_type=PresenceType.IN_GAME,
                    last_location="InGame",
                )
            }
        )

        manager = WatchdogManager(cfg, android=android, presence_client=presence)
        await manager.check_once()

        bad_state = _get_instance_state(manager, "com.mangcut.rulod")
        good_state = _get_instance_state(manager, "com.roblox.good")
        assert "su shell crashed" in bad_state.last_error
        assert good_state.status == InstanceStatus.HEALTHY
        assert good_state.last_healthy_ts > 0.0

    @pytest.mark.asyncio
    async def test_reconnect_instance_exception_transitions_to_cooldown(self) -> None:
        cfg = _make_config(fail_threshold=2, cooldown_base_sec=30)
        android = _make_mock_android(process_alive=False)
        android.launch_roblox = AsyncMock(side_effect=RuntimeError("am start boom"))
        presence = _make_mock_presence(PresenceType.OFFLINE)

        manager = WatchdogManager(cfg, android=android, presence_client=presence)
        ok, detail = await manager.reconnect_instance("com.mangcut.rulod", reason="test")

        assert ok is False
        assert "am start boom" in detail
        state = _get_instance_state(manager)
        assert state.status == InstanceStatus.COOLDOWN
        assert state.cooldown_until_ts > time.time()
