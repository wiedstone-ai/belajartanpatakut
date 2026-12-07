import fcntl
import io
import json
import os
import pty
import queue
import re
import select
import shutil
import struct
import subprocess
import termios
import threading
import time
import uuid
from pathlib import Path
from bs4 import BeautifulSoup
from docx import Document
from flask import Flask, jsonify, redirect, render_template_string, request, send_file, send_from_directory, session, url_for
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET", "agy-sman1juwana-secret-key-2026")
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024

ADMIN_PIN = os.environ.get("ADMIN_PIN", "juwana2026")
AGY_BIN = "/home/agyweb/.local/bin/agy"
HOME_DIR = Path("/home/agyweb")
WORKSPACES_DIR = HOME_DIR / "workspaces"
DATA_DIR = Path("/opt/agy-portal/data")
STATE_FILE = DATA_DIR / "state.json"
KEY_FILE = DATA_DIR / "gemini_key.txt"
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
                "[Instruksi Sistem untuk Operasi File Guru SMAN 1 Juwana]: "
                "Anda bekerja di folder kerja yang berisi file-file yang diunggah guru. "
                "Periksa file yang tersedia di folder ini, lalu jalankan operasi yang diminta guru "
                "(boleh membuat dan menjalankan skrip Python dengan openpyxl, python-docx, pypdf, dll.). "
                "Simpan file hasil di folder kerja ini dengan nama yang jelas, dan sebutkan nama file hasil di ringkasan Bahasa Indonesia.\n\nPermintaan Guru:\n"
            )
            exec_flags = ["--mode", "auto", "--dangerously-skip-permissions"]
        else:
            system_hint = (
                "[Instruksi Sistem untuk Studio Guru SMAN 1 Juwana]: "
                "Buat atau perbarui aplikasi/media/kuis web interaktif yang diminta guru langsung di folder kerja ini. "
                "Pastikan file utama bernama index.html (satu file HTML lengkap dengan CSS & JS di dalamnya) "
                "yang rapi, menarik, dan responsif untuk layar HP Android. "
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


INDEX_HTML = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Antigravity Studio Guru — SMAN 1 Juwana</title>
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
  <h1>Antigravity Studio Guru</h1>
  <p>IHT Literasi AI — SMA Negeri 1 Juwana</p>
  <div class="top-links">
    <span>Buat kuis &amp; media ajar web langsung dari HP</span>
    <a href="/admin">Admin / Ganti Akun</a>
  </div>
</header>
<div class="wrap">
  <div class="card" style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;background:#eff6ff;border-color:#bfdbfe;">
    <div>
      <strong>Butuh olah Excel, Word, atau PDF?</strong>
      <div class="muted">Upload file dari HP, proses dengan AI, lalu download hasilnya.</div>
    </div>
    <a href="/files" class="btn" style="text-decoration:none;">Operasi File &rarr;</a>
  </div>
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
      <a id="downloadWordTop" href="#" class="btn btn-sec" style="padding:10px 12px;font-size:0.85rem;text-decoration:none;">Download Word</a>
    </div>
  </div>

  <div class="card">
    <label for="prompt">2. Tulis Perintah untuk Antigravity</label>
    <div class="chips">
      <button type="button" class="chip" onclick="useTpl('kuis')">Template: Kuis Interaktif</button>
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
      <a id="downloadWordBtn" href="#" class="btn btn-sec" style="text-decoration:none;">Download Word (.docx)</a>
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
  document.getElementById("downloadWordTop").href = "/download-word/" + slug + "/";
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
        document.getElementById("downloadWordBtn").href = "/download-word/" + slug + "/?t=" + ts;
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
    <h3>3. Antrean &amp; Aktivitas Terbaru</h3>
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
  <h1>Operasi File Guru</h1>
  <p>Olah Excel, Word, &amp; PDF dengan Antigravity langsung dari HP</p>
  <div class="top-links">
    <a href="/">&larr; Kembali ke Studio Kuis &amp; Web</a>
    <a href="/admin">Admin / Ganti Akun</a>
  </div>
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


@app.route("/")
def index():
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
    mode = "files" if data.get("mode") == "files" else "web"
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


@app.route("/admin")
def admin():
    authed = bool(session.get("admin_authed"))
    st = load_state()
    recent = list(jobs.values())[-10:]
    summary = "\n".join(
        f"[{j['status']}] {j['mgmp']}: {j['prompt'][:60]}" for j in reversed(recent)
    ) or "(Belum ada aktivitas)"
    return render_template_string(
        ADMIN_HTML,
        authed=authed,
        err=request.args.get("err", ""),
        auth_mode=st.get("auth_mode", "oauth"),
        jobs_summary=summary,
    )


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
