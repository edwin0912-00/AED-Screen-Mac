#!/usr/bin/env python3
"""
AED Screen — лайтовий WebRTC-стрімер екрана з Mac на iPhone.

За замовчуванням створює власний ВІРТУАЛЬНИЙ дисплей (extended) через нативний
helper virtualdisplay/aed_vd і транслює його по WebRTC у Safari на iPhone у тій
самій Wi-Fi. Жодних сторонніх застосунків (BetterDisplay тощо) не потрібно.

Запуск:
    python3 server.py                  # авто: створити віртуальний екран і стрімити
    CREATE_DISPLAY=0 python3 server.py # не створювати, стрімити наявний дисплей
    DISPLAY_NAME="LG" python3 server.py# стрімити конкретний наявний дисплей
    WIDTH=1920 HEIGHT=1080 FPS=30 python3 server.py
"""

import asyncio
import atexit
import fractions
import json
import os
import socket
import subprocess
import sys
import threading
import time

import numpy as np
import qrcode
from aiohttp import web
from aiortc import RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from aiortc.rtcrtpsender import RTCRtpSender
from av import VideoFrame

# --- H264 quality bump (safe) ---------------------------------------------
# aiortc hard-caps H264 bitrate at ~3 Mbps. Для екранного контенту це мало —
# піднімаємо стелю до 8 Mbps (кольори/чіткість). Профіль лишаємо Baseline:
# aiortc анонсує в SDP profile-level-id=42e01f (Baseline 3.1), а High тут НЕ
# декодується браузером → чорний екран. Тому міняємо ЛИШЕ константи бітрейту,
# не чіпаючи сам енкодер (так безпечно, без реімплементації внутрішніх методів).
# HEVC/H.265 aiortc не підтримує (немає RTP-шару RFC 7798).
import aiortc.codecs.h264 as _h264codec
_h264codec.DEFAULT_BITRATE = 4_000_000   # 4 Mbps старт
_h264codec.MAX_BITRATE     = 8_000_000   # 8 Mbps стеля (краще кольори/чіткість)
_h264codec.MIN_BITRATE     = 1_000_000   # 1 Mbps підлога
# --------------------------------------------------------------------------

try:
    import mss
except Exception as e:  # noqa
    print("Потрібен пакет 'mss'. Встанови: pip install mss", file=sys.stderr)
    raise

VIDEO_CLOCK_RATE = 90000

PORT = int(os.environ.get("PORT", "8080"))
FPS = int(os.environ.get("FPS", "30"))
SCALE = float(os.environ.get("SCALE", "1.0"))  # 1.0 = нативна роздільність
DISPLAY_INDEX_ENV = os.environ.get("DISPLAY_INDEX")  # 1-based індекс у показаному списку
DISPLAY_NAME_ENV = os.environ.get("DISPLAY_NAME")  # підрядок назви, напр. "LG"
CREATE_DISPLAY = os.environ.get("CREATE_DISPLAY", "1") == "1"
VD_WIDTH = int(os.environ.get("WIDTH", "1280"))
VD_HEIGHT = int(os.environ.get("HEIGHT", "800"))
VD_REFRESH = int(os.environ.get("REFRESH", "60"))
VD_NAME = os.environ.get("VD_NAME", "AED Screen")
HELPER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "virtualdisplay", "aed_vd")

pcs = set()
# Рантайм-стан, яким керує панель оператора (UI на /).
STATE = {
    "vd": None,           # екземпляр VirtualDisplay або None
    "source": "virtual",  # "virtual" | <CGDirectDisplayID int> наявного дисплея
    "width": VD_WIDTH,
    "height": VD_HEIGHT,
    "refresh": VD_REFRESH,
    "fps": FPS,
    "scale": SCALE,
    "autoconnect": True,  # глядач підключається сам, без тапу
    "mode": "fit",        # режим глядача: "fit" (16:9) | "fill" (Dynamic Island)
    "last_device": None,  # останнього підключеного пристрою {label, ip, ts}
}


