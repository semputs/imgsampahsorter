"""
ImgSampah Bridge - runs on the PC.

* Starts ComfyUI hidden in the background (no window) listening only on 127.0.0.1:8188.
* Listens on port 8190 and lets ONLY Tailscale devices (100.64.0.0/10) that know the
  pairing code in.  Everything not under /isb/ is passed straight through to ComfyUI,
  so the phone can use the real ComfyUI editor and API.
* /isb/... endpoints move finished images from chosen output subfolders to the phone:
  the phone downloads a file, confirms it, and only then is the PC copy deleted.

Run with ComfyUI's own Python (it already has aiohttp).
"""

import asyncio
import hmac
import ipaddress
import json
import logging
import logging.handlers
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

import aiohttp
from aiohttp import web

VERSION = "2.6"
APP_DIR = Path(os.environ.get("ISB_APP_DIR") or (Path(os.environ.get("LOCALAPPDATA", ".")) / "ImgSampahBridge"))
PORT = int(os.environ.get("ISB_PORT", "8190"))
COMFY_PORT = int(os.environ.get("ISB_COMFY_PORT", "8188"))
COMFY = f"http://127.0.0.1:{COMFY_PORT}"
COMFY_WS = f"ws://127.0.0.1:{COMFY_PORT}"
IS_WIN = sys.platform == "win32"
NO_WINDOW = 0x08000000 if IS_WIN else 0

MEDIA_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif",
             ".mp4", ".webm", ".mov", ".mkv",
             ".mp3", ".flac", ".wav", ".ogg", ".opus", ".m4a"}
HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
    "transfer-encoding", "upgrade", "host", "content-length",
}
ALLOWED_NETS = [
    ipaddress.ip_network("100.64.0.0/10"),        # Tailscale IPv4
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),  # Tailscale IPv6
]

APP_DIR.mkdir(parents=True, exist_ok=True)
log = logging.getLogger("isb")
log.setLevel(logging.INFO)
_h = logging.handlers.RotatingFileHandler(APP_DIR / "bridge.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")
_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(_h)
if os.environ.get("ISB_CONSOLE"):
    log.addHandler(logging.StreamHandler())


# ------------------------------------------------------------------ config

def load_json(path: Path, default):
    try:
        # utf-8-sig: Windows PowerShell 5 writes a BOM at the start of UTF-8 files.
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return default


PATHS = load_json(APP_DIR / "paths.json", {})
CFG_PATH = APP_DIR / "config.json"
CFG = load_json(CFG_PATH, {})


def norm_code(s: str) -> str:
    return "".join(c for c in (s or "").upper() if c.isalnum())


if not CFG.get("token"):
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    raw = "".join(secrets.choice(alphabet) for _ in range(16))
    CFG["token"] = "-".join(raw[i:i + 4] for i in range(0, 16, 4))
CFG.setdefault("sync_folders", [])
CFG.setdefault("comfy_on", True)  # False = user switched ComfyUI off to free memory


def save_cfg():
    tmp = CFG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(CFG, indent=2), encoding="utf-8")
    os.replace(tmp, CFG_PATH)


save_cfg()
TOKEN = norm_code(CFG["token"])

SHARED = Path(PATHS["shared_dir"]) if PATHS.get("shared_dir") else None
OUTPUT = Path(PATHS.get("output_dir") or (SHARED / "output" if SHARED else APP_DIR / "output"))


# ------------------------------------------------------------------ ComfyUI process

MODEL_KEYS = [
    "checkpoints", "classifiers", "clip_vision", "configs", "controlnet", "diffusers", "diffusion_models",
    "embeddings", "gligen", "hypernetworks", "latent_upscale_models", "loras", "model_patches",
    "audio_encoders", "photomaker", "style_models", "text_encoders", "upscale_models", "background_removal",
    "frame_interpolation", "geometry_estimation", "optical_flow", "detection", "vae", "vae_approx", "etc",
    "ipadapter", "clip", "unet",
]


def write_models_yaml() -> Path | None:
    if not SHARED:
        return None
    lines = ["comfy_desktop_shared:", f"  base_path: {SHARED.as_posix()}"]
    for k in MODEL_KEYS:
        if k == "controlnet":
            lines += ["  controlnet: |", "    models/controlnet", "    models/t2i_adapter"]
        else:
            lines.append(f"  {k}: models/{k}")
    p = APP_DIR / "models.yaml"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def supported_flags(comfy_dir: Path) -> set[str]:
    try:
        text = (comfy_dir / "comfy" / "cli_args.py").read_text(encoding="utf-8", errors="ignore")
        return set(re.findall(r"""add_argument\(\s*["'](--[a-z0-9-]+)""", text))
    except Exception:
        return {"--listen", "--port", "--output-directory", "--input-directory", "--extra-model-paths-config"}


