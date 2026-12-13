# RoWatch — Roblox Android Watchdog & Live Telegram Control Panel

**English** | [Bahasa Indonesia](README.id.md)

**RoWatch** is an ultra-lightweight, 100% local watchdog and **single-message live screenshot + Telegram control panel** built for rooted Android / Cloud Phone environments running Termux + Magisk.

Instead of spamming your chat, RoWatch maintains **one single Telegram photo message** that automatically refreshes its live screenshot, system telemetry, Roblox status/presence, and inline control buttons in-place using Telegram's `editMessageMedia` API — powered only by `aiohttp` (zero heavy bot frameworks!).

---

## Key Features

- **Single Live Screenshot + Control Panel Message**:
  - One persistent Telegram photo message automatically updates **both the screenshot image and status caption** every `panel_update_interval_sec` (default `60s`) via `editMessageMedia`.
  - Inline buttons attached directly to the live screenshot: **🔄 Reconnect**, **📸 Refresh Shot**, **⏸️ Pause / ▶️ Resume**, and **🔁 Reboot** (with 2-step confirmation).
  - Supports slash commands too: `/start`, `/panel`, `/status`, `/snapshot`, `/reconnect`, `/pause`, `/resume`, `/reboot`.
- **2-Layer Background Watchdog** (no blind hourly restarts):
  - **Layer 1 (Process Check)**: Verifies `com.roblox.client` (or cloned packages) is alive via `pidof` / `ps -A` / `dumpsys`.
  - **Layer 2 (Roblox Presence API)**: Extracts `.ROBLOSECURITY` from WebView SQLite via root (or manual `user_id`/`cookie` fallback) and queries `presence.roblox.com` (`InGame = 2`, `Online/Lobby = 1`, `Offline = 0`) + optional `expected_place_id`.
- **Public Lobby & Private Server Support**:
  - Works with **Public Lobby** (`roblox://placeId=<PLACE_ID>`) or **Private Server** share links.
- **100% Local & Ultra-Lightweight**:
  - Only requires `aiohttp` + `python-dotenv` (no `discord.py`, no Supabase, no external DB).
  - Local atomic JSON state (`rowatch_state.json`), Magisk boot service with dynamic boot/network wait + `oom_score_adj=-500`, supervisor auto-restart, and log rotation.
- **Interactive Onboarding Wizard**:
  - Guided 5-step CLI setup on first run or via `python -m rowatch.main --setup`.

---

## Quick Start (Termux + Magisk)

### 1. Create a Telegram Bot & Get Your Chat ID
1. Message **[@BotFather](https://t.me/BotFather)** on Telegram → `/newbot` → copy the **Bot Token**.
2. Send `/start` to your new bot.
3. Get your numeric **Chat ID** (e.g. via **[@userinfobot](https://t.me/userinfobot)**, or a group ID like `-100...`).

### 2. Clone & Install in Termux
```bash
git clone https://github.com/zeropause/rowatch.git ~/rowatch
cd ~/rowatch
bash scripts/install_termux.sh
```
The installer installs `python`, `sqlite`, `curl`, sets up `.venv`, launches the **Interactive Onboarding Wizard**, and optionally installs the Magisk boot service (`/data/adb/service.d/99_rowatch.sh`).

### 3. Run RoWatch
```bash
bash scripts/run_rowatch.sh
```
Or view live logs:
```bash
tail -f ~/rowatch/logs/supervisor.log
```

### 4. Re-run Setup Wizard Anytime
```bash
.venv/bin/python -m rowatch.main --setup
```

---

## Configuration

- **`.env`** (secrets — gitignored):
  - `TELEGRAM_BOT_TOKEN`: Token from `@BotFather`.
  - `TELEGRAM_CHAT_ID`: Your Telegram user ID or group chat ID.
  - `DEVICE_NAME`: Device label (e.g. `R1-VSP`).
- **`config.json`** (see [config.example.json](config.example.json)):
  - `private_url`: Public lobby (`roblox://placeId=2753915549`) or Private Server URL.
  - `instances`: Defaults to 1 original Roblox package (`com.roblox.client`).
  - `telegram.panel_update_interval_sec`: How often the single screenshot + control panel message refreshes (default `60` seconds).

---

## Development & Tests

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt pytest pytest-asyncio
.venv/bin/pytest -v tests/
```