# --------------------------------------------------------------------------- #
# Власний віртуальний дисплей (нативний helper, без сторонніх застосунків)
# --------------------------------------------------------------------------- #
class VirtualDisplay:
    """Запускає helper aed_vd, який створює віртуальний extended-дисплей.
    Дисплей живе, доки живий процес helper; stop() його прибирає."""

    def __init__(self, w, h, hz, name="AED Screen"):
        self.args = [HELPER_PATH, str(w), str(h), str(hz), name]
        self.proc = None
        self.display_id = None

    def start(self, timeout=8.0):
        if not os.path.exists(HELPER_PATH):
            print(f"⚠️  helper не зібрано: {HELPER_PATH}\n"
                  f"    Зібери: clang -fobjc-arc -framework Foundation "
                  f"-framework CoreGraphics -o {HELPER_PATH} {HELPER_PATH}.m",
                  file=sys.stderr)
            return None
        self.proc = subprocess.Popen(
            self.args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            line = self.proc.stdout.readline()
            if line.startswith("DISPLAY_ID"):
                self.display_id = int(line.split()[1])
                atexit.register(self.stop)
                return self.display_id
            if line == "" and self.proc.poll() is not None:
                err = self.proc.stderr.read().strip()
                print(f"⚠️  helper завершився: {err}", file=sys.stderr)
                return None
        print("⚠️  helper не повідомив DISPLAY_ID вчасно", file=sys.stderr)
        self.stop()
        return None

    def resize(self, w, h):
        """Send RESIZE command to the running helper via stdin.
        Returns True if the command was written successfully, False otherwise."""
        if self.proc and self.proc.poll() is None and self.proc.stdin:
            try:
                self.proc.stdin.write(f"RESIZE {int(w)} {int(h)}\n")
                self.proc.stdin.flush()
                return True
            except Exception:
                return False
        return False

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(2)
            except Exception:
                self.proc.kill()


def monitor_from_displayid(did):
    """monitor-dict (left/top/width/height) для CGDirectDisplayID через Quartz."""
    import Quartz
    b = Quartz.CGDisplayBounds(did)
    return {
        "left": int(b.origin.x),
        "top": int(b.origin.y),
        "width": int(b.size.width),
        "height": int(b.size.height),
        "id": int(did),
        "name": VD_NAME,
    }


# --------------------------------------------------------------------------- #
# Захоплення екрана
# --------------------------------------------------------------------------- #
_thread_local = threading.local()


def _get_sct():
    sct = getattr(_thread_local, "sct", None)
    if sct is None:
        sct = mss.mss()
        _thread_local.sct = sct
    return sct


def detect_displays():
    """Дисплеї через Quartz: name/id/builtin/main + bounds (top-left, як у mss).
    Повертає [] якщо pyobjc недоступний (тоді працює mss-fallback)."""
    try:
        from AppKit import NSScreen
        import Quartz
    except Exception:
        return []
    out = []
    for s in NSScreen.screens():
        did = int(s.deviceDescription()["NSScreenNumber"])
        b = Quartz.CGDisplayBounds(did)
        out.append(
            {
                "name": str(s.localizedName()),
                "id": did,
                "builtin": bool(Quartz.CGDisplayIsBuiltin(did)),
                "main": bool(Quartz.CGDisplayIsMain(did)),
                "left": int(b.origin.x),
                "top": int(b.origin.y),
                "width": int(b.size.width),
                "height": int(b.size.height),
            }
        )
    return out


def _mss_monitors():
    with mss.mss() as sct:
        return list(sct.monitors)  # [0]=усі, [1..]=кожен дисплей


def pick_target():
    """Повертає (label, monitor_dict) для захоплення.
    Пріоритет: DISPLAY_NAME → DISPLAY_INDEX → назва містить 'virtual' →
    перший не-вбудований і не-головний → головний. Fallback на mss без імен."""
    disp = detect_displays()
    if disp:
        if DISPLAY_NAME_ENV:
            for d in disp:
                if DISPLAY_NAME_ENV.lower() in d["name"].lower():
                    return d["name"], d
            print(f"⚠️  DISPLAY_NAME={DISPLAY_NAME_ENV!r} не знайдено.", file=sys.stderr)
        if DISPLAY_INDEX_ENV:
            i = int(DISPLAY_INDEX_ENV) - 1
            if 0 <= i < len(disp):
                return disp[i]["name"], disp[i]
            print(f"⚠️  DISPLAY_INDEX={DISPLAY_INDEX_ENV} поза межами.", file=sys.stderr)
        for d in disp:
            if "virtual" in d["name"].lower():
                return f"{d['name']} (віртуальний)", d
        for d in disp:
            if not d["builtin"] and not d["main"]:
                return d["name"], d
        for d in disp:
            if d["main"]:
                return f"{d['name']} (головний)", d
        return disp[0]["name"], disp[0]

    # ---- fallback: mss без імен ----
    mons = _mss_monitors()
    if DISPLAY_INDEX_ENV:
        i = int(DISPLAY_INDEX_ENV)
        if 1 <= i < len(mons):
            return f"display #{i}", mons[i]
        print(f"⚠️  DISPLAY_INDEX={DISPLAY_INDEX_ENV} поза межами.", file=sys.stderr)
    idx = len(mons) - 1 if len(mons) >= 3 else 1
    return f"display #{idx}", mons[idx]


class ScreenTrack(VideoStreamTrack):
    """Відеотрек, що віддає кадри обраного монітора."""

    def __init__(self, monitor, fps=30, scale=1.0):
        super().__init__()
        self.monitor = monitor
        self.fps = fps
        self.scale = scale
        self._ptime = 1.0 / fps
        self._start = None
        self._ts = 0
        self._executor_loop = asyncio.get_event_loop()

    async def recv(self):
        # Пейсинг під цільовий fps
        if self._start is None:
            self._start = time.time()
            self._ts = 0
        else:
            self._ts += int(self._ptime * VIDEO_CLOCK_RATE)
            target = self._start + self._ts / VIDEO_CLOCK_RATE
            wait = target - time.time()
            if wait > 0:
                await asyncio.sleep(wait)

        img = await self._executor_loop.run_in_executor(None, self._grab)
        frame = VideoFrame.from_ndarray(img, format="bgr24")
        frame.pts = self._ts
        frame.time_base = fractions.Fraction(1, VIDEO_CLOCK_RATE)
        return frame

    def _grab(self):
        sct = _get_sct()
        raw = sct.grab(self.monitor)
        arr = np.frombuffer(raw.bgra, dtype=np.uint8).reshape(raw.height, raw.width, 4)
        bgr = arr[:, :, :3]
        if self.scale != 1.0:
            h = int(raw.height * self.scale) & ~1
            w = int(raw.width * self.scale) & ~1
            # простий nearest-resize без cv2
            ys = (np.linspace(0, raw.height - 1, h)).astype(np.int32)
            xs = (np.linspace(0, raw.width - 1, w)).astype(np.int32)
            bgr = bgr[ys][:, xs]
        # H.264 (libx264) вимагає ПАРНІ розміри. Деякі дисплеї (напр. вбудований
        # Retina 1728x1117) мають непарну висоту → інакше encode тихо падає,
        # і клієнт отримує 0 кадрів (чорний екран). Обрізаємо до парних.
        eh = bgr.shape[0] & ~1
        ew = bgr.shape[1] & ~1
        bgr = bgr[:eh, :ew]
        return np.ascontiguousarray(bgr)


# --------------------------------------------------------------------------- #
# Веб / сигналінг
# --------------------------------------------------------------------------- #
# --- Глядач (відкриває iPhone) -------------------------------------------- #
VIEWER_HTML = """<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="theme-color" content="#0a0d11">
<title>AED Screen</title>
<style>
  :root{--bg:#0a0d11;--acc:#2ee6a6;--mut:#8b95a3;}
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent;}
  html,body{margin:0;height:100%;background:#000;overflow:hidden;
            font:600 16px -apple-system,system-ui,sans-serif;color:#fff;}
  #stage{position:fixed;inset:0;background:#000;}
  #v{position:absolute;left:50%;top:50%;transform-origin:center center;background:#000;
     transform:translate(-50%,-50%);}
  /* Заставка підключення (AED) */
  #splash{position:fixed;inset:0;display:flex;flex-direction:column;align-items:center;
          justify-content:center;gap:18px;background:var(--bg);transition:opacity .5s;z-index:5;}
  #splash.hide{opacity:0;pointer-events:none;}
  .mascot{width:84px;height:84px;filter:drop-shadow(0 3px 13px rgba(46,230,166,.22));}
  .ttl{font-size:19px;font-weight:700;letter-spacing:.3px;}
  .sub{font-size:13px;font-weight:400;color:var(--mut);}
  #connectBtn{margin-top:6px;border:0;border-radius:14px;padding:14px 30px;font:700 16px -apple-system,system-ui,sans-serif;background:linear-gradient(135deg,#2ee6a6,#1fc7d4);color:#04140d;box-shadow:0 6px 20px rgba(46,230,166,.28);cursor:pointer;-webkit-tap-highlight-color:transparent;}
  #connectBtn:active{transform:scale(.97);}
  #connectBtn[disabled]{opacity:.6;cursor:default;}
  /* Заставка-маскот «wait-dude»: темна плитка, квадратні очі, бірюзова усмішка.
     Пропорції з еталону користувача, масштабовані ×2 для видимості на весь екран. */
  .wait-mascot {
    opacity: 0;
    transform: translateY(8px) scale(.96);
    transition: opacity .22s ease, transform .22s cubic-bezier(.16, 1, .3, 1);
    pointer-events: none;
  }
  .wait-mascot.is-visible { opacity: 1; transform: none; }
  .wait-dude {
    display: grid; place-items: center;
    width: 96px; height: 96px; border-radius: 28px;
    background: linear-gradient(180deg, rgba(31,44,61,.98) 0%, rgba(19,27,38,.98) 100%);
    border: 1px solid rgba(96,123,150,.42);
    box-shadow: 0 16px 34px rgba(0,0,0,.30);
    animation: waitDudeFloat 1.35s ease-in-out infinite;
  }
  .wait-dude-face {
    position: relative; display: grid;
    grid-template-columns: repeat(2, 16px);
    grid-template-rows: 16px 24px;
    justify-content: center; align-content: center;
    column-gap: 16px; row-gap: 14px;
    width: 56px; height: 48px;
  }
  .wait-dude-eye {
    display: block; width: 16px; height: 16px; border-radius: 4px;
    background: #ecf5ff; box-shadow: 0 0 0 1px rgba(23,34,49,.35);
    animation: waitDudeBlink 3.2s infinite steps(1, end);
  }
  .wait-dude-mouth {
    grid-column: 1 / span 2; justify-self: center; align-self: start;
    width: 32px; height: 14px; border-bottom: 8px solid #31e7c0;
    border-radius: 0 0 24px 24px; opacity: .95;
  }
  @keyframes waitDudeFloat { 0%,100%{transform:translateY(0);} 50%{transform:translateY(3px);} }
  @keyframes waitDudeBlink { 0%,45%,47%,100%{transform:scaleY(1);opacity:1;} 46%{transform:scaleY(.12);opacity:.8;} }
  /* Плаваючі контроли */
  #bar{position:fixed;left:50%;bottom:max(18px,env(safe-area-inset-bottom));
       transform:translateX(-50%);display:flex;gap:8px;padding:7px;border-radius:16px;
       background:rgba(16,20,26,.82);backdrop-filter:blur(14px);border:1px solid #232b36;
       z-index:8;transition:opacity .35s;}
  #bar.hide{opacity:0;pointer-events:none;}
  #bar button{appearance:none;border:0;background:transparent;color:var(--mut);
       font:600 14px inherit;padding:9px 14px;border-radius:11px;}
  #bar button.on{background:var(--acc);color:#04140d;}
  .seg{display:flex;background:#0e1217;border-radius:12px;padding:2px;}
  #rot{font-size:13px;min-width:50px;}
</style>
</head>
<body>
<div id="stage"><video id="v" autoplay playsinline muted webkit-playsinline></video></div>

<div id="splash">
  <div id="waitMascot" class="wait-mascot" aria-hidden="true">
    <div class="wait-dude">
      <div class="wait-dude-face">
        <span class="wait-dude-eye"></span>
        <span class="wait-dude-eye"></span>
        <span class="wait-dude-mouth"></span>
      </div>
    </div>
  </div>
  <div class="ttl">AED Screen</div>
  <div class="sub" id="ssub">підключення…</div>
  <button id="connectBtn">Підключити</button>
</div>

<div id="bar" class="hide">
  <div class="seg">
    <button id="m_fit">16:9</button>
    <button id="m_fill">Full</button>
  </div>
  <button id="fs">⛶</button>
  <button id="reconnect">↻</button>
  <button id="rot">⟳ авто</button>
</div>

<script>
const $=id=>document.getElementById(id);
const v=$("v"), splash=$("splash"), bar=$("bar"), connectBtn=$("connectBtn");
let mode="fit", pc=null, barTimer=null, rotateMode="auto";

function setConnState(s){
  if(s==="idle"){
    splash.classList.remove("hide");
    $("ssub").textContent="тапни, щоб підключитися";
    connectBtn.disabled=false;
    connectBtn.textContent="Підключити";
    showWaitingMascot(false);
  }else if(s==="connecting"){
    splash.classList.remove("hide");
    $("ssub").textContent="підключення…";
    connectBtn.disabled=true;
    connectBtn.textContent="Підключення…";
    showWaitingMascot(true);
  }else if(s==="connected"){
    hideWaitingMascot();
    setTimeout(()=>{splash.classList.add("hide");}, 400);
  }
}

function setMode(m){
  mode=m;
  $("m_fit").classList.toggle("on", m==="fit");
  $("m_fill").classList.toggle("on", m==="fill");
  layout();
}
$("m_fit").onclick=()=>{setMode("fit");showBar();};
$("m_fill").onclick=()=>{setMode("fill");showBar();};
$("fs").onclick=()=>{
  const stage=$("stage");
  const fsApi=stage.requestFullscreen||stage.webkitRequestFullscreen||stage.mozRequestFullScreen||stage.msRequestFullscreen;
  if(fsApi){Promise.resolve(fsApi.call(stage)).catch(()=>{
    if(v.webkitEnterFullscreen)v.webkitEnterFullscreen();
  });}
  else if(v.webkitEnterFullscreen)v.webkitEnterFullscreen();
};
$("reconnect").onclick=()=>{showBar();connect(true);};
connectBtn.onclick=()=>connect(true);

function cycleRotateMode(){
  const modes=["auto","rotate","normal"];
  const idx=modes.indexOf(rotateMode);
  rotateMode=modes[(idx+1)%modes.length];
  const labels={auto:"⟳ авто",rotate:"⟳ 90°",normal:"⟳ 0°"};
  $("rot").textContent=labels[rotateMode];
  localStorage.setItem("aedRotate",rotateMode);
  // Trigger orientation reorientation (recreates vd if source===virtual)
  if(rotateMode==="rotate") applyOrientation("portrait");
  else if(rotateMode==="normal") applyOrientation("landscape");
  else applyOrientation(window.matchMedia("(orientation: portrait)").matches ? "portrait" : "landscape");
}
$("rot").onclick=()=>{cycleRotateMode();showBar();};

// applyOrientation: when source is virtual, recreate the Mac virtual display to
// match the requested orientation (portrait=tall, landscape=wide), then reconnect.
// If source is not virtual (mirror/main display), just update CSS layout.
let _orientLock=false;
async function applyOrientation(orient){
  let state;
  try{ state=await (await fetch("/api/state")).json(); } catch(e){ layout(); return; }
  _sourceIsVirtual=(state.source==="virtual");
  if(state.source!=="virtual"){ layout(); return; }  // mirror/main: css-only
  if(_orientLock) return;
  _orientLock=true;
  const curW=state.vd.width, curH=state.vd.height;
  let newW, newH;
  if(orient==="portrait"){
    newW=Math.min(curW,curH); newH=Math.max(curW,curH);
  } else {
    newW=Math.max(curW,curH); newH=Math.min(curW,curH);
  }
  // Ensure even dims (libx264 requirement — dims like 800x1280 are already even)
  newW=newW&~1; newH=newH&~1;
  // Only recreate if dims actually changed
  if(newW!==curW || newH!==curH){
    try{
      const res=await fetch("/api/vd/create",{method:"POST",
        headers:{"Content-Type":"application/json"},
        body:JSON.stringify({width:newW,height:newH,refresh:state.vd.refresh||60})});
      const body=await res.json();
      if(body.ok) connect();  // reconnect to new display
    }catch(e){}
  }
  _orientLock=false;
  // After recreation display physically matches orientation — no CSS rotation needed
  layout();
}

// When in auto mode, reorient on physical device rotation
window.addEventListener("orientationchange",()=>{
  setTimeout(()=>{
    if(rotateMode==="auto"){
      applyOrientation(window.matchMedia("(orientation: portrait)").matches?"portrait":"landscape");
    }
  },300);
});

function showWaitingMascot(isThinking) {
  var el = document.getElementById("waitMascot");
  if (!el) return;
  el.classList.add("is-visible");
  if (isThinking) { el.classList.add("is-thinking"); } else { el.classList.remove("is-thinking"); }
}
function hideWaitingMascot() {
  var el = document.getElementById("waitMascot");
  if (!el) return;
  el.classList.remove("is-visible");
  el.classList.remove("is-thinking");
}

// Авто-орієнтація: ландшафтний контент Mac заповнює екран у будь-якій орієнтації.
// When source is virtual, applyOrientation recreates the Mac display to match, so
// CSS rotation is never needed for virtual (the video dims will already match).
// CSS rotation is kept for mirror/main display (non-virtual source).
let _sourceIsVirtual=true;  // updated by fetch("/api/state") at startup
function layout(){
  const W=window.innerWidth, H=window.innerHeight;
  const vw=v.videoWidth||16, vh=v.videoHeight||9;
  const portrait = H>=W;
  let rotate;
  if(_sourceIsVirtual){
    // Virtual display: no CSS rotation — the display itself was recreated to match.
    // Fall back to auto-detect in case vd hasn't been recreated yet (safe: portrait+landscape video).
    rotate = portrait && vw>=vh;  // only rotate if video is landscape in portrait device
  } else {
    // Mirror/main display: CSS rotation follows the rotate mode toggle.
    if(rotateMode==="rotate") rotate=true;
    else if(rotateMode==="normal") rotate=false;
    else rotate=portrait && vw>=vh;
  }
  // у системі координат відео: горизонталь екрана = (rotate? vh : vw)
  const fitW = rotate ? W/vh : W/vw;
  const fitH = rotate ? H/vw : H/vh;
  const s = (mode==="fill") ? Math.max(fitW,fitH) : Math.min(fitW,fitH);
  v.style.width=(vw*s)+"px";
  v.style.height=(vh*s)+"px";
  v.style.transform="translate(-50%,-50%)"+(rotate?" rotate(90deg)":"");
}
window.addEventListener("resize", layout);
window.addEventListener("orientationchange", ()=>setTimeout(layout,300));
v.addEventListener("loadedmetadata", layout);
v.addEventListener("resize", layout);

function showBar(){
  bar.classList.remove("hide");
  clearTimeout(barTimer);
  barTimer=setTimeout(()=>bar.classList.add("hide"), 3200);
}
$("stage").addEventListener("click", showBar);

async function connect(force){
  if(pc){ try{pc.close();}catch(e){} pc=null; }
  setConnState("connecting");
  pc=new RTCPeerConnection({});
  pc.addTransceiver("video",{direction:"recvonly"});
  pc.ontrack=e=>{ v.srcObject=e.streams[0]; layout();
    setConnState("connected");
    showBar(); };
  pc.onconnectionstatechange=()=>{
    const st=pc.connectionState;
    if(st==="failed"||st==="disconnected"){ setConnState("idle"); setTimeout(()=>connect(true), 1200); }
  };
  const offer=await pc.createOffer();
  await pc.setLocalDescription(offer);
  await new Promise(r=>{ if(pc.iceGatheringState==="complete")return r();
    pc.onicegatheringstatechange=()=>{if(pc.iceGatheringState==="complete")r();}; setTimeout(r,1200);});
  try{
    const res=await fetch("/offer",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({sdp:pc.localDescription.sdp,type:pc.localDescription.type})});
    await pc.setRemoteDescription(await res.json());
  }catch(e){ $("ssub").textContent="немає звʼязку, повтор…"; setTimeout(()=>connect(true),1500); }
}

// старт: читаємо налаштування з панелі (режим + автопідключення)
(async()=>{
  try{
    const s=await (await fetch("/api/state")).json();
    _sourceIsVirtual=(s.source==="virtual");
    rotateMode=localStorage.getItem("aedRotate")||"auto";
    const labels={auto:"⟳ авто",rotate:"⟳ 90°",normal:"⟳ 0°"};
    $("rot").textContent=labels[rotateMode];
    setMode(s.mode||"fit");
    if(s.autoconnect!==false){ setConnState("connecting"); connect(); }
    else { setConnState("idle"); }
  }catch(e){ setMode("fit"); setConnState("connecting"); connect(); }
})();
</script>
</body>
</html>"""

# --- Панель оператора (UI на Mac) ----------------------------------------- #
CONTROL_HTML = """<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AED Screen</title>
<style>
  :root{--bg:#0a0d11;--card:#10141a;--line:#222b36;--fg:#eaf0f5;--mut:#8b95a3;
        --acc:#2ee6a6;--acc2:#0a84ff;--ok:#2ee6a6;--off:#ff453a;}
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent;}
  body{margin:0;background:radial-gradient(120% 80% at 50% -10%,#10161d 0%,var(--bg) 60%);
       color:var(--fg);font:15px/1.45 -apple-system,system-ui,Segoe UI,sans-serif;min-height:100vh;}
  .wrap{max-width:560px;margin:0 auto;padding:30px 20px 60px;}
  /* HERO */
  .brand{display:flex;align-items:center;gap:11px;justify-content:center;margin-bottom:6px;}
  .brand .mascot{width:40px;height:40px;filter:drop-shadow(0 2px 9px rgba(46,230,166,.20));}
  .brand h1{font-size:21px;margin:0;font-weight:700;letter-spacing:.3px;}
  .status{display:flex;align-items:center;gap:8px;justify-content:center;margin-bottom:24px;color:var(--mut);font-size:13px;}
  .dot{width:9px;height:9px;border-radius:50%;background:var(--off);box-shadow:0 0 0 4px rgba(255,69,58,.14);}
  .dot.on{background:var(--ok);box-shadow:0 0 0 4px rgba(46,230,166,.16);}
  .hero{background:var(--card);border:1px solid var(--line);border-radius:22px;padding:24px;
        display:flex;flex-direction:column;align-items:center;gap:16px;
        box-shadow:0 20px 50px -30px rgba(0,0,0,.8);}
  .qr{background:#fff;border-radius:18px;padding:16px;line-height:0;}
  .qr img,.qr svg{width:208px;height:208px;display:block;}
  .urlrow{display:flex;align-items:center;gap:8px;width:100%;justify-content:center;}
  code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;background:#0b0f14;border:1px solid var(--line);
       padding:7px 12px;border-radius:10px;font-size:13px;color:var(--fg);}
  .btn{width:100%;border:0;border-radius:14px;padding:15px;font:700 15px inherit;cursor:pointer;}
  .btn.primary{background:linear-gradient(135deg,var(--acc),#1fc7d4);color:#04140d;}
  .btn.ghost{background:transparent;border:1px solid var(--line);color:var(--fg);font-weight:600;}
  .toggle{display:flex;align-items:center;justify-content:space-between;width:100%;
          padding:13px 4px 2px;font-weight:600;}
  .sw{position:relative;width:48px;height:28px;border-radius:99px;background:#2a323d;transition:.2s;flex:none;}
  .sw.on{background:var(--acc);}
  .sw::after{content:"";position:absolute;top:3px;left:3px;width:22px;height:22px;border-radius:50%;
             background:#fff;transition:.2s;}
  .sw.on::after{left:23px;}
  /* SETTINGS (мінімум, згорнуто) */
  details{margin-top:16px;background:var(--card);border:1px solid var(--line);border-radius:16px;overflow:hidden;}
  summary{padding:15px 18px;cursor:pointer;font-weight:600;list-style:none;color:var(--mut);}
  summary::-webkit-details-marker{display:none;}
  summary::after{content:"⌄";float:right;color:var(--mut);}
  .body{padding:0 18px 18px;}
  label{display:block;font-size:13px;color:var(--mut);margin:14px 0 6px;}
  select,input[type=number]{width:100%;background:#0b0f14;border:1px solid var(--line);color:var(--fg);
    border-radius:10px;padding:10px 12px;font:inherit;}
  .row{display:flex;gap:8px;}.row>*{flex:1;}
  .seg{display:inline-flex;background:#0b0f14;border:1px solid var(--line);border-radius:11px;padding:2px;}
  .seg button{border:0;background:transparent;color:var(--mut);padding:8px 16px;border-radius:9px;font:600 14px inherit;cursor:pointer;}
  .seg button.on{background:var(--acc);color:#04140d;}
  .presets{display:flex;flex-wrap:wrap;gap:6px;margin-top:4px;}
  .presets button{background:#0b0f14;border:1px solid var(--line);color:var(--fg);border-radius:9px;padding:7px 11px;font-size:13px;cursor:pointer;}
  .presets button:hover{border-color:var(--acc);}
  input[type=range]{width:100%;accent-color:var(--acc);}
  .val{float:right;color:var(--fg);font-variant-numeric:tabular-nums;}
  .muted{color:var(--mut);font-size:12px;margin-top:10px;}
  .warn{color:#ffd60a;font-size:13px;margin-top:6px;}
</style>
</head>
<body>
<div class="wrap">
  <div class="brand">
    <svg class="mascot" viewBox="0 0 64 64" fill="none">
      <rect x="9" y="12" width="46" height="40" rx="11" fill="#0e1320" stroke="#2a3444" stroke-width="2"/>
      <rect x="22" y="25" width="7" height="8" rx="2.2" fill="#eef2f6"/>
      <rect x="35" y="25" width="7" height="8" rx="2.2" fill="#eef2f6"/>
      <path stroke="#2ee6a6" stroke-width="3.4" stroke-linecap="round" stroke-linejoin="round" fill="none" d="M23 40 Q32 47 41 40">
        <animate attributeName="d" dur="1.5s" repeatCount="indefinite" calcMode="spline"
          keyTimes="0;0.25;0.5;0.75;1"
          keySplines="0.45 0 0.25 1;0.45 0 0.25 1;0.45 0 0.25 1;0.45 0 0.25 1"
          values="M23 40 Q32 47 41 40;M23 41 Q27.5 35 32 41 T41 41;M23 39 Q32 44 41 39;M23 42 Q32 45 41 37.5;M23 40 Q32 47 41 40"/>
      </path>
    </svg>
    <h1>AED Screen</h1>
  </div>
  <div class="status"><span class="dot" id="dot"></span><span id="clients">очікую підключення</span></div>

  <div class="hero">
    <div class="qr"><img id="qr" alt="QR"></div>
    <div class="urlrow"><code id="viewurl">—</code></div>
    <div class="seg" id="modeseg">
      <button id="m_fit">16:9</button>
      <button id="m_fill">Full · Island</button>
    </div>
    <button class="btn primary" id="openview">Відкрити глядача тут</button>
    <div class="toggle">
      <span>Автопідключення iPhone</span>
      <div class="sw" id="autosw"></div>
    </div>
    <div class="toggle" style="padding-top:13px">
      <span>Дзеркало (головний екран Mac)</span>
      <div class="sw" id="mirrorsw"></div>
    </div>
    <div class="warn" id="warn" style="display:none"></div>
  </div>

  <details>
    <summary>Налаштування</summary>
    <div class="body">
      <label>Що транслювати</label>
      <select id="source"></select>
      <div id="virtbox">
        <label>Роздільність віртуального екрана</label>
        <div class="row"><input type="number" id="w" min="320" max="7680" step="2">
          <input type="number" id="h" min="240" max="4320" step="2"></div>
        <div class="presets" id="presets"></div>
        <label>Частота, Гц</label>
        <select id="refresh"><option>60</option><option>30</option><option>120</option></select>
      </div>
      <label>FPS трансляції <span class="val" id="fpsv"></span></label>
      <input type="range" id="fps" min="5" max="60" step="1">
      <label>Масштаб стріму <span class="val" id="scalev"></span></label>
      <input type="range" id="scale" min="30" max="100" step="5">
      <button class="btn primary" id="apply" style="margin-top:16px">Застосувати</button>
      <button class="btn ghost" id="removevd" style="margin-top:10px">Прибрати віртуальний екран</button>
      <div class="muted" id="srcinfo"></div>
    </div>
  </details>
</div>

<script>
const $=id=>document.getElementById(id);
const PRESETS=[[1280,800],[1440,900],[1680,1050],[1920,1080],[1920,1200],[2560,1440]];
let lastState=null, dirty=false, mode="fit", autoconnect=true;

PRESETS.forEach(([w,h])=>{const b=document.createElement("button");b.textContent=w+"×"+h;
  b.onclick=()=>{$("w").value=w;$("h").value=h;dirty=true;};$("presets").appendChild(b);});
$("fps").oninput=()=>{$("fpsv").textContent=$("fps").value;dirty=true;};
$("scale").oninput=()=>{$("scalev").textContent=$("scale").value+"%";dirty=true;};
["source","w","h","refresh"].forEach(id=>$(id).addEventListener("input",()=>{dirty=true;toggleVirt();}));
function toggleVirt(){$("virtbox").style.display=$("source").value==="virtual"?"block":"none";}

async function cfg(o){await fetch("/api/config",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(o)});}
function setMode(m){mode=m;$("m_fit").classList.toggle("on",m==="fit");$("m_fill").classList.toggle("on",m==="fill");}
$("m_fit").onclick=()=>{setMode("fit");cfg({mode:"fit"});};
$("m_fill").onclick=()=>{setMode("fill");cfg({mode:"fill"});};
$("autosw").onclick=()=>{autoconnect=!autoconnect;$("autosw").classList.toggle("on",autoconnect);cfg({autoconnect});};
$("mirrorsw").onclick=async()=>{
  const isMirror=$("mirrorsw").classList.contains("on");
  if(isMirror){
    // switch back to virtual
    $("mirrorsw").classList.remove("on");
    await cfg({source:"virtual"});
  } else {
    // switch to main display
    const main=(lastState&&lastState.displays||[]).find(d=>d.main&&!d.is_virtual);
    if(!main){alert("Головний дисплей не знайдено");return;}
    $("mirrorsw").classList.add("on");
    await cfg({source:main.id});
  }
  dirty=false;
  $("srcinfo").textContent="Джерело змінено — переконайся що iPhone перепідключився (↻)";
  refresh();
};

async function refresh(){
  const s=await (await fetch("/api/state")).json(); lastState=s;
  const on=s.clients>0;
  $("dot").classList.toggle("on",on);
  $("clients").textContent= on ? (s.clients+" підключено") : "очікую підключення";
  $("viewurl").textContent=s.server.view_url;
  $("qr").src="/qr.svg?u="+encodeURIComponent(s.server.view_url);
  $("warn").style.display=s.capture_ok?"none":"block";
  $("warn").textContent=s.capture_ok?"":"⚠️ Немає дозволу Screen Recording — увімкни для термінала (System Settings → Privacy).";
  $("srcinfo").textContent="Транслюється: "+s.source_label+" • сервер "+s.server.lan_ip+":"+s.server.port;
  if(!dirty){
    setMode(s.mode||"fit");
    autoconnect=s.autoconnect!==false; $("autosw").classList.toggle("on",autoconnect);
    const sel=$("source");sel.innerHTML="";
    const o=document.createElement("option");o.value="virtual";o.textContent="Віртуальний екран (AED Screen)";sel.appendChild(o);
    s.displays.filter(d=>!d.is_virtual).forEach(d=>{const op=document.createElement("option");op.value=String(d.id);
      op.textContent=d.name+" — "+d.width+"×"+d.height+(d.main?" (головний)":"");sel.appendChild(op);});
    sel.value=(s.source==="virtual")?"virtual":String(s.source);
    const isMain=(s.source!=="virtual")&&(s.displays||[]).some(d=>d.main&&String(d.id)===String(s.source));
    $("mirrorsw").classList.toggle("on",isMain);
    $("w").value=s.vd.width;$("h").value=s.vd.height;$("refresh").value=String(s.vd.refresh);
    $("fps").value=s.config.fps;$("fpsv").textContent=s.config.fps;
    $("scale").value=Math.round(s.config.scale*100);$("scalev").textContent=Math.round(s.config.scale*100)+"%";
    toggleVirt();
  }
}
$("apply").onclick=async()=>{
  $("apply").textContent="Застосовую…";$("apply").disabled=true;
  const src=$("source").value, fps=parseInt($("fps").value), scale=parseInt($("scale").value)/100;
  if(src==="virtual"){
    await fetch("/api/vd/create",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({width:parseInt($("w").value),height:parseInt($("h").value),refresh:parseInt($("refresh").value)})});
    await cfg({source:"virtual",fps,scale});
  } else { await cfg({source:parseInt(src),fps,scale}); }
  dirty=false;$("apply").textContent="Застосувати";$("apply").disabled=false;refresh();
};
$("removevd").onclick=async()=>{await fetch("/api/vd/remove",{method:"POST"});dirty=false;refresh();};
$("openview").onclick=()=>window.open(lastState.server.view_url,"_blank");

refresh(); setInterval(refresh,2500);
</script>
</body>
</html>"""


async def control(request):
    return web.Response(text=CONTROL_HTML, content_type="text/html")


async def view(request):
    return web.Response(text=VIEWER_HTML, content_type="text/html")


def get_active_target():
    """(label, monitor_dict) для поточного джерела зі STATE."""
    src = STATE["source"]
    if src == "virtual":
        vd = STATE["vd"]
        if vd and vd.display_id:
            try:
                return f"AED Screen (id={vd.display_id})", monitor_from_displayid(vd.display_id)
            except Exception:
                pass
    else:
        try:
            did = int(src)
            name = next((d["name"] for d in detect_displays() if d["id"] == did), f"id={did}")
            return name, monitor_from_displayid(did)
        except Exception:
            pass
    return pick_target()


async def offer(request):
    # Збираємо інформацію про пристрій, що підключається
    ua = request.headers.get("User-Agent", "")
    ip = request.remote or "?"
    device = "iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else "Mac" if ("Macintosh" in ua or "Mac OS" in ua) else "Пристрій"
    browser = "Chrome" if "CriOS" in ua or "Chrome" in ua else "Safari" if "Safari" in ua else "браузер"
    label = f"{device} · {browser}"
    STATE["last_device"] = {"label": label, "ip": ip, "ts": time.strftime("%H:%M")}

    params = await request.json()
    offer = RTCSessionDescription(sdp=params["sdp"], type=params["type"])

    pc = RTCPeerConnection()
    pcs.add(pc)

    @pc.on("connectionstatechange")
    async def on_state():
        print(f"  WebRTC: {pc.connectionState}")
        if pc.connectionState in ("failed", "closed"):
            await pc.close()
            pcs.discard(pc)

    label, monitor = get_active_target()
    print(f"  Стрімлю: {label} — {monitor['width']}x{monitor['height']} "
          f"@ {STATE['fps']}fps x{STATE['scale']}")
    track = ScreenTrack(monitor, fps=STATE["fps"], scale=STATE["scale"])
    sender = pc.addTrack(track)

    # Prefer H264 (hardware decode on iPhone), keep the full capability list
    # (incl. rtx) — це версія, що працювала.
    try:
        caps = RTCRtpSender.getCapabilities("video")
        prefs = [c for c in caps.codecs if c.mimeType == "video/H264"] + \
                [c for c in caps.codecs if c.mimeType != "video/H264"]
        for t in pc.getTransceivers():
            if t.sender == sender:
                t.setCodecPreferences(prefs)
    except Exception:
        pass

    await pc.setRemoteDescription(offer)
    answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)
    return web.json_response(
        {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}
    )