class ComfyProcess:
    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.adopted_pid: int | None = None
        self.started_at = 0.0
        self.fails = 0
        self.last_error = ""
        self.enabled = bool(PATHS.get("python") and PATHS.get("comfy_dir"))
        self.restart_requested = False
        self.ever_alive = False  # has the ComfyUI we started answered at least once?

    @property
    def pid_file(self):
        return APP_DIR / "comfy.pid"

    def build_cmd(self) -> list[str]:
        # Re-read settings so edits (e.g. extra_args) apply on the next ComfyUI restart.
        fresh = load_json(APP_DIR / "paths.json", None)
        if isinstance(fresh, dict) and fresh.get("comfy_dir"):
            PATHS.clear()
            PATHS.update(fresh)
        comfy_dir = Path(PATHS["comfy_dir"])
        flags = supported_flags(comfy_dir)
        cmd = [PATHS["python"], "-s", str(comfy_dir / "main.py")]

        def add(flag, *vals):
            if flag in flags:
                cmd.extend([flag, *vals])

        add("--listen", "127.0.0.1")
        add("--port", str(COMFY_PORT))
        if SHARED:
            add("--output-directory", str(SHARED / "output"))
            add("--input-directory", str(SHARED / "input"))
        y = write_models_yaml()
        if y:
            add("--extra-model-paths-config", str(y))
        if PATHS.get("cuda_device") not in (None, ""):
            add("--cuda-device", str(PATHS["cuda_device"]))
        add("--enable-manager")
        add("--enable-assets")
        add("--disable-auto-launch")
        for extra in PATHS.get("extra_args", []) or []:
            flag = str(extra).split("=")[0]
            if flag.startswith("--") and flag not in flags:
                log.warning("skipping %s: this ComfyUI doesn't know it", extra)
                continue
            if extra not in cmd:
                cmd.append(str(extra))
        return cmd

    def _pid_alive(self, pid: int) -> bool:
        if IS_WIN:
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True,
                                 creationflags=NO_WINDOW).stdout
            return str(pid) in out
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def _kill_pid(self, pid: int):
        try:
            if IS_WIN:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
            else:
                os.kill(pid, 9)
        except Exception as e:
            log.warning("kill %s failed: %s", pid, e)

    def start(self):
        cmd = self.build_cmd()
        logf = APP_DIR / "comfyui.log"
        if logf.exists():
            try:
                os.replace(logf, APP_DIR / "comfyui.prev.log")
            except OSError:
                pass
        log.info("starting ComfyUI: %s", " ".join(cmd))
        fh = open(logf, "ab")
        self.proc = subprocess.Popen(
            cmd, cwd=PATHS["comfy_dir"], stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
        )
        self.started_at = time.time()
        self.ever_alive = False
        self.pid_file.write_text(str(self.proc.pid))

    def managed_pid(self) -> int | None:
        if self.proc and self.proc.poll() is None:
            return self.proc.pid
        return self.adopted_pid

    def stop(self):
        pid = self.managed_pid()
        if pid:
            log.info("stopping ComfyUI pid %s", pid)
            self._kill_pid(pid)
        self.proc = None
        self.adopted_pid = None

    async def alive(self, session) -> bool:
        try:
            async with session.get(COMFY + "/system_stats", timeout=aiohttp.ClientTimeout(total=10)) as r:
                return r.status == 200
        except Exception:
            return False

    async def supervise(self, session):
        # Adopt a ComfyUI we started before the bridge was restarted.
        try:
            old = int(self.pid_file.read_text().strip())
            if self._pid_alive(old):
                self.adopted_pid = old
                log.info("adopted running ComfyUI pid %s", old)
        except Exception:
            pass

        while True:
            try:
                if self.restart_requested:
                    self.restart_requested = False
                    self.stop()
                    await asyncio.sleep(3)

                if not CFG.get("comfy_on", True):
                    # Switched off: make sure our ComfyUI is gone, start nothing.
                    if self.managed_pid():
                        self.stop()
                    self.last_error = ""
                    await asyncio.sleep(2)
                    continue

                if await self.alive(session):
                    self.fails = 0
                    self.ever_alive = True
                    await asyncio.sleep(5)
                    continue

                if not self.enabled:
                    self.last_error = "No ComfyUI install configured"
                    await asyncio.sleep(10)
                    continue

                if self.proc and self.proc.poll() is None:
                    # Process is alive but not answering: either still loading, or busy generating
                    # (a long job can make it slow to answer). Never kill it once it has worked;
                    # only give up on a start that never answered at all within 15 minutes.
                    if not self.ever_alive and time.time() - self.started_at > 900:
                        self.last_error = "ComfyUI took over 15 minutes to start; restarting it"
                        log.warning(self.last_error)
                        self.stop()
                    await asyncio.sleep(2)
                    continue

                if self.adopted_pid and self._pid_alive(self.adopted_pid):
                    await asyncio.sleep(3)
                    continue
                self.adopted_pid = None

                if self.proc and self.proc.poll() is not None:
                    self.fails += 1
                    self.last_error = f"ComfyUI stopped (exit code {self.proc.returncode}); see comfyui.log"
                    log.warning(self.last_error)
                    self.proc = None
                    await asyncio.sleep(min(60, 5 * self.fails))

                self.start()
            except Exception as e:
                self.last_error = f"supervisor: {e}"
                log.exception("supervisor error")
                await asyncio.sleep(10)


COMFY_PROC = ComfyProcess()


# ------------------------------------------------------------------ progress add-on for ComfyUI

