"""Single-Message Live Screenshot + Telegram Control Panel for RoWatch (pure aiohttp)."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import time
from typing import Any, Optional

import aiohttp

from rowatch.android import AndroidController, SystemMetrics
from rowatch.config import AppConfig
from rowatch.roblox_presence import PresenceType
from rowatch.state_store import StateStore
from rowatch.watchdog import InstanceState, InstanceStatus, WatchdogManager

logger = logging.getLogger("rowatch.telegram")

_API_BASE = "https://api.telegram.org/bot{token}/{method}"

STATUS_EMOJI: dict[InstanceStatus, str] = {
    InstanceStatus.HEALTHY: "🟢",
    InstanceStatus.STARTING: "🔵",
    InstanceStatus.DEGRADED: "🟡",
    InstanceStatus.RECONNECTING: "🔄",
    InstanceStatus.COOLDOWN: "⏳",
    InstanceStatus.DOWN: "🔴",
    InstanceStatus.PAUSED: "⏸️",
}

PRESENCE_LABEL: dict[PresenceType, str] = {
    PresenceType.IN_GAME: "InGame",
    PresenceType.ONLINE: "Lobby/Online",
    PresenceType.OFFLINE: "Offline",
    PresenceType.IN_STUDIO: "InStudio",
    PresenceType.UNKNOWN: "Unknown",
}

ALERT_EMOJI: dict[str, str] = {
    "info": "ℹ️",
    "success": "✅",
    "warning": "⚠️",
    "error": "🚨",
}


def _esc(text: Any) -> str:
    return html.escape(str(text), quote=False)


def _safe_delete(path: Optional[str]) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except OSError:
        pass


def format_panel_html(
    device_name: str,
    metrics: Optional[SystemMetrics],
    states: list[InstanceState],
    *,
    is_paused: bool = False,
    last_event: str = "",
    title: Optional[str] = None,
) -> str:
    """Render the live Telegram Control Panel caption in HTML (fits 1024-char photo caption limit)."""
    header = title or f"🎮 RoWatch — {device_name}"
    wd_badge = "⏸️ PAUSED" if is_paused else "🟢 ACTIVE"

    lines = [f"<b>{_esc(header)}</b>  |  {wd_badge}"]

    if metrics is not None:
        telem = (
            f"CPU <code>{metrics.cpu_percent:.1f}%</code> | "
            f"RAM <code>{metrics.mem_used_gb:.2f}/{metrics.mem_total_gb:.2f} GB</code> | "
            f"Up <code>{metrics.uptime_hours:.1f}h</code>"
        )
        if metrics.battery_temp_c is not None:
            telem += f" | <code>{metrics.battery_temp_c:.1f}°C</code>"
        lines.append(telem)

    lines.append("")
    if not states:
        lines.append("<i>No Roblox instances configured.</i>")
    else:
        for st in states:
            emoji = STATUS_EMOJI.get(st.status, "⚪")
            pid_icon = "✅" if st.process_alive else "❌"
            pres = PRESENCE_LABEL.get(st.presence_type, "Unknown")
            user_str = f" (@{_esc(st.username)})" if st.username else ""
            loc_str = f" • {_esc(st.last_location)}" if st.last_location else ""
            lines.append(
                f"{emoji} <b>{_esc(st.label)}</b>{user_str}\n"
                f"PID {pid_icon} | <code>{pres}</code>{loc_str} | Restarts: <code>{st.restart_count}</code>"
            )
            if st.last_error:
                lines.append(f"⚠️ <i>{_esc(st.last_error[:90])}</i>")

    if last_event:
        lines.append(f"\n📌 <i>{_esc(last_event[:140])}</i>")

    lines.append(f"\n🕒 <i>Updated: {time.strftime('%Y-%m-%d %H:%M:%S')}</i>")
    rendered = "\n".join(lines)
    return rendered[:1020]


def build_control_keyboard(
    states: list[InstanceState],
    *,
    is_paused: bool = False,
    confirm_reboot: bool = False,
) -> dict[str, Any]:
    """Build Telegram InlineKeyboardMarkup JSON dict."""
    if confirm_reboot:
        return {
            "inline_keyboard": [
                [
                    {"text": "✅ Confirm Reboot", "callback_data": "rw:reboot_confirm"},
                    {"text": "❌ Cancel", "callback_data": "rw:reboot_cancel"},
                ]
            ]
        }

    pause_label = "▶️ Resume" if is_paused else "⏸️ Pause"
    rows: list[list[dict[str, str]]] = [
        [
            {"text": "🔄 Reconnect", "callback_data": "rw:reconnect_all"},
            {"text": "📸 Refresh Shot", "callback_data": "rw:snapshot"},
        ],
        [
            {"text": pause_label, "callback_data": "rw:toggle_pause"},
            {"text": "🔁 Reboot", "callback_data": "rw:reboot_ask"},
        ],
    ]

    if len(states) > 1:
        inst_row: list[dict[str, str]] = []
        for idx, st in enumerate(states):
            inst_row.append(
                {"text": f"🔄 {st.label}", "callback_data": f"rw:reconnect:{idx}"}
            )
            if len(inst_row) == 2:
                rows.append(inst_row)
                inst_row = []
        if inst_row:
            rows.append(inst_row)

    return {"inline_keyboard": rows}


class TelegramNotifier:
    """Thin async client over Telegram Bot HTTP API using aiohttp."""

    def __init__(
        self,
        config: AppConfig,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> None:
        self.config = config
        self._external_session = session
        self._owned_session: Optional[aiohttp.ClientSession] = None

    @property
    def token(self) -> str:
        return self.config.telegram.bot_token.strip()

    @property
    def chat_id(self) -> int:
        return int(self.config.telegram.chat_id)

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._external_session is not None and not self._external_session.closed:
            return self._external_session
        if self._owned_session is None or self._owned_session.closed:
            self._owned_session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=45)
            )
        return self._owned_session

    async def close(self) -> None:
        if self._owned_session is not None and not self._owned_session.closed:
            await self._owned_session.close()
            self._owned_session = None

    async def api_call(
        self,
        method: str,
        payload: Optional[dict[str, Any]] = None,
        *,
        timeout: float = 30.0,
    ) -> Optional[dict[str, Any]]:
        """Invoke a Telegram Bot API JSON method."""
        if not self.token:
            return None
        url = _API_BASE.format(token=self.token, method=method)
        session = await self._get_session()
        try:
            async with session.post(
                url,
                json=payload or {},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                data = await resp.json(content_type=None)
                if not isinstance(data, dict) or not data.get("ok"):
                    desc = data.get("description") if isinstance(data, dict) else resp.status
                    if isinstance(desc, str) and "message is not modified" in desc.lower():
                        return data
                    logger.warning("Telegram API %s failed: %s", method, desc)
                    return None
                return data
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Telegram API %s error: %s", method, exc)
            return None

    async def get_me(self) -> Optional[dict[str, Any]]:
        data = await self.api_call("getMe", timeout=15.0)
        return data.get("result") if data else None

    async def send_message(
        self,
        text: str,
        *,
        chat_id: Optional[int] = None,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> Optional[int]:
        target = chat_id or self.chat_id
        if not target or not self.token:
            return None
        payload: dict[str, Any] = {
            "chat_id": target,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        data = await self.api_call("sendMessage", payload)
        if data and isinstance(data.get("result"), dict):
            return int(data["result"]["message_id"])
        return None

    async def edit_message(
        self,
        message_id: int,
        text: str,
        *,
        chat_id: Optional[int] = None,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> bool:
        target = chat_id or self.chat_id
        if not target or not self.token:
            return False
        payload: dict[str, Any] = {
            "chat_id": target,
            "message_id": int(message_id),
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        data = await self.api_call("editMessageText", payload)
        return data is not None

    async def edit_caption(
        self,
        message_id: int,
        caption: str,
        *,
        chat_id: Optional[int] = None,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Edit caption + inline keyboard on an existing photo panel message."""
        target = chat_id or self.chat_id
        if not target or not self.token:
            return False
        payload: dict[str, Any] = {
            "chat_id": target,
            "message_id": int(message_id),
            "caption": caption[:1024],
            "parse_mode": "HTML",
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        data = await self.api_call("editMessageCaption", payload)
        return data is not None

    async def send_photo_panel(
        self,
        photo_path: str,
        caption: str = "",
        *,
        chat_id: Optional[int] = None,
        reply_markup: Optional[dict[str, Any]] = None,
        cleanup_file: bool = True,
    ) -> Optional[int]:
        """Send a new photo message with caption + inline keyboard and return message_id."""
        target = chat_id or self.chat_id
        if not target or not self.token:
            if cleanup_file:
                _safe_delete(photo_path)
            return None

        url = _API_BASE.format(token=self.token, method="sendPhoto")
        session = await self._get_session()
        try:
            with open(photo_path, "rb") as fh:
                photo_bytes = fh.read()

            form = aiohttp.FormData()
            form.add_field("chat_id", str(target))
            if caption:
                form.add_field("caption", caption[:1024])
                form.add_field("parse_mode", "HTML")
            if reply_markup is not None:
                form.add_field("reply_markup", json.dumps(reply_markup))
            form.add_field(
                "photo",
                photo_bytes,
                filename="snapshot.png",
                content_type="image/png",
            )

            async with session.post(
                url, data=form, timeout=aiohttp.ClientTimeout(total=45.0)
            ) as resp:
                data = await resp.json(content_type=None)
                if isinstance(data, dict) and data.get("ok") and isinstance(data.get("result"), dict):
                    return int(data["result"]["message_id"])
                logger.warning("Telegram sendPhoto failed: %s", data)
                return None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Telegram sendPhoto error: %s", exc)
            return None
        finally:
            if cleanup_file:
                _safe_delete(photo_path)

    async def edit_photo_panel(
        self,
        message_id: int,
        photo_path: str,
        caption: str = "",
        *,
        chat_id: Optional[int] = None,
        reply_markup: Optional[dict[str, Any]] = None,
        cleanup_file: bool = True,
    ) -> bool:
        """Update BOTH the screenshot photo AND caption/keyboard on the single panel message."""
        target = chat_id or self.chat_id
        if not target or not self.token:
            if cleanup_file:
                _safe_delete(photo_path)
            return False

        url = _API_BASE.format(token=self.token, method="editMessageMedia")
        session = await self._get_session()
        try:
            with open(photo_path, "rb") as fh:
                photo_bytes = fh.read()

            media_obj: dict[str, Any] = {
                "type": "photo",
                "media": "attach://snapshot",
                "caption": caption[:1024],
                "parse_mode": "HTML",
            }

            form = aiohttp.FormData()
            form.add_field("chat_id", str(target))
            form.add_field("message_id", str(int(message_id)))
            form.add_field("media", json.dumps(media_obj))
            if reply_markup is not None:
                form.add_field("reply_markup", json.dumps(reply_markup))
            form.add_field(
                "snapshot",
                photo_bytes,
                filename="snapshot.png",
                content_type="image/png",
            )

            async with session.post(
                url, data=form, timeout=aiohttp.ClientTimeout(total=45.0)
            ) as resp:
                data = await resp.json(content_type=None)
                if isinstance(data, dict) and data.get("ok"):
                    return True
                desc = data.get("description") if isinstance(data, dict) else resp.status
                if isinstance(desc, str) and "message is not modified" in desc.lower():
                    return True
                logger.warning("Telegram editMessageMedia failed: %s", desc)
                return False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Telegram editMessageMedia error: %s", exc)
            return False
        finally:
            if cleanup_file:
                _safe_delete(photo_path)

    async def answer_callback(
        self,
        callback_query_id: str,
        text: str = "",
        *,
        show_alert: bool = False,
    ) -> None:
        await self.api_call(
            "answerCallbackQuery",
            {
                "callback_query_id": callback_query_id,
                "text": text[:200],
                "show_alert": show_alert,
            },
            timeout=10.0,
        )

    async def send_alert(
        self,
        level: str,
        title: str,
        message: str,
    ) -> None:
        emoji = ALERT_EMOJI.get(level.lower(), "ℹ️")
        text = (
            f"{emoji} <b>[{_esc(self.config.device_name)}] {_esc(title)}</b>\n"
            f"{_esc(message)}"
        )
        await self.send_message(text)


class RoWatchTelegramBot:
    """Long-polling Telegram bot maintaining ONE live screenshot + control panel message."""

    def __init__(
        self,
        config: AppConfig,
        android: AndroidController,
        watchdog: WatchdogManager,
        state_store: StateStore,
        notifier: TelegramNotifier,
    ) -> None:
        self.config = config
        self.android = android
        self.watchdog = watchdog
        self.state_store = state_store
        self.notifier = notifier

        self._stop_event = asyncio.Event()
        self._refresh_event = asyncio.Event()
        self._panel_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task[Any]] = []
        self._update_offset: int = 0
        self._last_refresh_ts: float = 0.0
        self._last_event: str = ""

    def _is_authorized(self, user_id: Optional[int], chat_id: Optional[int]) -> bool:
        auth_ids = self.config.telegram.authorized_user_ids
        if auth_ids:
            return user_id is not None and int(user_id) in auth_ids
        if self.config.telegram.chat_id:
            return chat_id is not None and int(chat_id) == int(self.config.telegram.chat_id)
        return True

    def record_event(self, text: str) -> None:
        """Record latest watchdog/action event to display inside the single panel caption."""
        self._last_event = text
        self._refresh_event.set()

    def request_panel_refresh(self) -> None:
        """Signal the panel refresh loop to update soon (debounced)."""
        self._refresh_event.set()

    async def ensure_panel_message(
        self,
        *,
        force_new: bool = False,
        with_screenshot: bool = True,
    ) -> Optional[int]:
        """Update the SINGLE live screenshot + control panel message in-place (or create it once)."""
        if not self.notifier.enabled:
            return None

        async with self._panel_lock:
            if with_screenshot:
                shot, metrics = await asyncio.gather(
                    self.android.capture_screenshot(self.config.screenshot_dir),
                    self.android.get_system_metrics(),
                )
            else:
                shot = None
                metrics = await self.android.get_system_metrics()

            states = self.watchdog.get_states()
            paused = self.watchdog.is_all_paused()
            caption = format_panel_html(
                self.config.device_name,
                metrics,
                states,
                is_paused=paused,
                last_event=self._last_event,
            )
            kb = build_control_keyboard(states, is_paused=paused)

            saved = None if force_new else await self.state_store.get_panel_message(self.config.device_name)
            same_chat = bool(saved and int(saved["channel_id"]) == self.notifier.chat_id)

            # Case 1: Existing photo panel — edit in-place (media+caption or caption-only)
            if same_chat and saved and saved.get("is_photo"):
                msg_id = int(saved["message_id"])
                if shot and os.path.isfile(shot):
                    ok = await self.notifier.edit_photo_panel(
                        msg_id, shot, caption, reply_markup=kb, cleanup_file=True
                    )
                    if ok:
                        return msg_id
                else:
                    ok = await self.notifier.edit_caption(msg_id, caption, reply_markup=kb)
                    if ok:
                        return msg_id

            # Case 2: Existing text panel and no screenshot available — edit text in-place
            if same_chat and saved and not saved.get("is_photo") and not (shot and os.path.isfile(shot)):
                msg_id = int(saved["message_id"])
                ok = await self.notifier.edit_message(msg_id, caption, reply_markup=kb)
                if ok:
                    return msg_id

            # Case 3: Create a new photo panel (or text fallback if screencap unavailable)
            if shot and os.path.isfile(shot):
                new_id = await self.notifier.send_photo_panel(
                    shot, caption, reply_markup=kb, cleanup_file=True
                )
                if new_id is not None:
                    await self.state_store.save_panel_message(
                        self.config.device_name,
                        self.notifier.chat_id,
                        new_id,
                        is_photo=True,
                    )
                    return new_id

            fallback_id = await self.notifier.send_message(caption, reply_markup=kb)
            if fallback_id is not None:
                await self.state_store.save_panel_message(
                    self.config.device_name,
                    self.notifier.chat_id,
                    fallback_id,
                    is_photo=False,
                )
            return fallback_id

    async def _handle_command(self, message: dict[str, Any]) -> None:
        text = str(message.get("text") or "").strip()
        if not text.startswith("/"):
            return

        chat_id = (message.get("chat") or {}).get("id")
        user_id = (message.get("from") or {}).get("id")
        if not self._is_authorized(user_id, chat_id):
            await self.notifier.send_message("⛔ Not authorized.", chat_id=chat_id)
            return

        cmd = text.split()[0].split("@")[0].lower()

        if cmd in ("/start", "/panel"):
            await self.ensure_panel_message(force_new=True, with_screenshot=True)
        elif cmd in ("/status", "/snapshot"):
            await self.ensure_panel_message(force_new=False, with_screenshot=True)
        elif cmd == "/reconnect":
            self._last_event = "Reconnecting Roblox..."
            await self.ensure_panel_message(with_screenshot=False)
            results = await self.watchdog.reconnect_all(reason="telegram_command")
            summary = ", ".join(
                f"{pkg}: {'OK' if ok else 'FAIL'}" for pkg, ok, _ in results
            )
            self._last_event = f"Reconnect finished ({summary})"
            await self.ensure_panel_message(with_screenshot=True)
        elif cmd == "/pause":
            self.watchdog.pause_all()
            self.state_store.set_local("paused", True)
            self._last_event = "Watchdog paused"
            await self.ensure_panel_message(with_screenshot=False)
        elif cmd == "/resume":
            self.watchdog.resume_all()
            self.state_store.set_local("paused", False)
            self._last_event = "Watchdog resumed"
            await self.ensure_panel_message(with_screenshot=False)
        elif cmd == "/reboot":
            kb = build_control_keyboard(self.watchdog.get_states(), confirm_reboot=True)
            await self.notifier.send_message(
                f"⚠️ Confirm reboot for <b>{_esc(self.config.device_name)}</b>?",
                chat_id=chat_id,
                reply_markup=kb,
            )

    async def _handle_callback(self, callback: dict[str, Any]) -> None:
        cb_id = str(callback.get("id") or "")
        data = str(callback.get("data") or "")
        user_id = (callback.get("from") or {}).get("id")
        msg = callback.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        msg_id = msg.get("message_id")
        is_photo_msg = bool(msg.get("photo"))

        if not self._is_authorized(user_id, chat_id):
            await self.notifier.answer_callback(cb_id, "⛔ Not authorized.", show_alert=True)
            return

        if data == "rw:reconnect_all":
            await self.notifier.answer_callback(cb_id, "🔄 Reconnecting...")
            self._last_event = "Manual reconnect in progress..."
            await self.ensure_panel_message(with_screenshot=False)
            results = await self.watchdog.reconnect_all(reason="telegram_button")
            summary = ", ".join(
                f"{'✅' if ok else '❌'} {pkg}" for pkg, ok, _ in results
            )
            self._last_event = f"Reconnect done: {summary}"
            await self.ensure_panel_message(with_screenshot=True)

        elif data.startswith("rw:reconnect:"):
            idx_str = data.split(":", 2)[2]
            states = self.watchdog.get_states()
            if idx_str.isdigit() and int(idx_str) < len(states):
                target = states[int(idx_str)]
                await self.notifier.answer_callback(cb_id, f"🔄 Reconnecting {target.label}...")
                self._last_event = f"Reconnecting {target.label}..."
                await self.ensure_panel_message(with_screenshot=False)
                ok, detail = await self.watchdog.reconnect_instance(
                    target.package, reason="telegram_button"
                )
                self._last_event = f"{'✅' if ok else '❌'} {target.label}: {detail}"
                await self.ensure_panel_message(with_screenshot=True)
            else:
                await self.notifier.answer_callback(cb_id, "Instance not found.")

        elif data == "rw:toggle_pause":
            if self.watchdog.is_all_paused():
                self.watchdog.resume_all()
                self.state_store.set_local("paused", False)
                self._last_event = "Watchdog resumed"
                await self.notifier.answer_callback(cb_id, "▶️ Watchdog resumed")
            else:
                self.watchdog.pause_all()
                self.state_store.set_local("paused", True)
                self._last_event = "Watchdog paused"
                await self.notifier.answer_callback(cb_id, "⏸️ Watchdog paused")
            await self.ensure_panel_message(with_screenshot=False)

        elif data == "rw:snapshot":
            await self.notifier.answer_callback(cb_id, "📸 Updating screenshot...")
            self._last_event = "Manual screenshot refresh"
            await self.ensure_panel_message(with_screenshot=True)

        elif data == "rw:reboot_ask":
            await self.notifier.answer_callback(cb_id, "Confirm reboot?")
            if msg_id:
                kb = build_control_keyboard(self.watchdog.get_states(), confirm_reboot=True)
                prompt = f"⚠️ <b>Confirm reboot for {_esc(self.config.device_name)}?</b>"
                if is_photo_msg:
                    await self.notifier.edit_caption(
                        int(msg_id), prompt, chat_id=chat_id, reply_markup=kb
                    )
                else:
                    await self.notifier.edit_message(
                        int(msg_id), prompt, chat_id=chat_id, reply_markup=kb
                    )

        elif data == "rw:reboot_cancel":
            await self.notifier.answer_callback(cb_id, "Reboot cancelled.")
            await self.ensure_panel_message(with_screenshot=False)

        elif data == "rw:reboot_confirm":
            await self.notifier.answer_callback(cb_id, "🔁 Rebooting device...")
            self._last_event = "🔁 Reboot command sent!"
            await self.ensure_panel_message(with_screenshot=False)
            await self.android.reboot_device()

        else:
            await self.notifier.answer_callback(cb_id)

    async def _poll_loop(self) -> None:
        backoff = 3
        while not self._stop_event.is_set():
            try:
                data = await self.notifier.api_call(
                    "getUpdates",
                    {
                        "offset": self._update_offset,
                        "timeout": 25,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    timeout=35.0,
                )
                if data is None:
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30)
                    continue

                backoff = 3
                updates = data.get("result") or []
                for upd in updates:
                    upd_id = upd.get("update_id")
                    if isinstance(upd_id, int):
                        self._update_offset = upd_id + 1
                    if "callback_query" in upd:
                        asyncio.create_task(self._handle_callback(upd["callback_query"]))
                    elif "message" in upd:
                        asyncio.create_task(self._handle_command(upd["message"]))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Telegram poll loop error: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    async def _panel_refresh_loop(self) -> None:
        """Periodically refresh the single live screenshot + control panel message."""
        interval = max(15, int(self.config.telegram.panel_update_interval_sec))
        logger.info("Live screenshot panel refresh loop started (interval=%ss).", interval)
        while not self._stop_event.is_set():
            triggered_by_event = False
            try:
                await asyncio.wait_for(self._refresh_event.wait(), timeout=interval)
                self._refresh_event.clear()
                triggered_by_event = True
                since_last = time.monotonic() - self._last_refresh_ts
                if since_last < 3.0:
                    await asyncio.sleep(3.0 - since_last)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break

            if self._stop_event.is_set():
                break
            try:
                # Periodic timer updates the screenshot too; rapid event triggers update caption fast
                await self.ensure_panel_message(with_screenshot=not triggered_by_event)
                self._last_refresh_ts = time.monotonic()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Panel refresh failed: %s", exc)

    async def start(self) -> None:
        """Verify bot credentials, post/update the single live panel, and launch loops."""
        me = await self.notifier.get_me()
        if me:
            logger.info(
                "Telegram bot connected as @%s (id=%s) for device=%s",
                me.get("username", "unknown"),
                me.get("id"),
                self.config.device_name,
            )
        else:
            logger.warning("Telegram getMe failed; will keep retrying in background.")

        if self.notifier.enabled:
            await self.ensure_panel_message(with_screenshot=True)
            self._last_refresh_ts = time.monotonic()

        self._tasks = [
            asyncio.create_task(self._poll_loop(), name="telegram-poll"),
            asyncio.create_task(self._panel_refresh_loop(), name="telegram-panel"),
        ]

    async def stop(self) -> None:
        self._stop_event.set()
        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
