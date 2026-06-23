#!/usr/bin/env python3
"""
Minimal browser-based remote desktop for Windows.
FastAPI + mss + JPEG-over-WebSocket, with a random passcode + clipboard.

Install:
    pip install "fastapi" "uvicorn[standard]" mss pillow pynput pyperclip

For public access (simple URL + passcode, like a file share), also install
cloudflared and leave ENABLE_TUNNEL = True:
    https://github.com/cloudflare/cloudflared/releases   (drop cloudflared.exe
    next to this script or anywhere on PATH)

Run:
    python remote_desktop.py

A random passcode is generated every launch and printed in the console,
along with the public URL if the tunnel is enabled. The client needs only
a browser.
"""

import io
import os
import re
import sys
import time
import shutil
import socket
import secrets
import asyncio
import threading
import subprocess

import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox, filedialog
import mss
from PIL import Image
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
import uvicorn

from pynput.mouse import Controller as MouseController, Button
from pynput.keyboard import Controller as KeyboardController, Key

try:
    import pyperclip
except Exception:
    pyperclip = None

# ----------------------------- Config --------------------------------
HOST = "0.0.0.0"          # 0.0.0.0 = reachable on your LAN; 127.0.0.1 = local only
PORT = 8000
MONITOR_INDEX = 1         # 1 = primary monitor (index 0 is the combined virtual screen)
TARGET_FPS = 15
JPEG_QUALITY = 60         # 1-95. Lower = less bandwidth, lower quality
SCALE = 1.0               # 0.5 = stream at half resolution (faster, softer)
MAX_FAILED = 5            # wrong passcode attempts before a lockout
LOCKOUT_SECONDS = 30

PASSCODE_DIGITS = 4       # length of the random passcode. Use 6+ for internet exposure.
ENABLE_TUNNEL = True      # start a free Cloudflare quick tunnel (needs cloudflared)
SESSION_IDLE_MINUTES = 10 # log a session out after this many minutes with no input

# Folder where uploaded files are saved. Defaults to the user's Downloads folder;
# overridable in the GUI before starting.
TRANSFER_DIR = os.path.join(os.path.expanduser("~"), "Downloads")
# Uploads are unlimited in size — streamed to disk in chunks, never buffered whole.
# ---------------------------------------------------------------------
# NOTE: these are DEFAULTS only. The GUI lets the user change them before the
# server starts, and nothing is persisted — every launch begins fresh.

# Make capture + input coordinate spaces consistent under display scaling.
if sys.platform == "win32":
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)   # per-monitor DPI aware v2
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

# Generated when the user clicks Start (so the chosen passcode length applies).
PASSCODE = ""

# token -> last-activity timestamp. A session is dropped after SESSION_IDLE_MINUTES
# with no user input.
SESSION_IDLE_SECONDS = SESSION_IDLE_MINUTES * 60
tokens = {}
_transfers = {}   # token -> count of in-flight uploads/downloads
_tokens_lock = threading.Lock()


def issue_token():
    t = secrets.token_urlsafe(24)
    with _tokens_lock:
        tokens[t] = time.time()
    return t


def token_alive(t):
    with _tokens_lock:
        if t not in tokens:
            return False
        # An active transfer keeps the session alive regardless of idle time.
        if _transfers.get(t, 0) > 0:
            return True
        return (time.time() - tokens[t]) <= SESSION_IDLE_SECONDS


def touch(t):
    with _tokens_lock:
        if t in tokens:
            tokens[t] = time.time()


def transfer_begin(t):
    """Mark a transfer as in-flight so the idle reaper won't expire the session."""
    with _tokens_lock:
        if t in tokens:
            _transfers[t] = _transfers.get(t, 0) + 1


def transfer_end(t):
    with _tokens_lock:
        if _transfers.get(t, 0) > 0:
            _transfers[t] -= 1
            if _transfers[t] == 0:
                del _transfers[t]
        if t in tokens:                 # treat finishing a transfer as activity
            tokens[t] = time.time()


def _reaper_loop():
    while _running:
        now = time.time()
        with _tokens_lock:
            stale = [k for k, ts in tokens.items()
                     if now - ts > SESSION_IDLE_SECONDS and _transfers.get(k, 0) == 0]
            for t in stale:
                del tokens[t]
        time.sleep(15)

mouse = MouseController()
keyboard = KeyboardController()

_latest_frame = None
_frame_lock = threading.Lock()
_running = True
_screen = {"left": 0, "top": 0, "width": 1920, "height": 1080}


