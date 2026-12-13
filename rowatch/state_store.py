"""Persistent local JSON state storage for RoWatch."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)


class StateStore:
    """Stores lightweight runtime state locally in an atomic JSON file.

    Local persistence uses atomic writes (temporary file in the same directory
    followed by ``os.replace``) so crashes or power loss cannot leave a
    truncated JSON file behind.
    """

    def __init__(self, state_file: str | Path = "rowatch_state.json") -> None:
        self.state_file = Path(state_file)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {}
        self._load_local()

    def _load_local(self) -> None:
        with self._lock:
            if not self.state_file.exists():
                self._data = {}
                return
            try:
                raw = self.state_file.read_text(encoding="utf-8")
                parsed = json.loads(raw) if raw.strip() else {}
                if isinstance(parsed, dict):
                    self._data = parsed
                else:
                    logger.warning(
                        "State file %s did not contain a JSON object; resetting.",
                        self.state_file,
                    )
                    self._data = {}
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Failed to load state file %s: %s", self.state_file, exc)
                self._data = {}

    def _save_local_unlocked(self) -> None:
        parent = self.state_file.parent
        if str(parent) not in ("", "."):
            parent.mkdir(parents=True, exist_ok=True)
        else:
            parent = Path(".")

        tmp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(parent),
                prefix=f".{self.state_file.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                json.dump(self._data, tmp_file, indent=2, sort_keys=True)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, self.state_file)
        except OSError as exc:
            logger.error("Failed to persist local state to %s: %s", self.state_file, exc)
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def get_local(self, key: str, default: Any = None) -> Any:
        """Read a value from the local state store."""
        with self._lock:
            return self._data.get(key, default)

    def set_local(self, key: str, value: Any) -> None:
        """Write a value to the local state store and flush atomically."""
        with self._lock:
            self._data[key] = value
            self._save_local_unlocked()

    def _get_local_panel(self, device_name: str) -> Optional[dict[str, Any]]:
        with self._lock:
            panels = self._data.get("panels")
            if not isinstance(panels, dict):
                return None
            entry = panels.get(device_name)
            if not isinstance(entry, dict):
                return None
            channel_id = entry.get("channel_id")
            message_id = entry.get("message_id")
            if channel_id is None or message_id is None:
                return None
            try:
                return {
                    "channel_id": int(channel_id),
                    "message_id": int(message_id),
                    "is_photo": bool(entry.get("is_photo", False)),
                }
            except (TypeError, ValueError):
                return None

    def _set_local_panel(
        self,
        device_name: str,
        channel_id: int,
        message_id: int,
        *,
        is_photo: bool = False,
    ) -> None:
        with self._lock:
            panels = self._data.get("panels")
            if not isinstance(panels, dict):
                panels = {}
                self._data["panels"] = panels
            panels[device_name] = {
                "channel_id": int(channel_id),
                "message_id": int(message_id),
                "is_photo": bool(is_photo),
            }
            self._save_local_unlocked()

    async def get_panel_message(self, device_name: str) -> Optional[dict[str, Any]]:
        """Return ``{"channel_id": int, "message_id": int, "is_photo": bool}`` or ``None``."""
        return self._get_local_panel(device_name)

    async def save_panel_message(
        self,
        device_name: str,
        channel_id: int,
        message_id: int,
        *,
        is_photo: bool = False,
    ) -> None:
        """Persist the panel message location locally."""
        self._set_local_panel(device_name, channel_id, message_id, is_photo=is_photo)
