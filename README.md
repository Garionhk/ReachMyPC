<p align="center">
  <img src="icons/icon_128.png" alt="ReachMyPC" width="96" height="96">
</p>

<h1 align="center">ReachMyPC</h1>

<p align="center">
  A single-file, browser-based remote desktop for Windows.<br>
  No install, no account — just run it and connect with a passcode.
</p>

---

## What it is

ReachMyPC turns any Windows PC into a remote desktop you can reach from any
browser — your phone, a tablet, or another computer. It streams the screen as
JPEG-over-WebSocket and relays mouse, keyboard, clipboard, and files back to the
host. Everything ships in **one `.exe`** (the Cloudflare tunnel binary is bundled
inside), so you can drop it on a machine and run it with zero setup.

## Features

- **Browser client** — the remote side needs nothing but a web browser.
- **Full remote control** — mouse movement, clicks, scroll, and keyboard input,
  including special keys and modifiers.
- **Live screen streaming** — adjustable FPS, JPEG quality, and scale to balance
  smoothness against bandwidth.
- **Clipboard bridge** — copy text both directions between your device and the PC.
- **File transfer** — upload to the PC and download from it, with no file-size
  limit; active transfers never get cut off by the idle timeout.
- **Public access via Cloudflare tunnel** — get a shareable `https://…trycloudflare.com`
  URL with no port forwarding. The tunnel binary is embedded in the exe.
- **Passcode protection** — a fresh random passcode every launch, with lockout
  after repeated wrong attempts and an automatic idle session timeout.
- **Dark-themed GUI** — configure port, monitor, quality, passcode length, save
  folder, and tunnel on/off, then click **Start**. Nothing is persisted; every
  launch begins fresh.

## Quick start

### Run from source

```bash
pip install fastapi "uvicorn[standard]" mss pillow pynput pyperclip python-multipart
python ReachMyPC.py
```

Adjust the settings in the window, click **Start**, then open the shown URL in a
browser and enter the passcode.

> For a public URL, drop
> [`cloudflared.exe`](https://github.com/cloudflare/cloudflared/releases) next to
> the script (or leave the tunnel disabled for LAN-only use).

### Build the standalone exe

1. Put `cloudflared.exe` next to `build.bat` (so it gets bundled).
2. Run `build.bat`.
3. Ship `dist\ReachMyPC.exe` — a single self-contained file.

## How it works

| Layer        | Tech                                            |
|--------------|-------------------------------------------------|
| Screen grab  | [`mss`](https://pypi.org/project/mss/) + Pillow |
| Transport    | FastAPI + WebSocket (JPEG frames + input events)|
| Input replay | [`pynput`](https://pypi.org/project/pynput/)    |
| Public URL   | Cloudflare quick tunnel (`cloudflared`)         |
| GUI          | Tkinter (dark theme)                            |
| Packaging    | PyInstaller (onefile)                           |

## Security notes

- The passcode is randomized on every launch; use a longer passcode (6+ digits)
  when exposing the PC to the internet.
- Sessions log out automatically after an idle period.
- File transfers are sandboxed to the chosen save folder (path-traversal safe).
- A public Cloudflare quick tunnel makes the machine reachable from anywhere —
  only share the URL and passcode with people you trust, and stop the app when
  you're done.

## License

See [LICENSE](LICENSE).
