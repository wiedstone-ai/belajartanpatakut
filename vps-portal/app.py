import fcntl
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
from flask import Flask, jsonify, redirect, render_template_string, request, send_from_directory, session, url_for

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET", "agy-sman1juwana-secret-key-2026")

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
        ws_dir = WORKSPACES_DIR / mgmp_slug
        ws_dir.mkdir(parents=True, exist_ok=True)

        system_hint = (
            "[Instruksi Sistem untuk Studio Guru SMAN 1 Juwana]: "
            "Buat atau perbarui aplikasi/media/kuis web interaktif yang diminta guru langsung di folder kerja ini. "
            "Pastikan file utama bernama index.html (satu file HTML lengkap dengan CSS & JS di dalamnya) "
            "yang rapi, menarik, dan responsif untuk layar HP Android. "
            "Jangan menjalankan perintah shell sistem yang tidak perlu. "
            "Setelah selesai, berikan ringkasan singkat dalam Bahasa Indonesia.\n\nPermintaan Guru:\n"
        )
        full_prompt = system_hint + job["prompt"]

        cmd = [
            AGY_BIN,
            "-p",
            full_prompt,
            "--output-format",
            "json",
            "--mode",
            "accept-edits",
            "--print-timeout",
            "4m",
        ]
        st = load_state()
        conv_id = st.get("conversations", {}).get(mgmp_slug)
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
                        s.setdefault("conversations", {})[mgmp_slug] = new_conv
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
  <div class="card">
    <label for="mgmp">1. Pilih Kelompok MGMP</label>
    <select id="mgmp">
      {% for m in mgmps %}
      <option value="{{ m }}">{{ m }}</option>
      {% endfor %}
    </select>
    <div class="row" style="margin-top:8px;">
      <input type="text" id="customMgmp" placeholder="Atau ketik nama mapel/guru sendiri (opsional)" style="flex:1;">
      <a id="previewLinkTop" href="#" target="_blank" class="btn btn-sec" style="padding:10px 12px;font-size:0.85rem;">Buka Preview</a>
      <a id="downloadLinkTop" href="#" class="btn btn-sec" style="padding:10px 12px;font-size:0.85rem;">Download HTML</a>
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
      <a id="previewBtn" href="#" target="_blank" class="btn btn-ok">Buka Hasil di HP Sekarang</a>
      <a id="downloadBtn" href="#" class="btn btn-sec">Download HTML</a>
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
      body: JSON.stringify({ mgmp, prompt, reset })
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


@app.route("/")
def index():
    return render_template_string(INDEX_HTML, mgmps=DEFAULT_MGMPS)


@app.route("/api/run", methods=["POST"])
def api_run():
    data = request.get_json(silent=True) or {}
    mgmp = (data.get("mgmp") or "Umum").strip()
    prompt = (data.get("prompt") or "").strip()
    reset = bool(data.get("reset"))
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
    if (ws_dir / "index.html").is_file():
        target_name = "index.html"
    else:
        htmls = sorted([p.name for p in ws_dir.glob("*.html")])
        if not htmls:
            return "<h3>Belum ada file HTML untuk MGMP ini.</h3>", 404
        target_name = htmls[0]
    return send_from_directory(
        ws_dir,
        target_name,
        as_attachment=True,
        download_name=f"{slug}-{target_name}",
    )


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
