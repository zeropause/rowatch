"""Unit tests for the interactive RoWatch onboarding wizard."""

from __future__ import annotations

from pathlib import Path

import pytest

from rowatch.config import load_config
from rowatch.onboarding import run_onboarding


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "DISCORD_BOT_TOKEN",
        "DISCORD_CHANNEL_ID",
        "DISCORD_WEBHOOK_URL",
        "DEVICE_NAME",
        "PRIVATE_URL",
    ):
        monkeypatch.delenv(key, raising=False)


def test_onboarding_public_lobby_single_original_package(tmp_path: Path) -> None:
    answers = iter(
        [
            "R1-CLOUD",          # device_name
            "bot_token_abc",     # DISCORD_BOT_TOKEN
            "123456789",         # DISCORD_CHANNEL_ID
            "https://discord.com/api/webhooks/1/tok",  # DISCORD_WEBHOOK_URL
            "111, 222",          # authorized_user_ids
            "1",                 # join mode: 1 = Public Lobby
            "2753915549",        # Place ID
            "",                  # package (default com.roblox.client)
            "",                  # label (default device_name)
            "",                  # manual user_id (auto via cookie)
            "n",                 # add another instance?
            "y",                 # use_presence_api
            "y",                 # extract_cookies_from_root
            "y",                 # hourly_snapshot
            "1800",              # snapshot interval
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
    assert cfg.discord.channel_id == 123456789
    assert cfg.discord.authorized_user_ids == [111, 222]
    assert cfg.watchdog.hourly_snapshot_interval_sec == 1800


def test_onboarding_private_server_mode(tmp_path: Path) -> None:
    answers = iter(
        [
            "R2-PRIV",
            "",                  # headless webhook-only
            "0",
            "https://discord.com/api/webhooks/2/tok",
            "",
            "2",                 # join mode: 2 = Private Server
            "https://www.roblox.com/share?code=XYZ&type=Server",
            "",                  # optional expected_place_id
            "com.roblox.client",
            "Main",
            "998877",            # manual user_id
            "n",
            "y",
            "n",                 # no root cookie extraction
            "n",                 # no hourly snapshot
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
    assert cfg.instances[0].user_id == 998877
    assert cfg.watchdog.extract_cookies_from_root is False
    assert cfg.watchdog.hourly_snapshot_enabled is False
