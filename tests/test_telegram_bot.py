"""Unit tests for the Single-Message Live Screenshot + Telegram Control Panel."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from rowatch.android import SystemMetrics
from rowatch.config import AppConfig, InstanceConfig, TelegramConfig, WatchdogConfig
from rowatch.main import make_alert_handler
from rowatch.roblox_presence import PresenceType
from rowatch.state_store import StateStore
from rowatch.telegram_bot import (
    RoWatchTelegramBot,
    TelegramEditResult,
    TelegramNotifier,
    build_control_keyboard,
    format_panel_html,
    is_permanent_message_gone_error,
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


def _make_bot_fixture(
    tmp_path: Path,
    *,
    saved_panel: dict[str, Any] | None = None,
    screenshot_side_effect: Any = None,
) -> tuple[RoWatchTelegramBot, TelegramNotifier, StateStore, MagicMock, MagicMock]:
    cfg = _make_config(tmp_path / "state.json")
    store = StateStore(cfg.state_file)
    if saved_panel is not None:
        store._set_local_panel(
            cfg.device_name,
            int(saved_panel["channel_id"]),
            int(saved_panel["message_id"]),
            is_photo=bool(saved_panel.get("is_photo", True)),
        )

    android = MagicMock()
    if screenshot_side_effect is not None:
        android.capture_screenshot = AsyncMock(side_effect=screenshot_side_effect)
    else:
        android.capture_screenshot = AsyncMock(return_value=None)
    android.get_system_metrics = AsyncMock(
        return_value=SystemMetrics(15.0, 2.0, 4.0, 5.0, 34.5)
    )
    android.reboot_device = AsyncMock(return_value=True)

    watchdog = MagicMock()
    watchdog.get_states.return_value = [
        InstanceState(
            package="com.roblox.client",
            label="R1-TG",
            status=InstanceStatus.HEALTHY,
            process_alive=True,
            presence_type=PresenceType.IN_GAME,
            username="PlayerOne",
            last_location="Blox Fruits",
        )
    ]
    watchdog.is_all_paused.return_value = False
    watchdog.reconnect_all = AsyncMock(return_value=[("com.roblox.client", True, "ok")])
    watchdog.reconnect_instance = AsyncMock(return_value=(True, "ok"))

    notifier = TelegramNotifier(cfg)
    notifier.send_photo_panel = AsyncMock(return_value=9001)  # type: ignore[method-assign]
    notifier.send_message = AsyncMock(return_value=9002)  # type: ignore[method-assign]
    notifier.send_alert = AsyncMock()  # type: ignore[method-assign]
    notifier.edit_photo_panel = AsyncMock(return_value=TelegramEditResult(ok=True))  # type: ignore[method-assign]
    notifier.edit_caption = AsyncMock(return_value=TelegramEditResult(ok=True))  # type: ignore[method-assign]
    notifier.edit_message = AsyncMock(return_value=TelegramEditResult(ok=True))  # type: ignore[method-assign]
    notifier.answer_callback = AsyncMock()  # type: ignore[method-assign]

    bot = RoWatchTelegramBot(cfg, android, watchdog, store, notifier)
    return bot, notifier, store, android, watchdog


@pytest.mark.asyncio
async def test_transient_edit_media_failure_falls_back_to_edit_caption_never_duplicates(
    tmp_path: Path,
) -> None:
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")

    bot, notifier, store, _, _ = _make_bot_fixture(
        tmp_path,
        saved_panel={"channel_id": 999888777, "message_id": 5001, "is_photo": True},
        screenshot_side_effect=[str(shot)],
    )
    notifier.edit_photo_panel = AsyncMock(  # type: ignore[method-assign]
        return_value=TelegramEditResult(
            ok=False,
            permanent_gone=False,
            error="Too Many Requests: retry after 15",
            retry_after=15.0,
        )
    )
    notifier.edit_caption = AsyncMock(return_value=TelegramEditResult(ok=True))  # type: ignore[method-assign]

    msg_id = await bot.ensure_panel_message(with_screenshot=True)

    assert msg_id == 5001
    notifier.edit_photo_panel.assert_awaited_once()
    notifier.edit_caption.assert_awaited_once()
    assert notifier.edit_caption.await_args.args[0] == 5001
    notifier.send_photo_panel.assert_not_awaited()
    notifier.send_message.assert_not_awaited()
    assert await store.get_panel_message("R1-TG") == {
        "channel_id": 999888777,
        "message_id": 5001,
        "is_photo": True,
    }


@pytest.mark.asyncio
async def test_transient_edit_media_and_caption_both_fail_still_never_duplicates(
    tmp_path: Path,
) -> None:
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")

    bot, notifier, store, _, _ = _make_bot_fixture(
        tmp_path,
        saved_panel={"channel_id": 999888777, "message_id": 5001, "is_photo": True},
        screenshot_side_effect=[str(shot)],
    )
    notifier.edit_photo_panel = AsyncMock(  # type: ignore[method-assign]
        return_value=TelegramEditResult(ok=False, permanent_gone=False, error="ClientTimeout")
    )
    notifier.edit_caption = AsyncMock(  # type: ignore[method-assign]
        return_value=TelegramEditResult(ok=False, permanent_gone=False, error="ClientTimeout")
    )

    msg_id = await bot.ensure_panel_message(with_screenshot=True)

    assert msg_id == 5001
    notifier.send_photo_panel.assert_not_awaited()
    notifier.send_message.assert_not_awaited()
    assert (await store.get_panel_message("R1-TG"))["message_id"] == 5001  # type: ignore[index]


@pytest.mark.asyncio
async def test_capture_screenshot_none_updates_caption_on_same_message_id(
    tmp_path: Path,
) -> None:
    bot, notifier, store, _, _ = _make_bot_fixture(
        tmp_path,
        saved_panel={"channel_id": 999888777, "message_id": 5001, "is_photo": True},
        screenshot_side_effect=[None],
    )

    msg_id = await bot.ensure_panel_message(with_screenshot=True)

    assert msg_id == 5001
    notifier.edit_photo_panel.assert_not_awaited()
    notifier.edit_caption.assert_awaited_once()
    assert notifier.edit_caption.await_args.args[0] == 5001
    notifier.send_photo_panel.assert_not_awaited()
    notifier.send_message.assert_not_awaited()
    assert (await store.get_panel_message("R1-TG"))["message_id"] == 5001  # type: ignore[index]


@pytest.mark.asyncio
async def test_existing_text_panel_never_creates_duplicate_even_when_screenshot_returns(
    tmp_path: Path,
) -> None:
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")

    bot, notifier, store, _, _ = _make_bot_fixture(
        tmp_path,
        saved_panel={"channel_id": 999888777, "message_id": 6001, "is_photo": False},
        screenshot_side_effect=[str(shot)],
    )

    msg_id = await bot.ensure_panel_message(with_screenshot=True)

    assert msg_id == 6001
    notifier.edit_message.assert_awaited_once()
    assert notifier.edit_message.await_args.args[0] == 6001
    notifier.send_photo_panel.assert_not_awaited()
    notifier.send_message.assert_not_awaited()
    assert not shot.exists()  # temp screenshot cleaned up
    assert (await store.get_panel_message("R1-TG"))["message_id"] == 6001  # type: ignore[index]


@pytest.mark.asyncio
async def test_watchdog_alerts_never_send_extra_messages_and_update_rolling_event_log(
    tmp_path: Path,
) -> None:
    bot, notifier, _, _, _ = _make_bot_fixture(
        tmp_path,
        saved_panel={"channel_id": 999888777, "message_id": 5001, "is_photo": True},
    )
    on_alert = make_alert_handler(lambda: bot)

    # Simulate 4 watchdog alerts/restarts (only last 3 should remain in rolling log)
    await on_alert("warning", "Reconnect #1", "R1-TG presence OFFLINE")
    await on_alert("error", "Crash", "R1-TG process died")
    await on_alert("warning", "Reconnect #2", "R1-TG relaunching")
    await on_alert("info", "Recovered", "R1-TG back InGame")

    # Must NEVER call send_alert, send_message, or send_photo_panel
    notifier.send_alert.assert_not_awaited()
    notifier.send_message.assert_not_awaited()
    notifier.send_photo_panel.assert_not_awaited()

    events = bot.get_events()
    assert len(events) == 3
    assert "Reconnect #1" not in " ".join(events)
    assert "Crash: R1-TG process died" in events[0]
    assert "Reconnect #2: R1-TG relaunching" in events[1]
    assert "Recovered: R1-TG back InGame" in events[2]

    # Refreshing panel renders the rolling event log inside the single caption (<=1024 chars)
    await bot.ensure_panel_message(with_screenshot=False)
    notifier.edit_caption.assert_awaited_once()
    caption_sent = notifier.edit_caption.await_args.args[1]
    assert "<b>Events:</b>" in caption_sent
    assert "Crash: R1-TG process died" in caption_sent
    assert "Recovered: R1-TG back InGame" in caption_sent
    assert len(caption_sent) <= 1024


@pytest.mark.asyncio
async def test_permanent_message_not_found_recreates_panel_and_saves_new_id(
    tmp_path: Path,
) -> None:
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")

    bot, notifier, store, _, _ = _make_bot_fixture(
        tmp_path,
        saved_panel={"channel_id": 999888777, "message_id": 5001, "is_photo": True},
        screenshot_side_effect=[str(shot)],
    )
    notifier.edit_photo_panel = AsyncMock(  # type: ignore[method-assign]
        return_value=TelegramEditResult(
            ok=False,
            permanent_gone=True,
            error="Bad Request: message to edit not found",
        )
    )
    notifier.send_photo_panel = AsyncMock(return_value=7777)  # type: ignore[method-assign]

    msg_id = await bot.ensure_panel_message(with_screenshot=True)

    assert msg_id == 7777
    notifier.edit_photo_panel.assert_awaited_once()
    notifier.edit_caption.assert_not_awaited()
    notifier.send_photo_panel.assert_awaited_once()
    assert await store.get_panel_message("R1-TG") == {
        "channel_id": 999888777,
        "message_id": 7777,
        "is_photo": True,
    }


@pytest.mark.asyncio
async def test_force_new_recreates_panel_on_explicit_panel_command(
    tmp_path: Path,
) -> None:
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")

    bot, notifier, store, _, _ = _make_bot_fixture(
        tmp_path,
        saved_panel={"channel_id": 999888777, "message_id": 5001, "is_photo": True},
        screenshot_side_effect=[str(shot)],
    )
    notifier.send_photo_panel = AsyncMock(return_value=8888)  # type: ignore[method-assign]

    await bot._handle_command(
        {"text": "/panel", "chat": {"id": 999888777}, "from": {"id": 42}}
    )

    notifier.send_photo_panel.assert_awaited_once()
    assert (await store.get_panel_message("R1-TG"))["message_id"] == 8888  # type: ignore[index]


@pytest.mark.asyncio
async def test_commands_and_callbacks_never_post_extra_messages(
    tmp_path: Path,
) -> None:
    bot, notifier, _, _, _ = _make_bot_fixture(
        tmp_path,
        saved_panel={"channel_id": 999888777, "message_id": 5001, "is_photo": True},
    )
    base_msg = {"chat": {"id": 999888777}, "from": {"id": 42}}

    for cmd in ("/start", "/status", "/snapshot", "/pause", "/resume", "/reconnect", "/reboot"):
        await bot._handle_command({"text": cmd, **base_msg})

    # None of these commands may ever call send_message or send_photo_panel
    notifier.send_message.assert_not_awaited()
    notifier.send_photo_panel.assert_not_awaited()
    assert notifier.edit_caption.await_count >= 7

    # Inline button callbacks also update in-place + toast via answer_callback
    cb_msg = {"chat": {"id": 999888777}, "message_id": 5001, "photo": [{"file_id": "x"}]}
    for cb_data in ("rw:snapshot", "rw:toggle_pause", "rw:reboot_ask", "rw:reboot_cancel"):
        await bot._handle_callback(
            {"id": f"cb-{cb_data}", "data": cb_data, "from": {"id": 42}, "message": cb_msg}
        )

    notifier.send_message.assert_not_awaited()
    notifier.send_photo_panel.assert_not_awaited()
    assert notifier.answer_callback.await_count == 4


def test_is_permanent_message_gone_error_classification() -> None:
    assert is_permanent_message_gone_error("Bad Request: message to edit not found")
    assert is_permanent_message_gone_error("Bad Request: MESSAGE_ID_INVALID")
    assert is_permanent_message_gone_error("Bad Request: chat not found")

    assert not is_permanent_message_gone_error("Too Many Requests: retry after 5")
    assert not is_permanent_message_gone_error("Bad Request: wrong file identifier")
    assert not is_permanent_message_gone_error("TimeoutError")
    assert not is_permanent_message_gone_error(None)


def test_format_panel_html_respects_1024_char_limit_with_long_events() -> None:
    metrics = SystemMetrics(50.0, 3.0, 4.0, 99.0, 42.0)
    states = [
        InstanceState(
            package=f"com.roblox.client{i}",
            label=f"R{i}-VSP",
            status=InstanceStatus.RECONNECTING,
            process_alive=True,
            presence_type=PresenceType.OFFLINE,
            username=f"LongUsernameAccount{i}",
            last_location="Some Very Long Roblox Experience Name",
            restart_count=12,
            last_error="Presence OFFLINE for 3 consecutive checks, triggering reconnect",
        )
        for i in range(4)
    ]
    long_events = [
        f"21:5{i} 🔄 Reconnecting R{i}-VSP because of very long error message " + ("x" * 120)
        for i in range(3)
    ]
    caption = format_panel_html("R1-VSP", metrics, states, events=long_events)
    assert len(caption) <= 1024
    # Verify balanced basic HTML tags
    assert caption.count("<b>") == caption.count("</b>")
    assert caption.count("<i>") == caption.count("</i>")
    assert caption.count("<code>") == caption.count("</code>")


class _FakeResponse:
    def __init__(self, status: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._payload = payload
        self.headers = headers or {}

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def json(self, content_type: Any = None) -> dict[str, Any]:
        return self._payload


@pytest.mark.asyncio
async def test_notifier_handles_429_retry_after_and_permanent_errors(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path / "state.json")

    # 1) Short 429 retry_after retries inline and succeeds
    fake_session = MagicMock()
    fake_session.closed = False
    fake_session.post = MagicMock(
        side_effect=[
            _FakeResponse(
                429,
                {
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many Requests: retry after 0",
                    "parameters": {"retry_after": 0},
                },
            ),
            _FakeResponse(200, {"ok": True, "result": True}),
        ]
    )
    notifier = TelegramNotifier(cfg, session=fake_session)
    res = await notifier.edit_caption(5001, "Updated caption")
    assert res.ok is True
    assert res.permanent_gone is False
    assert fake_session.post.call_count == 2

    # 2) Permanent "message to edit not found" sets permanent_gone=True
    fake_session2 = MagicMock()
    fake_session2.closed = False
    fake_session2.post = MagicMock(
        return_value=_FakeResponse(
            400,
            {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: message to edit not found",
            },
        )
    )
    notifier2 = TelegramNotifier(cfg, session=fake_session2)
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")
    res2 = await notifier2.edit_photo_panel(5001, str(shot), "Caption", cleanup_file=True)
    assert res2.ok is False
    assert res2.permanent_gone is True
    assert "message to edit not found" in (res2.error or "")
