# ─────────────────────────────────────────────────────────────────────────────
# Player plugin — reads a media file (or URL) with ffmpeg and PRODUCES a video shm
# (YUV420p) + audio shm (s24le 8ch) in the exact MXL ring format consumed by
# worker_udp / mixer / color_corrector.
#
# This whole file is a str.format() TEMPLATE: the ONLY placeholders are config,
# hostname, plugin_version (in single braces). EVERY other literal brace MUST be
# doubled, or str.format will try to interpret it as a field.
# ─────────────────────────────────────────────────────────────────────────────
import os, mmap, struct, time, json, signal, threading, subprocess
from http.server import HTTPServer, BaseHTTPRequestHandler

CONFIG         = {config}            # dict injected at deploy
HOSTNAME       = "{hostname}"
PLUGIN_VERSION = "{plugin_version}"

MEDIA_ROOT = CONFIG.get("media_root") or "/mnt/media"
WIDTH      = int(CONFIG.get("width") or 1280)
HEIGHT     = int(CONFIG.get("height") or 720)
FPS        = int(round(float(CONFIG.get("fps") or 25))) or 25

# ─── shm formats (must match the MXL pipeline exactly) ───────────────────────
CHROMA = str(CONFIG.get("chroma") or "422")
_CW = {{"420": 2, "422": 2, "444": 1}}.get(CHROMA, 2)   # diviseur largeur chroma
_CH = {{"420": 2, "422": 1, "444": 1}}.get(CHROMA, 1)   # diviseur hauteur chroma
PIX_FMT = {{"420": "yuv420p", "422": "yuv422p", "444": "yuv444p"}}.get(CHROMA, "yuv422p")
UV_W = WIDTH // _CW
UV_H = HEIGHT // _CH
V_HEADER_SIZE = 64
V_RING_SIZE   = 10
Y_SIZE        = WIDTH * HEIGHT
UV_SIZE       = UV_W * UV_H
V_FRAME_SIZE  = Y_SIZE + 2 * UV_SIZE
V_TOTAL_SIZE  = V_HEADER_SIZE + V_RING_SIZE * V_FRAME_SIZE

