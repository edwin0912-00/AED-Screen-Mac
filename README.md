# AED Screen

Use Safari on an iPhone as a second display for your Mac. Open the menu bar panel, scan the QR code and move a window onto the new desktop.

> **Use a trusted private network.** The server listens on all interfaces at `0.0.0.0:8080` by default. The HTTP controls have no authentication or TLS. Anyone who can reach the server can view the stream and switch its source to the main Mac screen. The QR code is a link, not an access check. Keep the port off the public internet and quit the app when finished.

| Mac web control panel (`/`) | Mobile Safari viewer (`/view`, idle state) |
| --- | --- |
| ![AED Screen control panel](docs/control-panel.png) | ![AED Screen mobile viewer idle screen](docs/viewer-idle.png) |

*Screenshots captured from the actual `CONTROL_HTML` and `VIEWER_HTML` in `server.py` against an isolated synthetic `/api/state` fixture (`http://192.0.2.10:8080/view`, `1280×800`, `autoconnect: false`), with real network disabled and no live virtual display created.*

## How it works

1. **Virtual display helper (`virtualdisplay/aed_vd.m`)** — Creates an extended non-mirrored `CGVirtualDisplay` (1:1 non-Retina scaling) and supports live orientation changes via stdin `RESIZE <w> <h>`. The display disappears automatically when the helper exits.
2. **WebRTC backend (`server.py`)** — Captures frames via `mss` + Quartz, crops odd display heights to even dimensions for `libx264`, streams up to 8 Mbps H.264 over `aiortc`, and serves `/` (control panel), `/view` (Safari viewer with `16:9` / `Full · Island` modes and orientation toggle), `/offer`, `/api/state`, `/api/config`, `/api/vd/create`, `/api/vd/remove`, and `/qr.svg`.
3. **Menu bar launcher (`menubar/AppDelegate.swift`)** — macOS `NSStatusItem` + `NSPopover` app (`LSUIElement`) that starts `run_backend.sh`, polls `http://127.0.0.1:8080/api/state`, renders the QR code via `CIQRCodeGenerator`, and stops the backend on Quit. Keep this folder at `~/aed-screen` when using the menu bar launcher.

## Quick start (local macOS)

Use an Apple silicon Mac running macOS 13 or later with Xcode Command Line Tools (`clang`, `swiftc`) and Python 3.10+. Grant **Screen Recording** permission to your terminal app in *System Settings → Privacy & Security → Screen Recording*, and connect both devices to the same private Wi-Fi network. The launcher expects this checkout at `~/aed-screen`.

```bash
cd ~/aed-screen
./start.sh
```

`start.sh` compiles `virtualdisplay/aed_vd`, creates `.venv` and installs `requirements.txt`, builds `menubar/AEDScreenBar.app`, and opens it in the macOS menu bar. Scan the QR code on iPhone to open `/view`.

### Run the backend directly

After the first build, quit the menu bar app before trying one of these commands from the repository root. The menu bar launcher uses port 8080 and does not forward shell overrides through `open`.

```bash
WIDTH=1920 HEIGHT=1080 REFRESH=60 .venv/bin/python server.py
FPS=30 SCALE=1.0 PORT=8080 .venv/bin/python server.py
CREATE_DISPLAY=0 DISPLAY_NAME="LG" .venv/bin/python server.py
```

The last command selects an existing screen. Check the source before sharing. The Ukrainian interface streams video only. Audio and touch input are unavailable. The screenshots use simulated state with display dimensions inside a collapsed panel. They do not verify a live Safari connection or the native popover. The virtual display helper relies on a private macOS API.

## Offline syntax & endpoint verification (no hardware or network)

Run from `aed-screen/`:

```bash
python3 -B -c '
import ast, pathlib
src = pathlib.Path("server.py").read_text("utf-8")
tree = ast.parse(src)
routes = [l.strip() for l in src.splitlines() if "app.router.add_" in l]
print("server.py AST ok, routes:", len(routes))
for r in routes:
    print(" ", r)
'
```

Verified output:

```text
server.py AST ok, routes: 8
  app.router.add_get("/", control)
  app.router.add_get("/view", view)
  app.router.add_post("/offer", offer)
  app.router.add_get("/api/state", api_state)
  app.router.add_post("/api/vd/create", api_vd_create)
  app.router.add_post("/api/vd/remove", api_vd_remove)
  app.router.add_post("/api/config", api_config)
  app.router.add_get("/qr.svg", qr_svg)
```

## Files

- `server.py` — `aiohttp` + `aiortc` WebRTC server, screen capture, `/` control UI, and `/view` mobile viewer.
- `virtualdisplay/aed_vd.m` — Objective-C `CGVirtualDisplay` helper with stdin `RESIZE` support.
- `menubar/AppDelegate.swift`, `menubar/Info.plist`, `menubar/build.sh` — Swift menu bar app (`AEDScreenBar.app`).
- `menubar/mascot_reference.html` — Waiting mascot HTML/CSS/JS reference.
- `start.sh`, `run_backend.sh`, `requirements.txt` — Build and launch scripts plus Python dependencies.
- `LICENSE` — MIT license.
- `docs/control-panel.png`, `docs/viewer-idle.png` — Synthetic-fixture UI captures from `server.py`.

## Credits

[Application code](LICENSE) · MIT. Thanks to aiortc and PyAV contributors (BSD-3-Clause), NumPy and Python QR Code (BSD terms), aio-libs (aiohttp, Apache-2.0), MSS and PyObjC (MIT). Check your FFmpeg build separately. Apple supplies the system frameworks, including the private virtual display API.

**Project maintainer** · [Edwin Novak](https://github.com/edwin0912-00) · [MIT](LICENSE). Existing contributor and third-party notices remain in effect.