PROGRESS_NODE = r'''"""
ImgSampah progress tracker (installed by ImgSampah Bridge).

ComfyUI only sends live progress to the browser tab that queued a job. This records
progress for every job so the phone app can show it: GET /api/isb_progress
No nodes are added; it only listens.
"""
import time
import threading

from aiohttp import web
import server

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

ISB_PROGRESS_VERSION = 1
_lock = threading.Lock()
_state = {}


def _reset():
    _state.clear()
    _state.update({
        "running": False, "prompt_id": None, "started": None, "node": None, "node_title": None,
        "node_started": None, "value": 0, "max": 0, "nodes_total": 0, "nodes_done": [], "last_event": None,
    })


_reset()
_titles = {}


def _load_prompt(ps, prompt_id):
    """Map node id -> nice title for the running prompt."""
    _titles.clear()
    try:
        q = ps.prompt_queue
        getter = getattr(q, "get_current_queue_volatile", None) or q.get_current_queue
        running, _ = getter()
        for item in running:
            if len(item) > 2 and item[1] == prompt_id:
                prompt = item[2] or {}
                for nid, node in prompt.items():
                    meta = node.get("_meta") or {}
                    _titles[str(nid)] = meta.get("title") or node.get("class_type") or str(nid)
                _state["nodes_total"] = len(prompt)
                return
    except Exception:
        pass


def _track(ps, event, data):
    if not isinstance(data, dict):
        return
    now = time.time()
    with _lock:
        if event == "execution_start":
            _reset()
            _state.update(running=True, prompt_id=data.get("prompt_id"), started=now)
            _load_prompt(ps, data.get("prompt_id"))
        elif event == "execution_cached":
            for n in data.get("nodes") or []:
                if n not in _state["nodes_done"]:
                    _state["nodes_done"].append(n)
        elif event == "executing":
            node = data.get("node")
            prev = _state.get("node")
            if prev and prev not in _state["nodes_done"]:
                _state["nodes_done"].append(prev)
            if node is None:
                _reset()
            else:
                if not _state["running"]:
                    _state.update(running=True, prompt_id=data.get("prompt_id"), started=now)
                    _load_prompt(ps, data.get("prompt_id"))
                node = str(node)
                _state.update(node=node, node_title=_titles.get(node, node), node_started=now, value=0, max=0)
        elif event == "progress":
            node = data.get("node")
            if node is not None and str(node) != _state.get("node"):
                _state.update(node=str(node), node_title=_titles.get(str(node), str(node)), node_started=now)
            _state.update(value=data.get("value", 0), max=data.get("max", 0))
        elif event in ("execution_success", "execution_error", "execution_interrupted"):
            _reset()
            _state["last_event"] = event
            return
        else:
            return
        _state["last_event"] = event


def _install():
    ps = server.PromptServer.instance
    if getattr(ps, "_isb_progress_installed", False):
        return
    original = ps.send_sync

    def send_sync(event, data, sid=None):
        try:
            _track(ps, event, data)
        except Exception:
            pass
        return original(event, data, sid)

    ps.send_sync = send_sync
    ps._isb_progress_installed = True

    @ps.routes.get("/isb_progress")
    async def isb_progress(request):
        with _lock:
            s = dict(_state)
            s["nodes_done"] = len(_state["nodes_done"])
        now = time.time()
        s["elapsed"] = round(now - s["started"], 1) if s.get("started") else 0
        if s.get("node_started") and s.get("max") and s.get("value"):
            per = (now - s["node_started"]) / max(s["value"], 1)
            s["node_eta"] = round(per * (s["max"] - s["value"]), 1)
        s["version"] = ISB_PROGRESS_VERSION
        return web.json_response(s)


_install()
'''
PROGRESS_STATE = {"installed": False, "changed": False}


def ensure_progress_node():
    """Put the tiny progress tracker into ComfyUI's custom_nodes (active after ComfyUI restarts)."""
    if not PATHS.get("comfy_dir"):
        return
    target = Path(PATHS["comfy_dir"]) / "custom_nodes" / "isb_progress.py"
    try:
        current = target.read_text(encoding="utf-8") if target.exists() else None
        if current != PROGRESS_NODE:
            target.write_text(PROGRESS_NODE, encoding="utf-8")
            PROGRESS_STATE["changed"] = True
            log.info("installed progress add-on at %s", target)
        PROGRESS_STATE["installed"] = True
    except Exception as e:
        log.warning("couldn't install progress add-on: %s", e)


# ------------------------------------------------------------------ security

def remote_allowed(remote: str | None) -> tuple[bool, bool]:
    """(allowed, is_local)"""
    if not remote:
        return False, False
    try:
        ip = ipaddress.ip_address(remote.split("%")[0])
    except ValueError:
        return False, False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return True, True
    return any(ip in n for n in ALLOWED_NETS if ip.version == n.version), False


def has_token(request: web.Request) -> bool:
    given = request.headers.get("X-ISB-Token") or request.cookies.get("isb_token") or ""
    return hmac.compare_digest(norm_code(given), TOKEN)


@web.middleware
async def guard(request: web.Request, handler):
    ok, local = remote_allowed(request.remote)
    if not ok:
        log.warning("blocked %s %s", request.remote, request.path)
        return web.Response(status=403, text="Forbidden")
    if request.path.startswith("/isb/local/"):
        if not local:
            return web.Response(status=403, text="Forbidden")
        return await handler(request)
    if not local and not has_token(request):
        return web.json_response({"error": "bad or missing pairing code"}, status=401)
    return await handler(request)


