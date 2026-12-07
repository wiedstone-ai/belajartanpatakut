# Pelatihan Literasi AI — SMA Negeri 1 Juwana (Pati)

Dokumen dan perangkat pendukung **In-House Training (IHT) Literasi Pembelajaran Digital: Penggunaan AI dalam Pembelajaran** di **SMA Negeri 1 Juwana**.

## Daftar File
- `Run down IHT Literasi pemanfaatan AI.pdf` — Jadwal resmi acara IHT (07.00–11.45 WIB).
- `vps-portal/app.py` — Backup kode aplikasi Flask (*Antigravity Studio Guru*) yang terpasang di VPS.
- `README.md` — Catatan teknis lengkap untuk melanjutkan pekerjaan dari rumah.

---

## Ringkasan Konsep Pelatihan
1. **Model Kolaborasi MGMP + Antigravity Studio Guru (Web/HP):**
   - Guru yang membawa laptop (perwakilan MGMP) dapat menjalankan Antigravity langsung.
   - Guru yang hanya membawa **HP Android** mengakses **Antigravity Studio Guru** melalui browser HP di VPS, memilih kelompok MGMP, mengetik *prompt* (atau memilih template), lalu langsung menguji hasilnya melalui tombol **Buka Hasil di HP Sekarang**.
2. **Penyelarasan dengan Rundown IHT:**
   - **08.00 – 09.00 WIB:** Pemanfaatan AI dalam pembelajaran (demo *agentic AI* vs chat biasa, pembagian peran MGMP).
   - **09.00 – 10.00 WIB:** Pembuatan evaluasi pembelajaran menggunakan AI (kisi-kisi HOTS + soal + kuis interaktif HTML single-file).
   - **10.30 – 11.30 WIB:** Unjuk kerja peserta (*Live Try-Out* kuis antar-MGMP lewat HP masing-masing).

---

## Status Setup VPS (Per 7 Desember 2026)
- **IP VPS:** `43.173.38.192` (Debian 12 Bookworm, Python 3.11.2, Nginx, systemd)
- **URL Portal Guru (untuk HP Android):** `http://43.173.38.192/`
- **URL Admin Panel (Login/Ganti Akun Google):** `http://43.173.38.192/admin`
  - **PIN Admin default:** `juwana2026` *(segera ubah lewat `ADMIN_PIN` di `/etc/systemd/system/agy-portal.service`)*

### Lokasi File & Service di VPS
- **User non-root pelaksana:** `agyweb` (`/home/agyweb`)
- **Binary Antigravity CLI:** `/home/agyweb/.local/bin/agy` (versi `1.5.25`)
- **Kode Flask Portal:** `/opt/agy-portal/app.py` (virtualenv di `/opt/agy-portal/venv`)
- **Workspace hasil karya MGMP:** `/home/agyweb/workspaces/<nama-mgmp>/`
- **Service systemd:** `/etc/systemd/system/agy-portal.service` (`agy-portal.service`)
- **Konfigurasi Nginx:** `/etc/nginx/sites-available/agy-portal`

---

## Cara Melanjutkan di Rumah

### 1. Hubungkan Akun Google di VPS (Wajib Sebelum Dipakai Guru)
1. Buka `http://43.173.38.192/admin` dan masukkan PIN admin (`juwana2026`).
2. Klik **Mulai Login / Ganti Akun Google**, lalu klik tombol hijau **Buka Halaman Login Google**.
3. Login dengan akun Google Anda, salin kode otorisasi yang muncul di browser, tempel ke kotak kode di `/admin`, lalu klik **Kirim & Hubungkan Akun**.
4. Jika sewaktu-waktu kuota habis saat pelatihan, ulangi langkah 2–3 dengan akun Google cadangan, atau masukkan `GEMINI_API_KEY` di bagian opsi cadangan pada halaman `/admin`.

### 2. Menguji Portal dari HP
1. Buka `http://43.173.38.192/` di Chrome HP.
2. Pilih MGMP (misal `Matematika`), klik **Template: Kuis Interaktif**, lalu klik **Kirim ke Antigravity**.
3. Tunggu antrean selesai (~20–60 detik), lalu klik **Buka Hasil di HP Sekarang**.

### 3. Perintah Pemeliharaan VPS (via SSH `root@43.173.38.192`)
```bash
# Cek status service
systemctl status agy-portal nginx

# Lihat log error/aktivitas Flask
journalctl -u agy-portal -n 50 --no-pager

# Restart portal setelah edit /opt/agy-portal/app.py
systemctl restart agy-portal
```

### 4. Daftar Pekerjaan Lanjutan (TODO di Rumah)
- [ ] Uji login OAuth Google di `/admin` dan tes generate 1 kuis dari HP.
- [ ] Ubah `ADMIN_PIN` di `/etc/systemd/system/agy-portal.service` dan jalankan `systemctl daemon-reload && systemctl restart agy-portal`.
- [ ] Ganti password SSH `root` VPS demi keamanan (`passwd`).
- [ ] (Opsional) Pasang domain/subdomain + HTTPS (Certbot/Let's Encrypt) agar tidak diblokir browser/WiFi sekolah yang membatasi HTTP IP mentah.
- [ ] Siapkan daftar template prompt tambahan atau PDF contoh materi untuk MGMP.
