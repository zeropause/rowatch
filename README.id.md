# RoWatch — Watchdog Roblox Android & Live Control Panel Telegram

[English](README.md) | **Bahasa Indonesia**

**RoWatch** adalah watchdog ringan yang berjalan **100% lokal** dengan **satu pesan Telegram live screenshot sekaligus Control Panel** untuk Android / Cloud Phone rooted (Termux + Magisk).

Tanpa spam chat, RoWatch menjaga **1 pesan foto Telegram** yang secara otomatis memperbarui gambar screenshot, telemetri sistem, status & presence Roblox, serta tombol kontrol langsung di tempat (*in-place*) menggunakan API `editMessageMedia` Telegram — hanya butuh `aiohttp` (tanpa library bot berat!).

---

## Fitur Utama

- **Satu Pesan Live Screenshot + Control Panel**:
  - Satu pesan foto Telegram otomatis memperbarui **gambar screenshot sekaligus caption status** setiap `panel_update_interval_sec` (default `60` detik) lewat `editMessageMedia`.
  - Tombol kontrol langsung di bawah screenshot: **🔄 Reconnect**, **📸 Refresh Shot**, **⏸️ Pause / ▶️ Resume**, dan **🔁 Reboot** (dengan konfirmasi 2 langkah).
  - Mendukung slash command: `/start`, `/panel`, `/status`, `/snapshot`, `/reconnect`, `/pause`, `/resume`, `/reboot`.
- **Watchdog Background 2-Layer** (tanpa restart buta tiap beberapa jam):
  - **Layer 1 (Cek Proses)**: Memastikan `com.roblox.client` (atau package clone) masih hidup via `pidof` / `ps -A` / `dumpsys`.
  - **Layer 2 (Roblox Presence API)**: Mengekstrak `.ROBLOSECURITY` dari SQLite WebView via root (atau fallback `user_id`/`cookie` manual) dan mengecek `presence.roblox.com` (`InGame = 2`, `Online/Lobby = 1`, `Offline = 0`) + opsional `expected_place_id`.
- **Mendukung Public Lobby & Private Server**:
  - Bisa pakai **Public Lobby** (`roblox://placeId=<PLACE_ID>`) maupun link **Private Server**.
- **100% Lokal & Sangat Ringan**:
  - Hanya butuh `aiohttp` + `python-dotenv` (tanpa `discord.py`, tanpa Supabase, tanpa database eksternal).
  - State JSON lokal atomik (`rowatch_state.json`), Magisk boot service dengan tunggu boot/jaringan dinamis + `oom_score_adj=-500`, supervisor auto-restart, dan rotasi log.
- **Interactive Onboarding Wizard**:
  - Setup interaktif 5 langkah saat pertama kali jalan atau lewat `python -m rowatch.main --setup`.

---

## Panduan Instalasi (Termux + Magisk)

### 1. Buat Bot Telegram & Ambil Chat ID
1. Chat **[@BotFather](https://t.me/BotFather)** di Telegram → `/newbot` → salin **Bot Token**.
2. Kirim `/start` ke bot baru kamu.
3. Ambil angka **Chat ID** kamu (mis. lewat **[@userinfobot](https://t.me/userinfobot)**, atau ID grup seperti `-100...`).

### 2. Clone & Install di Termux
```bash
git clone https://github.com/zeropause/rowatch.git ~/rowatch
cd ~/rowatch
bash scripts/install_termux.sh
```
Installer akan memasang `python`, `sqlite`, `curl`, membuat `.venv`, menjalankan **Interactive Onboarding Wizard**, dan menawarkan instalasi Magisk boot service (`/data/adb/service.d/99_rowatch.sh`).

### 3. Jalankan RoWatch
```bash
bash scripts/run_rowatch.sh
```
Lihat log secara live:
```bash
tail -f ~/rowatch/logs/supervisor.log
```

### 4. Jalankan Ulang Setup Wizard Kapan Saja
```bash
.venv/bin/python -m rowatch.main --setup
```

---

## Konfigurasi

- **`.env`** (rahasia — di-ignore Git):
  - `TELEGRAM_BOT_TOKEN`: Token dari `@BotFather`.
  - `TELEGRAM_CHAT_ID`: User ID Telegram kamu atau Chat ID grup.
  - `DEVICE_NAME`: Nama perangkat (mis. `R1-VSP`).
- **`config.json`** (lihat [config.example.json](config.example.json)):
  - `private_url`: Public lobby (`roblox://placeId=2753915549`) atau URL Private Server.
  - `instances`: Default 1 instance package original (`com.roblox.client`).
  - `telegram.panel_update_interval_sec`: Interval auto-refresh screenshot + control panel pada 1 pesan (default `60` detik).

---

## Pengujian (Unit Tests)

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt pytest pytest-asyncio
.venv/bin/pytest -v tests/
```