def _capture_ok():
    """Швидка перевірка дозволу Screen Recording (кадр не чорний)."""
    try:
        _, mon = get_active_target()
        sct = _get_sct()
        raw = sct.grab(mon)
        import numpy as _np
        arr = _np.frombuffer(raw.bgra, dtype=_np.uint8)
        return float(arr.mean()) > 3.0
    except Exception:
        return True


async def api_state(request):
    disp = detect_displays()
    vd = STATE["vd"]
    vd_id = vd.display_id if vd else None
    for d in disp:
        d["is_virtual"] = (vd_id is not None and d["id"] == vd_id)
    label, mon = get_active_target()
    ip = lan_ip()
    return web.json_response({
        "server": {"lan_ip": ip, "port": PORT, "view_url": f"http://{ip}:{PORT}/view"},
        "vd": {"active": vd_id is not None, "id": vd_id,
               "width": STATE["width"], "height": STATE["height"], "refresh": STATE["refresh"]},
        "config": {"fps": STATE["fps"], "scale": STATE["scale"]},
        "autoconnect": STATE["autoconnect"],
        "mode": STATE["mode"],
        "source": STATE["source"],
        "source_label": f"{label} ({mon['width']}×{mon['height']})",
        "displays": disp,
        "clients": sum(1 for pc in pcs if pc.connectionState in ("connecting", "connected")),
        "capture_ok": _capture_ok(),
        "last_device": STATE["last_device"],
    })