# ------------------------------------------------------------------ image hand-off

def sync_folders() -> list[str]:
    return [f for f in CFG.get("sync_folders", []) if f and "/" not in f and "\\" not in f and f not in (".", "..")]


def resolve_synced(rel: str) -> Path | None:
    rel = rel.replace("\\", "/").lstrip("/")
    parts = rel.split("/")
    if len(parts) < 2 or parts[0] not in sync_folders() or any(p in ("", ".", "..") for p in parts):
        return None
    p = (OUTPUT / rel).resolve()
    root = (OUTPUT / parts[0]).resolve()
    if root not in p.parents:
        return None
    return p


async def h_status(request):
    alive = await COMFY_PROC.alive(request.app["session"])
    return web.json_response({
        "bridge": VERSION,
        "comfy_running": alive,
        "comfy_managed": COMFY_PROC.enabled,
        "comfy_starting": bool(COMFY_PROC.proc and COMFY_PROC.proc.poll() is None and not alive),
        "comfy_on": bool(CFG.get("comfy_on", True)),
        "last_error": COMFY_PROC.last_error,
        "output_dir": str(OUTPUT),
        "sync_folders": sync_folders(),
    })


async def h_restart(request):
    CFG["comfy_on"] = True
    save_cfg()
    COMFY_PROC.restart_requested = True
    return web.json_response({"ok": True})


RAW_BRIDGE = "https://raw.githubusercontent.com/semputs/imgsampahsorter/main/pc/bridge.py"


def relaunch():
    """Start a fresh, hidden copy of the bridge (same way as at login: no window)."""
    me = Path(__file__).resolve()
    vbs = APP_DIR / "start-hidden.vbs"
    if IS_WIN and vbs.exists():
        # wscript is a windowless program; the .vbs starts Python with window style 0 (hidden).
        subprocess.Popen(["wscript.exe", str(vbs)], creationflags=NO_WINDOW, close_fds=True)
        return
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = str(pyw) if IS_WIN and pyw.exists() else sys.executable
    subprocess.Popen([exe, str(me)], cwd=str(me.parent), creationflags=NO_WINDOW,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)


async def h_update(request):
    """Download the latest bridge from GitHub, check it compiles, swap it in and restart."""
    me = Path(__file__).resolve()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
            async with s.get(RAW_BRIDGE, params={"t": str(int(time.time()))}) as r:
                if r.status != 200:
                    return web.json_response({"error": f"GitHub said HTTP {r.status}"}, status=502)
                code = await r.read()
        compile(code, "bridge.py", "exec")
    except Exception as e:
        return web.json_response({"error": f"download failed: {e}"}, status=502)
    m = re.search(rb'VERSION = "([^"]+)"', code)
    new_version = m.group(1).decode() if m else "?"
    tmp = me.with_suffix(".new")
    tmp.write_bytes(code)
    os.replace(tmp, me)
    log.info("updated bridge %s -> %s, restarting", VERSION, new_version)

    async def restart_later():
        await asyncio.sleep(1)
        relaunch()
        os._exit(0)

    asyncio.create_task(restart_later())
    return web.json_response({"ok": True, "old": VERSION, "new": new_version})


async def h_stop(request):
    CFG["comfy_on"] = False
    save_cfg()
    log.info("ComfyUI switched off")
    await asyncio.to_thread(COMFY_PROC.stop)
    return web.json_response({"ok": True, "comfy_on": False})


async def h_start(request):
    CFG["comfy_on"] = True
    save_cfg()
    log.info("ComfyUI switched on")
    return web.json_response({"ok": True, "comfy_on": True})


def _list_folders():
    out = []
    if OUTPUT.is_dir():
        for d in sorted(OUTPUT.iterdir(), key=lambda p: p.name.lower()):
            if d.is_dir():
                n = sum(1 for f in d.rglob("*") if f.is_file() and f.suffix.lower() in MEDIA_EXT)
                out.append({"name": d.name, "count": n, "sync": d.name in sync_folders()})
    return out


async def h_folders(request):
    return web.json_response(await asyncio.to_thread(_list_folders))


async def h_get_config(request):
    return web.json_response({"sync_folders": sync_folders()})


async def h_set_config(request):
    data = await request.json()
    folders = data.get("sync_folders", [])
    if not isinstance(folders, list):
        return web.json_response({"error": "sync_folders must be a list"}, status=400)
    clean = []
    for f in folders:
        f = str(f)
        if f and "/" not in f and "\\" not in f and f not in (".", ".."):
            clean.append(f)
    CFG["sync_folders"] = clean
    save_cfg()
    log.info("sync folders now %s", clean)
    return web.json_response({"sync_folders": clean})


def _pending(limit=1000):
    now = time.time()
    files = []
    for name in sync_folders():
        root = OUTPUT / name
        if not root.is_dir():
            continue
        for f in root.rglob("*"):
            try:
                if not f.is_file() or f.suffix.lower() not in MEDIA_EXT:
                    continue
                st = f.stat()
                if now - st.st_mtime < 3:  # may still be being written
                    continue
                files.append({"path": f.relative_to(OUTPUT).as_posix(), "size": st.st_size, "mtime": st.st_mtime})
            except OSError:
                continue
    files.sort(key=lambda x: x["mtime"])
    return files[:limit], len(files)


