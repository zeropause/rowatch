"""Roblox cookie extraction (root SQLite) and Presence API client."""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import sqlite3
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import IntEnum
from typing import Any, Optional

import aiohttp

from rowatch.android import AndroidController

logger = logging.getLogger("rowatch.presence")

_AUTH_URL = "https://users.roblox.com/v1/users/authenticated"
_PRESENCE_URL = "https://presence.roblox.com/v1/presence/users"
_MAX_PRESENCE_BATCH = 100


class PresenceType(IntEnum):
    """Roblox userPresenceType enum."""

    UNKNOWN = -1
    OFFLINE = 0
    ONLINE = 1
    IN_GAME = 2
    IN_STUDIO = 3


@dataclass
class PresenceResult:
    """Result from Roblox Presence API for a single user."""

    user_id: int
    presence_type: PresenceType
    username: Optional[str] = None
    last_location: str = ""
    place_id: Optional[int] = None
    root_place_id: Optional[int] = None
    game_id: Optional[str] = None
    error: Optional[str] = None
    auth_failed: bool = False


def _parse_retry_after(
    headers: Any,
    default_sec: float = 30.0,
    max_sec: float = 300.0,
) -> float:
    """Parse an HTTP Retry-After header (seconds or HTTP-date), clamped safely."""
    if not headers or not hasattr(headers, "get"):
        return default_sec

    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return default_sec

    raw_str = str(raw).strip()
    if not raw_str:
        return default_sec

    try:
        seconds = float(raw_str)
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            seconds = (dt - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return default_sec

    if seconds <= 0:
        return 1.0
    return min(max(seconds, 1.0), max_sec)


def parse_cookie_from_sqlite(db_path: str) -> Optional[str]:
    """Read the .ROBLOSECURITY cookie from a Chromium WebView SQLite Cookies DB."""
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(db_path, timeout=5.0)
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT value, encrypted_value
            FROM cookies
            WHERE name = '.ROBLOSECURITY' AND host_key LIKE '%roblox.com%'
            ORDER BY last_access_utc DESC
            LIMIT 1
            """
        )
        row = cursor.fetchone()
        if not row:
            return None

        value, encrypted_value = row
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="ignore")
        if isinstance(value, str) and value.strip():
            return value.strip()

        if encrypted_value:
            logger.warning(
                "Found encrypted .ROBLOSECURITY in %s (Chromium encryption active); "
                "configure a manual 'cookie' or 'user_id' in config.json as fallback.",
                db_path,
            )
        return None
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Failed to read cookies SQLite %s: %s", db_path, exc)
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


class RobloxCookieExtractor:
    """Extracts .ROBLOSECURITY cookies from rooted Android WebView SQLite databases."""

    COOKIE_PATHS = [
        "/data/data/{pkg}/app_webview/Default/Cookies",
        "/data/data/{pkg}/app_webview/Cookies",
    ]

    parse_cookie_from_sqlite = staticmethod(parse_cookie_from_sqlite)

    def __init__(self, android: AndroidController) -> None:
        self.android = android

    async def extract_cookie(self, package: str) -> Optional[str]:
        """Copy the package's WebView Cookies DB to a temp file and parse .ROBLOSECURITY."""
        for template in self.COOKIE_PATHS:
            src_path = template.format(pkg=package)
            q_src = shlex.quote(src_path)

            tmp_name = f"rowatch_cookies_{uuid.uuid4().hex[:10]}.db"
            tmp_path = os.path.join(tempfile.gettempdir(), tmp_name)
            q_tmp = shlex.quote(tmp_path)

            try:
                # Copy main DB (and optional WAL/SHM sidecars if present) to avoid SQLite locking
                copy_cmd = (
                    f"if [ -f {q_src} ]; then "
                    f"cp {q_src} {q_tmp} && chmod 644 {q_tmp}; "
                    f"[ -f {q_src}-wal ] && cp {q_src}-wal {q_tmp}-wal && chmod 644 {q_tmp}-wal; "
                    f"[ -f {q_src}-shm ] && cp {q_src}-shm {q_tmp}-shm && chmod 644 {q_tmp}-shm; "
                    f"true; else false; fi"
                )
                rc, _, _ = await self.android.run_root(copy_cmd, timeout=10.0)
                if rc != 0:
                    continue

                cookie = await asyncio.to_thread(parse_cookie_from_sqlite, tmp_path)
                if cookie:
                    return cookie
            finally:
                for suffix in ("", "-wal", "-shm"):
                    candidate = f"{tmp_path}{suffix}"
                    try:
                        if os.path.exists(candidate):
                            os.remove(candidate)
                    except OSError:
                        pass

        return None


class RobloxPresenceClient:
    """Async client for Roblox authenticated user lookup and batched Presence API."""

    def __init__(
        self,
        session: Optional[aiohttp.ClientSession] = None,
        timeout_sec: float = 15.0,
    ) -> None:
        self._session = session
        self._owns_session = session is None
        self._connector: Optional[aiohttp.TCPConnector] = None
        self._timeout = aiohttp.ClientTimeout(total=timeout_sec)
        self._rate_limited_until: float = 0.0
        self.cookie_refresh_needed: bool = False

    @property
    def rate_limit_remaining_sec(self) -> float:
        """Return remaining seconds of active HTTP 429 rate-limit backoff."""
        return max(0.0, self._rate_limited_until - time.monotonic())

    def clear_cookie_refresh_flag(self) -> None:
        """Reset the cookie re-extraction trigger flag."""
        self.cookie_refresh_needed = False

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                ttl_dns_cache=60,
                enable_cleanup_closed=True,
            )
            self._connector = connector
            self._session = aiohttp.ClientSession(
                timeout=self._timeout,
                connector=connector,
            )
            self._owns_session = True
        return self._session

    async def get_authenticated_user(self, cookie: str) -> Optional[tuple[int, str]]:
        """Resolve (user_id, username) for a .ROBLOSECURITY cookie."""
        if not cookie:
            return None

        remaining = self.rate_limit_remaining_sec
        if remaining > 0:
            logger.debug(
                "Skipping Roblox auth lookup; rate limited for %.1fs more", remaining
            )
            return None

        session = await self._get_session()
        headers = {
            "Cookie": f".ROBLOSECURITY={cookie}",
            "Accept": "application/json",
        }
        try:
            async with session.get(
                _AUTH_URL, headers=headers, timeout=self._timeout
            ) as resp:
                if resp.status == 200:
                    self.cookie_refresh_needed = False
                    data = await resp.json(content_type=None)
                    uid = data.get("id")
                    name = data.get("name")
                    if uid is not None and name is not None:
                        return int(uid), str(name)
                    return None
                if resp.status in (401, 403):
                    self.cookie_refresh_needed = True
                    logger.warning(
                        "Roblox cookie is invalid or expired (HTTP %s); "
                        "marking for cookie re-extraction",
                        resp.status,
                    )
                elif resp.status == 429:
                    retry_after = _parse_retry_after(getattr(resp, "headers", None))
                    self._rate_limited_until = time.monotonic() + retry_after
                    logger.warning(
                        "Roblox auth endpoint rate limited (HTTP 429); "
                        "backing off for %.0fs",
                        retry_after,
                    )
                else:
                    logger.warning("Roblox auth lookup failed: HTTP %s", resp.status)
                return None
        except (asyncio.TimeoutError, aiohttp.ClientError, ValueError) as exc:
            logger.warning("Roblox auth lookup error: %s", exc)
            return None

    async def get_presences(
        self,
        user_ids: list[int],
        cookie: Optional[str] = None,
    ) -> dict[int, PresenceResult]:
        """Fetch Roblox presence for a batch of user IDs.

        Never raises on HTTP 429, network failures, or timeouts; returns PresenceResult
        entries with ``presence_type=PresenceType.UNKNOWN`` and ``error`` populated.
        """
        if not user_ids:
            return {}

        unique_ids = list(dict.fromkeys(int(uid) for uid in user_ids))
        results: dict[int, PresenceResult] = {}

        remaining = self.rate_limit_remaining_sec
        if remaining > 0:
            err_msg = f"HTTP 429 rate limited (retry in {int(remaining) + 1}s)"
            logger.debug("Skipping Roblox Presence API call: %s", err_msg)
            for uid in unique_ids:
                results[uid] = PresenceResult(
                    user_id=uid,
                    username=None,
                    presence_type=PresenceType.UNKNOWN,
                    error=err_msg,
                )
            return results

        session = await self._get_session()

        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if cookie:
            headers["Cookie"] = f".ROBLOSECURITY={cookie}"

        for i in range(0, len(unique_ids), _MAX_PRESENCE_BATCH):
            chunk = unique_ids[i : i + _MAX_PRESENCE_BATCH]
            try:
                async with session.post(
                    _PRESENCE_URL,
                    json={"userIds": chunk},
                    headers=headers,
                    timeout=self._timeout,
                ) as resp:
                    if resp.status == 429:
                        retry_after = _parse_retry_after(getattr(resp, "headers", None))
                        self._rate_limited_until = time.monotonic() + retry_after
                        err_msg = f"HTTP 429 rate limited (retry after {int(retry_after)}s)"
                        logger.warning("Roblox Presence API rate limited: %s", err_msg)
                        for uid in unique_ids[i:]:
                            results[uid] = PresenceResult(
                                user_id=uid,
                                username=None,
                                presence_type=PresenceType.UNKNOWN,
                                error=err_msg,
                            )
                        break

                    if resp.status in (401, 403):
                        auth_failed = bool(cookie)
                        if auth_failed:
                            self.cookie_refresh_needed = True
                        err_msg = f"HTTP {resp.status}"
                        logger.warning(
                            "Roblox Presence API auth failed (%s)%s",
                            err_msg,
                            "; marking for cookie re-extraction" if auth_failed else "",
                        )
                        for uid in unique_ids[i:]:
                            results[uid] = PresenceResult(
                                user_id=uid,
                                username=None,
                                presence_type=PresenceType.UNKNOWN,
                                error=err_msg,
                                auth_failed=auth_failed,
                            )
                        break

                    if resp.status != 200:
                        err_msg = f"HTTP {resp.status}"
                        logger.warning("Roblox Presence API failed: %s", err_msg)
                        for uid in chunk:
                            results[uid] = PresenceResult(
                                user_id=uid,
                                username=None,
                                presence_type=PresenceType.UNKNOWN,
                                error=err_msg,
                            )
                        continue

                    if cookie:
                        self.cookie_refresh_needed = False

                    payload = await resp.json(content_type=None)
                    entries = payload.get("userPresences", []) if isinstance(payload, dict) else []
                    seen_in_chunk: set[int] = set()

                    for entry in entries:
                        if not isinstance(entry, dict) or entry.get("userId") is None:
                            continue
                        uid = int(entry["userId"])
                        seen_in_chunk.add(uid)
                        raw_type = entry.get("userPresenceType", -1)
                        try:
                            p_type = PresenceType(int(raw_type))
                        except (TypeError, ValueError):
                            p_type = PresenceType.UNKNOWN

                        place_id = entry.get("placeId")
                        root_place_id = entry.get("rootPlaceId")
                        results[uid] = PresenceResult(
                            user_id=uid,
                            username=None,
                            presence_type=p_type,
                            last_location=str(entry.get("lastLocation") or ""),
                            place_id=int(place_id) if place_id is not None else None,
                            root_place_id=(
                                int(root_place_id) if root_place_id is not None else None
                            ),
                            game_id=(
                                str(entry["gameId"])
                                if entry.get("gameId") is not None
                                else None
                            ),
                        )

                    for uid in chunk:
                        if uid not in seen_in_chunk:
                            results[uid] = PresenceResult(
                                user_id=uid,
                                username=None,
                                presence_type=PresenceType.UNKNOWN,
                                error="User missing from presence response",
                            )

            except asyncio.TimeoutError:
                logger.warning("Roblox Presence API timed out")
                for uid in chunk:
                    results[uid] = PresenceResult(
                        user_id=uid,
                        username=None,
                        presence_type=PresenceType.UNKNOWN,
                        error="Request timed out",
                    )
            except (aiohttp.ClientError, ValueError) as exc:
                logger.warning("Roblox Presence API error: %s", exc)
                for uid in chunk:
                    results[uid] = PresenceResult(
                        user_id=uid,
                        username=None,
                        presence_type=PresenceType.UNKNOWN,
                        error=str(exc),
                    )

        return results

    async def close(self) -> None:
        """Close the underlying aiohttp session if owned by this client."""
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
        if self._connector is not None and not self._connector.closed:
            await self._connector.close()
            self._connector = None