def _capture_loop():
    """Continuously grab the screen into a shared JPEG buffer."""
    global _latest_frame
    with mss.mss() as sct:
        mon = sct.monitors[MONITOR_INDEX]
        _screen.update(left=mon["left"], top=mon["top"],
                       width=mon["width"], height=mon["height"])
        interval = 1.0 / TARGET_FPS
        while _running:
            t0 = time.time()
            shot = sct.grab(mon)
            img = Image.frombytes("RGB", shot.size, shot.rgb)
            if SCALE != 1.0:
                img = img.resize((int(img.width * SCALE), int(img.height * SCALE)))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=JPEG_QUALITY)
            with _frame_lock:
                _latest_frame = buf.getvalue()
            time.sleep(max(0.0, interval - (time.time() - t0)))


# --------------------------- Input handling --------------------------
SPECIAL_KEYS = {
    "Enter": Key.enter, "Backspace": Key.backspace, "Tab": Key.tab,
    "Escape": Key.esc, "Shift": Key.shift, "Control": Key.ctrl,
    "Alt": Key.alt, "Meta": Key.cmd, "CapsLock": Key.caps_lock,
    "ArrowUp": Key.up, "ArrowDown": Key.down,
    "ArrowLeft": Key.left, "ArrowRight": Key.right,
    "Home": Key.home, "End": Key.end,
    "PageUp": Key.page_up, "PageDown": Key.page_down,
    "Delete": Key.delete, "Insert": Key.insert,
    "F1": Key.f1, "F2": Key.f2, "F3": Key.f3, "F4": Key.f4,
    "F5": Key.f5, "F6": Key.f6, "F7": Key.f7, "F8": Key.f8,
    "F9": Key.f9, "F10": Key.f10, "F11": Key.f11, "F12": Key.f12,
}
BUTTONS = {0: Button.left, 1: Button.middle, 2: Button.right}


def _to_key(name):
    if name in SPECIAL_KEYS:
        return SPECIAL_KEYS[name]
    if isinstance(name, str) and len(name) == 1:
        return name
    return None


def _abs_pos(nx, ny):
    x = _screen["left"] + int(nx * _screen["width"])
    y = _screen["top"] + int(ny * _screen["height"])
    return x, y


def handle_input(evt):
    t = evt.get("type")
    if t == "move":
        mouse.position = _abs_pos(evt["x"], evt["y"])
    elif t == "down":
        mouse.position = _abs_pos(evt["x"], evt["y"])
        mouse.press(BUTTONS.get(evt.get("button", 0), Button.left))
    elif t == "up":
        mouse.position = _abs_pos(evt["x"], evt["y"])
        mouse.release(BUTTONS.get(evt.get("button", 0), Button.left))
    elif t == "wheel":
        mouse.scroll(0, -1 if evt.get("dy", 0) > 0 else 1)
    elif t == "keydown":
        k = _to_key(evt.get("key", ""))
        if k is not None:
            keyboard.press(k)
    elif t == "keyup":
        k = _to_key(evt.get("key", ""))
        if k is not None:
            keyboard.release(k)


# ------------------------------- App ---------------------------------
app = FastAPI()
_fail = {"count": 0, "until": 0.0}


@app.post("/login")
async def login(request: Request):
    now = time.time()
    if now < _fail["until"]:
        return JSONResponse({"ok": False, "error": "locked"}, status_code=429)
    data = await request.json()
    code = str(data.get("passcode", ""))
    if secrets.compare_digest(code, PASSCODE):
        _fail["count"] = 0
        token = issue_token()
        return {"ok": True, "token": token}
    _fail["count"] += 1
    if _fail["count"] >= MAX_FAILED:
        _fail["until"] = now + LOCKOUT_SECONDS
        _fail["count"] = 0
    return JSONResponse({"ok": False, "error": "bad passcode"}, status_code=401)


@app.websocket("/ws/screen")
async def ws_screen(ws: WebSocket):
    tok = ws.query_params.get("token", "")
    if not token_alive(tok):
        await ws.close(code=1008)
        return
    await ws.accept()
    interval = 1.0 / TARGET_FPS
    last = None
    try:
        while True:
            if not token_alive(tok):
                await ws.close(code=4001)   # session expired
                return
            with _frame_lock:
                frame = _latest_frame
            if frame is not None and frame is not last:
                await ws.send_bytes(frame)
                last = frame
            await asyncio.sleep(interval)
    except (WebSocketDisconnect, Exception):
        pass


@app.websocket("/ws/input")
async def ws_input(ws: WebSocket):
    tok = ws.query_params.get("token", "")
    if not token_alive(tok):
        await ws.close(code=1008)
        return
    await ws.accept()
    try:
        while True:
            evt = await ws.receive_json()
            if not token_alive(tok):
                await ws.close(code=4001)   # session expired
                return
            touch(tok)                      # any input counts as activity
            t = evt.get("type")
            if t == "clipboard_get":
                text = ""
                if pyperclip is not None:
                    try:
                        text = pyperclip.paste()
                    except Exception:
                        text = ""
                await ws.send_json({"type": "clipboard", "text": text})
            elif t == "clipboard_set":
                if pyperclip is not None:
                    try:
                        pyperclip.copy(evt.get("text", ""))
                    except Exception:
                        pass
            else:
                try:
                    handle_input(evt)
                except Exception:
                    pass
    except WebSocketDisconnect:
        pass