async def h_pending(request):
    files, total = await asyncio.to_thread(_pending)
    return web.json_response({"files": files, "total": total})


async def h_file(request):
    p = resolve_synced(request.query.get("path", ""))
    if not p or not p.is_file():
        return web.json_response({"error": "not found"}, status=404)
    return web.FileResponse(p)


async def h_ack(request):
    data = await request.json()
    p = resolve_synced(str(data.get("path", "")))
    if not p:
        return web.json_response({"error": "bad path"}, status=400)
    if not p.exists():
        return web.json_response({"ok": True, "already": True})
    size = p.stat().st_size
    if int(data.get("size", -1)) != size:
        return web.json_response({"error": "size mismatch", "size": size}, status=409)
    try:
        p.unlink()
    except OSError as e:
        return web.json_response({"error": str(e)}, status=500)
    log.info("moved to phone: %s", p.relative_to(OUTPUT).as_posix())
    try:
        keep_counter(p)
    except Exception as e:
        log.warning("counter marker failed for %s: %s", p.name, e)
    # Tidy empty sub-subfolders, but never the synced folder itself.
    top = (OUTPUT / p.relative_to(OUTPUT).parts[0]).resolve()
    d = p.parent
    while d != top and top in d.parents:
        try:
            d.rmdir()
        except OSError:
            break
        d = d.parent
    return web.json_response({"ok": True})


# Images are saved as prefix_00012_.png, audio as prefix_00012.flac (no trailing underscore).
COUNTER_RE = re.compile(r"^(?P<prefix>.+)_(?P<n>\d{5,})_?(?:\..*)?$")
MARKER_EXT = ".isbcounter"


def keep_counter(moved: Path):
    """
    ComfyUI's SaveImage / SaveAudio number files by looking at what is already in the folder
    (prefix_00012_.png -> next is 00013). Once images move to the phone the folder is
    empty and numbering restarts at 00001. Leave one tiny marker per prefix holding the
    highest number, which ComfyUI counts but which isn't an image (so never synced).
    """
    m = COUNTER_RE.match(moved.name)
    if not m:
        return
    prefix, n = m.group("prefix"), int(m.group("n"))
    best = n
    old_markers = []
    for f in moved.parent.glob(glob_escape(prefix) + "_*_" + MARKER_EXT):
        mm = COUNTER_RE.match(f.name)
        if mm and mm.group("prefix") == prefix:
            best = max(best, int(mm.group("n")))
            old_markers.append(f)
    marker = moved.parent / f"{prefix}_{best:05d}_{MARKER_EXT}"
    if not marker.exists():
        marker.write_bytes(b"")
    for f in old_markers:
        if f != marker:
            try:
                f.unlink()
            except OSError:
                pass


def glob_escape(s: str) -> str:
    return re.sub(r"([\[\]*?])", r"[\1]", s)


def tailscale_ip() -> str:
    exe = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
    for cand in ([str(exe)] if exe.exists() else []) + ["tailscale"]:
        try:
            out = subprocess.run([cand, "ip", "-4"], capture_output=True, text=True, timeout=10,
                                 creationflags=NO_WINDOW).stdout.strip().splitlines()
            if out:
                return out[0].strip()
        except Exception:
            continue
    return ""


async def h_local_info(request):
    ip = await asyncio.to_thread(tailscale_ip)
    alive = await COMFY_PROC.alive(request.app["session"])
    return web.json_response({"address": ip, "port": PORT, "code": CFG["token"], "comfy_running": alive,
                              "last_error": COMFY_PROC.last_error})


async def h_local_pair(request):
    ip = await asyncio.to_thread(tailscale_ip)
    html = f"""<!doctype html><meta name=viewport content="width=device-width">
<title>ComfyUI on/off</title>
<body style="font-family:sans-serif;background:#121212;color:#eee;padding:24px;max-width:560px">
<h2>ComfyUI</h2>
<p id=st style="font-size:1.3em">Checking&hellip;</p>
<p>
 <button id=on onclick="act('start')" style="font-size:1.1em;padding:10px 18px;background:#43A047;color:#fff;border:0;border-radius:8px">&#9654; Start ComfyUI</button>
 <button id=off onclick="act('stop')" style="font-size:1.1em;padding:10px 18px;background:#E53935;color:#fff;border:0;border-radius:8px">&#9211; Stop ComfyUI</button>
</p>
<p><a style="color:#8ab4f8" href="{COMFY}">Open ComfyUI</a> (when it's running)</p>
<p style="color:#999">Stop it to free memory, or before opening the Comfy Desktop app.
It stays off (even after restarting the PC) until you press Start here or in the phone app.</p>
<hr style="border-color:#333">
<h3>Pair your phone</h3>
<p>Address: <b>{ip or "(Tailscale not running)"}</b><br>Code: <b style="letter-spacing:2px">{CFG['token']}</b></p>
<script>
async function act(a) {{ await fetch('/isb/local/' + a, {{method: 'POST'}}); setTimeout(upd, 500); }}
async function upd() {{
  try {{
    const s = await (await fetch('/isb/local/state')).json();
    let t;
    if (!s.comfy_on) t = s.comfy_running ? '&#128992; Switched off (something else is still using port {COMFY_PORT} &ndash; the Comfy Desktop app?)' : '&#9898; Off &ndash; memory is free';
    else if (s.comfy_running) t = '&#128994; Running';
    else t = '&#128993; Starting&hellip; (takes a minute)';
    document.getElementById('st').innerHTML = t;
    document.getElementById('on').disabled = s.comfy_on;
    document.getElementById('off').disabled = !s.comfy_on;
  }} catch (e) {{ document.getElementById('st').textContent = 'Bridge not responding'; }}
}}
upd(); setInterval(upd, 3000);
</script>
</body>"""
    return web.Response(text=html, content_type="text/html")


