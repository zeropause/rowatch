# RoWatch — Watchdog Roblox Android & Live Control Panel Telegram (Native Go)

[English](README.md) | **Bahasa Indonesia**

**RoWatch** sekarang ditulis ulang penuh menggunakan **Go (Golang)** — menghasilkan **1 binary native** (`~6.7 MB`, startup `<5 ms`, RAM `~12 MB`, nol dependensi eksternal) untuk Android / Cloud Phone rooted (Termux + Magisk).

Respon tombol & command Telegram jauh lebih cepat, screenshot jauh lebih stabil dengan pipeline 3-tier, dan **tetap 1 pesan Telegram persistent** selamanya (tidak pernah spam pesan baru walau Roblox crash/restart).

---

## Fitur Utama

- **Performa Native Go (Tanpa Python / `.venv`)**:
  - Murni Go stdlib — langsung compile jadi 1 executable statis.
  - Startup instan, super ringan di RAM/CPU, dan concurrency goroutine native.
- **Satu Pesan Live Screenshot + Control Panel Persistent**:
  - Satu pesan foto Telegram otomatis memperbarui **gambar screenshot sekaligus caption status** di tempat (*in-place*) setiap `panel_update_interval_sec` (default `60` detik).
  - Tidak pernah membuat pesan baru saat Roblox restart atau saat error jaringan/429 sementara (otomatis fallback ke `editMessageCaption` pada `message_id` yang sama).
  - Tombol inline: **🔄 Reconnect**, **📸 Refresh Shot**, **⏸️ Pause / ▶️ Resume**, dan **🔁 Reboot** (konfirmasi 2 langkah).
  - Slash command: `/start`, `/panel`, `/status`, `/snapshot`, `/reconnect`, `/pause`, `/resume`, `/reboot`.
- **Pipeline Screenshot 3-Tier Anti-Macet**:
  - Mengecek kondisi layar dan membangunkan layar hanya jika tertidur.
  - Capture lewat `/data/local/tmp` staging -> pipe stdout langsung `screencap -p` -> fallback `shot_dir`, lengkap dengan validasi PNG & pembersihan file temp otomatis.
- **Watchdog Background 2-Layer**:
  - **Layer 1**: Cek proses Android (`pidof` / `ps -A` / `dumpsys`).
  - **Layer 2**: Ekstraksi `.ROBLOSECURITY` via root SQLite + Roblox Presence API (`InGame` + opsional `expected_place_id`).
- **Langsung Start Pakai Config Tersimpan**:
  - Saat restart/reboot otomatis langsung memakai `config.json`, `.env`, dan `rowatch_state.json` yang sudah disimpan tanpa mengulang onboarding.

---

## Panduan Instalasi (Termux + Magisk)

```bash
git clone https://github.com/zeropause/rowatch.git ~/rowatch
cd ~/rowatch
bash scripts/install_termux.sh
```

Jalankan RoWatch:
```bash
bash scripts/run_rowatch.sh
```

Jalankan ulang setup wizard kapan saja:
```bash
./bin/rowatch --setup
```

---

## Pengujian (Unit Tests)

```bash
go test -v ./...
```