# --------------------------- File transfer ---------------------------
def _safe_name(name):
    """Strip any path components so an upload/download can't escape TRANSFER_DIR."""
    name = os.path.basename(name or "")
    name = name.replace("\\", "").replace("/", "")
    return name or "file"


@app.get("/files")
async def list_files(request: Request):
    if not token_alive(request.query_params.get("token", "")):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    items = []
    for n in sorted(os.listdir(TRANSFER_DIR)):
        p = os.path.join(TRANSFER_DIR, n)
        if os.path.isfile(p):
            items.append({"name": n, "size": os.path.getsize(p)})
    return {"ok": True, "files": items}


@app.post("/upload")
async def upload(request: Request, file: UploadFile = File(...)):
    tok = request.query_params.get("token", "")
    if not token_alive(tok):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    name = _safe_name(file.filename)
    dest = os.path.join(TRANSFER_DIR, name)
    written = 0
    transfer_begin(tok)   # keep the session alive for the whole upload
    try:
        with open(dest, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                out.write(chunk)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    finally:
        transfer_end(tok)
    return {"ok": True, "name": name, "size": written}


@app.get("/download")
async def download(request: Request):
    tok = request.query_params.get("token", "")
    if not token_alive(tok):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    name = _safe_name(request.query_params.get("name", ""))
    path = os.path.join(TRANSFER_DIR, name)
    if not os.path.isfile(path):
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)

    # Keep the session alive while the file streams out; release when done.
    transfer_begin(tok)

    def _iter():
        try:
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            transfer_end(tok)

    headers = {"Content-Disposition": f'attachment; filename="{name}"',
               "Content-Length": str(os.path.getsize(path))}
    return StreamingResponse(_iter(), media_type="application/octet-stream",
                             headers=headers)


@app.get("/")
async def index():
    html = INDEX_HTML.replace("__DIGITS__", str(PASSCODE_DIGITS))
    return HTMLResponse(html)


INDEX_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ReachMyPC</title>
<style>
  body { margin:0; background:#0d0d0f; color:#e8e8ea; font-family: system-ui, sans-serif; }
  #login { display:flex; flex-direction:column; align-items:center; justify-content:center;
           height:100vh; gap:18px; }
  #login h2 { font-weight:600; letter-spacing:.5px; }
  #code { font-size:34px; letter-spacing:14px; text-align:center; width:190px; padding:12px;
          border-radius:10px; border:1px solid #333; background:#16161a; color:#fff; }
  #go { font-size:17px; padding:11px 30px; border-radius:10px; border:none;
        background:#3ddc84; color:#04130a; cursor:pointer; font-weight:600; }
  #err { color:#ff6b6b; height:20px; font-size:14px; }
  #viewer { display:none; }
  #bar { position:fixed; top:0; left:0; right:0; display:none; gap:10px; align-items:center;
         padding:6px 10px; background:rgba(0,0,0,.55); font-size:13px; z-index:5; }
  #bar button { padding:4px 12px; border-radius:6px; border:1px solid #444;
                background:#1c1c20; color:#eee; cursor:pointer; }
  #screen { display:block; max-width:100%; max-height:100vh; margin:0 auto;
            cursor:crosshair; outline:none; }
  #clipPanel { position:fixed; top:40px; left:10px; display:none; flex-direction:column;
               gap:6px; padding:10px; background:#16161a; border:1px solid #333;
               border-radius:10px; z-index:6; width:280px; }
  #clipText { width:100%; height:90px; resize:vertical; background:#0d0d0f; color:#eee;
              border:1px solid #333; border-radius:6px; padding:6px; font-size:13px; }
  #clipPanel .row { display:flex; gap:6px; }
  #clipPanel button { flex:1; padding:5px; border-radius:6px; border:1px solid #444;
                      background:#1c1c20; color:#eee; cursor:pointer; }
  #filePanel { position:fixed; top:40px; left:10px; display:none; flex-direction:column;
               gap:8px; padding:10px; background:#16161a; border:1px solid #333;
               border-radius:10px; z-index:6; width:300px; }
  #filePanel .row { display:flex; gap:6px; align-items:center; }
  #filePanel button { padding:5px 10px; border-radius:6px; border:1px solid #444;
                      background:#1c1c20; color:#eee; cursor:pointer; }
  #fileInput { flex:1; color:#bbb; font-size:12px; }
  #fileList { list-style:none; margin:0; padding:0; max-height:200px; overflow-y:auto; }
  #fileList li { display:flex; justify-content:space-between; align-items:center;
                 gap:8px; padding:5px 6px; border-radius:6px; font-size:12px; }
  #fileList li:nth-child(odd) { background:#0d0d0f; }
  #fileList a { color:#3ddc84; text-decoration:none; cursor:pointer; }
  #fileList .sz { color:#888; font-size:11px; }
  #fileStatus { color:#888; font-size:11px; min-height:14px; }