A_SAMPLE_RATE = 48000
A_CHANNELS    = 8
A_HEADER_SIZE = 64
A_RING_SIZE   = 100
A_CHUNK_SIZE  = (A_SAMPLE_RATE // 1000) * A_CHANNELS * 3   # 1152 (1 ms s24le 8ch)
A_TOTAL_SIZE  = A_HEADER_SIZE + A_RING_SIZE * A_CHUNK_SIZE

VIDEO_SHM = HOSTNAME
AUDIO_SHM = HOSTNAME + "_audio"

# ─── runtime state ───────────────────────────────────────────────────────────
state_lock = threading.Lock()
state = {{
    "file":     CONFIG.get("file") or "",
    "loop":     bool(CONFIG.get("loop", True)),
    "paused":   False,
    "seek":     0.0,        # start offset (seconds) for the next (re)spawn
    "gen":      0,          # bumped on every (re)spawn -> feeders resync
    "cue":      False,      # cue : afficher la 1re image puis se figer dessus
}}
procs = {{"video": None, "audio": None, "gen": -1}}
metrics_lock = threading.Lock()
metrics = {{"fps": 0.0, "frame_index": 0, "playing": False,
            "video_max_gap_ms": 0.0, "source": None, "format_warning": "",
            "plugin_version": PLUGIN_VERSION}}

# ─── Instrumentation : tail du stderr ffmpeg (diagnostic) ────────────────────
ffmpeg_log = []
ffmpeg_log_lock = threading.Lock()
def _drain_stderr(p):
    try:
        for line in iter(p.stderr.readline, b""):
            s = line.decode("utf-8", "replace").rstrip()
            if not s:
                continue
            with ffmpeg_log_lock:
                ffmpeg_log.append(s)
                del ffmpeg_log[:-20]
    except Exception:
        pass

bus_error = threading.Event()
def _handle_sigbus(signum, frame):
    bus_error.set()
signal.signal(signal.SIGBUS, _handle_sigbus)


MEDIA_EXTS = (".mp4", ".mkv", ".mov", ".avi", ".ts", ".m4v", ".webm", ".mpg",
              ".mpeg", ".mp3", ".wav", ".aac", ".flac", ".m4a", ".ogg")

def _list_files():
    """Liste les fichiers média sous MEDIA_ROOT (récursif), chemins relatifs + taille.
    MEDIA_ROOT = volume partagé bind-monté (alimenté via filebrowser/Storage)."""
    out = []
    try:
        for root, _dirs, files in os.walk(MEDIA_ROOT):
            for fn in sorted(files):
                if fn.lower().endswith(MEDIA_EXTS):
                    full = os.path.join(root, fn)
                    try: size = os.path.getsize(full)
                    except Exception: size = 0
                    out.append({{"path": os.path.relpath(full, MEDIA_ROOT), "size": size}})
    except Exception:
        pass
    return out


def _resolve_path(f):
    """A local path under MEDIA_ROOT, an absolute path, or an http(s):// URL."""
    f = (f or "").strip()
    if not f:
        return ""
    if f.startswith("http://") or f.startswith("https://") or f.startswith("/"):
        return f
    return os.path.join(MEDIA_ROOT, f)


# ─── shm producers ───────────────────────────────────────────────────────────
def _open_out(path, size):
    with open(path, "wb") as f:
        f.write(b"\x00" * size)
    f = open(path, "r+b")
    return f, mmap.mmap(f.fileno(), size)

def _write_video(shm, frame_bytes, idx):
    slot = idx % V_RING_SIZE
    off = V_HEADER_SIZE + slot * V_FRAME_SIZE
    shm[off:off + V_FRAME_SIZE] = frame_bytes
    shm[0:16] = struct.pack("QQ", idx, time.time_ns())

def _write_audio(shm, chunk_bytes, idx):
    slot = idx % A_RING_SIZE
    off = A_HEADER_SIZE + slot * A_CHUNK_SIZE
    shm[off:off + A_CHUNK_SIZE] = chunk_bytes
    shm[0:24] = struct.pack("QQIHH", idx, time.time_ns(), A_SAMPLE_RATE, A_CHANNELS, 24)


# ─── probe source format (diagnostic CPU scaling) ─────────────────────────────
def _probe(path):
    """ffprobe la 1re piste vidéo de la source -> {{width,height,fps}} ou None.
    Best-effort, timeout court : ne doit jamais bloquer un (re)spawn durablement."""
    if not path:
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height,r_frame_rate", "-of", "json", path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
        info = json.loads(out.stdout.decode("utf-8", "replace") or "{{}}")
        st = (info.get("streams") or [None])[0]
        if not st:
            return None
        w = int(st.get("width") or 0)
        h = int(st.get("height") or 0)
        num, _, den = (st.get("r_frame_rate") or "0/1").partition("/")
        fps = (float(num) / float(den)) if float(den or 0) else 0.0
        return {{"width": w, "height": h, "fps": round(fps, 3)}}
    except Exception:
        return None

def _update_source_format(f):
    """Compare le format natif de la source à la sortie configurée (WIDTH/HEIGHT/FPS)
    et publie un avertissement dans les métriques quand ça diffère → ffmpeg doit
    scaler / reconvertir la cadence, ce qui coûte du CPU par frame."""
    src = _probe(_resolve_path(f)) if f else None
    warn = ""
    if src and src["width"] and src["height"]:
        diffs = []
        if (src["width"], src["height"]) != (WIDTH, HEIGHT):
            diffs.append("résolution %dx%d → %dx%d" % (src["width"], src["height"], WIDTH, HEIGHT))
        if src["fps"] and abs(src["fps"] - FPS) > 0.05:
            diffs.append("cadence %g → %d fps" % (src["fps"], FPS))
        if diffs:
            warn = "Source réencadrée (scale CPU) : " + " · ".join(diffs)
    with metrics_lock:
        metrics["source"] = src
        metrics["format_warning"] = warn


# ─── ffmpeg lifecycle ─────────────────────────────────────────────────────────
def _spawn(kind, f, loop, seek):
    """ffmpeg produisant rawvideo (kind='video') OU s24le 8ch (kind='audio'). DEUX process
    indépendants, chacun avec son propre `-re` → chaque flux est lisse et cadencé temps réel,
    sans couplage (le ffmpeg unique mono-thread cassait le pacing dans ce pipeline shm)."""
    path = _resolve_path(f)
    if not path:
        return None
    pre = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re"]
    if loop:
        pre += ["-stream_loop", "-1"]
    if seek and seek > 0:
        pre += ["-ss", str(float(seek))]
    pre += ["-i", path]
    if kind == "video":
        cmd = pre + ["-an", "-s", "%dx%d" % (WIDTH, HEIGHT), "-r", str(FPS),
                     "-pix_fmt", PIX_FMT, "-f", "rawvideo", "pipe:1"]
    else:
        cmd = pre + ["-vn", "-f", "s24le", "-ar", str(A_SAMPLE_RATE),
                     "-ac", str(A_CHANNELS), "pipe:1"]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=_drain_stderr, args=(p,), daemon=True).start()
        return p
    except Exception as e:
        print("ffmpeg %s spawn failed: %s" % (kind, e))
        return None