async def api_vd_create(request):
    body = await request.json()
    w = int(body.get("width", STATE["width"]))
    h = int(body.get("height", STATE["height"]))
    hz = int(body.get("refresh", STATE["refresh"]))
    loop = asyncio.get_event_loop()

    # ── Resize-in-place path (без recreate/re-arrange → не ламає arrange) ───
    existing = STATE["vd"]
    if existing is not None and existing.proc is not None and existing.proc.poll() is None:
        existing.resize(w, h)
        STATE["width"] = w
        STATE["height"] = h
        STATE["refresh"] = hz
        STATE["source"] = "virtual"
        # Give the OS a moment to apply the new display mode before the viewer
        # calls /offer and grabs a fresh frame with the new dimensions.
        await asyncio.sleep(0.4)
        return web.json_response({"ok": True, "id": existing.display_id, "resized": True})

    # ── Create path (no live virtual display exists) ───────────────────────
    old = STATE["vd"]
    if old:
        await loop.run_in_executor(None, old.stop)
        STATE["vd"] = None
    vd = VirtualDisplay(w, h, hz, VD_NAME)
    did = await loop.run_in_executor(None, vd.start)
    if did:
        STATE.update(vd=vd, source="virtual", width=w, height=h, refresh=hz)
        return web.json_response({"ok": True, "id": did})
    return web.json_response({"ok": False, "error": "не вдалося створити віртуальний екран"}, status=500)


