"""Unit tests for rowatch.roblox_presence."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from rowatch.roblox_presence import (
    PresenceResult,
    PresenceType,
    RobloxCookieExtractor,
    RobloxPresenceClient,
)


def _create_chromium_cookies_db(db_path: Path, rows: list[tuple[str, str, str, bytes]]) -> None:
    """Create a minimal Chromium-compatible SQLite cookies database."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE cookies (
                creation_utc INTEGER NOT NULL,
                host_key TEXT NOT NULL,
                name TEXT NOT NULL,
                value TEXT NOT NULL,
                path TEXT NOT NULL,
                expires_utc INTEGER NOT NULL,
                is_secure INTEGER NOT NULL,
                is_httponly INTEGER NOT NULL,
                last_access_utc INTEGER NOT NULL,
                has_expires INTEGER NOT NULL,
                is_persistent INTEGER NOT NULL,
                priority INTEGER NOT NULL,
                encrypted_value BLOB DEFAULT ''
            )
            """
        )
        for idx, (host_key, name, value, encrypted_value) in enumerate(rows, start=1):
            conn.execute(
                """
                INSERT INTO cookies (
                    creation_utc, host_key, name, value, path, expires_utc,
                    is_secure, is_httponly, last_access_utc, has_expires,
                    is_persistent, priority, encrypted_value
                ) VALUES (?, ?, ?, ?, '/', 9999999999, 1, 1, ?, 1, 1, 1, ?)
                """,
                (idx * 1000, host_key, name, value, idx * 1000, encrypted_value),
            )
        conn.commit()
    finally:
        conn.close()


class _MockAiohttpResponse:
    """Async context manager mocking an aiohttp.ClientResponse."""

    def __init__(self, status: int, payload: Any) -> None:
        self.status = status
        self._payload = payload

    async def json(self, **_kwargs: Any) -> Any:
        return self._payload

    async def text(self) -> str:
        return str(self._payload)

    async def __aenter__(self) -> _MockAiohttpResponse:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


def _make_mock_session(
    *,
    get_response: _MockAiohttpResponse | None = None,
    post_response: _MockAiohttpResponse | None = None,
) -> MagicMock:
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.close = AsyncMock()
    session.closed = False
    if get_response is not None:
        session.get = MagicMock(return_value=get_response)
    if post_response is not None:
        session.post = MagicMock(return_value=post_response)
    return session


class TestRobloxCookieExtractor:
    """Tests for parsing .ROBLOSECURITY from Chromium SQLite cookie DBs."""

    def test_parse_cookie_from_sqlite_plaintext(self, tmp_path: Path) -> None:
        db_path = tmp_path / "Cookies"
        expected_cookie = (
            "_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone-to-log-in-as-you"
            "-and-to-steal-your-ROBUX-and-items.|_FAKE_TEST_COOKIE_VALUE"
        )
        _create_chromium_cookies_db(
            db_path,
            [
                (".roblox.com", "RBXEventTrackerV2", "tracker_val", b""),
                (".roblox.com", ".ROBLOSECURITY", expected_cookie, b""),
            ],
        )

        cookie = RobloxCookieExtractor.parse_cookie_from_sqlite(str(db_path))
        assert cookie == expected_cookie

    def test_parse_cookie_from_sqlite_encrypted_returns_none(self, tmp_path: Path) -> None:
        db_path = tmp_path / "Cookies"
        _create_chromium_cookies_db(
            db_path,
            [
                (".roblox.com", ".ROBLOSECURITY", "", b"v10\x01\x02\x03encrypted_payload"),
            ],
        )

        cookie = RobloxCookieExtractor.parse_cookie_from_sqlite(str(db_path))
        assert cookie is None

    def test_parse_cookie_from_sqlite_missing_returns_none(self, tmp_path: Path) -> None:
        db_path = tmp_path / "Cookies"
        _create_chromium_cookies_db(
            db_path,
            [
                (".google.com", "NID", "some_value", b""),
            ],
        )

        cookie = RobloxCookieExtractor.parse_cookie_from_sqlite(str(db_path))
        assert cookie is None


class TestRobloxPresenceClient:
    """Tests for Roblox Users and Presence HTTP API calls."""

    @pytest.mark.asyncio
    async def test_get_authenticated_user_success(self) -> None:
        mock_resp = _MockAiohttpResponse(
            status=200,
            payload={"id": 55443322, "name": "RoWatchTester", "displayName": "RoWatchTester"},
        )
        mock_session = _make_mock_session(get_response=mock_resp)

        with patch("aiohttp.ClientSession", return_value=mock_session):
            client = RobloxPresenceClient()
            user = await client.get_authenticated_user("FAKE_COOKIE")

        assert user is not None
        if isinstance(user, tuple):
            assert user == (55443322, "RoWatchTester")
        elif isinstance(user, dict):
            assert user["id"] == 55443322
            assert user["name"] == "RoWatchTester"
        else:
            assert getattr(user, "id", getattr(user, "user_id", None)) == 55443322

    @pytest.mark.asyncio
    async def test_get_authenticated_user_unauthorized_returns_none(self) -> None:
        mock_resp = _MockAiohttpResponse(
            status=401,
            payload={"errors": [{"code": 0, "message": "Authorization has been denied"}]},
        )
        mock_session = _make_mock_session(get_response=mock_resp)

        with patch("aiohttp.ClientSession", return_value=mock_session):
            client = RobloxPresenceClient()
            user = await client.get_authenticated_user("EXPIRED_COOKIE")

        assert user is None

    @pytest.mark.asyncio
    async def test_get_presences_parses_ingame_online_and_offline(self) -> None:
        mock_resp = _MockAiohttpResponse(
            status=200,
            payload={
                "userPresences": [
                    {
                        "userPresenceType": 2,
                        "lastLocation": "Playing Blox Fruits",
                        "placeId": 2753915549,
                        "rootPlaceId": 2753915549,
                        "gameId": "job-abc-123",
                        "universeId": 994732206,
                        "userId": 1001,
                    },
                    {
                        "userPresenceType": 1,
                        "lastLocation": "Website",
                        "placeId": None,
                        "rootPlaceId": None,
                        "gameId": None,
                        "universeId": None,
                        "userId": 1002,
                    },
                    {
                        "userPresenceType": 0,
                        "lastLocation": "Offline",
                        "placeId": None,
                        "rootPlaceId": None,
                        "gameId": None,
                        "universeId": None,
                        "userId": 1003,
                    },
                ]
            },
        )
        mock_session = _make_mock_session(post_response=mock_resp)

        with patch("aiohttp.ClientSession", return_value=mock_session):
            client = RobloxPresenceClient()
            presences = await client.get_presences([1001, 1002, 1003], cookie="FAKE_COOKIE")

        assert isinstance(presences, dict)
        assert set(presences.keys()) == {1001, 1002, 1003}

        assert isinstance(presences[1001], PresenceResult)
        assert presences[1001].presence_type == PresenceType.IN_GAME
        assert presences[1001].place_id == 2753915549

        assert presences[1002].presence_type == PresenceType.ONLINE
        assert presences[1003].presence_type == PresenceType.OFFLINE