def _kill(p):
    if not p:
        return
    try:
        p.terminate(); p.wait(timeout=2)
    except Exception:
        try: p.kill()
        except Exception: pass

def restart():
    """(Re)spawn both ffmpeg from the current state and bump the generation."""
    with state_lock:
        f, loop, seek = state["file"], state["loop"], state["seek"]
        state["gen"] += 1
        gen = state["gen"]
    _kill(procs["video"]); _kill(procs["audio"])
    procs["video"] = _spawn("video", f, loop, seek)
    procs["audio"] = _spawn("audio", f, loop, seek)
    procs["gen"] = gen
    _update_source_format(f)
    print("player restart gen=%d file=%r loop=%s seek=%s" % (gen, f, loop, seek))


# ─── feeders ──────────────────────────────────────────────────────────────────
EMPTY_FRAME = b"\x10" * Y_SIZE + b"\x80" * (2 * UV_SIZE)
SILENCE     = bytes(A_CHUNK_SIZE)

def video_feeder():
    f_out, shm = _open_out("/dev/shm/" + VIDEO_SHM, V_TOTAL_SIZE)
    idx = 1
    win_cnt = 0                 # fps = frames sur une fenêtre glissante (~1s), PAS une
    win_start = time.time()     # moyenne cumulée depuis le boot (qui sous-estime à vie).
    last_frame = EMPTY_FRAME
    last_write_t = time.time()  # diagnostic : plus grand écart entre 2 écritures (bursts)
    win_max_gap = 0.0
    while True:
        if bus_error.is_set():
            bus_error.clear()
            try: shm.close(); f_out.close()
            except Exception: pass
            time.sleep(1)
            f_out, shm = _open_out("/dev/shm/" + VIDEO_SHM, V_TOTAL_SIZE)
        with state_lock:
            paused = state["paused"]
        p = procs["video"]
        if not paused and p is not None and p.stdout is not None:
            buf = p.stdout.read(V_FRAME_SIZE)
            if buf and len(buf) == V_FRAME_SIZE:
                last_frame = buf
                now2 = time.time()
                gap = now2 - last_write_t; last_write_t = now2
                if gap > win_max_gap: win_max_gap = gap
                _write_video(shm, buf, idx); idx += 1
                win_cnt += 1
                el = now2 - win_start
                upd = el >= 1.0
                with metrics_lock:
                    metrics["playing"] = True
                    metrics["frame_index"] = idx
                    if upd:
                        metrics["fps"] = round(win_cnt / el, 1)
                        metrics["video_max_gap_ms"] = round(win_max_gap * 1000, 1)
                if upd:
                    win_cnt = 0; win_start = time.time(); win_max_gap = 0.0
                # Cue : on vient d'écrire la 1re image post-restart → on se fige dessus.
                with state_lock:
                    if state.get("cue"):
                        state["cue"] = False; state["paused"] = True
                continue
            else:
                # EOF (no loop) or proc swapped -> hold last frame, mark stopped
                with metrics_lock:
                    metrics["playing"] = False
                    metrics["fps"] = 0.0
                win_cnt = 0; win_start = time.time()
                time.sleep(0.05)
        else:
            # paused / no source : keep refreshing the header so consumers stay alive
            _write_video(shm, last_frame, idx); idx += 1
            with metrics_lock:
                metrics["playing"] = False
                metrics["fps"] = 0.0
            win_cnt = 0; win_start = time.time()
            time.sleep(1.0 / FPS)