# ------------------------------------------------------------------ speed test report (live)

def _bench_dir():
    try:
        name = (APP_DIR / "bench_active.txt").read_text(encoding="utf-8").strip() or "bench"
    except Exception:
        name = "bench"
    return APP_DIR / name
REPORT_URL = "https://raw.githubusercontent.com/semputs/imgsampahsorter/main/pc/bench_report.html"
REPORT_CACHE = APP_DIR / "bench_report.html"


def _bench_state():
    d = _bench_dir()
    state = load_json(d / "state.json", {}) or {}
    plan = load_json(d / "plan.json", {}) or {}
    keep = ("n", "wf", "round", "mode", "warmup", "lora_settings")
    order = [{k: o.get(k) for k in keep} for o in plan.get("order", [])]  # no workflows/prompts
    results = [{k: r.get(k) for k in keep + ("ok", "seconds", "images", "start", "end", "error")}
               for r in state.get("results", [])]
    cur = state.get("current")
    cur = {k: cur.get(k) for k in keep + ("since",)} if cur else None
    changes = [{"at": c.get("at"), "what": c.get("what")} for c in plan.get("changes", []) if isinstance(c, dict)]
    return {"order": order, "results": results, "current": cur, "done": bool(state.get("done")),
            "lora_ok": state.get("lora_ok"), "now": time.time(), "test": _bench_dir().name, "changes": changes}


async def h_bench_state(request):
    data = await asyncio.to_thread(_bench_state)
    return web.json_response(data, headers={"Cache-Control": "no-store"})


async def h_bench_report(request):
    html = None
    fresh = REPORT_CACHE.exists() and time.time() - REPORT_CACHE.stat().st_mtime < 600
    if not fresh:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
                async with s.get(REPORT_URL, params={"t": str(int(time.time()))}) as r:
                    if r.status == 200:
                        html = await r.text()
                        REPORT_CACHE.write_text(html, encoding="utf-8")
        except Exception as e:
            log.info("report download failed: %s", e)
    if html is None and REPORT_CACHE.exists():
        html = REPORT_CACHE.read_text(encoding="utf-8")
    if html is None:
        return web.Response(text="Report page not available yet", status=503)
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})


async def h_local_state(request):
    alive = await COMFY_PROC.alive(request.app["session"])
    return web.json_response({"comfy_on": bool(CFG.get("comfy_on", True)), "comfy_running": alive})


# ------------------------------------------------------------------ proxy to ComfyUI

STARTING_HTML = """<!doctype html><meta name=viewport content="width=device-width">
<meta http-equiv="refresh" content="5"><body style="font-family:sans-serif;background:#121212;color:#eee;padding:24px">
<h2>ComfyUI is starting&hellip;</h2><p>This page refreshes by itself.</p></body>"""


def upstream_headers(request: web.Request) -> dict:
    headers = {}
    for k, v in request.headers.items():
        lk = k.lower()
        if lk in HOP or lk in ("cookie", "x-isb-token", "referer", "accept-encoding"):
            continue
        headers[k] = v
    if "Origin" in headers or "origin" in {k.lower() for k in headers}:
        for k in list(headers):
            if k.lower() == "origin":
                del headers[k]
        headers["Origin"] = COMFY
    headers["Host"] = f"127.0.0.1:{COMFY_PORT}"
    return headers


async def proxy(request: web.Request):
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return await proxy_ws(request)
    session = request.app["session"]
    url = COMFY + request.raw_path
    try:
        async with session.request(
            request.method, url, headers=upstream_headers(request),
            data=request.content if request.body_exists else None, allow_redirects=False,
        ) as r:
            resp = web.StreamResponse(status=r.status, reason=r.reason)
            for k, v in r.headers.items():
                if k.lower() in HOP:
                    continue
                resp.headers.add(k, v)
            if r.headers.get("Content-Length"):
                resp.content_length = int(r.headers["Content-Length"])
            await resp.prepare(request)
            async for chunk in r.content.iter_chunked(65536):
                await resp.write(chunk)
            await resp.write_eof()
            return resp
    except aiohttp.ClientConnectorError:
        if request.method == "GET" and "text/html" in request.headers.get("Accept", ""):
            return web.Response(text=STARTING_HTML, content_type="text/html", status=503)
        return web.json_response({"error": "ComfyUI is not running yet"}, status=503)
    except (ConnectionResetError, asyncio.CancelledError):
        raise
    except Exception as e:
        log.warning("proxy error %s %s: %s", request.method, request.path, e)
        return web.json_response({"error": f"proxy: {e}"}, status=502)