</style>
</head>
<body>
  <div id="login">
    <h2>ReachMyPC</h2>
    <input id="code" inputmode="numeric" maxlength="__DIGITS__" placeholder="----" autofocus>
    <button id="go">Connect</button>
    <div id="err"></div>
  </div>

  <div id="viewer">
    <div id="bar">
      <button id="fs">Fullscreen</button>
      <button id="clip">Clipboard</button>
      <button id="files">Files</button>
      <span id="status">connecting...</span>
    </div>
    <div id="clipPanel">
      <textarea id="clipText" placeholder="Text bridge between your device and the remote PC"></textarea>
      <div class="row">
        <button id="clipGet">From PC</button>
        <button id="clipSend">To PC</button>
      </div>
    </div>
    <div id="filePanel">
      <div class="row">
        <input id="fileInput" type="file" multiple>
        <button id="fileUpload">Send</button>
      </div>
      <div id="fileStatus"></div>
      <div class="row" style="justify-content:space-between">
        <span style="color:#aaa;font-size:12px">Files on PC</span>
        <button id="fileRefresh">Refresh</button>
      </div>
      <ul id="fileList"></ul>
    </div>
    <canvas id="screen" tabindex="0"></canvas>
  </div>

<script>
let token = null;
const loginEl = document.getElementById('login');
const viewerEl = document.getElementById('viewer');
const canvas = document.getElementById('screen');
const ctx = canvas.getContext('2d');
const errEl = document.getElementById('err');
const statusEl = () => document.getElementById('status');

async function connect() {
  const code = document.getElementById('code').value;
  let r;
  try {
    r = await fetch('/login', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({passcode: code})
    });
  } catch (e) { errEl.textContent = 'Connection failed'; return; }
  if (!r.ok) {
    errEl.textContent = r.status === 429 ? 'Too many attempts - wait 30s' : 'Wrong passcode';
    return;
  }
  token = (await r.json()).token;
  loginEl.style.display = 'none';
  viewerEl.style.display = 'block';
  document.getElementById('bar').style.display = 'flex';
  startScreen();
  startInput();
  canvas.focus();
}
document.getElementById('go').onclick = connect;
document.getElementById('code').addEventListener('keydown', e => { if (e.key === 'Enter') connect(); });

function wsURL(path) {
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  return `${proto}://${location.host}${path}?token=${token}`;
}

function startScreen() {
  const ws = new WebSocket(wsURL('/ws/screen'));
  ws.binaryType = 'blob';
  ws.onopen = () => statusEl().textContent = 'connected';
  ws.onmessage = async (ev) => {
    const bmp = await createImageBitmap(ev.data);
    if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
      canvas.width = bmp.width; canvas.height = bmp.height;
    }
    ctx.drawImage(bmp, 0, 0);
    bmp.close();
  };
  ws.onclose = (ev) => {
    statusEl().textContent = 'disconnected';
    if (ev.code === 4001) {
      showEnded('Session timed out');
    }
  };
}

function showEnded(msg) {
  if (inputWs) { try { inputWs.close(); } catch {} }
  document.getElementById('clipPanel').style.display = 'none';
  const o = document.createElement('div');
  o.style.cssText = 'position:fixed;inset:0;display:flex;flex-direction:column;' +
    'align-items:center;justify-content:center;gap:16px;background:rgba(0,0,0,.85);z-index:20';
  o.innerHTML = '<h2>' + msg + '</h2>' +
    '<button style="font-size:16px;padding:10px 26px;border-radius:8px;border:none;' +
    'background:#3ddc84;color:#04130a;cursor:pointer;font-weight:600">Log in again</button>';
  o.querySelector('button').onclick = () => location.reload();
  document.body.appendChild(o);
}

let inputWs = null;
function send(obj) { if (inputWs && inputWs.readyState === 1) inputWs.send(JSON.stringify(obj)); }

function norm(e) {
  const r = canvas.getBoundingClientRect();
  const x = (e.clientX - r.left) / r.width;
  const y = (e.clientY - r.top) / r.height;
  return { x: Math.min(1, Math.max(0, x)), y: Math.min(1, Math.max(0, y)) };
}

