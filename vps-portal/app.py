import csv
import fcntl
import io
import json
import os
import pty
import queue
import re
import select
import shutil
import sqlite3
import struct
import subprocess
import termios
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from bs4 import BeautifulSoup
from docx import Document
from flask import Flask, jsonify, redirect, render_template_string, request, send_file, send_from_directory, session, url_for
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET", "agy-belajartanpatakut-secret-key-2026")
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024

ADMIN_PIN = os.environ.get("ADMIN_PIN", "Pass-sementara09")
AGY_BIN = "/home/agyweb/.local/bin/agy"
HOME_DIR = Path("/home/agyweb")
WORKSPACES_DIR = HOME_DIR / "workspaces"
DATA_DIR = Path("/opt/agy-portal/data")
STATE_FILE = DATA_DIR / "state.json"
KEY_FILE = DATA_DIR / "gemini_key.txt"
DB_FILE = DATA_DIR / "iht_results.db"
SETTINGS_FILE = HOME_DIR / ".gemini" / "antigravity-cli" / "settings.json"

WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_MGMPS = [
    "Matematika",
    "Bahasa Indonesia",
    "Bahasa Inggris",
    "Fisika",
    "Kimia",
    "Biologi",
    "Ekonomi",
    "Geografi",
    "Sejarah",
    "Sosiologi",
    "Informatika",
    "PAI",
    "PPKn",
    "PJOK",
    "Seni Budaya",
]

state_lock = threading.Lock()
jobs = {}
job_queue = queue.Queue()

oauth_lock = threading.Lock()
oauth_session = {
    "active": False,
    "pid": None,
    "fd": None,
    "url": "",
    "status": "idle",
    "log": "",
}


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"conversations": {}, "auth_mode": "oauth", "model": ""}


def save_state(st):
    STATE_FILE.write_text(json.dumps(st, indent=2), encoding="utf-8")


def init_db():
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS test_submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                test_type TEXT NOT NULL,
                unit_kerja TEXT NOT NULL,
                nama_lengkap TEXT NOT NULL,
                nip TEXT NOT NULL,
                mata_pelajaran TEXT NOT NULL,
                score REAL NOT NULL,
                correct_count INTEGER NOT NULL,
                total_questions INTEGER NOT NULL,
                answers_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


init_db()