async def proxy_ws(request: web.Request):
    ws = web.WebSocketResponse(max_msg_size=0, heartbeat=30)
    await ws.prepare(request)
    session = request.app["session"]
    try:
        async with session.ws_connect(COMFY_WS + request.raw_path, headers={"Origin": COMFY}, max_msg_size=0) as up:
            async def down_to_up():
                async for m in ws:
                    if m.type == aiohttp.WSMsgType.TEXT:
                        await up.send_str(m.data)
                    elif m.type == aiohttp.WSMsgType.BINARY:
                        await up.send_bytes(m.data)
                    else:
                        break

            async def up_to_down():
                async for m in up:
                    if m.type == aiohttp.WSMsgType.TEXT:
                        await ws.send_str(m.data)
                    elif m.type == aiohttp.WSMsgType.BINARY:
                        await ws.send_bytes(m.data)
                    else:
                        break

            tasks = [asyncio.create_task(down_to_up()), asyncio.create_task(up_to_down())]
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
    except Exception as e:
        log.info("websocket closed: %s", e)
    await ws.close()
    return ws


# ------------------------------------------------------------------ app

MONITOR_URL = "https://raw.githubusercontent.com/semputs/imgsampahsorter/main/pc/gpu_monitor.ps1"


async def gpu_monitor_watch(session):
    """When Claude drops gpu_monitor_request.json here, run the GPU monitor script hidden for a while."""
    req = APP_DIR / "gpu_monitor_request.json"
    while True:
        await asyncio.sleep(5)
        try:
            if not req.exists() or not IS_WIN:
                continue
            minutes = int((load_json(req, {}) or {}).get("minutes", 30))
            minutes = max(1, min(minutes, 180))
            os.replace(req, APP_DIR / "gpu_monitor_request.started")
            script = APP_DIR / "gpu_monitor.ps1"
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
                async with s.get(MONITOR_URL, params={"t": str(int(time.time()))}) as r:
                    if r.status == 200:
                        script.write_bytes(await r.read())
            if not script.exists():
                log.warning("gpu monitor script missing")
                continue
            subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                              "-File", str(script), "-Minutes", str(minutes)],
                             creationflags=NO_WINDOW, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log.info("started GPU monitor for %s minutes", minutes)
        except Exception as e:
            log.warning("gpu monitor: %s", e)


HISTORY_URL = "https://raw.githubusercontent.com/semputs/imgsampahsorter/main/pc/history_export.py"