let lastMove = 0;
function startInput() {
  inputWs = new WebSocket(wsURL('/ws/input'));

  inputWs.onmessage = (ev) => {
    let msg; try { msg = JSON.parse(ev.data); } catch { return; }
    if (msg.type === 'clipboard') {
      document.getElementById('clipText').value = msg.text || '';
      if (navigator.clipboard && msg.text) {
        navigator.clipboard.writeText(msg.text).catch(() => {});
      }
    }
  };

  canvas.addEventListener('mousemove', e => {
    const now = performance.now();
    if (now - lastMove < 16) return;   // throttle to ~60/s
    lastMove = now;
    const p = norm(e); send({ type:'move', x:p.x, y:p.y });
  });
  canvas.addEventListener('mousedown', e => { e.preventDefault(); const p = norm(e);
    send({ type:'down', x:p.x, y:p.y, button:e.button }); canvas.focus(); });
  canvas.addEventListener('mouseup', e => { e.preventDefault(); const p = norm(e);
    send({ type:'up', x:p.x, y:p.y, button:e.button }); });
  canvas.addEventListener('contextmenu', e => e.preventDefault());
  canvas.addEventListener('wheel', e => { e.preventDefault(); send({ type:'wheel', dy:e.deltaY }); },
    { passive:false });

  canvas.addEventListener('keydown', e => { e.preventDefault(); send({ type:'keydown', key:e.key }); });
  canvas.addEventListener('keyup', e => { e.preventDefault(); send({ type:'keyup', key:e.key }); });
}

document.getElementById('fs').onclick = () => { if (canvas.requestFullscreen) canvas.requestFullscreen(); };

const clipPanel = document.getElementById('clipPanel');
const clipText = document.getElementById('clipText');
document.getElementById('clip').onclick = () => {
  clipPanel.style.display = clipPanel.style.display === 'flex' ? 'none' : 'flex';
};
document.getElementById('clipGet').onclick = () => send({ type: 'clipboard_get' });
document.getElementById('clipSend').onclick = () => {
  send({ type: 'clipboard_set', text: clipText.value });
};

// ----------------------------- File transfer -----------------------------
const filePanel = document.getElementById('filePanel');
const fileInput = document.getElementById('fileInput');
const fileStatus = document.getElementById('fileStatus');
const fileList = document.getElementById('fileList');

function fmtSize(n) {
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
  if (n < 1073741824) return (n / 1048576).toFixed(1) + ' MB';
  return (n / 1073741824).toFixed(2) + ' GB';
}

document.getElementById('files').onclick = () => {
  const open = filePanel.style.display !== 'flex';
  filePanel.style.display = open ? 'flex' : 'none';
  if (open) refreshFiles();
};

async function refreshFiles() {
  try {
    const r = await fetch('/files?token=' + token);
    const d = await r.json();
    fileList.innerHTML = '';
    if (!d.ok || !d.files.length) {
      fileList.innerHTML = '<li style="color:#888">no files yet</li>';
      return;
    }
    for (const f of d.files) {
      const li = document.createElement('li');
      const a = document.createElement('a');
      a.textContent = f.name;
      a.onclick = () => downloadFile(f.name);
      const sz = document.createElement('span');
      sz.className = 'sz';
      sz.textContent = fmtSize(f.size);
      li.appendChild(a); li.appendChild(sz);
      fileList.appendChild(li);
    }
  } catch (e) { fileStatus.textContent = 'list failed'; }
}

function downloadFile(name) {
  const a = document.createElement('a');
  a.href = '/download?token=' + token + '&name=' + encodeURIComponent(name);
  a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
}

document.getElementById('fileUpload').onclick = async () => {
  const files = fileInput.files;
  if (!files.length) { fileStatus.textContent = 'pick a file first'; return; }
  for (let i = 0; i < files.length; i++) {
    const f = files[i];
    fileStatus.textContent = 'uploading ' + f.name + ' (' + (i + 1) + '/' + files.length + ')…';
    const fd = new FormData();
    fd.append('file', f);
    try {
      const r = await fetch('/upload?token=' + token, { method: 'POST', body: fd });
      if (!r.ok) {
        const d = await r.json().catch(() => ({}));
        fileStatus.textContent = 'failed: ' + (d.error || r.status);
        return;
      }
    } catch (e) { fileStatus.textContent = 'upload failed'; return; }
  }
  fileStatus.textContent = 'done';
  fileInput.value = '';
  refreshFiles();
};

