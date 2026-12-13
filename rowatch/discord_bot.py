"""Discord bot, interactive control panel, and webhook/channel notifier for RoWatch."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import aiohttp
import discord

from rowatch.android import AndroidController, SystemMetrics
from rowatch.config import AppConfig
from rowatch.roblox_presence import PresenceType
from rowatch.state_store import StateStore
from rowatch.watchdog import InstanceState, InstanceStatus, WatchdogManager

logger = logging.getLogger(__name__)

# Embed colors
COLOR_GREEN = 0x2ECC71
COLOR_YELLOW = 0xF1C40F
COLOR_RED = 0xE74C3C
COLOR_BLURPLE = 0x5865F2

ALERT_STYLES: dict[str, tuple[int, str]] = {
    "CRITICAL": (COLOR_RED, "🚨"),
    "ERROR": (COLOR_RED, "❌"),
    "WARNING": (COLOR_YELLOW, "⚠️"),
    "WARN": (COLOR_YELLOW, "⚠️"),
    "SUCCESS": (COLOR_GREEN, "✅"),
    "INFO": (COLOR_BLURPLE, "ℹ️"),
}

STATUS_EMOJI: dict[InstanceStatus, str] = {
    InstanceStatus.HEALTHY: "🟢",
    InstanceStatus.DEGRADED: "🟡",
    InstanceStatus.RECONNECTING: "🔄",
    InstanceStatus.COOLDOWN: "⏳",
    InstanceStatus.STARTING: "🚀",
    InstanceStatus.PAUSED: "⏸️",
    InstanceStatus.DOWN: "🔴",
}

PRESENCE_LABEL: dict[PresenceType, str] = {
    PresenceType.IN_GAME: "InGame",
    PresenceType.ONLINE: "Lobby",
    PresenceType.OFFLINE: "Offline",
    PresenceType.IN_STUDIO: "InStudio",
    PresenceType.UNKNOWN: "Unknown",
}


async def _call_maybe_async(
    func: Callable[..., Any],
    *args: Any,
    offload_sync: bool = False,
    **kwargs: Any,
) -> Any:
    """Invoke a callable that may be either async or blocking synchronous."""
    if inspect.iscoroutinefunction(func):
        return await func(*args, **kwargs)
    if offload_sync:
        result = await asyncio.to_thread(func, *args, **kwargs)
    else:
        result = func(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def _safe_delete_file(path: Optional[str]) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.debug("Could not delete temporary file %s: %s", path, exc)


def _get_screenshot_dir(config: AppConfig) -> str:
    return getattr(config, "screenshot_dir", "/sdcard/.rowatch_shots") or "/sdcard/.rowatch_shots"


def _is_hourly_snapshot_enabled(config: AppConfig) -> bool:
    wd_val = getattr(config.watchdog, "hourly_snapshot_enabled", None)
    if wd_val is not None:
        return bool(wd_val)
    dc_val = getattr(config.discord, "hourly_snapshot_enabled", None)
    if dc_val is not None:
        return bool(dc_val)
    return True


def _get_hourly_snapshot_interval(config: AppConfig) -> int:
    for obj, attr in (
        (config.watchdog, "hourly_snapshot_interval_sec"),
        (config.watchdog, "snapshot_interval_sec"),
        (config.discord, "hourly_snapshot_interval_sec"),
        (config.discord, "snapshot_interval_sec"),
    ):
        val = getattr(obj, attr, None)
        if val is not None and int(val) > 0:
            return int(val)
    return 3600


def _format_presence(raw_presence: Any) -> str:
    if isinstance(raw_presence, PresenceType):
        return PRESENCE_LABEL.get(raw_presence, raw_presence.name)
    if isinstance(raw_presence, str):
        upper = raw_presence.upper()
        for ptype, label in PRESENCE_LABEL.items():
            if upper == ptype.name or upper == label.upper():
                return label
        return raw_presence
    return "Unknown"


def _format_status(raw_status: Any) -> tuple[Optional[InstanceStatus], str, str]:
    if isinstance(raw_status, InstanceStatus):
        return raw_status, STATUS_EMOJI.get(raw_status, "⚪"), raw_status.name
    if isinstance(raw_status, str):
        try:
            enum_val = InstanceStatus[raw_status.upper()]
            return enum_val, STATUS_EMOJI.get(enum_val, "⚪"), enum_val.name
        except KeyError:
            return None, "⚪", raw_status.upper()
    return None, "⚪", "UNKNOWN"


def _format_telemetry(metrics: Optional[SystemMetrics]) -> str:
    if metrics is None:
        return "Telemetry unavailable"
    parts = [
        f"**CPU:** `{metrics.cpu_percent:.1f}%`",
        f"**RAM:** `{metrics.mem_used_gb:.2f} / {metrics.mem_total_gb:.2f} GB`",
        f"**Uptime:** `{metrics.uptime_hours:.1f}h`",
    ]
    if getattr(metrics, "battery_temp_c", None) is not None:
        parts.append(f"**Temp:** `{metrics.battery_temp_c:.1f}°C`")
    return " | ".join(parts)


def _format_instance_line(state: InstanceState) -> str:
    _, emoji, status_name = _format_status(getattr(state, "status", InstanceStatus.STARTING))
    cfg = getattr(state, "config", None)
    label = (
        getattr(state, "label", None)
        or (getattr(cfg, "label", None) if cfg is not None else None)
        or getattr(state, "package", None)
        or (getattr(cfg, "package", None) if cfg is not None else None)
        or "unknown"
    )
    username = getattr(state, "username", None) or (
        getattr(cfg, "username", None) if cfg is not None else None
    )
    user_part = f" (`{username}`)" if username else ""

    pid = getattr(state, "pid", None)
    if pid:
        pid_str = f"`{pid}` ✅"
    elif getattr(state, "process_alive", False):
        pid_str = "✅"
    else:
        pid_str = "❌"

    presence_raw = getattr(state, "presence", None)
    if presence_raw is None:
        presence_raw = getattr(state, "presence_type", PresenceType.UNKNOWN)
    presence_str = _format_presence(presence_raw)

    restarts = getattr(state, "restart_count", getattr(state, "restarts", 0))
    return (
        f"{emoji} **{label}**{user_part} — "
        f"PID: {pid_str} | Presence: `{presence_str}` | "
        f"Restarts: `{restarts}` | `{status_name}`"
    )


def _choose_panel_color(states: list[InstanceState], paused: bool) -> int:
    statuses: list[Optional[InstanceStatus]] = [
        _format_status(getattr(s, "status", None))[0] for s in states
    ]
    if any(st == InstanceStatus.DOWN for st in statuses):
        return COLOR_RED
    if paused or any(
        st
        in (
            InstanceStatus.PAUSED,
            InstanceStatus.DEGRADED,
            InstanceStatus.RECONNECTING,
            InstanceStatus.COOLDOWN,
            InstanceStatus.STARTING,
        )
        for st in statuses
    ):
        return COLOR_YELLOW
    return COLOR_GREEN


def build_panel_embed(
    device_name: str,
    metrics: Optional[SystemMetrics],
    states: list[InstanceState],
    *,
    paused: bool = False,
    title: Optional[str] = None,
) -> discord.Embed:
    """Build the standardized RoWatch Control Panel (or Snapshot) Discord embed."""
    embed_title = title or f"🎮 RoWatch Control Panel — {device_name}"
    color = _choose_panel_color(states, paused)

    embed = discord.Embed(
        title=embed_title,
        color=color,
        timestamp=datetime.now(timezone.utc),
    )

    if paused:
        embed.description = "⏸️ **Watchdog is currently PAUSED.** Automatic reconnects are suspended."

    embed.add_field(
        name="📊 System Telemetry",
        value=_format_telemetry(metrics),
        inline=False,
    )

    if not states:
        embed.add_field(
            name="📱 Instances",
            value="_No instances configured._",
            inline=False,
        )
    else:
        lines = [_format_instance_line(state) for state in states]
        # Respect Discord's 1024-character limit per embed field.
        chunks: list[str] = []
        current = ""
        for line in lines:
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) > 1000:
                if current:
                    chunks.append(current)
                current = line[:1000]
            else:
                current = candidate
        if current:
            chunks.append(current)

        for idx, chunk in enumerate(chunks):
            field_name = "📱 Instances" if idx == 0 else f"📱 Instances (cont. {idx + 1})"
            embed.add_field(name=field_name, value=chunk, inline=False)

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    embed.set_footer(text=f"ROWATCH_PANEL_{device_name} • Updated {now_str}")
    return embed


class DiscordNotifier:
    """Sends rich Discord alerts and snapshots via Webhook (preferred) or Bot channel."""

    def __init__(
        self,
        config: AppConfig,
        bot: Optional["RoWatchBot"] = None,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> None:
        self.config = config
        self._bot = bot
        self._session = session
        self._owns_session = session is None

    def attach_bot(self, bot: "RoWatchBot") -> None:
        """Attach the running Discord bot for channel fallback when no webhook is configured."""
        self._bot = bot

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=30)
            self._session = aiohttp.ClientSession(timeout=timeout)
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        """Close the internally managed aiohttp session if open."""
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _send_via_webhook(
        self,
        embed: discord.Embed,
        screenshot_path: Optional[str] = None,
    ) -> bool:
        webhook_url = (getattr(self.config.discord, "webhook_url", "") or "").strip()
        if not webhook_url:
            return False

        session = await self._get_session()
        bot_name = getattr(self.config.discord, "bot_name", "RoWatch") or "RoWatch"
        payload: dict[str, Any] = {
            "username": f"{bot_name} ({self.config.device_name})",
            "embeds": [embed.to_dict()],
        }

        try:
            if screenshot_path and Path(screenshot_path).is_file():
                image_bytes = await asyncio.to_thread(Path(screenshot_path).read_bytes)
                form = aiohttp.FormData()
                form.add_field(
                    "payload_json",
                    json.dumps(payload),
                    content_type="application/json",
                )
                form.add_field(
                    "files[0]",
                    image_bytes,
                    filename="snapshot.png",
                    content_type="image/png",
                )
                async with session.post(webhook_url, data=form) as resp:
                    if 200 <= resp.status < 300:
                        return True
                    body = await resp.text()
                    logger.warning(
                        "Discord webhook multipart request failed (%s): %s",
                        resp.status,
                        body[:300],
                    )
                    return False

            async with session.post(webhook_url, json=payload) as resp:
                if 200 <= resp.status < 300:
                    return True
                body = await resp.text()
                logger.warning(
                    "Discord webhook JSON request failed (%s): %s",
                    resp.status,
                    body[:300],
                )
                return False
        except Exception as exc:
            logger.error("Failed to send Discord webhook message: %s", exc)
            return False

    async def _send_embed(
        self,
        embed: discord.Embed,
        screenshot_path: Optional[str] = None,
    ) -> bool:
        has_file = bool(screenshot_path and Path(screenshot_path).is_file())
        if has_file:
            embed.set_image(url="attachment://snapshot.png")

        try:
            webhook_url = (getattr(self.config.discord, "webhook_url", "") or "").strip()
            if webhook_url:
                return await self._send_via_webhook(
                    embed, screenshot_path if has_file else None
                )

            if self._bot is not None:
                return await self._bot.send_channel_message(
                    embed=embed,
                    file_path=screenshot_path if has_file else None,
                )

            logger.warning(
                "No Discord webhook_url configured and no bot attached; dropping notification '%s'.",
                embed.title,
            )
            return False
        finally:
            _safe_delete_file(screenshot_path)

    async def send_alert(
        self,
        level: str,
        title: str,
        message: str,
        screenshot_path: Optional[str] = None,
    ) -> bool:
        """Send a formatted alert embed with optional screenshot attachment."""
        color, emoji = ALERT_STYLES.get(level.upper(), (COLOR_BLURPLE, "ℹ️"))
        embed = discord.Embed(
            title=f"{emoji} [{self.config.device_name}] {title}",
            description=message[:4000],
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text=f"RoWatch • {level.upper()}")
        return await self._send_embed(embed, screenshot_path=screenshot_path)

    async def send_snapshot(
        self,
        title: str,
        metrics: Optional[SystemMetrics],
        states: list[InstanceState],
        screenshot_path: Optional[str] = None,
    ) -> bool:
        """Send a telemetry + instance status snapshot embed with optional screenshot."""
        embed = build_panel_embed(
            device_name=self.config.device_name,
            metrics=metrics,
            states=states,
            title=f"📸 {title} — {self.config.device_name}",
        )
        return await self._send_embed(embed, screenshot_path=screenshot_path)


class RebootConfirmView(discord.ui.View):
    """Ephemeral 2-step confirmation view to prevent accidental device reboots."""

    def __init__(
        self,
        android: AndroidController,
        notifier: Optional[DiscordNotifier],
        authorized_user_ids: list[int],
        device_name: str,
    ) -> None:
        super().__init__(timeout=30.0)
        self.android = android
        self.notifier = notifier
        self.authorized_user_ids = authorized_user_ids
        self.device_name = device_name
        self._resolved = False

        self.confirm_btn = discord.ui.Button(
            label="Confirm Reboot",
            style=discord.ButtonStyle.danger,
            emoji="⚠️",
        )
        self.confirm_btn.callback = self._on_confirm

        self.cancel_btn = discord.ui.Button(
            label="Cancel",
            style=discord.ButtonStyle.secondary,
            emoji="✖️",
        )
        self.cancel_btn.callback = self._on_cancel

        self.add_item(self.confirm_btn)
        self.add_item(self.cancel_btn)

    def _disable_all(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.authorized_user_ids and interaction.user.id not in self.authorized_user_ids:
            await interaction.response.send_message(
                "⛔ You are not authorized to confirm this action.",
                ephemeral=True,
            )
            return False
        return True

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        if self._resolved:
            return
        self._resolved = True
        self._disable_all()
        await interaction.response.edit_message(
            content=f"🔁 Initiating reboot for **{self.device_name}**...",
            view=self,
        )

        logger.warning(
            "Device reboot confirmed by Discord user %s (%s).",
            interaction.user,
            interaction.user.id,
        )
        if self.notifier is not None:
            await self.notifier.send_alert(
                "WARNING",
                "Device Reboot Triggered",
                f"Reboot requested via Discord Control Panel by <@{interaction.user.id}>.",
            )

        try:
            ok = await _call_maybe_async(self.android.reboot_device, offload_sync=True)
            msg = (
                f"✅ Reboot command issued for **{self.device_name}**."
                if ok
                else f"❌ Reboot command failed for **{self.device_name}**."
            )
        except Exception as exc:
            logger.error("Device reboot raised exception: %s", exc)
            msg = f"❌ Reboot failed with error: `{exc}`"

        await interaction.followup.send(msg, ephemeral=True)
        self.stop()

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        if self._resolved:
            return
        self._resolved = True
        self._disable_all()
        await interaction.response.edit_message(
            content="❎ Reboot cancelled.",
            view=self,
        )
        self.stop()

    async def on_timeout(self) -> None:
        self._disable_all()


class ControlPanelView(discord.ui.View):
    """Persistent interactive Discord control panel view with stable custom_ids."""

    def __init__(
        self,
        config: AppConfig,
        watchdog: WatchdogManager,
        android: AndroidController,
        state_store: StateStore,
        notifier: DiscordNotifier,
        bot: "RoWatchBot",
    ) -> None:
        super().__init__(timeout=None)
        self.config = config
        self.watchdog = watchdog
        self.android = android
        self.state_store = state_store
        self.notifier = notifier
        self.bot = bot

        device_name = config.device_name
        paused = self.watchdog.is_all_paused()

        # Row 0: Primary control buttons with stable string custom_ids
        self.reconnect_all_btn = discord.ui.Button(
            label="🔄 Reconnect All",
            style=discord.ButtonStyle.primary,
            custom_id=f"rowatch:{device_name}:reconnect_all",
            row=0,
        )
        self.reconnect_all_btn.callback = self._on_reconnect_all

        self.toggle_pause_btn = discord.ui.Button(
            label="▶️ Resume Watchdog" if paused else "⏸️ Pause Watchdog",
            style=discord.ButtonStyle.secondary,
            custom_id=f"rowatch:{device_name}:toggle_pause",
            row=0,
        )
        self.toggle_pause_btn.callback = self._on_toggle_pause

        self.snapshot_btn = discord.ui.Button(
            label="📸 Snapshot",
            style=discord.ButtonStyle.success,
            custom_id=f"rowatch:{device_name}:snapshot",
            row=0,
        )
        self.snapshot_btn.callback = self._on_snapshot

        self.reboot_btn = discord.ui.Button(
            label="🔁 Reboot Device",
            style=discord.ButtonStyle.danger,
            custom_id=f"rowatch:{device_name}:reboot",
            row=0,
        )
        self.reboot_btn.callback = self._on_reboot

        self.add_item(self.reconnect_all_btn)
        self.add_item(self.toggle_pause_btn)
        self.add_item(self.snapshot_btn)
        self.add_item(self.reboot_btn)

        # Row 1: Single-instance reconnect dropdown
        options: list[discord.SelectOption] = []
        for inst in list(config.instances)[:25]:
            pkg = getattr(inst, "package", "") or ""
            label = getattr(inst, "label", "") or pkg or "Instance"
            if not pkg:
                continue
            options.append(
                discord.SelectOption(
                    label=label[:100],
                    value=pkg[:100],
                    description=pkg[:100],
                )
            )

        if options:
            self.instance_select = discord.ui.Select(
                placeholder="Select an instance to reconnect...",
                min_values=1,
                max_values=1,
                options=options,
                custom_id=f"rowatch:{device_name}:select_instance",
                row=1,
            )
            self.instance_select.callback = self._on_select_instance
            self.add_item(self.instance_select)
        else:
            self.instance_select = None

    def sync_pause_button(self) -> None:
        """Update the Pause/Resume button label to reflect current watchdog state."""
        paused = self.watchdog.is_all_paused()
        self.toggle_pause_btn.label = (
            "▶️ Resume Watchdog" if paused else "⏸️ Pause Watchdog"
        )

    async def _check_authorized(self, interaction: discord.Interaction) -> bool:
        allowed = getattr(self.config.discord, "authorized_user_ids", None) or []
        if allowed and interaction.user.id not in allowed:
            await interaction.response.send_message(
                "⛔ You are not authorized to control this device.",
                ephemeral=True,
            )
            return False
        return True

    async def _on_reconnect_all(self, interaction: discord.Interaction) -> None:
        if not await self._check_authorized(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        logger.info("Reconnect All triggered by Discord user %s.", interaction.user)
        try:
            results = await _call_maybe_async(
                self.watchdog.reconnect_all, reason="discord_panel"
            )
            lines = []
            for pkg, ok, detail in results or []:
                icon = "✅" if ok else "❌"
                lines.append(f"{icon} `{pkg}`: {detail}")
            summary = "\n".join(lines) if lines else "No instances configured."
            await interaction.followup.send(
                f"🔄 **Reconnect All complete:**\n{summary}"[:1950],
                ephemeral=True,
            )
        except Exception as exc:
            logger.exception("Reconnect All failed: %s", exc)
            await interaction.followup.send(
                f"❌ Reconnect All failed: `{exc}`",
                ephemeral=True,
            )
        await self.bot.request_panel_refresh()

    async def _on_toggle_pause(self, interaction: discord.Interaction) -> None:
        if not await self._check_authorized(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        was_paused = self.watchdog.is_all_paused()
        try:
            if was_paused:
                await _call_maybe_async(self.watchdog.resume_all)
                self.state_store.set_local("paused", False)
                msg = "▶️ Watchdog **resumed**."
            else:
                await _call_maybe_async(self.watchdog.pause_all)
                self.state_store.set_local("paused", True)
                msg = "⏸️ Watchdog **paused**. Automatic reconnects are suspended."
            self.sync_pause_button()
            await interaction.followup.send(msg, ephemeral=True)
        except Exception as exc:
            logger.exception("Toggle pause failed: %s", exc)
            await interaction.followup.send(
                f"❌ Failed to toggle pause state: `{exc}`",
                ephemeral=True,
            )
        await self.bot.request_panel_refresh()

    async def _on_snapshot(self, interaction: discord.Interaction) -> None:
        if not await self._check_authorized(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        logger.info("On-demand snapshot requested by Discord user %s.", interaction.user)
        try:
            shot_dir = _get_screenshot_dir(self.config)
            screenshot_path, metrics = await asyncio.gather(
                _call_maybe_async(
                    self.android.capture_screenshot, shot_dir, offload_sync=True
                ),
                _call_maybe_async(
                    self.android.get_system_metrics, offload_sync=True
                ),
            )
            states = self.watchdog.get_states()
            sent = await self.notifier.send_snapshot(
                title="On-Demand Snapshot",
                metrics=metrics,
                states=states,
                screenshot_path=screenshot_path,
            )
            if sent:
                await interaction.followup.send("📸 Snapshot captured and sent!", ephemeral=True)
            else:
                await interaction.followup.send(
                    "⚠️ Snapshot captured, but failed to deliver to Discord.",
                    ephemeral=True,
                )
        except Exception as exc:
            logger.exception("On-demand snapshot failed: %s", exc)
            await interaction.followup.send(
                f"❌ Snapshot failed: `{exc}`",
                ephemeral=True,
            )

    async def _on_reboot(self, interaction: discord.Interaction) -> None:
        if not await self._check_authorized(interaction):
            return
        confirm_view = RebootConfirmView(
            android=self.android,
            notifier=self.notifier,
            authorized_user_ids=list(
                getattr(self.config.discord, "authorized_user_ids", []) or []
            ),
            device_name=self.config.device_name,
        )
        await interaction.response.send_message(
            f"⚠️ Are you sure you want to **reboot `{self.config.device_name}`**?\n"
            "All running Roblox instances will be terminated until the device boots back up.",
            view=confirm_view,
            ephemeral=True,
        )

    async def _on_select_instance(self, interaction: discord.Interaction) -> None:
        if not await self._check_authorized(interaction):
            return
        if self.instance_select is None or not self.instance_select.values:
            await interaction.response.send_message(
                "⚠️ No instance selected.", ephemeral=True
            )
            return
        package = self.instance_select.values[0]
        await interaction.response.defer(ephemeral=True, thinking=True)
        logger.info(
            "Single-instance reconnect for %s triggered by Discord user %s.",
            package,
            interaction.user,
        )
        try:
            ok, detail = await _call_maybe_async(
                self.watchdog.reconnect_instance,
                package,
                reason="discord_panel",
            )
            icon = "✅" if ok else "❌"
            await interaction.followup.send(
                f"{icon} Reconnect `{package}`: {detail}",
                ephemeral=True,
            )
        except Exception as exc:
            logger.exception("Reconnect instance %s failed: %s", package, exc)
            await interaction.followup.send(
                f"❌ Failed to reconnect `{package}`: `{exc}`",
                ephemeral=True,
            )
        await self.bot.request_panel_refresh()


class RoWatchBot(discord.Client):
    """Minimal-intent Discord client hosting the persistent RoWatch control panel."""

    PANEL_DEBOUNCE_SEC = 3.0

    def __init__(
        self,
        config: AppConfig,
        watchdog: WatchdogManager,
        android: AndroidController,
        state_store: StateStore,
        notifier: DiscordNotifier,
    ) -> None:
        super().__init__(intents=discord.Intents.none())
        self.config = config
        self.watchdog = watchdog
        self.android = android
        self.state_store = state_store
        self.notifier = notifier

        self._initialized = False
        self._panel_view: Optional[ControlPanelView] = None
        self._panel_message: Optional[discord.Message] = None
        self._target_channel: Optional[discord.abc.Messageable] = None

        self._refresh_lock = asyncio.Lock()
        self._last_refresh_ts: float = 0.0
        self._debounced_refresh_task: Optional[asyncio.Task[None]] = None
        self._bg_tasks: list[asyncio.Task[None]] = []

    def build_panel_embed(
        self,
        metrics: Optional[SystemMetrics],
        states: list[InstanceState],
    ) -> discord.Embed:
        """Build the Control Panel embed reflecting current telemetry and watchdog state."""
        return build_panel_embed(
            device_name=self.config.device_name,
            metrics=metrics,
            states=states,
            paused=self.watchdog.is_all_paused(),
        )

    async def _resolve_channel(self) -> Optional[discord.abc.Messageable]:
        channel_id = int(getattr(self.config.discord, "channel_id", 0) or 0)
        if channel_id <= 0:
            logger.warning("discord.channel_id is not configured (<= 0).")
            return None

        if self._target_channel is not None and getattr(self._target_channel, "id", None) == channel_id:
            return self._target_channel

        channel = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except Exception as exc:
                logger.error("Failed to fetch Discord channel %s: %s", channel_id, exc)
                return None

        if not isinstance(channel, discord.abc.Messageable):
            logger.error("Discord channel %s is not messageable.", channel_id)
            return None

        self._target_channel = channel
        return channel

    async def send_channel_message(
        self,
        embed: discord.Embed,
        file_path: Optional[str] = None,
    ) -> bool:
        """Send an embed (and optional file) to the configured bot channel."""
        if not self.is_ready():
            logger.warning("Discord bot is not ready; cannot send channel message.")
            return False

        channel = await self._resolve_channel()
        if channel is None:
            return False

        try:
            if file_path and Path(file_path).is_file():
                discord_file = discord.File(file_path, filename="snapshot.png")
                await channel.send(embed=embed, file=discord_file)
            else:
                await channel.send(embed=embed)
            return True
        except Exception as exc:
            logger.error("Failed to send message to Discord channel: %s", exc)
            return False

    async def _ensure_panel_message(self) -> Optional[discord.Message]:
        """Locate the existing control panel message or create a new one."""
        channel = await self._resolve_channel()
        if channel is None:
            return None

        device_name = self.config.device_name
        footer_prefix = f"ROWATCH_PANEL_{device_name}"

        # 1. Try persisted message ID from StateStore
        saved = await self.state_store.get_panel_message(device_name)
        if saved and saved.get("channel_id") == getattr(channel, "id", None):
            try:
                msg = await channel.fetch_message(saved["message_id"])
                logger.info(
                    "Recovered existing control panel message %s from StateStore.",
                    msg.id,
                )
                self._panel_message = msg
                return msg
            except discord.NotFound:
                logger.info("Saved panel message %s no longer exists.", saved["message_id"])
            except Exception as exc:
                logger.warning("Error fetching saved panel message: %s", exc)

        # 2. Scan recent channel history for our panel footer marker
        try:
            async for msg in channel.history(limit=50):
                if self.user is not None and msg.author.id != self.user.id:
                    continue
                if msg.embeds:
                    footer_text = (msg.embeds[0].footer.text or "") if msg.embeds[0].footer else ""
                    if footer_text.startswith(footer_prefix):
                        logger.info(
                            "Found existing control panel message %s in channel history.",
                            msg.id,
                        )
                        self._panel_message = msg
                        await self.state_store.save_panel_message(
                            device_name, getattr(channel, "id", 0), msg.id
                        )
                        return msg
        except Exception as exc:
            logger.warning("Could not scan channel history for panel message: %s", exc)

        # 3. Create a brand-new panel message
        try:
            metrics = await _call_maybe_async(
                self.android.get_system_metrics, offload_sync=True
            )
        except Exception:
            metrics = None

        embed = self.build_panel_embed(metrics, self.watchdog.get_states())
        assert self._panel_view is not None
        self._panel_view.sync_pause_button()

        try:
            msg = await channel.send(embed=embed, view=self._panel_view)
            self._panel_message = msg
            await self.state_store.save_panel_message(
                device_name, getattr(channel, "id", 0), msg.id
            )
            logger.info("Created new control panel message %s.", msg.id)
            return msg
        except Exception as exc:
            logger.error("Failed to create control panel message: %s", exc)
            return None

    async def _update_panel_now(self) -> None:
        async with self._refresh_lock:
            if not self.is_ready() or self.is_closed():
                return

            if self._panel_message is None:
                await self._ensure_panel_message()
                if self._panel_message is None:
                    return

            try:
                metrics = await _call_maybe_async(
                    self.android.get_system_metrics, offload_sync=True
                )
            except Exception as exc:
                logger.debug("Failed to collect system metrics for panel: %s", exc)
                metrics = None

            states = self.watchdog.get_states()
            embed = self.build_panel_embed(metrics, states)

            if self._panel_view is not None:
                self._panel_view.sync_pause_button()

            try:
                await self._panel_message.edit(embed=embed, view=self._panel_view)
                self._last_refresh_ts = time.monotonic()
            except discord.NotFound:
                logger.warning("Control panel message was deleted; recreating...")
                self._panel_message = None
                await self._ensure_panel_message()
            except discord.HTTPException as exc:
                logger.warning("Failed to edit control panel message: %s", exc)

    async def request_panel_refresh(self) -> None:
        """Schedule a debounced control panel refresh to avoid Discord rate limits."""
        if not self.is_ready() or self.is_closed():
            return

        if (
            self._debounced_refresh_task is not None
            and not self._debounced_refresh_task.done()
        ):
            return

        elapsed = time.monotonic() - self._last_refresh_ts
        delay = max(0.0, self.PANEL_DEBOUNCE_SEC - elapsed)

        async def _runner() -> None:
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                await self._update_panel_now()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("Debounced panel refresh failed: %s", exc)

        self._debounced_refresh_task = asyncio.create_task(_runner())

    async def _panel_refresh_loop(self) -> None:
        interval = max(
            10,
            int(getattr(self.config.discord, "panel_update_interval_sec", 60) or 60),
        )
        logger.info("Panel refresh loop started (interval=%ss).", interval)
        while not self.is_closed():
            try:
                await asyncio.sleep(interval)
                await self._update_panel_now()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Error in panel refresh loop: %s", exc)

    async def _hourly_snapshot_loop(self) -> None:
        interval = _get_hourly_snapshot_interval(self.config)
        logger.info("Hourly snapshot loop started (interval=%ss).", interval)
        while not self.is_closed():
            try:
                await asyncio.sleep(interval)
                shot_dir = _get_screenshot_dir(self.config)
                screenshot_path, metrics = await asyncio.gather(
                    _call_maybe_async(
                        self.android.capture_screenshot, shot_dir, offload_sync=True
                    ),
                    _call_maybe_async(
                        self.android.get_system_metrics, offload_sync=True
                    ),
                )
                await self.notifier.send_snapshot(
                    title="Scheduled Snapshot",
                    metrics=metrics,
                    states=self.watchdog.get_states(),
                    screenshot_path=screenshot_path,
                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Error in hourly snapshot loop: %s", exc)

    async def on_ready(self) -> None:
        logger.info("Discord bot logged in as %s (id=%s).", self.user, getattr(self.user, "id", "?"))

        if self._initialized:
            logger.info("Discord reconnected; refreshing control panel.")
            await self.request_panel_refresh()
            return

        self._initialized = True
        self._panel_view = ControlPanelView(
            config=self.config,
            watchdog=self.watchdog,
            android=self.android,
            state_store=self.state_store,
            notifier=self.notifier,
            bot=self,
        )
        self.add_view(self._panel_view)

        await self._ensure_panel_message()
        await self._update_panel_now()

        self._bg_tasks.append(asyncio.create_task(self._panel_refresh_loop()))
        if _is_hourly_snapshot_enabled(self.config):
            self._bg_tasks.append(asyncio.create_task(self._hourly_snapshot_loop()))

    async def close(self) -> None:
        if (
            self._debounced_refresh_task is not None
            and not self._debounced_refresh_task.done()
        ):
            self._debounced_refresh_task.cancel()
        for task in self._bg_tasks:
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()
        await super().close()
