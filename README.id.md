# RoWatch — Watchdog Roblox Android & Control Panel Discord

[English](README.md) | **Bahasa Indonesia**

**RoWatch** adalah watchdog ringan yang berjalan **100% lokal** dengan Control Panel & Notifier Discord untuk perangkat Android / Cloud Phone rooted (Termux + Magisk). RoWatch memantau Roblox di background menggunakan **deteksi kesehatan 2-layer** (cek proses lokal Android + Roblox Presence API via cookie `.ROBLOSECURITY`) dan hanya melakukan reconnect saat game benar-benar crash, disconnect, atau keluar ke lobby.

---

## Peningkatan Utama dari Script Lama

| Script Lama (`roblcfixfix.sh` + `manual_recon.py` + Magisk lama) | RoWatch (Terbaru) |
| --- | --- |
| Restart Roblox secara buta setiap beberapa jam walau masih sehat | **Watchdog background 2-layer**: hanya reconnect saat crash/disconnect/keluar ke lobby |
| Tidak mengecek apakah akun masih di dalam game | Membaca `.ROBLOSECURITY` via root SQLite (atau fallback manual) & mengecek **Roblox Presence API** (`InGame` + opsional `Place ID`) |
| Terpisah Bash + Python dengan config duplikat & token di-hardcode | Satu aplikasi Python async terpadu dengan `config.json` + `.env` (tanpa hardcoded secret) |
| Butuh Supabase eksternal untuk simpan ID panel | **100% lokal via JSON atomik** (`rowatch_state.json`) + fallback scan history channel Discord |
| Bug tombol Discord persistent (`custom_id=lambda`) | Persistent View (`timeout=None`) dengan `custom_id` string stabil |
| `subprocess.run` sinkron yang memblokir heartbeat Discord | Eksekusi root `asyncio` non-blocking dengan timeout & launch lock |
| `sleep 60` kaku di Magisk boot service, tanpa proteksi OOM | Polling dinamis `sys.boot_completed` + `/sdcard` + jaringan, `oom_score_adj=-500`, supervisor auto-restart, dan rotasi log |
| Edit config manual | Dilengkapi **Interactive Onboarding Wizard** (`--setup` atau otomatis saat pertama kali jalan) |

---

## Fitur Utama

- **Watchdog Background 2-Layer**:
  - **Layer 1 (Cek Proses Android)**: Memeriksa apakah package Roblox (`com.roblox.client` secara default, atau clone multi-instance) masih hidup via `pidof` / `ps -A` / `dumpsys`.
  - **Layer 2 (Roblox Presence API)**: Menyalin `/data/data/<pkg>/app_webview/Default/Cookies` via root, mengekstrak `.ROBLOSECURITY`, mendeteksi `user_id` & `username` otomatis, lalu mengecek status `presence.roblox.com` (`InGame = 2`, `Online/Lobby = 1`, `Offline = 0`) serta verifikasi opsional `expected_place_id`.
  - Dilengkapi `fail_threshold`, `launch_grace_period_sec` setelah launch, dan exponential backoff cooldown untuk mencegah crash-loop.
- **Mendukung Public Lobby & Private Server**:
  - Bisa langsung masuk **Public Lobby** (`roblox://placeId=<PLACE_ID>` atau `https://www.roblox.com/games/start?placeId=<PLACE_ID>`) maupun link **Private Server**.
- **Control Panel Discord Interaktif**:
  - Embed yang diperbarui otomatis menampilkan CPU, RAM, Uptime, suhu baterai, serta status & presence Roblox.
  - Tombol kontrol: **Reconnect All**, **Dropdown Reconnect per-instance**, **Pause / Resume Watchdog**, **📸 Snapshot**, dan **🔁 Reboot Device** (dengan konfirmasi 2 langkah).
- **Screenshot Otomatis & Manual**:
  - Mengambil screenshot PNG via `/system/bin/screencap -p`, validasi header PNG, kirim ke Discord Webhook atau channel Bot, dan otomatis hapus screenshot lama (>24 jam).