async def api_vd_remove(request):
    loop = asyncio.get_event_loop()
    vd = STATE["vd"]
    if vd:
        await loop.run_in_executor(None, vd.stop)
        STATE["vd"] = None
    # переключитися на головний дисплей
    main = next((d["id"] for d in detect_displays() if d["main"]), None)
    if main is not None:
        STATE["source"] = main
    return web.json_response({"ok": True})


async def api_config(request):
    body = await request.json()
    if "fps" in body:
        STATE["fps"] = max(1, min(60, int(body["fps"])))
    if "scale" in body:
        STATE["scale"] = max(0.2, min(1.0, float(body["scale"])))
    if "source" in body:
        STATE["source"] = body["source"] if body["source"] == "virtual" else int(body["source"])
    if "autoconnect" in body:
        STATE["autoconnect"] = bool(body["autoconnect"])
    if "mode" in body and body["mode"] in ("fit", "fill"):
        STATE["mode"] = body["mode"]
    return web.json_response({"ok": True})


async def qr_svg(request):
    import io
    import qrcode.image.svg
    data = request.query.get("u", "")
    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgImage, border=1)
    buf = io.BytesIO()
    img.save(buf)
    return web.Response(body=buf.getvalue(), content_type="image/svg+xml")


async def on_shutdown(app):
    await asyncio.gather(*[pc.close() for pc in pcs])
    pcs.clear()


