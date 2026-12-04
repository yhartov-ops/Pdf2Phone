"""
Pdf2Phone - send a trip PDF from the computer to the Pdf2Daytrip app on the phone.

Runs a small web server on the home network. The control page opens in the browser
(only reachable from this computer); it shows a QR code that the phone scans
(Pdf2Daytrip -> QR icon) to download the selected PDF over Wi-Fi.
"""
import io
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote
from urllib.request import urlopen

import qrcode
import qrcode.image.svg

APP = "Pdf2Phone"
PORTS = list(range(8765, 8776))
IDLE_EXIT_SECONDS = 20 * 60
FILE_TYPES = (".pdf", ".zip")


def config_path():
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    folder = os.path.join(base, APP)
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "config.json")


def load_config():
    try:
        with open(config_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    try:
        with open(config_path(), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def local_ips():
    """IPv4 addresses of this computer on the local network, the main one first."""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packet is sent; just picks the outgoing interface
        ips.append(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass
    return ips or ["127.0.0.1"]


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.token = secrets.token_urlsafe(9)
        self.port = None
        self.cfg = load_config()
        self.file = None            # full path of the file offered to the phone
        self.auto = True            # follow the newest PDF in the watched folder
        self.downloads = []         # (time, client ip, file name)
        self.last_poll = time.time()
        self.ip = None
        self.upload_dir = tempfile.mkdtemp(prefix="pdf2phone_")

    @property
    def folder(self):
        f = self.cfg.get("folder")
        return f if f and os.path.isdir(f) else None

    def recent_files(self, limit=12):
        folder = self.folder
        if not folder:
            return []
        items = []
        try:
            for name in os.listdir(folder):
                if name.lower().endswith(FILE_TYPES):
                    p = os.path.join(folder, name)
                    try:
                        items.append((os.path.getmtime(p), p))
                    except OSError:
                        pass
        except OSError:
            return []
        items.sort(reverse=True)
        return [p for _, p in items[:limit]]

    def refresh_auto(self):
        if self.auto:
            recent = self.recent_files(1)
            if recent:
                self.file = recent[0]

    def url(self):
        if not self.file:
            return None
        ext = os.path.splitext(self.file)[1].lower() or ".pdf"
        return f"http://{self.ip}:{self.port}/{self.token}/trip{ext}"


STATE = State()


def qr_svg(text):
    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode("utf-8")


def pick_file_dialog():
    import tkinter
    from tkinter import filedialog
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    path = filedialog.askopenfilename(
        title="בחר קובץ טיול",
        initialdir=STATE.folder or os.path.expanduser("~"),
        filetypes=[("PDF", "*.pdf"), ("Pdf2Daytrip backup", "*.zip"), ("All", "*.*")],
    )
    root.destroy()
    return path or None


def pick_folder_dialog():
    import tkinter
    from tkinter import filedialog
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    path = filedialog.askdirectory(title="בחר את התיקייה שתוכנת התכנון שומרת אליה", initialdir=STATE.folder or os.path.expanduser("~"))
    root.destroy()
    return path or None


class Handler(BaseHTTPRequestHandler):
    server_version = APP

    def log_message(self, fmt, *args):  # keep quiet
        pass

    def is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1")

    def send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    # ---------------------------------------------------------------- GET
    def do_GET(self):
        path = self.path.split("?")[0]
        parts = [p for p in path.split("/") if p]
        # the phone downloads here: /<token>/trip.pdf
        if len(parts) == 2 and secrets.compare_digest(parts[0], STATE.token):
            return self.serve_file()
        if not self.is_local():
            return self.send(404, "not found", "text/plain")
        if path == "/":
            return self.send(200, PAGE, "text/html; charset=utf-8")
        if path == "/api/ping":
            return self.send(200, json.dumps({"app": APP}))
        if path == "/api/state":
            return self.send(200, json.dumps(self.state_json(), ensure_ascii=False))
        return self.send(404, "not found", "text/plain")

    def state_json(self):
        with STATE.lock:
            STATE.last_poll = time.time()
            STATE.refresh_auto()
            f = STATE.file
            url = STATE.url()
            return {
                "file": os.path.basename(f) if f else None,
                "path": f,
                "size": os.path.getsize(f) if f and os.path.exists(f) else 0,
                "modified": time.strftime("%d.%m.%Y %H:%M", time.localtime(os.path.getmtime(f))) if f and os.path.exists(f) else "",
                "url": url,
                "qr": qr_svg(url) if url else None,
                "folder": STATE.folder,
                "auto": STATE.auto,
                "recent": [{"name": os.path.basename(p), "path": p,
                            "modified": time.strftime("%d.%m %H:%M", time.localtime(os.path.getmtime(p)))}
                           for p in STATE.recent_files()],
                "ips": local_ips(),
                "ip": STATE.ip,
                "downloads": [{"time": t, "client": c, "file": n} for t, c, n in STATE.downloads[-5:]][::-1],
            }

    def serve_file(self):
        with STATE.lock:
            STATE.refresh_auto()
            f = STATE.file
        if not f or not os.path.exists(f):
            return self.send(404, "no file selected", "text/plain")
        with open(f, "rb") as fh:
            data = fh.read()
        ctype = "application/zip" if f.lower().endswith(".zip") else "application/pdf"
        name = os.path.basename(f)
        self.send(200, data, ctype, {"Content-Disposition": "inline; filename*=UTF-8''" + quote(name)})
        with STATE.lock:
            STATE.downloads.append((time.strftime("%H:%M:%S"), self.client_address[0], name))

    # ---------------------------------------------------------------- POST (this computer only)
    def do_POST(self):
        if not self.is_local():
            return self.send(403, "forbidden", "text/plain")
        path = self.path.split("?")[0]
        if path == "/api/upload":
            n = int(self.headers.get("Content-Length") or 0)
            name = self.headers.get("X-Filename") or "trip.pdf"
            from urllib.parse import unquote
            name = os.path.basename(unquote(name)) or "trip.pdf"
            if not name.lower().endswith(FILE_TYPES):
                return self.send(400, json.dumps({"error": "רק קובצי PDF או ZIP"}, ensure_ascii=False))
            data = self.rfile.read(n)
            dest = os.path.join(STATE.upload_dir, name)
            with open(dest, "wb") as fh:
                fh.write(data)
            with STATE.lock:
                STATE.file = dest
                STATE.auto = False
            return self.send(200, json.dumps({"ok": True}))
        body = self.json_body()
        if path == "/api/select":
            p = body.get("path")
            if p and os.path.isfile(p) and p.lower().endswith(FILE_TYPES):
                with STATE.lock:
                    STATE.file = p
                    STATE.auto = False
            return self.send(200, json.dumps({"ok": True}))
        if path == "/api/auto":
            with STATE.lock:
                STATE.auto = bool(body.get("auto", True))
            return self.send(200, json.dumps({"ok": True}))
        if path == "/api/ip":
            ip = body.get("ip")
            if ip in local_ips():
                with STATE.lock:
                    STATE.ip = ip
            return self.send(200, json.dumps({"ok": True}))
        if path == "/api/browse-file":
            p = pick_file_dialog()
            if p:
                with STATE.lock:
                    STATE.file = p
                    STATE.auto = False
            return self.send(200, json.dumps({"ok": bool(p)}))
        if path == "/api/browse-folder":
            p = pick_folder_dialog()
            if p:
                with STATE.lock:
                    STATE.cfg["folder"] = p
                    save_config(STATE.cfg)
                    STATE.auto = True
            return self.send(200, json.dumps({"ok": bool(p)}))
        if path == "/api/quit":
            self.send(200, json.dumps({"ok": True}))
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        return self.send(404, "not found", "text/plain")


PAGE = r"""<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
<meta charset="utf-8">
<title>Pdf2Phone</title>
<style>
  body { font-family: "Segoe UI", Arial, sans-serif; background:#f3f6fa; margin:0; color:#1d2733; }
  header { background:linear-gradient(135deg,#1F4E79,#2E86C1); color:#fff; padding:18px 28px; display:flex; align-items:center; gap:14px; }
  header h1 { margin:0; font-size:22px; }
  header span { opacity:.85; font-size:14px; }
  header button { margin-inline-start:auto; }
  main { display:grid; grid-template-columns: 380px 1fr; gap:22px; padding:22px 28px; max-width:1100px; }
  .card { background:#fff; border-radius:16px; padding:18px 20px; box-shadow:0 2px 10px rgba(0,0,0,.06); }
  #qr { width:330px; height:330px; display:flex; align-items:center; justify-content:center; background:#fff; }
  #qr svg { width:100%; height:100%; }
  .muted { color:#6b7785; font-size:13px; }
  .file { font-size:18px; font-weight:700; word-break:break-word; }
  button { font:inherit; border:0; border-radius:10px; padding:9px 16px; cursor:pointer; background:#1F4E79; color:#fff; }
  button.light { background:#e8eef5; color:#1F4E79; }
  button.danger { background:#fff; color:#c62828; border:1px solid #f0c9c9; }
  .row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin:10px 0; }
  #drop { border:2px dashed #9fb6cc; border-radius:14px; padding:22px; text-align:center; color:#5a6b7b; margin-top:12px; }
  #drop.over { background:#e8f1fb; border-color:#1F4E79; }
  ul { list-style:none; padding:0; margin:6px 0; }
  li { padding:7px 10px; border-radius:8px; cursor:pointer; display:flex; justify-content:space-between; gap:10px; }
  li:hover { background:#eef3f8; }
  li.sel { background:#dcebfa; font-weight:600; }
  .ok { color:#2e7d32; font-weight:600; }
  ol { padding-inline-start:20px; line-height:1.7; }
  select { font:inherit; padding:4px 8px; border-radius:8px; }
  code { background:#eef2f6; padding:1px 6px; border-radius:6px; direction:ltr; display:inline-block; }
</style>
</head>
<body>
<header>
  <h1>Pdf2Phone</h1><span>שליחת טיול מהמחשב לאפליקציה Pdf2Daytrip</span>
  <button class="light" onclick="quitApp()">סגור את Pdf2Phone</button>
</header>
<main>
  <section class="card">
    <div id="qr"><span class="muted">בחר קובץ כדי להציג QR</span></div>
    <div id="status" class="muted" style="margin-top:8px"></div>
    <ol class="muted">
      <li style="display:list-item;cursor:default;padding:0">בטלפון, פתח את <b>Pdf2Daytrip</b></li>
      <li style="display:list-item;cursor:default;padding:0">לחץ על סמל ה-QR למעלה במסך הטיולים</li>
      <li style="display:list-item;cursor:default;padding:0">סרוק את הקוד. הטלפון והמחשב צריכים להיות באותה רשת Wi-Fi</li>
    </ol>
  </section>
  <section>
    <div class="card">
      <div class="muted">הקובץ שנשלח לטלפון</div>
      <div id="file" class="file" dir="auto" style="text-align:right">—</div>
      <div id="fileinfo" class="muted"></div>
      <div class="row">
        <button onclick="post('/api/browse-file')">בחר קובץ…</button>
        <label class="muted"><input type="checkbox" id="auto" onchange="post('/api/auto',{auto:this.checked})"> תמיד הקובץ החדש ביותר בתיקייה</label>
      </div>
      <div id="drop">אפשר גם לגרור לכאן קובץ PDF</div>
    </div>
    <div class="card" style="margin-top:18px">
      <div class="row" style="margin-top:0">
        <div style="flex:1"><div class="muted">תיקייה במעקב</div><div id="folder" dir="auto" style="text-align:right">לא נבחרה</div></div>
        <button class="light" onclick="post('/api/browse-folder')">בחר תיקייה…</button>
      </div>
      <div class="muted">בחר את התיקייה שתוכנת התכנון שומרת אליה את ה-PDF, וכל טיול חדש יוצע אוטומטית.</div>
      <ul id="recent"></ul>
    </div>
    <div class="card" style="margin-top:18px">
      <div class="row" style="margin-top:0"><span class="muted">כתובת המחשב ברשת:</span><select id="ip" onchange="post('/api/ip',{ip:this.value})"></select></div>
      <div class="muted">אם הטלפון לא מצליח להוריד: ודא שהוא על אותה רשת Wi-Fi, ושב-Windows אישרת ל-Pdf2Phone גישה לרשתות פרטיות.
        אפשר לנסות כתובת אחרת מהרשימה. כתובת ההורדה: <code id="url"></code></div>
    </div>
  </section>
</main>
<script>
let lastQrUrl = null;
async function post(path, body) {
  await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body||{})});
  refresh();
}
async function quitApp() {
  await fetch('/api/quit', {method:'POST'});
  document.body.innerHTML = '<div style="padding:40px;font-size:20px">Pdf2Phone נסגר. אפשר לסגור את הלשונית.</div>';
}
function esc(s){ return (s||'').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
async function refresh() {
  let s;
  try { s = await (await fetch('/api/state')).json(); } catch(e) { document.getElementById('status').textContent = 'Pdf2Phone לא פועל'; return; }
  document.getElementById('file').textContent = s.file || '—';
  document.getElementById('fileinfo').innerHTML = s.file ? ('<bdi>' + s.modified + '</bdi> · <bdi>' + (s.size/1024/1024).toFixed(2) + ' MB</bdi>') : 'לא נבחר קובץ';
  if (s.url !== lastQrUrl) { document.getElementById('qr').innerHTML = s.qr || '<span class="muted">בחר קובץ כדי להציג QR</span>'; lastQrUrl = s.url; }
  document.getElementById('url').textContent = s.url || '';
  document.getElementById('folder').textContent = s.folder || 'לא נבחרה';
  document.getElementById('auto').checked = s.auto;
  const ul = document.getElementById('recent');
  ul.innerHTML = s.recent.map(r => `<li class="${r.path===s.path?'sel':''}" data-p="${esc(r.path)}"><span dir="auto">${esc(r.name)}</span><span class="muted">${r.modified}</span></li>`).join('');
  ul.querySelectorAll('li').forEach(li => li.onclick = () => post('/api/select', {path: li.dataset.p}));
  const sel = document.getElementById('ip');
  if (sel.options.length !== s.ips.length) sel.innerHTML = s.ips.map(ip => `<option>${ip}</option>`).join('');
  sel.value = s.ip;
  const st = document.getElementById('status');
  st.innerHTML = s.downloads.length ? `<span class="ok">✓ הטלפון קיבל את הקובץ (${s.downloads[0].time})</span>` : 'ממתין לסריקה…';
}
const drop = document.getElementById('drop');
['dragenter','dragover'].forEach(e => document.addEventListener(e, ev => { ev.preventDefault(); drop.classList.add('over'); }));
['dragleave','drop'].forEach(e => document.addEventListener(e, ev => { ev.preventDefault(); if (e==='dragleave' && ev.target!==drop) return; drop.classList.remove('over'); }));
document.addEventListener('drop', async ev => {
  const f = ev.dataTransfer.files[0];
  if (!f) return;
  drop.textContent = 'מעלה…';
  const r = await fetch('/api/upload', {method:'POST', headers:{'X-Filename': encodeURIComponent(f.name)}, body: f});
  drop.textContent = r.ok ? 'אפשר גם לגרור לכאן קובץ PDF' : 'רק קובצי PDF או ZIP';
  refresh();
});
refresh();
setInterval(refresh, 2000);
</script>
</body>
</html>
"""


def already_running():
    for port in PORTS:
        try:
            with urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=0.5) as r:
                if APP in r.read().decode("utf-8", "ignore"):
                    return port
        except Exception:
            continue
    return None


def main():
    port = already_running()
    if port:  # second launch: just show the existing window
        webbrowser.open(f"http://127.0.0.1:{port}/")
        return

    # a file dragged onto the exe / "Open with" is offered right away
    for arg in sys.argv[1:]:
        if os.path.isfile(arg) and arg.lower().endswith(FILE_TYPES):
            STATE.file = os.path.abspath(arg)
            STATE.auto = False

    server = None
    for port in PORTS:
        try:
            server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        raise SystemExit("No free port between 8765 and 8775")
    STATE.port = server.server_address[1]
    STATE.ip = local_ips()[0]

    def idle_watch():
        while True:
            time.sleep(30)
            if time.time() - STATE.last_poll > IDLE_EXIT_SECONDS:
                server.shutdown()
                return

    threading.Thread(target=idle_watch, daemon=True).start()
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(f"http://127.0.0.1:{STATE.port}/")).start()
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
