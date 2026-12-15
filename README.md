# RoWatch — Native Go Roblox Android Watchdog & Live Telegram Panel

**English** | [Bahasa Indonesia](README.id.md)

**RoWatch** is a blazing-fast, zero-dependency **native Go** watchdog and **single-message live screenshot + Telegram control panel** built for rooted Android / Cloud Phone environments running Termux + Magisk.

Compiled to a single static binary (`~6.7 MB`, `<5 ms` startup, `~12 MB` RAM), RoWatch responds instantly to Telegram commands/buttons, captures reliable 3-tier screenshots, and maintains **one single persistent Telegram photo message** that updates in-place via `editMessageMedia`.

---

## Key Features

- **Native Go Speed & Reliability**:
  - Zero runtime dependencies (pure Go stdlib — no Python, no `.venv`, no `pip`).
  - Instant startup, minimal RAM/CPU footprint, true goroutine concurrency.
- **Single Persistent Live Screenshot + Control Panel**:
  - One Telegram photo message updates **both the screenshot and status caption** in-place every `panel_update_interval_sec` (default `60s`).
  - Never spams extra messages on Roblox crashes/restarts or transient network/429 errors (automatically falls back to `editMessageCaption` on the same `message_id`).
  - Inline buttons: **🔄 Reconnect**, **📸 Refresh Shot**, **⏸️ Pause / ▶️ Resume**, and **🔁 Reboot** (with 2-step confirmation).
  - Slash commands: `/start`, `/panel`, `/status`, `/snapshot`, `/reconnect`, `/pause`, `/resume`, `/reboot`.
- **3-Tier Anti-FUSE Screenshot Pipeline**:
  - Checks display wakefulness and wakes screen only if asleep.
  - Captures via `/data/local/tmp` staging -> direct `screencap -p` stdout pipe -> `shot_dir` fallback, with PNG magic validation and automatic temp cleanup.
- **2-Layer Background Watchdog**:
  - **Layer 1**: Android process check (`pidof` / `ps -A` / `dumpsys`).
  - **Layer 2**: Root `.ROBLOSECURITY` SQLite extraction + Roblox Presence API (`InGame` + optional `expected_place_id`).
- **Always Resumes With Saved Config**:
  - Restarts/reboots automatically load saved `config.json`, `.env`, and `rowatch_state.json` without re-running onboarding.

---

## Quick Start (Termux + Magisk)

```bash
git clone https://github.com/zeropause/rowatch.git ~/rowatch
cd ~/rowatch
bash scripts/install_termux.sh
```

Then start RoWatch:
```bash
bash scripts/run_rowatch.sh
```

Re-run setup anytime:
```bash
./bin/rowatch --setup
```

---

## Tests

```bash
go test -v ./...
```