# --------------------------------------------------------------------------- #
def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def print_banner(ctrl_url, view_url):
    print("\n" + "=" * 56)
    print("  AED Screen — розширення екрана на iPhone (WebRTC)")
    print("=" * 56)
    print(f"  🛠  Панель керування (на Mac):  {ctrl_url}")
    print(f"  📱  Глядач (для iPhone):        {view_url}")
    label, target = get_active_target()
    print(f"\n  ▶︎ Зараз транслюється: {label}  ({target['width']}x{target['height']})")
    print(f"\n  Скан QR на iPhone (або відкрий панель на Mac):\n")
    qr = qrcode.QRCode(border=1)
    qr.add_data(view_url)
    qr.make()
    qr.print_ascii(invert=True)
    print(f"\n  Усі налаштування — у панелі: {ctrl_url}\n")


def main():
    vd = None
    if CREATE_DISPLAY and not DISPLAY_NAME_ENV and not DISPLAY_INDEX_ENV:
        print(f"→ Створюю віртуальний екран '{VD_NAME}' "
              f"{VD_WIDTH}x{VD_HEIGHT}@{VD_REFRESH}…")
        vd = VirtualDisplay(VD_WIDTH, VD_HEIGHT, VD_REFRESH, VD_NAME)
        did = vd.start()
        if did:
            STATE.update(vd=vd, source="virtual")
            print(f"✓ Віртуальний екран створено (id={did}). При виході зникне.")
        else:
            print("→ Не вдалося створити віртуальний екран — оберу наявний у панелі.")
    if STATE["vd"] is None:
        # стартова ціль — явний DISPLAY_NAME або головний дисплей
        if DISPLAY_NAME_ENV:
            did = next((d["id"] for d in detect_displays()
                        if DISPLAY_NAME_ENV.lower() in d["name"].lower()), None)
            if did:
                STATE["source"] = did
        if STATE["source"] == "virtual":
            STATE["source"] = next((d["id"] for d in detect_displays() if d["main"]), "virtual")

    ip = lan_ip()
    ctrl_url = f"http://{ip}:{PORT}/"
    view_url = f"http://{ip}:{PORT}/view"
    print_banner(ctrl_url, view_url)

    app = web.Application()
    app.on_shutdown.append(on_shutdown)
    app.router.add_get("/", control)
    app.router.add_get("/view", view)
    app.router.add_post("/offer", offer)
    app.router.add_get("/api/state", api_state)
    app.router.add_post("/api/vd/create", api_vd_create)
    app.router.add_post("/api/vd/remove", api_vd_remove)
    app.router.add_post("/api/config", api_config)
    app.router.add_get("/qr.svg", qr_svg)
    try:
        web.run_app(app, host="0.0.0.0", port=PORT, print=None)
    finally:
        if STATE["vd"]:
            STATE["vd"].stop()


if __name__ == "__main__":
    main()
