# RoWatch — Roblox Android Watchdog & Discord Control Panel

**English** | [Bahasa Indonesia](README.id.md)

**RoWatch** is a lightweight, 100% local watchdog and Discord control panel built for rooted Android / Cloud Phone environments running Termux + Magisk. It monitors Roblox in the background using **2-layer health detection** (local Android process check + Roblox Presence API via `.ROBLOSECURITY` cookie) and automatically reconnects only when the game actually crashes, disconnects, or drops back to the lobby.

---

## Key Improvements Over Legacy Scripts

| Legacy (`roblcfixfix.sh` + `manual_recon.py` + old Magisk script) | RoWatch (Latest) |
| --- | --- |
| Blindly restarts Roblox every few hours even when healthy | **2-layer background watchdog**: restarts only on real crash/disconnect/lobby |
| No game-state verification | Reads `.ROBLOSECURITY` via root SQLite (or manual fallback) & queries **Roblox Presence API** (`InGame` + optional `Place ID`) |
| Split Bash + Python with duplicated config & hardcoded tokens | Unified async Python app with single `config.json` + `.env` (zero hardcoded secrets) |
| Required external Supabase DB for panel tracking | **100% local atomic JSON state** (`rowatch_state.json`) + Discord channel history fallback |
| Broken persistent Discord buttons (`custom_id=lambda`) | Proper persistent views (`timeout=None`) with stable string `custom_id`s |
| Blocking `subprocess.run` freezing Discord heartbeat | Non-blocking `asyncio` root execution with timeouts and launch locks |
| Blind `sleep 60` in Magisk boot service, no OOM protection | Dynamic `sys.boot_completed` + `/sdcard` + network wait, `oom_score_adj=-500`, supervisor auto-restart, and log rotation |
| Manual config editing only | Built-in **Interactive Onboarding Wizard** (`--setup` or auto-run on first start) |

---

## Features

- **2-Layer Background Watchdog**:
  - **Layer 1 (Process Check)**: Verifies the Roblox Android package (`com.roblox.client` by default, or multi-instance clones) is alive via `pidof` / `ps -A` / `dumpsys`.
  - **Layer 2 (Roblox Presence API)**: Safely copies `/data/data/<pkg>/app_webview/Default/Cookies` via root, extracts `.ROBLOSECURITY`, resolves `user_id` & `username`, and checks `presence.roblox.com` (`InGame = 2`, `Online/Lobby = 1`, `Offline = 0`) plus optional `expected_place_id` verification.
  - Built-in `fail_threshold`, post-launch `launch_grace_period_sec`, and exponential backoff cooldown to prevent restart loops.
- **Public Lobby & Private Server Support**:
  - Supports **Public Lobby** (`roblox://placeId=<PLACE_ID>` or `https://www.roblox.com/games/start?placeId=<PLACE_ID>`) as well as **Private Server** share links.
- **Interactive Discord Control Panel**:
  - Live-updating embed showing CPU, RAM, Uptime, Battery Temp, and Roblox instance status/presence.
  - Controls: **Reconnect All**, **Single-Instance Select Dropdown**, **Pause / Resume Watchdog**, **📸 Snapshot Now**, and **🔁 Reboot Device** (with 2-step confirmation).
- **Scheduled & On-Demand Screenshots**:
  - Captures PNG screenshots via `/system/bin/screencap -p`, validates the PNG header, delivers via Discord Webhook or Bot channel, and auto-cleans old screenshots (>24h).
- **100% Local State**: No external database required.

---

## Quick Start (Termux + Magisk)

### 1. Copy Project to Termux
Place the `rowatch` folder in `$HOME/rowatch` on your Android / Cloud Phone.

### 2. Run the Termux Installer
```bash
cd ~/rowatch
bash scripts/install_termux.sh
```
The installer will:
1. Install required Termux packages (`python`, `sqlite`, `curl`).
2. Create a Python virtual environment (`.venv`) and install `requirements.txt`.
3. Launch the **Interactive Onboarding Wizard** to configure Device Name, Discord Bot/Webhook, Public Lobby or Private Server URL, Roblox package (`com.roblox.client` default), and Watchdog/Snapshot options.
4. Optionally install the Magisk auto-boot service to `/data/adb/service.d/99_rowatch.sh`.

*(For non-interactive installation, run `bash scripts/install_termux.sh -y`.)*

### 3. Re-run Onboarding Anytime
If you want to reconfigure `config.json` and `.env` interactively at any time:
```bash
.venv/bin/python -m rowatch.main --setup
```
*(Onboarding also launches automatically if `config.json` is missing when running interactively.)*

### 4. Test Run Manually
```bash
bash scripts/run_rowatch.sh
```
Press `Ctrl+C` to stop, and inspect logs in `logs/`.

### 5. Install Magisk Auto-Boot Manually (Optional)
If you skipped step 4 during installation:
```bash
su -c "mkdir -p /data/adb/service.d && cp ~/rowatch/scripts/service.sh /data/adb/service.d/99_rowatch.sh && chmod 755 /data/adb/service.d/99_rowatch.sh"
```

---

## Configuration Overview

- **`.env`** (secrets — gitignored):
  - `DISCORD_BOT_TOKEN`: Discord Bot token (leave empty for headless webhook-only mode).
  - `DISCORD_CHANNEL_ID`: Channel ID where the Control Panel embed is posted.
  - `DISCORD_WEBHOOK_URL`: Webhook URL for crash/recovery alerts and screenshot snapshots.
  - `DEVICE_NAME`: Device identifier shown on Discord (e.g., `R1-VSP`).
- **`config.json`** (runtime settings — see [config.example.json](config.example.json)):
  - `private_url`: Deep link for **Public Lobby** (`roblox://placeId=2753915549`) or **Private Server** URL.
  - `instances`: Defaults to a single original Roblox package (`com.roblox.client`), with optional `user_id`, `cookie`, and `expected_place_id`.
  - `watchdog`: Intervals, `fail_threshold`, `launch_grace_period_sec`, `use_presence_api`, `extract_cookies_from_root`, and `hourly_snapshot_enabled`.

---

## Troubleshooting

- **Cookie extraction returns `None` (Chromium encryption active)**:
  On newer Android WebView builds, `.ROBLOSECURITY` may be stored in `encrypted_value`. Set a manual `user_id` (and optional `cookie`) for that instance in `config.json` as a fallback.
- **Bot buttons say "Not authorized"**:
  Add your Discord User ID to `discord.authorized_user_ids` in `config.json` (or leave the list empty to allow everyone in the channel).
- **Boot service didn't start**:
  Check `/data/local/tmp/rowatch_boot.debug` and `~/rowatch/logs/supervisor.log`.

---

## Development & Tests

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt pytest pytest-asyncio
.venv/bin/pytest -v tests/
```