- **100% Lokal**: Tidak memerlukan Supabase atau database eksternal.

---

## Panduan Instalasi (Termux + Magisk)

### 1. Salin Proyek ke Termux
Pindahkan folder `rowatch` ke `$HOME/rowatch` di Android / Cloud Phone.

### 2. Jalankan Installer Termux
```bash
cd ~/rowatch
bash scripts/install_termux.sh
```
Installer akan otomatis:
1. Memasang paket Termux (`python`, `sqlite`, `curl`).
2. Membuat virtual environment `.venv` dan menginstal dependensi dari `requirements.txt`.
3. Menjalankan **Interactive Onboarding Wizard** untuk mengatur Device Name, Discord Bot/Webhook, mode Public Lobby atau Private Server, package Roblox (default `com.roblox.client`), serta pengaturan Watchdog & Snapshot.
4. Menawarkan pemasangan otomatis script boot Magisk ke `/data/adb/service.d/99_rowatch.sh`.

*(Untuk instalasi tanpa prompt interaktif, jalankan `bash scripts/install_termux.sh -y`.)*

### 3. Menjalankan Ulang Onboarding Wizard Kapan Saja
Jika ingin mengatur ulang `config.json` dan `.env` secara interaktif:
```bash
.venv/bin/python -m rowatch.main --setup
```
*(Onboarding juga otomatis muncul jika `config.json` belum ada saat script dijalankan secara interaktif.)*

### 4. Uji Jalan Manual
```bash
bash scripts/run_rowatch.sh
```
Tekan `Ctrl+C` untuk berhenti, lalu cek log di folder `logs/`.

### 5. Pasang Auto-Boot Magisk Secara Manual (Opsional)
Jika dilewati saat instalasi:
```bash
su -c "mkdir -p /data/adb/service.d && cp ~/rowatch/scripts/service.sh /data/adb/service.d/99_rowatch.sh && chmod 755 /data/adb/service.d/99_rowatch.sh"
```

---

## Ringkasan Konfigurasi

- **`.env`** (rahasia — di-ignore Git):
  - `DISCORD_BOT_TOKEN`: Token Bot Discord (kosongkan jika hanya ingin mode headless webhook).
  - `DISCORD_CHANNEL_ID`: ID channel tempat Control Panel tampil.
  - `DISCORD_WEBHOOK_URL`: URL Webhook Discord untuk notifikasi alert & snapshot screenshot.
  - `DEVICE_NAME`: Nama perangkat di Discord (mis. `R1-VSP`).
- **`config.json`** (pengaturan runtime — lihat [config.example.json](config.example.json)):
  - `private_url`: Deep link untuk **Public Lobby** (`roblox://placeId=2753915549`) atau URL **Private Server**.
  - `instances`: Default 1 instance package original (`com.roblox.client`), dengan field opsional `user_id`, `cookie`, dan `expected_place_id`.
  - `watchdog`: Interval pengecekan, `fail_threshold`, `launch_grace_period_sec`, `use_presence_api`, `extract_cookies_from_root`, dan `hourly_snapshot_enabled`.

---

## Troubleshooting

- **Cookie tidak terbaca (enkripsi Chromium aktif)**:
  Pada beberapa versi Android WebView baru, `.ROBLOSECURITY` tersimpan dalam `encrypted_value`. Isi manual `user_id` (dan opsional `cookie`) pada instance terkait di `config.json` sebagai fallback.
- **Tombol Discord menampilkan "Not authorized"**:
  Tambahkan User ID Discord kamu ke `discord.authorized_user_ids` di `config.json` (atau kosongkan list agar semua anggota channel bisa menekan tombol).
- **Boot service tidak berjalan**:
  Cek `/data/local/tmp/rowatch_boot.debug` dan `~/rowatch/logs/supervisor.log`.

---

## Pengujian (Unit Tests)

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt pytest pytest-asyncio
.venv/bin/pytest -v tests/
```