async def history_export_watch():
    """When Claude drops history_export_request.json here, write run_history.csv."""
    req = APP_DIR / "history_export_request.json"
    while True:
        await asyncio.sleep(5)
        try:
            if not req.exists():
                continue
            os.replace(req, APP_DIR / "history_export_request.started")
            mod_path = APP_DIR / "history_export.py"
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
                async with s.get(HISTORY_URL, params={"t": str(int(time.time()))}) as r:
                    if r.status == 200:
                        mod_path.write_bytes(await r.read())
            import importlib.util
            spec = importlib.util.spec_from_file_location("isb_history_export", mod_path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            status_path = APP_DIR / "run_history_status.json"
            status_path.write_text(json.dumps({"status": "running", "at": time.time()}), encoding="utf-8")
            res = await asyncio.to_thread(mod.export, APP_DIR, Path(PATHS["comfy_dir"]), COMFY, APP_DIR / "run_history.csv")
            status_path.write_text(json.dumps({"status": "done", "at": time.time(), **res}), encoding="utf-8")
            log.info("history export done: %s", res)
        except Exception as e:
            log.exception("history export failed")
            try:
                (APP_DIR / "run_history_status.json").write_text(json.dumps({"status": "error", "error": str(e)}), encoding="utf-8")
            except Exception:
                pass


def run_log_path() -> Path:
    """Where the run log lives: the path in run_log_path.txt if set, else run_history.csv here.
    On first use of a new path, the existing log is copied there so no history is lost."""
    default = APP_DIR / "run_history.csv"
    try:
        txt = (APP_DIR / "run_log_path.txt").read_text(encoding="utf-8-sig").strip()
    except Exception:
        txt = ""
    if not txt:
        return default
    target = Path(txt)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() and default.exists():
            import shutil
            shutil.copyfile(default, target)
    except Exception as e:
        log.warning("run log path %s: %s", target, e)
        return default
    return target


async def run_log_watch():
    """Every 30 s, add newly finished ComfyUI runs to run_history.csv (exact times, settings, prompts)."""
    mod, loaded_at = None, 0.0
    mod_path = APP_DIR / "history_export.py"
    while True:
        await asyncio.sleep(30)
        try:
            if mod is None or time.time() - loaded_at > 3600:
                try:
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
                        async with s.get(HISTORY_URL, params={"t": str(int(time.time()))}) as r:
                            if r.status == 200:
                                mod_path.write_bytes(await r.read())
                except Exception:
                    pass
                if not mod_path.exists():
                    continue
                import importlib.util
                spec = importlib.util.spec_from_file_location("isb_history_live", mod_path)
                m = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(m)
                if not hasattr(m, "append_new"):
                    continue
                mod, loaded_at = m, time.time()
            if not await COMFY_PROC.alive(app_session_holder["s"]):
                continue
            n = await asyncio.to_thread(mod.append_new, APP_DIR, Path(PATHS["comfy_dir"]), COMFY, run_log_path())
            if n:
                log.info("run log: added %s run(s)", n)
        except PermissionError:
            pass  # CSV open in another program; try again next time
        except Exception as e:
            log.warning("run log: %s", e)


app_session_holder = {}


QUEUE_SAVE = APP_DIR / "queue_saved.json"


async def _comfy_json(session, path, data=None):
    t = aiohttp.ClientTimeout(total=30)
    if data is None:
        async with session.get(COMFY + path, timeout=t) as r:
            return json.loads(await r.read())
    async with session.post(COMFY + path, json=data, timeout=t) as r:
        return json.loads(await r.read())


async def queue_keeper():
    """Keep a copy of ComfyUI's queue on disk, so it survives a PC or ComfyUI restart.
    After ComfyUI starts, anything in the saved copy that isn't queued, running or finished
    is queued again (the run that was cut off by the restart starts over)."""
    session = app_session_holder["s"]
    # 1. put back what was saved before the restart
    try:
        saved = json.loads(QUEUE_SAVE.read_text(encoding="utf-8")) if QUEUE_SAVE.exists() else []
    except Exception:
        saved = []
    if saved:
        while not await COMFY_PROC.alive(session):
            await asyncio.sleep(10)
        await asyncio.sleep(5)
        try:
            q = await _comfy_json(session, "/queue")
            hist = await _comfy_json(session, "/history?max_items=1000")
            have = {i[1] for i in (q.get("queue_running") or []) + (q.get("queue_pending") or [])} | set(hist)
            n = 0
            for item in saved:
                if item["prompt_id"] in have:
                    continue
                extra = item.get("extra_data") or {}
                body = {"prompt": item["prompt"], "extra_data": extra}
                if extra.get("client_id"):
                    body["client_id"] = extra["client_id"]
                await _comfy_json(session, "/prompt", body)
                n += 1
            if n:
                log.info("queue: put back %s run(s) saved before the restart", n)
        except Exception as e:
            log.warning("queue restore: %s", e)
    # 2. keep the saved copy up to date
    while True:
        await asyncio.sleep(5)
        try:
            if not await COMFY_PROC.alive(session):
                if not CFG.get("comfy_on", True) and QUEUE_SAVE.exists():
                    QUEUE_SAVE.unlink()  # switched off on purpose: don't bring the old queue back later
                continue
            q = await _comfy_json(session, "/queue")
            items = sorted((q.get("queue_running") or []) + (q.get("queue_pending") or []), key=lambda i: i[0])
            snap = [{"prompt_id": i[1], "prompt": i[2], "extra_data": i[3] if len(i) > 3 else {}} for i in items]
            tmp = QUEUE_SAVE.with_suffix(".tmp")
            tmp.write_text(json.dumps(snap), encoding="utf-8")
            os.replace(tmp, QUEUE_SAVE)
        except Exception:
            pass


async def on_startup(app):
    ensure_progress_node()
    app["session"] = aiohttp.ClientSession(
        auto_decompress=False,
        cookie_jar=aiohttp.DummyCookieJar(),
        timeout=aiohttp.ClientTimeout(total=None, sock_connect=5),
        connector=aiohttp.TCPConnector(limit=64),
    )
    app["supervisor"] = asyncio.create_task(COMFY_PROC.supervise(app["session"]))
    app["gpumon"] = asyncio.create_task(gpu_monitor_watch(app["session"]))
    app["histexp"] = asyncio.create_task(history_export_watch())
    app_session_holder["s"] = app["session"]
    app["runlog"] = asyncio.create_task(run_log_watch())
    app["queuekeeper"] = asyncio.create_task(queue_keeper())


async def on_cleanup(app):
    app["supervisor"].cancel()
    await app["session"].close()


def make_app() -> web.Application:
    app = web.Application(middlewares=[guard], client_max_size=1024 ** 3)
    app.router.add_get("/isb/status", h_status)
    app.router.add_post("/isb/restart", h_restart)
    app.router.add_post("/isb/stop", h_stop)
    app.router.add_post("/isb/update", h_update)
    app.router.add_post("/isb/start", h_start)
    app.router.add_post("/isb/local/stop", h_stop)
    app.router.add_post("/isb/local/start", h_start)
    app.router.add_get("/isb/local/state", h_local_state)
    app.router.add_get("/isb/bench/state", h_bench_state)
    app.router.add_get("/isb/bench/report", h_bench_report)
    app.router.add_get("/isb/folders", h_folders)
    app.router.add_get("/isb/config", h_get_config)
    app.router.add_post("/isb/config", h_set_config)
    app.router.add_get("/isb/pending", h_pending)
    app.router.add_get("/isb/file", h_file)
    app.router.add_post("/isb/ack", h_ack)
    app.router.add_get("/isb/local/info", h_local_info)
    app.router.add_get("/isb/local/pair", h_local_pair)
    app.router.add_route("*", "/{tail:.*}", proxy)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


async def main():
    runner = web.AppRunner(make_app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT, reuse_address=False)
    for attempt in range(15):
        try:
            await site.start()
            break
        except OSError as e:
            if attempt == 14:
                log.error("port %s busy (already running?): %s", PORT, e)
                print(f"Port {PORT} is busy - is the bridge already running?", file=sys.stderr)
                await runner.cleanup()
                return
            await asyncio.sleep(1)
    log.info("bridge %s listening on :%s, output=%s, sync=%s", VERSION, PORT, OUTPUT, sync_folders())
    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