def audio_feeder():
    """Thread lisant le ffmpeg audio dédié (pipe:1, cadencé par son propre -re) → shm audio.
    Lecture bloquante = pacing temps réel naturel ; silence si pas de flux (pas de piste audio /
    pause). Indépendant du ffmpeg vidéo → aucun couplage."""
    f_out, shm = _open_out("/dev/shm/" + AUDIO_SHM, A_TOTAL_SIZE)
    ci = 1
    while True:
        if bus_error.is_set():
            time.sleep(0.2)
        with state_lock:
            paused = state["paused"]
        p = procs["audio"]
        if not paused and p is not None and p.stdout is not None:
            buf = p.stdout.read(A_CHUNK_SIZE)
            if buf and len(buf) == A_CHUNK_SIZE:
                _write_audio(shm, buf, ci); ci += 1
                continue
            time.sleep(0.01)
        else:
            _write_audio(shm, SILENCE, ci); ci += 1
            time.sleep(0.001)


# ─── HTTP : :8080 metrics + :8082 control ─────────────────────────────────────
class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        with metrics_lock: payload = dict(metrics)
        with ffmpeg_log_lock: payload["ffmpeg_log"] = list(ffmpeg_log)
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.end_headers(); self.wfile.write(json.dumps(payload).encode())
    def log_message(self, *a): pass

class ControlHandler(BaseHTTPRequestHandler):
    def _read(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n: return {{}}
        try: return json.loads(self.rfile.read(n).decode())
        except Exception: return {{}}
    def _reply(self, code, payload):
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.end_headers(); self.wfile.write(json.dumps(payload).encode())

    def do_GET(self):
        if self.path == "/state":
            with state_lock: s = dict(state)
            with metrics_lock: m = dict(metrics)
            self._reply(200, {{"file": s["file"], "loop": s["loop"], "paused": s["paused"],
                              "playing": m["playing"], "fps": m["fps"],
                              "source": m.get("source"), "output": {{"width": WIDTH, "height": HEIGHT, "fps": FPS}},
                              "format_warning": m.get("format_warning", ""),
                              "media_root": MEDIA_ROOT, "plugin_version": PLUGIN_VERSION}})
        elif self.path == "/files":
            self._reply(200, {{"files": _list_files(), "media_root": MEDIA_ROOT}})
        else:
            self._reply(404, {{"error": "not found"}})

    def do_POST(self):
        body = self._read()
        if self.path == "/play":
            with state_lock: state["paused"] = False
            self._reply(200, {{"ok": True}})
        elif self.path == "/pause":
            with state_lock: state["paused"] = True
            self._reply(200, {{"ok": True}})
        elif self.path == "/loop":
            with state_lock: state["loop"] = bool(body.get("loop", True))
            restart()
            self._reply(200, {{"ok": True}})
        elif self.path == "/seek":
            with state_lock:
                state["seek"] = float(body.get("seconds") or 0.0)
                state["paused"] = False
            restart()
            self._reply(200, {{"ok": True}})
        elif self.path == "/file":
            with state_lock:
                state["file"] = (body.get("file") or "").strip()
                state["seek"] = 0.0
                state["paused"] = False
            restart()
            self._reply(200, {{"ok": True, "file": state["file"]}})
        elif self.path == "/cue":
            # Cue : retour à la 1re image et figé dessus (prêt à lancer). On relit depuis 0,
            # non-pausé, et le video_feeder se met en pause juste après la 1re image écrite.
            with state_lock:
                state["seek"] = 0.0
                state["paused"] = False
                state["cue"] = True
            restart()
            self._reply(200, {{"ok": True}})
        else:
            self._reply(404, {{"error": "not found"}})
    def log_message(self, *a): pass


try: os.makedirs(MEDIA_ROOT, exist_ok=True)
except Exception: pass

threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8080), MetricsHandler).serve_forever(), daemon=True).start()
threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8082), ControlHandler).serve_forever(), daemon=True).start()
threading.Thread(target=video_feeder, daemon=True).start()
threading.Thread(target=audio_feeder, daemon=True).start()

if (state["file"] or "").strip():
    restart()

while True:
    time.sleep(1)
