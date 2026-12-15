"""Unit tests for rowatch.config and rowatch.android."""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from rowatch.android import (
    AndroidController,
    _PNG_MAGIC,
    _cleanup_local_temp_shots,
    _is_valid_png_bytes,
    _is_valid_png_file,
)
from rowatch.config import (
    AppConfig,
    InstanceConfig,
    TelegramConfig,
    WatchdogConfig,
    load_config,
)


class TestLoadConfig:
    """Tests for JSON loading, .env overrides, and legacy instance syntax."""

    def test_load_config_standard_json(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Clear relevant env vars to avoid leakage from host environment
        for key in (
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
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
            "telegram": {
                "chat_id": 111222333444,
                "authorized_user_ids": [1051902789833457684],
                "panel_update_interval_sec": 45,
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

        assert isinstance(cfg.telegram, TelegramConfig)
        assert cfg.telegram.chat_id == 111222333444
        assert cfg.telegram.authorized_user_ids == [1051902789833457684]
        assert cfg.telegram.panel_update_interval_sec == 45

    def test_load_config_env_overrides(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in (
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
            "DEVICE_NAME",
        ):
            monkeypatch.delenv(key, raising=False)

        cfg_data = {
            "device_name": "R1-ORIGINAL",
            "private_url": "https://www.roblox.com/share?code=ABC&type=Server",
            "instances": [{"package": "com.roblox.client", "label": "Main"}],
            "telegram": {"chat_id": 100, "authorized_user_ids": []},
        }
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")

        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join(
                [
                    "TELEGRAM_BOT_TOKEN=secret_test_token_123",
                    "TELEGRAM_CHAT_ID=-1009876543210",
                    "DEVICE_NAME=R9-ENV-OVERRIDE",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        cfg = load_config(config_path=str(cfg_file), env_path=str(env_file))

        assert cfg.device_name == "R9-ENV-OVERRIDE"
        assert cfg.telegram.chat_id == -1009876543210
        assert cfg.telegram.bot_token == "secret_test_token_123"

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


class TestScreenshotCapture:
    """Tests for multi-tier screenshot capture, PNG validation, cleanup, and wake checks."""

    @staticmethod
    def _valid_png_bytes() -> bytes:
        return _PNG_MAGIC + b"\x00" * 256

    def test_png_validation_helpers(self, tmp_path: Path) -> None:
        valid_bytes = self._valid_png_bytes()
        assert _is_valid_png_bytes(valid_bytes) is True
        # Too small (<= 100 bytes)
        assert _is_valid_png_bytes(_PNG_MAGIC + b"\x00" * 50) is False
        # Wrong magic header
        assert _is_valid_png_bytes(b"BADHEAD!" + b"\x00" * 200) is False

        good_file = tmp_path / "good.png"
        good_file.write_bytes(valid_bytes)
        assert _is_valid_png_file(str(good_file)) is True

        tiny_file = tmp_path / "tiny.png"
        tiny_file.write_bytes(_PNG_MAGIC + b"\x00" * 10)
        assert _is_valid_png_file(str(tiny_file)) is False

        bad_file = tmp_path / "bad.png"
        bad_file.write_bytes(b"NOT_A_PNG" + b"\x00" * 200)
        assert _is_valid_png_file(str(bad_file)) is False

        assert _is_valid_png_file(str(tmp_path / "missing.png")) is False

    def test_cleanup_local_temp_shots_removes_only_stale_rowatch_pngs(
        self, tmp_path: Path
    ) -> None:
        old_time = time.time() - 900  # 15 minutes ago

        stale_shot = tmp_path / "rowatch_shot_old.png"
        stale_cap = tmp_path / "rowatch_cap_old.png"
        fresh_shot = tmp_path / "rowatch_shot_fresh.png"
        unrelated = tmp_path / "other_app.png"

        for f in (stale_shot, stale_cap, fresh_shot, unrelated):
            f.write_bytes(self._valid_png_bytes())

        os.utime(stale_shot, (old_time, old_time))
        os.utime(stale_cap, (old_time, old_time))
        os.utime(unrelated, (old_time, old_time))

        removed = _cleanup_local_temp_shots(temp_dir=str(tmp_path), max_age_sec=600)

        assert removed == 2
        assert not stale_shot.exists()
        assert not stale_cap.exists()
        assert fresh_shot.exists()
        assert unrelated.exists()

    @pytest.mark.asyncio
    async def test_ensure_display_awake_noop_when_already_awake(self) -> None:
        ctrl = AndroidController()
        ctrl.run_root = AsyncMock(
            return_value=(0, "  mWakefulness=Awake\n  Display Power: state=ON", "")
        )  # type: ignore[method-assign]

        woke = await ctrl._ensure_display_awake()

        assert woke is False
        assert ctrl.run_root.await_count == 1

    @pytest.mark.asyncio
    async def test_ensure_display_awake_wakes_when_asleep_or_dozing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("rowatch.android.asyncio.sleep", AsyncMock())

        for state_line in ("mWakefulness=Asleep", "mWakefulness=Dozing"):
            ctrl = AndroidController()
            ctrl.run_root = AsyncMock(
                side_effect=[
                    (0, f"  {state_line}", ""),
                    (0, "", ""),
                ]
            )  # type: ignore[method-assign]

            woke = await ctrl._ensure_display_awake()

            assert woke is True
            wake_cmd = ctrl.run_root.await_args_list[1].args[0]
            assert "svc power stayon true" in wake_cmd
            assert "KEYCODE_WAKEUP" in wake_cmd

    @pytest.mark.asyncio
    async def test_ensure_display_awake_falls_back_to_dumpsys_display(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("rowatch.android.asyncio.sleep", AsyncMock())
        ctrl = AndroidController()
        ctrl.run_root = AsyncMock(
            side_effect=[
                (1, "", ""),  # dumpsys power failed
                (0, "mScreenState=OFF", ""),  # dumpsys display reports OFF
                (0, "", ""),  # wake command
            ]
        )  # type: ignore[method-assign]

        woke = await ctrl._ensure_display_awake()

        assert woke is True
        assert ctrl.run_root.await_count == 3
        assert "dumpsys display" in ctrl.run_root.await_args_list[1].args[0]

    @pytest.mark.asyncio
    async def test_capture_screenshot_tier1_data_local_tmp_success(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
        ctrl = AndroidController()
        valid_png = self._valid_png_bytes()
        captured_cmds: list[str] = []

        async def fake_run_root(cmd: str, timeout: float = 30.0) -> tuple[int, str, str]:
            captured_cmds.append(cmd)
            if "dumpsys power" in cmd:
                return 0, "mWakefulness=Awake", ""
            if "/data/local/tmp/rowatch_cap_" in cmd and "screencap -p" in cmd:
                # Extract destination path in tmp_path and write valid PNG
                for tok in cmd.split():
                    cleaned = tok.strip("'\";")
                    if cleaned.startswith(str(tmp_path)) and cleaned.endswith(".png"):
                        Path(cleaned).write_bytes(valid_png)
                        break
                return 0, "", ""
            return 0, "", ""

        ctrl.run_root = AsyncMock(side_effect=fake_run_root)  # type: ignore[method-assign]
        ctrl.run_root_bytes = AsyncMock()  # type: ignore[method-assign]

        result = await ctrl.capture_screenshot("/sdcard/.rowatch_shots")

        assert result is not None
        assert Path(result).exists()
        assert Path(result).parent == tmp_path
        # Tier 2 stdout pipe should not have been called
        ctrl.run_root_bytes.assert_not_awaited()
        # Verify cleanup command for /data/local/tmp and rm -f of staging file in Tier 1
        assert any("find /data/local/tmp" in c and "-mmin +10" in c for c in captured_cmds)
        tier1_cmds = [c for c in captured_cmds if "/system/bin/screencap -p /data/local/tmp/" in c]
        assert len(tier1_cmds) == 1
        assert "rm -f /data/local/tmp/rowatch_cap_" in tier1_cmds[0]

    @pytest.mark.asyncio
    async def test_capture_screenshot_falls_back_to_tier2_stdout_pipe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
        ctrl = AndroidController()
        valid_png = self._valid_png_bytes()
        captured_cmds: list[str] = []

        async def fake_run_root(cmd: str, timeout: float = 30.0) -> tuple[int, str, str]:
            captured_cmds.append(cmd)
            if "dumpsys power" in cmd:
                return 0, "mWakefulness=Awake", ""
            if "screencap -p /data/local/tmp/" in cmd:
                return -1, "", "Command timed out after 20.0s"
            return 0, "", ""

        ctrl.run_root = AsyncMock(side_effect=fake_run_root)  # type: ignore[method-assign]
        ctrl.run_root_bytes = AsyncMock(return_value=(0, valid_png, ""))  # type: ignore[method-assign]

        result = await ctrl.capture_screenshot("/sdcard/.rowatch_shots")

        assert result is not None
        assert Path(result).read_bytes() == valid_png
        ctrl.run_root_bytes.assert_awaited_once_with("/system/bin/screencap -p", timeout=20.0)
        # Hung screencap should have been reaped after Tier 1 timeout
        assert any("pkill -9 screencap" in c for c in captured_cmds)

    @pytest.mark.asyncio
    async def test_capture_screenshot_falls_back_to_tier3_shot_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        temp_dir = tmp_path / "tmp"
        shot_dir = tmp_path / "shots"
        temp_dir.mkdir()
        shot_dir.mkdir()
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp_dir))

        ctrl = AndroidController()
        valid_png = self._valid_png_bytes()

        async def fake_run_root(cmd: str, timeout: float = 30.0) -> tuple[int, str, str]:
            if "dumpsys power" in cmd:
                return 0, "mWakefulness=Awake", ""
            if "screencap -p /data/local/tmp/" in cmd:
                return 1, "", "Permission denied"
            if f"/system/bin/screencap -p" in cmd and str(shot_dir) in cmd:
                for tok in cmd.split():
                    cleaned = tok.strip("'\";")
                    if cleaned.startswith(str(shot_dir)) and cleaned.endswith(".png"):
                        Path(cleaned).write_bytes(valid_png)
                        break
                return 0, "", ""
            return 0, "", ""

        ctrl.run_root = AsyncMock(side_effect=fake_run_root)  # type: ignore[method-assign]
        # Tier 2 returns corrupt non-PNG bytes
        ctrl.run_root_bytes = AsyncMock(return_value=(0, b"CORRUPT" * 30, ""))  # type: ignore[method-assign]

        result = await ctrl.capture_screenshot(str(shot_dir))

        assert result is not None
        assert Path(result).exists()
        assert Path(result).parent == shot_dir
        assert Path(result).read_bytes() == valid_png

    @pytest.mark.asyncio
    async def test_capture_screenshot_returns_none_when_all_tiers_invalid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
        ctrl = AndroidController()

        async def fake_run_root(cmd: str, timeout: float = 30.0) -> tuple[int, str, str]:
            if "dumpsys power" in cmd:
                return 0, "mWakefulness=Awake", ""
            if "screencap -p /data/local/tmp/" in cmd:
                # Write truncated (<100 byte) PNG to verify rejection & cleanup
                for tok in cmd.split():
                    cleaned = tok.strip("'\";")
                    if cleaned.startswith(str(tmp_path)) and cleaned.endswith(".png"):
                        Path(cleaned).write_bytes(_PNG_MAGIC + b"\x00" * 10)
                        break
                return 0, "", ""
            if "/system/bin/screencap -p" in cmd:
                return 1, "", "FUSE transport endpoint is not connected"
            return 0, "", ""

        ctrl.run_root = AsyncMock(side_effect=fake_run_root)  # type: ignore[method-assign]
        ctrl.run_root_bytes = AsyncMock(return_value=(0, _PNG_MAGIC + b"\x00" * 5, ""))  # type: ignore[method-assign]

        result = await ctrl.capture_screenshot("/sdcard/.rowatch_shots")

        assert result is None
        # Ensure no invalid temp PNGs were left behind
        assert list(tmp_path.glob("rowatch_shot_*.png")) == []