document.getElementById('fileRefresh').onclick = refreshFiles;
</script>
</body>
</html>"""


def _lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def _find_cloudflared():
    # Prefer the copy bundled inside the exe (PyInstaller _MEIPASS) or sitting
    # next to it, so the app behaves identically everywhere regardless of whether
    # cloudflared happens to be installed on the host's PATH.
    name = "cloudflared.exe" if sys.platform == "win32" else "cloudflared"
    bases = [
        getattr(sys, "_MEIPASS", None),                         # onefile extract dir
        os.path.dirname(os.path.abspath(sys.executable)),       # next to the exe
        os.path.dirname(os.path.abspath(sys.argv[0])),
    ]
    for base in bases:
        if not base:
            continue
        cand = os.path.join(base, name)
        if os.path.exists(cand):
            return cand
    # Fall back to PATH only if nothing was bundled.
    return shutil.which("cloudflared")


def start_tunnel(port, on_url=None, on_error=None):
    """Start a free Cloudflare quick tunnel; call on_url(url) when the public URL is found."""
    exe = _find_cloudflared()
    if not exe:
        if on_error:
            on_error("cloudflared not found")
        return None
    # Hide the cloudflared console window on Windows.
    creationflags = 0
    startupinfo = None
    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NO_WINDOW
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE

    proc = subprocess.Popen(
        [exe, "tunnel", "--no-autoupdate", "--url", f"http://localhost:{port}"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
        creationflags=creationflags, startupinfo=startupinfo,
    )

    def _reader():
        # matches both plain-text and JSON log output from cloudflared
        pat = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
        found = False
        for line in proc.stdout:
            m = pat.search(line)
            if m:
                found = True
                if on_url:
                    on_url(m.group(0))
                break
        if not found and on_error:
            on_error("tunnel failed")

    threading.Thread(target=_reader, daemon=True).start()
    return proc


# ----------------------------- GUI -----------------------------------
BG       = "#0d0d0f"
SURFACE  = "#16161a"
BORDER   = "#2a2a30"
FG       = "#e8e8ea"
MUTED    = "#888890"
ACCENT   = "#3ddc84"
RED      = "#ff6b6b"

def run_gui(ip, log):
    """Build the dark-themed GUI: a settings form, then a status view after Start.

    Nothing is persisted — every launch shows fresh defaults. The server (and the
    screen-capture / tunnel threads) only start once the user clicks Start, so the
    settings they pick actually take effect.
    """
    small = ("Segoe UI", 9)
    mono  = ("Consolas", 11)

    root = tk.Tk()
    root.title("ReachMyPC")
    root.configure(bg=BG)
    root.resizable(False, False)

    # Window / taskbar icon. The .ico is bundled next to the script or inside the
    # PyInstaller onefile extract dir (_MEIPASS); ignore if it can't be found.
    for _base in (getattr(sys, "_MEIPASS", None),
                  os.path.dirname(os.path.abspath(sys.argv[0])),
                  os.path.dirname(os.path.abspath(__file__))):
        if _base:
            _ico = os.path.join(_base, "ReachMyPC.ico")
            if os.path.exists(_ico):
                try:
                    root.iconbitmap(_ico)
                except Exception:
                    pass
                break

    state = {"tunnel_proc": None, "started": False}

    settings_frame = tk.Frame(root, bg=BG)
    status_frame   = tk.Frame(root, bg=BG)
    settings_frame.pack(fill="both", expand=True)

    # ============================ SETTINGS SCREEN ============================
    tk.Label(settings_frame, text="ReachMyPC", font=("Segoe UI", 16, "bold"),
             bg=BG, fg=FG).pack(anchor="w", padx=20, pady=(18, 0))
    tk.Label(settings_frame, text="configure, then Start",
             font=small, bg=BG, fg=MUTED).pack(anchor="w", padx=20)
    tk.Frame(settings_frame, bg=BORDER, height=1).pack(fill="x", padx=20, pady=(8, 12))

    fields = {}

    def add_field(label, default):
        fr = tk.Frame(settings_frame, bg=BG)
        fr.pack(fill="x", padx=20, pady=3)
        tk.Label(fr, text=label, width=17, anchor="w",
                 font=small, bg=BG, fg=MUTED).pack(side="left")
        var = tk.StringVar(value=str(default))
        e = tk.Entry(fr, textvariable=var, font=mono, bg=SURFACE, fg=FG,
                     insertbackground=FG, relief="flat", highlightthickness=1,
                     highlightbackground=BORDER, highlightcolor=ACCENT)
        e.pack(side="left", fill="x", expand=True, ipady=3)
        fields[label] = var
        return var

    add_field("Port", PORT)
    add_field("Monitor index", MONITOR_INDEX)
    add_field("Target FPS", TARGET_FPS)
    add_field("JPEG quality", JPEG_QUALITY)
    add_field("Scale", SCALE)
    add_field("Passcode length", PASSCODE_DIGITS)
    add_field("Idle timeout (min)", SESSION_IDLE_MINUTES)

    # Cloudflare tunnel toggle
    tunnel_cfg = tk.BooleanVar(value=ENABLE_TUNNEL)
    fr = tk.Frame(settings_frame, bg=BG)
    fr.pack(fill="x", padx=20, pady=3)
    tk.Label(fr, text="Cloudflare tunnel", width=17, anchor="w",
             font=small, bg=BG, fg=MUTED).pack(side="left")
    tk.Checkbutton(fr, variable=tunnel_cfg, bg=BG, fg=FG, selectcolor=SURFACE,
                   activebackground=BG, activeforeground=FG, relief="flat",
                   bd=0, highlightthickness=0,
                   text="public URL").pack(side="left")

    # Save folder + Browse
    folder_var = tk.StringVar(value=TRANSFER_DIR)
    fr = tk.Frame(settings_frame, bg=BG)
    fr.pack(fill="x", padx=20, pady=3)
    tk.Label(fr, text="Save folder", width=17, anchor="w",
             font=small, bg=BG, fg=MUTED).pack(side="left")
    tk.Entry(fr, textvariable=folder_var, font=("Consolas", 9), bg=SURFACE, fg=FG,
             insertbackground=FG, relief="flat", highlightthickness=1,
             highlightbackground=BORDER, highlightcolor=ACCENT).pack(
                 side="left", fill="x", expand=True, ipady=3)

    def _browse():
        d = filedialog.askdirectory(parent=root,
                                    initialdir=folder_var.get() or os.path.expanduser("~"))
        if d:
            folder_var.set(d)

    tk.Button(fr, text="…", font=("Segoe UI", 9), bg=SURFACE, fg=FG,
              activebackground=BORDER, activeforeground=FG, relief="flat", bd=0,
              padx=10, cursor="hand2", command=_browse).pack(side="left", padx=(6, 0))

    err_lbl = tk.Label(settings_frame, text="", font=small, bg=BG, fg=RED,
                       wraplength=320, justify="left")
    err_lbl.pack(anchor="w", padx=20, pady=(8, 0))

    # ============================ STATUS SCREEN =============================
    def show_status():
        settings_frame.pack_forget()
        status_frame.pack(fill="both", expand=True)

        hdr = tk.Frame(status_frame, bg=BG)
        hdr.pack(fill="x", padx=20, pady=(18, 4))
        tk.Label(hdr, text="ReachMyPC", font=("Segoe UI", 16, "bold"),
                 bg=BG, fg=FG).pack(side="left")
        tk.Label(hdr, text="●", font=("Segoe UI", 12), bg=BG, fg=ACCENT).pack(
            side="left", padx=(10, 4))
        tk.Label(hdr, text="running", font=small, bg=BG, fg=ACCENT).pack(side="left")
        tk.Frame(status_frame, bg=BORDER, height=1).pack(fill="x", padx=20, pady=(6, 12))

        def add_row(label, value, copyable=True, value_color=FG):
            frame = tk.Frame(status_frame, bg=BG)
            frame.pack(fill="x", padx=20, pady=3)
            tk.Label(frame, text=label, width=9, anchor="w",
                     font=small, bg=BG, fg=MUTED).pack(side="left")
            var = tk.StringVar(value=value)
            tk.Label(frame, textvariable=var, anchor="w",
                     font=mono, bg=BG, fg=value_color).pack(side="left", expand=True, fill="x")
            if copyable:
                def _copy(v=var):
                    root.clipboard_clear()
                    root.clipboard_append(v.get())
                    btn.configure(text="✓", fg=ACCENT)
                    root.after(1200, lambda: btn.configure(text="copy", fg=MUTED))
                btn = tk.Button(frame, text="copy", font=("Segoe UI", 8),
                                bg=SURFACE, fg=MUTED, activebackground=BORDER,
                                activeforeground=FG, relief="flat", bd=0,
                                padx=8, pady=2, cursor="hand2", command=_copy)
                btn.pack(side="right", padx=(6, 0))
            return var

        add_row("Local", f"http://127.0.0.1:{PORT}")
        add_row("LAN",   f"http://{ip}:{PORT}")
        tvar = add_row("Tunnel", "connecting…" if ENABLE_TUNNEL else "disabled",
                       value_color=MUTED)
        add_row("Passcode", PASSCODE, value_color=ACCENT)
        add_row("Save to", TRANSFER_DIR, value_color=MUTED)
        add_row("Idle out", f"{SESSION_IDLE_MINUTES} min", copyable=False, value_color=MUTED)

        tk.Frame(status_frame, bg=BORDER, height=1).pack(fill="x", padx=20, pady=(12, 8))
        tk.Label(status_frame, text="share Tunnel URL + Passcode for remote access",
                 font=("Segoe UI", 8), bg=BG, fg=MUTED).pack(pady=(0, 14))
        return tvar

    # ============================ START LOGIC ==============================
    def do_start():
        global PORT, MONITOR_INDEX, TARGET_FPS, JPEG_QUALITY, SCALE
        global PASSCODE_DIGITS, SESSION_IDLE_MINUTES, SESSION_IDLE_SECONDS
        global ENABLE_TUNNEL, TRANSFER_DIR, PASSCODE
        try:
            port    = int(fields["Port"].get())
            mon     = int(fields["Monitor index"].get())
            fps     = max(1, int(fields["Target FPS"].get()))
            quality = min(95, max(1, int(fields["JPEG quality"].get())))
            scale   = float(fields["Scale"].get())
            digits  = max(4, int(fields["Passcode length"].get()))
            idle    = max(1, int(fields["Idle timeout (min)"].get()))
        except ValueError:
            err_lbl.config(text="All numeric fields must be valid numbers.")
            return
        if not (1 <= port <= 65535):
            err_lbl.config(text="Port must be 1–65535.")
            return
        if scale <= 0 or scale > 1:
            err_lbl.config(text="Scale must be between 0 and 1.")
            return
        folder = folder_var.get().strip()
        if not folder:
            err_lbl.config(text="Choose a save folder.")
            return
        try:
            os.makedirs(folder, exist_ok=True)
        except Exception as e:
            err_lbl.config(text=f"Can't use that folder: {e}")
            return

        # Commit settings to the module globals the server/threads read.
        PORT, MONITOR_INDEX, TARGET_FPS = port, mon, fps
        JPEG_QUALITY, SCALE, PASSCODE_DIGITS = quality, scale, digits
        SESSION_IDLE_MINUTES = idle
        SESSION_IDLE_SECONDS = idle * 60
        ENABLE_TUNNEL = bool(tunnel_cfg.get())
        TRANSFER_DIR = folder
        PASSCODE = f"{secrets.randbelow(10 ** digits):0{digits}d}"
        state["started"] = True
        log(f"start: port={PORT} fps={TARGET_FPS} tunnel={ENABLE_TUNNEL} dir={TRANSFER_DIR}")

        # Capture + reaper threads read the chosen settings now that they're set.
        threading.Thread(target=_capture_loop, daemon=True).start()
        threading.Thread(target=_reaper_loop, daemon=True).start()

        tvar = show_status()

        def _on_tunnel_url(url):
            root.after(0, lambda: tvar.set(url))

        def _on_tunnel_error(msg):
            root.after(0, lambda: tvar.set(msg))

        state["tunnel_proc"] = (
            start_tunnel(PORT, on_url=_on_tunnel_url, on_error=_on_tunnel_error)
            if ENABLE_TUNNEL else None
        )

        def _serve():
            loop = None
            try:
                log("serve thread entered")
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                config = uvicorn.Config(app, host=HOST, port=PORT,
                                        log_level="warning", log_config=None)
                server = uvicorn.Server(config)
                # uvicorn's signal handlers only work on the main thread.
                server.install_signal_handlers = lambda: None
                log(f"starting uvicorn on {HOST}:{PORT}")
                loop.run_until_complete(server.serve())
                log("uvicorn exited cleanly")
            except Exception as exc:
                import traceback
                log(f"CRASH: {exc}\n{traceback.format_exc()}")
                root.after(0, lambda: tvar.set("server error — see log"))
            finally:
                if loop is not None:
                    loop.close()
                if state["tunnel_proc"]:
                    state["tunnel_proc"].terminate()

        threading.Thread(target=_serve, daemon=True).start()

    start_btn = tk.Button(settings_frame, text="Start", font=("Segoe UI", 11, "bold"),
                          bg=ACCENT, fg="#04130a", activebackground="#34c476",
                          activeforeground="#04130a", relief="flat", bd=0,
                          pady=8, cursor="hand2", command=do_start)
    start_btn.pack(fill="x", padx=20, pady=(10, 16))

    # ============================ CLOSE HANDLER ============================
    def _on_close():
        if not state["started"]:
            root.destroy()
            return
        if messagebox.askokcancel(
            "Quit ReachMyPC",
            "Quit ReachMyPC?\n\nAny active remote sessions will be disconnected.",
            icon="warning", default="cancel", parent=root,
        ):
            log("user confirmed exit")
            if state["tunnel_proc"]:
                try:
                    state["tunnel_proc"].terminate()
                except Exception:
                    pass
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", _on_close)
    root.minsize(380, 0)
    return root


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()   # required for PyInstaller onefile on Windows

    # Log file next to the exe so we can diagnose failures in the compiled build.
    # NOTE: we deliberately DON'T use the `logging` module here — uvicorn.Config
    # calls dictConfig() which tears down logging handlers, silently swallowing
    # any later log records. A plain append-and-flush writer can't be clobbered.
    _exe_dir = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    _log_path = os.path.join(_exe_dir, "ReachMyPC.log")
    try:
        open(_log_path, "w").close()   # truncate at startup
    except Exception:
        pass

    def _log(msg):
        try:
            with open(_log_path, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%H:%M:%S')}  {msg}\n")
                f.flush()
        except Exception:
            pass

    _log(f"startup  frozen={getattr(sys, 'frozen', False)}  exe_dir={_exe_dir}")

    # On Windows the default ProactorEventLoop doesn't support all uvicorn/websocket
    # internals reliably. SelectorEventLoop is the safe choice for server workloads.
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    root = run_gui(_lan_ip(), _log)
    root.mainloop()
