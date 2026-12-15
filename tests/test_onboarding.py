"""Unit tests for the interactive RoWatch (Telegram) onboarding wizard."""

from __future__ import annotations

from pathlib import Path

import pytest

from rowatch.config import load_config
from rowatch.onboarding import run_onboarding


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "DEVICE_NAME",
        "PRIVATE_URL",
    ):
        monkeypatch.delenv(key, raising=False)


def test_onboarding_public_lobby_single_original_package(tmp_path: Path) -> None:
    answers = iter(
        [
            "R1-CLOUD",                           # device_name
            "123456789:ABCdefGHIjklMNOpqrSTUvwx", # TELEGRAM_BOT_TOKEN
            "987654321",                          # TELEGRAM_CHAT_ID
            "111, 222",                           # authorized_user_ids
            "1",                                  # join mode: 1 = Public Lobby
            "2753915549",                         # Place ID
            "",                                   # package (default com.roblox.client)
            "",                                   # label (default device_name)
            "",                                   # manual user_id (auto via cookie)
            "n",                                  # add another instance?
            "y",                                  # use_presence_api
            "y",                                  # extract_cookies_from_root
            "45",                                 # panel refresh interval (sec)
        ]
    )

    cfg_path = tmp_path / "config.json"
    env_path = tmp_path / ".env"
    run_onboarding(
        config_path=str(cfg_path),
        env_path=str(env_path),
        input_fn=lambda _prompt: next(answers),
        output_fn=lambda _msg: None,
    )

    cfg = load_config(config_path=str(cfg_path), env_path=str(env_path))
    assert cfg.device_name == "R1-CLOUD"
    assert cfg.private_url == "roblox://placeId=2753915549"
    assert len(cfg.instances) == 1
    assert cfg.instances[0].package == "com.roblox.client"
    assert cfg.instances[0].label == "R1-CLOUD"
    assert cfg.instances[0].expected_place_id == 2753915549
    assert cfg.telegram.bot_token == "123456789:ABCdefGHIjklMNOpqrSTUvwx"
    assert cfg.telegram.chat_id == 987654321
    assert cfg.telegram.authorized_user_ids == [111, 222]
    assert cfg.telegram.panel_update_interval_sec == 45


def test_onboarding_private_server_headless_skip_mode(tmp_path: Path) -> None:
    answers = iter(
        [
            "R2-PRIV",
            "",                  # empty rejected -> re-prompts!
            "skip",              # explicit skip for headless mode
            "2",                 # join mode: 2 = Private Server
            "https://www.roblox.com/share?code=XYZ&type=Server",
            "",                  # optional expected_place_id
            "com.roblox.client",
            "Main",
            "998877",            # manual user_id
            "n",
            "y",
            "n",                 # no root cookie extraction
            "60",                # panel refresh interval
        ]
    )

    cfg_path = tmp_path / "config.json"
    env_path = tmp_path / ".env"
    run_onboarding(
        config_path=str(cfg_path),
        env_path=str(env_path),
        input_fn=lambda _prompt: next(answers),
        output_fn=lambda _msg: None,
    )

    cfg = load_config(config_path=str(cfg_path), env_path=str(env_path))
    assert cfg.device_name == "R2-PRIV"
    assert cfg.private_url == "https://www.roblox.com/share?code=XYZ&type=Server"
    assert cfg.telegram.bot_token == ""
    assert cfg.telegram.chat_id == 0
    assert cfg.instances[0].user_id == 998877
    assert cfg.watchdog.extract_cookies_from_root is False


def test_main_uses_saved_config_on_restart_without_onboarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When config.json already exists, main() starts directly without re-running onboarding."""
    from unittest.mock import AsyncMock, patch

    from rowatch import main as main_mod

    cfg_path = tmp_path / "config.json"
    env_path = tmp_path / ".env"
    answers = iter(
        [
            "R1-SAVED",
            "123456789:ABCdefGHIjklMNOpqrSTUvwx",
            "987654321",
            "",
            "1",
            "2753915549",
            "",
            "",
            "",
            "n",
            "y",
            "y",
            "60",
        ]
    )
    run_onboarding(
        config_path=str(cfg_path),
        env_path=str(env_path),
        input_fn=lambda _p: next(answers),
        output_fn=lambda _m: None,
    )

    monkeypatch.chdir(tmp_path)
    run_app_mock = AsyncMock(return_value=0)
    with patch("rowatch.onboarding.run_onboarding") as onboard_mock, patch.object(
        main_mod, "run_app", run_app_mock
    ):
        rc = main_mod.main(["--config", str(cfg_path), "--env", str(env_path)])

    assert rc == 0
    onboard_mock.assert_not_called()
    run_app_mock.assert_awaited_once()
    loaded_cfg = run_app_mock.call_args.args[0]
    assert loaded_cfg.device_name == "R1-SAVED"

