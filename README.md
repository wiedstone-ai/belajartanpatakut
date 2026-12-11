# Belajar Tanpa Takut (`belajartanpatakut`)

Portal web dan perangkat pendukung **Studio Pembelajaran AI** berbasis Antigravity CLI (`agy`) yang dapat diakses melalui browser laptop maupun HP Android.

## Daftar File
- `vps-portal/app.py` — Kode aplikasi Flask (*Belajar Tanpa Takut*) yang terpasang di VPS.
- `README.md` — Dokumentasi teknis dan panduan pemeliharaan.

---

## Ringkasan Fitur
1. **Akses Mudah dari HP Android & Laptop:**
   - Guru dapat membuat TP & Indikator, Perangkat Pembelajaran (RPP/Modul Ajar, LKPD, Materi, Asesmen + ekspor Word), Modul & Slide (Google Slides + PPTX/PDF), serta Studio Kuis Interaktif langsung dari browser HP atau laptop.
2. **Antrean Otomatis & Workspace Terisolasi:**
   - Permintaan diproses berurutan oleh `agy` CLI di VPS agar kuota dan performa server tetap terjaga.

---

## Informasi Deployment VPS
- **Domain:** `https://belajartanpatakut.web.id/` (Nginx + HTTPS Certbot)
- **Catatan Keamanan:** Panel `/admin` web telah dihapus; pengelolaan akun `agy` CLI dan `GEMINI_API_KEY` dilakukan langsung melalui SSH.

### Lokasi File & Service di VPS
- **User non-root pelaksana:** `agyweb` (`/home/agyweb`)
- **Binary Antigravity CLI:** `/home/agyweb/.local/bin/agy`
- **Kode Flask Portal:** `/opt/agy-portal/app.py` (virtualenv di `/opt/agy-portal/venv`)
- **Database & State (runtime):** `/opt/agy-portal/data/` (`iht_results.db`, `state.json`)
- **Workspace hasil karya:** `/home/agyweb/workspaces/<nama-kelompok>/`
- **Service systemd:** `/etc/systemd/system/agy-portal.service` (`agy-portal.service`)
- **Konfigurasi Nginx:** `/etc/nginx/sites-available/agy-portal`

---

## Pemeliharaan VPS (via SSH)
```bash
# Cek status service
systemctl status agy-portal nginx

# Lihat log error/aktivitas Flask
journalctl -u agy-portal -n 50 --no-pager

# Restart portal setelah memperbarui /opt/agy-portal/app.py
systemctl restart agy-portal
```

### Mengganti Akun Google / API Key (via SSH)
1. Login ke VPS via SSH, lalu jalankan `su - agyweb -c '~/.local/bin/agy'` untuk login/ganti akun Google (gunakan `/logout` di dalam `agy` jika sudah login sebelumnya).
2. Restart layanan dengan `systemctl restart agy-portal`.