def save_test_submission(test_type, unit_kerja, nama_lengkap, nip, mata_pelajaran, score, correct_count, total_questions, answers):
    wib_now = (datetime.now(timezone.utc) + timedelta(hours=7)).strftime("%Y-%m-%d %H:%M:%S WIB")
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute(
            """
            INSERT INTO test_submissions
            (test_type, unit_kerja, nama_lengkap, nip, mata_pelajaran, score, correct_count, total_questions, answers_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (test_type, unit_kerja, nama_lengkap, nip, mata_pelajaran, score, correct_count, total_questions, json.dumps(answers), wib_now),
        )
        conn.commit()


def get_test_submissions():
    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM test_submissions ORDER BY id DESC"
        ).fetchall()
        return [dict(r) for r in rows]


PRETEST_QUESTIONS = [
    {
        "q": "Apa perbedaan utama antara AI chat biasa dengan Agentic AI (seperti Antigravity)?",
        "opts": [
            "AI chat biasa hanya memberi jawaban teks, sedangkan Agentic AI dapat langsung membuat/mengubah file dan menjalankan skrip di workspace.",
            "Agentic AI hanya bisa digunakan untuk menerjemahkan bahasa asing.",
            "AI chat biasa tidak memerlukan koneksi internet, sedangkan Agentic AI selalu offline.",
            "Tidak ada perbedaan, keduanya hanya menghasilkan teks di layar chat.",
        ],
        "ans": 0,
        "exp": "Agentic AI tidak hanya menjawab pertanyaan, tetapi mampu mengeksekusi tugas nyata seperti membuat file HTML, mengolah Excel/Word, dan menjalankan skrip di workspace.",
    },
    {
        "q": "Unsur apa yang paling penting dicantumkan dalam prompt agar AI menghasilkan evaluasi pembelajaran yang tepat sasaran?",
        "opts": [
            "Cukup mengetik satu kata: 'Buat soal'.",
            "Mata pelajaran, kelas/fase, materi pokok, level kognitif (mis. HOTS), jumlah soal, dan format hasil yang diinginkan.",
            "Hanya warna latar belakang halaman web.",
            "Daftar nama seluruh kepala sekolah di kabupaten.",
        ],
        "ans": 1,
        "exp": "Prompt yang spesifik (mapel, fase, materi, level HOTS, jumlah soal, format output) menghasilkan evaluasi yang jauh lebih akurat.",
    },
    {
        "q": "Pada portal Antigravity Studio Guru, fungsi utama halaman 'Operasi File' (/files) bagi guru yang memakai HP adalah...",
        "opts": [
            "Mengganti wallpaper HP peserta pelatihan.",
            "Mengunggah file Excel/Word/PDF dari HP untuk diolah AI di server, lalu mengunduh file hasilnya.",
            "Mengirim pesan WhatsApp massal ke orang tua siswa.",
            "Menghapus seluruh aplikasi bawaan Android.",
        ],
        "ans": 1,
        "exp": "Halaman Operasi File memungkinkan guru mengunggah file (.xlsx, .docx, .pdf) dari HP, memprosesnya dengan Antigravity di VPS, lalu mengunduh hasilnya.",
    },
    {
        "q": "Sikap etis dan profesional yang wajib dilakukan guru setelah AI selesai membuat soal atau mengolah data nilai adalah...",
        "opts": [
            "Langsung membagikan ke siswa tanpa membaca ulang.",
            "Memverifikasi kebenaran konsep materi, kunci jawaban, dan menjaga kerahasiaan data pribadi siswa.",
            "Menghapus nama pembuat soal asli dan mengklaim sebagai karya tanpa revisi.",
            "Mengunggah seluruh data NIK siswa ke media sosial.",
        ],
        "ans": 1,
        "exp": "AI adalah asisten; tanggung jawab verifikasi akurasi materi, kunci jawaban, serta privasi data tetap berada di tangan guru.",
    },
    {
        "q": "Mengapa di portal guru diminta memilih Kelompok MGMP (atau mengetik nama mapel) sebelum membuat kuis/operasi file?",
        "opts": [
            "Agar hasil file setiap mapel tersimpan rapi di folder workspace masing-masing dan tidak saling tertimpa.",
            "Agar baterai HP menjadi lebih hemat.",
            "Karena portal hanya mendukung satu mata pelajaran saja.",
            "Untuk membatasi akses internet WiFi sekolah.",
        ],
        "ans": 0,
        "exp": "Setiap MGMP memiliki folder workspace terpisah di server sehingga file dan riwayat percakapan tidak tercampur.",
    },
    {
        "q": "Jika kuis web yang dihasilkan AI belum memiliki pembahasan di setiap nomor, langkah terbaik yang dapat dilakukan guru adalah...",
        "opts": [
            "Menutup browser dan mengulang dari awal dengan perangkat lain.",
            "Mengetik perintah revisi lanjutan (misalnya: 'Tambahkan pembahasan detail di setiap nomor soal').",
            "Mengubah ekstensi file dari .html menjadi .mp3.",
            "Mengganti PIN admin di server.",
        ],
        "ans": 1,
        "exp": "Antigravity menyimpan konteks percakapan per workspace sehingga guru cukup memberi perintah revisi lanjutan.",
    },
    {
        "q": "Di halaman utama Studio Kuis & Media Ajar, tersedia tombol 'Download HTML' dan 'Download Word (.docx)'. Kapan format Word (.docx) paling tepat digunakan?",
        "opts": [
            "Saat ingin menjalankan kuis dengan timer interaktif langsung di browser HP siswa.",
            "Saat guru ingin mengedit naskah soal/materi untuk dicetak atau dilampirkan sebagai dokumen administrasi.",
            "Saat ingin memutar video animasi 3D.",
            "Saat ingin menghitung rumus Excel secara otomatis.",
        ],
        "ans": 1,
        "exp": "Format Word (.docx) memudahkan guru menyunting tata letak naskah untuk keperluan cetak atau arsip administrasi sekolah.",
    },
    {
        "q": "Apa tujuan utama sesi 'Unjuk Kerja Peserta' (10.30 – 11.30 WIB) dalam rundown IHT?",
        "opts": [
            "Menguji coba (live try-out) kuis/evaluasi karya MGMP, memverifikasi kelayakan isi, dan saling memberi umpan balik.",
            "Menginstal ulang sistem operasi laptop seluruh peserta.",
            "Menghapus seluruh file hasil karya sebelum acara ditutup.",
            "Mengganti jadwal pelajaran semester depan.",
        ],
        "ans": 0,
        "exp": "Sesi Unjuk Kerja bertujuan menguji coba hasil karya antar-MGMP, memverifikasi kualitas soal, dan menyempurnakannya.",
    },
]

POSTTEST_QUESTIONS = [
    {
        "q": "Seorang guru hanya membawa HP Android dan ingin memasukkan nilai dari file 'nilai_uh.xlsx' ke 'template_rapor.xlsx' berdasarkan Nama siswa. Fitur portal mana yang harus dibuka?",
        "opts": [
            "Halaman Operasi File (/files): upload kedua file Excel, tulis perintah pencocokan nilai, lalu download hasil Excel-nya.",
            "Halaman Admin (/admin): mengganti PIN admin.",
            "Halaman Preview (/preview): mengetik nilai satu per satu secara manual.",
            "Tidak mungkin dilakukan karena HP Android tidak punya Python.",
        ],
        "ans": 0,
        "exp": "Eksekusi Python berjalan di VPS melalui halaman Operasi File (/files), sehingga HP cukup digunakan untuk upload, memberi perintah, dan download hasil.",
    },
    {
        "q": "Manakah contoh prompt yang paling efektif untuk membuat evaluasi HOTS di Studio Guru?",
        "opts": [
            "Buatkan soal.",
            "Buatkan kuis IPA yang bagus.",
            "Buatkan web kuis interaktif 5 soal pilihan ganda HOTS (C4-C5) Fisika Kelas X materi Hukum Newton, lengkap dengan timer, skor otomatis, dan pembahasan tiap nomor.",
            "Tolong buatkan halaman web warna biru.",
        ],
        "ans": 2,
        "exp": "Prompt tersebut memuat mapel, jenjang, materi, level kognitif HOTS (C4-C5), jumlah soal, serta fitur interaktif yang jelas.",
    },
    {
        "q": "Guru memiliki file PDF modul ajar di HP dan ingin membuat 10 soal HOTS beserta kisi-kisi dalam format Word (.docx) yang bersumber dari PDF tersebut. Urutan langkah yang benar adalah...",
        "opts": [
            "Buka /files → pilih MGMP → Upload file PDF → pilih/tulis perintah pembuatan soal Word dari PDF → Proses → Download file .docx hasil.",
            "Buka /admin → masukkan kunci API → tutup browser.",
            "Ubah nama file .pdf menjadi .docx langsung di file manager HP.",
            "Ketik ulang seluruh isi PDF ke kolom chat satu paragraf demi satu paragraf.",
        ],
        "ans": 0,
        "exp": "Dengan mengunggah PDF ke /files, Antigravity membaca langsung isi PDF tersebut dan menghasilkan file .docx yang siap diunduh.",
    },
    {
        "q": "Setelah kuis interaktif selesai dibuat oleh AI, ditemukan 1 soal yang kunci jawabannya kurang tepat menurut kurikulum. Apa yang harus dilakukan guru?",
        "opts": [
            "Tetap memakainya karena hasil AI dianggap selalu 100% benar.",
            "Memeriksa kembali dan segera memberi perintah revisi kepada AI untuk memperbaiki soal/kunci jawaban tersebut sebelum dipakai siswa.",
            "Membiarkan siswa menebak sendiri jawabannya.",
            "Menghapus seluruh mata pelajaran dari daftar MGMP.",
        ],
        "ans": 1,
        "exp": "Guru memegang kendali penuh atas kualitas akademik soal; setiap temuan kekeliruan wajib direvisi sebelum diujikan.",
    },
    {
        "q": "Mengapa guru disarankan menggunakan tombol 'Mulai Baru (Reset)' hanya ketika ingin membuat proyek yang benar-benar baru di workspace yang sama?",
        "opts": [
            "Karena tombol 'Kirim ke Antigravity' mempertahankan konteks proyek sebelumnya untuk revisi, sedangkan 'Mulai Baru' memulai sesi percakapan baru.",
            "Karena tombol 'Mulai Baru' menghapus seluruh akun Google di server.",
            "Karena tombol 'Kirim ke Antigravity' hanya bisa ditekan satu kali seumur hidup.",
            "Karena tombol 'Mulai Baru' mengubah format file menjadi PDF.",
        ],
        "ans": 0,
        "exp": "Menjaga sesi percakapan memudahkan revisi bertahap; Reset hanya diperlukan saat berpindah topik/proyek baru agar konteks lama tidak terbawa.",
    },
    {
        "q": "Dalam praktik pembuatan evaluasi di Sesi 2, guru ingin membagikan kuis agar bisa langsung dikerjakan siswa di HP sekaligus menyimpan arsip naskahnya di Word. Fitur portal yang mendukung kebutuhan ini adalah...",
        "opts": [
            "Gunakan 'Buka Hasil / Download HTML' untuk kuis interaktif dan 'Download Word (.docx)' untuk naskah dokumennya.",
            "Hanya tersedia format gambar PNG saja.",
            "Harus mengetik ulang seluruh soal di Microsoft Word secara manual.",
            "Mengambil screenshot satu per satu dari layar HP.",
        ],
        "ans": 0,
        "exp": "Halaman 1 menyediakan kedua opsi unduhan sekaligus: HTML interaktif untuk dijalankan di browser dan .docx untuk dokumentasi/cetak.",
    },
    {
        "q": "Jika pada saat pelatihan berlangsung kuota akun Google utama di VPS habis, tindakan cepat apa yang tersedia di halaman Admin (/admin)?",
        "opts": [
            "Login ulang dengan akun Google cadangan melalui OAuth atau mengaktifkan GEMINI_API_KEY cadangan.",
            "Membeli VPS baru dan menginstal ulang Debian dari awal.",
            "Mematikan seluruh server selama 24 jam.",
            "Mengganti nama domain sekolah.",
        ],
        "ans": 0,
        "exp": "Halaman /admin sudah dilengkapi fitur ganti akun Google OAuth dan opsi cadangan GEMINI_API_KEY.",
    },
    {
        "q": "Indikator keberhasilan peserta pada sesi Unjuk Kerja (10.30 – 11.30 WIB) ditunjukkan oleh kemampuan berikut, KECUALI...",
        "opts": [
            "Menayangkan dan menguji coba kuis/evaluasi karya MGMP lewat tautan preview.",
            "Memverifikasi kesesuaian materi, tingkat kognitif soal, dan kunci jawaban.",
            "Memberikan masukan konstruktif atas karya kelompok MGMP lain.",
            "Menyerahkan seluruh penilaian siswa kepada AI tanpa pengecekan guru.",
        ],
        "ans": 3,
        "exp": "AI hanya membantu proses pembuatan dan pengolahan; keputusan pedagogis dan verifikasi akhir tetap menjadi tanggung jawab guru.",
    },
]


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s or "umum"


def safe_filename(name: str) -> str:
    cleaned = secure_filename(name)
    if not cleaned:
        ext = Path(name).suffix.lower()
        cleaned = f"file-{int(time.time())}{ext}"
    return cleaned


def resolve_html_target(ws_dir: Path) -> str | None:
    if (ws_dir / "index.html").is_file():
        return "index.html"
    htmls = sorted([p.name for p in ws_dir.glob("*.html")])
    return htmls[0] if htmls else None


def html_to_docx_bytes(html_text: str, title_hint: str = "Dokumen") -> io.BytesIO:
    soup = BeautifulSoup(html_text, "html.parser")
    script_texts = []
    for tag in soup(["script", "style", "noscript", "svg"]):
        if tag.name == "script":
            raw = tag.get_text(" ", strip=True)
            if raw:
                script_texts.append(raw)
        tag.decompose()

    doc = Document()
    title_tag = soup.find("title")
    h1_tag = soup.find("h1")
    doc_title = (
        (h1_tag.get_text(" ", strip=True) if h1_tag else "")
        or (title_tag.get_text(" ", strip=True) if title_tag else "")
        or title_hint
    )
    doc.add_heading(doc_title, level=0)

    body = soup.body or soup
    added_lines = 0
    seen = set()
    for el in body.find_all(["h1", "h2", "h3", "h4", "p", "li", "blockquote", "pre", "table"]):
        if el.find_parent(["table", "li"]) and el.name != "table":
            continue
        if el.name == "table":
            rows = el.find_all("tr")
            if not rows:
                continue
            cols = max((len(r.find_all(["th", "td"])) for r in rows), default=0)
            if cols == 0:
                continue
            tbl = doc.add_table(rows=len(rows), cols=cols)
            tbl.style = "Table Grid"
            for r_idx, row in enumerate(rows):
                cells = row.find_all(["th", "td"])
                for c_idx, cell in enumerate(cells):
                    tbl.cell(r_idx, c_idx).text = cell.get_text(" ", strip=True)
            added_lines += len(rows)
            continue

        txt = el.get_text(" ", strip=True)
        if not txt or txt == doc_title or txt in seen:
            continue
        seen.add(txt)
        if el.name in ("h1", "h2"):
            doc.add_heading(txt, level=1)
        elif el.name in ("h3", "h4"):
            doc.add_heading(txt, level=2)
        elif el.name == "li":
            doc.add_paragraph(txt, style="List Bullet")
        else:
            doc.add_paragraph(txt)
        added_lines += 1

    # Fallback jika konten utama dirender dinamis oleh JavaScript di <script>
    if added_lines < 3 and script_texts:
        joined_script = "\n".join(script_texts)
        literals = re.findall(r"""['"]([^'"\\]{12,400})['"]""", joined_script)
        filtered = []
        for s in literals:
            if any(tok in s for tok in ("function", "document.", "innerHTML", "addEventListener", "classList", "px", "rgba", "http://", "https://")):
                continue
            if s not in seen:
                seen.add(s)
                filtered.append(s)
        if filtered:
            doc.add_heading("Konten / Soal dari Halaman", level=1)
            for s in filtered[:150]:
                doc.add_paragraph(s)

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf


def get_agy_env():
    env = os.environ.copy()
    env["HOME"] = str(HOME_DIR)
    env["PATH"] = f"{HOME_DIR / '.local' / 'bin'}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    st = load_state()
    if st.get("auth_mode") == "gemini_key" and KEY_FILE.exists():
        k = KEY_FILE.read_text(encoding="utf-8").strip()
        if k:
            env["GEMINI_API_KEY"] = k
    return env


def ensure_settings(auth_mode: str):
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    cfg = {}
    if SETTINGS_FILE.exists():
        try:
            cfg = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    cfg["modelProvider"] = "gemini" if auth_mode == "gemini_key" else ""
    cfg.setdefault("permissions", {})
    cfg["permissions"]["allow"] = [
        f"write_file({WORKSPACES_DIR})",
        f"edit_file({WORKSPACES_DIR})",
    ]
    SETTINGS_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def worker_loop():
    while True:
        job_id = job_queue.get()
        job = jobs.get(job_id)
        if not job:
            job_queue.task_done()
            continue
        job["status"] = "running"
        job["started_at"] = time.time()
        mgmp_slug = job["mgmp_slug"]
        mode = job.get("mode", "web")
        ws_dir = WORKSPACES_DIR / mgmp_slug
        ws_dir.mkdir(parents=True, exist_ok=True)

        if mode == "files":
            system_hint = (
                "[Instruksi Sistem untuk Operasi File Guru]: "
                "Anda bekerja di folder kerja yang berisi file-file yang diunggah guru. "
                "Periksa file yang tersedia di folder ini, lalu jalankan operasi yang diminta guru "
                "(boleh membuat dan menjalankan skrip Python dengan openpyxl, python-docx, pypdf, dll.). "
                "Simpan file hasil di folder kerja ini dengan nama yang jelas, dan sebutkan nama file hasil di ringkasan Bahasa Indonesia.\n\nPermintaan Guru:\n"
            )
            exec_flags = ["--mode", "auto", "--dangerously-skip-permissions"]
        elif mode == "perangkat":
            system_hint = (
                "[Instruksi Sistem untuk Perangkat Ajar Guru]: "
                "Susun perangkat ajar formal Bahasa Indonesia sesuai data dan jenis dokumen yang diminta guru. "
                "Simpan hasilnya dalam satu file bernama perangkat.html di folder kerja ini dengan tampilan dokumen A4 putih yang rapi "
                "(gunakan heading h1-h3, paragraf, daftar bullet/nomor, tabel HTML rapi, dan blok tanda tangan Kepala Sekolah & Guru). "
                "Jangan menjalankan perintah shell sistem. Berikan ringkasan singkat dalam Bahasa Indonesia.\n\nPermintaan Guru:\n"
            )
            exec_flags = ["--mode", "accept-edits"]
        else:
            system_hint = (
                "[Instruksi Sistem untuk Studio Guru]: "
                "Buat atau perbarui aplikasi/media/kuis web HTML interaktif yang diminta guru langsung di folder kerja ini. "
                "WAJIB simpan hasilnya dalam satu file bernama index.html (satu file HTML lengkap dengan CSS & JavaScript interaktif di dalamnya) "
                "yang rapi, menarik, dan responsif untuk layar HP Android. "
                "JANGAN membuat file Word (.docx), PDF, atau dokumen cetak di mode Studio ini—hasil harus berupa index.html interaktif. "
                "Jangan menjalankan perintah shell sistem yang tidak perlu. "
                "Setelah selesai, berikan ringkasan singkat dalam Bahasa Indonesia.\n\nPermintaan Guru:\n"
            )
            exec_flags = ["--mode", "accept-edits"]

        full_prompt = system_hint + job["prompt"]

        cmd = [
            AGY_BIN,
            "-p",
            full_prompt,
            "--output-format",
            "json",
            *exec_flags,
            "--print-timeout",
            "4m",
        ]
        st = load_state()
        conv_key = f"{mgmp_slug}:{mode}"
        conv_id = st.get("conversations", {}).get(conv_key)
        if conv_id and not job.get("reset"):
            cmd.extend(["--conversation", conv_id])

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(ws_dir),
                env=get_agy_env(),
                capture_output=True,
                text=True,
                timeout=260,
            )
            stdout = (proc.stdout or "").strip()
            stderr = (proc.stderr or "").strip()
            data = None
            for line in reversed(stdout.splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        data = json.loads(line)
                        break
                    except Exception:
                        pass
            if data and data.get("status") == "SUCCESS":
                new_conv = data.get("conversation_id")
                if new_conv:
                    with state_lock:
                        s = load_state()
                        s.setdefault("conversations", {})[conv_key] = new_conv
                        save_state(s)
                job["status"] = "done"
                job["response"] = data.get("response", "Selesai dibuat.")
            else:
                err_msg = (data.get("error") if data else None) or stderr or stdout or f"Exit code {proc.returncode}"
                job["status"] = "error"
                job["error"] = err_msg[:1500]
        except subprocess.TimeoutExpired:
            job["status"] = "error"
            job["error"] = "Waktu proses habis (timeout 4 menit). Coba sederhanakan permintaan."
        except Exception as e:
            job["status"] = "error"
            job["error"] = str(e)
        finally:
            job["finished_at"] = time.time()
            job_queue.task_done()


threading.Thread(target=worker_loop, daemon=True).start()


def strip_ansi(text: str) -> str:
    text = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", text)
    text = re.sub(r"\x1b\][^\x07]*\x07", "", text)
    return text


def set_winsize(fd, rows=40, cols=4096):
    winsize = struct.pack("HHHH", rows, cols, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)


def read_pty_for(fd, seconds=2.5):
    buf = b""
    end = time.time() + seconds
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], 0.2)
        if r:
            try:
                chunk = os.read(fd, 8192)
                if not chunk:
                    break
                buf += chunk
            except OSError:
                break
    return strip_ansi(buf.decode("utf-8", "replace"))


def close_oauth_proc():
    pid = oauth_session.get("pid")
    fd = oauth_session.get("fd")
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
    if pid is not None:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
        try:
            os.waitpid(pid, os.WNOHANG)
        except OSError:
            pass
    oauth_session["active"] = False
    oauth_session["pid"] = None
    oauth_session["fd"] = None


def render_nav(active=""):
    items = [
        ("home", "/", "Beranda"),
        ("studio", "/studio", "Studio Kuis"),
        ("files", "/files", "Operasi File"),
        ("perangkat", "/perangkat", "Media Ajar"),
        ("pelatihan", "/pelatihan", "Pelatihan"),
        ("admin", "/admin", "Admin"),
    ]
    links = []
    for key, href, label in items:
        style = (
            "background:#ffffff;color:#0f172a;font-weight:700;"
            if key == active
            else "background:rgba(255,255,255,0.16);color:#ffffff;font-weight:500;"
        )
        links.append(
            f'<a href="{href}" style="{style}padding:6px 11px;border-radius:999px;text-decoration:none;font-size:0.82rem;white-space:nowrap;">{label}</a>'
        )
    return '<nav style="display:flex;gap:6px;flex-wrap:wrap;margin-top:10px;">' + "".join(links) + "</nav>"


def render_training_nav(active=""):
    items = [
        ("pelatihan", "/pelatihan", "Ringkasan Pelatihan"),
        ("tp", "/tp", "TP &amp; Indikator"),
        ("pretest", "/pretest", "Pre-Test"),
        ("modul", "/modul", "Modul Teori &amp; Praktik"),
        ("posttest", "/posttest", "Post-Test"),
    ]
    links = []
    for key, href, label in items:
        style = (
            "background:#1e293b;color:#ffffff;font-weight:700;"
            if key == active
            else "background:#e2e8f0;color:#1e293b;font-weight:600;"
        )
        links.append(
            f'<a href="{href}" style="{style}padding:7px 12px;border-radius:8px;text-decoration:none;font-size:0.84rem;">{label}</a>'
        )
    return (
        '<div class="card" style="background:#f8fafc;padding:12px;">'
        '<div style="font-weight:700;font-size:0.88rem;color:#334155;margin-bottom:8px;">Navigasi Halaman Pelatihan</div>'
        '<div style="display:flex;gap:6px;flex-wrap:wrap;">' + "".join(links) + "</div></div>"
    )


@app.context_processor
def inject_nav():
    return {"nav_bar": render_nav, "training_nav": render_training_nav}


HOME_HTML = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Belajar Tanpa Takut — Studio Pembelajaran AI</title>
<style>
  * { box-sizing: border-box; }
  body { margin:0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background:#f4f7fb; color:#1e293b; }
  header { background:linear-gradient(135deg,#0f172a,#1e3a8a); color:#fff; padding:18px 16px; }
  header h1 { margin:0; font-size:1.3rem; }
  header p { margin:4px 0 0; font-size:0.88rem; opacity:0.9; }
  .wrap { max-width:860px; margin:20px auto; padding:0 14px 40px; }
  .grid { display:grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap:14px; }
  .tile { background:#fff; border:1px solid #e2e8f0; border-radius:14px; padding:18px; display:flex; flex-direction:column; justify-content:space-between; box-shadow:0 1px 3px rgba(0,0,0,0.04); }
  .tile h2 { margin:8px 0 6px; font-size:1.08rem; }
  .tile p { margin:0 0 14px; font-size:0.88rem; color:#475569; line-height:1.45; }
  .badge { display:inline-block; padding:3px 9px; border-radius:999px; font-size:0.74rem; font-weight:700; }
  .btn { display:inline-block; text-align:center; padding:10px 14px; border-radius:8px; color:#fff; text-decoration:none; font-weight:600; font-size:0.9rem; }
</style>
</head>
<body>
<header>
  <h1>Belajar Tanpa Takut</h1>
  <p>Studio Pembelajaran Digital &amp; Produktivitas Guru Berbasis AI</p>
  {{ nav_bar('home')|safe }}
</header>
<div class="wrap">
  <div class="grid">
    <div class="tile">
      <div>
        <span class="badge" style="background:#dbeafe;color:#1d4ed8;">Alat Guru 1</span>
        <h2>Studio Kuis</h2>
        <p>Buat kuis interaktif HTML, flashcard materi, dan simulasi pembelajaran siap buka di HP Android hanya dengan perintah bahasa Indonesia.</p>
      </div>
      <a href="/studio" class="btn" style="background:#1a73e8;">Buka Studio Kuis &rarr;</a>
    </div>
    <div class="tile">
      <div>
        <span class="badge" style="background:#ccfbf1;color:#0f766e;">Alat Guru 2</span>
        <h2>Operasi File</h2>
        <p>Unggah file Excel, Word, atau PDF dari HP lalu olah otomatis (rekap nilai, cocokkan data, format ulang dokumen) di server.</p>
      </div>
      <a href="/files" class="btn" style="background:#0f766e;">Buka Operasi File &rarr;</a>
    </div>
    <div class="tile">
      <div>
        <span class="badge" style="background:#ede9fe;color:#6d28d9;">Alat Guru 3</span>
        <h2>Generator Media Ajar</h2>
        <p>Susun Modul Ajar / RPP, LKPD, Materi Ajar, serta Asesmen &amp; Rubrik (selaras Permendikdasmen 13/2025 &amp; Deep Learning) + ekspor Word.</p>
      </div>
      <a href="/perangkat" class="btn" style="background:#6d28d9;">Buka Generator Media Ajar &rarr;</a>
    </div>
    <div class="tile">
      <div>
        <span class="badge" style="background:#fef3c7;color:#92400e;">Area Peserta</span>
        <h2>Pelatihan Literasi AI</h2>
        <p>Halaman khusus kegiatan pelatihan: Tujuan Pembelajaran (TP &amp; IKTP), Pre-Test, Modul Teori &amp; Praktik, serta Post-Test.</p>
      </div>
      <a href="/pelatihan" class="btn" style="background:#d97706;">Buka Halaman Pelatihan &rarr;</a>
    </div>
  </div>
</div>
</body>
</html>
"""


PELATIHAN_HTML = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pelatihan Literasi AI — Belajar Tanpa Takut</title>
<style>
  * { box-sizing: border-box; }
  body { margin:0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background:#f4f7fb; color:#1e293b; }
  header { background:linear-gradient(135deg,#b45309,#d97706); color:#fff; padding:16px; }
  header h1 { margin:0; font-size:1.2rem; }
  header p { margin:4px 0 0; font-size:0.85rem; opacity:0.9; }
  .wrap { max-width:820px; margin:16px auto; padding:0 12px 40px; }
  .card { background:#fff; border:1px solid #e2e8f0; border-radius:12px; padding:16px; margin-bottom:14px; }
  .step-grid { display:grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap:12px; }
  .step { border:1px solid #e2e8f0; border-radius:10px; padding:14px; background:#fff; }
  .step h3 { margin:6px 0; font-size:1rem; }
  .step p { margin:0 0 10px; font-size:0.86rem; color:#475569; }
  .btn { display:inline-block; padding:9px 13px; border-radius:8px; color:#fff; text-decoration:none; font-weight:600; font-size:0.86rem; }
</style>
</head>
<body>
<header>
  <h1>Pelatihan Literasi AI</h1>
  <p>Alur Materi, Evaluasi, dan Praktik Peserta Pelatihan</p>
  {{ nav_bar('pelatihan')|safe }}
</header>
<div class="wrap">
  {{ training_nav('pelatihan')|safe }}
  <div class="card">
    <h2 style="margin:0 0 8px;font-size:1.08rem;">Alur Kegiatan Pelatihan</h2>
    <p style="margin:0 0 12px;font-size:0.9rem;color:#475569;">Ikuti tahapan berikut secara berurutan. Untuk sesi praktik, Anda dapat membuka halaman <strong>Studio Kuis</strong>, <strong>Operasi File</strong>, atau <strong>Generator Media Ajar</strong> dari menu utama di atas.</p>
    <div class="step-grid">
      <div class="step">
        <span style="font-size:0.75rem;font-weight:700;color:#0369a1;">LANGKAH 1</span>
        <h3>TP &amp; Indikator</h3>
        <p>Pahami tujuan pembelajaran (TP) dan indikator ketercapaian (IKTP) pelatihan.</p>
        <a href="/tp" class="btn" style="background:#0284c7;">Lihat TP &amp; IKTP</a>
      </div>
      <div class="step">
        <span style="font-size:0.75rem;font-weight:700;color:#b45309;">LANGKAH 2</span>
        <h3>Pre-Test</h3>
        <p>Ukur pemahaman awal sebelum memulai sesi teori dan praktik.</p>
        <a href="/pretest" class="btn" style="background:#d97706;">Kerjakan Pre-Test</a>
      </div>
      <div class="step">
        <span style="font-size:0.75rem;font-weight:700;color:#1d4ed8;">LANGKAH 3</span>
        <h3>Modul Teori &amp; Praktik</h3>
        <p>Akses slide presentasi, panduan prompting, dan skenario praktik MGMP.</p>
        <a href="/modul" class="btn" style="background:#1a73e8;">Buka Modul</a>
      </div>
      <div class="step">
        <span style="font-size:0.75rem;font-weight:700;color:#047857;">LANGKAH 4</span>
        <h3>Post-Test</h3>
        <p>Evaluasi akhir setelah seluruh sesi praktik dan unjuk kerja selesai.</p>
        <a href="/posttest" class="btn" style="background:#059669;">Kerjakan Post-Test</a>
      </div>
    </div>
  </div>
</div>
</body>
</html>
"""


INDEX_HTML = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Studio Kuis — Belajar Tanpa Takut</title>
<style>
  :root { --bg:#f4f7fb; --card:#ffffff; --primary:#1a73e8; --primary-d:#1557b0; --text:#1e293b; --muted:#64748b; --border:#e2e8f0; --ok:#0f9d58; --err:#d93025; }
  * { box-sizing: border-box; }
  body { margin:0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background:var(--bg); color:var(--text); }
  header { background:linear-gradient(135deg,#1a73e8,#0d47a1); color:#fff; padding:16px; }
  header h1 { margin:0; font-size:1.2rem; }
  header p { margin:4px 0 0; font-size:0.85rem; opacity:0.9; }
  .wrap { max-width:720px; margin:16px auto; padding:0 12px 40px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px; margin-bottom:14px; box-shadow:0 1px 3px rgba(0,0,0,0.04); }
  label { display:block; font-weight:600; font-size:0.9rem; margin-bottom:6px; }
  select, input[type=text], textarea { width:100%; padding:10px 12px; border:1px solid var(--border); border-radius:8px; font-size:0.95rem; font-family:inherit; }
  textarea { min-height:110px; resize:vertical; }
  .chips { display:flex; flex-wrap:wrap; gap:6px; margin:8px 0 12px; }
  .chip { background:#e8f0fe; color:var(--primary-d); border:none; border-radius:999px; padding:6px 12px; font-size:0.8rem; cursor:pointer; font-weight:500; }
  .row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-top:10px; }
  .btn { background:var(--primary); color:#fff; border:none; border-radius:8px; padding:11px 16px; font-size:0.95rem; font-weight:600; cursor:pointer; text-decoration:none; display:inline-block; }
  .btn:disabled { opacity:0.6; cursor:not-allowed; }
  .btn-sec { background:#eef2f6; color:var(--text); }
  .btn-ok { background:var(--ok); }
  .status-box { padding:12px; border-radius:8px; background:#f8fafc; border:1px solid var(--border); font-size:0.9rem; white-space:pre-wrap; }
  .muted { color:var(--muted); font-size:0.82rem; }
  .top-links { display:flex; justify-content:space-between; align-items:center; margin-top:8px; font-size:0.82rem; }
  .top-links a { color:#fff; text-decoration:underline; }
</style>
</head>
<body>
<header>
  <h1>Studio Kuis</h1>
  <p>Buat kuis interaktif &amp; media web pembelajaran langsung dari HP</p>
  {{ nav_bar('studio')|safe }}
</header>
<div class="wrap">
  <div class="card">
    <label for="mgmp">1. Pilih Kelompok MGMP</label>
    <select id="mgmp">
      {% for m in mgmps %}
      <option value="{{ m }}">{{ m }}</option>
      {% endfor %}
    </select>
    <div class="row" style="margin-top:8px;">
      <input type="text" id="customMgmp" placeholder="Atau ketik nama mapel/guru sendiri (opsional)" style="flex:1;">
    </div>
    <div class="row" style="margin-top:8px;">
      <a id="previewLinkTop" href="#" target="_blank" class="btn btn-sec" style="padding:10px 12px;font-size:0.85rem;text-decoration:none;">Buka Preview</a>
      <a id="downloadLinkTop" href="#" class="btn btn-sec" style="padding:10px 12px;font-size:0.85rem;text-decoration:none;">Download HTML</a>
    </div>
  </div>

  <div class="card">
    <label for="prompt">2. Tulis Perintah untuk Antigravity</label>
    <div class="chips">
      <button type="button" class="chip" onclick="useTpl('kuis')">Template: Kuis Interaktif</button>
      <button type="button" class="chip" onclick="useTpl('listening')">Template: Kuis Listening (Audio + SVG)</button>
      <button type="button" class="chip" onclick="useTpl('lkpd')">Template: LKPD Digital</button>
      <button type="button" class="chip" onclick="useTpl('flashcard')">Template: Flashcard Materi</button>
      <button type="button" class="chip" onclick="useTpl('revisi')">Revisi: Tambah Pembahasan</button>
    </div>
    <textarea id="prompt" placeholder="Contoh: Buatkan kuis interaktif pilihan ganda 5 soal tentang Hukum Newton untuk kelas X, lengkap dengan timer, skor otomatis, dan pembahasan setiap jawaban."></textarea>
    <div class="row">
      <button id="sendBtn" class="btn" onclick="submitPrompt(false)">Kirim ke Antigravity</button>
      <button id="resetBtn" class="btn btn-sec" onclick="submitPrompt(true)" title="Mulai proyek baru dari nol">Mulai Baru (Reset)</button>
    </div>
    <p class="muted" style="margin:8px 0 0;">Tips: Jika sudah jadi, Anda bisa langsung mengetik perintah revisi (misal: "ubah tema warna jadi hijau dan tambah 3 soal HOTS").</p>
  </div>

  <div class="card" id="resultCard" style="display:none;">
    <label>3. Status &amp; Hasil</label>
    <div id="statusBox" class="status-box">Menunggu...</div>
    <div class="row" id="previewActions" style="display:none;">
      <a id="previewBtn" href="#" target="_blank" class="btn btn-ok" style="text-decoration:none;">Buka Hasil di HP Sekarang</a>
      <a id="downloadBtn" href="#" class="btn btn-sec" style="text-decoration:none;">Download HTML</a>
    </div>
  </div>
</div>

<script>
const TPL = {
  kuis: "Buatkan web kuis interaktif pilihan ganda 5 soal HOTS untuk mata pelajaran " +
        "[ISI MAPEL & MATERI], lengkap dengan nama siswa, timer, skor otomatis, dan pembahasan tiap nomor.",
  lkpd: "Buatkan LKPD digital interaktif untuk materi [ISI MATERI] yang berisi tujuan pembelajaran, " +
        "ringkasan materi, 3 pertanyaan pemantik dengan kotak jawaban siswa, dan tombol cetak/simpan.",
  flashcard: "Buatkan media belajar Flashcard interaktif (kartu bolak-balik saat diklik) berisi 8 konsep penting " +
             "tentang [ISI MATERI] dengan tampilan menarik dan tombol acak kartu.",
  listening: "Buatkan web kuis interaktif pilihan ganda 15 soal listening Bahasa Inggris kelas X SMA (level A2) dalam 1 file index.html, " +
             "lengkap dengan nama siswa, timer, skor otomatis, dan pembahasan tiap nomor. Terdiri dari 5 soal pictures (gunakan ilustrasi SVG inline yang jelas), " +
             "5 soal short conversation, dan 5 soal short talk/monolog. Untuk audio tiap soal, jangan gunakan file mp3 eksternal, melainkan gunakan " +
             "Web Speech API (speechSynthesis bahasa Inggris en-US) dengan tombol Play/Ulangi dan pengatur kecepatan.",
  revisi: "Perbaiki hasil sebelumnya: tambahkan pembahasan detail di setiap soal dan buat tombol ulangi kuis."
};

function currentMgmp() {
  const c = document.getElementById("customMgmp").value.trim();
  return c || document.getElementById("mgmp").value;
}
function slugify(s) {
  return s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "umum";
}
function updateTopPreview() {
  const slug = slugify(currentMgmp());
  document.getElementById("previewLinkTop").href = "/preview/" + slug + "/";
  document.getElementById("downloadLinkTop").href = "/download/" + slug + "/";
}
document.getElementById("mgmp").addEventListener("change", updateTopPreview);
document.getElementById("customMgmp").addEventListener("input", updateTopPreview);
updateTopPreview();

function useTpl(k) {
  const m = currentMgmp();
  document.getElementById("prompt").value = TPL[k].replace("[ISI MAPEL & MATERI]", m).replace("[ISI MATERI]", m);
}

let pollTimer = null;
async function submitPrompt(reset) {
  const prompt = document.getElementById("prompt").value.trim();
  if (!prompt) { alert("Tulis perintah terlebih dahulu."); return; }
  const mgmp = currentMgmp();
  document.getElementById("sendBtn").disabled = true;
  document.getElementById("resultCard").style.display = "block";
  document.getElementById("previewActions").style.display = "none";
  document.getElementById("statusBox").textContent = "Mengirim ke antrean VPS...";

  try {
    const res = await fetch("/api/run", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ mgmp, prompt, reset, mode: "web" })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Gagal mengirim");
    pollJob(data.job_id, data.mgmp_slug);
  } catch (e) {
    document.getElementById("statusBox").textContent = "Error: " + e.message;
    document.getElementById("sendBtn").disabled = false;
  }
}

function pollJob(jobId, slug) {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    try {
      const r = await fetch("/api/job/" + jobId);
      const j = await r.json();
      if (j.status === "queued") {
        document.getElementById("statusBox").textContent = "Menunggu antrean (posisi #" + j.position + ")...";
      } else if (j.status === "running") {
        document.getElementById("statusBox").textContent = "Antigravity sedang membuat halaman web untuk MGMP " + j.mgmp + "... (biasanya 20-60 detik)";
      } else if (j.status === "done") {
        clearInterval(pollTimer);
        document.getElementById("statusBox").textContent = j.response;
        const ts = Date.now();
        document.getElementById("previewBtn").href = "/preview/" + slug + "/?t=" + ts;
        document.getElementById("downloadBtn").href = "/download/" + slug + "/?t=" + ts;
        document.getElementById("previewActions").style.display = "flex";
        document.getElementById("sendBtn").disabled = false;
      } else if (j.status === "error") {
        clearInterval(pollTimer);
        document.getElementById("statusBox").textContent = "Gagal: " + j.error;
        document.getElementById("sendBtn").disabled = false;
      }
    } catch (e) {}
  }, 2000);
}
</script>
</body>
</html>
"""

ADMIN_HTML = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin Panel — Antigravity Studio</title>
<style>
  body { margin:0; font-family: system-ui, sans-serif; background:#f4f7fb; color:#1e293b; }
  header { background:#0f172a; color:#fff; padding:16px; display:flex; justify-content:space-between; align-items:center; }
  header a { color:#93c5fd; text-decoration:none; font-size:0.9rem; }
  .wrap { max-width:720px; margin:16px auto; padding:0 12px 40px; }
  .card { background:#fff; border:1px solid #e2e8f0; border-radius:12px; padding:16px; margin-bottom:14px; }
  input, button { padding:10px 12px; border-radius:8px; font-size:0.95rem; }
  input { width:100%; border:1px solid #cbd5e1; margin:6px 0 10px; box-sizing:border-box; }
  .btn { background:#1a73e8; color:#fff; border:none; font-weight:600; cursor:pointer; text-decoration:none; display:inline-block; }
  .btn-warn { background:#dc2626; }
  .btn-ok { background:#0f9d58; }
  pre { background:#0f172a; color:#e2e8f0; padding:10px; border-radius:8px; overflow-x:auto; font-size:0.82rem; white-space:pre-wrap; }
  .badge { display:inline-block; padding:4px 10px; border-radius:999px; font-size:0.8rem; font-weight:600; background:#e0f2fe; color:#0369a1; }
</style>
</head>
<body>
<header>
  <strong>Admin Antigravity VPS</strong>
  <a href="/">← Kembali ke Portal Guru</a>
</header>
<div class="wrap">
{% if not authed %}
  <div class="card">
    <h3>Masuk Admin</h3>
    {% if err %}<p style="color:#dc2626;">{{ err }}</p>{% endif %}
    <form method="post" action="/admin/login">
      <label>PIN Admin</label>
      <input type="password" name="pin" placeholder="Masukkan PIN admin" required>
      <button class="btn" type="submit">Masuk</button>
    </form>
  </div>
{% else %}
  <div class="card">
    <h3>Status Autentikasi Saat Ini</h3>
    <p>Mode aktif: <span class="badge">{{ auth_mode }}</span></p>
    <p style="font-size:0.88rem;color:#475569;">Jika kuota habis saat pelatihan, Anda bisa langsung login ulang dengan akun Google lain di bawah ini, atau beralih ke <code>GEMINI_API_KEY</code>.</p>
  </div>

  <div class="card">
    <h3>1. Login / Ganti Akun Google (OAuth)</h3>
    <p style="font-size:0.88rem;">Klik tombol di bawah untuk memunculkan link login Google. Setelah login, salin kode otorisasi dari browser dan tempel di kotak kode.</p>
    <button class="btn" onclick="startOAuth()">Mulai Login / Ganti Akun Google</button>
    <div id="oauthArea" style="margin-top:12px;display:none;">
      <p id="oauthMsg" style="font-weight:600;"></p>
      <div id="oauthUrlBox" style="display:none;margin:10px 0;">
        <a id="oauthLink" href="#" target="_blank" class="btn btn-ok">Buka Halaman Login Google</a>
      </div>
      <div id="oauthCodeBox" style="display:none;margin-top:10px;">
        <label>Tempel Kode Otorisasi dari Google:</label>
        <input type="text" id="oauthCode" placeholder="Paste kode otorisasi di sini...">
        <button class="btn" onclick="submitOAuthCode()">Kirim &amp; Hubungkan Akun</button>
      </div>
      <pre id="oauthLog"></pre>
    </div>
  </div>

  <div class="card">
    <h3>2. Opsi Cadangan: Pakai GEMINI_API_KEY</h3>
    <form onsubmit="saveKey(event)">
      <label>Gemini API Key (dari aistudio.google.com)</label>
      <input type="password" id="geminiKey" placeholder="AIzaSy...">
      <button class="btn" type="submit">Simpan &amp; Aktifkan API Key</button>
      <button class="btn btn-warn" type="button" onclick="useOAuthMode()" style="margin-left:6px;">Kembali ke Mode Google OAuth</button>
    </form>
    <p id="keyMsg" style="font-size:0.88rem;margin-top:8px;"></p>
  </div>

  <div class="card">
    <h3>3. Rekap Pre-Test &amp; Post-Test (SQLite)</h3>
    <p style="font-size:0.88rem;color:#475569;">
      Total Pre-Test: <strong>{{ stats.pre_count }}</strong> (Rata-rata: <strong>{{ stats.pre_avg }}</strong>) &nbsp;|&nbsp;
      Total Post-Test: <strong>{{ stats.post_count }}</strong> (Rata-rata: <strong>{{ stats.post_avg }}</strong>)
    </p>
    <div style="margin-bottom:10px;">
      <a href="/admin/export-tests.csv" class="btn btn-ok" style="font-size:0.85rem;padding:8px 12px;">Download Rekap CSV (Excel)</a>
    </div>
    <div style="overflow-x:auto;">
      <table style="width:100%;border-collapse:collapse;font-size:0.82rem;">
        <thead>
          <tr style="background:#f1f5f9;text-align:left;">
            <th style="padding:8px;border:1px solid #cbd5e1;">Waktu</th>
            <th style="padding:8px;border:1px solid #cbd5e1;">Tes</th>
            <th style="padding:8px;border:1px solid #cbd5e1;">Nama Lengkap</th>
            <th style="padding:8px;border:1px solid #cbd5e1;">NIP</th>
            <th style="padding:8px;border:1px solid #cbd5e1;">Unit Kerja</th>
            <th style="padding:8px;border:1px solid #cbd5e1;">Mapel</th>
            <th style="padding:8px;border:1px solid #cbd5e1;">Skor</th>
          </tr>
        </thead>
        <tbody>
          {% for r in test_rows %}
          <tr>
            <td style="padding:6px 8px;border:1px solid #e2e8f0;white-space:nowrap;">{{ r.created_at }}</td>
            <td style="padding:6px 8px;border:1px solid #e2e8f0;"><span class="badge">{{ r.test_type|upper }}</span></td>
            <td style="padding:6px 8px;border:1px solid #e2e8f0;">{{ r.nama_lengkap }}</td>
            <td style="padding:6px 8px;border:1px solid #e2e8f0;">{{ r.nip }}</td>
            <td style="padding:6px 8px;border:1px solid #e2e8f0;">{{ r.unit_kerja }}</td>
            <td style="padding:6px 8px;border:1px solid #e2e8f0;">{{ r.mata_pelajaran }}</td>
            <td style="padding:6px 8px;border:1px solid #e2e8f0;"><strong>{{ "%.0f"|format(r.score) }}</strong> ({{ r.correct_count }}/{{ r.total_questions }})</td>
          </tr>
          {% else %}
          <tr><td colspan="7" style="padding:10px;text-align:center;color:#64748b;">Belum ada peserta yang mengisi Pre-Test atau Post-Test.</td></tr>
          {% endfor %}
        </tbody>
      </table>
    </div>
  </div>

  <div class="card">
    <h3>4. Antrean &amp; Aktivitas Terbaru</h3>
    <pre>{{ jobs_summary }}</pre>
    <form method="post" action="/admin/logout"><button class="btn btn-warn" type="submit">Keluar Admin</button></form>
  </div>

<script>
async function startOAuth() {
  const area = document.getElementById("oauthArea");
  area.style.display = "block";
  document.getElementById("oauthMsg").textContent = "Menyiapkan sesi login Antigravity CLI...";
  document.getElementById("oauthUrlBox").style.display = "none";
  document.getElementById("oauthCodeBox").style.display = "none";
  const r = await fetch("/admin/oauth/start", {method:"POST"});
  const d = await r.json();
  document.getElementById("oauthLog").textContent = d.log || "";
  if (d.url) {
    document.getElementById("oauthMsg").textContent = "Link siap! Klik tombol hijau, login dengan akun Google yang diinginkan, lalu tempel kodenya:";
    document.getElementById("oauthLink").href = d.url;
    document.getElementById("oauthUrlBox").style.display = "block";
    document.getElementById("oauthCodeBox").style.display = "block";
  } else {
    document.getElementById("oauthMsg").textContent = d.message || "Belum menemukan URL OAuth, lihat log di bawah.";
  }
}

async function submitOAuthCode() {
  const code = document.getElementById("oauthCode").value.trim();
  if (!code) return;
  document.getElementById("oauthMsg").textContent = "Mengirim kode ke agy...";
  const r = await fetch("/admin/oauth/code", {
    method:"POST",
    headers:{"Content-Type":"application/json"},
    body: JSON.stringify({code})
  });
  const d = await r.json();
  document.getElementById("oauthMsg").textContent = d.message;
  document.getElementById("oauthLog").textContent = d.log || "";
}

async function saveKey(e) {
  e.preventDefault();
  const key = document.getElementById("geminiKey").value.trim();
  const r = await fetch("/admin/apikey", {
    method:"POST",
    headers:{"Content-Type":"application/json"},
    body: JSON.stringify({key})
  });
  const d = await r.json();
  document.getElementById("keyMsg").textContent = d.message;
}

async function useOAuthMode() {
  const r = await fetch("/admin/apikey", {
    method:"POST",
    headers:{"Content-Type":"application/json"},
    body: JSON.stringify({mode:"oauth"})
  });
  const d = await r.json();
  document.getElementById("keyMsg").textContent = d.message;
}
</script>
{% endif %}
</div>
</body>
</html>
"""

FILES_HTML = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Operasi File — Antigravity Studio Guru</title>
<style>
  :root { --bg:#f4f7fb; --card:#ffffff; --primary:#1a73e8; --primary-d:#1557b0; --text:#1e293b; --muted:#64748b; --border:#e2e8f0; --ok:#0f9d58; --err:#d93025; }
  * { box-sizing: border-box; }
  body { margin:0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background:var(--bg); color:var(--text); }
  header { background:linear-gradient(135deg,#0f766e,#115e59); color:#fff; padding:16px; }
  header h1 { margin:0; font-size:1.2rem; }
  header p { margin:4px 0 0; font-size:0.85rem; opacity:0.9; }
  .top-links { display:flex; justify-content:space-between; align-items:center; margin-top:8px; font-size:0.85rem; gap:8px; flex-wrap:wrap; }
  .top-links a { color:#fff; text-decoration:underline; }
  .wrap { max-width:720px; margin:16px auto; padding:0 12px 48px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px; margin-bottom:14px; box-shadow:0 1px 3px rgba(0,0,0,0.04); }
  label { display:block; font-weight:600; margin-bottom:6px; font-size:0.95rem; }
  select, input[type=text], textarea { width:100%; padding:10px 12px; border:1px solid #cbd5e1; border-radius:8px; font-size:1rem; font-family:inherit; background:#fff; }
  textarea { min-height:110px; resize:vertical; }
  .row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-top:10px; }
  .chips { display:flex; gap:6px; flex-wrap:wrap; margin:8px 0 10px; }
  .chip { background:#f0fdfa; color:#0f766e; border:1px solid #99f6e4; border-radius:999px; padding:6px 12px; font-size:0.82rem; cursor:pointer; }
  .btn { background:var(--primary); color:#fff; border:none; border-radius:8px; padding:11px 16px; font-size:0.95rem; font-weight:600; cursor:pointer; text-decoration:none; display:inline-block; }
  .btn:disabled { opacity:0.6; cursor:not-allowed; }
  .btn-sec { background:#eef2f6; color:var(--text); }
  .btn-ok { background:var(--ok); }
  .btn-del { background:#fee2e2; color:#b91c1c; padding:6px 10px; font-size:0.8rem; }
  .btn-dl { background:#e0f2fe; color:#0369a1; padding:6px 10px; font-size:0.8rem; }
  .file-item { display:flex; justify-content:space-between; align-items:center; gap:8px; padding:10px 0; border-bottom:1px solid var(--border); }
  .file-item:last-child { border-bottom:none; }
  .file-name { font-weight:600; word-break:break-word; font-size:0.92rem; }
  .file-meta { font-size:0.78rem; color:var(--muted); }
  .status-box { padding:12px; border-radius:8px; background:#f8fafc; border:1px solid var(--border); font-size:0.9rem; white-space:pre-wrap; }
  .muted { color:var(--muted); font-size:0.82rem; }
</style>
</head>
<body>
<header>
  <h1>Operasi File</h1>
  <p>Olah Excel, Word, &amp; PDF dengan AI langsung dari HP</p>
  {{ nav_bar('files')|safe }}
</header>
<div class="wrap">
  <div class="card">
    <label for="mgmp">1. Pilih Kelompok MGMP</label>
    <select id="mgmp">
      {% for m in mgmps %}
      <option value="{{ m }}">{{ m }}</option>
      {% endfor %}
    </select>
    <div class="row">
      <input type="text" id="customMgmp" placeholder="Atau ketik nama mapel/guru sendiri (opsional)" style="flex:1;">
    </div>
  </div>

  <div class="card">
    <label for="fileInput">2. Upload &amp; Daftar File di Workspace</label>
    <p class="muted" style="margin:0 0 8px;">Unggah file Excel (.xlsx/.csv), Word (.docx), atau PDF dari HP Anda.</p>
    <div class="row">
      <input type="file" id="fileInput" multiple style="flex:1;">
      <button type="button" id="uploadBtn" class="btn btn-ok" onclick="uploadFiles()">Upload File</button>
    </div>
    <div id="uploadMsg" class="muted" style="margin-top:6px;"></div>
    <div id="fileList" style="margin-top:12px;">Memuat daftar file...</div>
  </div>

  <div class="card">
    <label for="prompt">3. Perintah Operasi File</label>
    <div class="chips">
      <button type="button" class="chip" onclick="useFileTpl('gabung')">Gabung Nilai Excel</button>
      <button type="button" class="chip" onclick="useFileTpl('analisis')">Analisis Nilai / Soal</button>
      <button type="button" class="chip" onclick="useFileTpl('soal_pdf')">Buat Soal Word dari PDF</button>
      <button type="button" class="chip" onclick="useFileTpl('mailmerge')">Mail Merge Word + Excel</button>
    </div>
    <textarea id="prompt" placeholder="Contoh: Baca file nilai_uh.xlsx dan template_rapor.xlsx, cocokkan nama siswa, masukkan nilainya ke template, lalu simpan sebagai hasil_rapor.xlsx."></textarea>
    <div class="row">
      <button id="sendBtn" class="btn" onclick="submitFileJob(false)">Proses File dengan Antigravity</button>
      <button id="resetBtn" class="btn btn-sec" onclick="submitFileJob(true)">Mulai Baru (Reset)</button>
    </div>
  </div>

  <div class="card" id="resultCard" style="display:none;">
    <label>4. Status &amp; Hasil</label>
    <div id="statusBox" class="status-box">Menunggu...</div>
  </div>
</div>

<script>
const FILE_TPL = {
  gabung: "Baca file nilai sumber dan file template Excel yang ada di folder ini. Cocokkan data berdasarkan Nama atau NISN siswa, masukkan nilainya ke template, lalu simpan hasilnya sebagai file Excel baru bernama hasil_nilai.xlsx.",
  analisis: "Analisis file Excel/CSV hasil nilai siswa di folder ini: hitung rata-rata, nilai tertinggi dan terendah, jumlah siswa tuntas serta remedial, lalu simpan rekap lengkapnya ke file analisis_nilai.xlsx.",
  soal_pdf: "Baca file materi (PDF atau Word) yang ada di folder ini, lalu buatkan 10 soal HOTS pilihan ganda lengkap dengan kisi-kisi dan kunci jawabannya dalam file Word baru bernama soal_hots.docx.",
  mailmerge: "Gunakan data daftar nama di file Excel dan template dokumen Word yang ada di folder ini untuk membuat dokumen hasil gabungan siap cetak bernama hasil_gabungan.docx."
};

function currentMgmp() {
  const c = document.getElementById("customMgmp").value.trim();
  return c || document.getElementById("mgmp").value;
}
function slugify(s) {
  return s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "umum";
}
function useFileTpl(k) {
  document.getElementById("prompt").value = FILE_TPL[k];
}
function formatBytes(b) {
  if (b < 1024) return b + " B";
  if (b < 1048576) return (b / 1024).toFixed(1) + " KB";
  return (b / 1048576).toFixed(1) + " MB";
}

async function loadFiles() {
  const slug = slugify(currentMgmp());
  const box = document.getElementById("fileList");
  try {
    const r = await fetch("/api/files/" + slug);
    const d = await r.json();
    if (!d.files || d.files.length === 0) {
      box.innerHTML = '<div class="muted">Belum ada file di workspace MGMP ini.</div>';
      return;
    }
    box.innerHTML = d.files.map(f => `
      <div class="file-item">
        <div>
          <div class="file-name">${f.name}</div>
          <div class="file-meta">${formatBytes(f.size)}</div>
        </div>
        <div style="display:flex;gap:6px;flex-shrink:0;">
          <a class="btn btn-dl" href="/api/files/${slug}/download/${encodeURIComponent(f.name)}">Download</a>
          <button type="button" class="btn btn-del" onclick="deleteFile('${encodeURIComponent(f.name)}')">Hapus</button>
        </div>
      </div>
    `).join("");
  } catch (e) {
    box.innerHTML = '<div class="muted">Gagal memuat daftar file.</div>';
  }
}

async function uploadFiles() {
  const input = document.getElementById("fileInput");
  if (!input.files.length) { alert("Pilih file terlebih dahulu."); return; }
  const slug = slugify(currentMgmp());
  const fd = new FormData();
  for (const f of input.files) fd.append("files", f);
  document.getElementById("uploadBtn").disabled = true;
  document.getElementById("uploadMsg").textContent = "Mengunggah file...";
  try {
    const r = await fetch("/api/files/" + slug + "/upload", { method: "POST", body: fd });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "Gagal upload");
    document.getElementById("uploadMsg").textContent = d.message;
    input.value = "";
    await loadFiles();
  } catch (e) {
    document.getElementById("uploadMsg").textContent = "Error: " + e.message;
  } finally {
    document.getElementById("uploadBtn").disabled = false;
  }
}

async function deleteFile(encodedName) {
  if (!confirm("Hapus file ini dari workspace?")) return;
  const slug = slugify(currentMgmp());
  await fetch("/api/files/" + slug + "/delete/" + encodedName, { method: "DELETE" });
  await loadFiles();
}

let pollTimer = null;
async function submitFileJob(reset) {
  const prompt = document.getElementById("prompt").value.trim();
  if (!prompt) { alert("Tulis perintah terlebih dahulu."); return; }
  const mgmp = currentMgmp();
  document.getElementById("sendBtn").disabled = true;
  document.getElementById("resultCard").style.display = "block";
  document.getElementById("statusBox").textContent = "Mengirim tugas ke antrean VPS...";
  try {
    const res = await fetch("/api/run", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ mgmp, prompt, reset, mode: "files" })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Gagal mengirim");
    pollFileJob(data.job_id);
  } catch (e) {
    document.getElementById("statusBox").textContent = "Error: " + e.message;
    document.getElementById("sendBtn").disabled = false;
  }
}

function pollFileJob(jobId) {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    try {
      const r = await fetch("/api/job/" + jobId);
      const j = await r.json();
      if (j.status === "queued") {
        document.getElementById("statusBox").textContent = "Menunggu antrean (posisi #" + j.position + ")...";
      } else if (j.status === "running") {
        document.getElementById("statusBox").textContent = "Antigravity sedang memproses file untuk MGMP " + j.mgmp + "...";
      } else if (j.status === "done") {
        clearInterval(pollTimer);
        document.getElementById("statusBox").textContent = j.response + "\\n\\nDaftar file di bagian 2 sudah diperbarui. Silakan klik Download pada file hasil.";
        document.getElementById("sendBtn").disabled = false;
        await loadFiles();
      } else if (j.status === "error") {
        clearInterval(pollTimer);
        document.getElementById("statusBox").textContent = "Gagal: " + j.error;
        document.getElementById("sendBtn").disabled = false;
      }
    } catch (e) {}
  }, 2000);
}

document.getElementById("mgmp").addEventListener("change", loadFiles);
document.getElementById("customMgmp").addEventListener("change", loadFiles);
loadFiles();
</script>
</body>
</html>
"""


@app.route("/studio")
def studio_page():
    return render_template_string(INDEX_HTML, mgmps=DEFAULT_MGMPS)


@app.route("/files")
def files_page():
    return render_template_string(FILES_HTML, mgmps=DEFAULT_MGMPS)


@app.route("/api/run", methods=["POST"])
def api_run():
    data = request.get_json(silent=True) or {}
    mgmp = (data.get("mgmp") or "Umum").strip()
    prompt = (data.get("prompt") or "").strip()
    reset = bool(data.get("reset"))
    mode = data.get("mode") if data.get("mode") in ("files", "perangkat") else "web"
    if not prompt:
        return jsonify({"error": "Prompt tidak boleh kosong"}), 400
    job_id = str(uuid.uuid4())[:8]
    mgmp_slug = slugify(mgmp)
    jobs[job_id] = {
        "id": job_id,
        "mgmp": mgmp,
        "mgmp_slug": mgmp_slug,
        "prompt": prompt,
        "reset": reset,
        "mode": mode,
        "status": "queued",
        "created_at": time.time(),
    }
    job_queue.put(job_id)
    return jsonify({"job_id": job_id, "mgmp_slug": mgmp_slug})


@app.route("/api/job/<job_id>")
def api_job(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job tidak ditemukan"}), 404
    queued_ids = [jid for jid, j in jobs.items() if j["status"] == "queued"]
    pos = queued_ids.index(job_id) + 1 if job_id in queued_ids else 0
    return jsonify({**job, "position": pos})


@app.route("/preview/<mgmp_slug>/")
@app.route("/preview/<mgmp_slug>/<path:filename>")
def preview_file(mgmp_slug, filename="index.html"):
    ws_dir = WORKSPACES_DIR / slugify(mgmp_slug)
    if not ws_dir.exists():
        return "<h3>Belum ada hasil untuk MGMP ini. Silakan buat lewat halaman utama.</h3>", 404
    target = ws_dir / filename
    if target.is_file():
        return send_from_directory(ws_dir, filename)
    htmls = sorted([p.name for p in ws_dir.glob("*.html")])
    if htmls:
        return redirect(url_for("preview_file", mgmp_slug=mgmp_slug, filename=htmls[0]))
    files = [p.name for p in ws_dir.iterdir()]
    return f"<h3>File di workspace {mgmp_slug}:</h3><pre>{chr(10).join(files) or '(kosong)'}</pre>"


@app.route("/download/<mgmp_slug>/")
def download_html(mgmp_slug):
    slug = slugify(mgmp_slug)
    ws_dir = WORKSPACES_DIR / slug
    if not ws_dir.exists():
        return "<h3>Belum ada hasil untuk MGMP ini. Silakan buat lewat halaman utama.</h3>", 404
    target_name = resolve_html_target(ws_dir)
    if not target_name:
        return "<h3>Belum ada file HTML untuk MGMP ini.</h3>", 404
    return send_from_directory(
        ws_dir,
        target_name,
        as_attachment=True,
        download_name=f"{slug}-{target_name}",
    )


@app.route("/download-word/<mgmp_slug>/")
def download_word(mgmp_slug):
    slug = slugify(mgmp_slug)
    ws_dir = WORKSPACES_DIR / slug
    if not ws_dir.exists():
        return "<h3>Belum ada hasil untuk MGMP ini. Silakan buat lewat halaman utama.</h3>", 404
    target_name = resolve_html_target(ws_dir)
    if not target_name:
        return "<h3>Belum ada file HTML untuk dikonversi ke Word.</h3>", 404
    html_text = (ws_dir / target_name).read_text(encoding="utf-8", errors="replace")
    buf = html_to_docx_bytes(html_text, title_hint=f"Materi {slug}")
    return send_file(
        buf,
        as_attachment=True,
        download_name=f"{slug}-{Path(target_name).stem}.docx",
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


@app.route("/api/files/<mgmp_slug>")
def api_files_list(mgmp_slug):
    ws_dir = WORKSPACES_DIR / slugify(mgmp_slug)
    if not ws_dir.exists():
        return jsonify({"files": []})
    items = []
    for p in sorted(ws_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.is_file() and not p.name.startswith("."):
            items.append({"name": p.name, "size": p.stat().st_size})
    return jsonify({"files": items})


@app.route("/api/files/<mgmp_slug>/upload", methods=["POST"])
def api_files_upload(mgmp_slug):
    ws_dir = WORKSPACES_DIR / slugify(mgmp_slug)
    ws_dir.mkdir(parents=True, exist_ok=True)
    uploaded = request.files.getlist("files")
    if not uploaded:
        return jsonify({"error": "Tidak ada file yang dikirim"}), 400
    saved = []
    for f in uploaded:
        if not f or not f.filename:
            continue
        fname = safe_filename(f.filename)
        f.save(ws_dir / fname)
        saved.append(fname)
    if not saved:
        return jsonify({"error": "File tidak valid"}), 400
    return jsonify({"message": f"Berhasil mengunggah: {', '.join(saved)}", "files": saved})


@app.route("/api/files/<mgmp_slug>/download/<path:filename>")
def api_files_download(mgmp_slug, filename):
    ws_dir = (WORKSPACES_DIR / slugify(mgmp_slug)).resolve()
    target = (ws_dir / filename).resolve()
    if ws_dir not in target.parents or not target.is_file():
        return "<h3>File tidak ditemukan.</h3>", 404
    return send_from_directory(ws_dir, target.name, as_attachment=True, download_name=target.name)


@app.route("/api/files/<mgmp_slug>/delete/<path:filename>", methods=["DELETE"])
def api_files_delete(mgmp_slug, filename):
    ws_dir = (WORKSPACES_DIR / slugify(mgmp_slug)).resolve()
    target = (ws_dir / filename).resolve()
    if ws_dir not in target.parents or not target.is_file():
        return jsonify({"error": "File tidak ditemukan"}), 404
    target.unlink(missing_ok=True)
    return jsonify({"message": "File dihapus"})


TP_HTML = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tujuan Pembelajaran &amp; Indikator — Pelatihan AI</title>
<style>
  body { margin:0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background:#f4f7fb; color:#1e293b; }
  header { background:linear-gradient(135deg,#1e40af,#1d4ed8); color:#fff; padding:16px; }
  header h1 { margin:0; font-size:1.2rem; }
  header p { margin:4px 0 0; font-size:0.85rem; opacity:0.9; }
  .top-links { display:flex; gap:12px; flex-wrap:wrap; margin-top:8px; font-size:0.85rem; }
  .top-links a { color:#fff; text-decoration:underline; }
  .wrap { max-width:760px; margin:16px auto; padding:0 12px 48px; }
  .card { background:#fff; border:1px solid #e2e8f0; border-radius:12px; padding:16px; margin-bottom:14px; }
  .badge { display:inline-block; background:#dbeafe; color:#1e40af; font-weight:700; font-size:0.8rem; padding:4px 10px; border-radius:999px; margin-bottom:8px; }
  h2 { margin:4px 0 8px; font-size:1.05rem; }
  ul { margin:6px 0 0; padding-left:20px; }
  li { margin-bottom:6px; line-height:1.45; }
  .nav-btns { display:flex; gap:8px; flex-wrap:wrap; margin-top:12px; }
  .btn { background:#1a73e8; color:#fff; border-radius:8px; padding:10px 14px; font-size:0.9rem; font-weight:600; text-decoration:none; display:inline-block; }
  .btn-sec { background:#eef2f6; color:#1e293b; }
</style>
</head>
<body>
<header>
  <h1>Tujuan Pembelajaran &amp; Indikator (IKTP)</h1>
  <p>Pelatihan Literasi Pembelajaran Digital: Penggunaan AI dalam Pembelajaran</p>
  {{ nav_bar('pelatihan')|safe }}
</header>
<div class="wrap">
  {{ training_nav('tp')|safe }}
  <div class="card">
    <span class="badge">Sesi 1 &bull; 08.00 – 09.00 WIB</span>
    <h2>Pemanfaatan AI dalam Pembelajaran</h2>
    <p><strong>Tujuan Pembelajaran (TP 1):</strong> Peserta mampu memahami konsep pemanfaatan AI generatif dan <em>agentic AI</em> secara etis dan efektif, serta menerapkannya untuk membantu tugas pembelajaran dan pengolahan file administrasi guru.</p>
    <strong>Indikator Ketercapaian (IKTP 1):</strong>
    <ul>
      <li>Peserta mampu membedakan cara kerja <em>AI chat biasa</em> (sekadar menjawab teks) dengan <em>agentic AI</em> (mampu membuat halaman web serta mengolah file Excel/Word/PDF langsung di workspace).</li>
      <li>Peserta mampu menyusun <em>prompt</em> yang jelas dan terstruktur (konteks mapel, jenjang/fase, tujuan, dan format hasil).</li>
      <li>Peserta mampu menggunakan fitur <strong>Operasi File</strong> (upload file sumber, memberi perintah pengolahan, dan mengunduh hasil) serta menerapkan verifikasi akurasi &amp; privasi data siswa.</li>
    </ul>
  </div>

  <div class="card">
    <span class="badge">Sesi 2 &bull; 09.00 – 10.00 WIB</span>
    <h2>Pembuatan Evaluasi Pembelajaran Menggunakan AI</h2>
    <p><strong>Tujuan Pembelajaran (TP 2):</strong> Peserta mampu merancang dan menghasilkan perangkat evaluasi pembelajaran (soal HOTS, kisi-kisi, LKPD digital, dan kuis web interaktif) sesuai karakteristik mata pelajaran MGMP masing-masing menggunakan Antigravity Studio Guru.</p>
    <strong>Indikator Ketercapaian (IKTP 2):</strong>
    <ul>
      <li>Peserta mampu memilih workspace MGMP dan menghasilkan media/evaluasi pembelajaran berbasis web (<code>.html</code>) dari HP atau laptop.</li>
      <li>Peserta mampu melakukan iterasi/revisi <em>prompt</em> untuk menyempurnakan instrumen evaluasi (menambah pembahasan, timer, atau menyesuaikan tingkat kognitif HOTS).</li>
      <li>Peserta mampu mengunduh hasil evaluasi baik dalam format <strong>HTML interaktif</strong> (untuk siswa) maupun <strong>Word (.docx)</strong> (untuk dokumentasi/cetak).</li>
    </ul>
  </div>

  <div class="card">
    <span class="badge">Sesi 3 &bull; 10.30 – 11.30 WIB</span>
    <h2>Unjuk Kerja Peserta (Presentasi Hasil)</h2>
    <p><strong>Tujuan Pembelajaran (TP 3):</strong> Peserta mampu mempresentasikan, menguji coba (<em>live try-out</em>), serta merefleksikan kelayakan produk evaluasi pembelajaran berbasis AI yang telah dibuat oleh kelompok MGMP.</p>
    <strong>Indikator Ketercapaian (IKTP 3):</strong>
    <ul>
      <li>Peserta mampu menayangkan dan mendemonstrasikan kuis/evaluasi interaktif karya MGMP melalui tautan <em>preview</em> di HP/layar presentasi.</li>
      <li>Peserta mampu memverifikasi ketepatan isi materi, kunci jawaban, dan tampilan evaluasi sebelum digunakan di kelas.</li>
      <li>Peserta mampu memberikan umpan balik konstruktif terhadap karya MGMP lain dan merencanakan penerapannya di kelas.</li>
    </ul>
    <div class="nav-btns">
      <a href="/pretest" class="btn" style="background:#d97706;">Mulai Pre-Test &rarr;</a>
      <a href="/modul" class="btn btn-sec">Buka Modul Teori &amp; Praktik</a>
      <a href="/studio" class="btn">Buka Studio Kuis</a>
      <a href="/files" class="btn" style="background:#0f766e;">Buka Operasi File</a>
    </div>
  </div>
</div>
</body>
</html>
"""

MODUL_HTML = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Modul Teoretis &amp; Praktik — Pelatihan AI</title>
<style>
  body { margin:0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background:#f4f7fb; color:#1e293b; }
  header { background:linear-gradient(135deg,#0369a1,#0284c7); color:#fff; padding:16px; }
  header h1 { margin:0; font-size:1.2rem; }
  header p { margin:4px 0 0; font-size:0.85rem; opacity:0.9; }
  .top-links { display:flex; gap:12px; flex-wrap:wrap; margin-top:8px; font-size:0.85rem; }
  .top-links a { color:#fff; text-decoration:underline; }
  .wrap { max-width:760px; margin:16px auto; padding:0 12px 48px; }
  .card { background:#fff; border:1px solid #e2e8f0; border-radius:12px; padding:16px; margin-bottom:14px; }
  .tag { display:inline-block; background:#e0f2fe; color:#0369a1; font-weight:700; font-size:0.78rem; padding:4px 10px; border-radius:999px; margin-bottom:6px; }
  h2 { margin:4px 0 8px; font-size:1.05rem; }
  h3 { margin:12px 0 6px; font-size:0.95rem; color:#0f172a; }
  ol, ul { margin:6px 0; padding-left:20px; }
  li { margin-bottom:6px; line-height:1.5; }
  .prompt-box { background:#f8fafc; border-left:4px solid #0284c7; padding:10px 12px; border-radius:6px; font-size:0.88rem; margin:8px 0; }
  .btn { background:#1a73e8; color:#fff; border-radius:8px; padding:10px 14px; font-size:0.9rem; font-weight:600; text-decoration:none; display:inline-block; margin-top:6px; }
  .btn-ok { background:#0f9d58; }
</style>
</head>
<body>
<header>
  <h1>Modul Teoretis &amp; Praktik</h1>
  <p>Panduan Konseptual &amp; Praktik Penggunaan AI dalam Pembelajaran</p>
  {{ nav_bar('pelatihan')|safe }}
</header>
<div class="wrap">
  {{ training_nav('modul')|safe }}
  <div class="card" style="background:#f0f9ff;border-color:#bae6fd;">
    <span class="tag">Slide Materi Presentasi</span>
    <h2>Slide Presentasi: Agentic AI, Permendikdasmen 13/2025 &amp; PPA 2025</h2>
    <p style="margin:6px 0 10px;font-size:0.92rem;">Akses atau unduh materi presentasi lengkap dalam format PowerPoint (<code>.pptx</code>) atau PDF untuk dipelajari kembali.</p>
    <div style="display:flex;gap:8px;flex-wrap:wrap;">
      <a href="https://docs.google.com/presentation/d/1qgvHKT1Vd70b3S8U0nqq6LBX0NgRh0LgXwnY2roYrFA/edit" target="_blank" class="btn">Buka Google Slides</a>
      <a href="https://docs.google.com/presentation/d/1qgvHKT1Vd70b3S8U0nqq6LBX0NgRh0LgXwnY2roYrFA/export/pptx" class="btn btn-ok">Download PPTX</a>
      <a href="https://docs.google.com/presentation/d/1qgvHKT1Vd70b3S8U0nqq6LBX0NgRh0LgXwnY2roYrFA/export/pdf" class="btn" style="background:#0f172a;">Download PDF</a>
    </div>
  </div>
  <div class="card">
    <span class="tag">Rundown 08.00 – 09.00 WIB</span>
    <h2>Bagian 1: Pemanfaatan AI dalam Pembelajaran (Teori &amp; Operasi File)</h2>
    <h3>A. Konsep Teoretis</h3>
    <ul>
      <li><strong>AI Chat Biasa vs Agentic AI:</strong> AI chat biasa hanya menghasilkan teks di layar. <em>Agentic AI</em> (seperti Antigravity) dapat merencanakan langkah, menulis kode/skrip, membaca &amp; memodifikasi file Excel/Word/PDF, serta membuat aplikasi web utuh di dalam folder kerja (<em>workspace</em>).</li>
      <li><strong>Formula Prompt Efektif (P-K-T-F):</strong> Sertakan <strong>Peran/Mapel</strong>, <strong>Konteks (Fase/Kelas/Materi)</strong>, <strong>Tugas Spesifik</strong>, dan <strong>Format Output</strong>.</li>
      <li><strong>Etika &amp; Verifikasi:</strong> AI berperan sebagai asisten. Guru tetap wajib memeriksa kebenaran konsep, kunci jawaban, serta tidak mengunggah data sensitif yang melanggar privasi siswa.</li>
    </ul>
    <h3>B. Praktik Operasi File dari HP</h3>
    <ol>
      <li>Buka menu <a href="/files">Operasi File (/files)</a> dan pilih Kelompok MGMP Anda.</li>
      <li>Unggah file Excel nilai atau file PDF materi dari penyimpanan HP.</li>
      <li>Klik salah satu template perintah (misal <em>Gabung Nilai Excel</em> atau <em>Buat Soal Word dari PDF</em>) atau tulis perintah sendiri, lalu tekan <strong>Proses File dengan Antigravity</strong>.</li>
      <li>Setelah selesai, unduh file hasilnya (<code>.xlsx</code> / <code>.docx</code>) langsung ke HP.</li>
    </ol>
    <a href="/files" class="btn">Coba Halaman Operasi File &rarr;</a>
  </div>

  <div class="card">
    <span class="tag">Rundown 09.00 – 10.00 WIB</span>
    <h2>Bagian 2: Pembuatan Evaluasi Pembelajaran Menggunakan AI</h2>
    <h3>A. Konsep Teoretis</h3>
    <ul>
      <li><strong>Evaluasi Berbasis HOTS:</strong> Soal tidak sekadar hafalan (C1–C2), melainkan analisis, evaluasi, atau pemecahan masalah kontekstual (C4–C6) disertai kisi-kisi dan pembahasan.</li>
      <li><strong>Iterasi Bertahap:</strong> Jika hasil pertama belum sempurna, guru tidak perlu mengulang dari nol—cukup kirimkan perintah revisi di workspace yang sama.</li>
    </ul>
    <h3>B. Praktik Membuat Kuis Interaktif &amp; Dokumen Word</h3>
    <ol>
      <li>Buka halaman <a href="/studio">Studio Kuis &amp; Media Ajar (/studio)</a>.</li>
      <li>Pilih Kelompok MGMP (atau ketik nama mapel/guru).</li>
      <li>Gunakan template <strong>Kuis Interaktif</strong> atau tulis prompt seperti contoh berikut:</li>
    </ol>
    <div class="prompt-box">
      "Buatkan web kuis interaktif pilihan ganda 5 soal HOTS untuk mata pelajaran [Mapel] Kelas [X/XI/XII] materi [Topik], lengkap dengan kolom nama siswa, timer 10 menit, skor otomatis, dan pembahasan setiap jawaban."
    </div>
    <ol start="4">
      <li>Klik <strong>Kirim ke Antigravity</strong> dan tunggu 20–60 detik.</li>
      <li>Klik <strong>Buka Hasil di HP Sekarang</strong> untuk menguji kuisnya, lalu gunakan <strong>Download HTML</strong> (untuk dibagikan ke siswa) atau <strong>Download Word (.docx)</strong> (untuk arsip/cetak).</li>
    </ol>
    <a href="/studio" class="btn btn-ok">Buka Studio Kuis Sekarang &rarr;</a>
  </div>

  <div class="card">
    <span class="tag">Rundown 10.30 – 11.30 WIB</span>
    <h2>Bagian 3: Unjuk Kerja Peserta &amp; Live Try-Out</h2>
    <ul>
      <li><strong>Presentasi MGMP:</strong> Setiap perwakilan MGMP membuka tautan <em>preview</em> hasil karya kuis/LKPD/media ajarnya.</li>
      <li><strong>Uji Coba &amp; Verifikasi:</strong> Peserta lain mencoba mengerjakan kuis secara langsung dari HP dan mengecek ketepatan konsep, keterbacaan di layar HP, serta kunci jawabannya.</li>
      <li><strong>Refleksi &amp; Post-Test:</strong> Setelah sesi unjuk kerja selesai, seluruh peserta mengerjakan <strong>Post-Test</strong> untuk mengukur peningkatan pemahaman.</li>
    </ul>
    <a href="/posttest" class="btn">Lanjut ke Post-Test &rarr;</a>
  </div>
</div>
</body>
</html>
"""

TEST_HTML = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }} — Pelatihan AI</title>
<style>
  body { margin:0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background:#f4f7fb; color:#1e293b; }
  header { background:linear-gradient(135deg, {{ header_grad }}); color:#fff; padding:16px; }
  header h1 { margin:0; font-size:1.2rem; }
  header p { margin:4px 0 0; font-size:0.85rem; opacity:0.9; }
  .top-links { display:flex; gap:12px; flex-wrap:wrap; margin-top:8px; font-size:0.85rem; }
  .top-links a { color:#fff; text-decoration:underline; }
  .wrap { max-width:760px; margin:16px auto; padding:0 12px 48px; }
  .card { background:#fff; border:1px solid #e2e8f0; border-radius:12px; padding:16px; margin-bottom:14px; }
  label.fld { display:block; font-weight:600; margin:10px 0 4px; font-size:0.92rem; }
  input[type=text], select { width:100%; padding:10px 12px; border:1px solid #cbd5e1; border-radius:8px; font-size:0.98rem; box-sizing:border-box; background:#fff; }
  .q-card { background:#fff; border:1px solid #e2e8f0; border-radius:12px; padding:16px; margin-bottom:12px; }
  .q-title { font-weight:600; margin-bottom:10px; line-height:1.45; }
  .opt { display:flex; align-items:flex-start; gap:8px; padding:8px 10px; border:1px solid #e2e8f0; border-radius:8px; margin-bottom:6px; cursor:pointer; font-size:0.92rem; }
  .opt:hover { background:#f8fafc; }
  .btn { background:#1a73e8; color:#fff; border:none; border-radius:8px; padding:12px 18px; font-size:1rem; font-weight:600; cursor:pointer; text-decoration:none; display:inline-block; }
  .score-box { background:#ecfdf5; border:1px solid #6ee7b7; border-radius:12px; padding:16px; margin-bottom:14px; }
  .rev-ok { border-left:4px solid #10b981; }
  .rev-no { border-left:4px solid #ef4444; }
</style>
</head>
<body>
<header>
  <h1>{{ title }}</h1>
  <p>Pelatihan Literasi Pembelajaran Digital — Penggunaan AI</p>
  {{ nav_bar('pelatihan')|safe }}
</header>
<div class="wrap">
  {{ training_nav(test_type)|safe }}
{% if result %}
  <div class="score-box">
    <h2 style="margin:0 0 6px;color:#065f46;">Hasil {{ title }} Tersimpan</h2>
    <p style="margin:4px 0;"><strong>Nama:</strong> {{ result.nama_lengkap }} &bull; <strong>NIP:</strong> {{ result.nip }}</p>
    <p style="margin:4px 0;"><strong>Unit Kerja:</strong> {{ result.unit_kerja }} &bull; <strong>Mapel:</strong> {{ result.mata_pelajaran }}</p>
    <p style="margin:8px 0 0;font-size:1.15rem;"><strong>Skor Anda: {{ "%.0f"|format(result.score) }}</strong> ({{ result.correct_count }} benar dari {{ result.total_questions }} soal)</p>
  </div>
  {% for item in result.review %}
  <div class="q-card {{ 'rev-ok' if item.is_correct else 'rev-no' }}">
    <div class="q-title">{{ loop.index }}. {{ item.q }}</div>
    <p style="margin:4px 0;font-size:0.9rem;">Jawaban Anda: <strong>{{ item.chosen_text }}</strong> {{ '✅' if item.is_correct else '❌' }}</p>
    {% if not item.is_correct %}
    <p style="margin:4px 0;font-size:0.9rem;color:#047857;">Kunci Jawaban: <strong>{{ item.correct_text }}</strong></p>
    {% endif %}
    <p style="margin:6px 0 0;font-size:0.86rem;color:#475569;"><em>Pembahasan: {{ item.exp }}</em></p>
  </div>
  {% endfor %}
  <div style="display:flex;gap:8px;flex-wrap:wrap;">
    <a href="/modul" class="btn">Lanjut ke Modul Teori &amp; Praktik</a>
    <a href="/studio" class="btn" style="background:#0f9d58;">Buka Studio Kuis</a>
  </div>
{% else %}
  <form method="post">
    <div class="card">
      <h2 style="margin:0 0 6px;font-size:1.05rem;">Identitas Peserta</h2>
      <label class="fld" for="unit_kerja">Unit Kerja *</label>
      <input type="text" id="unit_kerja" name="unit_kerja" placeholder="Contoh: SMA Negeri 1 ..." required>

      <label class="fld" for="nama_lengkap">Nama Lengkap (beserta gelar) *</label>
      <input type="text" id="nama_lengkap" name="nama_lengkap" placeholder="Contoh: Budi Santoso, S.Pd." required>

      <label class="fld" for="nip">NIP (bisa diisi, atau isi '-' jika non-ASN)</label>
      <input type="text" id="nip" name="nip" placeholder="Contoh: 198501012010011001">

      <label class="fld" for="mata_pelajaran">Mata Pelajaran *</label>
      <select id="mata_pelajaran" name="mata_pelajaran">
        {% for m in mgmps %}
        <option value="{{ m }}">{{ m }}</option>
        {% endfor %}
        <option value="Lainnya">Lainnya (ketik di bawah)</option>
      </select>
      <input type="text" name="mata_pelajaran_custom" placeholder="Jika memilih Lainnya atau ingin spesifikasi mapel (opsional)" style="margin-top:6px;">
    </div>

    {% for q in questions %}
    {% set q_idx = loop.index0 %}
    <div class="q-card">
      <div class="q-title">{{ loop.index }}. {{ q.q }}</div>
      {% for opt in q.opts %}
      <label class="opt">
        <input type="radio" name="q{{ q_idx }}" value="{{ loop.index0 }}" required>
        <span>{{ opt }}</span>
      </label>
      {% endfor %}
    </div>
    {% endfor %}

    <button type="submit" class="btn">Kirim Jawaban {{ title }}</button>
  </form>
{% endif %}
</div>
</body>
</html>
"""


PERANGKAT_HTML = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Generator Perangkat Ajar — Pelatihan AI</title>
<style>
  :root { --bg:#f4f7fb; --card:#ffffff; --primary:#6d28d9; --text:#1e293b; --muted:#64748b; --border:#e2e8f0; --ok:#0f9d58; }
  * { box-sizing: border-box; }
  body { margin:0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background:var(--bg); color:var(--text); }
  header { background:linear-gradient(135deg,#5b21b6,#7c3aed); color:#fff; padding:16px; }
  header h1 { margin:0; font-size:1.2rem; }
  header p { margin:4px 0 0; font-size:0.85rem; opacity:0.9; }
  .top-links { display:flex; gap:12px; flex-wrap:wrap; margin-top:8px; font-size:0.85rem; }
  .top-links a { color:#fff; text-decoration:underline; }
  .wrap { max-width:960px; margin:16px auto; padding:0 12px 48px; }
  .tabs { display:flex; gap:6px; flex-wrap:wrap; margin-bottom:14px; }
  .tab-btn { background:#ede9fe; color:#5b21b6; border:1px solid #c4b5fd; border-radius:999px; padding:9px 14px; font-size:0.88rem; font-weight:600; cursor:pointer; }
  .tab-btn.active { background:#6d28d9; color:#fff; border-color:#6d28d9; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px; margin-bottom:14px; }
  .grid2 { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
  @media (max-width:640px) { .grid2 { grid-template-columns:1fr; } }
  label.fld { display:block; font-weight:600; margin:8px 0 4px; font-size:0.86rem; }
  input[type=text], select, textarea { width:100%; padding:9px 11px; border:1px solid #cbd5e1; border-radius:8px; font-size:0.95rem; font-family:inherit; background:#fff; }
  textarea { min-height:76px; resize:vertical; }
  .kur-row { display:flex; gap:8px; margin-top:4px; }
  .kur-btn { flex:1; padding:9px; border-radius:8px; border:1px solid #cbd5e1; background:#fff; font-weight:600; cursor:pointer; }
  .kur-btn.active { background:#ede9fe; border-color:#6d28d9; color:#5b21b6; }
  .dims { display:flex; gap:6px; flex-wrap:wrap; margin-top:6px; }
  .dim-chip { border:1px solid #cbd5e1; border-radius:8px; padding:6px 10px; font-size:0.82rem; background:#fff; cursor:pointer; }
  .dim-chip.active { background:#6d28d9; color:#fff; border-color:#6d28d9; }
  .row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-top:12px; }
  .btn { background:#6d28d9; color:#fff; border:none; border-radius:8px; padding:11px 16px; font-size:0.95rem; font-weight:600; cursor:pointer; text-decoration:none; display:inline-block; }
  .btn:disabled { opacity:0.6; cursor:not-allowed; }
  .btn-ok { background:#0f9d58; }
  .btn-sec { background:#eef2f6; color:var(--text); }
  .doc-preview { background:#fff; border:1px solid #cbd5e1; border-radius:8px; padding:22px; line-height:1.55; font-size:0.94rem; }
  .doc-preview h1, .doc-preview h2, .doc-preview h3 { color:#0f172a; margin:14px 0 6px; }
  .doc-preview table { width:100%; border-collapse:collapse; margin:10px 0; }
  .doc-preview th, .doc-preview td { border:1px solid #94a3b8; padding:6px 8px; text-align:left; vertical-align:top; }
  .doc-preview th { background:#f1f5f9; }
  .status-msg { margin-top:10px; padding:10px; border-radius:8px; background:#f8fafc; border:1px solid var(--border); font-size:0.88rem; display:none; }
  @media print {
    header, .no-print { display:none !important; }
    body { background:#fff; }
    .wrap { max-width:none; margin:0; padding:0; }
    .card { border:none; padding:0; }
    .doc-preview { border:none; padding:0; }
  }
</style>
</head>
<body>
<header>
  <h1>Generator Media &amp; Perangkat Ajar</h1>
  <p>Modul Ajar / RPP &bull; LKPD &bull; Materi Ajar &bull; Asesmen &amp; Rubrik</p>
  {{ nav_bar('perangkat')|safe }}
</header>
<div class="wrap">
  <div class="tabs no-print">
    <button type="button" class="tab-btn active" onclick="setType('rpp', this)">1. Modul Ajar / RPP</button>
    <button type="button" class="tab-btn" onclick="setType('lkpd', this)">2. LKPD Generator</button>
    <button type="button" class="tab-btn" onclick="setType('materi', this)">3. Materi Ajar</button>
    <button type="button" class="tab-btn" onclick="setType('asesmen', this)">4. Asesmen &amp; Rubrik</button>
  </div>

  <div class="card no-print">
    <label class="fld">Jenis Kurikulum</label>
    <div class="kur-row">
      <button type="button" id="kurMerdeka" class="kur-btn active" onclick="setKur('Kurikulum Merdeka')">Kurikulum Merdeka</button>
      <button type="button" id="kurCinta" class="kur-btn" onclick="setKur('Berbasis Cinta')">Berbasis Cinta</button>
    </div>

    <div class="grid2">
      <div>
        <label class="fld" for="sekolah">Nama Sekolah</label>
        <input type="text" id="sekolah" placeholder="Nama sekolah Anda">
      </div>
      <div>
        <label class="fld" for="kota">Kota / Kabupaten</label>
        <input type="text" id="kota" placeholder="Nama kota / kabupaten">
      </div>
      <div>
        <label class="fld" for="kepsek">Nama Kepala Sekolah</label>
        <input type="text" id="kepsek" placeholder="Nama lengkap &amp; gelar">
      </div>
      <div>
        <label class="fld" for="nipKepsek">NIP Kepala Sekolah</label>
        <input type="text" id="nipKepsek" placeholder="Opsional">
      </div>
      <div>
        <label class="fld" for="guru">Nama Guru</label>
        <input type="text" id="guru" placeholder="Nama lengkap &amp; gelar">
      </div>
      <div>
        <label class="fld" for="nipGuru">NIP Guru</label>
        <input type="text" id="nipGuru" placeholder="Opsional">
      </div>
      <div>
        <label class="fld" for="mapel">Mata Pelajaran</label>
        <select id="mapel">
          {% for m in mgmps %}
          <option value="{{ m }}">{{ m }}</option>
          {% endfor %}
        </select>
      </div>
      <div>
        <label class="fld" for="kelas">Kelas / Fase</label>
        <div style="display:flex;gap:6px;">
          <select id="kelas"><option>X</option><option>XI</option><option>XII</option></select>
          <select id="fase"><option>E</option><option>F</option></select>
        </div>
      </div>
      <div>
        <label class="fld" for="semester">Semester / Tahun Pelajaran</label>
        <div style="display:flex;gap:6px;">
          <select id="semester"><option>Ganjil</option><option>Genap</option></select>
          <input type="text" id="tahun" value="2026/2027">
        </div>
      </div>
      <div>
        <label class="fld" for="alokasi">Alokasi Waktu &amp; Tanggal</label>
        <div style="display:flex;gap:6px;">
          <input type="text" id="alokasi" value="2 x 45 Menit">
          <input type="text" id="tanggal" value="7 Desember 2026">
        </div>
      </div>
    </div>

    <label class="fld" for="model">Model Pembelajaran</label>
    <select id="model">
      <option value="Problem Based Learning (PBL)">Problem Based Learning (PBL)</option>
      <option value="Project Based Learning (PjBL)">Project Based Learning (PjBL)</option>
      <option value="Discovery Learning">Discovery Learning</option>
      <option value="Inquiry Learning">Inquiry Learning</option>
    </select>

    <label class="fld" for="sarpras">Sarana, Prasarana &amp; Media Digital</label>
    <input type="text" id="sarpras" value="Proyektor/LCD, HP Android/Laptop, LKPD Digital, Kuis Interaktif">

    <label class="fld" for="materi">Materi Pokok</label>
    <input type="text" id="materi" placeholder="Contoh: Hukum Newton tentang Gerak / Teks Eksposisi / Statistika">

    <label class="fld" for="tp">Tujuan Pembelajaran</label>
    <textarea id="tp" placeholder="Contoh: Peserta didik mampu menganalisis konsep dan menerapkannya dalam pemecahan masalah kontekstual."></textarea>

    <label class="fld" for="bermakna">Pemahaman Bermakna (Meaningful Concept)</label>
    <input type="text" id="bermakna" placeholder="Contoh: Konsep ini membantu siswa memecahkan persoalan nyata di kehidupan sehari-hari.">

    <label class="fld" for="pemantik">Pertanyaan Pemantik (Driving Questions)</label>
    <input type="text" id="pemantik" placeholder="Contoh: Mengapa fenomena tersebut terjadi dan bagaimana kita mengukurnya secara ilmiah?">

    <label class="fld">Dimensi Profil Lulusan</label>
    <div class="dims" id="dimsBox">
      <button type="button" class="dim-chip active" onclick="toggleDim(this)">Keimanan &amp; Ketakwaan</button>
      <button type="button" class="dim-chip" onclick="toggleDim(this)">Kewargaan</button>
      <button type="button" class="dim-chip active" onclick="toggleDim(this)">Penalaran Kritis</button>
      <button type="button" class="dim-chip active" onclick="toggleDim(this)">Kreativitas</button>
      <button type="button" class="dim-chip" onclick="toggleDim(this)">Kolaborasi</button>
      <button type="button" class="dim-chip" onclick="toggleDim(this)">Kemandirian</button>
      <button type="button" class="dim-chip" onclick="toggleDim(this)">Kesehatan</button>
      <button type="button" class="dim-chip" onclick="toggleDim(this)">Komunikasi</button>
    </div>

    <div class="row">
      <button type="button" class="btn btn-ok" onclick="generateTemplate()">Buat Cepat (Template Instan)</button>
      <button type="button" id="aiBtn" class="btn" onclick="generateWithAI()">Buat Lengkap dengan AI (Antigravity)</button>
    </div>
    <div id="statusMsg" class="status-msg"></div>
  </div>

  <div class="card" id="previewCard">
    <div class="row no-print" style="margin-top:0;margin-bottom:12px;justify-content:space-between;">
      <strong id="previewTitle">Preview Dokumen</strong>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button type="button" class="btn btn-sec" onclick="exportWord()">Export Word (.docx)</button>
        <button type="button" class="btn btn-sec" onclick="window.print()">Cetak / PDF</button>
      </div>
    </div>
    <div id="previewDoc" class="doc-preview">
      <p style="color:#64748b;">Silakan lengkapi formulir di atas lalu klik <strong>Buat Cepat (Template Instan)</strong> atau <strong>Buat Lengkap dengan AI</strong>.</p>
    </div>
  </div>
</div>

<script>
let docType = "rpp";
let kurikulum = "Kurikulum Merdeka";
const TYPE_LABELS = {
  rpp: "RENCANA PEMBELAJARAN MENDALAM (MODUL AJAR / RPP)",
  lkpd: "LEMBAR KERJA PESERTA DIDIK (LKPD) BERDIFERENSIASI",
  materi: "BAHAN BACAAN & MATERI AJAR BERJENJANG",
  asesmen: "RENCANA ASESMEN & RUBRIK PENILAIAN (PPA 2025)"
};
const SINTAKS = {
  "Problem Based Learning (PBL)": [
    "Orientasi peserta didik pada masalah kontekstual",
    "Mengorganisasikan peserta didik untuk belajar dalam kelompok",
    "Membimbing penyelidikan individu maupun kelompok",
    "Mengembangkan dan menyajikan hasil karya",
    "Menganalisis dan mengevaluasi proses pemecahan masalah"
  ],
  "Project Based Learning (PjBL)": [
    "Penentuan pertanyaan mendasar (Start with the Essential Question)",
    "Mendesain perencanaan proyek",
    "Menyusun jadwal pelaksanaan proyek",
    "Memonitor peserta didik dan kemajuan proyek",
    "Menguji hasil dan mengevaluasi pengalaman"
  ],
  "Discovery Learning": [
    "Pemberian rangsangan (Stimulation)",
    "Pernyataan/identifikasi masalah (Problem Statement)",
    "Pengumpulan data (Data Collection)",
    "Pengolahan data (Data Processing)",
    "Pembuktian (Verification) dan Menarik simpulan (Generalization)"
  ],
  "Inquiry Learning": [
    "Orientasi masalah dan fenomena",
    "Merumuskan pertanyaan dan hipotesis",
    "Mengumpulkan dan menguji data/informasi",
    "Merumuskan penjelasan/kesimpulan",
    "Refleksi proses inkuiri"
  ]
};

function setType(t, btn) {
  docType = t;
  document.querySelectorAll(".tab-btn").forEach(b => b.classList.remove("active"));
  btn.classList.add("active");
}
function setKur(k) {
  kurikulum = k;
  document.getElementById("kurMerdeka").classList.toggle("active", k === "Kurikulum Merdeka");
  document.getElementById("kurCinta").classList.toggle("active", k === "Berbasis Cinta");
}
function toggleDim(btn) { btn.classList.toggle("active"); }
function getForm() {
  const dims = Array.from(document.querySelectorAll(".dim-chip.active")).map(b => b.textContent.trim());
  return {
    sekolah: document.getElementById("sekolah").value.trim() || "Satuan Pendidikan",
    kota: document.getElementById("kota").value.trim() || "Indonesia",
    kepsek: document.getElementById("kepsek").value.trim() || "-",
    nipKepsek: document.getElementById("nipKepsek").value.trim() || "-",
    guru: document.getElementById("guru").value.trim() || "Guru Mata Pelajaran",
    nipGuru: document.getElementById("nipGuru").value.trim() || "-",
    mapel: document.getElementById("mapel").value,
    kelas: document.getElementById("kelas").value,
    fase: document.getElementById("fase").value,
    semester: document.getElementById("semester").value,
    tahun: document.getElementById("tahun").value.trim() || "2026/2027",
    alokasi: document.getElementById("alokasi").value.trim() || "2 x 45 Menit",
    tanggal: document.getElementById("tanggal").value.trim() || "-",
    model: document.getElementById("model").value,
    sarpras: document.getElementById("sarpras").value.trim() || "Proyektor/LCD, HP Android/Laptop, Bahan Bacaan Digital",
    materi: document.getElementById("materi").value.trim() || "Materi Pembelajaran",
    tp: document.getElementById("tp").value.trim() || "Peserta didik mampu memahami dan menerapkan konsep materi secara kritis dan kreatif.",
    bermakna: document.getElementById("bermakna").value.trim() || "Penguasaan konsep materi membantu peserta didik bernalar kritis dan memecahkan masalah kontekstual.",
    pemantik: document.getElementById("pemantik").value.trim() || "Bagaimana konsep materi ini bekerja dalam kehidupan nyata di sekitar kita?",
    dims: dims.length ? dims.join(", ") : "Penalaran Kritis, Kreativitas"
  };
}

function headerTableHtml(d) {
  return `
    <h2 style="text-align:center;margin-top:0;">${TYPE_LABELS[docType]}</h2>
    <p style="text-align:center;margin-top:0;"><strong>${d.sekolah}</strong> &bull; ${kurikulum} (Permendikdasmen No. 13/2025 &amp; PPA 2025)</p>
    <table>
      <tr><th>Mata Pelajaran</th><td>${d.mapel}</td><th>Kelas / Fase</th><td>${d.kelas} / Fase ${d.fase}</td></tr>
      <tr><th>Semester / Tahun</th><td>${d.semester} / ${d.tahun}</td><th>Alokasi Waktu</th><td>${d.alokasi}</td></tr>
      <tr><th>Materi Pokok</th><td>${d.materi}</td><th>Model Pembelajaran</th><td>${d.model}</td></tr>
      <tr><th>Sarana &amp; Media Digital</th><td colspan="3">${d.sarpras}</td></tr>
      <tr><th>8 Dimensi Profil Lulusan</th><td colspan="3">${d.dims}</td></tr>
    </table>
    <p><strong>Tujuan Pembelajaran (TP):</strong> ${d.tp}</p>
    <p><strong>Pemahaman Bermakna:</strong> ${d.bermakna}</p>
    <p><strong>Pertanyaan Pemantik:</strong> ${d.pemantik}</p>
  `;
}

function signHtml(d) {
  return `
    <table style="margin-top:24px;">
      <tr>
        <td style="width:50%;border:none;">Mengetahui,<br>Kepala ${d.sekolah}<br><br><br><br><strong>${d.kepsek}</strong><br>NIP. ${d.nipKepsek}</td>
        <td style="width:50%;border:none;">${d.kota}, ${d.tanggal}<br>Guru Mata Pelajaran<br><br><br><br><strong>${d.guru}</strong><br>NIP. ${d.nipGuru}</td>
      </tr>
    </table>
  `;
}

function generateTemplate() {
  const d = getForm();
  let body = headerTableHtml(d);
  if (docType === "rpp") {
    const steps = SINTAKS[d.model] || SINTAKS["Problem Based Learning (PBL)"];
    body += `
      <h3>A. Prinsip Pembelajaran Mendalam (Deep Learning)</h3>
      <ul>
        <li><strong>Berkesadaran (Mindful):</strong> Peserta didik menyadari tujuan belajar, mengatur strategi berpikirnya, dan merefleksikan pemahamannya secara mandiri.</li>
        <li><strong>Bermakna (Meaningful):</strong> Materi <strong>${d.materi}</strong> dikaitkan langsung dengan persoalan otentik dan konteks nyata kehidupan peserta didik.</li>
        <li><strong>Menggembirakan (Joyful):</strong> Suasana kelas inklusif, aman secara emosional, bebas dari rasa takut salah, berlandaskan semangat <em>Saling Memuliakan</em> &amp; <em>Sistem Among</em> (Asah, Asih, Asuh).</li>
      </ul>
      <h3>B. Langkah Kegiatan Pembelajaran (Siklus Memahami – Mengaplikasi – Merefleksi)</h3>
      <p><strong>1. Pendahuluan &amp; Asesmen Diagnostik Awal (15 Menit)</strong></p>
      <ul>
        <li>Salam, doa, apersepsi kontekstual, dan penyampaian pertanyaan pemantik: <em>"${d.pemantik}"</em>.</li>
        <li><strong>Asesmen Awal (Diagnostik):</strong> Tanya jawab singkat / kuis cepat untuk memetakan kesiapan belajar peserta didik.</li>
      </ul>
      <p><strong>2. Kegiatan Inti — Integrasi ${d.model} &amp; Siklus Deep Learning</strong></p>
      <ul>
        <li><strong>Tahap Memahami:</strong> ${steps[0]} &amp; ${steps[1]}. Peserta didik mengeksplorasi konsep inti <strong>${d.materi}</strong> melalui bahan bacaan berjenjang.</li>
        <li><strong>Tahap Mengaplikasi:</strong> ${steps[2]} &amp; ${steps[3]}. Peserta didik bekerja sama memecahkan masalah/kasus nyata dengan <em>scaffolding</em> sesuai tingkat kesiapan.</li>
        <li><strong>Tahap Merefleksi:</strong> ${steps[4]}. Peserta didik mempresentasikan hasil karya, menerima umpan balik, dan meninjau kembali proses berpikirnya.</li>
      </ul>
      <p><strong>3. Penutup (15 Menit)</strong></p>
      <ul>
        <li>Penguatan konsep esensial ${d.materi}, refleksi singkat (<em>Exit Ticket</em>), dan tindak lanjut pertemuan berikutnya.</li>
      </ul>
      <h3>C. Rancangan Pembelajaran Berdiferensiasi (PPA Revisi 2025)</h3>
      <table>
        <tr><th style="width:22%;">Aspek Diferensiasi</th><th>Strategi Pelaksanaan di Kelas</th></tr>
        <tr><td><strong>Diferensiasi Konten</strong></td><td>Menyediakan sumber belajar berjenjang (ringkasan visual/panduan dasar, artikel populer, hingga bacaan pengayaan) tentang ${d.materi}.</td></tr>
        <tr><td><strong>Diferensiasi Proses</strong></td><td>Memberikan <em>scaffolding</em> intensif/tutor sebaya bagi kelompok yang butuh bimbingan, serta tantangan HOTS mandiri bagi kelompok mahir.</td></tr>
        <tr><td><strong>Diferensiasi Produk</strong></td><td>Peserta didik bebas memilih bentuk karya sumatif (laporan tertulis, infografis digital, presentasi lisan, atau video singkat) dengan rubrik substansi yang setara.</td></tr>
      </table>
      <h3>D. Rencana Asesmen (Pemisahan Fungsi Formatif &amp; Sumatif)</h3>
      <ul>
        <li><strong>Asesmen Diagnostik (Awal):</strong> Pemetaan kesiapan belajar prasyarat materi ${d.materi}.</li>
        <li><strong>Asesmen Formatif (Proses):</strong> Observasi diskusi, LKPD, dan umpan balik lisan untuk memandu <em>scaffolding</em> (<strong>tidak digabung ke nilai rapor</strong>).</li>
        <li><strong>Asesmen Sumatif (Akhir Lingkup Materi):</strong> Tes tertulis/proyek/kinerja untuk mengonfirmasi ketercapaian TP/KKTP (<strong>menjadi dasar nilai rapor</strong>).</li>
      </ul>
      <h3>E. Refleksi Guru &amp; Peserta Didik</h3>
      <ul>
        <li><strong>Refleksi Guru:</strong> Bagian mana dari langkah KBM yang paling efektif dan apa strategi perbaikan untuk pertemuan berikutnya?</li>
        <li><strong>Refleksi Murid:</strong> Konsep apa yang paling dipahami, bagian mana yang masih membingungkan, dan bagaimana suasana belajar hari ini?</li>
      </ul>
      <h3>F. Lampiran</h3>
      <p>1) Lembar Aktivitas Murid (LKPD); 2) Bahan Bacaan Guru &amp; Murid; 3) Glosarium Istilah Kunci ${d.materi}; 4) Daftar Pustaka.</p>
    `;
  } else if (docType === "lkpd") {
    body += `
      <h3>Identitas Peserta Didik</h3>
      <p>Nama: ........................................ &nbsp;&nbsp; Kelompok: ................ &nbsp;&nbsp; Kelas: ${d.kelas}</p>
      <h3>Petunjuk Belajar (Mindful &amp; Meaningful)</h3>
      <ol>
        <li>Pahami tujuan pembelajaran dan pertanyaan pemantik: <em>"${d.pemantik}"</em></li>
        <li>Kerjakan aktivitas secara berurutan mengikuti alur <strong>Memahami → Mengaplikasi → Merefleksi</strong>.</li>
      </ol>
      <h3>Aktivitas Bertahap</h3>
      <table>
        <tr><th style="width:18%;">Tahap</th><th>Tugas / Pertanyaan Analisis (${d.materi})</th><th style="width:38%;">Jawaban / Catatan Kelompok</th></tr>
        <tr><td><strong>1. Memahami</strong></td><td>Identifikasi konsep kunci dan informasi penting dari bahan bacaan ${d.materi}.</td><td></td></tr>
        <tr><td><strong>2. Mengaplikasi</strong></td><td>Analisis kasus nyata di sekitar kita dan selesaikan menggunakan prinsip ${d.materi}.</td><td></td></tr>
        <tr><td><strong>3. Merefleksi</strong></td><td>Apa hal paling bermakna yang kalian pelajari hari ini dan bagian mana yang masih perlu diperdalam?</td><td></td></tr>
      </table>
      <h3>Pilihan Produk Karya (Diferensiasi Produk)</h3>
      <p>Pilih salah satu format penyajian hasil diskusi kelompok: [ ] Laporan Tertulis &nbsp; [ ] Infografis/Poster &nbsp; [ ] Presentasi Slide &nbsp; [ ] Video Singkat.</p>
    `;
  } else if (docType === "materi") {
    body += `
      <h3>1. Konsep Inti &amp; Pemahaman Bermakna</h3>
      <p><strong>${d.materi}</strong> (${d.mapel} Kelas ${d.kelas}) — ${d.bermakna}</p>
      <h3>2. Bahan Bacaan Berjenjang (Diferensiasi Konten)</h3>
      <ul>
        <li><strong>Tingkat Dasar (Penguatan Prasyarat):</strong> Pengenalan istilah dasar, definisi sederhana, dan contoh konkret ${d.materi} dalam kehidupan sehari-hari.</li>
        <li><strong>Tingkat Reguler (Capaian Inti):</strong> Penjelasan mekanisme/kaidah utama ${d.materi}, hubungan sebab-akibat, dan contoh soal terapan.</li>
        <li><strong>Tingkat Pengayaan (Tantangan HOTS):</strong> Analisis studi kasus kompleks lintas konsep dan penerapan ${d.materi} pada persoalan kontemporer.</li>
      </ul>
      <h3>3. Glosarium Ringkas</h3>
      <p>Memuat daftar istilah penting terkait ${d.materi} beserta definisi operasionalnya untuk membantu literasi siswa.</p>
    `;
  } else {
    body += `
      <h3>A. Prinsip &amp; Pemetaan Asesmen (PPA Revisi 2025)</h3>
      <ul>
        <li><strong>Asesmen Diagnostik (Awal):</strong> Mengecek kesiapan belajar sebelum masuk materi ${d.materi}.</li>
        <li><strong>Asesmen Formatif (Proses):</strong> Umpan balik perbaikan belajar (<em>tidak dimasukkan ke perhitungan nilai rapor</em>).</li>
        <li><strong>Asesmen Sumatif (Lingkup Materi):</strong> Mengukur ketercapaian TP/KKTP untuk pelaporan nilai rapor.</li>
      </ul>
      <h3>B. Kisi-Kisi Asesmen Sumatif</h3>
      <table>
        <tr><th>No</th><th>Tujuan Pembelajaran</th><th>Materi</th><th>Level Kognitif</th><th>Bentuk Instrumen</th></tr>
        <tr><td>1</td><td>${d.tp}</td><td>${d.materi}</td><td>C4 (Analisis)</td><td>Pilihan Ganda Kompleks / Uraian</td></tr>
        <tr><td>2</td><td>${d.tp}</td><td>${d.materi}</td><td>C5–C6 (Evaluasi/Kreasi)</td><td>Proyek / Karya Berdiferensiasi</td></tr>
      </table>
      <h3>C. Rubrik Penilaian Produk Berdiferensiasi &amp; KKTP</h3>
      <table>
        <tr><th>Aspek</th><th>Perlu Bimbingan (0–60)</th><th>Cukup (61–74)</th><th>Baik / Tuntas (75–87)</th><th>Sangat Baik (88–100)</th></tr>
        <tr><td>Ketepatan Konsep ${d.materi}</td><td>Belum menguasai konsep inti</td><td>Menguasai sebagian konsep dasar</td><td>Konsep tepat dan lengkap</td><td>Konsep tepat, mendalam, dan kritis</td></tr>
        <tr><td>Aplikasi &amp; Komunikasi</td><td>Belum mampu mengaitkan ke konteks nyata</td><td>Mampu memberi contoh sederhana</td><td>Solusi kontekstual &amp; runtut</td><td>Solusi inovatif, logis, dan komunikatif</td></tr>
      </table>
    `;
  }
  body += signHtml(d);
  document.getElementById("previewDoc").innerHTML = body;
  document.getElementById("previewTitle").textContent = "Preview — " + TYPE_LABELS[docType] + " (Template Instan)";
  document.getElementById("statusMsg").style.display = "none";
}

async function generateWithAI() {
  const d = getForm();
  const btn = document.getElementById("aiBtn");
  const msg = document.getElementById("statusMsg");
  btn.disabled = true;
  msg.style.display = "block";
  msg.textContent = "Mengirim permintaan ke Antigravity AI...";
  const prompt = `Buatkan dokumen ${TYPE_LABELS[docType]} yang lengkap, mendalam, dan sesuai Permendikdasmen No. 13 Tahun 2025 serta Panduan Pembelajaran dan Asesmen (PPA) Edisi Revisi 2025 untuk:
- Kurikulum: ${kurikulum}
- Sekolah: ${d.sekolah} (${d.kota})
- Kepala Sekolah: ${d.kepsek} (NIP: ${d.nipKepsek})
- Guru: ${d.guru} (NIP: ${d.nipGuru})
- Mata Pelajaran: ${d.mapel}, Kelas ${d.kelas} (Fase ${d.fase}), Semester ${d.semester} ${d.tahun}
- Alokasi Waktu: ${d.alokasi}, Tanggal: ${d.tanggal}
- Sarana, Prasarana & Media Digital: ${d.sarpras}
- Model Pembelajaran: ${d.model}
- Materi Pokok: ${d.materi}
- Tujuan Pembelajaran: ${d.tp}
- Pemahaman Bermakna: ${d.bermakna}
- Pertanyaan Pemantik: ${d.pemantik}
- Dimensi Profil Lulusan (dari 8 Dimensi): ${d.dims}
Wajib mencakup: 3 prinsip Pembelajaran Mendalam (Berkesadaran/Mindful, Bermakna/Meaningful, Menggembirakan/Joyful), siklus pengalaman belajar (Memahami, Mengaplikasi, Merefleksi), Pembelajaran Berdiferensiasi (Konten, Proses, Produk), pemisahan Asesmen Diagnostik, Formatif (tidak masuk rapor), dan Sumatif, Refleksi Guru & Murid, serta tabel tanda tangan di bagian akhir.`;
  try {
    const r = await fetch("/api/run", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ mgmp: d.mapel, prompt, reset: true, mode: "perangkat" })
    });
    const res = await r.json();
    if (!r.ok) throw new Error(res.error || "Gagal mengirim");
    pollAI(res.job_id, res.mgmp_slug);
  } catch (e) {
    msg.textContent = "Error: " + e.message;
    btn.disabled = false;
  }
}

function pollAI(jobId, slug) {
  const btn = document.getElementById("aiBtn");
  const msg = document.getElementById("statusMsg");
  const t = setInterval(async () => {
    try {
      const r = await fetch("/api/job/" + jobId);
      const j = await r.json();
      if (j.status === "queued") {
        msg.textContent = "Menunggu antrean (posisi #" + j.position + ")...";
      } else if (j.status === "running") {
        msg.textContent = "Antigravity sedang menyusun perangkat ajar " + j.mgmp + "... (20-60 detik)";
      } else if (j.status === "done") {
        clearInterval(t);
        btn.disabled = false;
        msg.textContent = "Selesai dibuat oleh AI! Menampilkan di area Preview...";
        const htmlRes = await fetch("/preview/" + slug + "/perangkat.html?t=" + Date.now());
        if (htmlRes.ok) {
          const raw = await htmlRes.text();
          const parsed = new DOMParser().parseFromString(raw, "text/html");
          document.getElementById("previewDoc").innerHTML = parsed.body ? parsed.body.innerHTML : raw;
          document.getElementById("previewTitle").textContent = "Preview — " + TYPE_LABELS[docType] + " (AI)";
        }
      } else if (j.status === "error") {
        clearInterval(t);
        btn.disabled = false;
        msg.textContent = "Gagal: " + j.error;
      }
    } catch (e) {}
  }, 2000);
}

async function exportWord() {
  const html = document.getElementById("previewDoc").innerHTML;
  const title = TYPE_LABELS[docType] + " - " + (document.getElementById("materi").value.trim() || "Perangkat");
  const r = await fetch("/api/perangkat/export-word", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ html, title })
  });
  if (!r.ok) { alert("Gagal mengekspor Word"); return; }
  const blob = await r.blob();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = docType + "-" + (document.getElementById("mapel").value.toLowerCase().replace(/[^a-z0-9]+/g, "-")) + ".docx";
  a.click();
}
</script>
</body>
</html>
"""


@app.route("/perangkat")
@app.route("/media-ajar")
def perangkat_page():
    return render_template_string(PERANGKAT_HTML, mgmps=DEFAULT_MGMPS)


@app.route("/api/perangkat/export-word", methods=["POST"])
def api_perangkat_export_word():
    data = request.get_json(silent=True) or {}
    html = data.get("html") or "<p>Dokumen kosong</p>"
    title = (data.get("title") or "Perangkat Ajar").strip()
    buf = html_to_docx_bytes(f"<html><body>{html}</body></html>", title_hint=title)
    fname = f"{slugify(title)}.docx"
    return send_file(
        buf,
        as_attachment=True,
        download_name=fname,
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


@app.route("/")
def home_page():
    return render_template_string(HOME_HTML)


@app.route("/pelatihan")
def pelatihan_page():
    return render_template_string(PELATIHAN_HTML)


@app.route("/tp")
def tp_page():
    return render_template_string(TP_HTML)


@app.route("/modul")
def modul_page():
    return render_template_string(MODUL_HTML)


def handle_test_page(test_type, title, header_grad, questions):
    if request.method == "POST":
        unit_kerja = (request.form.get("unit_kerja") or "-").strip()
        nama_lengkap = (request.form.get("nama_lengkap") or "").strip()
        nip = (request.form.get("nip") or "-").strip() or "-"
        mapel_sel = (request.form.get("mata_pelajaran") or "").strip()
        mapel_custom = (request.form.get("mata_pelajaran_custom") or "").strip()
        mata_pelajaran = mapel_custom or mapel_sel or "Umum"

        answers = []
        correct_count = 0
        review = []
        for idx, q in enumerate(questions):
            raw = request.form.get(f"q{idx}", "-1")
            chosen = int(raw) if raw.isdigit() else -1
            answers.append(chosen)
            is_correct = chosen == q["ans"]
            if is_correct:
                correct_count += 1
            review.append({
                "q": q["q"],
                "chosen_text": q["opts"][chosen] if 0 <= chosen < len(q["opts"]) else "(Tidak dijawab)",
                "correct_text": q["opts"][q["ans"]],
                "is_correct": is_correct,
                "exp": q["exp"],
            })

        total = len(questions)
        score = round((correct_count / total) * 100, 1) if total else 0.0
        save_test_submission(
            test_type, unit_kerja, nama_lengkap, nip, mata_pelajaran,
            score, correct_count, total, answers,
        )
        result = {
            "unit_kerja": unit_kerja,
            "nama_lengkap": nama_lengkap,
            "nip": nip,
            "mata_pelajaran": mata_pelajaran,
            "score": score,
            "correct_count": correct_count,
            "total_questions": total,
            "review": review,
        }
        return render_template_string(
            TEST_HTML,
            title=title,
            header_grad=header_grad,
            questions=questions,
            mgmps=DEFAULT_MGMPS,
            result=result,
        )
    return render_template_string(
        TEST_HTML,
        title=title,
        header_grad=header_grad,
        questions=questions,
        mgmps=DEFAULT_MGMPS,
        result=None,
    )


@app.route("/pretest", methods=["GET", "POST"])
def pretest_page():
    return handle_test_page("pretest", "Pre-Test Pelatihan AI", "#b45309, #d97706", PRETEST_QUESTIONS)


@app.route("/posttest", methods=["GET", "POST"])
def posttest_page():
    return handle_test_page("posttest", "Post-Test Pelatihan AI", "#047857, #059669", POSTTEST_QUESTIONS)


@app.route("/admin")
def admin():
    authed = bool(session.get("admin_authed"))
    st = load_state()
    recent = list(jobs.values())[-10:]
    summary = "\n".join(
        f"[{j['status']}] {j['mgmp']}: {j['prompt'][:60]}" for j in reversed(recent)
    ) or "(Belum ada aktivitas)"
    test_rows = get_test_submissions() if authed else []
    pre_scores = [r["score"] for r in test_rows if r["test_type"] == "pretest"]
    post_scores = [r["score"] for r in test_rows if r["test_type"] == "posttest"]
    stats = {
        "pre_count": len(pre_scores),
        "pre_avg": f"{(sum(pre_scores) / len(pre_scores)):.1f}" if pre_scores else "-",
        "post_count": len(post_scores),
        "post_avg": f"{(sum(post_scores) / len(post_scores)):.1f}" if post_scores else "-",
    }
    return render_template_string(
        ADMIN_HTML,
        authed=authed,
        err=request.args.get("err", ""),
        auth_mode=st.get("auth_mode", "oauth"),
        jobs_summary=summary,
        test_rows=test_rows,
        stats=stats,
    )


@app.route("/admin/export-tests.csv")
def admin_export_tests():
    if not session.get("admin_authed"):
        return redirect("/admin")
    rows = get_test_submissions()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "Waktu", "Jenis Tes", "Unit Kerja", "Nama Lengkap", "NIP", "Mata Pelajaran", "Skor", "Benar", "Total Soal"])
    for r in rows:
        writer.writerow([
            r["id"], r["created_at"], r["test_type"].upper(),
            r["unit_kerja"], r["nama_lengkap"], r["nip"],
            r["mata_pelajaran"], r["score"], r["correct_count"], r["total_questions"],
        ])
    out = io.BytesIO(buf.getvalue().encode("utf-8-sig"))
    return send_file(out, as_attachment=True, download_name="rekap-pretest-posttest-iht.csv", mimetype="text/csv")


@app.route("/admin/login", methods=["POST"])
def admin_login():
    pin = request.form.get("pin", "")
    if pin == ADMIN_PIN:
        session["admin_authed"] = True
        return redirect("/admin")
    return redirect("/admin?err=PIN+salah")


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.pop("admin_authed", None)
    return redirect("/admin")


@app.route("/admin/oauth/start", methods=["POST"])
def admin_oauth_start():
    if not session.get("admin_authed"):
        return jsonify({"error": "Unauthorized"}), 401
    with oauth_lock:
        close_oauth_proc()
        # Clear existing OAuth token/keyring state by running agy logout or removing auth cache if needed
        auth_dir = HOME_DIR / ".config" / "antigravity"
        if auth_dir.exists():
            shutil.rmtree(auth_dir, ignore_errors=True)
        for p in (HOME_DIR / ".gemini").glob("*auth*"):
            if p.is_file():
                p.unlink(missing_ok=True)
        # Ensure oauth mode in settings
        with state_lock:
            st = load_state()
            st["auth_mode"] = "oauth"
            save_state(st)
        ensure_settings("oauth")

        pid, fd = pty.fork()
        if pid == 0:
            os.environ["HOME"] = str(HOME_DIR)
            os.environ["TERM"] = "xterm-256color"
            os.environ["COLUMNS"] = "4096"
            os.environ["LINES"] = "40"
            os.environ["SSH_CONNECTION"] = "127.0.0.1 1234 127.0.0.1 22"
            set_winsize(1, rows=40, cols=4096)
            os.execv(AGY_BIN, ["agy"])
        set_winsize(fd, rows=40, cols=4096)
        oauth_session["active"] = True
        oauth_session["pid"] = pid
        oauth_session["fd"] = fd
        oauth_session["url"] = ""

        out = read_pty_for(fd, 3.0)
        # If already signed in, send /logout first
        if "Select login method" not in out and "Open the URL below" not in out:
            os.write(fd, b"/logout\r")
            out += read_pty_for(fd, 2.5)
        if "Select login method" in out:
            os.write(fd, b"\r")
            out += read_pty_for(fd, 3.5)

        normalized_out = out.replace("\r\n", "\n").replace("\r", "\n")
        m = re.search(r"https://accounts\.google\.com/o/oauth2/auth\S+", normalized_out)
        url = ""
        if m:
            url = m.group(0)
            # If the terminal still wrapped the URL across lines, join URL-only continuation lines.
            tail_lines = normalized_out[m.end():].splitlines()
            for line in tail_lines:
                stripped = line.strip()
                if not stripped:
                    break
                if re.fullmatch(r"[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", stripped):
                    url += stripped
                else:
                    break
        oauth_session["url"] = url
        oauth_session["log"] = out[-1500:]
        return jsonify({"url": url, "log": oauth_session["log"]})


@app.route("/admin/oauth/code", methods=["POST"])
def admin_oauth_code():
    if not session.get("admin_authed"):
        return jsonify({"error": "Unauthorized"}), 401
    code = (request.get_json(silent=True) or {}).get("code", "").strip()
    if not code:
        return jsonify({"message": "Kode kosong."}), 400
    with oauth_lock:
        fd = oauth_session.get("fd")
        if not fd:
            return jsonify({"message": "Sesi OAuth tidak aktif. Klik 'Mulai Login' lagi."}), 400
        try:
            os.write(fd, (code + "\r").encode("utf-8"))
            out = read_pty_for(fd, 5.0)
            close_oauth_proc()
            return jsonify({"message": "Kode dikirim! Silakan uji kirim 1 prompt di Portal Guru.", "log": out[-1200:]})
        except Exception as e:
            close_oauth_proc()
            return jsonify({"message": f"Gagal mengirim kode: {e}"}), 500


@app.route("/admin/apikey", methods=["POST"])
def admin_apikey():
    if not session.get("admin_authed"):
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    if data.get("mode") == "oauth":
        with state_lock:
            st = load_state()
            st["auth_mode"] = "oauth"
            save_state(st)
        ensure_settings("oauth")
        return jsonify({"message": "Berhasil beralih ke mode Google OAuth."})
    key = (data.get("key") or "").strip()
    if not key:
        return jsonify({"message": "API key tidak boleh kosong."}), 400
    KEY_FILE.write_text(key, encoding="utf-8")
    with state_lock:
        st = load_state()
        st["auth_mode"] = "gemini_key"
        save_state(st)
    ensure_settings("gemini_key")
    return jsonify({"message": "GEMINI_API_KEY tersimpan dan aktif!"})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
